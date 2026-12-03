#!/usr/bin/env bash
# blender-remote MCP: obsługa po instalacji (Linux i macOS).
#
#   sudo ./manage.sh status                         usługi, adresy, dysk, silnik, klienci
#   sudo ./manage.sh list-clients                   nazwy klientów i uprawnienia (bez tokenów)
#   sudo ./manage.sh add-client NAZWA [--no-exec] [--hash SHA256]
#        bez --hash: wklej istniejący token (niewidoczny) albo Enter = nowy token, pokazany raz;
#        token można też podać na stdin:  printf %s "$TOKEN" | sudo ./manage.sh add-client NAZWA
#        --no-exec: klient bez execute_blender_code (dowolny Python w Blenderze)
#   sudo ./manage.sh remove-client NAZWA            odbiera dostęp
#   sudo ./manage.sh set-ngrok-token                zapisuje authtoken ngrok (niewidoczny) i startuje tunel
#   sudo ./manage.sh restart                        restart wszystkich usług
#   sudo ./manage.sh logs [worker|server|ngrok]     podgląd logów na żywo
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=deploy/lib.sh
. "$REPO/deploy/lib.sh"

[ "$EUID" -eq 0 ] || die "uruchom przez sudo"
[ -f "$ENV_FILE" ] || die "brak $ENV_FILE - najpierw: sudo ./install.sh ..."

get_clients() { env_get BLENDER_MCP_CLIENTS; }
has_client() {
  local entry
  for entry in $(get_clients | tr ',' ' '); do
    if [ "${entry%%:*}" = "$1" ]; then return 0; fi
  done
  return 1
}
data_root() {
  local r
  r="$(env_get BLENDER_MCP_ROOT)"
  echo "${r:-/srv/blender-mcp}"
}
ngrok_domain() { sed -n 's#^ *url: https://##p' /etc/ngrok/ngrok.yml 2>/dev/null | head -n 1; }
restart_server() {
  if [ -z "$(get_clients)" ]; then
    svc_stop server
    echo "brak klientów - serwer MCP zatrzymany"
    return 0
  fi
  svc_start server
  for _ in $(seq 1 20); do
    if curl -sf -m 2 http://127.0.0.1:8000/healthz >/dev/null; then echo "serwer MCP działa"; return 0; fi
    sleep 1
  done
  echo "serwer MCP nie odpowiada - sprawdź: sudo ./manage.sh logs server"
}

