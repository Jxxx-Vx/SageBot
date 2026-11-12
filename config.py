import os
from pathlib import Path
from dotenv import load_dotenv

# ROOT_DIR: Set this to your project directory if running from a different location.
# By default, it uses the directory where this config.py file lives.
ROOT_DIR = Path(__file__).resolve().parent
load_dotenv(ROOT_DIR / ".env")


class Config:
    # Project root
    ROOT_DIR = ROOT_DIR

    # Discord
    DISCORD_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "")
    DISCORD_CHANNEL_ID = int(os.getenv("DISCORD_CHANNEL_ID", "0"))

    # HTTP Server (hooks communicate with bot on this address)
    HTTP_HOST = "127.0.0.1"
    HTTP_PORT = 8765
    BOT_URL = f"http://{HTTP_HOST}:{HTTP_PORT}"

    # Log rotation (applies to both bot.log and hooks.log).
    # Caps each log family at LOG_MAX_BYTES * (LOG_BACKUP_COUNT + 1).
    LOG_MAX_BYTES = int(os.getenv("SAGE_LOG_MAX_BYTES", str(5 * 1024 * 1024)))
    LOG_BACKUP_COUNT = int(os.getenv("SAGE_LOG_BACKUP_COUNT", "3"))

    # Timeouts
    DEFAULT_APPROVAL_TIMEOUT = 300  # 5 minutes
    NOTIFICATION_TIMEOUT = 5

    # Paths
    LOG_DIR = ROOT_DIR / "logs"
    CLAUDE_DIR = Path.home() / ".claude"
    GLOBAL_SETTINGS_PATH = CLAUDE_DIR / "settings.json"
    PLANS_DIR = CLAUDE_DIR / "plans"

    # Sensitive data patterns to redact before sending to Discord
    SENSITIVE_PATTERNS = [
        r'(?i)password[\s"\':=]+\S+',
        r'(?i)token[\s"\':=]+\S+',
        r'(?i)api[_-]?key[\s"\':=]+\S+',
        r'(?i)secret[\s"\':=]+\S+',
    ]
