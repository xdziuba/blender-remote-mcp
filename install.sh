#!/usr/bin/env bash
# blender-remote MCP: instalacja i aktualizacja na serwerze Ubuntu/Debian z systemd.
#
#   Pierwsza instalacja:   sudo ./install.sh --domain <nazwa>.ngrok-free.dev
#   Aktualizacja:          git pull && sudo ./install.sh
#
# Opcje:
#   --domain HOST          publiczny adres (domena ngrok); wymagany przy pierwszej instalacji
#   --engine eevee|cycles  wymuś domyślny silnik (domyślnie: test EEVEE na tej maszynie i wybór)
#   --no-ngrok             bez ngrok (np. własny tunel albo reverse proxy na 127.0.0.1:8000)
#   --no-start             tylko instalacja, bez uruchamiania usług
#
# Zmienna BLENDER_MCP_CLIENTS (opcjonalna, tylko przy pierwszej instalacji) przyjmuje gotową listę
# klientów "nazwa:sha256(tokenu):exec,...". Bez niej dodasz klientów przez ./manage.sh add-client.
# Dane (/srv/blender-mcp), tokeny i konfiguracja (/etc/blender-mcp, /etc/ngrok) przeżywają aktualizację.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP=/opt/blender-mcp
DATA=/srv/blender-mcp
ETC=/etc/blender-mcp
DOMAIN=""
ENGINE=""
WITH_NGROK=1
START=1

die() { echo "BŁĄD: $*" >&2; exit 1; }
step() { printf '\n== %s\n' "$*"; }
note() { printf '   %s\n' "$*"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) DOMAIN="${2:-}"; shift 2 ;;
    --engine) ENGINE="${2:-}"; shift 2 ;;
    --no-ngrok) WITH_NGROK=0; shift ;;
    --no-start) START=0; shift ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) die "nieznana opcja: $1 (zobacz --help)" ;;
  esac
done

[[ $EUID -eq 0 ]] || die "uruchom przez sudo: sudo ./install.sh ..."
[[ -z $ENGINE || $ENGINE == eevee || $ENGINE == cycles ]] || die "--engine przyjmuje eevee albo cycles"
DOMAIN="${DOMAIN#https://}"; DOMAIN="${DOMAIN%%/*}"
# shellcheck disable=SC1091
. /etc/os-release
[[ ${ID:-} == ubuntu || ${ID:-} == debian || ${ID_LIKE:-} == *debian* ]] || die "wymagany Ubuntu albo Debian (jest: ${PRETTY_NAME:-?})"
HAVE_SYSTEMD=0
[[ -d /run/systemd/system ]] && HAVE_SYSTEMD=1

# ---------------------------------------------------------------- pakiety
step "Pakiety systemowe (Blender, Python, biblioteki EGL dla EEVEE)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
  blender python3 python3-venv libegl1 libegl-mesa0 libopengl0 openssl curl ca-certificates >/dev/null
note "$(blender --version 2>/dev/null | head -1), $(python3 --version)"

NGROK_BIN=""
if (( WITH_NGROK )); then
  step "ngrok (oficjalne repozytorium apt)"
  if ! command -v ngrok >/dev/null 2>&1 && [[ ! -x /usr/local/bin/ngrok ]]; then
    curl -sSL https://ngrok-agent.s3.amazonaws.com/ngrok.asc -o /etc/apt/trusted.gpg.d/ngrok.asc
    echo "deb https://ngrok-agent.s3.amazonaws.com bookworm main" > /etc/apt/sources.list.d/ngrok.list
    apt-get update -qq
    apt-get install -y -qq ngrok >/dev/null
  fi
  NGROK_BIN="$(command -v ngrok || echo /usr/local/bin/ngrok)"
  note "$("$NGROK_BIN" version)"
fi

# ---------------------------------------------------------------- użytkownicy i katalogi
step "Użytkownicy usług (bez sudo, bez logowania)"
getent group blender-mcp >/dev/null || groupadd --system blender-mcp
id blender-mcp &>/dev/null || useradd --system --gid blender-mcp --home-dir /var/lib/blender-mcp \
  --create-home --shell /usr/sbin/nologin blender-mcp
id blender-worker &>/dev/null || useradd --system --gid blender-mcp --home-dir /var/lib/blender-worker \
  --create-home --shell /usr/sbin/nologin blender-worker
for u in blender-mcp blender-worker; do
  for g in render video; do getent group "$g" >/dev/null && usermod -aG "$g" "$u"; done
done
chmod 700 /var/lib/blender-mcp /var/lib/blender-worker

