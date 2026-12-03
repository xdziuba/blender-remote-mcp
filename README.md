# blender-remote MCP

Zdalny, headless Blender jako serwer MCP (Streamable HTTP) dla Claude Code i aplikacji korzystających z Claude API (MCP Connector). Działa na serwerze Ubuntu/Debian, a publiczny adres HTTPS wystawia ngrok.

```
Claude Code / Claude API ──HTTPS──> ngrok ──> 127.0.0.1:8000  serwer MCP (blender-mcp.service)
                                                   │ socket Unix
                                                   ▼
                                       Blender Worker (blender-mcp-worker.service, bez sieci)
                                       + rendery w tle jako osobne procesy Blendera
```

- 27 narzędzi: projekty (sceny `.blend`), obiekty, materiały, światła, kamera, animacja, assety, `execute_blender_code`, podgląd jako obraz, rendery PNG/MP4 w tle z `job_id`, podpisane linki do pobrania.
- Bezpieczeństwo: token Bearer per klient (serwer trzyma tylko SHA-256), Blender bez dostępu do sieci i do `/home`, usługi na osobnych użytkownikach bez sudo, port Blendera nigdy nie jest wystawiony.
- Sprzątanie: rendery 7 dni, projekty nieużywane 30 dni, odmowa nowych renderów poniżej 20 GB wolnego miejsca.

## Instalacja na nowym serwerze

Wymagania: Ubuntu albo Debian z systemd, `sudo`, konto ngrok z domeną dev (darmowa, `https://dashboard.ngrok.com/domains`). Karta graficzna niekonieczna; instalator sam sprawdzi, czy działa EEVEE (GPU), i w razie czego ustawi Cycles na CPU.

**1. Sklonuj repo** (prywatne, więc serwer musi się zalogować do GitHuba):

```bash
sudo apt install -y git gh
gh auth login                       # albo dodaj serwerowi Deploy key (read-only) w ustawieniach repo
gh repo clone xdziuba/blender-remote-mcp
cd blender-remote-mcp
```

**2. Zainstaluj** (pakiety, Blender, ngrok, użytkownicy, usługi; można uruchamiać wielokrotnie):

```bash
sudo ./install.sh --domain TWOJA-NAZWA.ngrok-free.dev
```

**3. Authtoken ngrok** (z `https://dashboard.ngrok.com/get-started/your-authtoken`, wpisywany niewidocznie):

```bash
sudo ./manage.sh set-ngrok-token
```

**4. Dodaj klienta.** Wklej istniejący token (np. przy przenosinach z innego serwera), albo naciśnij Enter, a skrypt wygeneruje nowy i pokaże go raz razem z gotową komendą dla Claude Code:

```bash
sudo ./manage.sh add-client claude-code
sudo ./manage.sh add-client webimpact            # kolejni klienci; --no-exec = bez execute_blender_code
```

**5. Sprawdź:**

```bash
sudo ./manage.sh status
curl -s https://TWOJA-NAZWA.ngrok-free.dev/healthz     # ok
```

## Podłączenie Claude Code (na swoim komputerze)

```bash
claude mcp add --scope user --transport http blender-remote https://TWOJA-NAZWA.ngrok-free.dev/mcp \
  --header "Authorization: Bearer TWÓJ_TOKEN"
```

W Claude Code: `/mcp` pokazuje stan połączenia. W claude.ai jako własny konektor działa, jeśli konto ma sekcję „Request headers” (nagłówek `Authorization: Bearer TOKEN`).

## Aktualizacja

```bash
cd blender-remote-mcp && git pull && sudo ./install.sh
```

Dane, tokeny, domena i silnik zostają; instalator podmienia kod, uruchamia testy i restartuje usługi.

## Obsługa

| Polecenie | Co robi |
|---|---|
| `sudo ./manage.sh status` | stan usług, adres, wolne miejsce, silnik, klienci |
| `sudo ./manage.sh list-clients` | klienci i uprawnienia (bez tokenów) |
| `sudo ./manage.sh add-client NAZWA [--no-exec]` | nowy dostęp (token wklejony albo wygenerowany) |
| `sudo ./manage.sh remove-client NAZWA` | odebranie dostępu |
| `sudo ./manage.sh set-ngrok-token` | zmiana authtokena ngrok |
| `sudo ./manage.sh restart` | restart usług |
| `sudo ./manage.sh logs worker\|server\|ngrok` | logi na żywo |

Ustawienia w `/etc/blender-mcp/server.env` (po zmianie `sudo ./manage.sh restart`):

| Zmienna | Domyślnie | Znaczenie |
|---|---|---|
| `BLENDER_MCP_JOB_RETENTION_DAYS` | 7 | po ilu dniach znikają gotowe rendery |
| `BLENDER_MCP_PROJECT_RETENTION_DAYS` | 30 | po ilu dniach bez użycia znikają projekty |
| `BLENDER_MCP_MIN_FREE_GB` | 20 | poniżej tego wolnego miejsca nowe rendery są odrzucane |
| `BLENDER_MCP_PORT` | 8000 | lokalny port serwera MCP |

Domyślny silnik: `/etc/blender-mcp/worker.env` (`eevee` albo `cycles`), albo `sudo ./install.sh --engine cycles`.

## Przenosiny na inny serwer

1. Na nowym serwerze kroki 1-3 z tą samą domeną ngrok.
2. `sudo ./manage.sh add-client claude-code` i wklej **ten sam** token co wcześniej: konfiguracja Claude Code na komputerach zostaje bez zmian.
3. Stary serwer wyłącz (albo `systemctl disable --now ngrok-blender-mcp`): darmowa domena ngrok może mieć tylko jedno aktywne połączenie.

Projekty i rendery są z założenia tymczasowe i nie są przenoszone (`/srv/blender-mcp` można skopiować ręcznie).

## Gdzie co leży na serwerze

| Ścieżka | Zawartość |
|---|---|
| `/opt/blender-mcp/` | kod i środowisko Pythona (root, tylko do odczytu) |
| `/srv/blender-mcp/` | projekty, assety, rendery, socket workera |
| `/etc/blender-mcp/server.env` | konfiguracja i hashe tokenów (root, 0600) |
| `/etc/ngrok/ngrok.yml`, `/etc/ngrok/ngrok.env` | tunel i authtoken (authtoken: root, 0600) |
| `blender-mcp-worker`, `blender-mcp`, `ngrok-blender-mcp` | usługi systemd |

## Test end-to-end

```bash
read -rs T && BLENDER_MCP_TOKEN="$T" /opt/blender-mcp/venv/bin/python -I scripts/smoke_test.py \
  https://TWOJA-NAZWA.ngrok-free.dev/mcp --render; unset T
```

Tworzy projekt `smoke-test`, scenę, podgląd, render PNG i pobiera go przez podpisany link.

## Odinstalowanie

```bash
sudo systemctl disable --now ngrok-blender-mcp blender-mcp blender-mcp-worker
sudo rm -f /etc/systemd/system/{ngrok-blender-mcp,blender-mcp,blender-mcp-worker}.service && sudo systemctl daemon-reload
sudo rm -rf /opt/blender-mcp /srv/blender-mcp /etc/blender-mcp /etc/ngrok
sudo userdel -r blender-mcp; sudo userdel -r blender-worker; sudo userdel ngrok
```

Tokenów, authtokena ani plików `*.env` nigdy nie commituj (`.gitignore` je wyklucza).
