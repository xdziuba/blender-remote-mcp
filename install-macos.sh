#!/usr/bin/env bash
# blender-remote MCP na macOS (Apple Silicon): Blender natywnie z GPU (Metal), usługi przez launchd.
# Uruchamia go ./install.sh na macOS; opcje jak tam, plus:
#   --no-sandbox   Blender bez sandboxa sieciowego (gdy test pokaże, że w sandboxie nie działa,
#                  instalator i tak go wyłączy i powie dlaczego)
#
#   sudo ./install.sh --tailscale [--domain NAZWA.ngrok-free.dev]
#
# Wymaga Homebrew (https://brew.sh). Blender, Python 3.13 i ngrok instaluje przez Homebrew z konta,
# z którego wywołano sudo. Bash 3.2 (systemowy na macOS).
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/lib.sh
. "$REPO/deploy/lib.sh"

APP=/opt/blender-mcp
DATA=/opt/blender-mcp-data
HOMES=/opt/blender-mcp-home
LOGS=/var/log/blender-mcp
ETC=/etc/blender-mcp
LD=/Library/LaunchDaemons
BLENDER=/Applications/Blender.app/Contents/MacOS/Blender
GROUP=_blendermcp
U_SERVER=_blendermcp
U_WORKER=_blenderworker
U_NGROK=_ngrokmcp
DOMAIN=""
ENGINE=""
WITH_TAILSCALE=0
START=1
SANDBOX=1

while [ $# -gt 0 ]; do
  case "$1" in
    --domain) DOMAIN="${2:-}"; shift 2 ;;
    --tailscale) WITH_TAILSCALE=1; shift ;;
    --engine) ENGINE="${2:-}"; shift 2 ;;
    --no-start) START=0; shift ;;
    --no-sandbox) SANDBOX=0; shift ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) die "nieznana opcja: $1" ;;
  esac
done

[ "$(uname -s)" = Darwin ] || die "to jest instalator dla macOS"
[ "$EUID" -eq 0 ] || die "uruchom: sudo ./install.sh ..."
USER_NAME="${SUDO_USER:-}"
[ -n "$USER_NAME" ] && [ "$USER_NAME" != root ] || die "uruchom przez sudo ze swojego konta (Homebrew nie działa jako root)"
[ -z "$ENGINE" ] || [ "$ENGINE" = eevee ] || [ "$ENGINE" = cycles ] || die "--engine przyjmuje eevee albo cycles"
DOMAIN="${DOMAIN#https://}"; DOMAIN="${DOMAIN%%/*}"
WITH_NGROK=0
{ [ -n "$DOMAIN" ] || [ -f /etc/ngrok/ngrok.yml ]; } && WITH_NGROK=1
if [ ! -f "$ENV_FILE" ] && [ -z "$DOMAIN" ] && [ "$WITH_TAILSCALE" = 0 ]; then
  die "pierwsza instalacja: podaj --tailscale i/lub --domain NAZWA.ngrok-free.dev"
fi

BREW=""
for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do [ -x "$b" ] && BREW="$b" && break; done
[ -n "$BREW" ] || die "brak Homebrew: zainstaluj ze strony https://brew.sh (jako $USER_NAME) i uruchom ponownie"
brew_run() { sudo -u "$USER_NAME" -H "$BREW" "$@"; }
PREFIX="$(brew_run --prefix)"

