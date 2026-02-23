# Sage Bot - Discord Remote Control for Claude Code

A Discord bot that enables full remote control of Claude Code sessions through Discord. Approve tool executions, answer questions, send commands, and manage sessions — all from your phone.

## Features

- **Remote Command Execution**: Send commands to Claude Code via `/send` with auto-resume
- **Approval System**: Approve or deny tool executions (Read, Write, Edit, Bash, etc.) through Discord buttons
- **Interactive Questions**: Answer Claude's questions via Discord option buttons
- **Reply & Stop**: Reply to Claude or stop a running session directly from Discord
- **Ace Mode**: Auto-approve safe operations for faster workflows
- **Thanos Mode**: Approve ALL commands without any prompting
- **Pause Mode**: Disable all commands — bot returns empty responses so Claude Code uses default permissions
- **Session Management**: Auto-resume sessions, list sessions, summarize, and clear trivial ones
- **Model Selection**: Choose between Opus, Sonnet, or Haiku models for `/send` and Reply
- **Task Completion Notifications**: Automatic Discord notification when Claude finishes all tasks
- **Process Tracking**: Progress updates for long-running `/send` commands (no extra Claude tokens)
- **Multi-Project Support**: Manage multiple Claude Code projects from one Discord interface
- **Token Usage Tracking**: View Claude token usage and estimated costs from local stats (zero API cost)

## Architecture

```
Your Phone (Discord)
       ↓ ↑
Discord's Servers
       ↓ ↑
Your PC / Server
  ├── sage.py (Discord bot + HTTP server)
  ├── config.py             (all paths, ports, timeouts — single source of truth)
  ├── .env                  (Discord bot token & channel ID)
  └── hooks/
      ├── hook_utils.py     (shared logging, redaction, helpers)
      ├── pre_tool_use.py   (sync - blocks for approval)
      ├── post_tool_use.py  (async - notifications & task tracking)
      ├── notification.py   (async - general notifications)
      └── stop.py           (async - session stop events)
```

- **Settings**: Global `~/.claude/settings.json` + project-local `.claude/settings.local.json`
- **Auto-Start**: `sage.bat` (auto-restart loop) + `sage_hidden.vbs` (hidden mode) + Task Scheduler

## Setup

### 1. Install Dependencies

```bash
pip install discord.py aiohttp python-dotenv requests
```

### 2. Configure Discord Bot