step "Katalogi danych ($DATA)"
install -d -o blender-mcp -g blender-mcp -m 2770 "$DATA" "$DATA/assets"
install -d -o blender-worker -g blender-mcp -m 2770 "$DATA/projects" "$DATA/run" "$DATA/run/tmp"
install -d -o blender-mcp -g blender-mcp -m 2750 "$DATA/jobs"

# ---------------------------------------------------------------- kod i środowisko Pythona
step "Kod aplikacji ($APP, tylko do odczytu dla usług)"
install -d -m 755 "$APP"
rm -rf "$APP/app.new" "$APP/tests.new"
cp -r "$REPO/app" "$APP/app.new"
cp -r "$REPO/tests" "$APP/tests.new"
find "$APP/app.new" "$APP/tests.new" -name __pycache__ -prune -exec rm -rf {} +
rm -rf "$APP/app" "$APP/tests"
mv "$APP/app.new" "$APP/app"
mv "$APP/tests.new" "$APP/tests"
install -m 644 "$REPO/requirements.txt" "$APP/requirements.txt"
[[ -x $APP/venv/bin/python ]] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install --disable-pip-version-check -q -r "$APP/requirements.txt"
chown -R root:root "$APP"
chmod -R go-w "$APP"

step "Testy jednostkowe w środowisku produkcyjnym"
( cd "$APP/app" && runuser -u blender-mcp -- env PYTHONPATH="$APP/app" "$APP/venv/bin/python" -m unittest discover -s ../tests 2>&1 | tail -1 )

# ---------------------------------------------------------------- konfiguracja serwera
step "Konfiguracja ($ETC)"
install -d -m 755 "$ETC"
if [[ ! -f $ETC/server.env ]]; then
  [[ -n $DOMAIN ]] || die "pierwsza instalacja wymaga --domain <nazwa>.ngrok-free.dev"
  umask 077
  cat >"$ETC/server.env" <<EOF
# blender-remote MCP. root:root 0600 - systemd czyta plik, zanim odda uprawnienia usłudze.
BLENDER_MCP_PUBLIC_URL=https://$DOMAIN
BLENDER_MCP_ALLOWED_HOSTS=$DOMAIN
BLENDER_MCP_HOST=127.0.0.1
BLENDER_MCP_PORT=8000
BLENDER_MCP_SIGNING_KEY=$(openssl rand -hex 32)
# Klienci: nazwa:sha256(tokenu):uprawnienia (exec = execute_blender_code). Zarządzanie: ./manage.sh
BLENDER_MCP_CLIENTS=${BLENDER_MCP_CLIENTS:-}
# Przechowywanie (dni) i bezpiecznik dysku (GB):
#BLENDER_MCP_JOB_RETENTION_DAYS=7
#BLENDER_MCP_PROJECT_RETENTION_DAYS=30
#BLENDER_MCP_MIN_FREE_GB=20
EOF
  umask 022
  note "utworzono server.env dla https://$DOMAIN"
elif [[ -n $DOMAIN ]]; then
  sed -i "s|^BLENDER_MCP_PUBLIC_URL=.*|BLENDER_MCP_PUBLIC_URL=https://$DOMAIN|; s|^BLENDER_MCP_ALLOWED_HOSTS=.*|BLENDER_MCP_ALLOWED_HOSTS=$DOMAIN|" "$ETC/server.env"
  note "zaktualizowano domenę na $DOMAIN"
else
  note "server.env istnieje, bez zmian"
fi
chown root:root "$ETC/server.env"
chmod 600 "$ETC/server.env"
DOMAIN="$(sed -n 's/^BLENDER_MCP_ALLOWED_HOSTS=//p' "$ETC/server.env" | cut -d, -f1)"
CLIENTS="$(sed -n 's/^BLENDER_MCP_CLIENTS=//p' "$ETC/server.env")"

step "Domyślny silnik renderowania"
if [[ -n $ENGINE ]]; then
  echo "BLENDER_MCP_DEFAULT_ENGINE=$ENGINE" > "$ETC/worker.env"
  note "wymuszony: $ENGINE"
elif [[ ! -f $ETC/worker.env ]] && ! compgen -G "/dev/dri/renderD*" >/dev/null; then
  # Bez karty graficznej Mesa uruchamia EEVEE programowo (llvmpipe), więc próbny render by przeszedł.
  ENGINE=cycles; note "brak GPU (/dev/dri) - domyślnie cycles (CPU)"
  echo "BLENDER_MCP_DEFAULT_ENGINE=$ENGINE" > "$ETC/worker.env"
elif [[ ! -f $ETC/worker.env ]]; then
  t="$(mktemp -d)"
  chown blender-worker:blender-mcp "$t"
  cat > "$t/eevee.py" <<PY
