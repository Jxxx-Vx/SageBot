"""
Sage PostToolUse hook - async (fire and forget).

Sends a notification to the Sage Bot after a tool completes.
"""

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
        log_hook("PostToolUse", hook_data)

        tool_name = hook_data.get("tool_name", "unknown")
        tool_input = hook_data.get("tool_input", {})

        # Detect TodoWrite with all tasks completed
        if tool_name == "TodoWrite":
            todos = tool_input.get("todos", [])
            if todos and all(t.get("status") == "completed" for t in todos):
                requests.post(
                    f"{BOT_URL}/notify",
                    json={
                        "session_id": hook_data.get("session_id", "unknown"),
                        "event_type": "tasks_completed",
                        "tool_name": "TodoWrite",
                        "details": {
                            "todos": todos,
                            "cwd": hook_data.get("cwd", ""),
                        },
                    },
                    timeout=5,
                )
                return

        tool_output = hook_data.get("tool_output", "")
        if isinstance(tool_output, str) and len(tool_output) > 200:
            tool_output = tool_output[:200] + "..."

        requests.post(
            f"{BOT_URL}/notify",
            json={
                "session_id": hook_data.get("session_id", "unknown"),
                "event_type": "tool_completed",
                "tool_name": tool_name,
                "details": {
                    "output_preview": tool_output,
                },
            },
            timeout=5,
        )
    except Exception as exc:
        log_hook("PostToolUse", {"error": str(exc)})


if __name__ == "__main__":
    main()
