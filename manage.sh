#!/usr/bin/env bash
# blender-remote MCP: obsługa po instalacji.
#
#   sudo ./manage.sh status                         usługi, adres, dysk, klienci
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

ENV_FILE=/etc/blender-mcp/server.env
UNITS=(blender-mcp-worker blender-mcp ngrok-blender-mcp)

die() { echo "BŁĄD: $*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "uruchom przez sudo"
[[ -f $ENV_FILE ]] || die "brak $ENV_FILE - najpierw: sudo ./install.sh --domain ..."

get_clients() { sed -n 's/^BLENDER_MCP_CLIENTS=//p' "$ENV_FILE"; }
set_clients() {
  local value="$1"
  if grep -q '^BLENDER_MCP_CLIENTS=' "$ENV_FILE"; then
    sed -i "s|^BLENDER_MCP_CLIENTS=.*|BLENDER_MCP_CLIENTS=$value|" "$ENV_FILE"
  else
    echo "BLENDER_MCP_CLIENTS=$value" >> "$ENV_FILE"
  fi
}
has_client() {
  local entry
  for entry in $(get_clients | tr ',' ' '); do [[ ${entry%%:*} == "$1" ]] && return 0; done
  return 1
}
domain() { sed -n 's/^BLENDER_MCP_ALLOWED_HOSTS=//p' "$ENV_FILE" | cut -d, -f1; }
restart_server() {
  if [[ -n $(get_clients) ]]; then
    systemctl enable -q blender-mcp
    systemctl restart blender-mcp
    for _ in $(seq 1 20); do curl -sf -m 2 http://127.0.0.1:8000/healthz >/dev/null && { echo "serwer MCP działa"; return; }; sleep 1; done
    echo "serwer MCP nie odpowiada - sprawdź: sudo ./manage.sh logs server"
  else
    systemctl disable -q --now blender-mcp 2>/dev/null || true
    echo "brak klientów - serwer MCP zatrzymany"
  fi
}

cmd="${1:-status}"; shift || true
case "$cmd" in
  status)
    for u in "${UNITS[@]}"; do printf '%-20s %s\n' "$u" "$(systemctl is-active "$u" 2>/dev/null || true)"; done
    printf '%-20s %s\n' "healthz (lokalnie)" "$(curl -s -m 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/healthz || echo brak)"
    printf '%-20s %s\n' "adres MCP" "https://$(domain)/mcp"
    printf '%-20s %s\n' "dysk wolne" "$(df -h /srv/blender-mcp | awk 'NR==2{print $4" z "$2}')"
    printf '%-20s %s\n' "silnik domyślny" "$(sed -n 's/^BLENDER_MCP_DEFAULT_ENGINE=//p' /etc/blender-mcp/worker.env 2>/dev/null)"
    printf '%-20s %s\n' "klienci" "$(get_clients | tr ',' '\n' | cut -d: -f1 | paste -sd' ' -)"
    ;;
  list-clients)
    get_clients | tr ',' '\n' | awk -F: 'NF {printf "%-20s uprawnienia: %s\n", $1, ($3 == "" ? "-" : $3)}'
    ;;
  add-client)
    name="${1:-}"; shift || true
    [[ $name =~ ^[a-z0-9][a-z0-9_-]{0,31}$ ]] || die "nazwa: małe litery, cyfry, _ i -, np. claude-code"
    scopes="exec"; hash=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --no-exec) scopes=""; shift ;;
        --hash) hash="${2:-}"; shift 2 ;;
        *) die "nieznana opcja: $1" ;;
      esac
    done
    current="$(get_clients)"
    if has_client "$name"; then die "klient $name już istnieje (najpierw remove-client)"; fi
    token=""
    if [[ -z $hash ]]; then
      if [[ -t 0 ]]; then
        read -rsp "Wklej istniejący token klienta $name (Enter = wygeneruj nowy): " token; echo
      else
        IFS= read -r token || true
      fi
      generated=0
      if [[ -z $token ]]; then
        token="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"; generated=1
      fi
      hash="$(printf %s "$token" | sha256sum | cut -d' ' -f1)"
    fi
    [[ $hash =~ ^[0-9a-f]{64}$ ]] || die "--hash musi być 64 znakami hex (sha256)"
    set_clients "${current:+$current,}$name:$hash:$scopes"
    echo "dodano klienta $name (uprawnienia: ${scopes:--})"
    if [[ ${generated:-0} == 1 ]]; then
      echo
      echo "NOWY TOKEN (pokazany tylko teraz, zapisz go w menedżerze haseł):"
      echo "  $token"
      echo
      echo "Claude Code na swoim komputerze:"
      echo "  claude mcp add --scope user --transport http blender-remote https://$(domain)/mcp --header \"Authorization: Bearer $token\""
    fi
    restart_server
    ;;
  remove-client)
    name="${1:-}"
    has_client "$name" || die "nie ma klienta $name"
    kept=""
    for entry in $(get_clients | tr ',' ' '); do
      [[ ${entry%%:*} == "$name" ]] || kept="${kept:+$kept,}$entry"
    done
    set_clients "$kept"
    echo "usunięto klienta $name"
    restart_server
    ;;
  set-ngrok-token)
    if [[ -t 0 ]]; then read -rsp "Authtoken ngrok (dashboard.ngrok.com -> Your Authtoken): " tok; echo
    else IFS= read -r tok || true; fi
    [[ -n ${tok:-} ]] || die "pusty authtoken"
    install -d -m 755 /etc/ngrok
    ( umask 077; printf 'NGROK_AUTHTOKEN=%s\n' "$tok" > /etc/ngrok/ngrok.env )
    chown root:root /etc/ngrok/ngrok.env
    unset tok
    systemctl enable -q ngrok-blender-mcp
    systemctl restart ngrok-blender-mcp
    sleep 4
    echo "ngrok: $(systemctl is-active ngrok-blender-mcp) -> https://$(domain)/mcp"
    ;;
  restart)
    systemctl restart blender-mcp-worker
    restart_server
    [[ -s /etc/ngrok/ngrok.env ]] && systemctl restart ngrok-blender-mcp && echo "ngrok zrestartowany"
    ;;
  logs)
    case "${1:-server}" in
      worker) unit=blender-mcp-worker ;;
      server) unit=blender-mcp ;;
      ngrok) unit=ngrok-blender-mcp ;;
      *) die "logs worker|server|ngrok" ;;
    esac
    exec journalctl -u "$unit" -f -n 50
    ;;
  -h|--help|help) sed -n '2,15p' "$0" ;;
  *) die "nieznane polecenie: $cmd (zobacz ./manage.sh help)" ;;
esac