cmd="${1:-status}"
[ $# -gt 0 ] && shift
case "$cmd" in
  status)
    for s in worker server ngrok; do printf '%-20s %s\n' "$s" "$(svc_state "$s")"; done
    printf '%-20s %s\n' "healthz (lokalnie)" "$(curl -s -m 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/healthz || echo brak)"
    for h in $(env_get BLENDER_MCP_ALLOWED_HOSTS | tr ',' ' '); do printf '%-20s %s\n' "adres MCP" "https://$h/mcp"; done
    printf '%-20s %s\n' "dysk wolne" "$(df -h "$(data_root)" | awk 'NR==2{print $4" z "$2}')"
    printf '%-20s %s\n' "silnik / Cycles" "$(env_get BLENDER_MCP_DEFAULT_ENGINE /etc/blender-mcp/worker.env) / $(env_get BLENDER_MCP_CYCLES_DEVICE /etc/blender-mcp/worker.env)"
    printf '%-20s %s\n' "klienci" "$(get_clients | tr ',' '\n' | cut -d: -f1 | paste -sd' ' -)"
    ;;
  list-clients)
    get_clients | tr ',' '\n' | awk -F: 'NF {printf "%-20s uprawnienia: %s\n", $1, ($3 == "" ? "-" : $3)}'
    ;;
  add-client)
    name="${1:-}"
    [ $# -gt 0 ] && shift
    [[ $name =~ ^[a-z0-9][a-z0-9_-]{0,31}$ ]] || die "nazwa: małe litery, cyfry, _ i -, np. claude-code"
    scopes="exec"; hash=""; token=""; generated=0
    while [ $# -gt 0 ]; do
      case "$1" in
        --no-exec) scopes=""; shift ;;
        --hash) hash="${2:-}"; shift 2 ;;
        *) die "nieznana opcja: $1" ;;
      esac
    done
    if has_client "$name"; then die "klient $name już istnieje (najpierw remove-client)"; fi
    if [ -z "$hash" ]; then
      if [ -t 0 ]; then
        read -rsp "Wklej istniejący token klienta $name (Enter = wygeneruj nowy): " token; echo
      else
        IFS= read -r token || true
      fi
      if [ -z "$token" ]; then token="$(gen_token)"; generated=1; fi
      hash="$(printf %s "$token" | sha256_hex)"
    fi
    [[ $hash =~ ^[0-9a-f]{64}$ ]] || die "--hash musi być 64 znakami hex (sha256)"
    current="$(get_clients)"
    env_set BLENDER_MCP_CLIENTS "${current:+$current,}$name:$hash:$scopes"
    echo "dodano klienta $name (uprawnienia: ${scopes:--})"
    if [ "$generated" = 1 ]; then
      echo
      echo "NOWY TOKEN (pokazany tylko teraz, zapisz go w menedżerze haseł):"
      echo "  $token"
      echo
      echo "Claude Code na swoim komputerze (jeden z adresów):"
      for h in $(env_get BLENDER_MCP_ALLOWED_HOSTS | tr ',' ' '); do
        echo "  claude mcp add --scope user --transport http blender-remote https://$h/mcp --header \"Authorization: Bearer $token\""
      done
    fi
    restart_server
    ;;
  remove-client)
    name="${1:-}"
    has_client "$name" || die "nie ma klienta $name"
    kept=""
    for entry in $(get_clients | tr ',' ' '); do
      if [ "${entry%%:*}" != "$name" ]; then kept="${kept:+$kept,}$entry"; fi
    done
    env_set BLENDER_MCP_CLIENTS "$kept"
    echo "usunięto klienta $name"
    restart_server
    ;;
  set-ngrok-token)
    [ -f /etc/ngrok/ngrok.yml ] || die "ngrok nie jest skonfigurowany: sudo ./install.sh --domain NAZWA.ngrok-free.dev"
    if [ -t 0 ]; then read -rsp "Authtoken ngrok (dashboard.ngrok.com -> Your Authtoken): " tok; echo
    else IFS= read -r tok || true; fi
    [ -n "${tok:-}" ] || die "pusty authtoken"
    if [ "$OS" = Darwin ]; then
      # launchd nie ma plików środowiska: token idzie do pliku konfiguracji (0600, tylko _ngrokmcp)
      template="$REPO/deploy/ngrok/ngrok.yml.template"
      [ -f "$template" ] || template=/opt/blender-mcp/deploy/ngrok/ngrok.yml.template
      tmp="$(mktemp)"
      sed "s|@DOMAIN@|$(ngrok_domain)|" "$template" \
        | awk -v t="$tok" '{ print } /^agent:/ { print "  authtoken: " t }' > "$tmp"
      cat "$tmp" > /etc/ngrok/ngrok.yml
      rm -f "$tmp"
    else
      ( umask 077; printf 'NGROK_AUTHTOKEN=%s\n' "$tok" > /etc/ngrok/ngrok.env )
      chown root:root /etc/ngrok/ngrok.env
    fi
    unset tok
    svc_start ngrok
    sleep 4
    echo "ngrok: $(svc_state ngrok) -> https://$(ngrok_domain)/mcp"
    ;;
  restart)
    svc_start worker
    restart_server
    if [ -f /etc/ngrok/ngrok.yml ] && [ "$(svc_state ngrok)" = active ]; then svc_start ngrok; echo "ngrok zrestartowany"; fi
    ;;
  logs)
    case "${1:-server}" in
      worker|server|ngrok) svc_logs "${1:-server}" ;;
      *) die "logs worker|server|ngrok" ;;
    esac
    ;;
  -h|--help|help) sed -n '2,15p' "$0" ;;
  *) die "nieznane polecenie: $cmd (zobacz ./manage.sh help)" ;;
esac