TS=""
TS_NAME=""
TS_USER=""
if [ "$WITH_TAILSCALE" = 1 ]; then
  TS="$(tailscale_bin)"
  [ -n "$TS" ] || die "brak Tailscale: brew install tailscale && sudo brew services start tailscale && sudo tailscale up"
  # CLI aplikacji okienkowej rozmawia z aplikacją zalogowanego użytkownika; tailscaled z Homebrew działa jako root
  case "$TS" in /Applications/*) TS_USER="$USER_NAME" ;; esac
  TS_NAME="$(tailscale_dns_name "$TS" "$TS_USER")"
  [ -n "$TS_NAME" ] || die "Tailscale nie jest zalogowany albo nie ma MagicDNS (sudo tailscale up)"
fi

# ---------------------------------------------------------------- pakiety (Homebrew)
step "Pakiety (Homebrew jako $USER_NAME)"
[ -x "$BLENDER" ] || brew_run install --cask blender
# Gatekeeper: aplikacja pobrana z internetu ma atrybut quarantine i przy pierwszym uruchomieniu
# wymaga okienka "Otworzyć?". Usługa startuje po restarcie bez zalogowanego użytkownika, więc
# okienka nie ma komu pokazać i macOS odmawia ("eval requires a prompt but there is no logged in
# user"). Zdejmujemy znacznik tylko z tej, podpisanej i notaryzowanej, aplikacji.
spctl -a "/Applications/Blender.app" 2>/dev/null || die "Gatekeeper nie akceptuje podpisu Blender.app - przerwane"
xattr -dr com.apple.quarantine "/Applications/Blender.app" 2>/dev/null || true
PY="$PREFIX/bin/python3.13"
[ -x "$PY" ] || brew_run install python@3.13
note "$("$BLENDER" --version 2>/dev/null | head -1), $("$PY" --version)"
NGROK_BIN=""
if [ "$WITH_NGROK" = 1 ]; then
  NGROK_BIN="$PREFIX/bin/ngrok"
  [ -x "$NGROK_BIN" ] || brew_run install --cask ngrok
  xattr -d com.apple.quarantine "$(realpath "$NGROK_BIN")" 2>/dev/null || true  # jak wyżej, dla usługi bez logowania
  note "$("$NGROK_BIN" version)"
fi

# ---------------------------------------------------------------- użytkownicy (ukryci, bez logowania)
step "Użytkownicy usług"
free_id() {
  local used id
  used="$( (dscl . -list /Users UniqueID; dscl . -list /Groups PrimaryGroupID) | awk '{print $2}')"
  for id in $(seq 401 499); do printf '%s\n' "$used" | grep -qx "$id" || { echo "$id"; return; }; done
  die "brak wolnego UID/GID w zakresie 401-499"
}
ensure_group() {
  dscl . -read "/Groups/$1" >/dev/null 2>&1 && return 0
  local gid
  gid="$(free_id)"
  dscl . -create "/Groups/$1"
  dscl . -create "/Groups/$1" PrimaryGroupID "$gid"
  dscl . -create "/Groups/$1" RealName "$2"
  dscl . -create "/Groups/$1" Password '*'
}
ensure_user() {  # name primary-group realname
  if ! dscl . -read "/Users/$1" >/dev/null 2>&1; then
    local uid gid
    uid="$(free_id)"
    gid="$(dscl . -read "/Groups/$2" PrimaryGroupID | awk '{print $2}')"
    dscl . -create "/Users/$1"
    dscl . -create "/Users/$1" UserShell /usr/bin/false
    dscl . -create "/Users/$1" RealName "$3"
    dscl . -create "/Users/$1" UniqueID "$uid"
    dscl . -create "/Users/$1" PrimaryGroupID "$gid"
    dscl . -create "/Users/$1" NFSHomeDirectory "$HOMES/$1"
    dscl . -create "/Users/$1" Password '*'
    dscl . -create "/Users/$1" IsHidden 1
  fi
  install -d -o "$1" -g "$2" -m 700 "$HOMES/$1"
}
install -d -o root -g wheel -m 755 "$HOMES"
ensure_group "$GROUP" "blender-remote MCP"
ensure_user "$U_SERVER" "$GROUP" "blender-remote MCP server"
ensure_user "$U_WORKER" "$GROUP" "blender-remote MCP Blender worker"
dseditgroup -o edit -a "$U_WORKER" -t user "$GROUP" 2>/dev/null || true
if [ "$WITH_NGROK" = 1 ]; then
  ensure_group "$U_NGROK" "ngrok for blender-remote MCP"
  ensure_user "$U_NGROK" "$U_NGROK" "ngrok for blender-remote MCP"
fi

step "Katalogi danych ($DATA) i logi ($LOGS)"
install -d -o "$U_SERVER" -g "$GROUP" -m 2770 "$DATA" "$DATA/assets"
install -d -o "$U_WORKER" -g "$GROUP" -m 2770 "$DATA/projects" "$DATA/run" "$DATA/run/tmp"
install -d -o "$U_SERVER" -g "$GROUP" -m 2750 "$DATA/jobs"
install -d -o root -g wheel -m 755 "$LOGS"
for pair in "worker:$U_WORKER" "server:$U_SERVER" "ngrok:$U_NGROK"; do
  f="$LOGS/${pair%%:*}.log"; u="${pair#*:}"
  dscl . -read "/Users/$u" >/dev/null 2>&1 || continue
  [ -f "$f" ] || touch "$f"
  chown "$u:wheel" "$f"; chmod 640 "$f"
done
cat > /etc/newsyslog.d/blender-mcp.conf <<EOF
# logfilename                      [owner:group]       mode count size(KB) when flags
$LOGS/worker.log  $U_WORKER:wheel  640  5  10240  *  J
$LOGS/server.log  $U_SERVER:wheel  640  5  10240  *  J
$LOGS/ngrok.log   $U_NGROK:wheel   640  5  10240  *  J
EOF

# ---------------------------------------------------------------- kod i Python
step "Kod aplikacji ($APP)"
install -d -o root -g wheel -m 755 "$APP"
for d in app tests deploy; do
  rm -rf "$APP/$d.new"
  cp -R "$REPO/$d" "$APP/$d.new"
  find "$APP/$d.new" -name __pycache__ -prune -exec rm -rf {} +
  rm -rf "${APP:?}/$d"
  mv "$APP/$d.new" "$APP/$d"
done
install -m 644 "$REPO/requirements.txt" "$APP/requirements.txt"
[ -x "$APP/venv/bin/python" ] || "$PY" -m venv "$APP/venv"
"$APP/venv/bin/pip" install --disable-pip-version-check -q -r "$APP/requirements.txt"
chown -R root:wheel "$APP"
chmod -R go-w "$APP"

step "Testy jednostkowe"
( cd "$APP/app" && sudo -u "$U_SERVER" env HOME="$HOMES/$U_SERVER" PYTHONPATH="$APP/app" \
    "$APP/venv/bin/python" -m unittest discover -s ../tests 2>&1 | tail -1 )

# ---------------------------------------------------------------- konfiguracja
step "Konfiguracja ($ETC)"
install -d -o root -g wheel -m 755 "$ETC"
if [ ! -f "$ENV_FILE" ]; then
  first_host="${DOMAIN:-$TS_NAME}"
  (
    umask 077
    cat > "$ENV_FILE" <<EOF
# blender-remote MCP. Czyta go sam serwer (launchd nie ma plików środowiska), dlatego właścicielem
# jest $U_SERVER, a prawa 0600: worker Blendera (inny użytkownik) go nie odczyta.
BLENDER_MCP_PUBLIC_URL=https://$first_host
BLENDER_MCP_ALLOWED_HOSTS=$first_host
BLENDER_MCP_HOST=127.0.0.1
BLENDER_MCP_PORT=8000
BLENDER_MCP_ROOT=$DATA
BLENDER_MCP_BLENDER_BIN=$BLENDER
BLENDER_MCP_SIGNING_KEY=$(openssl rand -hex 32)
# Klienci: nazwa:sha256(tokenu):uprawnienia (exec = execute_blender_code). Zarządzanie: ./manage.sh
BLENDER_MCP_CLIENTS=${BLENDER_MCP_CLIENTS:-}
#BLENDER_MCP_JOB_RETENTION_DAYS=7
#BLENDER_MCP_PROJECT_RETENTION_DAYS=30
#BLENDER_MCP_MIN_FREE_GB=20
EOF
  )
  note "utworzono server.env"
fi
[ -n "$DOMAIN" ] && { add_allowed_host "$DOMAIN"; env_set BLENDER_MCP_PUBLIC_URL "https://$DOMAIN"; }
[ -n "$TS_NAME" ] && add_allowed_host "$TS_NAME"
chown "$U_SERVER:wheel" "$ENV_FILE"
chmod 600 "$ENV_FILE"
note "adresy: $(env_get BLENDER_MCP_ALLOWED_HOSTS)"
[ -z "$DOMAIN" ] && [ -f /etc/ngrok/ngrok.yml ] && DOMAIN="$(sed -n 's#^ *url: https://##p' /etc/ngrok/ngrok.yml | head -n 1)"

step "GPU, silnik i sandbox Blendera"
PROFILE="$APP/deploy/macos/worker.sb"
if [ -n "$ENGINE" ] || [ ! -f "$ETC/worker.env" ]; then
  t="$(mktemp -d /private/tmp/blender-mcp-detect.XXXXXX)"
  chown "$U_WORKER:$GROUP" "$t"
  plain="$(detect_gpu "$BLENDER" "$U_WORKER" "$t")"
  note "bez sandboxa:  ${plain:-brak wyniku}"
  if [ "$SANDBOX" = 1 ]; then
    if ! sandbox-exec -f "$PROFILE" /usr/bin/true 2>/dev/null; then
      SANDBOX=0; note "profil sandboxa odrzucony przez macOS - Blender bez sandboxa"
    else
      rm -f "$t/detect.png"
      boxed="$(detect_gpu "$BLENDER" "$U_WORKER" "$t" /usr/bin/sandbox-exec -f "$PROFILE")"
      note "w sandboxie:   ${boxed:-brak wyniku}"
      if [ "${boxed%% renderer=*}" != "${plain%% renderer=*}" ]; then
        SANDBOX=0; note "w sandboxie Blender działa inaczej - uruchamiam go bez sandboxa"
      elif sudo -u "$U_WORKER" sandbox-exec -f "$PROFILE" /usr/bin/curl -s -m 5 -o /dev/null https://example.com; then
        note "UWAGA: sandbox nie zablokował sieci (curl przeszedł) - zostaje, ale nie chroni"
      else
        note "sandbox działa: Blender nie ma dostępu do sieci"
      fi
    fi
  fi
  rm -rf "$t"
  cycles_dev="$(printf '%s\n' "$plain" | sed -n 's/.*cycles=\([A-Z]*\).*/\1/p')"
  eevee="$(printf '%s\n' "$plain" | sed -n 's/.*eevee=\([a-z]*\).*/\1/p')"
  if [ -z "$ENGINE" ]; then
    if [ "$eevee" = gpu ]; then ENGINE=eevee; else ENGINE=cycles; fi
  fi
  printf 'BLENDER_MCP_DEFAULT_ENGINE=%s\nBLENDER_MCP_CYCLES_DEVICE=%s\nBLENDER_MCP_SANDBOX=%s\n' \
    "$ENGINE" "${cycles_dev:-CPU}" "$SANDBOX" > "$ETC/worker.env"
