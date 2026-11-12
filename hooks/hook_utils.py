import json
import logging
import os
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Import Config from parent directory
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import Config

Config.LOG_DIR.mkdir(parents=True, exist_ok=True)

# Rotating handler: hooks.log reached 65 MB unbounded before this. Every tool
# call appends here, so it grows far faster than bot.log.
#
# delay=True so the file is only opened when something is actually logged -
# hooks run as short-lived processes many times per session.
class _SafeRotatingFileHandler(RotatingFileHandler):
    """Tolerates Windows file locks during rollover.

    Hooks run as many short-lived processes, so two can attempt a rollover at
    the same moment. Without this, one of them raises WinError 32 and the hook
    exits non-zero - which Claude Code surfaces as a hook error.
    """

    def doRollover(self):
        try:
            super().doRollover()
        except (PermissionError, OSError):
            if self.stream is None:
                try:
                    self.stream = self._open()
                except Exception:
                    pass


_hook_handler = _SafeRotatingFileHandler(
    str(Config.LOG_DIR / "hooks.log"),
    maxBytes=Config.LOG_MAX_BYTES,
    backupCount=Config.LOG_BACKUP_COUNT,
    encoding="utf-8",
    delay=True,
)
_hook_handler.setFormatter(
    logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
)

logging.basicConfig(level=logging.INFO, handlers=[_hook_handler])

logger = logging.getLogger("sage.hooks")


def redact(text: str) -> str:
    """Redact sensitive patterns from text."""
    for pattern in Config.SENSITIVE_PATTERNS:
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
    raw = sys.stdin.read()
    return json.loads(raw) if raw.strip() else {}


def log_hook(hook_name: str, data: dict) -> None:
    logger.info("%s: %s", hook_name, json.dumps(data, default=str)[:500])
