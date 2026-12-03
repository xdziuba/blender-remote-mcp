# Shared helpers for install.sh, install-macos.sh and manage.sh.
# Bash 3.2 compatible (macOS /bin/bash): no associative arrays, no ${var,,}, no mapfile.

ENV_FILE=/etc/blender-mcp/server.env
OS="$(uname -s)"

die() { echo "BŁĄD: $*" >&2; exit 1; }
step() { printf '\n== %s\n' "$*"; }
note() { printf '   %s\n' "$*"; }

# env_get KEY [file]: value of KEY=... (empty if missing)
env_get() {
  local f="${2:-$ENV_FILE}"
  [ -f "$f" ] || return 0
  sed -n "s/^$1=//p" "$f" | tail -n 1
}

# env_set KEY VALUE [file]: replace or append, in place (keeps owner and mode)
env_set() {
  local f="${3:-$ENV_FILE}" tmp
  tmp="$(mktemp)"
  if grep -q "^$1=" "$f"; then
    awk -v k="$1" -v v="$2" 'index($0, k "=") == 1 { print k "=" v; next } { print }' "$f" > "$tmp"
  else
    cat "$f" > "$tmp"
    printf '%s=%s\n' "$1" "$2" >> "$tmp"
  fi
  cat "$tmp" > "$f"
  rm -f "$tmp"
}

# add_allowed_host HOST: append to BLENDER_MCP_ALLOWED_HOSTS once
add_allowed_host() {
  local current
  current="$(env_get BLENDER_MCP_ALLOWED_HOSTS)"
  case ",$current," in *",$1,"*) return 0 ;; esac
  env_set BLENDER_MCP_ALLOWED_HOSTS "${current:+$current,}$1"
}

# run_as USER CMD...: runuser on Linux (sudo may be missing on minimal systems), sudo -u on macOS
run_as() {
  local user="$1"
  shift
  if command -v runuser >/dev/null 2>&1; then runuser -u "$user" -- "$@"; else sudo -u "$user" "$@"; fi
}

sha256_hex() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum | cut -d' ' -f1; else shasum -a 256 | cut -d' ' -f1; fi
}

# 43-character URL-safe random token
gen_token() { openssl rand -base64 32 | tr '+/' '-_' | tr -d '=\n'; }

# Path of the tailscale CLI (Linux package, Homebrew, or the macOS app), empty if none
tailscale_bin() {
  local p
  for p in "$(command -v tailscale 2>/dev/null || true)" /opt/homebrew/bin/tailscale /usr/local/bin/tailscale \
           /Applications/Tailscale.app/Contents/MacOS/Tailscale; do
    if [ -n "$p" ] && [ -x "$p" ]; then echo "$p"; return 0; fi
  done
  return 0
}

# ts_run CLI USER ARGS...: the tailscale CLI, as USER when given (the macOS app's CLI talks to the
# app of the logged-in user), otherwise as the current user (root on Linux)
ts_run() {
  local ts="$1" user="$2"
  shift 2
  if [ -n "$user" ]; then sudo -u "$user" "$ts" "$@"; else "$ts" "$@"; fi
}

# tailscale_dns_name CLI [user]: this machine's MagicDNS name without the trailing dot ("Self" comes first)
tailscale_dns_name() {
  ts_run "$1" "${2:-}" status --json 2>/dev/null | grep -m1 '"DNSName"' | sed -E 's/.*"DNSName": *"([^"]*)".*/\1/; s/\.$//'
}

