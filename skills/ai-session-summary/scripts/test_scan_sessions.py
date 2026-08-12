#!/usr/bin/env python3
"""Minimal unit tests for scan_sessions helpers + time filter logic."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scan_sessions as ss  # noqa: E402


class TimeHelpers(unittest.TestCase):
    def test_parse_date_end_of_day(self) -> None:
        dt = ss._parse_when("2026-08-01", end_of_day=True)
        # end-of-day applied in local TZ then converted to UTC
        local = dt.astimezone()
        self.assertEqual(local.hour, 23)
        self.assertEqual(local.minute, 59)
        self.assertEqual(local.day, 1)

    def test_in_range(self) -> None:
        since = datetime(2026, 8, 1, tzinfo=timezone.utc)
        until = datetime(2026, 8, 10, tzinfo=timezone.utc)
        mid = datetime(2026, 8, 5, tzinfo=timezone.utc)
        self.assertTrue(ss._in_range(mid, since, until))
        self.assertFalse(ss._in_range(datetime(2026, 7, 1, tzinfo=timezone.utc), since, until))


class KimiAdapter(unittest.TestCase):
    def test_kimi_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".kimi-code" / "sessions" / "wd_demo" / "session_abc"
            root.mkdir(parents=True)
            (root / "state.json").write_text(
                json.dumps(
                    {
                        "createdAt": "2026-08-10T10:00:00Z",
                        "updatedAt": "2026-08-10T12:00:00Z",
                        "title": "Fix the build",
                        "lastPrompt": "please fix ci",
                        "workDir": "E:/demo",
                    }
                ),
                encoding="utf-8",
            )
            agents = root / "agents" / "main"
            agents.mkdir(parents=True)
            (agents / "wire.jsonl").write_text(
                json.dumps(
                    {
                        "type": "turn.prompt",
                        "input": [{"type": "text", "text": "please fix ci"}],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            # monkeypatch home
            old_home = ss._home
            ss._home = lambda: Path(tmp)  # type: ignore[assignment]
            try:
                since = datetime(2026, 8, 1, tzinfo=timezone.utc)
                until = datetime(2026, 8, 12, 23, 59, 59, tzinfo=timezone.utc)
                rows = ss.scan_kimi(since, until, None, 50)
            finally:
                ss._home = old_home  # type: ignore[assignment]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["title"], "Fix the build")
            self.assertIn("please fix ci", rows[0]["excerpt"])


class GrokAdapter(unittest.TestCase):
    def test_grok_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sess = (
                Path(tmp)
                / ".grok"
                / "sessions"
                / "e%3A%5Cdemo"
                / "019ff40f-0000-0000-0000-000000000001"
            )
            sess.mkdir(parents=True)
            (sess / "summary.json").write_text(
                json.dumps(
                    {
                        "info": {
                            "id": "019ff40f-0000-0000-0000-000000000001",
                            "cwd": "e:\\demo",
                        },
                        "session_summary": "Demo session",
                        "generated_title": "Demo session",
                        "created_at": "2026-08-11T01:00:00Z",
                        "updated_at": "2026-08-11T02:00:00Z",
                        "last_active_at": "2026-08-11T02:00:00Z",
                        "num_chat_messages": 2,
                    }
                ),
                encoding="utf-8",
            )
            (sess / "chat_history.jsonl").write_text(
                json.dumps({"type": "user", "content": "hello world"}) + "\n",
                encoding="utf-8",
            )
            old_home = ss._home
            ss._home = lambda: Path(tmp)  # type: ignore[assignment]
            try:
                since = datetime(2026, 8, 1, tzinfo=timezone.utc)
                until = datetime(2026, 8, 12, tzinfo=timezone.utc)
                rows = ss.scan_grok(since, until, None, 50)
            finally:
                ss._home = old_home  # type: ignore[assignment]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["title"], "Demo session")
            self.assertIn("hello world", rows[0]["excerpt"])


class ScanEmptyAgentOmitted(unittest.TestCase):
    def test_by_agent_skips_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_home = ss._home
            ss._home = lambda: Path(tmp)  # type: ignore[assignment]
            try:
                now = datetime.now(timezone.utc)
                result = ss.scan(
                    now - timedelta(days=1),
                    now,
                    agents=["kimi", "grok"],
                    max_sessions=10,
                )
            finally:
                ss._home = old_home  # type: ignore[assignment]
            self.assertEqual(result["total"], 0)
            self.assertEqual(result["agents_hit"], [])
            self.assertEqual(result["by_agent"], {})


class ResolveOutputPath(unittest.TestCase):
    def test_out_dir_alone(self) -> None:
        p = ss.resolve_output_path(None, r"D:\reports", default_name="a.scan.json")
        self.assertEqual(p, Path(r"D:\reports") / "a.scan.json")

    def test_out_dir_plus_relative_name(self) -> None:
        p = ss.resolve_output_path("foo.json", r"D:\reports", default_name="a.scan.json")
        self.assertEqual(p, Path(r"D:\reports") / "foo.json")

    def test_absolute_out_ignores_join(self) -> None:
        p = ss.resolve_output_path(
            r"E:\abs\out.json", r"D:\reports", default_name="a.scan.json"
        )
        self.assertEqual(p, Path(r"E:\abs\out.json"))

    def test_neither(self) -> None:
        self.assertIsNone(ss.resolve_output_path(None, None, default_name="x"))


class ResolveTimeRange(unittest.TestCase):
    def test_days_7(self) -> None:
        fixed = datetime(2026, 8, 12, 15, 30, tzinfo=timezone.utc).astimezone()
        since, until, sl, ul = ss.resolve_time_range(days=7, now=fixed)
        self.assertEqual(sl, "2026-08-06")
        self.assertEqual(ul, fixed.date().isoformat())
        self.assertLessEqual(since, until)

    def test_period_today(self) -> None:
        fixed = datetime(2026, 8, 12, 15, 30, tzinfo=timezone.utc).astimezone()
        since, until, sl, ul = ss.resolve_time_range(period="今天", now=fixed)
        self.assertEqual(sl, ul)
        self.assertEqual(sl, fixed.date().isoformat())

    def test_period_7d_alias(self) -> None:
        fixed = datetime(2026, 8, 12, 12, 0, tzinfo=timezone.utc).astimezone()
        _, _, sl, ul = ss.resolve_time_range(period="最近7天", now=fixed)
        self.assertEqual(sl, "2026-08-06")
        self.assertEqual(ul, fixed.date().isoformat())

    def test_since_until(self) -> None:
        since, until, sl, ul = ss.resolve_time_range(
            since="2026-08-01", until="2026-08-12"
        )
        self.assertEqual(sl, "2026-08-01")
        self.assertEqual(ul, "2026-08-12")
        self.assertLess(since, until)

    def test_default_7_days(self) -> None:
        fixed = datetime(2026, 8, 12, 10, 0, tzinfo=timezone.utc).astimezone()
        _, _, sl, ul = ss.resolve_time_range(now=fixed)
        self.assertEqual(sl, "2026-08-06")
        self.assertEqual(ul, fixed.date().isoformat())


class OpenCodePath(unittest.TestCase):
    def test_xdg_data_home_preferred(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            xdg = Path(tmp) / "xdg"
            big = xdg / "opencode"
            big.mkdir(parents=True)
            db = big / "opencode.db"
            db.write_bytes(b"0" * 1000)
            stub_root = Path(tmp) / "home" / ".local" / "share" / "opencode"
            stub_root.mkdir(parents=True)
            stub = stub_root / "opencode.db"
            stub.write_bytes(b"0" * 10)
            old_home = ss._home
            old_env = os.environ.get("XDG_DATA_HOME")
            ss._home = lambda: Path(tmp) / "home"  # type: ignore[assignment]
            os.environ["XDG_DATA_HOME"] = str(xdg)
            try:
                picked = ss._pick_opencode_db()
            finally:
                ss._home = old_home  # type: ignore[assignment]
                if old_env is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_env
            self.assertEqual(picked, db)


if __name__ == "__main__":
    unittest.main()
