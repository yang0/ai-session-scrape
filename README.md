# ai-session-scrape

汇总本机多个 AI agent 的 session 记录，按 agent 分类输出 **Markdown 报告**（标题 + 摘要）。

支持：Claude · Codex · OpenCode · Kimi · Grok · Hermes

## 用法

通过 skill（推荐）：

```text
/ai-session-summary 最近7天
/ai-session-summary 2026-08-01 到 2026-08-12
```

或直接跑扫描脚本（JSON 中间结果）：

```bash
# 时间段（三选一；都不写则默认最近 7 天）
python skills/ai-session-summary/scripts/scan_sessions.py --days 7 --out-dir D:/reports/sessions
python skills/ai-session-summary/scripts/scan_sessions.py --period 最近7天 --out-dir D:/reports/sessions
python skills/ai-session-summary/scripts/scan_sessions.py --since 2026-08-05 --until 2026-08-12 --out-dir D:/reports/sessions

# 完整文件路径
python skills/ai-session-summary/scripts/scan_sessions.py --days 3 --out D:/reports/sessions/x.scan.json

# 仅打印 JSON
python skills/ai-session-summary/scripts/scan_sessions.py --period today --json
```

默认报告目录：`session-summaries/`（可用 `--out-dir` 覆盖；目录已在 `.gitignore` 中，含隐私内容勿提交）。

报告要求：每条摘要 **≥100 字可读段落**；相似 session（如同一 automation）应合并；文首有「这段时间在干什么」总览。

## Skill 位置

`skills/ai-session-summary/SKILL.md`
