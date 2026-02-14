import json
import logging
import re
from pathlib import Path

ROOT_DIR = Path(r"C:\Users\John\Desktop\remote")
LOG_DIR = ROOT_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    filename=str(LOG_DIR / "hooks.log"),
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

logger = logging.getLogger("sage.hooks")

SENSITIVE_PATTERNS = [
    r'(?i)password[\s"\':=]+\S+',
    r'(?i)token[\s"\':=]+\S+',
    r'(?i)api[_-]?key[\s"\':=]+\S+',
    r'(?i)secret[\s"\':=]+\S+',
]


def redact(text: str) -> str:
    """Redact sensitive patterns from text."""
    for pattern in SENSITIVE_PATTERNS:
        text = re.sub(pattern, "[REDACTED]", text)
    return text


def sanitize_for_discord(text: str, max_len: int = 1024) -> str:
    """Escape markdown and truncate for Discord display."""
    if not text:
        return ""
    text = redact(text)
    for ch in ["*", "_", "`", "~", "|", ">", "#"]:
        text = text.replace(ch, "\\" + ch)
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text


def format_tool_input(tool_name: str, tool_input: dict) -> str:
    """Return a short human-readable summary of the tool input."""
    if tool_name == "Bash":
        cmd = tool_input.get("command", "")
        return sanitize_for_discord(cmd, 512)
    if tool_name in ("Write", "Edit"):
        path = tool_input.get("file_path", "unknown")
        return sanitize_for_discord(path, 512)
    if tool_name == "Read":
        return sanitize_for_discord(tool_input.get("file_path", "unknown"), 512)
    # Generic fallback
    preview = json.dumps(tool_input, indent=2)
    return sanitize_for_discord(preview, 512)


def read_stdin() -> dict:
    """Read JSON hook data from stdin."""
    import sys
    raw = sys.stdin.read()
    return json.loads(raw) if raw.strip() else {}


def log_hook(hook_name: str, data: dict) -> None:
    logger.info("%s: %s", hook_name, json.dumps(data, default=str)[:500])
