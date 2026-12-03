# blender-remote MCP

Zdalny, headless Blender jako serwer MCP (Streamable HTTP) dla Claude Code i aplikacji korzystających z Claude API (MCP Connector). Działa na **macOS** (natywnie, z GPU Metal) albo **Linuksie** (Ubuntu/Debian z systemd). Wystawiany przez **Tailscale** (sieć prywatna, bez limitów transferu) i/lub **ngrok** (publiczny adres).

```
Claude Code ──HTTPS──> Tailscale Serve (*.ts.net) ─┐
Claude API / claude.ai ──HTTPS──> ngrok ───────────┴──> 127.0.0.1:8000  serwer MCP
                                                          │ socket Unix
                                                          ▼
                                            Blender Worker (bez dostępu do sieci)
                                            + rendery w tle jako osobne procesy Blendera
```

- 27 narzędzi: projekty (sceny `.blend`), obiekty, materiały, światła, kamera, animacja, assety, `execute_blender_code`, podgląd jako obraz, rendery PNG/MP4 w tle z `job_id`, podpisane linki do pobrania (link prowadzi tą drogą, którą przyszło zapytanie, więc pobieranie przez Tailscale nie zużywa transferu ngrok).
- Bezpieczeństwo: token Bearer per klient (serwer trzyma tylko SHA-256), Blender bez sieci (Linux: systemd, macOS: sandbox-exec), usługi na osobnych użytkownikach bez uprawnień administratora.
- GPU: instalator sprawdza, co naprawdę działa (Metal na Macu, CUDA/OptiX/HIP na Linuksie, EEVEE na GPU) i ustawia domyślny silnik.
- Sprzątanie: rendery 7 dni, projekty nieużywane 30 dni, odmowa nowych renderów poniżej 20 GB wolnego miejsca.

## Którędy wystawić serwer

| | Tailscale (`--tailscale`) | ngrok (`--domain`) |
|---|---|---|
| Kto się połączy | tylko urządzenia w Twojej sieci Tailscale (Ty, zaproszeni, udostępnione maszyny) | każdy z tokenem, z internetu |
| Limity | brak udokumentowanych limitów transferu | darmowy plan: 1 GB/mies., 20 000 zapytań/mies. |
| Claude Code | tak | tak |
| claude.ai / Claude API (chmura Anthropic) | **nie** (nie widzi sieci Tailscale) | tak |

Można oba naraz. Tailscale wymaga włączonych **MagicDNS** i **HTTPS Certificates** w panelu Tailscale (zakładka DNS). Darmowy plan Tailscale Personal jest według cennika do użytku niekomercyjnego.

## Instalacja: macOS (np. Mac Studio)

Przygotowanie (raz):
1. Homebrew: polecenie ze strony https://brew.sh.
2. Tailscale jako usługa systemowa (działa od startu Maca, bez logowania):
   `brew install tailscale && sudo brew services start tailscale && sudo tailscale up`.
   Aplikacja okienkowa z tailscale.com też zadziała, ale startuje dopiero po zalogowaniu.
3. Ustawienia → Energia: bez automatycznego usypiania, start po awarii zasilania. Przy FileVault Mac po restarcie czeka na hasło, zanim cokolwiek wystartuje (planowany restart: `sudo fdesetup authrestart`).
4. Opcjonalnie dla zdalnej administracji: Ustawienia → Ogólne → Udostępnianie → Logowanie zdalne.

```bash
brew install gh && gh auth login
gh repo clone xdziuba/blender-remote-mcp && cd blender-remote-mcp
sudo ./install.sh --tailscale                       # + --domain NAZWA.ngrok-free.dev dla dostępu publicznego
sudo ./manage.sh add-client claude-code
sudo ./manage.sh status
```

Instalator (uruchamiany przez `sudo` ze zwykłego konta) instaluje przez Homebrew: Blender (`/Applications/Blender.app`), Python 3.13 i ngrok; zakłada ukrytych użytkowników `_blendermcp`, `_blenderworker`, `_ngrokmcp`; usługi launchd w `/Library/LaunchDaemons/com.webimpact.blender-mcp.*`.

## Instalacja: Linux (Ubuntu/Debian)

```bash
sudo apt install -y git gh && gh auth login
gh repo clone xdziuba/blender-remote-mcp && cd blender-remote-mcp
sudo ./install.sh --tailscale                       # i/lub --domain NAZWA.ngrok-free.dev
sudo ./manage.sh add-client claude-code
sudo ./manage.sh status
```

Do `--tailscale` Tailscale musi być zainstalowany i zalogowany (`sudo tailscale up`).

## ngrok (opcjonalnie)

Domena: `https://dashboard.ngrok.com/domains` (darmowa domena dev). Po instalacji z `--domain`:

