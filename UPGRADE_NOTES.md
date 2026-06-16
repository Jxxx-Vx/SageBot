# Sage Bot — Claude Compatibility Review

Review of the Discord bridge against the current state of Claude Code / the Claude
model lineup. Date of review: 2026-06-15.

**Verdict:** The core architecture is sound and still works — the hook stdin/stdout
JSON protocol, the local HTTP bridge, session `.jsonl` parsing, and the
`--resume` / `--model` CLI flags are all current. The items below are staleness /
correctness gaps, not breakage. Items 1–3 and 5 are **fixed**; 4 and 6 are noted
for later.

---

## 🔴 Critical — wrong output today

### 1. `/usage` pricing was outdated — FIXED
Hardcoded rates in `sage.py` (`usage_cmd`) used pre-4.x numbers:

| Model | Was (in/out per 1M) | Correct | Effect |
|---|---|---|---|
| Opus 4.6 | $15 / $75 | **$5 / $25** | overcounted ~3× (that was Claude 3 Opus pricing) |
| Sonnet 4.5 | $3 / $15 | $3 / $15 | already correct |
| Haiku 4.5 | $0.25 / $1.25 | **$1 / $5** | undercounted ~4× (that was Haiku 3.5 pricing) |

### 2. `/usage` showed $0 for new sessions — FIXED
The pricing/`model_names` dicts were keyed by model ID and had no entry for
`claude-opus-4-8`, `claude-sonnet-4-6`, etc., so any new session rendered with a
raw ID and **$0 cost**. Fixed by adding current models (Fable 5, Opus 4.8/4.7/4.6/4.5,
Sonnet 4.6/4.5, Haiku 4.5) and a `_canon()` normalizer that matches raw or
date-suffixed IDs to a known key by prefix — so future date-suffixed IDs keep working.

### 3. `/model` list was stale — FIXED
`MODEL_CHOICES` offered Opus 4.6 / Sonnet 4.5 / Haiku 4.5. Updated to the current
lineup: **Fable 5** (`claude-fable-5`), **Opus 4.8** (`claude-opus-4-8`),
**Sonnet 4.6** (`claude-sonnet-4-6`), **Haiku 4.5** (`claude-haiku-4-5`), Default.

---

## 🟡 Recommended — future-proofing

### 4. Hook permission format is the legacy form — NOT YET DONE
Hooks return `{"decision": "approve"}` / `{"decision": "block", "reason": ...}`
(`hooks/pre_tool_use.py`). This still works (it's why approve/block — not allow/deny —
is the value that takes effect), but it's the deprecated shape. The current schema is:

```json
{ "hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "permissionDecision": "allow" | "deny" | "ask",
    "permissionDecisionReason": "shown to Claude"
}}
```

Migrating is optional. It would unlock: a **`deny` reason Claude actually reads**
(cleaner than the current AskUserQuestion block-reason injection), an **`ask`**
decision, and `updatedInput` (rewrite a command before it runs) / `additionalContext`.
Treat as "migrate when convenient."

### 5. Hook matcher missed `NotebookEdit` — FIXED
The PreToolUse matcher in `~/.claude/settings.json` did not include `NotebookEdit`
(a file-writing tool), so it ran ungated. Added `NotebookEdit` to the matcher.
Other ungated surfaces remain by design: MCP tool writes (some are separately
allow-listed) and `Task`/subagent (its nested Bash/Write/Edit still fire the hook).

---

## 🟢 Optional — new lifecycle hooks to leverage

### 6. New hook events — NOT WIRED
The bot wires only `PreToolUse` / `PostToolUse` / `Stop` / `Notification`. Newer
events that would improve the remote experience: `SessionStart` / `SessionEnd`
(lifecycle pings), `UserPromptSubmit` (forward/log prompts), `SubagentStop`
(delegated-agent completion), `PreCompact` (context-compaction warning). Pure
enhancements. **Verify exact event names against docs.claude.com before wiring** —
the event list came partly from a research agent, not the authoritative reference.

---

## Still fine (no action)
- Hook stdin/stdout JSON I/O protocol.
- Local HTTP bridge on `127.0.0.1:8765`.
- Session `.jsonl` parsing under `~/.claude/projects/` (`/usage`, `/get-sessions`,
  `/send` resume).
- `--resume` and `--model` CLI flags.
- AskUserQuestion block+reason answer injection.
