# Video Service & Zoom Post-Processing

Dockerized video service (Apache + `mod_wsgi` + Flask + PostgreSQL + `ffmpeg` worker) with Playwright video capture and Camtasia-style smooth zoom post-processing.

## Architecture

- **`web`** — Apache + `mod_wsgi` serving Flask (`web_service.py`) on port `8000` (`-> 80`).
- **`worker`** — Background worker (`worker.py`) that picks up pending zoom jobs from PostgreSQL and processes videos via `ffmpeg` (`apply_zoom.py`).
- **`db`** — PostgreSQL 16 with persistent named volume `db_data`.
- **`uploads`** — Shared Docker named volume for uploaded videos, `.zoom.json` sidecars, and processed `_zoomed.webm` files.

## Quick Start (Docker)

1. Copy `.env.example` to `.env` and adjust credentials if needed (do not commit `.env`):
   ```bash
   cp .env.example .env
   ```
2. Build and start the stack:
   ```bash
   docker compose up --build
   ```
3. Verify the API is responding:
   ```bash
   curl http://localhost:8000/videos
   ```

## Video Capture & Automatic Upload

Install local client dependencies:
```bash
py -m pip install playwright requests pytest
py -m playwright install chromium
```

Record videos from `input.csv`, upload them with `.zoom.json` sidecars, and preview processed results:
```bash
py capture_video.py --server http://localhost:8000
```

- Press **`F5`** during manual recording to toggle zoom in/out at the current cursor position (a brief green/orange ring shows the toggle state).
- Scenarios trigger zoom programmatically via `window.__zoomAt(x, y)` (or `window.zoomAt(x, y)`).
- `<video>.zoom.json` is written only when at least one zoom event was recorded.

## Standalone Zoom CLI (`apply_zoom.py`)

Preview the `ffmpeg` command without encoding:
```bash
py apply_zoom.py --video video/TechCorp_Solutions.webm --dry-run
```

Render the zoomed `.webm`:
```bash
py apply_zoom.py --video video/TechCorp_Solutions.webm
# custom ffmpeg binary path:
py apply_zoom.py --video video/TechCorp_Solutions.webm --ffmpeg /path/to/ffmpeg
```

## API Endpoints

- `POST /upload` — Upload `file`, `company_name`, and optional `sidecar` (`.zoom.json`). Creates a zoom job when a sidecar is provided.
- `GET /jobs/<id>` — Check job status and `processed_video_url`.
- `POST /jobs/<id>/process` — Manually trigger zoom processing for a job.
- `GET /get_video_url?company_name=<name>` — Get `video_url` and `processed_video_url`.
- `GET /videos` — List all videos stored in PostgreSQL.
- `GET /media/<filename>` — Stream raw or processed video.
- `GET /watch?id=<token>` — Shareable HTML5 video player page for a company's opaque token.
- `POST /watch_progress` — Record watched seconds (`> 5` s) into `companies.video_opened`.

## Shareable Video Links (`make_video_links.py`)

Set `VIDEO_LINK_SECRET` and `VIDEO_BASE_URL` in `.env` (never commit `.env`), then generate and print `/watch?id=...` links for companies that have uploaded videos:
```bash
py make_video_links.py --base-url http://localhost:8000
```
Optional flags: `--company "Rupp Test GmbH"`, `--force`.

## Tests

Unit tests (no `ffmpeg` or Docker required):
```bash
py -m pytest -v
```

Integration test (requires running Docker stack `docker compose up -d`):
```powershell
\$env:RUN_DOCKER_INTEGRATION="1"
py -m pytest -v
```