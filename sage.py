"""
Sage Bot - Discord bridge for Claude Code sessions.

Runs a Discord bot and a local HTTP server side-by-side.
Hook scripts POST to the HTTP server; the bot forwards messages
to Discord and relays button clicks back as approval decisions.

Slash commands:
  /help           - Show all available commands and descriptions
  /status         - Show bot health and pending approvals
  /logs           - Show recent hook activity
  /ace            - Toggle Ace mode (only prompt when Claude is genuinely stuck)
  /thanos         - Toggle Thanos mode (approve ALL commands without prompting)
  /verbose        - Toggle Verbose mode (detailed embeds, compact by default)
  /pause          - Toggle Pause mode (approval bridge behaves as if bot is off)
  /model          - Set Claude model (Opus/Fable/Sonnet/Haiku) for /send and Reply
  /test           - Simulate an approval request to verify the round-trip
  /clear-logs     - Clear all log files (bot.log and hook logs)
  /clear-messages - Delete all bot messages in this channel
  /usage          - Show Claude token usage from local stats (zero API cost)
  /send           - Send a command to Claude remotely
  /get-sessions   - List all sessions with summaries
  /summarize-session - Generate a local summary of one session (no Claude tokens)
  /clear-sessions - Remove empty/trivial sessions (no real conversation)
  /restart        - Restart the Discord bot
"""

import asyncio
import json
import logging
import sys
from logging.handlers import RotatingFileHandler
import os
import re
import shutil
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from aiohttp import web

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

from config import Config

LOG_DIR = Config.LOG_DIR
LOG_DIR.mkdir(parents=True, exist_ok=True)

# Rotating file handler: bot.log grew to 17 MB unbounded before this.
# 5 MB x 3 backups caps the bot's log footprint at ~20 MB.
class _SafeRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that tolerates Windows file locks.

    On Windows a rollover fails with WinError 32 if another process (a second
    bot instance, a tail, an editor) holds the log open. The stdlib handler
    raises and the log record is lost; here we keep writing to the current
    file and retry the rollover on the next record instead.
    """

    def doRollover(self):
        try:
            super().doRollover()
        except (PermissionError, OSError) as exc:
            # Reopen the base file so logging continues uninterrupted.
            if self.stream is None:
                try:
                    self.stream = self._open()
                except Exception:
                    pass
            sys.stderr.write(f"[sage] log rotation deferred: {exc}\n")


_file_handler = _SafeRotatingFileHandler(
    str(LOG_DIR / "bot.log"),
    maxBytes=Config.LOG_MAX_BYTES,
    backupCount=Config.LOG_BACKUP_COUNT,
    encoding="utf-8",
)
_file_handler.setFormatter(
    logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
)

logging.basicConfig(level=logging.INFO, handlers=[_file_handler])
logger = logging.getLogger("sage.bot")

# Also log to console when running interactively
console = logging.StreamHandler()
console.setLevel(logging.INFO)
console.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
logging.getLogger().addHandler(console)


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class ApprovalRequest:
    request_id: str
    session_id: str
    tool_name: str
    tool_input: dict
    timeout: int
    future: asyncio.Future = field(default=None)
    created_at: float = field(default_factory=time.time)

    def __post_init__(self):
        if self.future is None:
            self.future = asyncio.get_running_loop().create_future()


@dataclass
class HistoryEntry:
    timestamp: float
    session_id: str
    tool_name: str
    tool_input_preview: str
    decision: str
    decided_by: str


# ---------------------------------------------------------------------------
# Risk classification (drives embed colour so you can triage from the
# notification preview without opening Discord)
# ---------------------------------------------------------------------------

RISK_READ = "read"
RISK_WRITE = "write"
RISK_DANGER = "danger"

# Commands that mutate state outside the working tree, destroy data, or reach
# the network in a way that is hard to undo.
_DANGEROUS_BASH = (
    r"\brm\s+-[a-zA-Z]*[rf]",      # rm -rf / rm -f
    r"\brmdir\b",
    r"\bdel\s+/[a-zA-Z]",           # Windows del /q /s
    r"\bgit\s+push\b",
    r"\bgit\s+reset\s+--hard\b",
    r"\bgit\s+clean\b",
    r"\bgit\s+checkout\s+--\b",
    r"\bdd\s+if=",
    r"\bmkfs\b",
    r"\bchmod\s+-R\b",
    r"\bchown\s+-R\b",
    r"\bcurl\b.*\|\s*(ba)?sh",      # curl ... | sh
    r"\bwget\b.*\|\s*(ba)?sh",
    r"\bnpm\s+publish\b",
    r"\bpip\s+install\b",
    r"\bshutdown\b",
    r"\breboot\b",
    r"\bkill\s+-9\b",
    r"\btaskkill\b",
    r"\bformat\b",
    r"\bdrop\s+(table|database)\b",
    r">\s*/dev/sd",
)

_DANGEROUS_BASH_RE = re.compile("|".join(_DANGEROUS_BASH), re.IGNORECASE)

# Read-only tools and read-only shell verbs.
_READONLY_TOOLS = {"Read", "Grep", "Glob", "WebSearch", "WebFetch", "NotebookRead"}
_WRITE_TOOLS = {"Write", "Edit", "NotebookEdit", "MultiEdit"}

_READONLY_BASH_PREFIXES = (
    "ls", "dir", "cat", "head", "tail", "grep", "rg", "find", "which", "where",
    "echo", "pwd", "whoami", "date", "wc", "sort", "uniq", "diff", "stat",
    "tree", "du", "df", "ps", "env", "printenv", "type", "file", "sed -n",
    "git status", "git log", "git diff", "git show", "git branch", "git remote",
    "curl -s", "python --version", "node --version", "npm ls", "pip list",
)


def classify_risk(tool_name: str, tool_input: dict) -> str:
    """Return RISK_READ / RISK_WRITE / RISK_DANGER for a tool call.

    Used for embed colour only - it never changes whether approval is required.
    Unknown tools default to RISK_WRITE (amber) rather than green, so an
    unrecognised tool is never visually downplayed.
    """
    if tool_name in _READONLY_TOOLS:
        return RISK_READ
    if tool_name in _WRITE_TOOLS:
        return RISK_WRITE

    if tool_name == "Bash":
        cmd = (tool_input.get("command") or "").strip()
        if _DANGEROUS_BASH_RE.search(cmd):
            return RISK_DANGER
        lowered = cmd.lower().lstrip("( ")
        for prefix in _READONLY_BASH_PREFIXES:
            if lowered.startswith(prefix):
                # A read-only verb piped/chained into something else is no
                # longer read-only.
                if not re.search(r"[|;&>]|\$\(|`", cmd):
                    return RISK_READ
                break
        return RISK_WRITE

    if tool_name in ("AskUserQuestion", "ExitPlanMode"):
        return RISK_READ

    return RISK_WRITE


def risk_color(risk: str) -> discord.Color:
    if risk == RISK_READ:
        return discord.Color.green()
    if risk == RISK_DANGER:
        return discord.Color.red()
    return discord.Color.gold()


def risk_emoji(risk: str) -> str:
    if risk == RISK_READ:
        return "\U0001f7e2"   # green circle
    if risk == RISK_DANGER:
        return "\U0001f534"   # red circle
    return "\U0001f7e1"       # yellow circle


def build_allow_pattern(tool_name: str, tool_input: dict) -> str | None:
    """Build a settings.json permission pattern for 'Always allow'.

    Bash patterns are deliberately narrow: the first two tokens plus ':*'
    (e.g. 'npm test' -> 'Bash(npm test:*)'). Returns None when no safe
    generalisation exists, in which case the button is not offered.
    """
    if tool_name == "Bash":
        cmd = (tool_input.get("command") or "").strip()
        if not cmd:
            return None
        # Never generalise a command we classify as dangerous.
        if _DANGEROUS_BASH_RE.search(cmd):
            return None
        # Refuse to generalise compound commands - the pattern would cover
        # far more than what was shown on screen.
        if re.search(r"[|;&]|\$\(|`|\n", cmd):
            return None
        tokens = cmd.split()
        if not tokens:
            return None
        # Use two tokens for subcommand-style tools, one otherwise.
        if len(tokens) >= 2 and not tokens[1].startswith("-"):
            base = f"{tokens[0]} {tokens[1]}"
        else:
            base = tokens[0]
        return f"Bash({base}:*)"

    # Read-only tools generalise safely to the whole tool.
    if tool_name in _READONLY_TOOLS:
        return tool_name

    # File-writing tools are scoped to the directory that was actually shown,
    # so one tap can never authorise writes across the entire project.
    if tool_name in _WRITE_TOOLS:
        raw_path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        if not raw_path:
            return None
        try:
            parent = Path(raw_path).parent.as_posix()
        except Exception:
            return None
        if not parent or parent == ".":
            return None
        return f"{tool_name}({parent}/**)"

    return None


# ---------------------------------------------------------------------------
# Discord UI
# ---------------------------------------------------------------------------


class ApprovalView(discord.ui.View):
    """Approve / Deny / Always-allow buttons attached to an approval embed."""

    def __init__(
        self,
        request_id: str,
        bridge: "SageBridge",
        timeout_seconds: int,
        allow_pattern: str | None = None,
        cwd: str = "",
    ):
        super().__init__(timeout=timeout_seconds)
        self.request_id = request_id
        self.bridge = bridge
        self.allow_pattern = allow_pattern
        self.cwd = cwd
        self.message: discord.Message | None = None  # Set after sending

        # Only offer "Always allow" when we could build a safe pattern and we
        # know which project's settings file to write it to.
        if allow_pattern and cwd:
            btn = discord.ui.Button(
                label="Always allow",
                style=discord.ButtonStyle.secondary,
                emoji="\U0001f511",
            )
            btn.callback = self._always_allow
            self.add_item(btn)

    async def _always_allow(self, interaction: discord.Interaction):
        """Persist the pattern to the project's settings.local.json, then approve."""
        ok, detail = self.bridge.add_allow_pattern(self.cwd, self.allow_pattern)
        if not ok:
            await self._resolve(
                interaction,
                "approve",
                note=f"⚠️ rule not saved ({detail}) - approved this call only",
            )
            return
        await self._resolve(
            interaction,
            "approve",
            note=f"\U0001f511 always allow `{self.allow_pattern}`",
        )

    async def _resolve(self, interaction: discord.Interaction, decision: str, note: str = ""):
        req = self.bridge.pending.get(self.request_id)
        if req is None or req.future.done():
            await interaction.response.edit_message(
                content="This request has already been resolved.", view=None
            )
            return

        label = "APPROVED" if decision == "approve" else "DENIED"
        color = "\u2705" if decision == "approve" else "\u274c"
        req.future.set_result(decision)

        # Update stats
        self.bridge.last_activity = time.time()
        if decision == "approve":
            self.bridge.approval_stats["approved"] += 1
            self.bridge.last_approved_session = req.session_id
        else:
            self.bridge.approval_stats["denied"] += 1

        # Record in history
        self.bridge.history.append(HistoryEntry(
            timestamp=time.time(),
            session_id=req.session_id,
            tool_name=req.tool_name,
            tool_input_preview=self.bridge._format_input(req.tool_name, req.tool_input)[:100],
            decision=decision,
            decided_by=interaction.user.display_name,
        ))

        content = f"{color} **{label}** by {interaction.user.display_name}"
        if note:
            content += f"\n{note}"
        await interaction.response.edit_message(
            content=content,
            embed=None,
            view=None,
        )
        logger.info(
            "Approval %s: %s by %s%s",
            self.request_id,
            decision,
            interaction.user,
            f" [{note}]" if note else "",
        )

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success, emoji="\u2705")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._resolve(interaction, "approve")

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.danger, emoji="\u274c")
    async def deny(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._resolve(interaction, "block")

    async def on_timeout(self):
        req = self.bridge.pending.get(self.request_id)
        if req and not req.future.done():
            req.future.set_result("block")
            self.bridge.approval_stats["timeout"] += 1
            self.bridge.history.append(HistoryEntry(
                timestamp=time.time(),
                session_id=req.session_id,
                tool_name=req.tool_name,
                tool_input_preview=self.bridge._format_input(req.tool_name, req.tool_input)[:100],
                decision="block",
                decided_by="timeout",
            ))
            logger.info("Approval %s timed out -> block", self.request_id)

            # Only show timeout embed if not already resolved
            if self.message:
                try:
                    timeout_embed = discord.Embed(
                        title="\u23f0 Request Timed Out",
                        description=f"**{req.tool_name if req else 'Unknown'}** approval expired after {self.timeout:.0f}s",
                        color=discord.Color.dark_grey(),
                    )
                    await self.message.edit(embed=timeout_embed, view=None)
                except Exception:
                    pass


class QuestionView(discord.ui.View):
    """Dynamic option buttons for AskUserQuestion tool."""

    def __init__(self, request_id: str, bridge: "SageBridge", questions: list, timeout_seconds: int):
        super().__init__(timeout=timeout_seconds)
        self.request_id = request_id
        self.bridge = bridge
        self.questions = questions
        # Each entry is a LIST of selections so multiSelect questions can hold
        # more than one. Single-select questions keep exactly one entry.
        self.answers: dict[int, list[dict]] = {}
        self.message: discord.Message | None = None  # Set after sending
        self._option_buttons: dict[tuple[int, int], discord.ui.Button] = {}
        self._submit_btn: discord.ui.Button | None = None

        self.has_multi = any(q.get("multiSelect") for q in questions)

        # Build buttons for all options across all questions
        for q_idx, question in enumerate(questions):
            options = question.get("options", [])
            multi = bool(question.get("multiSelect"))
            for opt_idx, option in enumerate(options):
                label = option.get("label", f"Option {opt_idx + 1}")
                # Truncate label to Discord's 80 char limit
                if len(label) > 40:
                    label = label[:37] + "..."
                button = discord.ui.Button(
                    label=label,
                    style=discord.ButtonStyle.primary,
                    custom_id=f"q{q_idx}_opt{opt_idx}",
                    row=min(q_idx, 3),  # Discord max 5 rows (0-4)
                )
                option_id = option.get("id", f"opt_{opt_idx}")
                button.callback = self._make_callback(
                    q_idx, opt_idx, label, option_id, multi
                )
                self._option_buttons[(q_idx, opt_idx)] = button
                self.add_item(button)

        # Multi-select needs an explicit submit: tapping an option toggles it
        # rather than finishing, so there has to be a way to say "done".
        if self.has_multi:
            submit_btn = discord.ui.Button(
                label="Submit",
                style=discord.ButtonStyle.success,
                custom_id="ctrl_submit",
                row=4,
            )
            submit_btn.callback = self._submit_callback
            self._submit_btn = submit_btn
            self.add_item(submit_btn)

        # Bot-level control buttons (always present, last row)
        retry_btn = discord.ui.Button(
            label="Try Again",
            style=discord.ButtonStyle.secondary,
            custom_id="ctrl_retry",
            row=4,
        )
        retry_btn.callback = self._retry_callback
        self.add_item(retry_btn)

        stop_btn = discord.ui.Button(
            label="Stop",
            style=discord.ButtonStyle.danger,
            custom_id="ctrl_stop",
            row=4,
        )
        stop_btn.callback = self._stop_callback
        self.add_item(stop_btn)

    def _make_callback(
        self, q_idx: int, opt_idx: int, label: str, option_id: str, multi: bool = False
    ):
        async def callback(interaction: discord.Interaction):
            selection = {
                "question_index": q_idx,
                "option_index": opt_idx,
                "option_id": option_id,
                "label": label,
            }
            current = self.answers.setdefault(q_idx, [])

            if multi:
                # Toggle: tapping a selected option removes it.
                existing = next(
                    (s for s in current if s["option_index"] == opt_idx), None
                )
                if existing:
                    current.remove(existing)
                else:
                    current.append(selection)
                if not current:
                    self.answers.pop(q_idx, None)
                self._refresh_styles()
                await interaction.response.edit_message(
                    content=self._progress_text(), view=self
                )
                return

            # Single-select: replace, and resolve once every question is done.
            self.answers[q_idx] = [selection]
            if self._all_answered():
                await self._resolve(interaction)
            else:
                self._refresh_styles()
                await interaction.response.edit_message(
                    content=self._progress_text(), view=self
                )

        return callback

    def _all_answered(self) -> bool:
        return all(self.answers.get(i) for i in range(len(self.questions)))

    def _refresh_styles(self):
        """Green = selected, blurple = not. Makes multi-select state visible."""
        for (q_idx, opt_idx), button in self._option_buttons.items():
            chosen = any(
                s["option_index"] == opt_idx for s in self.answers.get(q_idx, [])
            )
            button.style = (
                discord.ButtonStyle.success if chosen else discord.ButtonStyle.primary
            )
        if self._submit_btn is not None:
            # Can't submit until every question has at least one selection.
            self._submit_btn.disabled = not self._all_answered()

    def _progress_text(self) -> str:
        lines = []
        for idx, question in enumerate(self.questions):
            picks = self.answers.get(idx, [])
            header = question.get("header") or f"Q{idx + 1}"
            if picks:
                lines.append(f"**{header}:** " + ", ".join(p["label"] for p in picks))
            else:
                lines.append(f"**{header}:** _(not answered)_")
        if self.has_multi and not self._all_answered():
            lines.append("\nSelect at least one option per question, then **Submit**.")
        elif self.has_multi:
            lines.append("\nTap **Submit** when finished.")
        return "\n".join(lines)

    async def _submit_callback(self, interaction: discord.Interaction):
        """Finish a multi-select question set."""
        if not self._all_answered():
            await interaction.response.edit_message(
                content=self._progress_text(), view=self
            )
            return
        await self._resolve(interaction)

    async def _retry_callback(self, interaction: discord.Interaction):
        """User wants Claude to try again / re-think."""
        req = self.bridge.pending.get(self.request_id)
        if req is None or req.future.done():
            await interaction.response.edit_message(content="Already resolved.", view=None)
            return
        # Answer all questions with compact control decision
        for q_idx in range(len(self.questions)):
            self.answers[q_idx] = [{
                "question_index": q_idx,
                "control": "retry",
            }]
        await self._resolve(interaction)

    async def _stop_callback(self, interaction: discord.Interaction):
        """User wants Claude to stop the current task."""
        req = self.bridge.pending.get(self.request_id)
        if req is None or req.future.done():
            await interaction.response.edit_message(content="Already resolved.", view=None)
            return
        for q_idx in range(len(self.questions)):
            self.answers[q_idx] = [{
                "question_index": q_idx,
                "control": "stop",
            }]
        await self._resolve(interaction)

    async def _resolve(self, interaction: discord.Interaction):
        req = self.bridge.pending.get(self.request_id)
        if req is None or req.future.done():
            await interaction.response.edit_message(
                content="This question has already been resolved.", view=None
            )
            return

        compact_answers: list[dict] = []
        display_lines: list[str] = []
        for q_idx in range(len(self.questions)):
            selections = self.answers.get(q_idx) or []

            if not selections:
                compact_answers.append({
                    "question_index": q_idx,
                    "question_id": f"q{q_idx}",
                    "answer_type": "option",
                    "option_index": None,
                    "option_id": None,
                    "label": None,
                })
                display_lines.append(f"Q{q_idx + 1}: (not answered)")
                continue

            # One compact entry per selection, so multiSelect questions carry
            # every chosen label through to the answers map.
            for selection in selections:
                compact = {
                    "question_index": q_idx,
                    "question_id": f"q{q_idx}",
                }
                control = selection.get("control")
                if control:
                    compact["answer_type"] = "control"
                    compact["control"] = control
                else:
                    compact["answer_type"] = "option"
                    compact["option_index"] = selection.get("option_index")
                    compact["option_id"] = selection.get("option_id")
                    compact["label"] = selection.get("label")
                compact_answers.append(compact)

            first = selections[0]
            if first.get("control"):
                display_lines.append(f"Q{q_idx + 1}: {first['control']}")
            else:
                labels = ", ".join(s.get("label", "?") for s in selections)
                display_lines.append(f"Q{q_idx + 1}: {labels}")

        req.future.set_result(("answered", compact_answers))

        self.bridge.history.append(HistoryEntry(
            timestamp=time.time(),
            session_id=req.session_id,
            tool_name=req.tool_name,
            tool_input_preview="AskUserQuestion",
            decision="answered",
            decided_by=interaction.user.display_name,
        ))

        await interaction.response.edit_message(
            content=f"\U0001f4ac **ANSWERED** by {interaction.user.display_name}\n" + "\n".join(display_lines),
            embed=None,
            view=None,
        )
        logger.info("Question %s answered by %s", self.request_id, interaction.user)

    async def on_timeout(self):
        req = self.bridge.pending.get(self.request_id)
        if req and not req.future.done():
            req.future.set_result(("timeout", []))
            logger.info("Question %s timed out", self.request_id)

            # Only show timeout embed if not already resolved
            if self.message:
                try:
                    timeout_embed = discord.Embed(
                        title="\u23f0 Question Timed Out",
                        description=f"Question expired after {self.timeout:.0f}s",
                        color=discord.Color.dark_grey(),
                    )
                    await self.message.edit(embed=timeout_embed, view=None)
                except Exception:
                    pass


class ReplyModal(discord.ui.Modal, title="Reply to Claude"):
    """Text input modal that sends a follow-up message via /send logic."""

    message = discord.ui.TextInput(
        label="Message",
        style=discord.TextStyle.paragraph,
        placeholder="Type your reply to Claude...",
        required=True,
        max_length=2000,
    )

    def __init__(self, bridge: "SageBridge", session_id: str | None, session_cwd: str):
        super().__init__()
        self.bridge = bridge
        self.session_id = session_id
        self.session_cwd = session_cwd

    async def on_submit(self, interaction: discord.Interaction):
        msg = self.message.value.strip()
        if not msg:
            await interaction.response.send_message("Empty message, nothing sent.")
            return

        # Track as last send session
        if self.session_id:
            self.bridge.last_send_session = self.session_id

        claude_exec = self.bridge._get_claude_executable()
        if not claude_exec:
            await interaction.response.send_message(
                "Claude CLI not found. Add it to PATH or set `CLAUDE_BIN` in your environment."
            )
            return

        # Build safe argument list (no shell interpolation).
        claude_args = [claude_exec]
        if self.bridge.claude_model:
            claude_args.extend(["--model", self.bridge.claude_model])
        if self.session_id:
            claude_args.extend(["--resume", self.session_id])
            session_info = f"Resuming: `{self.session_id[:12]}`"
        else:
            session_info = "New session"
        claude_args.extend([
            "-p",
            "--output-format", "stream-json",
            "--include-partial-messages",
            "--verbose",
        ])
        claude_args.append(msg)

        display_msg = self.bridge._redact_sensitive_text(msg)
        await interaction.response.send_message(
            f"\U0001f4e4 Sending reply to Claude...\n{session_info}\n```\n{display_msg}\n```"
        )

        bridge = self.bridge
        cwd = self.session_cwd

        session_id = self.session_id

        async def run_and_report():
            nonlocal session_id
            process = None
            try:
                CREATE_NO_WINDOW = 0x08000000
                process = await asyncio.create_subprocess_exec(
                    *claude_args,
                    cwd=cwd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    creationflags=CREATE_NO_WINDOW,
                    limit=1024 * 1024,
                )
                bridge._active_process = process
                bridge._start_process_tracking(msg, streaming=True)

                stream = StreamRenderer(
                    bridge=bridge,
                    destination=await bridge._approval_destination(session_id),
                    prompt=display_msg,
                    session_id=session_id,
                    session_cwd=cwd,
                )
                await stream.start()

                timed_out = False
                try:
                    await asyncio.wait_for(
                        bridge._consume_stream(process, stream),
                        timeout=bridge.claude_process_timeout,
                    )
                except asyncio.TimeoutError:
                    timed_out = True
                    try:
                        process.kill()
                    except Exception:
                        pass

                try:
                    stderr_bytes = await process.stderr.read()
                except Exception:
                    stderr_bytes = b""
                error_output = stderr_bytes.decode("utf-8", errors="replace").strip()

                output = stream.final_text
                if stream.session_id:
                    session_id = stream.session_id
                    bridge.last_send_session = session_id

                if timed_out:
                    timeout_note = f"Claude process timed out after {bridge.claude_process_timeout}s."
                    error_output = f"{timeout_note}\n{error_output}".strip()

                await stream.finish(
                    error=error_output if timed_out else "",
                    cost=stream.cost_usd,
                )

                output = bridge._strip_asked_questions_from_output(output, session_id)
                output = bridge._redact_sensitive_text(output)
                error_output = bridge._redact_sensitive_text(error_output)

                destination = stream.destination or bridge.channel
                if not destination:
                    return

                # Post the answer as NEW message(s) at the bottom of the channel,
                # so it never requires scrolling back to an edited message.
                answer = output[stream.rendered_chars:].strip()
                if answer:
                    # Markdown, matching the live embed above (not a code fence).
                    chunks = bridge._split_message(answer, 3800)
                    for i, chunk in enumerate(chunks):
                        resp_embed = discord.Embed(
                            title=(
                                "\U0001f916 Claude"
                                if i == 0 else None
                            ),
                            description=chunk,
                            color=discord.Color.blue(),
                        )
                        if len(chunks) > 1:
                            resp_embed.set_footer(
                                text=f"Sage • part {i + 1} of {len(chunks)}"
                            )
                        view = ReplyView(bridge, session_id, cwd) if i == len(chunks) - 1 else None
                        await destination.send(embed=resp_embed, view=view)

                if error_output and not output:
                    err_embed = discord.Embed(
                        title="\u26a0\ufe0f Claude Error",
                        description=f"```\n{error_output[:1900]}\n```",
                        color=discord.Color.red(),
                        timestamp=datetime.now(timezone.utc),
                    )
                    await destination.send(embed=err_embed)

                logger.info("Claude reply finished. Output length: %d", len(output))
            except Exception as e:
                logger.error("Error running Claude reply: %s", e)
                if bridge.channel:
                    await bridge.channel.send(embed=discord.Embed(
                        title="\u274c Claude Process Error",
                        description=f"```\n{str(e)[:1900]}\n```",
                        color=discord.Color.red(),
                    ))
            finally:
                # Never leave an orphaned subprocess blocked on a full stdout
                # pipe if the reporting path above threw.
                if process is not None and process.returncode is None:
                    try:
                        process.kill()
                        await process.wait()
                    except Exception:
                        pass
                bridge._stop_process_tracking()

        asyncio.create_task(run_and_report())
        logger.info(
            "Reply sent by %s (session=%s): %s",
            interaction.user,
            self.session_id or "new",
            display_msg[:200],
        )


class ReplyView(discord.ui.View):
    """Persistent Reply button attached to Claude's response embeds."""

    def __init__(self, bridge: "SageBridge", session_id: str | None, session_cwd: str):
        super().__init__(timeout=None)
        self.bridge = bridge
        self.session_id = session_id
        self.session_cwd = session_cwd

    @discord.ui.button(label="Reply", style=discord.ButtonStyle.primary, emoji="\U0001f4ac")
    async def reply_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        modal = ReplyModal(self.bridge, self.session_id, self.session_cwd)
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger, emoji="\U0001f6d1")
    async def stop_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        proc = self.bridge._active_process
        if proc and proc.returncode is None:
            proc.kill()
            self.bridge._active_process = None
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="\U0001f6d1 Claude Process Stopped",
                    description="The running Claude process has been terminated.",
                    color=discord.Color.red(),
                    timestamp=datetime.now(timezone.utc),
                )
            )
        else:
            await interaction.response.send_message("No active Claude process to stop.", ephemeral=True)

