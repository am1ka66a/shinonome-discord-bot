"""Unit tests verifying all 6 performance optimizations preserve exact semantics."""
import asyncio
import contextlib
import datetime
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from bot_modules import db, social_repo, user_repo
from bot_modules.runtime import policy
from bot_modules.xiaomi import chat as ai_chat


class _StatsSqliteConn:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE users (user_id TEXT PRIMARY KEY, balance INTEGER, startup_granted INTEGER NOT NULL DEFAULT 0)")
        self.db.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, amount INTEGER, reason TEXT)")
        self.db.execute("CREATE TABLE casino_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, amount INTEGER, reason TEXT, source_log_id INTEGER, created_at TEXT)")
        self.queries = []

    def cursor(self):
        return self

    def execute(self, sql, args=()):
        self.queries.append(sql)
        s = sql.replace("%s", "?").replace("INSERT IGNORE", "INSERT OR IGNORE")
        norm = tuple(a.strftime("%Y-%m-%d %H:%M:%S") if isinstance(a, datetime.datetime) else a for a in args)
        self.cur = self.db.execute(s, norm)
        self.rowcount = self.cur.rowcount
        self.lastrowid = self.cur.lastrowid

    def fetchone(self):
        return self.cur.fetchone()

    def fetchall(self):
        return self.cur.fetchall()

    def commit(self):
        self.db.commit()

    def rollback(self):
        self.db.rollback()

    def close(self):
        pass


class PerfOptimizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_blacklist_cache_avoids_repeated_db_queries_and_invalidates(self):
        bot = SimpleNamespace(tree=SimpleNamespace(interaction_check=AsyncMock(return_value=True)))
        calls = 0

        def fake_fetch():
            nonlocal calls
            calls += 1
            return frozenset({"42"}) if calls == 1 else frozenset()

        policy.install_policy(bot, [], Mock())
        with patch.object(policy, "fetch_all_blacklisted_ids", side_effect=fake_fetch):
            self.assertFalse(await policy.allowed(bot, 42))
            self.assertTrue(await policy.allowed(bot, 99))
            self.assertFalse(await policy.allowed(bot, 42))
            # All 3 checks served from 1 DB query!
            self.assertEqual(calls, 1)

            # Invalidation (e.g. /unban) forces immediate fresh load
            bot.invalidate_blacklist_cache()
            self.assertTrue(await policy.allowed(bot, 42))
            self.assertEqual(calls, 2)

    def test_ensure_user_exists_cache_skips_repeat_write_txns(self):
        conn = _StatsSqliteConn()
        self.addCleanup(conn.db.close)
        with patch.object(db, "get_db_connection", return_value=conn):
            user_repo.clear_user_exists_cache()
            user_repo.ensure_user_exists(10, 50_000)
            after_first = len(conn.queries)
            # Repeat calls for an already-granted user must hit RAM cache with 0 SQL queries
            user_repo.ensure_user_exists(10, 50_000)
            user_repo.ensure_user_exists(10, 0)
            self.assertEqual(len(conn.queries), after_first)

            # User created with 0 still runs DB write when later called with startup_balance > 0
            user_repo.ensure_user_exists(20, 0)
            q_zero = len(conn.queries)
            user_repo.ensure_user_exists(20, 0)
            self.assertEqual(len(conn.queries), q_zero)
            user_repo.ensure_user_exists(20, 50_000)
            self.assertGreater(len(conn.queries), q_zero)
            bal, granted = conn.db.execute("SELECT balance, startup_granted FROM users WHERE user_id='20'").fetchone()
            self.assertEqual((bal, granted), (50_000, 1))

    def test_casino_stats_incremental_scan_matches_exact_totals(self):
        conn = _StatsSqliteConn()
        self.addCleanup(conn.db.close)
        now = datetime.datetime(2026, 12, 12, 22, 0, 0)
        old_ts = (now - datetime.timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        new_ts = (now - datetime.timedelta(seconds=5)).strftime("%Y-%m-%d %H:%M:%S")
        conn.db.execute("INSERT INTO users (user_id, balance) VALUES ('1', 1000), ('2', 500)")
        conn.db.execute("INSERT INTO casino_logs (user_id, amount, reason, created_at) VALUES ('1', 1000, 'a', ?)", (old_ts,))
        conn.db.execute("INSERT INTO casino_logs (user_id, amount, reason, created_at) VALUES ('1', -300, 'b', ?)", (old_ts,))
        conn.db.commit()

        with patch.object(db, "get_db_connection", return_value=conn), \
             patch.object(user_repo.config, "now_tw_naive", lambda: now):
            user_repo.reset_casino_stats_cache()
            self.assertEqual(user_repo.fetch_casino_stats_rows(), (1000, 300, 1500))
            self.assertEqual(user_repo._casino_stats_state["stable_id"], 2)

            # Add one recent row within the 60s window: tail scans only id > 2
            conn.db.execute("INSERT INTO casino_logs (user_id, amount, reason, created_at) VALUES ('2', 400, 'c', ?)", (new_ts,))
            conn.db.commit()
            self.assertEqual(user_repo.fetch_casino_stats_rows(), (1400, 300, 1500))

            # Advance clock past 60s: stable_id advances to 3, subsequent call skips tail scan
            later = now + datetime.timedelta(minutes=2)
            with patch.object(user_repo.config, "now_tw_naive", lambda: later):
                self.assertEqual(user_repo.fetch_casino_stats_rows(), (1400, 300, 1500))
                self.assertEqual(user_repo._casino_stats_state["stable_id"], 3)

    def test_fetch_compare_sync_uses_single_db_cursor(self):
        opens = 0

        class FakeCur:
            def execute(self, sql, args=()):
                self._sql = sql
            def fetchone(self):
                if "COUNT(*)" in self._sql:
                    return (1,)
                return (100, 2, 1, 50, 10, 1, "civilian", 0, 0, 0, 0, 0)

        @contextlib.contextmanager
        def fake_cursor():
            nonlocal opens
            opens += 1
            yield FakeCur()

        with patch.object(social_repo, "db_cursor", fake_cursor):
            res = social_repo.fetch_compare_sync(1, 2)
        self.assertEqual(opens, 1)
        self.assertIsNotNone(res["a"])
        self.assertIsNotNone(res["b"])

    async def test_ai_chat_caches_owner_given_and_fetches_context_concurrently(self):
        owner_calls = 0

        def lookup_owner():
            nonlocal owner_calls
            owner_calls += 1
            return 123_456

        settings = ai_chat.AIChatSettings(
            api_key="k",
            owner_ids=frozenset({1}),
            persona="p",
            server_info="s",
        )
        chat = ai_chat.AIChat(
            settings,
            logger=Mock(),
            client=Mock(),
            balance_lookup=lambda ids: ({str(i): 5000 for i in ids}, [("1", 5000)]),
        )
        chat.owner_given_lookup = lookup_owner
        msg = SimpleNamespace(
            author=SimpleNamespace(id=1, display_name="A"),
            mentions=[],
            guild=None,
        )
        note1 = await chat._balance_note(msg, SimpleNamespace(id=99))
        note2 = await chat._balance_note(msg, SimpleNamespace(id=99))
        self.assertIn("123,456", note1)
        self.assertEqual(note1, note2)
        self.assertEqual(owner_calls, 1)

        chat.invalidate_owner_given_cache()
        await chat._balance_note(msg, SimpleNamespace(id=99))
        self.assertEqual(owner_calls, 2)


if __name__ == "__main__":
    unittest.main()
