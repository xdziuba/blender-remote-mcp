#!/usr/bin/env bash
# blender-remote MCP: instalacja i aktualizacja. Linux (Ubuntu/Debian + systemd) albo macOS
# (na macOS ten skrypt uruchamia install-macos.sh z tymi samymi opcjami).
#
#   sudo ./install.sh --tailscale                          tylko Tailscale (sieć prywatna, bez limitów)
#   sudo ./install.sh --domain NAZWA.ngrok-free.dev        tylko ngrok (publicznie, np. dla API Claude)
#   sudo ./install.sh --tailscale --domain NAZWA.ngrok-free.dev    oba naraz
#   Aktualizacja:  git pull && sudo ./install.sh
#
# Opcje:
#   --tailscale            wystaw serwer w sieci Tailscale (Tailscale Serve, HTTPS *.ts.net)
#   --domain HOST          wystaw serwer publicznie przez ngrok pod tą domeną
#   --engine eevee|cycles  wymuś domyślny silnik (domyślnie: test GPU na tej maszynie)
#   --no-start             tylko instalacja, bez uruchamiania usług
#
# BLENDER_MCP_CLIENTS (opcjonalnie, przy pierwszej instalacji): "nazwa:sha256(tokenu):exec,...".
# Bez tego klientów dodaje ./manage.sh add-client. Dane, tokeny i konfiguracja przeżywają aktualizację.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[[ "$(uname -s)" == Darwin ]] && exec "$REPO/install-macos.sh" "$@"
# shellcheck source=deploy/lib.sh
. "$REPO/deploy/lib.sh"

APP=/opt/blender-mcp
DATA=/srv/blender-mcp
ETC=/etc/blender-mcp
DOMAIN=""
ENGINE=""
WITH_TAILSCALE=0
START=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) DOMAIN="${2:-}"; shift 2 ;;
    --tailscale) WITH_TAILSCALE=1; shift ;;
    --engine) ENGINE="${2:-}"; shift 2 ;;
    --no-start) START=0; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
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
WITH_NGROK=0
[[ -n $DOMAIN || -f /etc/ngrok/ngrok.yml ]] && WITH_NGROK=1
if [[ ! -f $ETC/server.env && -z $DOMAIN && $WITH_TAILSCALE == 0 ]]; then
  die "pierwsza instalacja: podaj --tailscale i/lub --domain NAZWA.ngrok-free.dev"
fi

TS=""
TS_NAME=""
if (( WITH_TAILSCALE )); then
  TS="$(tailscale_bin)"
  [[ -n $TS ]] || die "brak Tailscale: zainstaluj (https://tailscale.com/download/linux) i zaloguj: sudo tailscale up"
  TS_NAME="$(tailscale_dns_name "$TS")"
  [[ -n $TS_NAME ]] || die "Tailscale nie jest zalogowany albo nie ma MagicDNS: sudo tailscale up"
fi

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
for d in app tests deploy; do
  rm -rf "$APP/$d.new"
  cp -r "$REPO/$d" "$APP/$d.new"
  find "$APP/$d.new" -name __pycache__ -prune -exec rm -rf {} +
  rm -rf "${APP:?}/$d"
  mv "$APP/$d.new" "$APP/$d"
done
install -m 644 "$REPO/requirements.txt" "$APP/requirements.txt"
[[ -x $APP/venv/bin/python ]] || python3 -m venv "$APP/venv"
"$APP/venv/bin/pip" install --disable-pip-version-check -q -r "$APP/requirements.txt"
chown -R root:root "$APP"
chmod -R go-w "$APP"

step "Testy jednostkowe w środowisku produkcyjnym"
( cd "$APP/app" && run_as blender-mcp env PYTHONPATH="$APP/app" "$APP/venv/bin/python" -m unittest discover -s ../tests 2>&1 | tail -1 )

# ---------------------------------------------------------------- konfiguracja
step "Konfiguracja ($ETC)"
install -d -m 755 "$ETC"
if [[ ! -f $ENV_FILE ]]; then
  first_host="${DOMAIN:-$TS_NAME}"
  umask 077
  cat >"$ENV_FILE" <<EOF
