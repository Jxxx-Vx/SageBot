# Sage Bot - Discord Remote Control for Claude Code

A Discord bot that enables remote control and management of Claude Code sessions through Discord, allowing you to interact with Claude Code from anywhere.

## Features

- **Remote Command Execution**: Send commands to Claude Code via Discord using `/send`
- **Approval System**: Approve or deny tool executions (Read, Write, Edit, Bash, etc.) through Discord
- **Interactive Questions**: Answer Claude's questions via Discord buttons
- **Ace Mode**: Auto-approve safe operations for faster workflows
- **Pause Mode**: Temporarily disable all commands except `/help` and `/pause`
- **Session Management**: Auto-resume sessions, list sessions, and clear trivial sessions
- **Model Selection**: Choose between Opus, Sonnet, or Haiku models for `/send` commands
- **Statistics & Usage**: Track approvals, tool usage, and token consumption
- **Multi-Project Support**: Manage multiple Claude Code projects from one Discord interface

## Architecture

- **Discord Bot**: `sage.py` - Main bot running Discord client + HTTP server on `127.0.0.1:8765`
- **Hooks**:
  - `hooks/pre_tool_use.py` - Synchronous approval routing
  - `hooks/post_tool_use.py` - Post-execution notifications
  - `hooks/notification.py` - General notifications
  - `hooks/stop.py` - Stop event handling
- **Settings**: Global `~/.claude/settings.json` + project-local `.claude/settings.local.json`
- **Auto-Start**: `sage.bat` (auto-restart loop) + `sage_hidden.vbs` (hidden mode) + Task Scheduler

## Setup

1. **Install Dependencies**:
   ```bash
   pip install discord.py aiohttp python-dotenv
   ```

2. **Configure Discord Bot**:
   - Create a Discord bot at [Discord Developer Portal](https://discord.com/developers/applications)
   - Copy bot token and channel ID
   - Create `.env` file:
     ```env
     DISCORD_BOT_TOKEN=your_bot_token_here
     DISCORD_CHANNEL_ID=your_channel_id_here
     ```

3. **Configure Claude Code Hooks**:
   - Add hooks to `~/.claude/settings.json`:
     ```json
     {
       "hooks": {
         "pre_tool_use": "python c:/Users/John/Desktop/Remote/hooks/pre_tool_use.py",
         "post_tool_use": "python c:/Users/John/Desktop/Remote/hooks/post_tool_use.py",
         "notification": "python c:/Users/John/Desktop/Remote/hooks/notification.py",
         "stop": "python c:/Users/John/Desktop/Remote/hooks/stop.py"
       }
     }
     ```

4. **Start the Bot**:
   ```bash
   python sage.py
   ```

   Or use auto-restart:
   ```bash
   sage.bat
   ```

## Discord Commands

### Core Commands
- `/send <command>` - Send a command to Claude Code (auto-resumes last session)
- `/help` - Display command reference
- `/status` - Show bot health, mode, pending approvals, and uptime
- `/logs` - View recent hook activity

### Modes
- `/ace` - Toggle ace mode (auto-approve safe tools: Read, Write, Edit, Grep, Glob, allowed Bash patterns)
- `/pause` - Toggle pause mode (disable all commands except `/help` and `/pause`)
- `/model` - Set Claude model (Opus/Sonnet/Haiku) for `/send` and Reply button

### Session Management
- `/get-sessions [show_all]` - List recent sessions with descriptions
- `/clear-sessions` - Remove trivial sessions (no real user messages)

### Utilities
- `/test` - Simulate approval request for testing
- `/stats` - View approval and tool usage statistics
- `/usage` - View Claude token usage and estimated costs
- `/clear-logs` - Clear log files
- `/clear-messages [limit]` - Bulk delete bot messages
- `/restart` - Restart the bot

## How It Works

1. **Command Flow**:
   - User sends `/send "analyze this file"` on Discord
   - Bot executes Claude Code with the command
   - Claude Code runs and triggers hooks when tools are used

2. **Approval Flow**:
   - Claude Code calls a tool (e.g., Write, Bash)
   - `pre_tool_use.py` hook sends approval request to Discord
   - User clicks Approve/Deny button on Discord
   - Decision sent back to Claude Code
   - Tool executes or gets blocked

3. **Question Flow**:
   - Claude Code uses `AskUserQuestion` tool
   - Hook sends question to Discord with option buttons
   - User selects an option
   - Answer returned to Claude as a block reason

## Ace Mode Behavior

When ace mode is enabled:
- **Auto-approved**: Read (local files), Write, Edit, Grep, Glob, allowed Bash patterns
- **Still prompts**: WebSearch, WebFetch, AskUserQuestion, ExitPlanMode, unknown Bash commands
- **Always prompts**: Risky operations, interactive commands

## Configuration

### Allowed Bash Patterns
Edit `.claude/settings.local.json` to add safe command patterns:
```json
{
  "allowedPrompts": [
    {"tool": "Bash", "prompt": "git status"},
    {"tool": "Bash", "prompt": "git diff:*"},
    {"tool": "Bash", "prompt": "pytest:*"}
  ]
}
```

### Timeout Settings
Default approval timeout: 300 seconds (5 minutes)
- Buttons disappear after timeout
- Shows grey "Timed Out" embed

## Known Limitations

- **ExitPlanMode**: Cannot bypass Claude Code's built-in plan review prompt (double-prompt issue)
- **Wildcard Patterns**: Use `:*` syntax (e.g., `git diff:*`) not `*`
- **Model Selection**: `/model` only affects `/send` and Reply button, not current Claude Code session

## Auto-Start (Windows)

1. **Run on startup**:
   - Use `sage_hidden.vbs` to run `sage.bat` without a visible window
   - Add to Task Scheduler to start on login

2. **Auto-restart**:
   - `sage.bat` automatically restarts the bot if it crashes
   - Use `/restart` command to manually restart

## Troubleshooting

- **Double Prompts**: Ensure hook returns `{"decision": "approve"}` or `{"decision": "block"}`, NOT "allow"/"deny"
- **Read Not Auto-Approving**: Check that file is within project directory (uses `_is_within_cwd()`)
- **Wildcard Not Matching**: Use `:*` and parse with `pattern.split(":*")[0]`
- **Bot Not Responding**: Check `logs/` directory for errors, verify `.env` configuration

## License

This project is for personal use.