# tailscale_serve CLI [user]: HTTPS on the tailnet -> http://127.0.0.1:8000, persistent (--bg)
tailscale_serve() {
  local ts="$1" user="${2:-}" out
  if ts_run "$ts" "$user" serve status 2>/dev/null | grep -q '127.0.0.1:8000'; then
    note "Tailscale Serve już przekazuje ruch do 127.0.0.1:8000"
    return 0
  fi
  out="$(ts_run "$ts" "$user" serve --bg --https=443 http://127.0.0.1:8000 2>&1)" || true
  if ts_run "$ts" "$user" serve status 2>/dev/null | grep -q '127.0.0.1:8000'; then
    note "Tailscale Serve: https://$(tailscale_dns_name "$ts" "$user")/mcp (tylko urządzenia w Twojej sieci Tailscale)"
  else
    note "Tailscale Serve się nie włączył:"
    printf '%s\n' "$out" | sed 's/^/     /'
    note "Zwykle trzeba włączyć certyfikaty HTTPS w panelu Tailscale (DNS -> HTTPS Certificates),"
    note "a potem uruchomić instalator ponownie z --tailscale."
  fi
}

# ---- services: systemd units on Linux, LaunchDaemons on macOS; short names worker|server|ngrok
svc_label() {
  if [ "$OS" = Darwin ]; then
    echo "com.webimpact.blender-mcp.$1"
  else
    case "$1" in worker) echo blender-mcp-worker ;; server) echo blender-mcp ;; ngrok) echo ngrok-blender-mcp ;; esac
  fi
}

# svc_start NAME: enable at boot and (re)start; on macOS a not-yet-loaded job is bootstrapped
svc_start() {
  local l
  l="$(svc_label "$1")"
  if [ "$OS" = Darwin ]; then
    launchctl enable "system/$l"
    if launchctl print "system/$l" >/dev/null 2>&1; then
      launchctl kickstart -k "system/$l"
    else
      launchctl bootstrap system "/Library/LaunchDaemons/$l.plist"
    fi
  else
    systemctl enable -q "$l"
    systemctl restart "$l"
  fi
}

# svc_reload NAME: like svc_start, but on macOS also re-reads a changed plist
svc_reload() {
  if [ "$OS" = Darwin ]; then
    launchctl bootout "system/$(svc_label "$1")" 2>/dev/null || true
    sleep 1
  fi
  svc_start "$1"
}

# svc_stop NAME: stop and do not start at boot
svc_stop() {
  local l
  l="$(svc_label "$1")"
  if [ "$OS" = Darwin ]; then
    launchctl bootout "system/$l" 2>/dev/null || true
    launchctl disable "system/$l" 2>/dev/null || true
  else
    systemctl disable -q --now "$l" 2>/dev/null || true
  fi
}

# svc_state NAME: active|inactive (and the raw launchd state on macOS)
svc_state() {
  local l s
  l="$(svc_label "$1")"
  if [ "$OS" = Darwin ]; then
    s="$(launchctl print "system/$l" 2>/dev/null | awk -F' = ' '/^[[:space:]]*state = /{print $2; exit}')"
    case "$s" in running) echo active ;; "") echo inactive ;; *) echo "inactive ($s)" ;; esac
  else
    systemctl is-active "$l" 2>/dev/null || true
  fi
}

svc_logs() {
  if [ "$OS" = Darwin ]; then exec tail -n 50 -f "/var/log/blender-mcp/$1.log"
  else exec journalctl -u "$(svc_label "$1")" -f -n 50; fi
}

# detect_gpu BLENDER RUN_AS_USER WORKDIR [prefix...]: prints "cycles=<dev> eevee=<gpu|software|no> renderer=<name>"
# Runs deploy/detect_gpu.py as the worker user (optionally wrapped, e.g. by sandbox-exec).
detect_gpu() {
  local blender="$1" user="$2" dir="$3" script line
  shift 3
  script="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/detect_gpu.py"
  cp "$script" "$dir/detect_gpu.py"
  chmod 644 "$dir/detect_gpu.py"
  line="$(run_as "$user" env HOME="$dir" "$@" "$blender" -b --factory-startup --python "$dir/detect_gpu.py" \
    -- "$dir/detect.png" 2>&1 | grep '^DETECT ' | tail -n 1)" || true
  printf '%s\n' "${line#DETECT }"
}
