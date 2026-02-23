"""
Sage Notification hook - async.

Forwards Claude Code notifications (permission prompts, idle alerts, etc.)
to Discord.
"""

import json
import sys
import os
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hook_utils import log_hook, read_stdin
from config import Config

BOT_URL = Config.BOT_URL


def main():
    try:
        import requests
    except ImportError:
        return

    try:
        hook_data = read_stdin()
        log_hook("Notification", hook_data)

        requests.post(
            f"{BOT_URL}/notify",
            json={
                "session_id": hook_data.get("session_id", "unknown"),
                "event_type": "notification",
                "tool_name": hook_data.get("notification_type", "general"),
                "details": {
                    "type": hook_data.get("notification_type", "unknown"),
                    "message": hook_data.get("message", ""),
                },
            },
            timeout=5,
        )
    except Exception as exc:
        log_hook("Notification", {"error": str(exc)})


if __name__ == "__main__":
    main()
