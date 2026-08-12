#!/usr/bin/env python3
"""Scan local AI agent sessions in a time range. Read-only. Stdlib only."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import unquote

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

AGENTS = ("claude", "codex", "opencode", "kimi", "grok", "hermes")
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
CODEX_ROLLOUT_RE = re.compile(
    r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-"
    r"([0-9a-fA-F-]{36})\.jsonl(?:\.zst)?$"
)
DEFAULT_EXCERPT_CHARS = 2500  # enough context for 100+ char human summaries
DEFAULT_MAX_SESSIONS = 200


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _safe_text(value: Any) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    out: list[str] = []
    for ch in text:
        if ch in ("\n", "\t"):
            out.append(ch)
        elif unicodedata.category(ch) in {"Cc", "Cs"}:
            out.append("\ufffd")
        else:
            out.append(ch)
    return "".join(out)


def _one_line(value: Any, limit: int = 200) -> str:
    text = " ".join(_safe_text(value).split())
    if limit < 1:
        return ""
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _is_meta_noise(text: str) -> bool:
    """Skip system wrappers / plugin banners that are not real user goals."""
    t = text.lstrip()
    if not t:
        return True
    if t.startswith("<") and (
        t.startswith("<recommended_plugins>")
        or t.startswith("<system")
        or t.startswith("<env")
        or t.startswith("<user_info>")
        or t.startswith("<available_skills>")
        or t.startswith("<agent-")
        or t.startswith("<!--")
    ):
        return True
    if t.startswith("[IMPORTANT:") or t.startswith("[Request interrupted"):
        return True
    return False


def _title_from_users(user_texts: list[str]) -> str | None:
    for text in user_texts:
        if _is_meta_noise(text):
            continue
        return _one_line(text, 80)
    for text in user_texts:
        cleaned = text.lstrip()
        if cleaned.startswith("<") and ">" in cleaned[:80]:
            # strip first xml-ish tag block
            rest = cleaned.split(">", 1)[-1].strip()
            if rest and not _is_meta_noise(rest):
                return _one_line(rest, 80)
    return None


def _home() -> Path:
    return Path.home()


def _parse_when(raw: str, *, end_of_day: bool = False) -> datetime:
    text = (raw or "").strip()
    if not text:
        raise ValueError("empty timestamp")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        if "T" in text or " " in text:
            dt = datetime.fromisoformat(text.replace(" ", "T"))
        else:
            dt = datetime.fromisoformat(text)
            if end_of_day and dt.hour == 0 and dt.minute == 0 and dt.second == 0:
                dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
    except ValueError as exc:
        raise ValueError(f"invalid timestamp: {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.astimezone()  # local
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _ms_to_dt(ms: int | float | None) -> datetime | None:
    if ms is None:
        return None
    try:
        value = float(ms)
    except (TypeError, ValueError):
        return None
    if value > 1e14:  # ns
        value /= 1e6
    elif value > 1e12:  # already ms-ish large
        pass
    elif value > 1e11:  # ms
        pass
    else:  # seconds
        value *= 1000.0
    try:
        return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _sec_to_dt(sec: int | float | None) -> datetime | None:
    if sec is None:
        return None
    try:
        value = float(sec)
    except (TypeError, ValueError):
        return None
    if value > 1e12:  # ms
        value /= 1000.0
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _parse_isoish(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return _ms_to_dt(raw)
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _mtime_dt(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def _in_range(
    when: datetime | None, since: datetime, until: datetime
) -> bool:
    if when is None:
        return False
    return since <= when <= until


def _norm_path(path: str | None) -> str | None:
    if not path:
        return None
    try:
        return str(Path(path).expanduser())
    except Exception:
        return path


def _cwd_match(session_cwd: str | None, filter_cwd: str | None) -> bool:
    if not filter_cwd:
        return True
    if not session_cwd:
        return False
    try:
        a = os.path.normcase(os.path.normpath(session_cwd))
        b = os.path.normcase(os.path.normpath(filter_cwd))
        return a == b or a.startswith(b + os.sep)
    except Exception:
        return session_cwd == filter_cwd


def _open_sqlite_ro(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    return con


def _read_jsonl_records(
    path: Path, *, max_lines: int = 5000
) -> tuple[list[dict[str, Any]], int]:
    records: list[dict[str, Any]] = []
    malformed = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for i, line in enumerate(handle):
                if i >= max_lines:
                    break
                if not line.strip():
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    malformed += 1
                    continue
                if isinstance(value, dict):
                    records.append(value)
                else:
                    malformed += 1
    except OSError:
        return [], 1
    return records, malformed


def _clip_excerpt(parts: Iterable[str], limit: int = DEFAULT_EXCERPT_CHARS) -> str:
    chunks: list[str] = []
    total = 0
    for part in parts:
        text = _safe_text(part).strip()
        if not text:
            continue
        if total >= limit:
            break
        take = text[: max(0, limit - total)]
        chunks.append(take)
        total += len(take)
    return "\n---\n".join(chunks)


def _entry(
    agent: str,
    session_id: str,
    *,
    title: str | None,
    cwd: str | None,
    created_at: datetime | None,
    updated_at: datetime | None,
    path: str,
    excerpt: str,
    message_count: int = 0,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "agent": agent,
        "session_id": session_id,
        "title": _one_line(title, 200) if title else None,
        "cwd": _norm_path(cwd),
        "created_at": _iso(created_at),
        "updated_at": _iso(updated_at) or _iso(created_at),
        "path": path,
        "excerpt": excerpt,
        "message_count": message_count,
        "warnings": warnings or [],
    }


def _claude_text_from_message(message: Any) -> str:
    if isinstance(message, str):
        return message
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        bits: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                bits.append(_safe_text(block.get("text")))
            elif isinstance(block, str):
                bits.append(block)
        return "\n".join(bits)
    return ""


# ---------------------------------------------------------------------------
# adapters
# ---------------------------------------------------------------------------


def scan_claude(
    since: datetime, until: datetime, filter_cwd: str | None, max_sessions: int
) -> list[dict[str, Any]]:
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (_home() / ".claude"))
    projects = root / "projects"
    if not projects.is_dir():
        return []
    candidates: list[tuple[datetime, Path]] = []
    try:
        project_dirs = [p for p in projects.iterdir() if p.is_dir() and not p.is_symlink()]
    except OSError:
        return []
    for project in project_dirs:
        try:
            files = list(project.iterdir())
        except OSError:
            continue
        for path in files:
            if (
                not path.is_file()
                or path.is_symlink()
                or path.suffix != ".jsonl"
                or not UUID_RE.fullmatch(path.stem)
            ):
                continue
            mtime = _mtime_dt(path)
            if mtime is None:
                continue
            # mtime prefilter (transcripts update when active)
            if mtime < since or mtime > until + timedelta(days=1):
                continue
            candidates.append((mtime, path))
    candidates.sort(key=lambda item: item[0], reverse=True)
    out: list[dict[str, Any]] = []
    for mtime, path in candidates:
        if len(out) >= max_sessions:
            break
        records, malformed = _read_jsonl_records(path, max_lines=8000)
        warnings: list[str] = []
        if malformed:
            warnings.append(f"skipped {malformed} malformed lines")
        timestamps: list[datetime] = []
        title: str | None = None
        cwd: str | None = None
        user_texts: list[str] = []
        asst_texts: list[str] = []
        msg_count = 0
        for rec in records:
            rtype = rec.get("type")
            if rtype == "custom-title" and isinstance(rec.get("customTitle"), str):
                title = rec["customTitle"]
            elif rtype == "ai-title" and isinstance(rec.get("aiTitle"), str):
                title = title or rec["aiTitle"]
            elif rtype == "summary" and isinstance(rec.get("summary"), str):
                title = title or rec["summary"]
            ts = _parse_isoish(rec.get("timestamp"))
            if ts:
                timestamps.append(ts)
            if isinstance(rec.get("cwd"), str) and rec["cwd"]:
                cwd = rec["cwd"]
            if rtype == "user":
                msg_count += 1
                text = _claude_text_from_message(rec.get("message"))
                if text and not _is_meta_noise(text):
                    user_texts.append(text)
            elif rtype == "assistant":
                msg_count += 1
                text = _claude_text_from_message(rec.get("message"))
                if text and not _is_meta_noise(text):
                    asst_texts.append(text)
        updated = timestamps[-1] if timestamps else mtime
        created = timestamps[0] if timestamps else mtime
        if not _in_range(updated, since, until):
            # also accept if created in range
            if not _in_range(created, since, until):
                continue
        if not _cwd_match(cwd, filter_cwd):
            continue
        if not title:
            title = _title_from_users(user_texts)
        excerpt_parts = []
        for t in user_texts[:3]:
            excerpt_parts.append(f"user: {t}")
        for t in asst_texts[:2]:
            excerpt_parts.append(f"assistant: {t}")
        out.append(
            _entry(
                "claude",
                path.stem,
                title=title,
                cwd=cwd,
                created_at=created,
                updated_at=updated,
                path=str(path),
                excerpt=_clip_excerpt(excerpt_parts),
                message_count=msg_count,
                warnings=warnings,
            )
        )
    return out


def scan_codex(
    since: datetime, until: datetime, filter_cwd: str | None, max_sessions: int
) -> list[dict[str, Any]]:
    home = Path(os.environ.get("CODEX_HOME") or (_home() / ".codex"))
    sessions_root = home / "sessions"
    if not sessions_root.is_dir():
        return []
    paths: list[Path] = []
    try:
        for path in sessions_root.rglob("rollout-*.jsonl"):
            if path.is_file() and not path.is_symlink() and CODEX_ROLLOUT_RE.match(path.name):
                mtime = _mtime_dt(path)
                if mtime is None:
                    continue
                if mtime < since or mtime > until:
                    # filename may still be outside; use mtime primarily
                    continue
                paths.append(path)
    except OSError:
        return []
    paths.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    out: list[dict[str, Any]] = []
    for path in paths:
        if len(out) >= max_sessions:
            break
        records, malformed = _read_jsonl_records(path, max_lines=4000)
        warnings = [f"skipped {malformed} malformed lines"] if malformed else []
        session_id = path.stem
        m = CODEX_ROLLOUT_RE.match(path.name)
        if m:
            session_id = m.group(1)
        title: str | None = None
        cwd: str | None = None
        created: datetime | None = None
        updated = _mtime_dt(path)
        user_texts: list[str] = []
        asst_texts: list[str] = []
        msg_count = 0
        for rec in records:
            rtype = rec.get("type")
            if rtype == "session_meta":
                payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else rec
                if isinstance(payload, dict):
                    if isinstance(payload.get("id"), str):
                        session_id = payload["id"]
                    cwd = payload.get("cwd") or payload.get("working_directory") or cwd
                    created = _parse_isoish(payload.get("timestamp")) or created
                    if isinstance(payload.get("title"), str):
                        title = payload["title"]
            ts = _parse_isoish(rec.get("timestamp")) or updated
            if rtype == "response_item":
                payload = rec.get("payload")
                if not isinstance(payload, dict):
                    continue
                role = payload.get("role")
                text = ""
                content = payload.get("content")
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    bits = []
                    for block in content:
                        if isinstance(block, dict):
                            if block.get("type") in {"input_text", "output_text", "text"}:
                                bits.append(_safe_text(block.get("text")))
                            elif isinstance(block.get("text"), str):
                                bits.append(block["text"])
                    text = "\n".join(bits)
                if role == "user" and text and not _is_meta_noise(text):
                    msg_count += 1
                    user_texts.append(text)
                elif role == "assistant" and text and not _is_meta_noise(text):
                    msg_count += 1
                    asst_texts.append(text)
            elif rtype == "event_msg":
                payload = rec.get("payload")
                if isinstance(payload, dict) and payload.get("type") == "user_message":
                    msg = payload.get("message")
                    if isinstance(msg, str) and msg and not _is_meta_noise(msg):
                        user_texts.append(msg)
                        msg_count += 1
            if ts and (updated is None or ts > updated):
                updated = ts
        if not _in_range(updated, since, until):
            continue
        if not _cwd_match(cwd, filter_cwd):
            continue
        if not title:
            title = _title_from_users(user_texts)
        excerpt_parts = [f"user: {t}" for t in user_texts[:3]] + [
            f"assistant: {t}" for t in asst_texts[:2]
        ]
        out.append(
            _entry(
                "codex",
                session_id,
                title=title,
                cwd=cwd,
                created_at=created,
                updated_at=updated,
                path=str(path),
                excerpt=_clip_excerpt(excerpt_parts),
                message_count=msg_count,
                warnings=warnings,
            )
        )
    return out


def _opencode_db_paths() -> list[Path]:
    """Resolve OpenCode DB paths.

    OpenCode follows XDG on Windows when set, e.g.
    XDG_DATA_HOME=D:\\OpenCode\\data → D:\\OpenCode\\data\\opencode\\opencode.db
    """
    paths: list[Path] = []
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        paths.append(Path(xdg).expanduser() / "opencode" / "opencode.db")
    # explicit override used by some installs
    for env in ("OPENCODE_DATA_DIR", "OPENCODE_DATA", "OPENCODE_HOME"):
        raw = os.environ.get(env, "").strip()
        if not raw:
            continue
        base = Path(raw).expanduser()
        paths.append(base / "opencode.db" if base.name.endswith(".db") else base / "opencode" / "opencode.db")
        paths.append(base / "opencode.db")
    paths.append(_home() / ".local" / "share" / "opencode" / "opencode.db")
    # de-dupe while preserving order
    seen: set[str] = set()
    out: list[Path] = []
    for p in paths:
        try:
            key = str(p.resolve()) if p.exists() else str(p)
        except OSError:
            key = str(p)
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def _pick_opencode_db() -> Path | None:
    """Prefer the largest existing opencode.db among candidates (real install vs stub)."""
    existing = [p for p in _opencode_db_paths() if p.is_file()]
    if not existing:
        return None
    # XDG path first if present; else largest file (avoids tiny ~/.local stub)
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        preferred = Path(xdg).expanduser() / "opencode" / "opencode.db"
        if preferred.is_file():
            return preferred
    return max(existing, key=lambda p: p.stat().st_size)


def scan_opencode(
    since: datetime, until: datetime, filter_cwd: str | None, max_sessions: int
) -> list[dict[str, Any]]:
    db_path = _pick_opencode_db()
    if db_path is None:
        return []
    since_ms = int(since.timestamp() * 1000)
    until_ms = int(until.timestamp() * 1000)
    out: list[dict[str, Any]] = []
    try:
        with _open_sqlite_ro(db_path) as con:
            tables = {
                r[0]
                for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "session" not in tables:
                return []
            rows = con.execute(
                """
                SELECT id, directory, path, title, time_created, time_updated
                FROM session
                WHERE COALESCE(time_updated, time_created, 0) BETWEEN ? AND ?
                ORDER BY COALESCE(time_updated, time_created) DESC
                LIMIT ?
                """,
                (since_ms, until_ms, max_sessions),
            ).fetchall()
            for row in rows:
                cwd = row["directory"] or row["path"]
                if not _cwd_match(cwd, filter_cwd):
                    continue
                created = _ms_to_dt(row["time_created"])
                updated = _ms_to_dt(row["time_updated"]) or created
                excerpt_parts: list[str] = []
                msg_count = 0
                # OpenCode stores body text in `part` (type=text); `message.data` is mostly metadata.
                if "part" in tables:
                    parts = con.execute(
                        """
                        SELECT data FROM part
                        WHERE session_id = ?
                        ORDER BY time_created ASC
                        LIMIT 40
                        """,
                        (row["id"],),
                    ).fetchall()
                    for p in parts:
                        try:
                            data = json.loads(p["data"]) if isinstance(p["data"], str) else p["data"]
                        except (TypeError, json.JSONDecodeError):
                            continue
                        if not isinstance(data, dict):
                            continue
                        ptype = data.get("type")
                        if ptype == "text" and isinstance(data.get("text"), str):
                            text = data["text"].strip()
                            if text and not _is_meta_noise(text):
                                msg_count += 1
                                excerpt_parts.append(f"text: {text}")
                        elif ptype == "reasoning" and isinstance(data.get("text"), str):
                            # skip long internal reasoning for privacy/noise
                            continue
                elif "message" in tables:
                    msgs = con.execute(
                        """
                        SELECT data FROM message
                        WHERE session_id = ?
                        ORDER BY time_created ASC
                        LIMIT 12
                        """,
                        (row["id"],),
                    ).fetchall()
                    for m in msgs:
                        msg_count += 1
                        try:
                            data = json.loads(m["data"]) if isinstance(m["data"], str) else m["data"]
                        except (TypeError, json.JSONDecodeError):
                            continue
                        if not isinstance(data, dict):
                            continue
                        role = data.get("role") or data.get("type") or ""
                        text = ""
                        if isinstance(data.get("content"), str):
                            text = data["content"]
                        elif isinstance(data.get("text"), str):
                            text = data["text"]
                        if text and role in ("user", "assistant", "human", "ai", ""):
                            excerpt_parts.append(f"{role or 'msg'}: {text}")
                if "message" in tables and msg_count == 0:
                    try:
                        msg_count = int(
                            con.execute(
                                "SELECT COUNT(*) c FROM message WHERE session_id = ?",
                                (row["id"],),
                            ).fetchone()["c"]
                        )
                    except (sqlite3.Error, TypeError, KeyError):
                        pass
                out.append(
                    _entry(
                        "opencode",
                        row["id"],
                        title=row["title"],
                        cwd=cwd,
                        created_at=created,
                        updated_at=updated,
                        path=str(db_path) + f"#session/{row['id']}",
                        excerpt=_clip_excerpt(excerpt_parts),
                        message_count=msg_count,
                    )
                )
    except sqlite3.Error as exc:
        return [
            _entry(
                "opencode",
                "error",
                title="opencode scan failed",
                cwd=None,
                created_at=None,
                updated_at=None,
                path=str(db_path),
                excerpt="",
                warnings=[str(exc)],
            )
        ][:0]  # empty — don't invent sessions
    return out


def scan_kimi(
    since: datetime, until: datetime, filter_cwd: str | None, max_sessions: int
) -> list[dict[str, Any]]:
    root = _home() / ".kimi-code"
    sessions_root = root / "sessions"
    if not sessions_root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    state_files: list[Path] = []
    try:
        for path in sessions_root.rglob("state.json"):
            if path.is_file() and not path.is_symlink():
                state_files.append(path)
    except OSError:
        return []
    scored: list[tuple[datetime, Path, dict[str, Any]]] = []
    for state_path in state_files:
        try:
            data = json.loads(state_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        updated = _parse_isoish(data.get("updatedAt")) or _mtime_dt(state_path)
        created = _parse_isoish(data.get("createdAt"))
        if not _in_range(updated, since, until) and not _in_range(created, since, until):
            continue
        scored.append((updated or created or datetime.min.replace(tzinfo=timezone.utc), state_path, data))
    scored.sort(key=lambda item: item[0], reverse=True)
    for updated, state_path, data in scored[: max_sessions * 2]:
        if len(out) >= max_sessions:
            break
        cwd = data.get("workDir")
        if not _cwd_match(cwd, filter_cwd):
            continue
        session_dir = state_path.parent
        session_id = session_dir.name
        title = data.get("title") or data.get("lastPrompt")
        created = _parse_isoish(data.get("createdAt"))
        excerpt_parts: list[str] = []
        if isinstance(data.get("lastPrompt"), str):
            excerpt_parts.append(f"user: {data['lastPrompt']}")
        wire = session_dir / "agents" / "main" / "wire.jsonl"
        msg_count = 0
        if wire.is_file():
            records, _ = _read_jsonl_records(wire, max_lines=2000)
            for rec in records:
                rtype = rec.get("type")
                if rtype == "turn.prompt":
                    inp = rec.get("input")
                    texts = []
                    if isinstance(inp, list):
                        for item in inp:
                            if isinstance(item, dict) and item.get("type") == "text":
                                texts.append(_safe_text(item.get("text")))
                    elif isinstance(inp, str):
                        texts.append(inp)
                    if texts:
                        msg_count += 1
                        excerpt_parts.append(f"user: {' '.join(texts)}")
                elif rtype in {"turn.assistant", "assistant.message", "turn.response"}:
                    text = rec.get("text") or rec.get("content")
                    if isinstance(text, str) and text:
                        msg_count += 1
                        excerpt_parts.append(f"assistant: {text}")
        out.append(
            _entry(
                "kimi",
                session_id,
                title=title if isinstance(title, str) else None,
                cwd=cwd if isinstance(cwd, str) else None,
                created_at=created,
                updated_at=updated,
                path=str(session_dir),
                excerpt=_clip_excerpt(excerpt_parts),
                message_count=msg_count,
            )
        )
    return out


def scan_grok(
    since: datetime, until: datetime, filter_cwd: str | None, max_sessions: int
) -> list[dict[str, Any]]:
    root = Path(os.environ.get("GROK_HOME") or (_home() / ".grok"))
    sessions_root = root / "sessions"
    if not sessions_root.is_dir():
        return []
    summaries: list[Path] = []
    try:
        for path in sessions_root.rglob("summary.json"):
            if path.is_file() and not path.is_symlink():
                summaries.append(path)
    except OSError:
        return []
    scored: list[tuple[datetime, Path, dict[str, Any]]] = []
    for path in summaries:
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        updated = (
            _parse_isoish(data.get("last_active_at"))
            or _parse_isoish(data.get("updated_at"))
            or _mtime_dt(path)
        )
        created = _parse_isoish(data.get("created_at"))
        if not _in_range(updated, since, until) and not _in_range(created, since, until):
            continue
        scored.append((updated or created or datetime.min.replace(tzinfo=timezone.utc), path, data))
    scored.sort(key=lambda item: item[0], reverse=True)
    out: list[dict[str, Any]] = []
    for updated, path, data in scored:
        if len(out) >= max_sessions:
            break
        info = data.get("info") if isinstance(data.get("info"), dict) else {}
        session_id = str(info.get("id") or path.parent.name)
        cwd = info.get("cwd")
        # try decode parent group folder if cwd missing
        if not cwd:
            group = path.parent.parent.name
            try:
                cwd = unquote(group)
            except Exception:
                cwd = group
        if not _cwd_match(cwd if isinstance(cwd, str) else None, filter_cwd):
            continue
        title = data.get("generated_title") or data.get("session_summary")
        created = _parse_isoish(data.get("created_at"))
        excerpt_parts: list[str] = []
        if isinstance(data.get("session_summary"), str):
            excerpt_parts.append(f"summary: {data['session_summary']}")
        chat = path.parent / "chat_history.jsonl"
        msg_count = int(data.get("num_chat_messages") or data.get("num_messages") or 0)
        if chat.is_file():
            records, _ = _read_jsonl_records(chat, max_lines=500)
            for rec in records:
                role = rec.get("type") or rec.get("role")
                content = rec.get("content")
                text = ""
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    bits = []
                    for item in content:
                        if isinstance(item, dict) and item.get("type") == "text":
                            bits.append(_safe_text(item.get("text")))
                        elif isinstance(item, str):
                            bits.append(item)
                    text = "\n".join(bits)
                if role == "user" and text and not text.startswith("<"):
                    # skip huge system-ish payloads
                    if len(text) > 4000:
                        text = text[:4000]
                    if "system-reminder" in text and len(text) > 500:
                        continue
                    excerpt_parts.append(f"user: {text}")
                elif role == "assistant" and text:
                    excerpt_parts.append(f"assistant: {text[:1500]}")
        out.append(
            _entry(
                "grok",
                session_id,
                title=title if isinstance(title, str) else None,
                cwd=cwd if isinstance(cwd, str) else None,
                created_at=created,
                updated_at=updated,
                path=str(path.parent),
                excerpt=_clip_excerpt(excerpt_parts),
                message_count=msg_count,
            )
        )
    return out


def _hermes_db_paths() -> list[Path]:
    paths: list[Path] = []
    env = os.environ.get("HERMES_HOME", "").strip()
    if env:
        paths.append(Path(env) / "state.db")
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        paths.append(Path(local) / "hermes" / "state.db")
    paths.append(Path(r"e:/tools/hermes/state.db"))
    paths.append(_home() / ".hermes" / "state.db")
    seen: set[str] = set()
    out: list[Path] = []
    for p in paths:
        try:
            key = str(p.resolve()) if p.exists() else str(p)
        except OSError:
            key = str(p)
        if key in seen:
            continue
        seen.add(key)
        if p.is_file():
            out.append(p)
    return out


def scan_hermes(
    since: datetime, until: datetime, filter_cwd: str | None, max_sessions: int
) -> list[dict[str, Any]]:
    since_sec = since.timestamp()
    until_sec = until.timestamp()
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for db_path in _hermes_db_paths():
        try:
            with _open_sqlite_ro(db_path) as con:
                tables = {
                    r[0]
                    for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "sessions" not in tables:
                    continue
                # use started_at/ended_at; prefer max activity
                rows = con.execute(
                    """
                    SELECT id, title, display_name, cwd, started_at, ended_at,
                           message_count, source
                    FROM sessions
                    WHERE COALESCE(ended_at, started_at, 0) BETWEEN ? AND ?
                       OR (started_at BETWEEN ? AND ?)
                    ORDER BY COALESCE(ended_at, started_at) DESC
                    LIMIT ?
                    """,
                    (since_sec, until_sec, since_sec, until_sec, max_sessions),
                ).fetchall()
                for row in rows:
                    sid = row["id"]
                    if sid in seen_ids:
                        continue
                    cwd = row["cwd"]
                    # try model_config cwd if missing — skip heavy; already selected
                    if not _cwd_match(cwd, filter_cwd):
                        continue
                    started = _sec_to_dt(row["started_at"])
                    ended = _sec_to_dt(row["ended_at"])
                    updated = ended or started
                    if not _in_range(updated, since, until) and not _in_range(
                        started, since, until
                    ):
                        continue
                    title = row["title"] or row["display_name"]
                    excerpt_parts: list[str] = []
                    msg_count = int(row["message_count"] or 0)
                    if "messages" in tables:
                        msgs = con.execute(
                            """
                            SELECT role, content FROM messages
                            WHERE session_id = ?
                              AND COALESCE(active, 1) = 1
                              AND role IN ('user', 'assistant', 'human')
                            ORDER BY timestamp ASC
                            LIMIT 10
                            """,
                            (sid,),
                        ).fetchall()
                        for m in msgs:
                            content = m["content"]
                            if not content:
                                continue
                            text = content if isinstance(content, str) else str(content)
                            if len(text) > 3000 and m["role"] != "user":
                                text = text[:3000]
                            # skip giant system prompts mistaken as content
                            if len(text) > 8000:
                                text = text[:8000]
                            excerpt_parts.append(f"{m['role']}: {text}")
                        if not msg_count:
                            msg_count = len(msgs)
                    if not title and excerpt_parts:
                        title = _one_line(excerpt_parts[0].split(":", 1)[-1], 80)
                    seen_ids.add(sid)
                    out.append(
                        _entry(
                            "hermes",
                            sid,
                            title=title if isinstance(title, str) else None,
                            cwd=cwd if isinstance(cwd, str) else None,
                            created_at=started,
                            updated_at=updated,
                            path=str(db_path) + f"#session/{sid}",
                            excerpt=_clip_excerpt(excerpt_parts),
                            message_count=msg_count,
                        )
                    )
                    if len(out) >= max_sessions:
                        return out
        except sqlite3.Error:
            continue
    return out


SCANNERS: dict[str, Callable[..., list[dict[str, Any]]]] = {
    "claude": scan_claude,
    "codex": scan_codex,
    "opencode": scan_opencode,
    "kimi": scan_kimi,
    "grok": scan_grok,
    "hermes": scan_hermes,
}


def scan(
    since: datetime,
    until: datetime,
    agents: Iterable[str],
    filter_cwd: str | None = None,
    max_sessions: int = DEFAULT_MAX_SESSIONS,
    since_label: str | None = None,
    until_label: str | None = None,
) -> dict[str, Any]:
    by_agent: dict[str, list[dict[str, Any]]] = {}
    all_sessions: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    for agent in agents:
        agent = agent.strip().lower()
        if agent not in SCANNERS:
            errors[agent] = "unsupported agent"
            continue
        try:
            rows = SCANNERS[agent](since, until, filter_cwd, max_sessions)
        except Exception as exc:  # noqa: BLE001 — isolate adapters
            errors[agent] = str(exc)
            rows = []
        # sort newest first
        rows.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
        if rows:
            by_agent[agent] = rows[:max_sessions]
            all_sessions.extend(rows[:max_sessions])
    all_sessions.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
    return {
        "since": _iso(since),
        "until": _iso(until),
        "since_label": since_label or (since.astimezone().date().isoformat()),
        "until_label": until_label or (until.astimezone().date().isoformat()),
        "filter_cwd": filter_cwd,
        "agents_requested": list(agents),
        "agents_hit": list(by_agent.keys()),
        "total": len(all_sessions),
        "sessions": all_sessions,
        "by_agent": by_agent,
        "errors": errors,
    }


def resolve_output_path(
    out: str | None,
    out_dir: str | None,
    *,
    default_name: str,
) -> Path | None:
    """Resolve where to write a file.

    - ``--out-dir DIR`` alone → ``DIR/default_name``
    - ``--out PATH`` absolute → as-is
    - ``--out NAME`` + ``--out-dir DIR`` → ``DIR/NAME``
    - ``--out NAME`` alone → relative to cwd
    """
    if not out and not out_dir:
        return None
    if out_dir:
        base = Path(out_dir).expanduser()
        if out:
            p = Path(out).expanduser()
            return p if p.is_absolute() else base / p
        return base / default_name
    assert out is not None
    return Path(out).expanduser()


def _local_today() -> datetime:
    """Local-calendar today at 00:00, as aware local datetime."""
    now = datetime.now().astimezone()
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def resolve_time_range(
    *,
    since: str | None = None,
    until: str | None = None,
    days: int | None = None,
    period: str | None = None,
    now: datetime | None = None,
) -> tuple[datetime, datetime, str, str]:
    """Resolve CLI time window to (since, until, since_label, until_label).

    Priority: explicit ``since``/``until`` > ``days`` > ``period`` > default last 7 days.
    Labels are local calendar dates ``YYYY-MM-DD``.
    """
    now_local = (now or datetime.now().astimezone()).astimezone()
    today0 = now_local.replace(hour=0, minute=0, second=0, microsecond=0)

    # Explicit absolute range
    if since or until:
        if not since:
            raise ValueError("--until requires --since (or use --days / --period)")
        since_dt = _parse_when(since, end_of_day=False)
        until_dt = (
            _parse_when(until, end_of_day=True)
            if until
            else now_local.astimezone(timezone.utc)
        )
        if until_dt.tzinfo is None:
            until_dt = until_dt.astimezone()
        since_label = since.strip()[:10]
        until_label = (
            until.strip()[:10]
            if until
            else now_local.date().isoformat()
        )
        return since_dt, until_dt.astimezone(timezone.utc), since_label, until_label

    # Last N days inclusive of today: today-(N-1) 00:00 → now
    if days is not None:
        if days < 1:
            raise ValueError("--days must be >= 1")
        start = today0 - timedelta(days=days - 1)
        since_label = start.date().isoformat()
        until_label = now_local.date().isoformat()
        return (
            start.astimezone(timezone.utc),
            now_local.astimezone(timezone.utc),
            since_label,
            until_label,
        )

    # Named period
    if period:
        key = period.strip().lower().replace(" ", "")
        aliases = {
            "today": "today",
            "今天": "today",
            "yesterday": "yesterday",
            "昨天": "yesterday",
            "week": "week",
            "thisweek": "week",
            "本周": "week",
            "month": "month",
            "thismonth": "month",
            "本月": "month",
            "7d": "7d",
            "7day": "7d",
            "7days": "7d",
            "last7": "7d",
            "最近7天": "7d",
            "近一周": "7d",
            "一周": "7d",
            "3d": "3d",
            "最近3天": "3d",
            "14d": "14d",
            "最近14天": "14d",
            "30d": "30d",
            "最近30天": "30d",
        }
        # also accept "最近N天" / "Nd"
        m = re.fullmatch(r"(?:最近)?(\d+)天?", key) or re.fullmatch(r"(\d+)d(?:ays?)?", key)
        if m:
            return resolve_time_range(days=int(m.group(1)), now=now_local)
        kind = aliases.get(key) or aliases.get(period.strip())
        if kind is None:
            raise ValueError(
                f"unknown --period {period!r}; try today/yesterday/week/month/7d "
                "or 今天/昨天/本周/本月/最近7天"
            )
        if kind == "today":
            start = today0
            end = now_local
        elif kind == "yesterday":
            start = today0 - timedelta(days=1)
            end = today0 - timedelta(microseconds=1)
        elif kind == "week":
            # Monday=0
            start = today0 - timedelta(days=today0.weekday())
            end = now_local
        elif kind == "month":
            start = today0.replace(day=1)
            end = now_local
        elif kind.endswith("d") and kind[:-1].isdigit():
            return resolve_time_range(days=int(kind[:-1]), now=now_local)
        else:
            raise ValueError(f"unhandled period kind {kind!r}")
        return (
            start.astimezone(timezone.utc),
            end.astimezone(timezone.utc),
            start.date().isoformat(),
            end.date().isoformat(),
        )

    # Default: last 7 days
    return resolve_time_range(days=7, now=now_local)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan AI agent sessions in a time range",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "time range (pick one style):\n"
            "  --since 2026-08-01 --until 2026-08-12\n"
            "  --days 7\n"
            "  --period today|yesterday|week|month|7d|最近7天\n"
            "  (default if none: last 7 days)\n"
        ),
    )
    parser.add_argument(
        "--since",
        default=None,
        help="Start time ISO date/datetime (use with optional --until)",
    )
    parser.add_argument("--until", default=None, help="End time (default: now if --since set)")
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="Last N calendar days inclusive of today (e.g. 7 = 最近7天)",
    )
    parser.add_argument(
        "--period",
        default=None,
        help="Named range: today/yesterday/week/month/7d/3d/14d/30d "
        "or 今天/昨天/本周/本月/最近7天 (default if no time flags: 7d)",
    )
    parser.add_argument(
        "--agents",
        default=",".join(AGENTS),
        help=f"Comma list. Default: {','.join(AGENTS)}",
    )
    parser.add_argument("--cwd", default=None, help="Optional workspace filter")
    parser.add_argument("--max-sessions", type=int, default=DEFAULT_MAX_SESSIONS)
    parser.add_argument("--json", action="store_true", help="Print JSON to stdout")
    parser.add_argument(
        "--out",
        default=None,
        help="Write JSON to this file (absolute or relative). With --out-dir, relative names go under it.",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Output directory for scan JSON. If set without --out, writes "
        "{since}_to_{until}.scan.json under this directory.",
    )
    args = parser.parse_args(argv)

    # mutual clarity: days/period vs since
    modes = sum(
        1
        for flag in (args.since, args.days is not None, args.period)
        if flag not in (None, False, "")
    )
    if modes > 1 and args.since and (args.days is not None or args.period):
        print(
            "error: use either --since/--until or --days or --period, not mixed",
            file=sys.stderr,
        )
        return 2

    try:
        since, until, since_label, until_label = resolve_time_range(
            since=args.since,
            until=args.until,
            days=args.days,
            period=args.period,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if until < since:
        print("error: --until is before --since", file=sys.stderr)
        return 2

    default_name = f"{since_label}_to_{until_label}.scan.json"
    out_path = resolve_output_path(args.out, args.out_dir, default_name=default_name)

    agents = [a.strip().lower() for a in args.agents.split(",") if a.strip()]
    result = scan(
        since,
        until,
        agents,
        filter_cwd=args.cwd,
        max_sessions=max(1, args.max_sessions),
        since_label=since_label,
        until_label=until_label,
    )
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")
        print(
            f"wrote {out_path} total={result['total']} "
            f"agents={','.join(result['agents_hit']) or '(none)'} "
            f"range={since_label}..{until_label}"
        )
    if args.json or out_path is None:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