fi
chmod 644 "$ETC/worker.env"
ENGINE="$(env_get BLENDER_MCP_DEFAULT_ENGINE "$ETC/worker.env")"
CYCLES_DEV="$(env_get BLENDER_MCP_CYCLES_DEVICE "$ETC/worker.env")"
SANDBOX="$(env_get BLENDER_MCP_SANDBOX "$ETC/worker.env")"
env_set BLENDER_MCP_CYCLES_DEVICE "$CYCLES_DEV"
note "silnik: $ENGINE, Cycles: $CYCLES_DEV, sandbox: $SANDBOX"

# ---------------------------------------------------------------- launchd
step "Usługi launchd"
plist_head() {  # label user group
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$1</string>
  <key>UserName</key><string>$2</string>
  <key>GroupName</key><string>$3</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>ProcessType</key><string>Interactive</string>
EOF
}
args_xml() { local a; for a in "$@"; do printf '    <string>%s</string>\n' "$a"; done; }

L_WORKER="$(svc_label worker)"
L_SERVER="$(svc_label server)"
L_NGROK="$(svc_label ngrok)"
set -- "$BLENDER" -b --factory-startup --python "$APP/app/blender_side/worker.py" -- \
  --socket "$DATA/run/worker.sock" --root "$DATA" --default-engine "$ENGINE" --cycles-device "$CYCLES_DEV"