# ---------------------------------------------------------------------------
# Core bridge
# ---------------------------------------------------------------------------


class StreamRenderer:
    """Renders a live `claude --output-format stream-json` run into one Discord
    message that is edited in place as events arrive.

    Discord rate-limits message edits, so updates are coalesced: at most one
    edit every EDIT_INTERVAL seconds, and only when the rendered content has
    actually changed.
    """

    EDIT_INTERVAL = 2.0       # seconds between edits (Discord-friendly)
    MAX_DESC = 3800           # leave headroom under the 4096 embed limit
    MAX_TOOL_LINES = 8        # most recent tool calls to show

    def __init__(self, bridge: "SageBridge", destination, prompt: str,
                 session_id: str | None, session_cwd: str):
        self.bridge = bridge
        self.destination = destination or bridge.channel
        self.prompt = prompt
        self.session_id = session_id
        self.session_cwd = session_cwd

        self.message: discord.Message | None = None
        self.text_parts: list[str] = []
        self.tool_lines: list[str] = []
        self.cost_usd: float | None = None
        self.rendered_chars = 0
        self.is_error = False
        # True once a text_delta arrives. The CLI also emits the same text as a
        # complete block in the following `assistant` event, so once deltas are
        # flowing those blocks must be ignored or the text appears twice.
        self.saw_text_delta = False

        self._last_edit = 0.0
        self._last_payload = ""
        self._started = time.time()
        self._closed = False
        # Snapshot the style at start so a mid-run toggle can't split one
        # response between the two layouts.
        self.post_as_new = getattr(bridge, "output_mode", "new") == "new"

    @property
    def final_text(self) -> str:
        return "".join(self.text_parts).strip()

    async def start(self):
        if not self.destination:
            return
        try:
            self.message = await self.destination.send(embed=self._build_embed())
        except Exception as exc:
            logger.warning("Could not start stream message: %s", exc)

    def add_text(self, chunk: str):
        if chunk:
            self.text_parts.append(chunk)

    def add_tool(self, tool_name: str, tool_input: dict):
        """Record a one-line summary of a tool call for the live view."""
        marker = risk_emoji(classify_risk(tool_name, tool_input))
        detail = ""
        if tool_name == "Bash":
            detail = (tool_input.get("command") or "").split("\n")[0][:70]
        elif tool_name in ("Read", "Write", "Edit", "NotebookEdit"):
            detail = self.bridge._shorten_path(tool_input.get("file_path", ""), keep=2)
        elif tool_name in ("Grep", "Glob"):
            detail = str(tool_input.get("pattern", ""))[:50]
        elif tool_name == "Task":
            detail = str(tool_input.get("description", ""))[:60]

        detail = self.bridge._redact_sensitive_text(detail) if detail else ""
        line = f"{marker} **{tool_name}**" + (f" `{detail}`" if detail else "")
        self.tool_lines.append(line)

    def _build_embed(self, summary_only: bool = False) -> discord.Embed:
        elapsed = int(time.time() - self._started)

        body_parts: list[str] = []
        if self.tool_lines:
            recent = self.tool_lines[-self.MAX_TOOL_LINES:]
            hidden = len(self.tool_lines) - len(recent)
            if hidden > 0:
                body_parts.append(f"*... {hidden} earlier step{'s' if hidden != 1 else ''}*")
            body_parts.extend(recent)

        # summary_only: the answer is posted as its own message below, so the
        # live embed keeps just the steps it took.
        text = "" if summary_only else self.bridge._redact_sensitive_text(self.final_text)
        if text:
            if body_parts:
                body_parts.append("")
            body_parts.append(text)

        body = "\n".join(body_parts).strip()
        if not body:
            body = "*Done — see the reply below.*" if summary_only else "*Working...*"
        if summary_only:
            # Nothing of the answer was rendered here, so the whole reply goes
            # in the new message.
            self.rendered_chars = 0
            body = body[: self.MAX_DESC]

        # How much of `text` fits after the tool-call lines. Measured against
        # the UNTRUNCATED body, since the prefix length is what squeezes the
        # reply - computing it from the truncated body gives a bogus offset and
        # silently drops the middle of long replies.
        if summary_only:
            pass  # rendered_chars already set to 0 above; nothing to truncate
        elif len(body) > self.MAX_DESC:
            continued_note = "\n*... (continued below)*"
            keep = self.MAX_DESC - len(continued_note)
            prefix_len = len(body) - len(text) if text else len(body)
            # Characters of `text` actually rendered in the embed.
            shown = max(0, keep - prefix_len)
            # Cut on a line boundary where possible so the continuation
            # doesn't resume mid-word.
            if text and 0 < shown < len(text):
                nl = text.rfind("\n", 0, shown)
                if nl > shown * 0.5:
                    shown = nl
            body = body[:keep].rstrip() + continued_note
            self.rendered_chars = min(shown, len(self.final_text))
        else:
            self.rendered_chars = len(self.final_text)

        if self._closed:
            title = "❌ Claude Error" if self.is_error else "✅ Claude"
            colour = discord.Color.red() if self.is_error else discord.Color.green()
        else:
            title = "⏳ Claude is working..."
            colour = discord.Color.blurple()

        embed = discord.Embed(title=title, description=body, color=colour)

        footer_bits = [f"{elapsed}s", f"{len(self.tool_lines)} tool call{'s' if len(self.tool_lines) != 1 else ''}"]
        if self.cost_usd is not None:
            footer_bits.append(f"${self.cost_usd:.4f}")
        if self.session_id:
            footer_bits.append(self.session_id[:8])
        embed.set_footer(text="Sage • " + " • ".join(footer_bits))
        return embed

    async def update(self, force: bool = False):
        """Edit the live message, throttled to avoid Discord rate limits."""
        if not self.message:
            return
        now = time.time()
        if not force and (now - self._last_edit) < self.EDIT_INTERVAL:
            return

        embed = self._build_embed()
        payload = f"{embed.title}{embed.description}{embed.footer.text}"
        if not force and payload == self._last_payload:
            return

        try:
            await self.message.edit(embed=embed)
            self._last_edit = now
            self._last_payload = payload
        except discord.HTTPException as exc:
            logger.debug("Stream edit skipped: %s", exc)
        except Exception as exc:
            logger.warning("Stream edit failed: %s", exc)

    async def finish(self, error: str = "", cost: float | None = None):
        """Close out the live embed.

        The live message only ever shows progress. The answer itself is posted
        as a NEW message by the caller, so it lands at the bottom of the
        channel instead of in an edited message you'd have to scroll back to.
        """
        self._closed = True
        if cost is not None:
            self.cost_usd = cost
        if error:
            self.is_error = True
            self.text_parts.append(f"\n\n**Error:** {error[:500]}")

        if not self.message:
            return
        try:
            if self.post_as_new:
                # Collapse to a progress summary - the answer and the buttons
                # go on a new message at the bottom of the channel.
                await self.message.edit(embed=self._build_embed(summary_only=True))
            else:
                # Keep everything in the one live message, buttons included.
                view = ReplyView(self.bridge, self.session_id, self.session_cwd)
                await self.message.edit(embed=self._build_embed(), view=view)
        except Exception as exc:
            logger.warning("Stream finish failed: %s", exc)


