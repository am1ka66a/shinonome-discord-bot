"""Offline tests for previously uncovered money paths and Phase 4 guard/UX fixes."""
import contextlib
import datetime
import http.client
import json
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from bot_modules import (
    activity_repo,
    config,
    domain_sync,
    economy_repo,
    economy_service,
    lottery_repo,
    social_repo,
    wanted_repo,
)
from bot_modules.tx_ops import get_locked_user_balance, lock_user_rows, log_transaction_in_tx
from bot_modules.xiaomi import wallet as xiaomi_wallet
import local_dns
from test_regressions import SqliteConnection


class _MoneySqliteConnection(SqliteConnection):
    """Extends SqliteConnection with MySQL UPSERT & date/datetime parsing for offline tests."""

    def execute(self, sql, args=()):
        s = sql
        if "ON DUPLICATE KEY UPDATE user_id=user_id" in s:
            s = s.replace("INSERT INTO", "INSERT OR IGNORE INTO").replace(" ON DUPLICATE KEY UPDATE user_id=user_id", "")
        elif "ON DUPLICATE KEY UPDATE week_key=week_key" in s:
            s = s.replace("INSERT INTO", "INSERT OR IGNORE INTO").replace(" ON DUPLICATE KEY UPDATE week_key=week_key", "")
        elif "ON DUPLICATE KEY UPDATE last_claim=%s" in s:
            s = s.replace(" ON DUPLICATE KEY UPDATE last_claim=%s", " ON CONFLICT(user_id) DO UPDATE SET last_claim=excluded.last_claim")
            args = args[:-1]
        elif "ON DUPLICATE KEY UPDATE last_vc_reward=%s" in s:
            s = s.replace(" ON DUPLICATE KEY UPDATE last_vc_reward=%s", " ON CONFLICT(user_id) DO UPDATE SET last_vc_reward=excluded.last_vc_reward")
            args = args[:-1]
        elif "ON DUPLICATE KEY UPDATE tickets=tickets+%s, amount_paid=amount_paid+%s" in s:
            s = s.replace(
                " ON DUPLICATE KEY UPDATE tickets=tickets+%s, amount_paid=amount_paid+%s",
                " ON CONFLICT(week_key, user_id) DO UPDATE SET tickets=tickets+excluded.tickets, amount_paid=amount_paid+excluded.amount_paid",
            )
            args = args[:-2]
        if "ORDER BY id DESC LIMIT 1" in s:
            s = s.replace(" ORDER BY id DESC LIMIT 1", "")
        norm_args = tuple(
            a.isoformat() if isinstance(a, datetime.date) and not isinstance(a, datetime.datetime) else a
            for a in args
        )
        return super().execute(s, norm_args)

    def fetchone(self):
        row = super().fetchone()
        if row is None:
            return None
        out = []
        for val in row:
            if isinstance(val, str):
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
                    out.append(datetime.date.fromisoformat(val))
                    continue
                if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", val):
                    out.append(datetime.datetime.fromisoformat(val))
                    continue
            out.append(val)
        return tuple(out)

    def fetchall(self):
        return self.cur.fetchall()

    @contextlib.contextmanager
    def scope(self):
        yield self