import bpy
s = bpy.context.scene
s.render.engine = "BLENDER_EEVEE"
s.render.resolution_x = s.render.resolution_y = 64
s.render.filepath = "$t/eevee.png"
bpy.ops.render.render(write_still=True)
print("EEVEE_OK")
PY
  if runuser -u blender-worker -- env HOME=/var/lib/blender-worker timeout 300 \
       blender -b --factory-startup --python "$t/eevee.py" 2>&1 | grep -q EEVEE_OK && [[ -s $t/eevee.png ]]; then
    ENGINE=eevee; note "EEVEE działa na tej maszynie (GPU przez EGL) - domyślnie eevee"
  else
    ENGINE=cycles; note "EEVEE niedostępny - domyślnie cycles (CPU)"
  fi
  rm -rf "$t"
  echo "BLENDER_MCP_DEFAULT_ENGINE=$ENGINE" > "$ETC/worker.env"
else
  note "bez zmian: $(cat "$ETC/worker.env")"
fi
chmod 644 "$ETC/worker.env"

# ---------------------------------------------------------------- systemd i ngrok
step "Usługi systemd"
install -m 644 "$REPO/deploy/systemd/blender-mcp-worker.service" /etc/systemd/system/
install -m 644 "$REPO/deploy/systemd/blender-mcp.service" /etc/systemd/system/
NGROK_READY=0
if (( WITH_NGROK )); then
  id ngrok &>/dev/null || useradd --system --user-group --home-dir /var/lib/ngrok --no-create-home \
    --shell /usr/sbin/nologin ngrok
  install -d -m 755 /etc/ngrok
  sed "s|@DOMAIN@|$DOMAIN|" "$REPO/deploy/ngrok/ngrok.yml.template" > /etc/ngrok/ngrok.yml
  chown root:ngrok /etc/ngrok/ngrok.yml
  chmod 640 /etc/ngrok/ngrok.yml
  sed "s|/usr/local/bin/ngrok|$NGROK_BIN|" "$REPO/deploy/systemd/ngrok-blender-mcp.service" \
    > /etc/systemd/system/ngrok-blender-mcp.service
  chmod 644 /etc/systemd/system/ngrok-blender-mcp.service
  runuser -u ngrok -- "$NGROK_BIN" config check --config /etc/ngrok/ngrok.yml >/dev/null \
    || die "ngrok odrzucił /etc/ngrok/ngrok.yml"
  [[ -s /etc/ngrok/ngrok.env ]] && NGROK_READY=1
fi
(( HAVE_SYSTEMD )) && systemctl daemon-reload

if (( START )) && (( HAVE_SYSTEMD )); then
  step "Uruchamianie"
  if ss -ltnH 2>/dev/null | awk '{print $4}' | grep -qx '127.0.0.1:8000' && ! systemctl is-active -q blender-mcp; then
    die "port 127.0.0.1:8000 zajmuje inny program; zwolnij go albo ustaw BLENDER_MCP_PORT w $ETC/server.env"
  fi
  systemctl enable -q blender-mcp-worker
  systemctl restart blender-mcp-worker
  note "blender-mcp-worker: $(systemctl is-active blender-mcp-worker)"
  if [[ -n $CLIENTS ]]; then
    systemctl enable -q blender-mcp
    systemctl restart blender-mcp
    ok=0
    for _ in $(seq 1 30); do
      curl -sf -m 2 http://127.0.0.1:8000/healthz >/dev/null && { ok=1; break; }
      sleep 1
    done
    (( ok )) && note "blender-mcp: działa (127.0.0.1:8000/healthz)" \
      || note "blender-mcp NIE odpowiada - sprawdź: journalctl -u blender-mcp -n 50"
  else
    note "blender-mcp czeka na klienta: sudo ./manage.sh add-client claude-code"
  fi
  if (( WITH_NGROK )); then
    if (( NGROK_READY )); then
      systemctl enable -q ngrok-blender-mcp
      systemctl restart ngrok-blender-mcp
      note "ngrok: $(systemctl is-active ngrok-blender-mcp) -> https://$DOMAIN/mcp"
    else
      note "ngrok czeka na authtoken: sudo ./manage.sh set-ngrok-token"
    fi
  fi
elif (( ! HAVE_SYSTEMD )); then
  note "brak systemd - usługi zainstalowane, ale nie uruchomione"
fi

step "Gotowe"
note "Adres MCP:      https://$DOMAIN/mcp"
note "Stan:           sudo ./manage.sh status"
note "Klienci:        sudo ./manage.sh list-clients | add-client <nazwa> | remove-client <nazwa>"
note "Aktualizacja:   git pull && sudo ./install.sh"