```bash
sudo ./manage.sh set-ngrok-token        # authtoken z dashboard.ngrok.com, wpisywany niewidocznie
```

## Podłączenie Claude Code

```bash
claude mcp add --scope user --transport http blender-remote https://MASZYNA.TAILNET.ts.net/mcp \
  --header "Authorization: Bearer TWÓJ_TOKEN"
```

(albo adres ngrok). W Claude Code `/mcp` pokazuje stan połączenia. `add-client` bez wklejonego tokenu generuje nowy i wypisuje gotowe komendy.

## Obsługa

| Polecenie | Co robi |
|---|---|
| `sudo ./manage.sh status` | usługi, adresy, wolne miejsce, silnik i urządzenie Cycles, klienci |
| `sudo ./manage.sh list-clients` | klienci i uprawnienia (bez tokenów) |
| `sudo ./manage.sh add-client NAZWA [--no-exec]` | nowy dostęp (token wklejony albo wygenerowany) |
| `sudo ./manage.sh remove-client NAZWA` | odebranie dostępu |
| `sudo ./manage.sh set-ngrok-token` | authtoken ngrok |
| `sudo ./manage.sh restart` | restart usług |
| `sudo ./manage.sh logs worker\|server\|ngrok` | logi na żywo |

Aktualizacja: `git pull && sudo ./install.sh` (konfiguracja, tokeny i dane zostają). Ponowny test GPU: `sudo ./install.sh --engine eevee` albo `--engine cycles`.

Ustawienia w `/etc/blender-mcp/server.env` (po zmianie `sudo ./manage.sh restart`): `BLENDER_MCP_JOB_RETENTION_DAYS` (7), `BLENDER_MCP_PROJECT_RETENTION_DAYS` (30), `BLENDER_MCP_MIN_FREE_GB` (20), `BLENDER_MCP_PORT` (8000).

## Gdzie co leży

| | Linux | macOS |
|---|---|---|
| kod i Python | `/opt/blender-mcp` | `/opt/blender-mcp` |
| dane (projekty, rendery, assety) | `/srv/blender-mcp` | `/opt/blender-mcp-data` |
| konfiguracja i hashe tokenów | `/etc/blender-mcp/server.env` (root, 0600) | `/etc/blender-mcp/server.env` (`_blendermcp`, 0600) |
| GPU i silnik | `/etc/blender-mcp/worker.env` | `/etc/blender-mcp/worker.env` |
| ngrok | `/etc/ngrok/ngrok.yml`, token w `ngrok.env` | `/etc/ngrok/ngrok.yml` z tokenem (`_ngrokmcp`, 0600) |
| logi | `journalctl -u blender-mcp*` | `/var/log/blender-mcp/*.log` |

## Przenosiny na inny serwer

1. Na nowej maszynie instalacja z tymi samymi opcjami (`--tailscale`, ta sama domena ngrok).
2. `sudo ./manage.sh add-client claude-code` i wklej **ten sam** token: Claude Code na komputerach działa dalej bez zmian (przy Tailscale zmienia się tylko nazwa maszyny w adresie).
3. Na starej maszynie wyłącz ngrok: darmowa domena może mieć tylko jedno aktywne połączenie.

## Test end-to-end

```bash
read -rs T && BLENDER_MCP_TOKEN="$T" /opt/blender-mcp/venv/bin/python -I scripts/smoke_test.py \
  https://ADRES/mcp --render; unset T
```

## Odinstalowanie

Linux:
```bash
sudo systemctl disable --now ngrok-blender-mcp blender-mcp blender-mcp-worker
sudo rm -f /etc/systemd/system/{ngrok-blender-mcp,blender-mcp,blender-mcp-worker}.service && sudo systemctl daemon-reload
sudo rm -rf /opt/blender-mcp /srv/blender-mcp /etc/blender-mcp /etc/ngrok
sudo userdel -r blender-mcp; sudo userdel -r blender-worker; sudo userdel ngrok
```

macOS:
```bash
for s in worker server ngrok; do sudo launchctl bootout system/com.webimpact.blender-mcp.$s; done
sudo rm -f /Library/LaunchDaemons/com.webimpact.blender-mcp.*.plist /etc/newsyslog.d/blender-mcp.conf
sudo rm -rf /opt/blender-mcp /opt/blender-mcp-data /opt/blender-mcp-home /etc/blender-mcp /etc/ngrok /var/log/blender-mcp
for u in _blendermcp _blenderworker _ngrokmcp; do sudo dscl . -delete /Users/$u; done
for g in _blendermcp _ngrokmcp; do sudo dscl . -delete /Groups/$g; done
tailscale serve reset
```

Tokenów, authtokena ani plików `*.env` nigdy nie commituj (`.gitignore` je wyklucza).