class MoneyPathsTests(unittest.TestCase):
    def setUp(self):
        self.conn = _MoneySqliteConnection()
        self.addCleanup(self.conn.db.close)
        self.conn.db.executescript("""
            ALTER TABLE users ADD COLUMN last_beg TIMESTAMP;
            ALTER TABLE users ADD COLUMN last_rescue TIMESTAMP;
            ALTER TABLE users ADD COLUMN rescue_count INTEGER DEFAULT 0;
            ALTER TABLE users ADD COLUMN last_rob TIMESTAMP;
            ALTER TABLE users ADD COLUMN last_bicycle TIMESTAMP;
            ALTER TABLE users ADD COLUMN last_role_change TIMESTAMP;
            ALTER TABLE users ADD COLUMN last_good_citizen_cert_action TIMESTAMP;
            ALTER TABLE users ADD COLUMN last_wanted_buyout TIMESTAMP;
            ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'civilian';
            ALTER TABLE users ADD COLUMN wanted_stars INTEGER DEFAULT 0;
            ALTER TABLE users ADD COLUMN wanted_hunted_count INTEGER DEFAULT 0;
            ALTER TABLE users ADD COLUMN last_five_robs TEXT;
            ALTER TABLE users ADD COLUMN in_prison INTEGER DEFAULT 0;
            ALTER TABLE users ADD COLUMN prison_start TIMESTAMP;
            ALTER TABLE users ADD COLUMN bail_debt INTEGER DEFAULT 0;
            ALTER TABLE users ADD COLUMN good_citizen_cert_active INTEGER DEFAULT 0;
            ALTER TABLE users ADD COLUMN good_citizen_cert_broken_until TIMESTAMP;
            CREATE TABLE IF NOT EXISTS daily_claims (user_id TEXT PRIMARY KEY, last_claim TEXT);
            CREATE TABLE IF NOT EXISTS activity_stats (
                user_id TEXT PRIMARY KEY, msg_count INTEGER DEFAULT 0,
                last_msg_reward TIMESTAMP, last_vc_reward TIMESTAMP, last_exp_reward TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS prison_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT, criminal_id TEXT, cop_id TEXT,
                wanted_stars INTEGER, confiscated_amount INTEGER, cop_reward INTEGER,
                bail_cost INTEGER, arrested_at TIMESTAMP, released_at TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS bot_settings (setting_key TEXT PRIMARY KEY, value_json TEXT);
            CREATE TABLE IF NOT EXISTS lottery_rounds (
                week_key TEXT PRIMARY KEY, pool_amount INTEGER DEFAULT 0,
                ticket_count INTEGER DEFAULT 0, winner_id TEXT, drawn_at TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS lottery_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT, week_key TEXT NOT NULL,
                user_id TEXT NOT NULL, tickets INTEGER NOT NULL DEFAULT 1,
                amount_paid INTEGER NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (week_key, user_id)
            );
            INSERT OR REPLACE INTO bot_settings VALUES ('casino_open', 'true');
        """)
        self.conn.commit()
        self.now = datetime.datetime(2026, 12, 10, 12, 0, 0)

    def bal(self, uid):
        row = self.conn.db.execute("SELECT balance FROM users WHERE user_id=?", (str(uid),)).fetchone()
        return int(row[0]) if row else None

    def ledger_sum(self, uid):
        row = self.conn.db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM casino_logs WHERE user_id=?", (str(uid),)
        ).fetchone()
        return int(row[0])

    def test_claim_daily_reward_once_per_day_and_logged(self):
        self.conn.db.execute("INSERT INTO users (user_id, balance) VALUES ('1', 50000)")
        self.conn.commit()
        res1 = economy_repo.claim_daily_reward(
            lambda *a: None, lambda: self.now, config.TW_TZ,
            lambda: self.conn, log_transaction_in_tx, 1, daily_reward=100_000,
        )
        self.assertTrue(res1["claimed"])
        self.assertEqual(res1["balance"], 150_000)
        self.assertEqual(self.bal(1), 150_000)
        self.assertEqual(self.ledger_sum(1), 100_000)

        # Second claim on same TW date must be rejected
        res2 = economy_repo.claim_daily_reward(
            lambda *a: None, lambda: self.now, config.TW_TZ,
            lambda: self.conn, log_transaction_in_tx, 1, daily_reward=100_000,
        )
        self.assertFalse(res2["claimed"])
        self.assertEqual(self.bal(1), 150_000)

    def test_claim_rescue_sync_inflation_cooldown_and_limit(self):
        self.conn.db.execute("INSERT INTO users (user_id, balance, rescue_count) VALUES ('1', 0, 0)")
        self.conn.commit()
        res = economy_repo.claim_rescue_sync(
            lambda *a: None, lambda: self.conn, lambda: self.now,
            lambda: (2.5, 0, 0), log_transaction_in_tx, 1,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["reward"], 2500)
        self.assertEqual(res["claim_no"], 1)
        self.assertEqual(self.bal(1), 2500)
        self.assertEqual(self.ledger_sum(1), 2500)

        # Non-bankrupt user rejected
        res_rich = economy_repo.claim_rescue_sync(
            lambda *a: None, lambda: self.conn, lambda: self.now,
            lambda: (1.0, 0, 0), log_transaction_in_tx, 1,
        )
        self.assertFalse(res_rich["ok"])
        self.assertEqual(res_rich["reason"], "not_bankrupt")

        # Cooldown enforced when bankrupt again within 1 hour
        self.conn.db.execute("UPDATE users SET balance=0 WHERE user_id='1'")
        self.conn.commit()
        res_cd = economy_repo.claim_rescue_sync(
            lambda *a: None, lambda: self.conn,
            lambda: self.now + datetime.timedelta(minutes=30),
            lambda: (1.0, 0, 0), log_transaction_in_tx, 1,
        )
        self.assertFalse(res_cd["ok"])
        self.assertEqual(res_cd["reason"], "cooldown")

        # 10-claim lifetime limit enforced
        self.conn.db.execute("UPDATE users SET rescue_count=10 WHERE user_id='1'")
        self.conn.commit()
        res_lim = economy_repo.claim_rescue_sync(
            lambda *a: None, lambda: self.conn,
            lambda: self.now + datetime.timedelta(hours=2),
            lambda: (1.0, 0, 0), log_transaction_in_tx, 1,
        )
        self.assertFalse(res_lim["ok"])
        self.assertEqual(res_lim["reason"], "limit_reached")

    def test_transfer_users_and_debit_user_invariants(self):
        self.conn.db.execute("INSERT INTO users (user_id, balance) VALUES ('1', 1000)")
        self.conn.commit()
        # Transfer to non-existent user creates receiver and conserves coins
        out = economy_service.transfer_users(
            lambda: self.conn, lock_user_rows, get_locked_user_balance, log_transaction_in_tx,
            1, 2, 400, "轉帳支出", "轉帳收入",
        )
        self.assertTrue(out["ok"])
        self.assertEqual((self.bal(1), self.bal(2)), (600, 400))
        self.assertEqual(self.ledger_sum(1) + self.ledger_sum(2), 0)

        # Insufficient transfer rejected with zero mutation
        bad = economy_service.transfer_users(
            lambda: self.conn, lock_user_rows, get_locked_user_balance, log_transaction_in_tx,
            1, 2, 700, "轉帳支出", "轉帳收入",
        )
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["reason"], "insufficient")

        # debit_user respects require_casino_open and non-negative balance
        self.assertTrue(economy_service.debit_user(
            lambda: self.conn, get_locked_user_balance, log_transaction_in_tx,
            1, 200, "測試扣款", require_casino_open=True,
        ))
        self.assertEqual(self.bal(1), 400)
        self.conn.db.execute("UPDATE bot_settings SET value_json='false' WHERE setting_key='casino_open'")
        self.conn.commit()
        self.assertFalse(economy_service.debit_user(
            lambda: self.conn, get_locked_user_balance, log_transaction_in_tx,
            1, 100, "關閉扣款", require_casino_open=True,
        ))
        self.assertEqual(self.bal(1), 400)

    def test_wanted_break_citizen_pay_bail_and_buyout(self):
        self.conn.db.execute(
            "INSERT INTO users (user_id, balance, role, wanted_stars, in_prison, bail_debt, last_five_robs) "
            "VALUES ('1', 600000000, 'criminal', 3, 1, 50000, '[1000]')"
        )
        self.conn.db.execute(
            "INSERT INTO users (user_id, balance, role, good_citizen_cert_active) "
            "VALUES ('2', 10000, 'civilian', 1)"
        )
        self.conn.db.execute(
            "INSERT INTO prison_records (criminal_id, cop_id, wanted_stars, confiscated_amount, cop_reward, bail_cost) "
            "VALUES ('1', '9', 3, 1000, 1000, 100000)"
        )
        self.conn.commit()

        # Break citizen cert deducts 500M and sets 10-day ban
        br = wanted_repo.break_citizen_sync(
            lambda *a: None, lambda: self.conn, lock_user_rows, get_locked_user_balance, log_transaction_in_tx,
            500_000_000, 10, 1, 2, self.now,
        )
        self.assertTrue(br["ok"])
        self.assertEqual(self.bal(1), 100_000_000)
        active, broken_until = self.conn.db.execute(
            "SELECT good_citizen_cert_active, good_citizen_cert_broken_until FROM users WHERE user_id='2'"
        ).fetchone()
        self.assertEqual(active, 0)
        self.assertIsNotNone(broken_until)

        # Pay bail deducts bail_cost + bail_debt (100k + 50k = 150k) and marks released_at
        bail = wanted_repo.pay_bail_sync(
            lambda *a: None, lambda: self.conn, log_transaction_in_tx, 100_000, 1, self.now,
        )
        self.assertTrue(bail["ok"])
        self.assertEqual(bail["total_bail"], 150_000)
        self.assertEqual(self.bal(1), 99_850_000)
        in_pr, debt = self.conn.db.execute("SELECT in_prison, bail_debt FROM users WHERE user_id='1'").fetchone()
        self.assertEqual((in_pr, debt), (0, 0))
        rel = self.conn.db.execute("SELECT released_at FROM prison_records WHERE criminal_id='1'").fetchone()[0]
        self.assertIsNotNone(rel)

        # Wanted buyout clears stars + last_five_robs and enforces 24h cooldown
        bo = wanted_repo.wanted_buyout_sync(
            lambda *a: None, lambda: self.conn, domain_sync._user_role_value,
            log_transaction_in_tx, 300_000, 86400, 1, self.now,
        )
        self.assertTrue(bo["ok"])
        self.assertEqual(self.bal(1), 99_550_000)
        stars, hist = self.conn.db.execute("SELECT wanted_stars, last_five_robs FROM users WHERE user_id='1'").fetchone()
        self.assertEqual(stars, 0)
        self.assertIsNone(hist)

    def test_vc_rewards_and_casino_recovery_share(self):
        self.conn.db.execute("INSERT INTO users (user_id, balance) VALUES ('1', 0), ('9', 0)")
        self.conn.commit()
        n = activity_repo.award_vc_rewards_sync(lambda: self.conn, log_transaction_in_tx, ["1", "1"], self.now)
        self.assertEqual(n, 1)
        self.assertEqual(self.bal(1), 500)
        # Within 30 min cooldown -> 0 awarded
        n2 = activity_repo.award_vc_rewards_sync(
            lambda: self.conn, log_transaction_in_tx, ["1"], self.now + datetime.timedelta(minutes=10),
        )
        self.assertEqual(n2, 0)

        # apply_casino_recovery_share credits beneficiary
        with patch.object(domain_sync, "CASINO_RECOVERY_SHARE_ENABLED", True), \
             patch.object(domain_sync, "CASINO_RECOVERY_SHARE_RATE", 0.25), \
             patch.object(domain_sync, "CASINO_RECOVERY_SHARE_TARGET_ID", "9"), \
             patch.object(domain_sync, "get_db_connection", lambda: self.conn):
            shared = domain_sync.apply_casino_recovery_share(1000, "測試分潤")
        self.assertEqual(shared, 250)
        self.assertEqual(self.bal(9), 250)

    def test_lottery_buy_and_finalize_weighted_draw(self):
        self.conn.db.execute("INSERT INTO users (user_id, balance) VALUES ('1', 50000), ('2', 50000)")
        self.conn.commit()
        day1 = datetime.datetime(2026, 12, 9, 12, 0, 0)
        day2 = datetime.datetime(2026, 12, 10, 0, 5, 0)

        with patch.object(lottery_repo, "db_conn", self.conn.scope), \
             patch.object(lottery_repo.config, "now_tw_naive", lambda: day1):
            r1 = lottery_repo.buy_lottery_tickets_sync(1, 2, 10000, 10)
            r2 = lottery_repo.buy_lottery_tickets_sync(2, 1, 10000, 10)
        self.assertTrue(r1["ok"] and r2["ok"])
        self.assertEqual((self.bal(1), self.bal(2)), (30000, 40000))

        with patch.object(lottery_repo, "db_conn", self.conn.scope), \
             patch.object(lottery_repo.random, "randrange", return_value=2):
            drawn = lottery_repo.finalize_due_rounds_sync(day2)
        self.assertEqual(len(drawn), 1)
        self.assertEqual(drawn[0]["winner_id"], "2")
        self.assertEqual(drawn[0]["pool"], 30000)
        self.assertEqual(self.bal(2), 70000)
        # Total coins conserved across both players: 30000 + 70000 = 100000
        self.assertEqual(self.bal(1) + self.bal(2), 100000)

    def test_phase4_cooldowns_redpacket_dns_and_death_messages(self):
        # 1. /cooldowns reflects good_citizen_cert_broken_until
        broken_until = self.now + datetime.timedelta(days=5)
        self.conn.db.execute(
            "INSERT INTO users (user_id, balance, role, good_citizen_cert_broken_until) VALUES ('1', 50000, 'civilian', ?)",
            (broken_until.strftime("%Y-%m-%d %H:%M:%S"),),
        )
        self.conn.commit()
        with patch.object(social_repo, "db_cursor", self.conn.scope), \
             patch.object(social_repo.config, "now_tw_naive", lambda: self.now), \
             patch.object(social_repo.economy_repo, "refresh_hourly_bank", return_value={"bank": 0, "next_in_seconds": 600}):
            cd = social_repo.fetch_user_cooldowns_sync(1)
        gc_items = [it for it in cd["items"] if "good_citizen" in it["name"]]
        self.assertEqual(len(gc_items), 1)
        self.assertFalse(gc_items[0]["ready"])
        self.assertEqual(gc_items[0]["note"], "已被摧毀封鎖")

        # 2. is_redpacket_request handles Simplified Chinese & blocks negations/thanks
        self.assertTrue(xiaomi_wallet.is_redpacket_request("给我红包"))
        self.assertTrue(xiaomi_wallet.is_redpacket_request("发个大红包"))
        self.assertFalse(xiaomi_wallet.is_redpacket_request("不要給我紅包"))
        self.assertFalse(xiaomi_wallet.is_redpacket_request("別再給我紅包了"))
        self.assertFalse(xiaomi_wallet.is_redpacket_request("謝謝上次給我的紅包"))

        # 3. local_dns supports api.anthropic.com and falls back on HTTPException
        orig = Mock(return_value=[("fallback",)])
        resolver = local_dns.LocalDNS(orig)
        self.assertTrue(resolver.supports("api.anthropic.com"))
        with patch.object(resolver, "addresses", side_effect=http.client.RemoteDisconnected("eof")):
            out = resolver.getaddrinfo("api.anthropic.com", 443)
        self.assertEqual(out, [("fallback",)])

        # 4. minecraft_death_messages_zh_tw.json has no exact duplicate entries
        data = json.loads((ROOT / "data" / "minecraft_death_messages_zh_tw.json").read_text(encoding="utf-8"))
        msgs = data["messages"]
        self.assertEqual(len(msgs), len(set(msgs)))


if __name__ == "__main__":
    unittest.main()