class SageBridge:
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        self.bot = discord.Client(intents=intents)
        self.tree = app_commands.CommandTree(self.bot)
        self.channel: discord.TextChannel | None = None
        self.pending: dict[str, ApprovalRequest] = {}
        self.history: deque[HistoryEntry] = deque(maxlen=50)
        self.notification_log: deque[dict] = deque(maxlen=100)
        # Startup mode comes from the saved default (see /default-mode).
        # Falls back to "paused" so an unattended restart stays safe.
        startup = self._load_default_mode()
        self.ace_mode = startup == "ace"
        self.thanos_mode = startup == "thanos"
        self.paused = startup == "paused"
        self.startup_mode = startup
        # "live" = edit one message in place; "new" = post the answer below,
        # so you never scroll back. Toggle with /output-mode.
        self.output_mode = self._load_output_mode()
        self.verbose_mode = False  # Verbose mode: show full embeds (compact by default)
        # Session threads: keep one run's approvals together. Disabled
        # automatically if the channel doesn't permit thread creation.
        self.use_threads = os.getenv("SAGE_USE_THREADS", "1") != "0"
        self._session_threads: dict[str, discord.Thread] = {}
        # Reverse map: thread id -> session id, so /send inside a thread can
        # target that thread's session instead of the most recent one.
        self._thread_sessions: dict[int, str] = {}
        # One lock per session so concurrent approvals can't each create a thread.
        self._thread_locks: dict[str, asyncio.Lock] = {}
        self.start_time = time.time()
        self.request_count = 0
        self.error_count = 0
        self.last_activity = time.time()
        self.tool_stats = {}  # Track tool usage: {tool_name: count}
        self.approval_stats = {"approved": 0, "denied": 0, "timeout": 0}
        self.last_send_session: str | None = None  # Last session used via /send
        self.last_approved_session: str | None = None  # Last session that got an approval
        self._asked_questions_by_session: dict[str, set[str]] = {}
        self.claude_model: str | None = None  # Selected Claude model (None = default)
        self.claude_process_timeout = max(30, int(os.getenv("CLAUDE_PROCESS_TIMEOUT", "900")))
        self._claude_executable: str | None = None
        self._active_process: asyncio.subprocess.Process | None = None  # Running Claude subprocess
        self._process_start_time: float | None = None  # When current process started
        self._process_command: str | None = None  # Command being executed
        self._progress_task: asyncio.Task | None = None  # Background task for progress updates

        # Register events and commands
        self.bot.event(self.on_ready)
        self._register_commands()

        # Error handler for check failures (pause guard)
        @self.tree.error
        async def on_app_command_error(interaction: discord.Interaction, error):
            if isinstance(error, app_commands.CheckFailure):
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        "\u23f8\ufe0f Bot is paused. Use `/pause` to resume before running commands."
                    )
            else:
                logger.error("Command error: %s", error)

    # ---- Slash commands ---------------------------------------------------

    def _register_commands(self):
        # Pause guard: applied to all commands except /help and /pause
        def pause_check(interaction: discord.Interaction) -> bool:
            return not self.paused

        @self.tree.command(name="help", description="Show all available commands and descriptions")
        async def help_cmd(interaction: discord.Interaction):
            embed = discord.Embed(
                title="\U0001f4da Sage Bot - Command Reference",
                description="Complete list of available commands:",
                color=discord.Color.blue(),
                timestamp=datetime.now(timezone.utc),
            )

            # Remote Control
            embed.add_field(
                name="\U0001f680 Remote Control",
                value=(
                    "`/send` - Send command to Claude remotely\n"
                    "`/get-sessions` - List all sessions with summaries\n"
                    "`/summarize-session` - Local summary (0 Claude tokens)\n"
                    "`/clear-sessions` - Remove empty/trivial sessions\n"
                    "`/restart` - Restart the bot"
                ),
                inline=False
            )

            # Monitoring & Info
            embed.add_field(
                name="\U0001f4ca Monitoring & Info",
                value=(
                    "`/status` - Bot health & pending approvals\n"
                    "`/usage` - Claude token usage (0 API cost)\n"
                    "`/logs` - Recent hook activity"
                ),
                inline=False
            )

            # Control & Settings
            embed.add_field(
                name="\u2699\ufe0f Control & Settings",
                value=(
                    "`/ace` - Toggle smart auto-approval mode\n"
                    "`/thanos` - Toggle Thanos mode (approve everything)\n"
                    "`/verbose` - Toggle verbose embeds (compact by default)\n"
                    "`/pause` - Toggle pause mode (disable all commands)\n"
                    "`/default-mode` - Set which mode the bot starts in\n"
                    "`/output-mode` - New message vs live-edit replies\n"
                    "`/model` - Set Claude model (Opus/Fable/Sonnet/Haiku)"
                ),
                inline=False
            )

            # Utilities
            embed.add_field(
                name="\U0001f9f9 Utilities",
                value=(
                    "`/clear-logs` - Clear all log files\n"
                    "`/clear-messages` - Delete all bot messages\n"
                    "`/test` - Test approval flow"
                ),
                inline=False
            )

            # Quick Tips
            embed.add_field(
                name="\U0001f4a1 Quick Tips",
                value=(
                    "\u2022 Use `/ace` for faster workflow (auto-approves safe tools)\n"
                    "\u2022 Use `/send` to control Claude from anywhere\n"
                    "\u2022 Use `/pause` when working locally without interruptions\n"
                    "\u2022 Check `/usage` to see token usage & costs"
                ),
                inline=False
            )

            embed.set_footer(text="Sage Bot \u2022 Claude Code Remote Bridge")
            await interaction.response.send_message(embed=embed)

        @self.tree.command(name="status", description="Show Sage Bot health and pending approvals")
        async def status_cmd(interaction: discord.Interaction):
            health = self.health_data()

            # Determine color based on process status
            if self._active_process and self._active_process.returncode is None:
                color = discord.Color.green()  # Running
            elif health["paused"]:
                color = discord.Color.dark_grey()  # Paused
            else:
                color = discord.Color.blue()  # Idle

            embed = discord.Embed(
                title="Sage Bot Status",
                color=color,
                timestamp=datetime.now(timezone.utc),
            )

            if health["paused"]:
                mode = "\u23f8\ufe0f Paused"
            elif self.thanos_mode:
                mode = "\U0001f91c Thanos"
            else:
                mode = "\u26a1 Ace" if health["ace_mode"] else "\U0001f6e1\ufe0f Sage"
            verbose = "\U0001f4dd Verbose" if self.verbose_mode else "\U0001f4dd Compact"
            embed.add_field(name="Mode", value=mode, inline=True)
            embed.add_field(name="View", value=verbose, inline=True)
            embed.add_field(name="Uptime", value=f"{health['uptime_seconds']:.0f}s", inline=True)
            embed.add_field(name="Discord", value="Connected" if health["discord_connected"] else "Disconnected", inline=True)

            # Process status
            if self._active_process and self._active_process.returncode is None:
                if self._process_start_time:
                    elapsed = int(time.time() - self._process_start_time)
                    minutes = elapsed // 60
                    seconds = elapsed % 60
                    duration = f"{minutes}m {seconds}s"
                else:
                    duration = "unknown"

                process_status = f"\U0001f7e2 Running ({duration})"
                embed.add_field(name="Process", value=process_status, inline=False)

                if self._process_command:
                    cmd_preview = self._process_command[:80]
                    if len(self._process_command) > 80:
                        cmd_preview += "..."
                    embed.add_field(name="Command", value=f"`{cmd_preview}`", inline=False)
            else:
                embed.add_field(name="Process", value="\u26aa Idle", inline=False)

            embed.add_field(name="Pending", value=str(health["pending_approvals"]), inline=True)
            embed.add_field(name="Total Requests", value=str(health["total_requests"]), inline=True)
            embed.add_field(name="Errors", value=str(health["errors"]), inline=True)
            embed.set_footer(text="Sage Bot")
            await interaction.response.send_message(embed=embed)

        @self.tree.command(name="ace", description="Toggle Ace mode (only prompt when Claude is genuinely stuck)")
        @app_commands.check(pause_check)
        async def ace_cmd(interaction: discord.Interaction):
            self.ace_mode = not self.ace_mode
            if self.ace_mode:
                self.thanos_mode = False  # Mutually exclusive
            state = "ON" if self.ace_mode else "OFF"
            icon = "\u26a1" if self.ace_mode else "\U0001f6e1\ufe0f"
            embed = discord.Embed(
                title=f"{icon} Ace Mode: {state}",
                description=(
                    "Only sending approval requests when Claude is **genuinely stuck**.\n"
                    "Write/Edit auto-approved. Allowed Bash commands auto-approved."
                    if self.ace_mode else
                    "All Bash/Write/Edit tools will require Discord approval."
                ),
                color=discord.Color.gold() if self.ace_mode else discord.Color.orange(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.set_footer(text="Sage Bot")
            await interaction.response.send_message(embed=embed)
            logger.info("Ace mode toggled: %s", state)

        @self.tree.command(name="thanos", description="Toggle Thanos mode (approve ALL commands without prompting)")
        @app_commands.check(pause_check)
        async def thanos_cmd(interaction: discord.Interaction):
            self.thanos_mode = not self.thanos_mode
            if self.thanos_mode:
                self.ace_mode = False  # Mutually exclusive
            state = "ON" if self.thanos_mode else "OFF"
            if self.thanos_mode:
                embed = discord.Embed(
                    title="\U0001f91c Thanos Mode: ON",
                    description=(
                        "**All commands auto-approved.** No prompts, no questions.\n"
                        "Claude has full control. Use with caution."
                    ),
                    color=discord.Color.purple(),
                    timestamp=datetime.now(timezone.utc),
                )
            else:
                embed = discord.Embed(
                    title="\U0001f6e1\ufe0f Thanos Mode: OFF",
                    description="Approval prompts restored. Commands require Discord approval again.",
                    color=discord.Color.orange(),
                    timestamp=datetime.now(timezone.utc),
                )
            embed.set_footer(text="Sage Bot")
            await interaction.response.send_message(embed=embed)
            logger.info("Thanos mode toggled: %s", state)

        MODE_CHOICES = [
            app_commands.Choice(name="Normal - prompt for everything", value="normal"),
            app_commands.Choice(name="Ace - auto-approve safe tools", value="ace"),
            app_commands.Choice(name="Thanos - approve everything", value="thanos"),
            app_commands.Choice(name="Paused - bridge off (safest)", value="paused"),
        ]

        @self.tree.command(
            name="default-mode",
            description="Set which mode the bot starts in after a restart",
        )
        @app_commands.describe(
            mode="Mode to use on startup",
            apply_now="Also switch to this mode right now? (Default: Yes)",
        )
        @app_commands.choices(mode=MODE_CHOICES)
        @app_commands.check(pause_check)
        async def default_mode_cmd(
            interaction: discord.Interaction,
            mode: app_commands.Choice[str],
            apply_now: bool = True,
        ):
            ok, detail = self.save_default_mode(mode.value)
            if not ok:
                await interaction.response.send_message(
                    f"Could not save the default mode: {detail}"
                )
                return

            if apply_now:
                self.ace_mode = mode.value == "ace"
                self.thanos_mode = mode.value == "thanos"
                self.paused = mode.value == "paused"

            colour = {
                "normal": discord.Color.blurple(),
                "ace": discord.Color.green(),
                "thanos": discord.Color.red(),
                "paused": discord.Color.dark_grey(),
            }[mode.value]

            embed = discord.Embed(
                title=f"Default mode set: {mode.name.split(' - ')[0]}",
                description=(
                    f"The bot will start in **{mode.value}** mode after every restart.\n"
                    + (
                        f"Switched to **{mode.value}** now."
                        if apply_now
                        else "Current mode left unchanged."
                    )
                ),
                color=colour,
                timestamp=datetime.now(timezone.utc),
            )
            embed.add_field(
                name="Current",
                value=self._current_mode_name(),
                inline=True,
            )
            embed.add_field(name="On restart", value=mode.value, inline=True)
            embed.set_footer(text="Sage • saved to sage_state.json")
            await interaction.response.send_message(embed=embed)
            logger.info(
                "Default mode set to %s by %s (apply_now=%s)",
                mode.value,
                interaction.user,
                apply_now,
            )

        OUTPUT_CHOICES = [
            app_commands.Choice(
                name="New message - answer posts below (no scrolling)", value="new"
            ),
            app_commands.Choice(
                name="Live edit - one message updates in place", value="live"
            ),
        ]

        @self.tree.command(
            name="output-mode",
            description="Choose whether answers post as a new message or edit one in place",
        )
        @app_commands.describe(mode="How Claude's replies are delivered")
        @app_commands.choices(mode=OUTPUT_CHOICES)
        @app_commands.check(pause_check)
        async def output_mode_cmd(
            interaction: discord.Interaction, mode: app_commands.Choice[str]
        ):
            ok, detail = self.save_output_mode(mode.value)
            if not ok:
                await interaction.response.send_message(
                    f"Could not save output mode: {detail}"
                )
                return

            if mode.value == "new":
                desc = (
                    "The live embed shows the steps as Claude works, then the "
                    "answer arrives as a **new message at the bottom**.\n\n"
                    "Best on mobile - you never scroll back to a message that "
                    "changed above you."
                )
            else:
                desc = (
                    "A **single message updates in place** while Claude works, "
                    "ending with the full answer and the Reply button.\n\n"
                    "Keeps the channel tidy, but the message can end up above "
                    "newer ones."
                )

            embed = discord.Embed(
                title=f"Output mode: {mode.name.split(' - ')[0]}",
                description=desc,
                color=discord.Color.blurple(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.set_footer(text="Sage • saved, applies to the next run")
            await interaction.response.send_message(embed=embed)
            logger.info("Output mode set to %s by %s", mode.value, interaction.user)

        @self.tree.command(name="verbose", description="Toggle Verbose mode (detailed embeds)")
        @app_commands.check(pause_check)
        async def verbose_cmd(interaction: discord.Interaction):
            self.verbose_mode = not self.verbose_mode
            state = "ON" if self.verbose_mode else "OFF"
            if self.verbose_mode:
                embed = discord.Embed(
                    title="\U0001f4dd Verbose Mode: ON",
                    description="Embeds will show full details (session, timeout, fields).",
                    color=discord.Color.teal(),
                    timestamp=datetime.now(timezone.utc),
                )
            else:
                embed = discord.Embed(
                    title="\U0001f4dd Verbose Mode: OFF",
                    description="Embeds are compact (minimal info).",
                    color=discord.Color.dark_grey(),
                    timestamp=datetime.now(timezone.utc),
                )
            embed.set_footer(text="Sage Bot")
            await interaction.response.send_message(embed=embed)
            logger.info("Verbose mode toggled: %s", state)

        @self.tree.command(name="pause", description="Toggle Pause mode (auto-approve and ignore notifications)")
        async def pause_cmd(interaction: discord.Interaction):
            self.paused = not self.paused
            state = "ON" if self.paused else "OFF"
            icon = "\u23f8\ufe0f" if self.paused else "\u25b6\ufe0f"
            embed = discord.Embed(
                title=f"{icon} Pause Mode: {state}",
                description=(
                    "Bridge paused: all commands disabled except `/help` and `/pause`.\n"
                    "Approvals auto-approve and notifications are ignored."
                    if self.paused else
                    "Bridge resumed: all commands re-enabled.\n"
                    "Approvals and notifications flow through Discord again."
                ),
                color=discord.Color.dark_grey() if self.paused else discord.Color.green(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.set_footer(text="Sage Bot")
            await interaction.response.send_message(embed=embed)
            logger.info("Pause mode toggled: %s", state)

        MODEL_CHOICES = [
            app_commands.Choice(name="Opus 5.5 (Default, most capable)", value="claude-opus-5-5"),
            app_commands.Choice(name="Fable 5.2 (Most powerful)", value="claude-fable-5-2"),
            app_commands.Choice(name="Sonnet 5.5 (Fast + capable)", value="claude-sonnet-5-5"),
            app_commands.Choice(name="Haiku 5.5 (Fastest, cheapest)", value="claude-haiku-5-5"),
            app_commands.Choice(name="Default (CLI default)", value="default"),
        ]

        @self.tree.command(name="model", description="Set which Claude model to use for /send and Reply")
        @app_commands.describe(model="The Claude model to use")
        @app_commands.choices(model=MODEL_CHOICES)
        @app_commands.check(pause_check)
        async def model_cmd(interaction: discord.Interaction, model: app_commands.Choice[str]):
            if model.value == "default":
                self.claude_model = None
                embed = discord.Embed(
                    title="\U0001f9e0 Model: Default",
                    description="Using CLI default model for `/send` and Reply.",
                    color=discord.Color.blue(),
                    timestamp=datetime.now(timezone.utc),
                )
            else:
                self.claude_model = model.value
                embed = discord.Embed(
                    title=f"\U0001f9e0 Model: {model.name}",
                    description=f"Using `{model.value}` for `/send` and Reply.",
                    color=discord.Color.blue(),
                    timestamp=datetime.now(timezone.utc),
                )
            embed.set_footer(text="Sage Bot")
            await interaction.response.send_message(embed=embed)
            logger.info("Claude model set to: %s", model.value)

        @self.tree.command(name="logs", description="Show recent session activity")
        @app_commands.check(pause_check)
        async def logs_cmd(interaction: discord.Interaction):
            if not self.notification_log:
                await interaction.response.send_message("No recent activity logged.")
                return

            lines = []
            for entry in list(self.notification_log)[-15:]:
                ts = datetime.fromtimestamp(entry["timestamp"], tz=timezone.utc).strftime("%H:%M:%S")
                event = entry.get("event_type", "unknown")
                tool = entry.get("tool_name", "")
                summary = f"`{ts}` **{event}**"
                if tool:
                    summary += f" - {tool}"
                lines.append(summary)

            embed = discord.Embed(
                title="Recent Activity",
                description="\n".join(lines),
                color=discord.Color.purple(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.set_footer(text="Sage Bot")
            await interaction.response.send_message(embed=embed)

        @self.tree.command(name="test", description="Simulate an approval request to test the round-trip flow")
        @app_commands.check(pause_check)
        async def test_cmd(interaction: discord.Interaction):
            if not self.channel:
                await interaction.response.send_message("No channel configured.")
                return

            request_id = f"test-{uuid.uuid4().hex[:8]}"
            timeout = 30

            req = ApprovalRequest(
                request_id=request_id,
                session_id="test-session",
                tool_name="Bash",
                tool_input={"command": "echo 'Hello from test!'"},
                timeout=timeout,
            )
            self.pending[request_id] = req

            embed = discord.Embed(
                title="TEST \u2014 Approval Required \u2014 Bash",
                description=(
                    "This is a **test** approval request.\n"
                    "Click Approve or Deny to verify the round-trip."
                ),
                color=discord.Color.blue(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.add_field(name="Command", value="```\necho 'Hello from test!'\n```", inline=False)
            embed.add_field(name="Timeout", value=f"{timeout}s", inline=True)
            embed.set_footer(text="Sage Bot \u2022 Test Mode")

            view = ApprovalView(request_id, self, timeout)

            await interaction.response.send_message(
                "Test approval request sent! Check the channel for buttons."
            )
            await self.channel.send(embed=embed, view=view)

            try:
                decision = await asyncio.wait_for(req.future, timeout=timeout)
                result_msg = f"Test complete! Decision: **{decision}**"
            except asyncio.TimeoutError:
                decision = "timeout"
                result_msg = "Test timed out (no button clicked within 30s)"
            finally:
                self.pending.pop(request_id, None)

            result_embed = discord.Embed(
                title="Test Result",
                description=result_msg,
                color=discord.Color.green() if decision == "approve" else discord.Color.red(),
                timestamp=datetime.now(timezone.utc),
            )
            result_embed.set_footer(text="Sage Bot")
            await self.channel.send(embed=result_embed)
            logger.info("Test approval complete: %s", decision)

        @self.tree.command(name="clear-logs", description="Clear all log files (bot.log and hook logs)")
        @app_commands.check(pause_check)
        async def clear_logs_cmd(interaction: discord.Interaction):
            try:
                cleared_files = []

                # Clear bot.log
                bot_log = LOG_DIR / "bot.log"
                if bot_log.exists():
                    bot_log.write_text("")
                    cleared_files.append("bot.log")

                # Clear hook logs
                for log_file in LOG_DIR.glob("*.log"):
                    if log_file.name != "bot.log":
                        log_file.write_text("")
                        cleared_files.append(log_file.name)

                embed = discord.Embed(
                    title="\U0001f9f9 Logs Cleared",
                    description=f"Cleared {len(cleared_files)} log file(s):\n" + "\n".join(f"\u2022 `{f}`" for f in cleared_files),
                    color=discord.Color.green(),
                    timestamp=datetime.now(timezone.utc),
                )
                embed.set_footer(text="Sage Bot")
                await interaction.response.send_message(embed=embed)
                logger.info("Logs cleared by %s: %s", interaction.user, cleared_files)
            except Exception as e:
                await interaction.response.send_message(f"Error clearing logs: {e}")
                logger.error("Error clearing logs: %s", e)

        @self.tree.command(name="clear-messages", description="Delete all bot messages in this channel")
        @app_commands.check(pause_check)
        async def clear_messages_cmd(interaction: discord.Interaction):
            if not self.channel:
                await interaction.response.send_message("No channel configured.")
                return

            await interaction.response.defer()

            try:
                deleted_count = 0
                bot_user = self.bot.user

                # Collect bot messages
                bot_messages = []
                async for message in self.channel.history(limit=1000):
                    if message.author == bot_user:
                        bot_messages.append(message)

                # Bulk delete in chunks of 100 (Discord's limit)
                while bot_messages:
                    batch = bot_messages[:100]
                    bot_messages = bot_messages[100:]

                    try:
                        # Bulk delete (works for messages <14 days old)
                        await self.channel.delete_messages(batch)
                        deleted_count += len(batch)
                        logger.info("Bulk deleted %d messages", len(batch))
                    except discord.errors.HTTPException as e:
                        # If bulk delete fails (messages >14 days), delete individually
                        logger.warning("Bulk delete failed, trying individual delete: %s", e)
                        for msg in batch:
                            try:
                                await msg.delete()
                                deleted_count += 1
                            except Exception as e2:
                                logger.warning("Failed to delete message %s: %s", msg.id, e2)

                embed = discord.Embed(
                    title="\U0001f9f9 Messages Cleared",
                    description=f"Deleted {deleted_count} bot message(s) from this channel.",
                    color=discord.Color.green(),
                    timestamp=datetime.now(timezone.utc),
                )
                embed.set_footer(text="Sage Bot")
                await interaction.followup.send(embed=embed)
                logger.info("Messages cleared by %s: %d messages deleted", interaction.user, deleted_count)
            except Exception as e:
                await interaction.followup.send(f"Error clearing messages: {e}")
                logger.error("Error clearing messages: %s", e)

        @self.tree.command(name="usage", description="Show Claude token usage and estimated costs (zero API cost)")
        @app_commands.check(pause_check)
        async def usage_cmd(interaction: discord.Interaction):
            await interaction.response.defer()

            def _parse_sessions() -> dict:
                """Parse all JSONL session files for token usage (runs in thread)."""
                projects_dir = Config.CLAUDE_DIR / "projects"
                if not projects_dir.exists():
                    return {}

                model_usage = {}  # {model: {input, output, cache_read, cache_create}}
                daily_usage = {}  # {date: {model: {input, output, cache_read, cache_create}}}
                session_count = 0
                message_count = 0
                first_date = None
                dates_with_sessions = {}  # {date: set(session_ids)}

                for project_dir in projects_dir.iterdir():
                    if not project_dir.is_dir() or project_dir.name == "memory":
                        continue
                    for jsonl_file in project_dir.glob("*.jsonl"):
                        session_count += 1
                        session_id = jsonl_file.stem
                        try:
                            with open(jsonl_file, "r", encoding="utf-8") as f:
                                for line in f:
                                    try:
                                        data = json.loads(line)
                                    except (json.JSONDecodeError, ValueError):
                                        continue

                                    if data.get("type") != "assistant":
                                        continue
                                    msg = data.get("message", {})
                                    usage = msg.get("usage", {})
                                    model = msg.get("model", "unknown")
                                    inp = usage.get("input_tokens", 0)
                                    out = usage.get("output_tokens", 0)
                                    cr = usage.get("cache_read_input_tokens", 0)
                                    cc = usage.get("cache_creation_input_tokens", 0)

                                    if not (inp or out):
                                        continue

                                    message_count += 1
                                    ts = data.get("timestamp", "")[:10]

                                    # Track first date
                                    if ts and (first_date is None or ts < first_date):
                                        first_date = ts

                                    # Track sessions per day
                                    if ts:
                                        if ts not in dates_with_sessions:
                                            dates_with_sessions[ts] = set()
                                        dates_with_sessions[ts].add(session_id)

                                    # Accumulate per-model totals
                                    if model not in model_usage:
                                        model_usage[model] = {"input": 0, "output": 0, "cache_read": 0, "cache_create": 0}
                                    model_usage[model]["input"] += inp
                                    model_usage[model]["output"] += out
                                    model_usage[model]["cache_read"] += cr
                                    model_usage[model]["cache_create"] += cc

                                    # Accumulate daily per-model
                                    if ts:
                                        if ts not in daily_usage:
                                            daily_usage[ts] = {}
                                        if model not in daily_usage[ts]:
                                            daily_usage[ts][model] = {"input": 0, "output": 0, "cache_read": 0, "cache_create": 0}
                                        daily_usage[ts][model]["input"] += inp
                                        daily_usage[ts][model]["output"] += out
                                        daily_usage[ts][model]["cache_read"] += cr
                                        daily_usage[ts][model]["cache_create"] += cc
                        except Exception:
                            continue

                return {
                    "model_usage": model_usage,
                    "daily_usage": daily_usage,
                    "session_count": session_count,
                    "message_count": message_count,
                    "first_date": first_date,
                    "dates_with_sessions": {d: len(s) for d, s in dates_with_sessions.items()},
                }

            # Run parsing in a thread to avoid blocking the event loop
            data = await asyncio.get_event_loop().run_in_executor(None, _parse_sessions)

            if not data or not data.get("model_usage"):
                await interaction.followup.send("No usage data found. No session files to parse.")
                return

            def fmt_tokens(n: int) -> str:
                if n >= 1_000_000_000:
                    return f"{n / 1_000_000_000:.1f}B"
                if n >= 1_000_000:
                    return f"{n / 1_000_000:.1f}M"
                if n >= 1_000:
                    return f"{n / 1_000:.1f}K"
                return str(n)

            # Pricing per million tokens (USD), standard first-party API rates.
            # cache_write = 5-minute cache write (1.25x input); 1-hour writes cost more.
            # Keyed by model alias; raw/date-suffixed IDs are normalized via _canon() below.
            pricing = {
                # Current generation.
                "claude-fable-5-2":  {"input": 8,  "output": 40, "cache_read": 0.20, "cache_write": 10.0},
                "claude-opus-5-5":   {"input": 4,  "output": 20, "cache_read": 0.20, "cache_write": 5.0},
                "claude-sonnet-5-5": {"input": 2,  "output": 10, "cache_read": 0.10, "cache_write": 2.5},
                # Haiku 5.5: rates for prompts <= 100K tokens ($0.50/$2.50 above that).
                # Cache rates assume the standard 0.1x / 1.25x multipliers.
                "claude-haiku-5-5":  {"input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125},
                # Previous generation.
                "claude-fable-5-1":  {"input": 10, "output": 50, "cache_read": 0.25, "cache_write": 12.5},
                "claude-opus-5":     {"input": 5,  "output": 25, "cache_read": 0.5,  "cache_write": 6.25},
                "claude-sonnet-5":   {"input": 2,  "output": 10, "cache_read": 0.20, "cache_write": 2.5},
                "claude-fable-5":    {"input": 10, "output": 50, "cache_read": 1.0,  "cache_write": 12.5},
                "claude-opus-4-8":   {"input": 5,  "output": 25, "cache_read": 0.5,  "cache_write": 6.25},
                "claude-opus-4-7":   {"input": 5,  "output": 25, "cache_read": 0.5,  "cache_write": 6.25},
                "claude-opus-4-6":   {"input": 5,  "output": 25, "cache_read": 0.5,  "cache_write": 6.25},
                "claude-opus-4-5":   {"input": 5,  "output": 25, "cache_read": 0.5,  "cache_write": 6.25},
                "claude-sonnet-4-6": {"input": 3,  "output": 15, "cache_read": 0.30, "cache_write": 3.75},
                "claude-sonnet-4-5": {"input": 3,  "output": 15, "cache_read": 0.30, "cache_write": 3.75},
                "claude-haiku-4-5":  {"input": 1,  "output": 5,  "cache_read": 0.10, "cache_write": 1.25},
            }
            model_names = {
                "claude-fable-5-2":  "Fable 5.2",
                "claude-opus-5-5":   "Opus 5.5",
                "claude-sonnet-5-5": "Sonnet 5.5",
                "claude-haiku-5-5":  "Haiku 5.5",
                "claude-fable-5-1":  "Fable 5.1",
                "claude-opus-5":     "Opus 5",
                "claude-sonnet-5":   "Sonnet 5",
                "claude-fable-5":    "Fable 5",
                "claude-opus-4-8":   "Opus 4.8",
                "claude-opus-4-7":   "Opus 4.7",
                "claude-opus-4-6":   "Opus 4.6",
                "claude-opus-4-5":   "Opus 4.5",
                "claude-sonnet-4-6": "Sonnet 4.6",
                "claude-sonnet-4-5": "Sonnet 4.5",
                "claude-haiku-4-5":  "Haiku 4.5",
            }

            def _canon(model_id: str) -> str:
                """Normalize a raw model id (possibly date-suffixed) to a known pricing key."""
                if model_id:
                    for key in pricing:
                        if model_id.startswith(key):
                            return key
                return model_id

            today = datetime.now().strftime("%Y-%m-%d")
            embed = discord.Embed(
                title="\U0001f4ca Claude Usage & Cost",
                description=f"Computed live from {data['session_count']} sessions",
                color=discord.Color.blue(),
                timestamp=datetime.now(timezone.utc),
            )

            # Overview
            embed.add_field(
                name="\U0001f4cb Overview",
                value=(
                    f"**Sessions**: {data['session_count']}\n"
                    f"**Messages**: {data['message_count']:,}\n"
                    f"**Since**: {data['first_date'] or '?'}"
                ),
                inline=False,
            )

            # Per-model breakdown with cost
            total_cost = 0.0
            for model_id, usage in sorted(data["model_usage"].items()):
                name = model_names.get(_canon(model_id), model_id)
                rates = pricing.get(_canon(model_id), {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0})
                cost = (
                    usage["input"] * rates["input"]
                    + usage["output"] * rates["output"]
                    + usage["cache_read"] * rates["cache_read"]
                    + usage["cache_create"] * rates["cache_write"]
                ) / 1_000_000
                total_cost += cost

                embed.add_field(
                    name=f"\U0001f9e0 {name} \u2022 ~${cost:.2f}",
                    value=(
                        f"**Input**: {fmt_tokens(usage['input'])} \u2022 "
                        f"**Output**: {fmt_tokens(usage['output'])}\n"
                        f"**Cache Read**: {fmt_tokens(usage['cache_read'])} \u2022 "
                        f"**Cache Write**: {fmt_tokens(usage['cache_create'])}"
                    ),
                    inline=False,
                )

            # Total estimated cost
            embed.add_field(
                name="\U0001f4b0 Estimated Total Cost",
                value=f"**${total_cost:.2f}** (based on standard API pricing)",
                inline=False,
            )

            # Today's activity
            today_models = data["daily_usage"].get(today, {})
            today_sessions = data["dates_with_sessions"].get(today, 0)
            if today_models:
                today_input = sum(u["input"] for u in today_models.values())
                today_output = sum(u["output"] for u in today_models.values())
                today_cache_r = sum(u["cache_read"] for u in today_models.values())
                today_cache_c = sum(u["cache_create"] for u in today_models.values())
                today_cost = 0.0
                for m, u in today_models.items():
                    r = pricing.get(_canon(m), {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0})
                    today_cost += (u["input"] * r["input"] + u["output"] * r["output"]
                                   + u["cache_read"] * r["cache_read"] + u["cache_create"] * r["cache_write"]) / 1_000_000
                embed.add_field(
                    name=f"\U0001f4c5 Today \u2022 ~${today_cost:.2f}",
                    value=(
                        f"**Sessions**: {today_sessions} \u2022 "
                        f"**Input**: {fmt_tokens(today_input)} \u2022 "
                        f"**Output**: {fmt_tokens(today_output)}\n"
                        f"**Cache Read**: {fmt_tokens(today_cache_r)} \u2022 "
                        f"**Cache Write**: {fmt_tokens(today_cache_c)}"
                    ),
                    inline=False,
                )

            # Daily cost trend (last 7 days)
            sorted_days = sorted(data["daily_usage"].keys())
            recent_days = sorted_days[-7:]
            if recent_days:
                daily_costs = []
                for day in recent_days:
                    day_cost = 0.0
                    for m, u in data["daily_usage"][day].items():
                        r = pricing.get(_canon(m), {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0})
                        day_cost += (u["input"] * r["input"] + u["output"] * r["output"]
                                     + u["cache_read"] * r["cache_read"] + u["cache_create"] * r["cache_write"]) / 1_000_000
                    daily_costs.append(f"`{day[-5:]}` ${day_cost:.2f}")
                embed.add_field(
                    name="\U0001f4c8 Daily Trend (last 7 days)",
                    value=" \u2022 ".join(daily_costs),
                    inline=False,
                )

            embed.set_footer(text="Sage Bot \u2022 Parsed from session files (always up-to-date) \u2022 Costs are estimates")
            await interaction.followup.send(embed=embed)

        async def session_id_autocomplete(
            interaction: discord.Interaction, current: str
        ) -> list[app_commands.Choice[str]]:
            """Autocomplete for session_id with recent sessions that have descriptions."""
            projects_dir = Path.home() / ".claude" / "projects"
            sessions = []
            no_desc = {"No description", "Unable to read session"}
            if projects_dir.exists():
                for project_dir in projects_dir.iterdir():
                    if not project_dir.is_dir() or project_dir.name == "memory":
                        continue
                    proj_name = project_dir.name.split("-")[-1]
                    for f in project_dir.glob("*.jsonl"):
                        sessions.append((f, proj_name))

            # Sort by most recent
            sessions.sort(key=lambda x: x[0].stat().st_mtime, reverse=True)

            choices = []
            for f, proj_name in sessions:
                if len(choices) >= 3:
                    break
                sid = f.stem
                # Filter by current typed text
                if current and current.lower() not in sid.lower() and current.lower() not in proj_name.lower():
                    continue
                # Get description
                desc = ""
                try:
                    with open(f, "r", encoding="utf-8") as fh:
                        for line in fh:
                            data = json.loads(line)
                            if data.get("type") == "user":
                                msg = data.get("message", {})
                                content = msg.get("content", [])
                                if isinstance(content, list):
                                    for block in content:
                                        text = block.get("text", "")
                                        if text.strip() and not text.startswith(("<ide_", "<system")):
                                            desc = text.strip()
                                            break
                                elif isinstance(content, str) and content.strip():
                                    desc = content.strip()
                                break
                except Exception:
                    pass
                if not desc or desc in no_desc:
                    continue
                # Truncate for display (Discord max 100 chars for choice name)
                trunc_desc = desc[:40] + "..." if len(desc) > 40 else desc
                label = f"{sid[:8]}... | {proj_name} | {trunc_desc}"
                if len(label) > 100:
                    label = label[:97] + "..."
                choices.append(app_commands.Choice(name=label, value=sid))
            return choices

        @self.tree.command(name="send", description="Send a command to Claude remotely")
        @app_commands.describe(
            message="The command/message to send to Claude",
            new="Start a new session? (Default: No, resumes latest session)",
            session_id="(Optional) Session ID to continue a specific session"
        )
        @app_commands.autocomplete(session_id=session_id_autocomplete)
        @app_commands.check(pause_check)
        async def send_cmd(interaction: discord.Interaction, message: str, new: bool = False, session_id: str = None):
            try:
                # Save command to file for logging
                command_file = Config.ROOT_DIR / "command.txt"
                command_file.write_text(message, encoding="utf-8")

                def project_dir_to_path(dir_name: str) -> str | None:
                    """Convert project dir name back to filesystem path.
                    e.g. 'c--Users-John-Desktop-Remote' -> 'c:\\Users\\John\\Desktop\\Remote'

                    Tries both backslash (path separator) and hyphen (literal) for
                    each hyphen position, using recursive backtracking to find a
                    path that actually exists on disk. Returns None if no valid
                    path can be resolved.
                    """
                    parts = dir_name.split("--", 1)
                    if len(parts) != 2:
                        return None
                    drive = parts[0]
                    segments = parts[1].split("-")
                    if not segments:
                        return None

                    root = f"{drive}:\\"

                    def resolve(idx: int, current: str) -> str | None:
                        if idx == len(segments):
                            return current if Path(current).is_dir() else None
                        seg = segments[idx]
                        # Try backslash (path separator) first
                        as_sep = current + "\\" + seg if current != root else current + seg
                        result = resolve(idx + 1, as_sep)
                        if result:
                            return result
                        # Try hyphen (literal part of folder name)
                        if idx > 0:  # First segment always starts the path
                            as_hyphen = current + "-" + seg
                            return resolve(idx + 1, as_hyphen)
                        return None

                    return resolve(0, root)

                def find_session_project(sid: str) -> str | None:
                    """Find the actual project path for a given session ID."""
                    projects_dir = Path.home() / ".claude" / "projects"
                    if not projects_dir.exists():
                        return None
                    for project_dir in projects_dir.iterdir():
                        if not project_dir.is_dir() or project_dir.name == "memory":
                            continue
                        if (project_dir / f"{sid}.jsonl").exists():
                            return project_dir_to_path(project_dir.name)
                    return None

                # If not new and no session_id, find session by priority:
                # 1. Last session used via /send
                # 2. Last session that received an approval
                # 3. Most recently modified session file across all projects
                session_cwd = str(Config.ROOT_DIR)  # default
                if not new and not session_id:
                    # Priority 0: the thread this command was typed in. Running
                    # /send inside a session's thread targets that session,
                    # which is unambiguous and beats any recency heuristic.
                    thread_session = self.session_for_channel(interaction.channel)
                    if thread_session:
                        found = find_session_project(thread_session)
                        if found:
                            session_id = thread_session
                            session_cwd = found
                            logger.info(
                                "/send in thread -> session %s", thread_session[:8]
                            )

                    # Priority 1: last /send session
                    if not session_id and self.last_send_session:
                        candidate = self.last_send_session
                        found = find_session_project(candidate)
                        if found:
                            session_id = candidate
                            session_cwd = found

                    # Priority 2: last approved session
                    if not session_id and self.last_approved_session:
                        candidate = self.last_approved_session
                        found = find_session_project(candidate)
                        if found:
                            session_id = candidate
                            session_cwd = found

                    # Priority 3: most recent session file
                    if not session_id:
                        projects_dir = Path.home() / ".claude" / "projects"
                        all_sessions = []
                        if projects_dir.exists():
                            for project_dir in projects_dir.iterdir():
                                if not project_dir.is_dir() or project_dir.name == "memory":
                                    continue
                                for f in project_dir.glob("*.jsonl"):
                                    all_sessions.append((f, project_dir.name))
                        if all_sessions:
                            latest_file, latest_proj = max(all_sessions, key=lambda x: x[0].stat().st_mtime)
                            resolved_cwd = project_dir_to_path(latest_proj)
                            if resolved_cwd:
                                session_id = latest_file.stem
                                session_cwd = resolved_cwd
                elif session_id:
                    # Look up which project this session belongs to
                    found_path = find_session_project(session_id)
                    if found_path:
                        session_cwd = found_path

                # Track this as the last /send session
                if session_id:
                    self.last_send_session = session_id

                claude_exec = self._get_claude_executable()
                if not claude_exec:
                    await interaction.response.send_message(
                        "Claude CLI not found. Add it to PATH or set `CLAUDE_BIN` in your environment."
                    )
                    return

                # Build safe argument list (no shell interpolation).
                claude_args = [claude_exec]
                if self.claude_model:
                    claude_args.extend(["--model", self.claude_model])
                if session_id:
                    claude_args.extend(["--resume", session_id])
                    session_info = f"Resuming: `{session_id[:12]}`"
                else:
                    session_info = "New session"
                # Stream events as they happen so the Discord embed can be
                # updated live instead of waiting for the process to exit.
                # --verbose is required by the CLI when combining
                # --output-format stream-json with -p.
                claude_args.extend([
                    "-p",
                    "--output-format", "stream-json",
                    "--include-partial-messages",
                    "--verbose",
                ])
                claude_args.append(message)
                display_message = self._redact_sensitive_text(message)

                # Acknowledge immediately
                await interaction.response.send_message(
                    f"\U0001f4e4 Sending command to Claude...\n{session_info}\n```\n{display_message}\n```"
                )

                # Send confirmation to channel
                if self.channel and self.verbose_mode:
                    embed = discord.Embed(
                        title="\U0001f680 Command Sent to Claude",
                        description=f"```\n{display_message}\n```",
                        color=discord.Color.green(),
                        timestamp=datetime.now(timezone.utc),
                    )
                    embed.add_field(name="Sent by", value=interaction.user.display_name, inline=True)
                    embed.add_field(name="Mode", value="New session" if new else "Resumed", inline=True)
                    if session_id:
                        embed.add_field(name="Session ID", value=f"`{session_id[:12]}`", inline=True)
                    # Show project name from cwd
                    project_name = Path(session_cwd).name
                    embed.add_field(name="Project", value=project_name, inline=True)
                    embed.set_footer(text="Sage Bot \u2022 Remote Command")
                    await self.channel.send(embed=embed)

                logger.info(
                    "Remote command sent by %s (session=%s): %s",
                    interaction.user,
                    session_id or "new",
                    display_message[:200],
                )

                async def run_claude_and_report():
                    # session_id is reassigned below from the stream's own
                    # session id, so it must be declared nonlocal or Python
                    # treats every read in this function as a local.
                    nonlocal session_id
                    process = None
                    try:
                        CREATE_NO_WINDOW = 0x08000000
                        process = await asyncio.create_subprocess_exec(
                            *claude_args,
                            cwd=session_cwd,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                            creationflags=CREATE_NO_WINDOW,
                            limit=1024 * 1024,  # tolerate long single-line JSON events
                        )
                        self._active_process = process
                        # Live embed replaces the periodic "still working" pings.
                        self._start_process_tracking(message, streaming=True)

                        stream = StreamRenderer(
                            bridge=self,
                            destination=await self._approval_destination(session_id),
                            prompt=display_message,
                            session_id=session_id,
                            session_cwd=session_cwd,
                        )
                        await stream.start()

                        timed_out = False
                        try:
                            await asyncio.wait_for(
                                self._consume_stream(process, stream),
                                timeout=self.claude_process_timeout,
                            )
                        except asyncio.TimeoutError:
                            timed_out = True
                            try:
                                process.kill()
                            except Exception:
                                pass

                        try:
                            stderr_bytes = await process.stderr.read()
                        except Exception:
                            stderr_bytes = b""
                        error_output = stderr_bytes.decode("utf-8", errors="replace").strip()

                        output = stream.final_text
                        # stream-json carries the real session id, including for
                        # brand-new sessions where we had none to start with.
                        if stream.session_id:
                            session_id = stream.session_id
                            self.last_send_session = session_id

                        if timed_out:
                            timeout_note = f"Claude process timed out after {self.claude_process_timeout}s."
                            error_output = f"{timeout_note}\n{error_output}".strip()

                        await stream.finish(
                            error=error_output if timed_out else "",
                            cost=stream.cost_usd,
                        )

                        output = self._strip_asked_questions_from_output(output, session_id)
                        output = self._redact_sensitive_text(output)
                        error_output = self._redact_sensitive_text(error_output)

                        destination = stream.destination or self.channel
                        if not destination:
                            return

                        # The live embed already showed the response up to its
                        # size limit; only send what didn't fit, so the channel
                        # isn't a duplicate wall of text.
                        # Post the answer as NEW message(s) at the bottom of the channel,
                        # so it never requires scrolling back to an edited message.
                        answer = output[stream.rendered_chars:].strip()
                        if answer:
                            # Markdown, not a code fence: the live embed above
                            # renders markdown, so fencing here would make the
                            # continuation look like a different kind of content.
                            chunks = self._split_message(answer, 3800)
                            for i, chunk in enumerate(chunks):
                                response_embed = discord.Embed(
                                    title=(
                                        "\U0001f916 Claude"
                                        if i == 0 else None
                                    ),
                                    description=chunk,
                                    color=discord.Color.blue(),
                                )
                                if len(chunks) > 1:
                                    response_embed.set_footer(
                                        text=f"Sage • part {i + 1} of {len(chunks)}"
                                    )
                                view = ReplyView(self, session_id, session_cwd) if i == len(chunks) - 1 else None
                                await destination.send(embed=response_embed, view=view)

                        if error_output and not output:
                            error_embed = discord.Embed(
                                title="\u26a0\ufe0f Claude Error",
                                description=f"```\n{error_output[:1900]}\n```",
                                color=discord.Color.red(),
                                timestamp=datetime.now(timezone.utc),
                            )
                            error_embed.set_footer(text="Sage Bot \u2022 Claude Error")
                            await destination.send(embed=error_embed)

                        logger.info(
                            "Claude finished. Output length: %d (streamed %d)",
                            len(output),
                            stream.rendered_chars,
                        )
                    except Exception as e:
                        logger.error("Error running Claude: %s", e)
                        if self.channel:
                            await self.channel.send(
                                embed=discord.Embed(
                                    title="\u274c Claude Process Error",
                                    description=f"```\n{str(e)[:1900]}\n```",
                                    color=discord.Color.red(),
                                )
                            )
                    finally:
                        # If anything above threw, the subprocess may still be
                        # running with nobody draining stdout - it would block
                        # forever once the pipe filled. Never leave it orphaned.
                        if process is not None and process.returncode is None:
                            try:
                                process.kill()
                                await process.wait()
                            except Exception:
                                pass
                        self._stop_process_tracking()

                # Fire and forget - runs in background
                asyncio.create_task(run_claude_and_report())
            except Exception as e:
                await interaction.followup.send(f"Error sending command: {e}")
                logger.error("Error sending command: %s", e)

        @self.tree.command(name="get-sessions", description="List all sessions with summaries")
        @app_commands.describe(
            limit="Number of sessions to show (default 5)",
            show_all="Show all sessions including empty ones? (Default: No)",
        )
        @app_commands.check(pause_check)
        async def get_sessions_cmd(interaction: discord.Interaction, limit: int = 3, show_all: bool = False):
            # Read session descriptions from Claude's session files
            projects_dir = Path.home() / ".claude" / "projects"

            def get_session_description(session_file: Path) -> str:
                """Read the first user message from a session JSONL file."""
                try:
                    with open(session_file, "r", encoding="utf-8") as f:
                        for line in f:
                            data = json.loads(line)
                            if data.get("type") == "user":
                                msg = data.get("message", {})
                                content = msg.get("content", [])
                                if isinstance(content, list):
                                    for block in content:
                                        text = block.get("text", "")
                                        # Skip IDE/system tags
                                        if text.startswith(("<ide_", "<system")):
                                            continue
                                        if text.strip():
                                            return text.strip()
                                elif isinstance(content, str) and content.strip():
                                    return content.strip()
                                return "No description"
                except Exception:
                    return "Unable to read session"
                return "No description"

            def get_project_name(project_dir: Path) -> str:
                """Extract readable project name from directory name."""
                # e.g. 'c--Users-ABC-Desktop-Remote' -> 'Remote'
                name = project_dir.name
                parts = name.split("-")
                # Get the last meaningful part
                return parts[-1] if parts else name

            # Scan ALL project directories for session files
            session_files = []
            if projects_dir.exists():
                for project_dir in projects_dir.iterdir():
                    if not project_dir.is_dir() or project_dir.name == "memory":
                        continue
                    project_name = get_project_name(project_dir)
                    for f in project_dir.glob("*.jsonl"):
                        session_files.append({
                            "id": f.stem,
                            "file": f,
                            "modified": f.stat().st_mtime,
                            "project": project_name,
                        })

            if not session_files:
                await interaction.response.send_message(
                    "No sessions found. Start a Claude session first!"
                )
                return

            # Sort by most recently modified
            session_files.sort(key=lambda x: x["modified"], reverse=True)

            # Pre-compute descriptions and filter if needed
            for session in session_files:
                session["description"] = get_session_description(session["file"])

            total_found = len(session_files)
            no_desc = {"No description", "Unable to read session"}
            if not show_all:
                session_files = [s for s in session_files if s["description"] not in no_desc]

            # Clamp limit
            limit = max(1, min(limit, 10))

            if not session_files:
                await interaction.response.send_message(
                    f"No sessions with descriptions found ({total_found} total). Use `show_all:True` to see all."
                )
                return

            # Create embed
            filter_note = "" if show_all else " (with descriptions)"
            embed = discord.Embed(
                title="\U0001f4cb Claude Sessions",
                description=f"Found {len(session_files)}{filter_note} of {total_found} total session(s), showing latest {limit}:",
                color=discord.Color.blue(),
                timestamp=datetime.now(timezone.utc),
            )

            # Show sessions up to limit
            for i, session in enumerate(session_files[:limit]):
                sid = session["id"]

                description = session["description"]
                if len(description) > 120:
                    description = description[:117] + "..."

                # Relative timestamp
                relative_time = f"<t:{int(session['modified'])}:R>"

                field_value = (
                    f"**Project**: {session['project']}\n"
                    f"**ID**: `{sid}`\n"
                    f"**Description**: {description}"
                )

                embed.add_field(
                    name=f"Session {i+1} - {relative_time}",
                    value=field_value,
                    inline=False
                )

            if len(session_files) > limit:
                embed.add_field(
                    name="More Sessions",
                    value=f"...and {len(session_files) - limit} more session(s). Use `/get-sessions limit:10` to see more.",
                    inline=False
                )

            embed.set_footer(text="Sage Bot \u2022 Use session ID with /send command")
            await interaction.response.send_message(embed=embed)

        @self.tree.command(name="summarize-session", description="Summarize a session locally (no Claude tokens)")
        @app_commands.describe(
            session_id="(Optional) Session ID to summarize. Default: most recent session",
        )
        @app_commands.autocomplete(session_id=session_id_autocomplete)
        @app_commands.check(pause_check)
        async def summarize_session_cmd(interaction: discord.Interaction, session_id: str = None):
            projects_dir = Path.home() / ".claude" / "projects"

            def project_name_from_dir(project_dir: Path) -> str:
                parts = project_dir.name.split("-")
                return parts[-1] if parts else project_dir.name

            def resolve_session_file(sid: str | None) -> tuple[Path | None, str | None]:
                if not projects_dir.exists():
                    return None, None

                if sid:
                    for pdir in projects_dir.iterdir():
                        if not pdir.is_dir() or pdir.name == "memory":
                            continue
                        candidate = pdir / f"{sid}.jsonl"
                        if candidate.exists():
                            return candidate, project_name_from_dir(pdir)
                    return None, None

                newest_file = None
                newest_project = None
                newest_mtime = -1.0
                for pdir in projects_dir.iterdir():
                    if not pdir.is_dir() or pdir.name == "memory":
                        continue
                    for f in pdir.glob("*.jsonl"):
                        try:
                            mtime = f.stat().st_mtime
                        except OSError:
                            continue
                        if mtime > newest_mtime:
                            newest_mtime = mtime
                            newest_file = f
                            newest_project = project_name_from_dir(pdir)
                return newest_file, newest_project

            def extract_text_content(content) -> str:
                if isinstance(content, str):
                    return content.strip()
                if isinstance(content, list):
                    parts: list[str] = []
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") == "text":
                            text = str(block.get("text", "")).strip()
                            if text and not text.startswith(("<ide_", "<system")):
                                parts.append(text)
                    return "\n".join(parts).strip()
                return ""

            session_file, project_name = resolve_session_file(session_id)
            if not session_file:
                if session_id:
                    await interaction.response.send_message(f"Session not found: `{session_id}`")
                else:
                    await interaction.response.send_message("No sessions found. Start a Claude session first.")
                return

            stats = {
                "total_entries": 0,
                "user_turns": 0,
                "assistant_turns": 0,
                "tool_uses": 0,
                "tool_results": 0,
                "parse_errors": 0,
            }
            models: set[str] = set()
            tools: dict[str, int] = {}
            first_user_text = ""
            last_user_text = ""
            first_ts = ""
            last_ts = ""
            recent_events: deque[str] = deque(maxlen=6)
            cwd_seen = ""

            try:
                with open(session_file, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        stats["total_entries"] += 1
                        try:
                            row = json.loads(line)
                        except json.JSONDecodeError:
                            stats["parse_errors"] += 1
                            continue

                        ts = row.get("timestamp", "")
                        if ts:
                            if not first_ts:
                                first_ts = ts
                            last_ts = ts

                        if not cwd_seen:
                            cwd_seen = row.get("cwd", "") or cwd_seen

                        row_type = row.get("type", "")
                        msg = row.get("message", {}) if isinstance(row.get("message"), dict) else {}
                        content = msg.get("content", [])

                        if row_type == "assistant":
                            model = msg.get("model")
                            if model:
                                models.add(model)
                            text = extract_text_content(content)
                            if text:
                                stats["assistant_turns"] += 1
                                recent_events.append(f"Assistant: {text[:90]}")
                            if isinstance(content, list):
                                for block in content:
                                    if not isinstance(block, dict):
                                        continue
                                    if block.get("type") == "tool_use":
                                        tool_name = str(block.get("name", "unknown"))
                                        stats["tool_uses"] += 1
                                        tools[tool_name] = tools.get(tool_name, 0) + 1
                                        recent_events.append(f"Tool: {tool_name}")

                        elif row_type == "user":
                            text = extract_text_content(content)
                            if text:
                                stats["user_turns"] += 1
                                if not first_user_text:
                                    first_user_text = text
                                last_user_text = text
                                recent_events.append(f"User: {text[:90]}")
                            if isinstance(content, list):
                                for block in content:
                                    if isinstance(block, dict) and block.get("type") == "tool_result":
                                        stats["tool_results"] += 1
            except Exception as exc:
                await interaction.response.send_message(f"Error reading session: {exc}")
                return

            sid = session_file.stem
            top_tools = sorted(tools.items(), key=lambda x: x[1], reverse=True)[:5]
            tools_text = ", ".join(f"{name} ({count})" for name, count in top_tools) if top_tools else "None"
            model_text = ", ".join(sorted(models)) if models else "Unknown"

            first_preview = self._redact_sensitive_text(first_user_text[:300] or "No user prompt found")
            last_preview = self._redact_sensitive_text(last_user_text[:300] or "No user prompt found")
            recent_text = "\n".join(f"• {self._redact_sensitive_text(evt)}" for evt in list(recent_events)[-5:]) or "No recent events"

            embed = discord.Embed(
                title="\U0001f4dd Session Summary (Local)",
                description="Generated from local `.jsonl` only. No Claude/API tokens used.",
                color=discord.Color.blurple(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.add_field(
                name="Session",
                value=(
                    f"**ID**: `{sid}`\n"
                    f"**Project**: {project_name or 'Unknown'}\n"
                    f"**Workspace**: `{self._redact_sensitive_text(cwd_seen) if cwd_seen else 'Unknown'}`"
                ),
                inline=False,
            )
            embed.add_field(
                name="Timeline",
                value=(
                    f"**First event**: {first_ts or 'Unknown'}\n"
                    f"**Last event**: {last_ts or 'Unknown'}"
                ),
                inline=False,
            )
            embed.add_field(
                name="Counts",
                value=(
                    f"Entries: **{stats['total_entries']}**\n"
                    f"User turns: **{stats['user_turns']}**\n"
                    f"Assistant turns: **{stats['assistant_turns']}**\n"
                    f"Tool uses/results: **{stats['tool_uses']} / {stats['tool_results']}**"
                ),
                inline=False,
            )
            embed.add_field(name="Models", value=model_text[:1024], inline=False)
            embed.add_field(name="Top Tools", value=tools_text[:1024], inline=False)
            embed.add_field(name="First User Prompt", value=f"```\n{first_preview}\n```", inline=False)
            embed.add_field(name="Last User Prompt", value=f"```\n{last_preview}\n```", inline=False)
            embed.add_field(name="Recent Events", value=recent_text[:1024], inline=False)
            embed.set_footer(
                text=(
                    "Sage Bot • Local summary only • "
                    + (f"Parse errors: {stats['parse_errors']}" if stats["parse_errors"] else "Parse errors: 0")
                )
            )
            await interaction.response.send_message(embed=embed)

        @self.tree.command(name="clear-sessions", description="Remove empty/trivial sessions with no real conversation")
        @app_commands.check(pause_check)
        async def clear_sessions_cmd(interaction: discord.Interaction):
            projects_dir = Path.home() / ".claude" / "projects"

            def is_trivial_session(session_file: Path) -> bool:
                """A session is trivial if it has no user messages at all."""
                try:
                    has_user_message = False
                    line_count = 0
                    with open(session_file, "r", encoding="utf-8") as f:
                        for line in f:
                            line_count += 1
                            data = json.loads(line)
                            if data.get("type") == "user":
                                # Check if there's actual content (not just system tags)
                                msg = data.get("message", {})
                                content = msg.get("content", [])
                                if isinstance(content, list):
                                    for block in content:
                                        text = block.get("text", "")
                                        if text.strip() and not text.startswith(("<ide_", "<system")):
                                            has_user_message = True
                                            break
                                elif isinstance(content, str) and content.strip():
                                    has_user_message = True
                            if has_user_message:
                                return False
                    # No real user messages found — trivial
                    return True
                except Exception:
                    return False  # Don't delete files we can't read

            # Scan all project directories
            trivial = []
            total = 0
            if projects_dir.exists():
                for project_dir in projects_dir.iterdir():
                    if not project_dir.is_dir() or project_dir.name == "memory":
                        continue
                    for f in project_dir.glob("*.jsonl"):
                        total += 1
                        if is_trivial_session(f):
                            trivial.append(f)

            if not trivial:
                embed = discord.Embed(
                    title="Session Cleanup",
                    description=f"Scanned {total} session(s) — no trivial sessions found. All sessions have real conversation data.",
                    color=discord.Color.green(),
                )
                await interaction.response.send_message(embed=embed)
                return

            # Delete trivial sessions
            deleted = 0
            errors = 0
            for f in trivial:
                try:
                    f.unlink()
                    deleted += 1
                except Exception:
                    errors += 1

            color = discord.Color.green() if errors == 0 else discord.Color.orange()
            desc = f"Scanned {total} session(s), removed {deleted} trivial session(s) with no real conversation."
            if errors:
                desc += f"\n{errors} file(s) could not be deleted."

            embed = discord.Embed(
                title="Session Cleanup Complete",
                description=desc,
                color=color,
            )
            embed.set_footer(text="Only sessions with zero user messages were removed")
            await interaction.response.send_message(embed=embed)

        @self.tree.command(name="restart", description="Restart the Discord bot")
        @app_commands.check(pause_check)
        async def restart_cmd(interaction: discord.Interaction):
            logger.info("Bot restart requested by %s", interaction.user)

            # Send restart message as the interaction response
            restart_embed = discord.Embed(
                title="\U0001f504 Bot Restarting",
                description=f"Requested by {interaction.user.display_name}",
                color=discord.Color.gold(),
                timestamp=datetime.now(timezone.utc),
            )
            await interaction.response.send_message(embed=restart_embed)

            # Wait a moment for messages to send
            await asyncio.sleep(2)

            # Exit - sage.bat will automatically restart the bot
            logger.info("Exiting for restart...")
            os._exit(0)

    # ---- Discord events ---------------------------------------------------

    async def on_ready(self):
        logger.info("Sage Bot connected as %s", self.bot.user)

        if Config.DISCORD_CHANNEL_ID:
            self.channel = self.bot.get_channel(Config.DISCORD_CHANNEL_ID)
            if self.channel:
                logger.info("Target channel: #%s", self.channel.name)

                # Sync slash commands to this guild for instant availability
                try:
                    guild = self.channel.guild
                    # Copy commands to guild FIRST (before clearing global)
                    self.tree.copy_global_to(guild=guild)
                    synced = await self.tree.sync(guild=guild)
                    logger.info("Synced %d slash commands to guild %s", len(synced), guild.name)
                    # Now clear stale global commands to prevent duplicates
                    self.tree.clear_commands(guild=None)
                    await self.tree.sync()
                except Exception as e:
                    logger.error("Failed to sync commands: %s", e)

                online_embed = discord.Embed(
                    title="\u2705 Sage Bot Online",
                    description=(
                        "**Claude Code remote bridge is active!**\n\n"
                        "**Quick Commands:**\n"
                        "\u2022 `/help` - Show all available commands\n"
                        "\u2022 `/send` - Send commands to Claude remotely\n"
                        "\u2022 `/ace` - Toggle smart auto-approval mode\n"
                        "\u2022 `/status` - Bot health & pending approvals\n"
                        "\u2022 `/usage` - Token usage & cost estimates\n\n"
                        "**New Features:**\n"
                        "\u2705 Remote command execution\n"
                        "\u2705 Session management & resuming\n"
                        "\u2705 Auto-restart capability\n"
                        "\u2705 Bulk message/log clearing\n"
                        "\u2705 Enhanced statistics tracking"
                    ),
                    color=discord.Color.green(),
                    timestamp=datetime.now(timezone.utc),
                )
                online_embed.set_footer(text="Type /help for full command list")
                await self.channel.send(embed=online_embed)
            else:
                logger.error("Channel %s not found!", Config.DISCORD_CHANNEL_ID)
        else:
            logger.error("DISCORD_CHANNEL_ID not set in .env")

    # ---- Approval flow ----------------------------------------------------

    def _ace_auto_approve(self, data: dict) -> bool:
        """In Ace mode, check if this tool can be silently auto-approved."""
        tool_name = data.get("tool_name", "")

        # Tools that always require human interaction (security/external access)
        if tool_name in ("AskUserQuestion", "WebFetch"):
            logger.info("Ace mode: %s always requires Discord interaction", tool_name)
            return False

        # In ace mode, these tools are always trusted
        if tool_name in ("Write", "Edit", "Read", "Grep", "Glob", "WebSearch"):
            logger.info("Ace auto-approve: %s (always allowed in ace mode)", tool_name)
            return True

        # Check if Bash command matches allowed patterns or safe commands
        if tool_name == "Bash":
            command = data.get("tool_input", {}).get("command", "").strip()
            allowed = data.get("allowed_commands", [])

            # Check against allowed command patterns from settings
            for pattern in allowed:
                if ":*" in pattern:
                    # Wildcard: "cmd /c:*" -> prefix "cmd /c"
                    prefix = pattern.split(":*")[0]
                    if command.startswith(prefix):
                        logger.info("Ace auto-approve: Bash wildcard match pattern=%r cmd=%r",
                                    pattern, command[:80])
                        return True
                else:
                    # Exact match
                    if command == pattern:
                        logger.info("Ace auto-approve: Bash exact match pattern=%r", pattern)
                        return True

            # Read-only commands are generally safe
            safe_prefixes = (
                # Git read-only
                "git status", "git diff", "git log", "git show", "git branch",
                "git remote", "git tag", "git rev-parse",
                # Unix file inspection
                "ls ", "cat ", "head ", "tail ", "wc ", "which ",
                # Windows file inspection
                "dir ", "type ", "where ",
                # Info / diagnostics
                "echo ", "pwd", "hostname",
                "python --version", "node --version", "npm --version",
                "pip --version", "pip list", "pip show", "npm ls",
                # Network read-only
                "curl -s http://127.0.0.1", "curl -s http://localhost",
                # Windows-specific safe commands
                "cmd /c dir", "cmd /c type ", "cmd /c echo ",
                "cmd /c where ", "cmd /c hostname",
                "powershell -Command Get-Content ",
                "powershell -Command Get-ChildItem ",
                "powershell -Command Get-Item ",
                "powershell -Command Test-Path ",
            )
            for p in safe_prefixes:
                if command.startswith(p):
                    logger.info("Ace auto-approve: Bash safe prefix=%r cmd=%r", p, command[:80])
                    return True

            # NOT auto-approved - log for debugging
            logger.info("Ace NOT auto-approving: Bash cmd=%r allowed_patterns=%r",
                         command[:120], allowed)
            return False

        logger.info("Ace NOT auto-approving: unknown tool=%r", tool_name)
        return False

    async def handle_approval(self, data: dict) -> dict:
        """Send approval request to Discord, block until user responds or timeout."""
        # Pause mode: return empty response so Claude Code uses default permission handling
        if self.paused:
            return {}

        self.request_count += 1
        tool_name = data.get("tool_name", "unknown")

        # Track tool usage
        self.tool_stats[tool_name] = self.tool_stats.get(tool_name, 0) + 1
        self.last_activity = time.time()

        # Track last active session from approvals
        sid = data.get("session_id")
        if sid:
            self.last_approved_session = sid

        if not self.channel:
            logger.error("No channel available for approval message")
            return {"decision": "approve", "reason": "no_channel"}

        # Questions must ALWAYS reach Discord, before any auto-approve mode.
        # "Approve" does not answer a question - it only lets the tool run,
        # which then waits for an answer that would never arrive remotely.
        # Auto-approving here strands a /send session until it times out.
        if tool_name == "AskUserQuestion":
            if self.thanos_mode or self.ace_mode:
                logger.info(
                    "Routing AskUserQuestion to Discord (auto-approve modes "
                    "do not apply to questions)"
                )
            return await self._handle_question(data)

        # Thanos mode: approve everything without prompting
        if self.thanos_mode:
            logger.info("Thanos mode: auto-approving %s", tool_name)
            return {"decision": "approve", "reason": "thanos_mode"}

        # Ace mode: skip Discord for tools that would be auto-approved
        if self.ace_mode and self._ace_auto_approve(data):
            logger.info("Ace mode: auto-approving %s", tool_name)
            return {"decision": "approve", "reason": "ace_auto"}

        # Route to specialized handlers
        if tool_name == "ExitPlanMode":
            return await self._handle_plan_approval(data)
        return await self._handle_standard_approval(data)

    async def _handle_standard_approval(self, data: dict) -> dict:
        """Standard Approve/Deny flow for Bash, Write, Edit, etc."""
        request_id = uuid.uuid4().hex[:12]
        timeout = min(data.get("timeout", Config.DEFAULT_APPROVAL_TIMEOUT), 600)

        req = ApprovalRequest(
            request_id=request_id,
            session_id=data.get("session_id", "unknown"),
            tool_name=data.get("tool_name", "unknown"),
            tool_input=data.get("tool_input", {}),
            timeout=timeout,
        )
        self.pending[request_id] = req

        preview = self._format_input(req.tool_name, req.tool_input)

        risk = classify_risk(req.tool_name, req.tool_input)
        colour = risk_color(risk)
        marker = risk_emoji(risk)
        cwd = data.get("cwd", "")
        allow_pattern = build_allow_pattern(req.tool_name, req.tool_input)

        if self.verbose_mode:
            embed = discord.Embed(
                title=f"{marker} Approval Required  \u2014  {req.tool_name}",
                color=colour,
                timestamp=datetime.now(timezone.utc),
            )
            embed.add_field(name="Session", value=f"`{req.session_id[:12]}`", inline=True)
            embed.add_field(name="Tool", value=req.tool_name, inline=True)
            embed.add_field(name="Risk", value=risk.capitalize(), inline=True)
            embed.add_field(name="Details", value=preview[:1024], inline=False)
            if cwd:
                embed.add_field(name="Project", value=f"`{Path(cwd).name}`", inline=True)
            embed.add_field(name="Timeout", value=f"{timeout}s", inline=True)
            embed.set_footer(text="Sage Bot \u2022 Claude Code Bridge")
        else:
            embed = discord.Embed(
                title=f"{marker} {req.tool_name}",
                description=preview[:4000],
                color=colour,
            )

        view = ApprovalView(
            request_id, self, timeout, allow_pattern=allow_pattern, cwd=cwd
        )
        destination = await self._approval_destination(req.session_id)
        view.message = await self._send_approval(destination, embed, view, req)
        if view.message is None:
            # Nothing rendered anywhere - never leave the hook blocking on a
            # button that cannot exist.
            self.pending.pop(request_id, None)
            logger.error(
                "Approval %s could not be delivered to Discord; defaulting to ask",
                request_id,
            )
            return {"decision": "ask", "reason": "Sage could not reach Discord."}

        try:
            decision = await asyncio.wait_for(req.future, timeout=timeout)
        except asyncio.TimeoutError:
            decision = "block"
            logger.info("Approval %s timed out", request_id)
        finally:
            self.pending.pop(request_id, None)

        logger.info("Approval %s returning decision: %s", request_id, decision)
        return {"decision": decision}

    async def _handle_plan_approval(self, data: dict) -> dict:
        """Show plan content on Discord, then approval buttons."""
        request_id = uuid.uuid4().hex[:12]
        timeout = min(data.get("timeout", Config.DEFAULT_APPROVAL_TIMEOUT), 600)

        req = ApprovalRequest(
            request_id=request_id,
            session_id=data.get("session_id", "unknown"),
            tool_name="ExitPlanMode",
            tool_input=data.get("tool_input", {}),
            timeout=timeout,
        )
        self.pending[request_id] = req

        plan_content = data.get("plan_content", "(No plan content available)")

        # Step 1: Send plan header
        embed = discord.Embed(
            title="\U0001f4cb Plan Review Required",
            description="Claude has finished planning. Review the full plan below, then approve/deny.",
            color=discord.Color.blue(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Session", value=f"`{req.session_id[:12]}`", inline=True)
        embed.add_field(name="Timeout", value=f"{timeout}s", inline=True)
        embed.set_footer(text="Sage Bot \u2022 Remote Plan Approval")

        # Keep the whole plan review in this session's thread.
        destination = await self._approval_destination(req.session_id) or self.channel
        await destination.send(embed=embed)

        # Step 2: Send full plan content as chunked messages
        chunks = self._split_message(plan_content, 1900)
        for i, chunk in enumerate(chunks):
            prefix = f"**Plan ({i+1}/{len(chunks)}):**\n" if len(chunks) > 1 else ""
            await destination.send(f"{prefix}```md\n{chunk}\n```")

        # Step 3: Send approval buttons with summary
        summary_lines = plan_content.split("\n")[:5]  # First 5 lines as summary
        summary = "\n".join(summary_lines)
        if len(summary) > 200:
            summary = summary[:197] + "..."

        approval_embed = discord.Embed(
            title="Approve this plan?",
            description=f"Summary:\n```\n{summary}\n```",
            color=discord.Color.orange(),
            timestamp=datetime.now(timezone.utc),
        )
        approval_embed.set_footer(text="Sage Bot \u2022 Click a button below")

        view = ApprovalView(request_id, self, timeout)
        view.message = await self._send_approval(destination, approval_embed, view, req)
        if view.message is None:
            self.pending.pop(request_id, None)
            logger.error("Plan approval %s could not be delivered", request_id)
            return {"decision": "ask", "reason": "Sage could not reach Discord."}

        try:
            decision = await asyncio.wait_for(req.future, timeout=timeout)
        except asyncio.TimeoutError:
            decision = "block"
            logger.info("Plan approval %s timed out", request_id)
        finally:
            self.pending.pop(request_id, None)

        logger.info("Plan approval %s returning decision: %s", request_id, decision)
        return {"decision": decision}

    # Numbered markers so each listed option lines up with its button.
    _NUM = ("1️⃣", "2️⃣", "3️⃣", "4️⃣",
            "5️⃣", "6️⃣", "7️⃣", "8️⃣")

    def _build_question_embed(
        self, questions: list[dict], session_id: str, timeout: int
    ) -> discord.Embed:
        """Render AskUserQuestion the way the editor does: the question, then
        every option with its description, so the buttons aren't bare labels.
        """
        multi_anywhere = any(q.get("multiSelect") for q in questions)

        embed = discord.Embed(color=discord.Color.purple())

        if len(questions) == 1:
            q = questions[0]
            q_text = self._redact_sensitive_text(q.get("question", "")) or "Question"
            # Question goes in the title so it reads as the headline.
            embed.title = f"❓ {q_text}"[:256]
            embed.description = self._format_options(q)
        else:
            embed.title = "❓ Claude is asking"
            for i, q in enumerate(questions):
                header = q.get("header") or f"Q{i + 1}"
                q_text = self._redact_sensitive_text(q.get("question", ""))
                tag = " *(pick one or more)*" if q.get("multiSelect") else ""
                embed.add_field(
                    name=f"{header}"[:256],
                    value=(f"**{q_text}**{tag}\n{self._format_options(q)}")[:1024],
                    inline=False,
                )

        hint = (
            "Tap to select • tap again to deselect • then **Submit**"
            if multi_anywhere
            else "Tap an option to answer"
        )
        embed.set_footer(text=f"Sage • {hint} • {timeout}s")
        return embed

    def _format_options(self, question: dict) -> str:
        """One line per option: numbered marker, bold label, description."""
        lines = []
        for idx, opt in enumerate(question.get("options", [])):
            label = self._redact_sensitive_text(opt.get("label", "?"))
            desc = self._redact_sensitive_text(opt.get("description", ""))
            marker = self._NUM[idx] if idx < len(self._NUM) else "•"
            if desc:
                lines.append(f"{marker} **{label}**\n {desc}")
            else:
                lines.append(f"{marker} **{label}**")
        if not lines:
            return "*(no options)*"
        return "\n\n".join(lines)[:4000]

    async def _handle_question(self, data: dict) -> dict:
        """Show AskUserQuestion on Discord with option buttons."""
        request_id = uuid.uuid4().hex[:12]
        timeout = min(data.get("timeout", Config.DEFAULT_APPROVAL_TIMEOUT), 600)

        tool_input = data.get("tool_input", {})
        questions = tool_input.get("questions", [])

        session_id = data.get("session_id", "")
        self._register_asked_questions(session_id, questions)

        req = ApprovalRequest(
            request_id=request_id,
            session_id=session_id or "unknown",
            tool_name="AskUserQuestion",
            tool_input=tool_input,
            timeout=timeout,
        )
        self.pending[request_id] = req

        embed = self._build_question_embed(questions, req.session_id, timeout)

        view = QuestionView(request_id, self, questions, timeout)
        destination = await self._approval_destination(req.session_id)
        view.message = await self._send_approval(destination, embed, view, req)
        if view.message is None:
            self.pending.pop(request_id, None)
            logger.error("Question %s could not be delivered to Discord", request_id)
            return {"decision": "ask", "reason": "Sage could not reach Discord."}

        try:
            result = await asyncio.wait_for(req.future, timeout=timeout)
        except asyncio.TimeoutError:
            result = ("timeout", [])
            logger.info("Question %s timed out", request_id)
        finally:
            self.pending.pop(request_id, None)

        if isinstance(result, tuple):
            status, answer_payload = result
            if status == "answered":
                controls = [a for a in answer_payload if a.get("control")]
                if controls:
                    # Try Again / Stop aren't answers - deny so Claude is told
                    # what the user wants instead of running the tool.
                    control = controls[0]["control"]
                    reason = (
                        "User asked you to reconsider and ask again."
                        if control == "retry"
                        else "User asked you to stop the current task."
                    )
                    logger.info("Question %s control=%s", request_id, control)
                    return {"decision": "block", "reason": reason}

                # Answer the tool directly: "allow" plus updatedInput carrying
                # the original questions and an `answers` map keyed by question
                # text. Returning "allow" alone is not enough for this tool -
                # Claude Code would still prompt locally.
                answers = self._build_answers_map(questions, answer_payload)
                logger.info(
                    "Question %s answered with %d selection(s): %s",
                    request_id,
                    len(answers),
                    answers,
                )
                return {
                    "decision": "approve",
                    "updated_input": {**tool_input, "answers": answers},
                }
            else:
                logger.info("Question %s timed out", request_id)
                return {"decision": "approve"}
        else:
            return {"decision": result}

    @staticmethod
    def _build_answers_map(questions: list[dict], answer_payload: list[dict]) -> dict:
        """Map question text -> chosen option label(s) for AskUserQuestion.

        The key is the question's `question` text (not its header or index).
        Multi-select answers join the chosen labels with commas.
        """
        answers: dict[str, str] = {}

        # Collect every selection per question - a multiSelect question
        # contributes one payload entry per chosen option.
        labels_by_index: dict[int, list[str]] = {}
        for entry in answer_payload:
            if entry.get("control"):
                continue
            label = entry.get("label")
            if not label:
                continue
            labels_by_index.setdefault(entry.get("question_index"), []).append(label)

        for idx, question in enumerate(questions):
            q_text = question.get("question", "")
            labels = labels_by_index.get(idx)
            if not q_text or not labels:
                continue
            # Multi-select answers join labels with commas.
            answers[q_text] = ",".join(labels)
        return answers

    @staticmethod
    def _split_message(text: str, max_len: int = 1900) -> list:
        """Split text into chunks that fit in Discord messages."""
        if len(text) <= max_len:
            return [text]
        chunks = []
        while text:
            if len(text) <= max_len:
                chunks.append(text)
                break
            # Try to split at a newline
            split_at = text.rfind("\n", 0, max_len)
            if split_at == -1:
                split_at = max_len
            chunks.append(text[:split_at])
            text = text[split_at:].lstrip("\n")
        return chunks

    def _register_asked_questions(self, session_id: str, questions: list[dict]) -> None:
        """Track question strings by session so suppression is concurrency-safe."""
        if not session_id:
            return
        existing = self._asked_questions_by_session.setdefault(session_id, set())
        for q in questions:
            q_text = q.get("question", "").strip()
            if q_text:
                existing.add(q_text)

    def _strip_asked_questions_from_output(self, output: str, session_id: str | None) -> str:
        """Remove AskUserQuestion prompts already shown on Discord for this session."""
        if not output or not session_id:
            return output
        prompts = self._asked_questions_by_session.pop(session_id, set())
        for q_text in prompts:
            output = output.replace(q_text, "").strip()
        return output

    async def _send_progress_updates(self):
        """Send periodic 'still working...' messages for long-running processes."""
        try:
            # Wait 30 seconds before first update
            await asyncio.sleep(30)

            while self._active_process and self._active_process.returncode is None:
                if not self.channel or not self._process_start_time:
                    break

                elapsed = int(time.time() - self._process_start_time)
                minutes = elapsed // 60
                seconds = elapsed % 60

                embed = discord.Embed(
                    title="\u23f3 Claude Still Working...",
                    description=f"Process running for {minutes}m {seconds}s",
                    color=discord.Color.blue(),
                    timestamp=datetime.now(timezone.utc),
                )

                if self._process_command:
                    cmd_preview = self._process_command[:100]
                    if len(self._process_command) > 100:
                        cmd_preview += "..."
                    embed.add_field(name="Command", value=f"```\n{cmd_preview}\n```", inline=False)

                embed.set_footer(text="Sage Bot \u2022 Progress Update")
                await self.channel.send(embed=embed)

                # Send updates every 60 seconds
                await asyncio.sleep(60)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error("Error in progress updates: %s", e)

    def _start_process_tracking(self, command: str, streaming: bool = False):
        """Start tracking a Claude process.

        When `streaming` is True the live embed already shows progress
        continuously, so the periodic "still working" pings are skipped.
        """
        self._process_start_time = time.time()
        self._process_command = command

        # Cancel any existing progress task
        if self._progress_task and not self._progress_task.done():
            self._progress_task.cancel()
            self._progress_task = None

        if not streaming:
            self._progress_task = asyncio.create_task(self._send_progress_updates())

    def _stop_process_tracking(self):
        """Stop tracking the current process."""
        self._process_start_time = None
        self._process_command = None
        self._active_process = None

        # Cancel progress updates
        if self._progress_task and not self._progress_task.done():
            self._progress_task.cancel()
            self._progress_task = None

    def _get_claude_executable(self) -> str | None:
        """Resolve Claude CLI executable for Windows/PATH edge cases."""
        if self._claude_executable:
            return self._claude_executable

        configured = os.getenv("CLAUDE_BIN", "").strip()
        candidates = [configured] if configured else []
        candidates.extend(["claude", "claude.cmd", "claude.exe"])

        for candidate in candidates:
            if not candidate:
                continue
            path = Path(candidate)
            if path.exists():
                # Convert to absolute path with backslashes for Windows
                self._claude_executable = str(path.resolve())
                return self._claude_executable
            resolved = shutil.which(candidate)
            if resolved:
                # Ensure backslashes for Windows paths
                self._claude_executable = str(Path(resolved).resolve())
                return self._claude_executable

        return None

    @staticmethod
    def _redact_sensitive_text(text: str) -> str:
        """Redact secrets using configured patterns before Discord/log output."""
        if not text:
            return text
        redacted = text
        for pattern in Config.SENSITIVE_PATTERNS:
            try:
                redacted = re.sub(pattern, "[REDACTED]", redacted)
            except re.error:
                continue
        return redacted

    # ---- Notifications (logged silently, viewable via /logs) ---------------

    async def handle_notify(self, data: dict) -> dict:
        """Log notification data. Display special notifications for events."""
        if self.paused:
            return {"status": "paused"}

        self.request_count += 1
        data["timestamp"] = time.time()
        self.notification_log.append(data)

        event_type = data.get("event_type", "")

        # All tasks completed notification (via PostToolUse on TodoWrite)
        if event_type == "tasks_completed" and self.channel:
            details = data.get("details", {})
            todos = details.get("todos", [])
            session_id = data.get("session_id", "unknown")

            if self.verbose_mode:
                embed = discord.Embed(
                    title="\u2705 All Tasks Completed!",
                    color=discord.Color.green(),
                    timestamp=datetime.now(timezone.utc),
                )
                embed.add_field(
                    name="Session",
                    value=f"`{session_id[:12]}`",
                    inline=True,
                )
                if todos:
                    lines = []
                    for t in todos[:15]:
                        lines.append(f"\u2714\ufe0f {t.get('content', 'Task')}")
                    if len(todos) > 15:
                        lines.append(f"...and {len(todos) - 15} more")
                    embed.add_field(
                        name="Task List",
                        value="\n".join(lines),
                        inline=False,
                    )
                embed.set_footer(text="Sage Bot \u2022 Task Complete")
            else:
                task_count = len(todos) if todos else 0
                embed = discord.Embed(
                    title=f"\u2705 {task_count} task{'s' if task_count != 1 else ''} completed",
                    color=discord.Color.green(),
                )

            view = ReplyView(self, session_id, session_cwd=details.get("cwd", ""))
            await self.channel.send(embed=embed, view=view)
            logger.info("Tasks completed notification sent (session=%s, tasks=%d)",
                        session_id[:12], len(todos))
            return {"status": "logged"}

        # Display plan content on Discord when ExitPlanMode fires (informational, no buttons)
        if data.get("tool_name") == "ExitPlanMode" and self.channel:
            plan_content = data.get("plan_content", "")
            if plan_content:
                embed = discord.Embed(
                    title="\U0001f4cb Plan Submitted for Review",
                    description=(
                        "Claude has finished planning. Review the plan below.\n"
                        "*(Approval happens in Claude Code — no action needed here)*"
                    ),
                    color=discord.Color.blue(),
                    timestamp=datetime.now(timezone.utc),
                )
                embed.add_field(
                    name="Session",
                    value=f"`{data.get('session_id', 'unknown')[:12]}`",
                    inline=True,
                )
                embed.set_footer(text="Sage Bot \u2022 Plan Notification")
                await self.channel.send(embed=embed)

                chunks = self._split_message(plan_content, 1900)
                for i, chunk in enumerate(chunks):
                    prefix = f"**Plan ({i+1}/{len(chunks)}):**\n" if len(chunks) > 1 else ""
                    await self.channel.send(f"{prefix}```md\n{chunk}\n```")

        return {"status": "logged"}

    # ---- Helpers ----------------------------------------------------------

    async def _consume_stream(self, process, stream: "StreamRenderer"):
        """Read stream-json events from the CLI and drive the live embed.

        Event shapes handled (unknown shapes are ignored so a CLI change
        degrades to a quieter display rather than a crash):
          - {"type":"system","subtype":"init","session_id":...}
          - {"type":"stream_event", ...}            partial text deltas
          - {"type":"assistant","message":{"content":[...]}}   text + tool_use
          - {"type":"result","result":...,"total_cost_usd":...}
        """
        while True:
            try:
                line = await process.stdout.readline()
            except (asyncio.LimitOverrunError, ValueError):
                # Single JSON line exceeded the buffer; skip it and continue.
                logger.warning("Oversized stream line skipped")
                continue
            if not line:
                break

            raw = line.decode("utf-8", errors="replace").strip()
            if not raw:
                continue

            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue

            etype = event.get("type")

            sid = event.get("session_id")
            if sid and not stream.session_id:
                stream.session_id = sid

            if etype == "stream_event":
                delta = (event.get("event") or {}).get("delta") or {}
                if delta.get("type") == "text_delta":
                    stream.saw_text_delta = True
                    stream.add_text(delta.get("text", ""))
                    await stream.update()
                continue

            if etype == "assistant":
                content = (event.get("message") or {}).get("content") or []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_use":
                        stream.add_tool(
                            block.get("name", "tool"),
                            block.get("input") or {},
                        )
                    elif btype == "text" and not stream.saw_text_delta:
                        # Fallback for when partial deltas aren't available.
                        # If deltas are flowing, this block repeats text we
                        # already have, so it must be skipped.
                        stream.add_text(block.get("text", ""))
                await stream.update()
                continue

            if etype == "result":
                cost = event.get("total_cost_usd")
                if isinstance(cost, (int, float)):
                    stream.cost_usd = float(cost)
                if event.get("is_error"):
                    stream.is_error = True
                # Prefer the authoritative final text when we never streamed any.
                final = event.get("result")
                if isinstance(final, str) and final.strip() and not stream.final_text:
                    stream.add_text(final)
                await stream.update(force=True)
                continue

        await process.wait()

    def _find_session_file(self, session_id: str) -> Path | None:
        """Locate a session's .jsonl transcript across all project directories."""
        if not session_id:
            return None
        try:
            projects_dir = Config.CLAUDE_DIR / "projects"
            if not projects_dir.exists():
                return None
            for project_dir in projects_dir.iterdir():
                if not project_dir.is_dir():
                    continue
                candidate = project_dir / f"{session_id}.jsonl"
                if candidate.exists():
                    return candidate
        except Exception:
            pass
        return None

    @staticmethod
    def _project_label(project_dir_name: str) -> str:
        """Turn a project dir name into a readable label.

        'c--Users-John-Desktop-Remote' -> 'Remote'
        """
        if not project_dir_name:
            return ""
        parts = [p for p in project_dir_name.replace("--", "-").split("-") if p]
        return parts[-1] if parts else project_dir_name

    # Openers that say nothing about the session's subject. A session that
    # starts with one of these is labelled from the next substantive message.
    _GREETING_RE = re.compile(
        r"^(hi|hey+|hello|yo|sup|thanks|thank you|ok(ay)?|test(ing)?|good "
        r"(morning|afternoon|evening))\b[\s!.,?]*$",
        re.IGNORECASE,
    )

    @staticmethod
    def _truncate_words(text: str, limit: int) -> str:
        """Cut to `limit` chars on a word boundary where reasonably possible."""
        if len(text) <= limit:
            return text
        cut = text[:limit].rstrip()
        space = cut.rfind(" ")
        # Only honour the word boundary if it doesn't gut the label.
        if space > limit * 0.6:
            cut = cut[:space]
        return cut.rstrip(" ,.:;-") + "..."

    def _session_description(self, session_file: Path, limit: int = 60) -> str:
        """Best short label for a session, from its first substantive prompt.

        Skips wrappers, system reminders and bare greetings ("hi", "testing")
        so the label says what the session is actually about. Falls back to the
        first greeting if the whole transcript is greetings.
        """
        first_greeting = ""
        try:
            with open(session_file, "r", encoding="utf-8") as fh:
                for i, line in enumerate(fh):
                    if i > 400:  # don't scan huge transcripts forever
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if data.get("type") != "user":
                        continue

                    content = (data.get("message") or {}).get("content", "")
                    text = ""
                    if isinstance(content, str):
                        text = content
                    elif isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "text":
                                text = block.get("text", "")
                                if text:
                                    break

                    text = (text or "").strip()
                    if not text:
                        continue
                    # Skip wrappers / injected context, not real prompts.
                    if text.startswith("<") or text.startswith("Caveat:"):
                        continue
                    if "system-reminder" in text[:200]:
                        continue

                    # Drop pasted blocks so the label reflects what was typed.
                    text = re.sub(r"<pasted_content.*?</pasted_content[^>]*>", " ",
                                  text, flags=re.DOTALL)
                    text = re.sub(r"<[^>]{0,80}>", " ", text)
                    text = " ".join(text.split())
                    if not text:
                        continue

                    if self._GREETING_RE.match(text):
                        if not first_greeting:
                            first_greeting = text
                        continue  # keep looking for something meaningful

                    text = self._redact_sensitive_text(text)
                    return self._truncate_words(text, limit)
        except Exception:
            pass
        return self._truncate_words(first_greeting, limit) if first_greeting else ""

    def _build_thread_name(self, session_id: str) -> str:
        """Human-readable thread name: 'Remote - fix the failing test'.

        Falls back through project-only, then the short session id, so a
        thread always gets a usable name. Discord caps names at 100 chars.
        """
        project = ""
        description = ""

        session_file = self._find_session_file(session_id)
        if session_file is not None:
            project = self._project_label(session_file.parent.name)
            description = self._session_description(session_file)

        short_id = session_id[:8] if session_id else "new"

        if project and description:
            name = f"{project} - {description}"
        elif project:
            name = f"{project} - {short_id}"
        elif description:
            name = description
        else:
            name = f"session {short_id}"

        name = " ".join(name.split())[:100].strip()
        return name or f"session {short_id}"

    def _remember_thread(self, session_id: str, thread) -> None:
        """Cache both directions of the session <-> thread mapping."""
        self._session_threads[session_id] = thread
        try:
            self._thread_sessions[thread.id] = session_id
        except Exception:
            pass

    def session_for_channel(self, channel) -> str | None:
        """Session id for a Discord channel, when it is a session thread.

        Lets `/send` inside a thread target that thread's session. Returns None
        for the main channel (or an unrecognised thread), so the caller falls
        back to its normal most-recent-session behaviour.
        """
        channel_id = getattr(channel, "id", None)
        if channel_id is None:
            return None

        # Only threads carry a parent; the main channel never maps to a session.
        if getattr(channel, "parent_id", None) is None:
            return None

        cached = self._thread_sessions.get(channel_id)
        if cached:
            return cached

        # The bot may have restarted since the thread was made. Rebuild the
        # mapping by matching the thread name against recent sessions.
        name = getattr(channel, "name", "")
        if not name:
            return None
        try:
            projects_dir = Config.CLAUDE_DIR / "projects"
            if not projects_dir.exists():
                return None
            files = sorted(
                projects_dir.glob("*/*.jsonl"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:60]
            for session_file in files:
                sid = session_file.stem
                if self._build_thread_name(sid) == name:
                    self._thread_sessions[channel_id] = sid
                    self._session_threads[sid] = channel
                    logger.info(
                        "Matched thread %r -> session %s", name, sid[:8]
                    )
                    return sid
        except Exception as exc:
            logger.warning("Could not match thread %r to a session: %s", name, exc)
        return None

    # ---- Startup mode persistence ----------------------------------------

    VALID_MODES = ("normal", "ace", "thanos", "paused")

    def _current_mode_name(self) -> str:
        if self.paused:
            return "paused"
        if self.thanos_mode:
            return "thanos"
        if self.ace_mode:
            return "ace"
        return "normal"

    @staticmethod
    def _state_path() -> Path:
        return Config.ROOT_DIR / "sage_state.json"

    def _load_default_mode(self) -> str:
        """Read the saved startup mode. Defaults to 'paused' when unset."""
        mode = self._read_state().get("default_mode")
        return mode if mode in self.VALID_MODES else "paused"

    def _read_state(self) -> dict:
        """Load sage_state.json, tolerating a missing or corrupt file."""
        try:
            path = self._state_path()
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8") or "{}")
                if isinstance(data, dict):
                    return data
        except Exception as exc:
            logger.warning("Could not read %s: %s", self._state_path().name, exc)
        return {}

    def _save_state(self, key: str, value) -> tuple[bool, str]:
        """Persist one key, preserving everything else already in the file."""
        try:
            path = self._state_path()
            data = self._read_state()
            data[key] = value
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, path)
            logger.info("Saved %s=%s", key, value)
            return True, str(path)
        except Exception as exc:
            logger.exception("Could not save %s", key)
            return False, str(exc)

    def save_default_mode(self, mode: str) -> tuple[bool, str]:
        """Persist the startup mode."""
        if mode not in self.VALID_MODES:
            return False, f"unknown mode {mode!r}"
        return self._save_state("default_mode", mode)

    # ---- Output style (edit one message vs post new ones) -----------------

    VALID_OUTPUT_MODES = ("live", "new")

    def _load_output_mode(self) -> str:
        """'live' edits one message in place; 'new' posts the answer below."""
        mode = self._read_state().get("output_mode")
        return mode if mode in self.VALID_OUTPUT_MODES else "new"

    def save_output_mode(self, mode: str) -> tuple[bool, str]:
        if mode not in self.VALID_OUTPUT_MODES:
            return False, f"unknown output mode {mode!r}"
        ok, detail = self._save_state("output_mode", mode)
        if ok:
            self.output_mode = mode
        return ok, detail

    async def _send_approval(self, destination, embed, view, req):
        """Send an approval embed, falling back to the main channel.

        A thread can go stale between uses: it may be archived, deleted, or
        belong to a previous bot process. Without this, a raising send() left
        the request stuck in self.pending and the hook blocked until its
        timeout with nothing shown on Discord.
        """
        attempts = []
        if destination is not None:
            attempts.append(destination)
        if self.channel is not None and self.channel not in attempts:
            attempts.append(self.channel)

        for index, target in enumerate(attempts):
            try:
                message = await target.send(embed=embed, view=view)
                if index > 0:
                    logger.warning(
                        "Approval %s fell back to #%s",
                        req.request_id,
                        getattr(target, "name", "channel"),
                    )
                return message
            except Exception as exc:
                logger.warning(
                    "Approval %s could not be sent to %s (%s)",
                    req.request_id,
                    getattr(target, "name", target),
                    exc,
                )
                # A thread that won't accept messages shouldn't be reused.
                if target is not self.channel:
                    self._session_threads.pop(req.session_id, None)
        return None

    async def _approval_destination(self, session_id: str):
        """Return the thread for this session, creating it on first use.

        Keeps one run's approvals together instead of interleaving them in the
        main channel. Falls back to the channel itself on any failure, so a
        thread problem can never swallow an approval request.
        """
        if not self.channel:
            return None
        if not self.use_threads or not session_id or session_id == "unknown":
            return self.channel

        # Serialise per session: _approval_destination awaits, so two
        # concurrent approvals could both miss the cache and each create a
        # thread, leaving duplicates and sending approvals to whichever won.
        lock = self._thread_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            return await self._get_or_create_thread(session_id)

    async def _get_or_create_thread(self, session_id: str):
        existing = self._session_threads.get(session_id)
        if existing is not None:
            if not getattr(existing, "archived", False):
                return existing
            try:
                await existing.edit(archived=False)
                return existing
            except Exception:
                self._session_threads.pop(session_id, None)

        # Reuse a matching thread the channel already has (e.g. created by a
        # previous bot process) instead of making another one.
        thread_name = self._build_thread_name(session_id)
        try:
            for thread in getattr(self.channel, "threads", []):
                if thread.name == thread_name and not thread.archived:
                    self._remember_thread(session_id, thread)
                    logger.info("Reusing existing thread %r", thread_name)
                    return thread
        except Exception:
            pass

        try:
            thread = await self.channel.create_thread(
                name=thread_name,
                type=discord.ChannelType.public_thread,
                auto_archive_duration=1440,  # 24h
            )
            self._remember_thread(session_id, thread)
            logger.info(
                "Created thread %r for session %s", thread_name, session_id[:8]
            )
            return thread
        except Exception as exc:
            logger.warning(
                "Could not create thread for session %s (%s); using channel",
                session_id[:8],
                exc,
            )
            # Don't retry on every approval if threads aren't permitted here.
            self.use_threads = False
            return self.channel

    def add_allow_pattern(self, cwd: str, pattern: str) -> tuple[bool, str]:
        """Append a permission pattern to the project's .claude/settings.local.json.

        Returns (ok, detail). Creates the file and parent directory when absent.
        Existing content and key order are preserved; duplicates are a no-op.
        """
        if not cwd or not pattern:
            return False, "missing project path or pattern"

        try:
            settings_path = Path(cwd) / ".claude" / "settings.local.json"

            if settings_path.exists():
                raw = settings_path.read_text(encoding="utf-8")
                try:
                    settings = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError as exc:
                    return False, f"settings.local.json is not valid JSON ({exc.msg})"
                if not isinstance(settings, dict):
                    return False, "settings.local.json is not a JSON object"
            else:
                settings = {}

            permissions = settings.setdefault("permissions", {})
            if not isinstance(permissions, dict):
                return False, "'permissions' is not a JSON object"
            allow = permissions.setdefault("allow", [])
            if not isinstance(allow, list):
                return False, "'permissions.allow' is not a list"

            if pattern in allow:
                return True, "already present"

            allow.append(pattern)

            # Write via a temp file in the same directory, then replace, so an
            # interrupted write cannot truncate the user's settings.
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = settings_path.with_suffix(".json.tmp")
            tmp_path.write_text(
                json.dumps(settings, indent=2) + "\n", encoding="utf-8"
            )
            os.replace(tmp_path, settings_path)

            logger.info("Added allow pattern %r to %s", pattern, settings_path)
            return True, str(settings_path)

        except Exception as exc:
            logger.exception("Failed to add allow pattern %r", pattern)
            return False, str(exc)

    _LANG_BY_EXT = {
        ".py": "python", ".js": "js", ".ts": "ts", ".tsx": "tsx", ".jsx": "jsx",
        ".json": "json", ".md": "markdown", ".sh": "bash", ".bat": "batch",
        ".ps1": "powershell", ".yml": "yaml", ".yaml": "yaml", ".toml": "toml",
        ".html": "html", ".css": "css", ".sql": "sql", ".rs": "rust",
        ".go": "go", ".java": "java", ".c": "c", ".cpp": "cpp", ".rb": "ruby",
    }

    @classmethod
    def _guess_lang(cls, path: str) -> str:
        """Map a file extension to a Discord code-fence language tag."""
        try:
            return cls._LANG_BY_EXT.get(Path(path).suffix.lower(), "")
        except Exception:
            return ""

    @staticmethod
    def _shorten_path(path: str, keep: int = 3) -> str:
        """Trim a long absolute path to its last few segments for mobile display."""
        if not path:
            return "unknown"
        parts = Path(path).parts
        if len(parts) <= keep:
            return path
        return ".../" + "/".join(parts[-keep:])

    def _format_diff(self, tool_input: dict, max_lines: int = 24) -> str:
        """Render an Edit as a ```diff block so Discord colours the lines."""
        old = tool_input.get("old_string", "") or ""
        new = tool_input.get("new_string", "") or ""

        old_lines = old.splitlines() or ([""] if old else [])
        new_lines = new.splitlines() or ([""] if new else [])

        budget = max(4, max_lines // 2)
        lines: list[str] = []

        shown_old = old_lines[:budget]
        for line in shown_old:
            lines.append(f"- {line}")
        if len(old_lines) > budget:
            lines.append(f"- ... ({len(old_lines) - budget} more removed)")

        shown_new = new_lines[:budget]
        for line in shown_new:
            lines.append(f"+ {line}")
        if len(new_lines) > budget:
            lines.append(f"+ ... ({len(new_lines) - budget} more added)")

        body = self._redact_sensitive_text("\n".join(lines))
        if len(body) > 1200:
            body = body[:1197] + "..."
        if not body.strip():
            return ""
        return f"```diff\n{body}\n```"

    def _format_input(self, tool_name: str, tool_input: dict) -> str:
        if tool_name == "Bash":
            cmd = self._redact_sensitive_text(tool_input.get("command", ""))
            if len(cmd) > 500:
                cmd = cmd[:497] + "..."
            desc = tool_input.get("description", "")
            header = f"*{self._redact_sensitive_text(desc)[:150]}*\n" if desc else ""
            return f"{header}```bash\n{cmd}\n```"

        if tool_name == "Edit":
            path = self._redact_sensitive_text(tool_input.get("file_path", "unknown"))
            diff = self._format_diff(tool_input)
            head = f"`{self._shorten_path(path)}`"
            return f"{head}\n{diff}" if diff else head

        if tool_name == "Write":
            path = self._redact_sensitive_text(tool_input.get("file_path", "unknown"))
            content = tool_input.get("content", "") or ""
            line_count = len(content.splitlines())
            preview_lines = content.splitlines()[:12]
            preview = self._redact_sensitive_text("\n".join(preview_lines))
            if len(preview) > 900:
                preview = preview[:897] + "..."
            head = f"`{self._shorten_path(path)}` — {line_count} line{'s' if line_count != 1 else ''}"
            if not preview.strip():
                return head
            suffix = f"\n... ({line_count - len(preview_lines)} more lines)" if line_count > len(preview_lines) else ""
            lang = self._guess_lang(path)
            return f"{head}\n```{lang}\n{preview}{suffix}\n```"

        if tool_name == "Read":
            path = self._redact_sensitive_text(tool_input.get("file_path", "unknown"))
            return f"`{self._shorten_path(path)}`"
        if tool_name == "ExitPlanMode":
            return "Plan ready for review"
        if tool_name == "AskUserQuestion":
            questions = tool_input.get("questions", [])
            if questions:
                return self._redact_sensitive_text(questions[0].get("question", ""))[:100]
            return "Question"
        preview = self._redact_sensitive_text(json.dumps(tool_input, indent=2, default=str))
        if len(preview) > 500:
            preview = preview[:497] + "..."
        return f"```json\n{preview}\n```"

    # ---- Health -----------------------------------------------------------

    def health_data(self) -> dict:
        return {
            "status": "healthy",
            "ace_mode": self.ace_mode,
            "paused": self.paused,
            "uptime_seconds": round(time.time() - self.start_time, 1),
            "discord_connected": self.bot.is_ready(),
            "channel_available": self.channel is not None,
            "pending_approvals": len(self.pending),
            "total_requests": self.request_count,
            "errors": self.error_count,
        }


# ---------------------------------------------------------------------------
# HTTP server (runs alongside the Discord bot)
# ---------------------------------------------------------------------------


def create_http_app(bridge: SageBridge) -> web.Application:
    app = web.Application()

    async def health(request: web.Request) -> web.Response:
        return web.json_response(bridge.health_data())

    async def approval(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            result = await bridge.handle_approval(data)
            return web.json_response(result)
        except Exception as exc:
            bridge.error_count += 1
            logger.exception("Approval handler error")
            return web.json_response(
                {"decision": "block", "error": str(exc)}, status=500
            )

    async def notify(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            result = await bridge.handle_notify(data)
            return web.json_response(result)
        except Exception as exc:
            bridge.error_count += 1
            logger.exception("Notify handler error")
            return web.json_response({"status": "error", "error": str(exc)}, status=500)

    app.router.add_get("/health", health)
    app.router.add_post("/approval", approval)
    app.router.add_post("/notify", notify)
    return app


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


async def main():
    bridge = SageBridge()

    # Start HTTP server
    http_app = create_http_app(bridge)
    runner = web.AppRunner(http_app)
    await runner.setup()
    site = web.TCPSite(runner, Config.HTTP_HOST, Config.HTTP_PORT)
    await site.start()
    logger.info("HTTP server listening on %s:%s", Config.HTTP_HOST, Config.HTTP_PORT)

    # Start Discord bot (blocks until closed)
    try:
        await bridge.bot.start(Config.DISCORD_TOKEN)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