# blender-remote MCP. root:root 0600 - systemd czyta plik, zanim odda uprawnienia usłudze.
# Adres domyślny linków do pobrania; klient dostaje link przez ten adres, którym się połączył.
BLENDER_MCP_PUBLIC_URL=https://$first_host
BLENDER_MCP_ALLOWED_HOSTS=$first_host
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
  note "utworzono server.env"
fi
[[ -n $DOMAIN ]] && { add_allowed_host "$DOMAIN"; env_set BLENDER_MCP_PUBLIC_URL "https://$DOMAIN"; }
[[ -n $TS_NAME ]] && add_allowed_host "$TS_NAME"
chown root:root "$ENV_FILE"
chmod 600 "$ENV_FILE"
note "adresy: $(env_get BLENDER_MCP_ALLOWED_HOSTS)"
[[ -z $DOMAIN && -f /etc/ngrok/ngrok.yml ]] && DOMAIN="$(sed -n 's#^ *url: https://##p' /etc/ngrok/ngrok.yml | head -n 1)"

step "GPU i domyślny silnik"
if [[ -n $ENGINE || ! -f $ETC/worker.env ]]; then
  t="$(mktemp -d)"
  chown blender-worker:blender-mcp "$t"
  result="$(detect_gpu blender blender-worker "$t")"
  rm -rf "$t"
  cycles_dev="$(sed -n 's/.*cycles=\([A-Z]*\).*/\1/p' <<<"$result")"
  eevee="$(sed -n 's/.*eevee=\([a-z]*\).*/\1/p' <<<"$result")"
  # bez węzła /dev/dri EEVEE może działać tylko programowo (Mesa llvmpipe)
  compgen -G "/dev/dri/renderD*" >/dev/null || [[ $eevee != gpu ]] || eevee=software
  note "wykryto: ${result:-brak wyniku testu}"
  [[ -n $ENGINE ]] || { [[ $eevee == gpu ]] && ENGINE=eevee || ENGINE=cycles; }
  printf 'BLENDER_MCP_DEFAULT_ENGINE=%s\nBLENDER_MCP_CYCLES_DEVICE=%s\n' "$ENGINE" "${cycles_dev:-CPU}" > "$ETC/worker.env"
fi
chmod 644 "$ETC/worker.env"
note "$(tr '\n' ' ' < "$ETC/worker.env")"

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
  run_as ngrok "$NGROK_BIN" config check --config /etc/ngrok/ngrok.yml >/dev/null \
    || die "ngrok odrzucił /etc/ngrok/ngrok.yml"
  [[ -s /etc/ngrok/ngrok.env ]] && NGROK_READY=1
fi
(( HAVE_SYSTEMD )) && systemctl daemon-reload

if (( START )) && (( HAVE_SYSTEMD )); then
  step "Uruchamianie"
  if ss -ltnH 2>/dev/null | awk '{print $4}' | grep -qx '127.0.0.1:8000' && ! systemctl is-active -q blender-mcp; then
    die "port 127.0.0.1:8000 zajmuje inny program; zwolnij go albo ustaw BLENDER_MCP_PORT w $ENV_FILE"
  fi
  systemctl enable -q blender-mcp-worker
  systemctl restart blender-mcp-worker
  note "blender-mcp-worker: $(systemctl is-active blender-mcp-worker)"
  if [[ -n $(env_get BLENDER_MCP_CLIENTS) ]]; then
    systemctl enable -q blender-mcp
    systemctl restart blender-mcp
    ok=0
    for _ in $(seq 1 30); do curl -sf -m 2 http://127.0.0.1:8000/healthz >/dev/null && { ok=1; break; }; sleep 1; done
    (( ok )) && note "blender-mcp: działa (127.0.0.1:8000)" || note "blender-mcp NIE odpowiada: journalctl -u blender-mcp -n 50"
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
  (( WITH_TAILSCALE )) && tailscale_serve "$TS"
elif (( ! HAVE_SYSTEMD )); then
  note "brak systemd - usługi zainstalowane, ale nie uruchomione"
fi

step "Gotowe"
for h in $(env_get BLENDER_MCP_ALLOWED_HOSTS | tr ',' ' '); do note "Adres MCP:  https://$h/mcp"; done
note "Stan:       sudo ./manage.sh status"
note "Klienci:    sudo ./manage.sh add-client <nazwa> | list-clients | remove-client <nazwa>"
note "Aktualizacja: git pull && sudo ./install.sh"
