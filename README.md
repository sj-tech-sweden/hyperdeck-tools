# HyperDeck Tools

[![CI](https://github.com/sj-tech-sweden/hyperdeck-tools/actions/workflows/ci.yml/badge.svg)](https://github.com/sj-tech-sweden/hyperdeck-tools/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/sj-tech-sweden/hyperdeck-tools)](https://github.com/sj-tech-sweden/hyperdeck-tools/releases/latest)
[![Docker](https://img.shields.io/badge/docker-ghcr.io-blue)](https://ghcr.io/sj-tech-sweden/hyperdeck-tools)

A FastAPI + frontend control panel for multi-HyperDeck workflows with:

- deck monitoring and discovery
- config management (destinations, naming template, stages)
- schedule sync via plugins
- automatic active-event selection with drift control

## Features

- Active Equipment dashboard with per-deck next event and auto-match info
- Stage-aware scheduling:
  - one global stage for all decks
  - or per-deck stage assignment
- Dynamic Event Index Mappings with:
  - in-scope filtering
  - manual row editing
  - date/time/stage support
- Plugin system for schedule ingestion
  - `gullbrannafestivalen_scraper`
  - `excel_schedule_uploader` (default Excel upload plugin)
  - See [docs/creating-plugins.md](docs/creating-plugins.md) for the plugin authoring guide

## UI Screenshot

![HyperDeck Tools UI](docs/images/hyperdeck-tools.png)

## Requirements

Python 3.12 or newer. Install the dependencies in a virtual environment:

```bash
sudo apt install python3-venv   # Debian, Ubuntu and Raspberry Pi OS
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Run

```bash
.venv/bin/python run_both.py
```

Open:

- `http://localhost:8008` for HyperDecks
- `http://localhost:8009` for Web Presenters

The page is in English or Swedish and has a dark and a light theme. Both are chosen at the
top of the page and remembered in that browser. The Swedish texts are in
`app/frontend/swedish.js`.

The first person to open the page chooses the password, so do that right after
installing. See [Password and access](#password-and-access).

## Password and access

Everyone shares one password, and one login covers both services. Until a password has
been chosen, nothing can be controlled or read. A login lasts 30 days and is renewed
each time the page is opened.

- **Change it:** use **Change password** at the top of the page. Everyone else is logged out.
- **Forgot it:** run `.venv/bin/python -m app.backend.auth` in the program folder, or
  `docker exec -it hyperdeck-tools python -m app.backend.auth`. With the macOS or Windows
  download, stop the program and delete `auth.json` in its settings folder instead.
- **Set it from outside:** set `HYPERDECK_PASSWORD`. The password can then only be changed there.

For scripts, log in once and reuse the cookie:

```bash
curl -c cookies.txt -H 'Content-Type: application/json' \
  -d '{"password": "your-password"}' http://localhost:8008/api/auth/login
curl -b cookies.txt http://localhost:8008/api/state
```

The app uses plain HTTP, so someone who can listen in on the network can read the
password. Run it on a closed network, or behind a reverse proxy with HTTPS.

## Docker

Multi-arch image available for `linux/amd64` and `linux/arm64` (Apple Silicon, Raspberry Pi, AWS Graviton).

```bash
docker run -d \
  --name hyperdeck-tools \
  --restart unless-stopped \
  --network host \
  -v hyperdeck-data:/data \
  -v /path/to/recordings:/mnt/recordings \
  ghcr.io/sj-tech-sweden/hyperdeck-tools:latest
```

- Open `http://localhost:8008` for HyperDecks and `http://localhost:8009` for Web Presenters.
- `/data` holds all settings, schedules, uploads and logs. Keep it on a volume, or they
  are lost when the container is replaced.
- Choose `/mnt/recordings` as the destination folder in the app.
- `--network host` lets **Scan network** find your devices, and works on Linux. On Docker
  Desktop, use `-p 8008:8008 -p 8009:8009` instead and add devices by IP address.

See [docs/using-the-release-workflow.md](docs/using-the-release-workflow.md) for full Docker and binary usage guide.

## Environment Variables

All configuration is optional for the operator UI. Defaults are suitable for
local development; the Stagewire integration API is opt-in via
`STAGEWIRE_INTEGRATION_TOKEN` and fails closed when it is unset.

| Variable | Default | Description |
| --- | --- | --- |
| `HYPERDECK_HOST` | `0.0.0.0` | Bind address for the web server |
| `HYPERDECK_PORT` | `8008` | Port for the web server |
| `WP_PORT` | `8009` | Port for the Web Presenter service |
| `HYPERDECK_DATA_DIR` | `app/backend` (`/data` in Docker) | Folder for settings, schedules, uploads and transfer logs |
| `HYPERDECK_RELOAD` | `false` | Auto-reload on code changes (set to `true` during development) |
| `HYPERDECK_PASSWORD` | unset (chosen in the browser) | Password for the web page and API |
| `HYPERDECK_CORS_ORIGINS` | unset | Comma-separated list of other web addresses that may call the app. Its own pages are always allowed, and `*` is ignored |
| `STAGEWIRE_INTEGRATION_TOKEN` | unset (integration disabled) | Bearer token required by `/api/integration/stagewire/*` on both services; see [docs/stagewire-integration.md](docs/stagewire-integration.md) |

### Example: development with auto-reload

```bash
HYPERDECK_RELOAD=true python run.py
```

### Example: production override

```bash
HYPERDECK_HOST=127.0.0.1 \
HYPERDECK_PORT=8008 \
HYPERDECK_CORS_ORIGINS=https://myhost.example.com \
python run.py
```

### Behind a reverse proxy

To open both services on one address, send `/api/wp/` to the Web Presenter service and
everything else to the HyperDeck service. For example, with Caddy:

```
hyperdeck.example.com {
    reverse_proxy /api/wp/* localhost:8009
    reverse_proxy localhost:8008
}
```

## Update

Run the update script to pull the latest changes and install updated dependencies:

```bash
./update.sh
```

This will:

- Stash any local changes before updating
- Pull the latest from the repository
- Install/update Python requirements. If that fails, the service is not restarted
- Restore your stashed changes
- On Linux with systemd, create the service if needed and restart it after the update
- Install the NFS mount helper, and replace the sudo rule from earlier versions if you added it
- Install USB auto-mount rules for new supported USB volumes under `/mnt/hyperdeck-usb/<UUID>`

FAT-family and NTFS volumes are mounted for the service account. POSIX filesystems
receive an access-control entry on the volume root only; existing files and
directories are not recursively changed. Existing USB drives must be unplugged
and reconnected after the first setup.

USB volumes are mounted with `nodev`, `nosuid`, and `noexec`. Unsupported
filesystems are ignored. A busy drive is not forcibly unmounted when disconnected.
The updater may prompt for `sudo` when installing the system rules or restarting
the service.

## Run as a systemd Service (Linux)

Create a service file:

```bash
sudo nano /etc/systemd/system/hyperdeck-tools.service
```

Paste the following (adjust paths and user as needed):

```ini
[Unit]
Description=HyperDeck Tools
After=network.target

[Service]
Type=simple
User=your-user
WorkingDirectory=/path/to/hyperdeck-tools
ExecStart=/path/to/hyperdeck-tools/.venv/bin/python run_both.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable hyperdeck-tools
sudo systemctl start hyperdeck-tools
```

Check status:

```bash
sudo systemctl status hyperdeck-tools
```

View logs:

```bash
journalctl -u hyperdeck-tools -f
```

## Excel Upload Plugin

Plugin name: `excel_schedule_uploader`

Use the upload panel in **Schedule** when this plugin is selected.

Bundled sample workbook:

- [templates/schedule_template.xlsx](templates/schedule_template.xlsx)

### Supported Excel format (.xlsx)

First row should contain headers. Recommended headers:

- `start_time` (example: `2026-07-15 19:30`)
- `planned_title`
- `stage`
- `id` (optional)

Also supported as alternatives:

- `title` or `event` instead of `planned_title`
- `date` + `time` instead of `start_time`
- `venue` instead of `stage`

### Example rows

| start_time | planned_title | stage | id |
| --- | --- | --- | --- |
| 2026-07-15 19:30 | Evening_Service | Main Stage | |
| 2026-07-15 21:00 | Concert | Youth Stage | |

If `id` is missing, one is generated automatically.

If you want a starting point, duplicate and edit the bundled template workbook:

- [templates/schedule_template.xlsx](templates/schedule_template.xlsx)

## Auto Event Selection

In Service Operations:

- `Automatic Event Selection`:
  - `Enabled`: active event is auto-selected from nearest in-scope event
  - `Disabled`: use manual Set Active
- `Max Time Difference (minutes)` controls drift tolerance

## Tokens

Naming template supports tokens including:

- `{deck_name}`
- `{stage}`
- `{slot_id}`
- `{planned_title}`
- `{original_base}`
- `{ext}`
- `{year}` `{month}` `{day}`

## Notes

- Schedules are saved in `schedule.json` in the data folder (see `HYPERDECK_DATA_DIR`).
- Destination folders must already exist. The app does not create them, so an unplugged
  drive is reported as an error on the deck card instead of filling the system disk.
- A recording keeps the extension `.part` until its size has been verified.
- Uploaded files are stored in `uploads/` in the data folder.
- Plugin scripts are in `app/backend/plugins/`.
- HyperDeck model fallback options are in `app/backend/model_capability_profiles.json`.

### Scoped Slate Metadata

Slate metadata is resolved at record time using:

- `global` config metadata (`config.json` -> `slate_metadata.global`)
- `per_deck` config metadata (`config.json` -> `slate_metadata.per_deck`)
- per-event metadata stored directly on each schedule event row (`slate_metadata` in `schedule.json`)

Precedence:

`global` -> `per_deck` -> `event row metadata`

Example config scope:

```json
{
  "slate_metadata": {
    "global": {
      "project name": "Summer Festival 2026",
      "director": "A. Director"
    },
    "per_deck": {
      "MainDeck": {
        "camera": "A"
      },
      "YouthDeck": {
        "camera": "B"
      }
    }
  }
}
```

Example schedule event row:

```json
{
  "id": "opening_service",
  "planned_title": "Opening Service",
  "start_time": "2026-07-15 19:30",
  "stage": "Main Stage",
  "slate_metadata": {
    "scene id": "OPN",
    "environment": "interior",
    "day night": "day"
  }
}
```

## License

[MIT](LICENSE)
