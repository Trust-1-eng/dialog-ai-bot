"""Bot configuration. All secrets and IDs are loaded from environment.

Copy .env.example to .env and fill in real values before running.
"""

import os
from dotenv import load_dotenv

load_dotenv()

# --- API tokens -------------------------------------------------------------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
ASSEMBLYAI_API_KEY = os.getenv("ASSEMBLYAI_API_KEY")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GOOGLE_DRIVE_API_KEY = os.getenv("GOOGLE_DRIVE_API_KEY", "")

# --- Admin access -----------------------------------------------------------
# Comma-separated Telegram user IDs allowed to use admin commands.
ADMIN_USER_IDS = [
    int(x.strip()) for x in os.getenv("ADMIN_USER_IDS", "").split(",") if x.strip().isdigit()
]


def require_env() -> None:
    """Fail fast if mandatory secrets are missing."""
    missing = [
        name for name, value in {
            "TELEGRAM_TOKEN": TELEGRAM_TOKEN,
            "ASSEMBLYAI_API_KEY": ASSEMBLYAI_API_KEY,
            "GEMINI_API_KEY": GEMINI_API_KEY,
        }.items()
        if not value
    ]
    if missing:
        raise RuntimeError(
            f"Missing required environment variables: {', '.join(missing)}. "
            "Copy .env.example to .env and fill them in."
        )