[ "$SANDBOX" = 1 ] && set -- /usr/bin/sandbox-exec -f "$PROFILE" "$@"
{
  plist_head "$L_WORKER" "$U_WORKER" "$GROUP"
  cat <<EOF
  <key>Umask</key><integer>7</integer>
  <key>WorkingDirectory</key><string>$DATA/projects</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key><string>$HOMES/$U_WORKER</string>
    <key>BLENDER_USER_RESOURCES</key><string>$HOMES/$U_WORKER/blender</string>
  </dict>
  <key>StandardOutPath</key><string>$LOGS/worker.log</string>
  <key>StandardErrorPath</key><string>$LOGS/worker.log</string>
  <key>ProgramArguments</key>
  <array>
EOF
  args_xml "$@"
  printf '  </array>\n</dict>\n</plist>\n'
} > "$LD/$L_WORKER.plist"

{
  plist_head "$L_SERVER" "$U_SERVER" "$GROUP"
  cat <<EOF
  <key>Umask</key><integer>7</integer>
  <key>WorkingDirectory</key><string>$APP/app</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key><string>$HOMES/$U_SERVER</string>
    <key>BLENDER_USER_RESOURCES</key><string>$HOMES/$U_SERVER/blender</string>
    <key>BLENDER_MCP_ENV_FILE</key><string>$ENV_FILE</string>
    <key>PYTHONPATH</key><string>$APP/app</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
    <key>PATH</key><string>/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>StandardOutPath</key><string>$LOGS/server.log</string>
  <key>StandardErrorPath</key><string>$LOGS/server.log</string>
  <key>ProgramArguments</key>
  <array>
EOF
  args_xml "$APP/venv/bin/python" -P -m blender_remote_mcp
  printf '  </array>\n</dict>\n</plist>\n'
} > "$LD/$L_SERVER.plist"

