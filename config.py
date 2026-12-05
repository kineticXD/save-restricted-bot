import os
from dotenv import load_dotenv

# Load .env file if running locally
load_dotenv()

API_ID = int(os.environ.get("API_ID", 0))
API_HASH = os.environ.get("API_HASH", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
SESSION_STRING = os.environ.get("SESSION_STRING", "")
OWNER_ID = int(os.environ.get("OWNER_ID", 0))

# Always download + re-upload instead of trying copy_message first (1/true/yes).
# Normally not needed: protected chats are detected automatically.
FORCE_REUPLOAD = os.environ.get("FORCE_REUPLOAD", "").strip().lower() in ("1", "true", "yes")

# Optional extra cap (in MB) on files the bot will download + re-upload.
# 0 = only Telegram's own limits apply (2000 MB, or 4000 MB for Premium accounts).
MAX_FILE_MB = int(os.environ.get("MAX_FILE_MB", 0) or 0)

# Optional comma-separated list of additional authorized user IDs.
ALLOWED_USER_IDS: set[int] = {
    int(part.strip())
    for part in os.environ.get("ALLOWED_USER_IDS", "").split(",")
    if part.strip().lstrip("-").isdigit()
}
if OWNER_ID:
    ALLOWED_USER_IDS.add(OWNER_ID)

# FloodWait safety cap (seconds) before tripping circuit breaker instead of hanging.
MAX_FLOOD_SLEEP = max(10, int(os.environ.get("MAX_FLOOD_SLEEP", 120) or 120))
MAX_CONCURRENT_TRANSFERS = max(1, int(os.environ.get("MAX_CONCURRENT_TRANSFERS", 1) or 1))
LOG_FORMAT = os.environ.get("LOG_FORMAT", "text").strip().lower()
WEB_AUTH_TOKEN = os.environ.get("WEB_AUTH_TOKEN", "").strip()

# Optional Gemini AI configuration (free tier via Google AI Studio)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
GEMINI_MAX_FILE_MB = max(1, int(os.environ.get("GEMINI_MAX_FILE_MB", 45) or 45))

# Optional Groq AI configuration (ultra-fast free tier via console.groq.com)
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GROQ_MODEL = (
    os.environ.get("GROQ_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct").strip()
    or "meta-llama/llama-4-scout-17b-16e-instruct"
)
