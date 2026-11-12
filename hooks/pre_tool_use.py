"""
Sage PreToolUse hook - synchronous.

Sends an approval request to the Sage Bot and blocks until the user
approves/denies on Discord or the request times out.

Handles special tools:
  - ExitPlanMode: sends the plan to Discord, then approves by echoing the
    tool input back as updatedInput (an allow alone still shows the dialog)
  - AskUserQuestion: sends questions to Discord and answers the tool directly
    via updatedInput.answers, so Claude receives a real answer

Stdout JSON (current PreToolUse schema):
  {"hookSpecificOutput": {
     "hookEventName": "PreToolUse",
     "permissionDecision": "allow" | "deny" | "ask",
     "permissionDecisionReason": "...",       # optional
     "updatedInput": {...}                     # optional, allow only
  }}

Printing nothing (exit 0) leaves the decision to Claude Code - that is what
pause mode does.

On bot-down: defaults to allow (don't block Claude's work).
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


# Map the bot's vocabulary onto the current hook schema.
# Legacy top-level {"decision": "approve"|"block"} is deprecated for PreToolUse;
# the current form is hookSpecificOutput.permissionDecision with
# allow | deny | ask. ("approve"/"block" still map to allow/deny today, but
# emitting the current shape unlocks updatedInput, which is what lets this hook
# answer AskUserQuestion and ExitPlanMode instead of blocking them.)
_DECISION_MAP = {
    "approve": "allow",
    "allow": "allow",
    "block": "deny",
    "deny": "deny",
    "ask": "ask",
}


def respond(decision: str, reason: str = "", updated_input: dict | None = None):
    """Emit a PreToolUse decision and flush immediately (critical on Windows pipes).

    `updated_input` replaces the tool's entire input object, so callers must
    pass every field, not just the changed ones. It is only meaningful
    alongside an "allow" decision.
    """
    permission_decision = _DECISION_MAP.get(decision, "allow")

    hook_output = {
        "hookEventName": "PreToolUse",
        "permissionDecision": permission_decision,
    }
    if reason:
        hook_output["permissionDecisionReason"] = reason
    if updated_input is not None and permission_decision == "allow":
        hook_output["updatedInput"] = updated_input

    payload = {"hookSpecificOutput": hook_output}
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

        # ExitPlanMode IS in the PreToolUse matcher in settings.json, so plan
        # approvals route through Discord like any other tool. The plan dialog
        # is skipped only because the allow below carries updatedInput.

        response = requests.post(
            f"{BOT_URL}/approval",
            json=payload,
            timeout=APPROVAL_TIMEOUT + 10,
        )

        result = response.json()

        # Pause mode returns {} so Claude Code applies its own permissions.
        if not result:
            log_hook("PreToolUse", {"response": "no_decision", "note": "bot returned {}"})
            sys.exit(0)

        decision = result.get("decision", "approve")
        reason = result.get("reason", "")
        updated_input = result.get("updated_input")

        # Tools that require user interaction (AskUserQuestion, ExitPlanMode)
        # ignore a bare "allow" and still prompt locally. They run without a
        # prompt only when the allow carries updatedInput.
        if decision in ("approve", "allow"):
            if tool_name == "ExitPlanMode" and updated_input is None:
                # Echoing the input back IS the approval for this tool.
                # Drop allowedPrompts: it is deprecated and ignored, and
                # updatedInput replaces the whole object anyway.
                updated_input = {
                    k: v for k, v in tool_input.items() if k != "allowedPrompts"
                }
            elif tool_name == "AskUserQuestion" and updated_input is None:
                # No answer came back (timeout/bot issue). Fall through to a
                # normal prompt rather than allowing an unanswered question.
                log_hook("PreToolUse", {"AskUserQuestion": "no answer -> ask"})
                respond("ask", reason or "No answer received from Discord.")
                return

        log_hook(
            "PreToolUse",
            {
                "response": decision,
                "reason": reason,
                "updated_input": bool(updated_input),
            },
        )
        respond(decision, reason, updated_input)

    except requests.ConnectionError:
        log_hook("PreToolUse", {"error": "bot_unreachable", "fallback": "approve"})
        respond("approve")

    except requests.Timeout:
        # Give Claude the reason - with the current schema, a deny reason is
        # shown to Claude, so it can react instead of guessing.
        log_hook("PreToolUse", {"error": "timeout", "fallback": "deny"})
        respond(
            "deny",
            "No response from the Discord approval bot before it timed out. "
            "The user may be away; consider a different approach or ask them.",
        )

    except Exception as exc:
        log_hook("PreToolUse", {"error": str(exc), "fallback": "approve"})
        respond("approve")


if __name__ == "__main__":
    main()