NGROK_READY=0
if [ "$WITH_NGROK" = 1 ]; then
  install -d -o root -g wheel -m 755 /etc/ngrok
  token_line="$(grep -m1 '^  authtoken:' /etc/ngrok/ngrok.yml 2>/dev/null || true)"
  # authtoken siedzi w tym samym pliku (launchd nie ma plików środowiska); plik 0600 tylko dla $U_NGROK
  sed "s|@DOMAIN@|$DOMAIN|" "$REPO/deploy/ngrok/ngrok.yml.template" \
    | awk -v tl="$token_line" '{ print } /^agent:/ && tl != "" { print tl }' > /etc/ngrok/ngrok.yml
  chown "$U_NGROK:wheel" /etc/ngrok/ngrok.yml
  chmod 600 /etc/ngrok/ngrok.yml
  sudo -u "$U_NGROK" "$NGROK_BIN" config check --config /etc/ngrok/ngrok.yml >/dev/null || die "ngrok odrzucił /etc/ngrok/ngrok.yml"
  [ -n "$token_line" ] && NGROK_READY=1
  {
    plist_head "$L_NGROK" "$U_NGROK" "$U_NGROK"
    cat <<EOF
  <key>EnvironmentVariables</key>
  <dict><key>HOME</key><string>$HOMES/$U_NGROK</string></dict>
  <key>StandardOutPath</key><string>$LOGS/ngrok.log</string>
  <key>StandardErrorPath</key><string>$LOGS/ngrok.log</string>
  <key>ProgramArguments</key>
  <array>
EOF
    args_xml "$NGROK_BIN" start --all --config /etc/ngrok/ngrok.yml --log stdout --log-format logfmt
    printf '  </array>\n</dict>\n</plist>\n'
  } > "$LD/$L_NGROK.plist"
fi
for l in "$L_WORKER" "$L_SERVER" "$L_NGROK"; do
  [ -f "$LD/$l.plist" ] || continue
  chown root:wheel "$LD/$l.plist"; chmod 644 "$LD/$l.plist"
  plutil -lint "$LD/$l.plist" >/dev/null || die "niepoprawny plist: $LD/$l.plist"
done

if [ "$START" = 1 ]; then
  step "Uruchamianie"
  if lsof -nP -iTCP:8000 -sTCP:LISTEN >/dev/null 2>&1 && [ "$(svc_state server)" != active ]; then
    die "port 8000 zajmuje inny program; zwolnij go albo ustaw BLENDER_MCP_PORT w $ENV_FILE"
  fi
  svc_reload worker
  sleep 3
  note "worker: $(svc_state worker)"
  if [ -n "$(env_get BLENDER_MCP_CLIENTS)" ]; then
    svc_reload server
    ok=0
    for _ in $(seq 1 30); do curl -sf -m 2 http://127.0.0.1:8000/healthz >/dev/null && { ok=1; break; }; sleep 1; done
    [ "$ok" = 1 ] && note "serwer MCP: działa (127.0.0.1:8000)" || note "serwer MCP NIE odpowiada: tail -n 50 $LOGS/server.log"
  else
    svc_stop server
    note "serwer MCP czeka na klienta: sudo ./manage.sh add-client claude-code"
  fi
  if [ "$WITH_NGROK" = 1 ]; then
    if [ "$NGROK_READY" = 1 ]; then svc_reload ngrok; note "ngrok: $(svc_state ngrok) -> https://$DOMAIN/mcp"
    else note "ngrok czeka na authtoken: sudo ./manage.sh set-ngrok-token"; fi
  fi
  [ "$WITH_TAILSCALE" = 1 ] && tailscale_serve "$TS" "$TS_USER"
fi

step "Gotowe"
for h in $(env_get BLENDER_MCP_ALLOWED_HOSTS | tr ',' ' '); do note "Adres MCP:  https://$h/mcp"; done
note "Stan:       sudo ./manage.sh status"
note "Klienci:    sudo ./manage.sh add-client <nazwa> | list-clients | remove-client <nazwa>"
note "Aktualizacja: git pull && sudo ./install.sh"
note "Mac jako serwer: Ustawienia > Energia - bez usypiania i start po awarii zasilania."
