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
  /model          - Set Claude model (Opus/Sonnet/Haiku) for /send and Reply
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

logging.basicConfig(
    filename=str(LOG_DIR / "bot.log"),
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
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
# Discord UI
# ---------------------------------------------------------------------------


class ApprovalView(discord.ui.View):
    """Approve / Deny buttons attached to an approval embed."""

    def __init__(self, request_id: str, bridge: "SageBridge", timeout_seconds: int):
        super().__init__(timeout=timeout_seconds)
        self.request_id = request_id
        self.bridge = bridge
        self.message: discord.Message | None = None  # Set after sending

    async def _resolve(self, interaction: discord.Interaction, decision: str):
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

        await interaction.response.edit_message(
            content=f"{color} **{label}** by {interaction.user.display_name}",
            embed=None,
            view=None,
        )
        logger.info("Approval %s: %s by %s", self.request_id, decision, interaction.user)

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
        self.answers: dict[int, dict] = {}
        self.message: discord.Message | None = None  # Set after sending

        # Build buttons for all options across all questions
        for q_idx, question in enumerate(questions):
            options = question.get("options", [])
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
                button.callback = self._make_callback(q_idx, opt_idx, label, option_id)
                self.add_item(button)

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

    def _make_callback(self, q_idx: int, opt_idx: int, label: str, option_id: str):
        async def callback(interaction: discord.Interaction):
            self.answers[q_idx] = {
                "question_index": q_idx,
                "option_index": opt_idx,
                "option_id": option_id,
                "label": label,
            }
            # If all questions answered, resolve
            if len(self.answers) >= len(self.questions):
                await self._resolve(interaction)
            else:
                answered = len(self.answers)
                total = len(self.questions)
                await interaction.response.edit_message(
                    content=f"Answered {answered}/{total} questions. Selected: **{label}**"
                )
        return callback

    async def _retry_callback(self, interaction: discord.Interaction):
        """User wants Claude to try again / re-think."""
        req = self.bridge.pending.get(self.request_id)
        if req is None or req.future.done():
            await interaction.response.edit_message(content="Already resolved.", view=None)
            return
        # Answer all questions with compact control decision
        for q_idx in range(len(self.questions)):
            self.answers[q_idx] = {
                "question_index": q_idx,
                "control": "retry",
            }
        await self._resolve(interaction)

    async def _stop_callback(self, interaction: discord.Interaction):
        """User wants Claude to stop the current task."""
        req = self.bridge.pending.get(self.request_id)
        if req is None or req.future.done():
            await interaction.response.edit_message(content="Already resolved.", view=None)
            return
        for q_idx in range(len(self.questions)):
            self.answers[q_idx] = {
                "question_index": q_idx,
                "control": "stop",
            }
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
            answer = self.answers.get(q_idx, {})
            compact = {
                "question_index": q_idx,
                "question_id": f"q{q_idx}",
            }
            control = answer.get("control")
            if control:
                compact["answer_type"] = "control"
                compact["control"] = control
                display_lines.append(f"Q{q_idx + 1}: {control}")
            else:
                compact["answer_type"] = "option"
                compact["option_index"] = answer.get("option_index")
                compact["option_id"] = answer.get("option_id")
                compact["label"] = answer.get("label")
                display_lines.append(
                    f"Q{q_idx + 1}: {answer.get('label', '(not answered)')}"
                )
            compact_answers.append(compact)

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
        claude_args.append(msg)

        display_msg = self.bridge._redact_sensitive_text(msg)
        await interaction.response.send_message(
            f"\U0001f4e4 Sending reply to Claude...\n{session_info}\n```\n{display_msg}\n```"
        )

        bridge = self.bridge
        cwd = self.session_cwd

        async def run_and_report():
            try:
                CREATE_NO_WINDOW = 0x08000000
                process = await asyncio.create_subprocess_exec(
                    *claude_args,
                    cwd=cwd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    creationflags=CREATE_NO_WINDOW,
                )
                bridge._active_process = process
                bridge._start_process_tracking(msg)
                timed_out = False
                try:
                    stdout, stderr = await asyncio.wait_for(
                        process.communicate(),
                        timeout=bridge.claude_process_timeout,
                    )
                except asyncio.TimeoutError:
                    timed_out = True
                    process.kill()
                    stdout, stderr = await process.communicate()
                output = stdout.decode("utf-8", errors="replace").strip()
                error_output = stderr.decode("utf-8", errors="replace").strip()

                if timed_out:
                    timeout_note = f"Claude process timed out after {bridge.claude_process_timeout}s."
                    error_output = f"{timeout_note}\n{error_output}".strip()

                output = bridge._strip_asked_questions_from_output(output, self.session_id)
                output = bridge._redact_sensitive_text(output)
                error_output = bridge._redact_sensitive_text(error_output)

                if not bridge.channel:
                    return

                if output:
                    chunks = bridge._split_message(output, 1900)
                    for i, chunk in enumerate(chunks):
                        if bridge.verbose_mode:
                            resp_embed = discord.Embed(
                                title="\U0001f916 Claude's Response" if i == 0 else "\U0001f916 Response (continued)",
                                description=f"```\n{chunk}\n```",
                                color=discord.Color.blue(),
                                timestamp=datetime.now(timezone.utc),
                            )
                            if i == 0:
                                resp_embed.add_field(
                                    name="In reply to",
                                    value=f"```\n{display_msg[:100]}\n```",
                                    inline=False,
                                )
                            resp_embed.set_footer(text="Sage Bot \u2022 Claude Response")
                        else:
                            resp_embed = discord.Embed(
                                description=f"```\n{chunk}\n```",
                                color=discord.Color.blue(),
                            )
                        # Attach reply button to last chunk
                        view = ReplyView(bridge, self.session_id, cwd) if i == len(chunks) - 1 else None
                        await bridge.channel.send(embed=resp_embed, view=view)

                if error_output and not output:
                    err_embed = discord.Embed(
                        title="\u26a0\ufe0f Claude Error",
                        description=f"```\n{error_output[:1900]}\n```",
                        color=discord.Color.red(),
                        timestamp=datetime.now(timezone.utc),
                    )
                    await bridge.channel.send(embed=err_embed)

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
        self.ace_mode = False  # Ace mode: only prompt when genuinely stuck
        self.thanos_mode = False  # Thanos mode: approve everything without prompting
        self.paused = True     # Pause mode: starts paused by default, use /pause to resume
        self.verbose_mode = False  # Verbose mode: show full embeds (compact by default)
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
                    "`/model` - Set Claude model (Opus/Sonnet/Haiku)"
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
            app_commands.Choice(name="Fable 5 (Most powerful)", value="claude-fable-5"),
            app_commands.Choice(name="Opus 4.8 (Most capable)", value="claude-opus-4-8"),
            app_commands.Choice(name="Sonnet 4.6 (Fast + capable)", value="claude-sonnet-4-6"),
            app_commands.Choice(name="Haiku 4.5 (Fastest)", value="claude-haiku-4-5"),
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

            # Pricing per million tokens (USD). Cache read ~0.1x input, cache write ~1.25x input.
            # Keyed by model alias; raw/date-suffixed IDs are normalized via _canon() below.
            pricing = {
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
                    # Priority 1: last /send session
                    if self.last_send_session:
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
                    try:
                        CREATE_NO_WINDOW = 0x08000000
                        process = await asyncio.create_subprocess_exec(
                            *claude_args,
                            cwd=session_cwd,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                            creationflags=CREATE_NO_WINDOW,
                        )
                        self._active_process = process
                        self._start_process_tracking(message)

                        timed_out = False
                        try:
                            stdout, stderr = await asyncio.wait_for(
                                process.communicate(),
                                timeout=self.claude_process_timeout,
                            )
                        except asyncio.TimeoutError:
                            timed_out = True
                            process.kill()
                            stdout, stderr = await process.communicate()
                        output = stdout.decode("utf-8", errors="replace").strip()
                        error_output = stderr.decode("utf-8", errors="replace").strip()

                        if timed_out:
                            timeout_note = f"Claude process timed out after {self.claude_process_timeout}s."
                            error_output = f"{timeout_note}\n{error_output}".strip()

                        output = self._strip_asked_questions_from_output(output, session_id)
                        output = self._redact_sensitive_text(output)
                        error_output = self._redact_sensitive_text(error_output)

                        if not self.channel:
                            return

                        # Send Claude's response back to Discord (minus any questions already shown)
                        if output:
                            chunks = self._split_message(output, 1900)
                            for i, chunk in enumerate(chunks):
                                if self.verbose_mode:
                                    response_embed = discord.Embed(
                                        title="\U0001f916 Claude's Response" if i == 0 else "\U0001f916 Response (continued)",
                                        description=f"```\n{chunk}\n```",
                                        color=discord.Color.blue(),
                                        timestamp=datetime.now(timezone.utc),
                                    )
                                    if i == 0:
                                        response_embed.add_field(
                                            name="In reply to",
                                            value=f"```\n{display_message[:100]}\n```",
                                            inline=False
                                        )
                                    response_embed.set_footer(text="Sage Bot \u2022 Claude Response")
                                else:
                                    response_embed = discord.Embed(
                                        description=f"```\n{chunk}\n```",
                                        color=discord.Color.blue(),
                                    )
                                # Attach Reply button to the last chunk
                                view = ReplyView(self, session_id, session_cwd) if i == len(chunks) - 1 else None
                                await self.channel.send(embed=response_embed, view=view)

                        if error_output and not output:
                            error_embed = discord.Embed(
                                title="\u26a0\ufe0f Claude Error",
                                description=f"```\n{error_output[:1900]}\n```",
                                color=discord.Color.red(),
                                timestamp=datetime.now(timezone.utc),
                            )
                            error_embed.set_footer(text="Sage Bot \u2022 Claude Error")
                            await self.channel.send(embed=error_embed)

                        logger.info("Claude finished. Output length: %d", len(output))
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

        # Thanos mode: approve everything without prompting
        if self.thanos_mode:
            logger.info("Thanos mode: auto-approving %s", tool_name)
            return {"decision": "approve", "reason": "thanos_mode"}

        # Ace mode: skip Discord for tools that would be auto-approved
        if self.ace_mode and self._ace_auto_approve(data):
            logger.info("Ace mode: auto-approving %s", tool_name)
            return {"decision": "approve", "reason": "ace_auto"}

        if not self.channel:
            logger.error("No channel available for approval message")
            return {"decision": "approve", "reason": "no_channel"}

        # Route to specialized handlers
        if tool_name == "AskUserQuestion":
            return await self._handle_question(data)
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

        if self.verbose_mode:
            embed = discord.Embed(
                title=f"Approval Required  \u2014  {req.tool_name}",
                color=discord.Color.orange(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.add_field(name="Session", value=f"`{req.session_id[:12]}`", inline=True)
            embed.add_field(name="Tool", value=req.tool_name, inline=True)
            embed.add_field(name="Timeout", value=f"{timeout}s", inline=True)
            embed.add_field(name="Details", value=preview, inline=False)
            embed.set_footer(text="Sage Bot \u2022 Claude Code Bridge")
        else:
            embed = discord.Embed(
                title=f"{req.tool_name}",
                description=preview,
                color=discord.Color.orange(),
            )

        view = ApprovalView(request_id, self, timeout)
        view.message = await self.channel.send(embed=embed, view=view)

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
        await self.channel.send(embed=embed)

        # Step 2: Send full plan content as chunked messages
        chunks = self._split_message(plan_content, 1900)
        for i, chunk in enumerate(chunks):
            prefix = f"**Plan ({i+1}/{len(chunks)}):**\n" if len(chunks) > 1 else ""
            await self.channel.send(f"{prefix}```md\n{chunk}\n```")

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
        view.message = await self.channel.send(embed=approval_embed, view=view)

        try:
            decision = await asyncio.wait_for(req.future, timeout=timeout)
        except asyncio.TimeoutError:
            decision = "block"
            logger.info("Plan approval %s timed out", request_id)
        finally:
            self.pending.pop(request_id, None)

        logger.info("Plan approval %s returning decision: %s", request_id, decision)
        return {"decision": decision}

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

        # Build question embed
        if self.verbose_mode:
            embed = discord.Embed(
                title="\u2753 Claude is asking a question",
                color=discord.Color.purple(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.add_field(name="Session", value=f"`{req.session_id[:12]}`", inline=True)
            embed.add_field(name="Timeout", value=f"{timeout}s", inline=True)
            for i, q in enumerate(questions):
                q_text = self._redact_sensitive_text(q.get("question", ""))
                options = q.get("options", [])
                options_text = "\n".join(
                    f"  \u2022 **{self._redact_sensitive_text(opt.get('label', '?'))}** \u2014 {self._redact_sensitive_text(opt.get('description', ''))}"
                    for opt in options
                )
                embed.add_field(
                    name=f"{q.get('header', f'Q{i+1}')}: {q_text}",
                    value=options_text or "(no options)",
                    inline=False,
                )
            embed.set_footer(text="Sage Bot \u2022 Click an option below")
        else:
            # Compact: just show the question text
            q_parts = []
            for q in questions:
                q_parts.append(self._redact_sensitive_text(q.get("question", "")))
            embed = discord.Embed(
                title="\u2753 Question",
                description="\n".join(q_parts),
                color=discord.Color.purple(),
            )

        view = QuestionView(request_id, self, questions, timeout)
        view.message = await self.channel.send(embed=embed, view=view)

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
                # Compact payload minimizes token usage on the Claude side.
                reason = json.dumps(
                    {"source": "discord", "answers": answer_payload},
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                logger.info("Question %s answered with %d selections", request_id, len(answer_payload))
                return {"decision": "block", "reason": reason}
            else:
                logger.info("Question %s timed out", request_id)
                return {"decision": "approve"}
        else:
            return {"decision": result}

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

    def _start_process_tracking(self, command: str):
        """Start tracking a Claude process and send progress updates."""
        self._process_start_time = time.time()
        self._process_command = command

        # Cancel any existing progress task
        if self._progress_task and not self._progress_task.done():
            self._progress_task.cancel()

        # Start new progress update task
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

    def _format_input(self, tool_name: str, tool_input: dict) -> str:
        if tool_name == "Bash":
            cmd = self._redact_sensitive_text(tool_input.get("command", ""))
            if len(cmd) > 500:
                cmd = cmd[:497] + "..."
            return f"```\n{cmd}\n```"
        if tool_name in ("Write", "Edit"):
            path = self._redact_sensitive_text(tool_input.get("file_path", "unknown"))
            return f"`{path}`"
        if tool_name == "Read":
            path = self._redact_sensitive_text(tool_input.get("file_path", "unknown"))
            return f"`{path}`"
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
