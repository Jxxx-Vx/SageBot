"""
Sage PreToolUse hook - synchronous.

Sends an approval request to the Sage Bot and blocks until the user
approves/denies on Discord or the request times out.

Handles special tools:
  - ExitPlanMode: reads plan file and sends content to Discord for review
  - AskUserQuestion: sends questions to Discord, returns user's answer as block reason

Stdout JSON: {"decision": "approve"} or {"decision": "block", "reason": "..."}
On bot-down: defaults to "approve" (don't block Claude's work).
"""

import json
import sys
import os
import glob

sys.path.insert(0, os.path.dirname(__file__))

from hook_utils import log_hook, read_stdin

from pathlib import Path

# All paths and settings come from config.py
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import Config

BOT_URL = Config.BOT_URL
APPROVAL_TIMEOUT = Config.DEFAULT_APPROVAL_TIMEOUT
GLOBAL_SETTINGS_PATH = Config.GLOBAL_SETTINGS_PATH
PLANS_DIR = Config.PLANS_DIR


def respond(decision: str, reason: str = ""):
    """Write decision to stdout and flush immediately (critical on Windows pipes)."""
    payload = {"decision": decision}
    if reason:
        payload["reason"] = reason
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def _extract_bash_commands(settings: dict) -> list:
    """Extract bare command strings from Bash(...) entries in a settings allow list."""
    allow_list = settings.get("permissions", {}).get("allow", [])
    commands = []
    for entry in allow_list:
        if entry.startswith("Bash(") and entry.endswith(")"):
            commands.append(entry[5:-1])
    return commands


def get_allowed_commands(cwd: str = "") -> list:
    """Read allowed command patterns from BOTH global and project-local settings."""
    commands = []

    # Global settings (~/.claude/settings.json)
    try:
        with open(GLOBAL_SETTINGS_PATH, "r") as f:
            commands.extend(_extract_bash_commands(json.load(f)))
    except Exception:
        pass

    # Project-local settings ({cwd}/.claude/settings.local.json)
    if cwd:
        local_path = Path(cwd) / ".claude" / "settings.local.json"
        try:
            with open(local_path, "r") as f:
                commands.extend(_extract_bash_commands(json.load(f)))
        except Exception:
            pass

    return commands


def get_latest_plan_content() -> str:
    """Read the most recently modified plan file from the plans directory."""
    try:
        plan_files = list(PLANS_DIR.glob("*.md"))
        if not plan_files:
            return "(No plan file found)"
        latest = max(plan_files, key=lambda p: p.stat().st_mtime)
        content = latest.read_text(encoding="utf-8")
        return content if content.strip() else "(Plan file is empty)"
    except Exception as exc:
        return f"(Error reading plan: {exc})"


def _is_within_cwd(file_path: str, cwd: str) -> bool:
    """Return True when file_path resolves inside cwd (case-insensitive on Windows)."""
    if not file_path or not cwd:
        return False
    try:
        file_resolved = Path(file_path).resolve()
        cwd_resolved = Path(cwd).resolve()
        file_str = str(file_resolved).lower()
        cwd_str = str(cwd_resolved).lower().rstrip("\\/")
        return file_str == cwd_str or file_str.startswith(cwd_str + os.sep.lower())
    except Exception:
        return False


def main():
    try:
        import requests
    except ImportError:
        respond("approve")
        return

    try:
        hook_data = read_stdin()
        log_hook("PreToolUse", hook_data)

        tool_name = hook_data.get("tool_name", "unknown")
        tool_input = hook_data.get("tool_input", {})

        # Keep normal project reads fast/noiseless; gate out-of-project reads via Discord.
        if tool_name == "Read":
            file_path = tool_input.get("file_path", "")
            cwd = hook_data.get("cwd", "")
            if _is_within_cwd(file_path, cwd):
                log_hook("PreToolUse", {"Read": "auto_approve_local", "file_path": file_path})
                respond("approve")
                return

        # Build the payload
        payload = {
            "session_id": hook_data.get("session_id", "unknown"),
            "tool_name": tool_name,
            "tool_input": tool_input,
            "permission_mode": hook_data.get("permission_mode", "default"),
            "allowed_commands": get_allowed_commands(hook_data.get("cwd", "")),
            "timeout": APPROVAL_TIMEOUT,
        }

        # For ExitPlanMode, include the plan content
        if tool_name == "ExitPlanMode":
            payload["plan_content"] = get_latest_plan_content()

        # ExitPlanMode is NOT in the hook matcher by default (removed to avoid issues).
        # If you want remote plan approval, add it back to the matcher and this code will handle it.

        response = requests.post(
            f"{BOT_URL}/approval",
            json=payload,
            timeout=APPROVAL_TIMEOUT + 10,
        )

        result = response.json()
        decision = result.get("decision", "approve")
        reason = result.get("reason", "")
        log_hook("PreToolUse", {"response": decision, "reason": reason})
        respond(decision, reason)

    except requests.ConnectionError:
        log_hook("PreToolUse", {"error": "bot_unreachable", "fallback": "approve"})
        respond("approve")

    except requests.Timeout:
        log_hook("PreToolUse", {"error": "timeout", "fallback": "block"})
        respond("block")

    except Exception as exc:
        log_hook("PreToolUse", {"error": str(exc), "fallback": "approve"})
        respond("approve")


if __name__ == "__main__":
    main()
