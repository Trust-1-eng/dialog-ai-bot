# DIAlog.ai — Telegram transcription & study-material bot

Production Telegram bot that transcribes audio/video and generates structured study materials (summaries, notes, transcripts, slides) using AssemblyAI Universal-2 and Google Gemini. Originally built for personal use, ran in production with real users and monitoring/alerts.

## What it does

- Accepts audio, video, YouTube/Google Drive/direct URLs.
- Transcribes via AssemblyAI Universal-2 (99 languages, speaker diarization).
- Post-processes via Gemini (2.5 Pro / 2.5 Flash):
  - Summary
  - Structured notes / study material
  - Verbatim transcript with timestamps
  - Q&A material
- Exports to TXT, PDF (Cyrillic via DejaVuSans), DOCX.
- Per-user role system (regular / admin).
- Built-in cost monitoring: tracks per-request Gemini + AssemblyAI spend, daily limits, alerts to admin chat.

## File limits

| Source | Limit |
| --- | --- |
| Telegram media | 50 MB (Bot API hard limit) |
| YouTube links | ~1 GB |
| Google Drive | up to 2 GB |
| Direct URL | ~1 GB |
| Audio duration | up to 3 hours |

## Stack

Python 3.11+ · `python-telegram-bot` · AssemblyAI REST · Google Gemini (`google-generativeai`) · `aiohttp` · `reportlab` · `python-docx` · `dotenv`.

Runs as a standard polling bot; deployment-ready as a systemd service (config not included in public repo).

## Setup

```bash
git clone https://github.com/Trust-1-eng/dialog-ai-bot.git
cd dialog-ai-bot

python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Fill in TELEGRAM_TOKEN, ASSEMBLYAI_API_KEY, GEMINI_API_KEY at minimum.

python bot.py
```

## Configuration

All secrets and IDs are loaded from `.env`. The bot will fail fast if mandatory variables (`TELEGRAM_TOKEN`, `ASSEMBLYAI_API_KEY`, `GEMINI_API_KEY`) are missing — see `config.py` → `require_env()`.

Admin-only commands check user ID against `ADMIN_USER_IDS` (comma-separated list in `.env`).

## Documentation

- [`docs/BOT_CAPABILITIES.md`](docs/BOT_CAPABILITIES.md) — feature inventory
- [`docs/FILE_LIMITS_ANALYSIS.md`](docs/FILE_LIMITS_ANALYSIS.md) — handling of large files
- [`docs/README_clean_text.md`](docs/README_clean_text.md) — text-cleanup module
- [`docs/SECURITY.md`](docs/SECURITY.md) — security notes
- [`CHANGELOG.md`](CHANGELOG.md) — release history

## Notes

- `bot.py` is a working monolith (~126 KB). A modular refactor (extracting handlers, exporters, monitoring) is the obvious next step — call it out as "in-progress" if asked.
- The public repo omits operational scripts (`monitoring_daemon*.sh`, `install_service.sh`, `cleanup_project.sh`, systemd units, internal usage-CSV exporters). Those live in a private deployment repo.

## License

MIT.
