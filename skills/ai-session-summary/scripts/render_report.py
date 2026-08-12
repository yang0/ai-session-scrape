#!/usr/bin/env python3
"""Draft-only Markdown from scan JSON.

NOT final delivery: excerpts are truncated. The skill agent must rewrite
with 100+ character readable summaries and merge similar sessions.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

# Reuse path helper from scan_sessions when available
try:
    from scan_sessions import resolve_output_path
except ImportError:  # pragma: no cover
    def resolve_output_path(out, out_dir, *, default_name):  # type: ignore[no-redef]
        if not out and not out_dir:
            return None
        if out_dir:
            base = Path(out_dir).expanduser()
            if out:
                p = Path(out).expanduser()
                return p if p.is_absolute() else base / p
            return base / default_name
        return Path(out).expanduser()


NAMES = {
    "claude": "Claude",
    "codex": "Codex",
    "opencode": "OpenCode",
    "kimi": "Kimi",
    "grok": "Grok",
    "hermes": "Hermes",
}
ORDER = list(NAMES)


def render(data: dict) -> str:
    since = data.get("since_label") or (data.get("since") or "")[:10]
    until = data.get("until_label") or (data.get("until") or "")[:10]
    by_agent = data.get("by_agent") or {}
    hit = [NAMES[a] for a in ORDER if a in by_agent and by_agent[a]]
    lines = [
        f"# AI Session 汇总（{since} ~ {until}）",
        "",
        f"- 生成时间：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        f"- 扫描范围：{'全局' if not data.get('filter_cwd') else data.get('filter_cwd')}",
        f"- 共 {data.get('total', 0)} 条 · 命中 agents: {', '.join(hit) or '(none)'}",
        "",
    ]
    for agent in ORDER:
        rows = by_agent.get(agent) or []
        if not rows:
            continue
        lines.append(f"## {NAMES[agent]}（{len(rows)}）")
        lines.append("")
        for s in rows:
            title = s.get("title") or (s.get("session_id") or "?")[:12]
            lines.append(f"### {title}")
            if s.get("updated_at"):
                lines.append(f"- 时间：{s['updated_at']}")
            if s.get("cwd"):
                lines.append(f"- 工作区：{s['cwd']}")
            ex = " ".join((s.get("excerpt") or "").split())
            if len(ex) > 180:
                ex = ex[:177] + "..."
            lines.append(f"- 摘要：{ex or '信息不足，仅见元数据'}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Draft Markdown from scan JSON")
    p.add_argument("scan_json", help="Path to *.scan.json from scan_sessions.py")
    p.add_argument(
        "-o",
        "--out",
        default=None,
        help="Output .md path (absolute or relative). With --out-dir, relative names go under it.",
    )
    p.add_argument(
        "--out-dir",
        default=None,
        help="Output directory for the draft .md. If set without --out, writes "
        "{since}_to_{until}.md under this directory (names from scan JSON labels).",
    )
    args = p.parse_args(argv)
    data = json.loads(Path(args.scan_json).read_text(encoding="utf-8"))
    since = data.get("since_label") or (data.get("since") or "unknown")[:10]
    until = data.get("until_label") or (data.get("until") or "unknown")[:10]
    default_name = f"{since}_to_{until}.md"
    out = resolve_output_path(args.out, args.out_dir, default_name=default_name)
    if out is None:
        print("error: provide --out and/or --out-dir", file=sys.stderr)
        return 2
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(data), encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