1. Create a Discord bot at the [Discord Developer Portal](https://discord.com/developers/applications)
2. Enable **Message Content Intent** under Bot settings
3. Invite the bot to your server with appropriate permissions
4. Create a `.env` file in the project root:

```env
DISCORD_BOT_TOKEN=your_bot_token_here
DISCORD_CHANNEL_ID=your_channel_id_here
```

### 3. Configure Claude Code Hooks

Add hooks to `~/.claude/settings.json`. **Important**: Use forward slashes in paths, even on Windows — backslashes get mangled.

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash|Write|Edit|Read|Grep|Glob|AskUserQuestion|ExitPlanMode|WebSearch|WebFetch",
        "hooks": [
          {
            "type": "command",
            "command": "python C:/path/to/hooks/pre_tool_use.py",
            "timeout": 300
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python C:/path/to/hooks/post_tool_use.py",
            "async": true
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python C:/path/to/hooks/stop.py",
            "async": true
          }
        ]
      }
    ],
    "Notification": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python C:/path/to/hooks/notification.py",
            "async": true
          }
        ]
      }
    ]
  }
}
```

### 4. Start the Bot

```bash
python sage.py
```

Or use auto-restart (Windows):

```bash
sage.bat
```

## Discord Commands

### Remote Control
| Command | Description |
|---------|-------------|
| `/send <command>` | Send a command to Claude Code (auto-resumes last session) |
| `/get-sessions` | List recent sessions with descriptions |
| `/summarize-session` | Generate a local summary of a session (no Claude tokens) |
| `/clear-sessions` | Remove trivial sessions (no real user messages) |
| `/restart` | Restart the bot |

### Monitoring & Info
| Command | Description |
|---------|-------------|
| `/status` | Bot health, mode, pending approvals, process status, uptime |
| `/usage` | Claude token usage and estimated costs (zero API cost) |
| `/logs` | Recent hook activity |

### Modes
| Command | Description |
|---------|-------------|
| `/ace` | Toggle Ace mode — auto-approve safe tools |
| `/thanos` | Toggle Thanos mode — approve ALL commands without prompting |
| `/pause` | Toggle Pause mode — disable all commands except `/help` and `/pause` |
| `/model` | Set Claude model (Opus/Sonnet/Haiku) for `/send` and Reply |

### Utilities
| Command | Description |
|---------|-------------|
| `/help` | Show command reference |
| `/test` | Simulate approval request for testing |
| `/clear-logs` | Clear all log files |
| `/clear-messages` | Bulk delete bot messages |

## How It Works

### Approval Flow
1. Claude Code calls a tool (e.g., Write, Bash)
2. `pre_tool_use.py` hook sends approval request to the bot via HTTP
3. Bot shows Approve/Deny buttons on Discord
4. You tap a button on your phone
5. Decision returned to Claude Code — tool executes or gets blocked

### Question Flow
1. Claude Code uses `AskUserQuestion` tool
2. Hook sends question to Discord with option buttons + Try Again/Stop controls
3. You select an option
4. Answer returned to Claude as a block reason (Claude sees your answer without re-asking)

### Command Flow (`/send`)
1. You type `/send "analyze this file"` on Discord
2. Bot spawns Claude CLI subprocess with auto-resume
3. Progress updates sent every 60 seconds (first at 30s) — no extra Claude tokens
4. Claude's response shown in an embed with Reply and Stop buttons
5. Tap Reply to send follow-up messages, or Stop to terminate

### Task Completion Notifications
When Claude finishes all tasks in a todo list, the bot automatically sends a green notification embed listing completed tasks with a Reply button.

## Modes

### Ace Mode (`/ace`)
Smart auto-approval for safe operations:
- **Auto-approved**: Write, Edit, Read (local files), Grep, Glob, WebSearch, allowed Bash patterns, safe command prefixes
- **Still prompts**: AskUserQuestion, WebFetch, ExitPlanMode, unknown Bash commands
- **Always prompts**: Risky or interactive operations

### Thanos Mode (`/thanos`)
Approves ALL tool calls without any Discord prompting. Use when you want Claude to work completely autonomously.

> **Note**: Ace and Thanos are mutually exclusive — enabling one disables the other.

### Pause Mode (`/pause`)
Disables all commands except `/help` and `/pause`. The approval hook returns an empty response (`{}`), so Claude Code falls back to its default permission handling — it does **not** auto-approve anything.

## Configuration

### config.py
All paths and settings are centralized in `config.py` — no hardcoded paths anywhere else. When setting up on a new machine, you only need to edit `config.py` and `.env`.

| Setting | Default | Description |
|---------|---------|-------------|
| `ROOT_DIR` | Auto-detected from `config.py` location | Project root directory |
| `HTTP_HOST` / `HTTP_PORT` | `127.0.0.1` / `8765` | Local HTTP server for hook communication |
| `BOT_URL` | `http://127.0.0.1:8765` | Full URL (derived from host/port) |
| `DEFAULT_APPROVAL_TIMEOUT` | `300` (5 min) | How long approval buttons stay active |
| `CLAUDE_DIR` | `~/.claude` | Claude Code config directory |
| `GLOBAL_SETTINGS_PATH` | `~/.claude/settings.json` | Global Claude Code settings |
| `PLANS_DIR` | `~/.claude/plans` | Plan files for ExitPlanMode |
| `SENSITIVE_PATTERNS` | (see file) | Regex patterns to redact before sending to Discord |

### Allowed Bash Patterns
Edit `.claude/settings.local.json` to add safe command patterns:
```json
{
  "permissions": {
    "allow": [
      "Bash(git status)",
      "Bash(git diff:*)",
      "Bash(pytest:*)"
    ]
  }
}
```

Wildcard patterns use `:*` syntax — `git diff:*` matches any command starting with `git diff`.

### Approval Timeout
Default: 300 seconds (5 minutes). After timeout:
- Buttons disappear
- Grey "Timed Out" embed replaces the original
- Only shows if the request wasn't already resolved (no ghost timeout messages)

## Auto-Start (Windows)

1. `sage.bat` — Auto-restart loop. If the bot crashes, it restarts automatically.
2. `sage_hidden.vbs` — Runs `sage.bat` without a visible console window.
3. **Task Scheduler** — Add `sage_hidden.vbs` to run on login for fully automatic startup.

## Known Limitations

- **ExitPlanMode**: Cannot bypass Claude Code's built-in plan review prompt — always shows Claude Code's permission dialog even when the hook approves
- **Hook Paths**: Must use forward slashes (`C:/Users/...`) in `settings.json` — backslashes get mangled even when doubled
- **Model Selection**: `/model` only affects `/send` and Reply, not the current active Claude Code session
- **Stop Hook**: May not fire consistently after context compaction — task completion detection uses PostToolUse instead

## Troubleshooting

| Issue | Solution |
|-------|----------|
| Double prompts (Claude asks twice) | Ensure hook returns `{"decision": "approve"}` or `{"decision": "block"}` — NOT "allow" or "deny" |
| Read not auto-approving in Ace mode | Check that file is within project directory (`_is_within_cwd()`) |
| Wildcard not matching | Use `:*` syntax and parse with `pattern.split(":*")[0]` |
| `[WinError 2]` on hooks | Use forward slashes in hook command paths in `settings.json` |
| `[WinError 2]` on `/send` | Ensure Claude CLI is installed and `_get_claude_executable()` resolves the path |
| Bot not responding | Check `logs/` directory for errors, verify `.env` configuration |
| Timeout embed after approval | Already fixed — `on_timeout` guards with `future.done()` check |

## License

This project is for personal use.
