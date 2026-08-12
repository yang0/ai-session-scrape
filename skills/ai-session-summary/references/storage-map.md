# Agent session storage map

Single source of truth for paths and fields used by `scan_sessions.py`.

| Agent | Root | Key files / tables | Time field | Title field |
|-------|------|--------------------|------------|-------------|
| claude | `~/.claude` (`CLAUDE_CONFIG_DIR`) | `projects/*/<uuid>.jsonl` | record `timestamp` / mtime | `custom-title` / `ai-title` / `summary` / first user |
| codex | `~/.codex` (`CODEX_HOME`) | `sessions/YYYY/MM/DD/rollout-*.jsonl` | mtime / session_meta | session_meta / first user |
| opencode | `$XDG_DATA_HOME/opencode`（若设置，如 `D:\OpenCode\data`）→ 否则 `~/.local/share/opencode`；也认 `OPENCODE_DATA_DIR` / `OPENCODE_HOME`。多库并存时优先 XDG，否则取体积最大的 `opencode.db`（避免扫到空壳库） | `opencode.db`：`session` 元数据；正文在 `part`（`type=text`），`message` 多为元数据 | `time_updated` (ms) | `title` |
| kimi | `~/.kimi-code` | `sessions/wd_*/session_*/state.json`, `agents/main/wire.jsonl` | `updatedAt` | `title` / `lastPrompt` |
| grok | `~/.grok` (`GROK_HOME`) | `sessions/<encoded-cwd>/<id>/summary.json`, `chat_history.jsonl` | `updated_at` / `last_active_at` | `generated_title` / `session_summary` |
| hermes | `HERMES_HOME` → `%LOCALAPPDATA%/hermes` → `e:/tools/hermes` → `~/.hermes` | `state.db` tables `sessions`, `messages` | `ended_at` / `started_at` (unix sec float) | `title` / `display_name` / first user |

## Notes

- Scan is **global** by default (all workspaces).
- Filter uses **updated/last-active** when available.
- SQLite opens read-only (`mode=ro`).
- Empty agent buckets are omitted from the final markdown report by the skill, not the scanner (scanner simply returns zero rows for that agent).
