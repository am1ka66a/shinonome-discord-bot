"""Today's AI chat count and 小咪's red packet winners survive a deploy."""
import contextlib
import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bot_modules.xiaomi import chat as ai_chat
from bot_modules.xiaomi import daily_state
from bot_modules.xiaomi import wallet as xiaomi_wallet
from test_ai_chat import fake_message, make_chat
from test_regressions import SqliteConnection

DAY, NEXT_DAY = "2026-11-30", "2026-12-01"
OWNER, XIAOMI, PLAYER = 1, 2, 3


def use_sqlite(test: unittest.TestCase) -> SqliteConnection:
    conn = SqliteConnection()
    conn.db.execute("CREATE TABLE bot_settings (setting_key TEXT PRIMARY KEY, value_json TEXT NOT NULL)")
    test.addCleanup(conn.db.close)

    @contextlib.contextmanager
    def cursor(commit=False):
        yield conn

    patcher = patch.object(daily_state, "db_cursor", cursor)
    patcher.start()
    test.addCleanup(patcher.stop)
    return conn


class StoreTests(unittest.TestCase):
    def setUp(self):
        use_sqlite(self)

    def test_ai_count_keeps_the_larger_value_and_resets_on_a_new_day(self):
        self.assertEqual(daily_state.load_ai_used_sync(DAY), 0)
        daily_state.save_ai_used_sync(DAY, 5)
        daily_state.save_ai_used_sync(DAY, 3)  # a late, older write cannot lower it
        self.assertEqual(daily_state.load_ai_used_sync(DAY), 5)
        self.assertEqual(daily_state.load_ai_used_sync(NEXT_DAY), 0)
        daily_state.save_ai_used_sync(NEXT_DAY, 1)
        self.assertEqual(daily_state.load_ai_used_sync(NEXT_DAY), 1)

    def test_winners_add_up_within_a_day_only(self):
        daily_state.add_redpacket_winner_sync(DAY, 10)
        daily_state.add_redpacket_winner_sync(DAY, 20)
        daily_state.add_redpacket_winner_sync(DAY, 10)
        self.assertEqual(daily_state.load_redpacket_winners_sync(DAY), {10, 20})
        self.assertEqual(daily_state.load_redpacket_winners_sync(NEXT_DAY), set())
        daily_state.add_redpacket_winner_sync(NEXT_DAY, 30)
        self.assertEqual(daily_state.load_redpacket_winners_sync(NEXT_DAY), {30})


class LimiterTests(unittest.TestCase):
    def test_restore_carries_todays_count_only(self):
        limiter = ai_chat.ChatLimiter(10, 0, today=lambda: DAY)
        limiter.restore(DAY, 7)
        self.assertEqual(limiter.used_today, 7)
        limiter.restore(DAY, 2)
        self.assertEqual(limiter.used_today, 7)
        limiter.restore("2026-11-29", 9)
        self.assertEqual(limiter.used_today, 7)
        limiter.restore(DAY, 10)
        self.assertEqual(limiter.try_acquire(1), "daily")


class ChatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_sqlite(self)

    async def test_each_reply_is_saved_and_a_new_process_carries_on(self):
        chat, _ = make_chat()
        chat.daily_store = daily_state
        await chat.handle(fake_message("@小咪 嗨", author_id=PLAYER), None)
        await chat.handle(fake_message("@小咪 嗨", author_id=PLAYER + 1), None)
        day = chat.limiter.day
        self.assertEqual(daily_state.load_ai_used_sync(day), 2)
        restarted, _ = make_chat()
        restarted.daily_store = daily_state
        await restarted.restore_daily()
        self.assertEqual(restarted.limiter.used_today, 2)

    async def test_storage_failure_never_blocks_a_reply(self):
        chat, client = make_chat()
        chat.daily_store = SimpleNamespace(save_ai_used_sync=lambda *a: 1 / 0, load_ai_used_sync=lambda *a: 1 / 0)
        await chat.restore_daily()
        msg = fake_message("@小咪 嗨", author_id=PLAYER)
        await chat.handle(msg, None)
        client.messages.create.assert_awaited_once()
        msg.reply.assert_awaited()


class WalletTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        use_sqlite(self)

    def wallet(self):
        bot = SimpleNamespace(user=SimpleNamespace(id=XIAOMI))
        wallet = xiaomi_wallet.XiaomiWallet(bot, owner_id=OWNER, logger=logging.getLogger("test"))
        wallet.daily_store = daily_state
        wallet.random = lambda: 0.0  # always a hit
        wallet.give = AsyncMock(return_value=True)
        return wallet

    async def test_a_winner_still_cannot_win_again_after_a_restart(self):
        wallet = self.wallet()
        msg = fake_message("給我紅包", author_id=PLAYER)
        msg.channel = SimpleNamespace(id=9)
        await wallet.handle_redpacket_request(msg)
        wallet.give.assert_awaited_once()

        restarted = self.wallet()
        await restarted.restore_daily()
        self.assertIn(PLAYER, restarted.redpacket_won)
        again = fake_message("給我紅包", author_id=PLAYER)
        again.channel = SimpleNamespace(id=9)
        await restarted.handle_redpacket_request(again)
        restarted.give.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
