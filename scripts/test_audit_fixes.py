"""Regression tests for audited bug fixes (Batch 1: High severity)."""
import datetime
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import discord
from discord.ext import commands

from bot_modules import admin_commands, economy_repo, maintenance, rob_repo, state_repo, user_repo
from bot_modules.commands import duel, economy, russian_roulette, social, wanted
from bot_modules.db import db_cursor
from bot_modules.tx_ops import lock_user_rows, log_transaction_in_tx
from bot_modules.xiaomi import chat as ai_chat, memory as ai_memory
from test_regressions import SqliteConnection, context, interaction, nested_class


class Batch1HighSeverityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        self.ctx = context()

    async def asyncTearDown(self):
        await self.bot.close()

    async def test_profile_criminal_zero_stars_has_nonempty_field_and_no_third_party_mint(self):
        other = SimpleNamespace(
            id=99,
            display_name="Other",
            mention="<@99>",
            display_avatar=SimpleNamespace(url="https://example.com/a.png"),
        )
        self.ctx.update(
            resolve_slash_target=AsyncMock(return_value=(other, None)),
            fetch_user_profile_async=AsyncMock(return_value={
                "balance": 0, "exp": 0, "level": 1, "role": "criminal",
                "balance_rank": 1, "level_rank": 1, "total_games": 0, "wins": 0,
                "win_rate": 0.0, "total_profit": 0, "wanted_stars": 0,
                "in_prison": 0, "good_citizen_active": 0, "bail_debt": 0,
            }),
            calc_level_from_exp=lambda exp: (1, 0, 100),
            build_exp_progress_bar=lambda cur, need: "bar",
        )
        social.register_social_commands(self.bot, self.ctx)
        inter = interaction(uid=2)
        await self.bot.tree.get_command("profile").callback(inter, member=other)
        self.ctx["ensure_user_exists_async"].assert_awaited_once_with(99, 0)
        emb = inter.followup.send.call_args.kwargs["embed"]
        wanted_fields = [f for f in emb.fields if f.name == "通緝"]
        self.assertEqual(len(wanted_fields), 1)
        self.assertTrue(wanted_fields[0].value.strip())

    async def test_compare_and_duel_do_not_mint_50k_for_other_users(self):
        user_a = SimpleNamespace(id=2, mention="<@2>")
        user_b = SimpleNamespace(id=99, mention="<@99>", bot=False)
        self.ctx.update(
            resolve_slash_target=AsyncMock(side_effect=[(user_a, None), (user_b, None)]),
            fetch_compare_async=AsyncMock(return_value={
                "a": {"balance": 50000, "level": 1, "role": "civilian", "win_rate": 0.0},
                "b": {"balance": 0, "level": 1, "role": "civilian", "win_rate": 0.0},
            }),
        )
        social.register_social_commands(self.bot, self.ctx)
        await self.bot.tree.get_command("compare").callback(interaction(uid=2))
        self.assertEqual(
            [c.args for c in self.ctx["ensure_user_exists_async"].await_args_list],
            [(2, 50000), (99, 0)],
        )

        self.ctx["ensure_user_exists_async"].reset_mock()
        self.ctx["try_deduct_balance_async"] = AsyncMock(return_value=False)
        duel.register_duel_commands(self.bot, self.ctx)
        inter = interaction(uid=2)
        inter.guild = SimpleNamespace(id=1)
        await self.bot.tree.get_command("duel").callback(inter, user_b, 100)
        self.assertEqual(
            [c.args for c in self.ctx["ensure_user_exists_async"].await_args_list],
            [(2, 50000), (99, 0)],
        )

    def test_refresh_hourly_bank_locks_user_row(self):
        conn = Mock()
        cur = Mock()
        cur.fetchone.return_value = None
        conn.cursor.return_value = cur
        economy_repo.refresh_hourly_bank(lambda: conn, lambda: datetime.datetime(2026, 12, 10, 12), 100, 1)
        sql = cur.execute.call_args.args[0]
        self.assertIn("FOR UPDATE", sql)

    def test_rob_enforces_preconditions_under_write_lock(self):
        conn = SqliteConnection()
        self.addCleanup(conn.db.close)
        conn.db.create_function("LEAST", -1, min)
        now = datetime.datetime(2026, 12, 10, 12, 0, 0)
        conn.db.executescript("""
            ALTER TABLE users ADD COLUMN in_prison INTEGER DEFAULT 0;
            ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'criminal';
            ALTER TABLE users ADD COLUMN last_rob TIMESTAMP;
            ALTER TABLE users ADD COLUMN last_robbed TIMESTAMP;
            ALTER TABLE users ADD COLUMN last_five_robs TEXT;
            ALTER TABLE users ADD COLUMN wanted_stars INTEGER DEFAULT 0;
            ALTER TABLE users ADD COLUMN wanted_hunted_count INTEGER DEFAULT 0;
            ALTER TABLE users ADD COLUMN good_citizen_cert_active INTEGER DEFAULT 0;
            INSERT INTO users (user_id, balance, role, last_robbed) VALUES
                ('1', 100000, 'criminal', NULL),
                ('2', 100000, 'civilian', '2026-12-10 11:55:00');
        """)
        conn.commit()
        res = rob_repo.apply_rob_success_db(
            lambda: conn, lock_user_rows, lambda: now, lambda x: x, log_transaction_in_tx,
            0.3, 100000, 100000, 50, 5, 1, 2, now, 60,
            enforce_guards=True, rob_cooldown_seconds=1800, victim_protect_seconds=3600, min_balance=50000,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "victim_protected")
        self.assertEqual(conn.db.execute("SELECT balance FROM users WHERE user_id='2'").fetchone()[0], 100000)

        # Good citizen cert also blocks fail branch under lock
        conn.db.execute("UPDATE users SET last_robbed=NULL, good_citizen_cert_active=1 WHERE user_id='2'")
        conn.commit()
        fail_res = rob_repo.apply_rob_fail_db(
            lambda: conn, lock_user_rows, 100000, 1, 2, now, log_transaction_in_tx,
            user_role_value_func=lambda x: x, enforce_guards=True,
            rob_cooldown_seconds=1800, victim_protect_seconds=3600, min_balance=50000,
        )
        self.assertFalse(fail_res["ok"])
        self.assertEqual(fail_res["reason"], "target_good_cert")

    async def test_rob_fail_not_deducted_message_is_accurate(self):
        victim = Mock(spec=discord.Member)
        victim.id = 3
        victim.display_name = "Victim"
        victim.mention = "<@3>"
        victim.bot = False
        self.ctx.update(
            FEATURE_TOGGLES={"rob": True},
            ROB_COOLDOWN_SECONDS=1800, ROB_VICTIM_PROTECT_SECONDS=3600,
            ROB_BASE_SUCCESS_RATE=0.5, COP_HUNT_FEE=300000,
            COP_HUNT_CAPTURE_BASE_PCT=35, COP_HUNT_CAPTURE_PER_STAR_PCT=5,
            BAIL_COST=100000, WANTED_BUYOUT_COST=300000,
            GOOD_CITIZEN_CERT_COST=50_000_000, GOOD_CITIZEN_DESTROY_COST=500_000_000,
            now_tw_naive=lambda: datetime.datetime(2026, 12, 10, 12),
            resolve_slash_target=AsyncMock(return_value=(victim, None)),
            load_rob_context_async=AsyncMock(return_value={
                "in_prison": 0, "robber_role": "criminal", "robber_balance": 100000,
                "last_rob": None, "robber_level": 1, "target_balance": 100000,
                "target_level": 1, "target_last_robbed": None, "target_good_cert": 0,
            }),
            apply_rob_fail_db_async=AsyncMock(return_value={"ok": True, "fail_penalty": 20000, "deducted": False}),
        )
        wanted.register_wanted_commands(self.bot, self.ctx)
        inter = interaction(uid=2)
        inter.user.display_name = "Robber"
        with patch("bot_modules.commands.wanted.random.random", return_value=0.99):
            await self.bot.tree.get_command("rob").callback(inter, victim)
        msg = inter.followup.send.call_args.args[0]
        self.assertIn("餘額不足未扣款", msg)

    async def test_redpacket_claim_settles_session_and_timeout_does_not_overwrite(self):
        conn = SqliteConnection()
        self.addCleanup(conn.db.close)
        conn.db.executescript("""
            CREATE TABLE bot_game_sessions (session_id TEXT PRIMARY KEY, kind TEXT, owner_id TEXT,
                phase TEXT, escrow TEXT, payload TEXT, settlement TEXT, expires_at INTEGER);
            CREATE TABLE bot_game_events (session_id TEXT, event_id TEXT, PRIMARY KEY(session_id,event_id));
            CREATE TABLE bot_settings (setting_key TEXT PRIMARY KEY, value_json TEXT);
            INSERT INTO users (user_id,balance) VALUES ('1',1000),('2',1000);
        """)
        conn.fetchall = lambda: conn.cur.fetchall()
        with patch.object(state_repo, "db_cursor", lambda **kw: db_cursor(connect=lambda: conn, **kw)):
            store = state_repo.GameStore()
            self.assertTrue(store.debit("rp:1", "redpacket", 1, 100, "open", {"creator_id": 1, "count": 1, "claims": {}}))
            amt, _ = store.claim("rp:1", 2)
            self.assertEqual(amt, 100)
            phase = conn.db.execute("SELECT phase FROM bot_game_sessions WHERE session_id='rp:1'").fetchone()[0]
            self.assertEqual(phase, "settled")

        # View timeout after full claim must not overwrite completion message
        economy.register_economy_commands(self.bot, self.ctx)
        view = nested_class(self.bot, "redpacket", "RedPacketView")(1, 100, 1)
        self.addCleanup(view.stop)
        view.message = SimpleNamespace(edit=AsyncMock())
        claim_inter = interaction(uid=2)
        await view.children[0].callback(claim_inter)
        self.assertTrue(view.closed)
        self.assertTrue(view.is_finished())
        await view.on_timeout()
        view.message.edit.assert_not_awaited()

        # Timeout with store=None must refund remaining balance to creator
        self.ctx["credit_balance_with_log_async"].reset_mock()
        view2 = nested_class(self.bot, "redpacket", "RedPacketView")(1, 250, 2)
        self.addCleanup(view2.stop)
        view2.message = SimpleNamespace(edit=AsyncMock())
        await view2.on_timeout()
        self.ctx["credit_balance_with_log_async"].assert_awaited_once_with(1, 250, f"紅包 #{view2.packet_id} 逾時退回未領金額")

    def test_reset_blocks_unsettled_lottery_and_marks_startup_granted(self):
        conn = SqliteConnection()
        self.addCleanup(conn.db.close)
        conn.db.executescript("""
            ALTER TABLE users ADD COLUMN rescue_count INTEGER DEFAULT 0;
            CREATE TABLE bot_settings (setting_key TEXT PRIMARY KEY, value_json TEXT);
            INSERT INTO bot_settings VALUES ('casino_open', 'false');
            INSERT INTO users (user_id, balance, startup_granted) VALUES ('1', 1000, 0);
            CREATE TABLE bot_game_sessions (session_id TEXT PRIMARY KEY, phase TEXT);
            CREATE TABLE bot_admin_operations (request_id TEXT PRIMARY KEY, actor_id TEXT, action TEXT, result_json TEXT);
            CREATE TABLE bot_admin_snapshots (request_id TEXT, user_id TEXT, snapshot_json TEXT, PRIMARY KEY(request_id,user_id));
            INSERT INTO lottery_rounds (week_key, pool_amount, ticket_count) VALUES ('2026-12-10', 50000, 1);
        """)
        conn.fetchall = lambda: conn.cur.fetchall()
        with patch.object(maintenance, "db_cursor", lambda **kw: db_cursor(connect=lambda: conn, **kw)):
            with self.assertRaises(ValueError):
                maintenance.reset_balances("op1", 9, 50000, True)
            conn.db.execute("UPDATE lottery_rounds SET drawn_at='2026-12-10 23:59:59'")
            conn.commit()
            maintenance.reset_balances("op1", 9, 50000, True)
        self.assertEqual(
            conn.db.execute("SELECT balance, startup_granted FROM users WHERE user_id='1'").fetchone(),
            (50000, 1),
        )
        # Subsequent ensure_user_exists(1, 50000) must NOT double-grant another 50,000
        with patch.object(user_repo, "db_cursor", lambda **kw: db_cursor(connect=lambda: conn, **kw)):
            user_repo.ensure_user_exists(1, 50000)
        self.assertEqual(conn.db.execute("SELECT balance FROM users WHERE user_id='1'").fetchone()[0], 50000)

    def test_admin_revert_blocks_royale_entry_stake(self):
        self.assertTrue(admin_commands.is_game_stake("俄羅斯輪盤淘汰賽入場"))
        self.assertIsNotNone(admin_commands.reversal_block_reason(Mock(), -5000, "俄羅斯輪盤淘汰賽入場", force=False))

    async def test_private_admin_commands_defer_ephemeral_and_wanted_buyout_announces_publicly(self):
        self.ctx.update(ALLOWED_HOST_IDS={2}, get_db_connection=lambda: SqliteConnection())
        admin_commands.register_admin_commands(self.bot, self.ctx)
        for cmd_name, kwargs in [
            ("ban", {}), ("unban", {}), ("admin_user_flags", {}),
            ("admin_unjail", {}), ("admin_revert_tx", {"tx_id": 1}), ("admin_logs", {}),
        ]:
            inter = interaction(uid=999)  # non-host hits fast return right after defer
            await self.bot.tree.get_command(cmd_name).callback(inter, **kwargs)
            self.assertTrue(inter.response.defer.call_args.kwargs.get("ephemeral"), f"{cmd_name} must defer ephemerally")

        # /wanted_buyout posts public embed to channel and ephemeral confirmation to caller
        self.ctx.update(
            COP_HUNT_FEE=300000, COP_HUNT_CAPTURE_BASE_PCT=35, COP_HUNT_CAPTURE_PER_STAR_PCT=5,
            BAIL_COST=100000, WANTED_BUYOUT_COST=300000,
            GOOD_CITIZEN_CERT_COST=50_000_000, GOOD_CITIZEN_DESTROY_COST=500_000_000,
            ROB_COOLDOWN_SECONDS=1800, ROB_VICTIM_PROTECT_SECONDS=3600, ROB_BASE_SUCCESS_RATE=0.5,
            now_tw_naive=lambda: datetime.datetime(2026, 12, 10, 12),
            wanted_buyout_sync_async=AsyncMock(return_value={"ok": True, "new_balance": 700000, "stars_was": 3}),
        )
        wanted.register_wanted_commands(self.bot, self.ctx)
        inter = interaction(uid=2)
        inter.user.mention = "<@2>"
        inter.guild = SimpleNamespace(id=1)
        inter.channel = SimpleNamespace(send=AsyncMock())
        await self.bot.tree.get_command("wanted_buyout").callback(inter)
        inter.channel.send.assert_awaited_once()
        self.assertIn("頻道公告", inter.channel.send.call_args.kwargs["embed"].title)
        self.assertTrue(inter.followup.send.call_args.kwargs.get("ephemeral"))

    def test_xiaomi_slur_and_simplified_tags_caught_after_s2tw(self):
        converted = ai_chat.to_traditional("台巴子")
        self.assertTrue(ai_memory.SLURS.search(converted))
        self.assertEqual(ai_memory.user_note_problem(converted), "inappropriate")

        resp = SimpleNamespace(
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text="系统资料显示这不是主人。\n\n好啊，记住啦。\n【记住】在玩原神")],
        )
        text, notes = ai_chat.reply_and_notes(resp)
        self.assertEqual(notes, ["在玩原神"])
        self.assertNotIn("【記住】", text)
        self.assertNotIn("在玩原神", text)
        self.assertNotIn("系統資料", text)
        self.assertIn("好啊", text)


if __name__ == "__main__":
    unittest.main()
