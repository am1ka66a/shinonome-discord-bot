"""小咪 plays with the owner's money: top-ups, sweeps, red packets and the 100M apology."""
import contextlib
import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from bot_modules import xiaomi_repo
from bot_modules.runtime import xiaomi_wallet
from test_regressions import SqliteConnection

OWNER, XIAOMI, PLAYER = 1, 2, 3


class WalletRepoTests(unittest.TestCase):
    def setUp(self):
        self.conn = SqliteConnection()
        self.conn.db.execute("INSERT INTO users (user_id,balance) VALUES ('1',1000)")
        self.addCleanup(self.conn.db.close)

        @contextlib.contextmanager
        def cursor(commit=False):
            yield self.conn

        patcher = patch.object(xiaomi_repo, "db_cursor", cursor)
        patcher.start()
        self.addCleanup(patcher.stop)

    def balance(self, uid):
        row = self.conn.db.execute("SELECT balance FROM users WHERE user_id=?", (str(uid),)).fetchone()
        return row[0] if row else None

    def test_top_up_moves_only_the_shortfall_from_the_owner(self):
        self.assertTrue(xiaomi_repo.top_up_sync(OWNER, XIAOMI, 300))
        self.assertEqual((self.balance(OWNER), self.balance(XIAOMI)), (700, 300))
        self.assertTrue(xiaomi_repo.top_up_sync(OWNER, XIAOMI, 200))  # already holds enough
        self.assertEqual((self.balance(OWNER), self.balance(XIAOMI)), (700, 300))
        self.assertFalse(xiaomi_repo.top_up_sync(OWNER, XIAOMI, 5000))  # owner short: nothing moves
        self.assertEqual((self.balance(OWNER), self.balance(XIAOMI)), (700, 300))

    def test_sweep_returns_winnings_and_net_tracks_the_result(self):
        xiaomi_repo.top_up_sync(OWNER, XIAOMI, 300)
        self.assertEqual(xiaomi_repo.owner_net_sync(OWNER, XIAOMI), 0)  # money held by her is still his
        self.conn.db.execute("UPDATE users SET balance=500 WHERE user_id='2'")  # she won 200
        self.assertEqual(xiaomi_repo.sweep_sync(OWNER, XIAOMI), 500)
        self.assertEqual((self.balance(OWNER), self.balance(XIAOMI)), (1200, 0))
        self.assertEqual(xiaomi_repo.owner_net_sync(OWNER, XIAOMI), 200)
        self.assertEqual(xiaomi_repo.sweep_sync(OWNER, XIAOMI), 0)

    def test_red_packet_is_paid_by_the_owner_or_not_at_all(self):
        self.assertTrue(xiaomi_repo.pay_from_owner_sync(OWNER, PLAYER, 400, "小咪紅包"))
        self.assertEqual((self.balance(OWNER), self.balance(PLAYER)), (600, 400))
        self.assertFalse(xiaomi_repo.pay_from_owner_sync(OWNER, PLAYER, 9999, "小咪紅包"))
        self.assertEqual(xiaomi_repo.owner_net_sync(OWNER, XIAOMI), -400)


class ApologyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        bot = SimpleNamespace(user=SimpleNamespace(id=XIAOMI))
        self.wallet = xiaomi_wallet.XiaomiWallet(bot, owner_id=OWNER, logger=logging.getLogger("test"))
        self.wallet.say = AsyncMock()

    async def check(self, net, channel=9):
        with patch.object(xiaomi_repo, "owner_net_sync", return_value=net):
            await self.wallet.check_apology(channel)

    async def test_apologizes_once_per_new_100m_in_the_game_channel(self):
        await self.check(-50_000_000)          # first check only sets the baseline
        await self.check(-120_000_000)         # crossed 100M
        await self.check(-180_000_000)         # same level: quiet
        await self.check(-420_000_000)         # jumped two levels at once: one apology
        self.assertEqual(self.wallet.say.await_count, 2)
        self.assertEqual(self.wallet.say.await_args_list[0].args[:2], (9, "apology"))
        self.assertEqual(self.wallet.say.await_args.kwargs["amount"], "420,000,000")

    async def test_restart_does_not_repeat_old_apologies(self):
        await self.check(-250_000_000)
        await self.check(-260_000_000)
        self.wallet.say.assert_not_awaited()

    async def test_busy_wallet_does_not_sweep(self):
        self.wallet.add_busy_check(lambda uid: True)
        with patch.object(xiaomi_repo, "sweep_sync") as sweep, patch.object(xiaomi_repo, "owner_net_sync", return_value=0):
            self.assertEqual(await self.wallet.sweep_if_idle(5), 0)
        sweep.assert_not_called()

    def test_preset_lines_fill_in_and_win_lines_ping_the_loser(self):
        from bot_modules import xiaomi_lines
        fields = {"loser": "<@3>", "owner": "<@1>", "amount": "100,000,000"}
        for kind, lines in xiaomi_lines.LINES.items():
            for line in lines:
                text = line.format(**fields)
                self.assertNotIn("{", text, kind)
                self.assertLessEqual(sum(text.count(w) for w in ("呆瓜", "呆貨", "呆子")), 1, text)
        self.assertTrue(all(line.startswith("{loser}") for line in xiaomi_lines.LINES["win"]))
        self.assertTrue(all("呆" not in line for line in xiaomi_lines.LINES["win_owner"] + xiaomi_lines.LINES["lose_owner"]))

    def redpacket_message(self, uid=PLAYER):
        return SimpleNamespace(author=SimpleNamespace(id=uid), channel=SimpleNamespace(id=9), reply=AsyncMock())

    async def test_red_packet_odds_once_a_day_and_owner_pays(self):
        self.wallet.pay_from_owner = AsyncMock(return_value=True)
        self.wallet.random = lambda: 0.1          # under 20%: she gives
        first = self.redpacket_message()
        await self.wallet.handle_redpacket_request(first)
        receiver, amount, reason, channel = self.wallet.pay_from_owner.await_args.args
        self.assertEqual((receiver, reason, channel), (PLAYER, "小咪紅包", 9))
        self.assertTrue(50_000 <= amount <= 1_000_000)
        self.assertIn(f"{amount:,}", first.reply.await_args.args[0])
        again = self.redpacket_message()
        await self.wallet.handle_redpacket_request(again)  # second ask the same day
        self.assertEqual(self.wallet.pay_from_owner.await_count, 1)
        self.assertIn(again.reply.await_args.args[0], xiaomi_wallet.xiaomi_lines.LINES["redpacket_again"])

    async def test_red_packet_refusal_counts_as_todays_ask(self):
        self.wallet.pay_from_owner = AsyncMock(return_value=True)
        self.wallet.random = lambda: 0.5          # over 20%: she refuses
        await self.wallet.handle_redpacket_request(self.redpacket_message())
        self.wallet.random = lambda: 0.0
        await self.wallet.handle_redpacket_request(self.redpacket_message())
        self.wallet.pay_from_owner.assert_not_awaited()

    async def test_red_packet_owner_short_and_owner_asking(self):
        self.wallet.pay_from_owner = AsyncMock(return_value=False)
        self.wallet.random = lambda: 0.0
        short = self.redpacket_message()
        await self.wallet.handle_redpacket_request(short)
        self.assertIn(short.reply.await_args.args[0], xiaomi_wallet.xiaomi_lines.LINES["redpacket_broke"])
        owner = self.redpacket_message(OWNER)
        await self.wallet.handle_redpacket_request(owner)
        self.assertEqual(self.wallet.pay_from_owner.await_count, 1)

    def test_red_packet_request_wording(self):
        ask = xiaomi_wallet.is_redpacket_request
        self.assertTrue(ask("小咪給我紅包"))
        self.assertTrue(ask("紅包發一個來"))
        self.assertFalse(ask("昨天那個紅包好好笑"))

    def test_loss_level(self):
        self.assertEqual([xiaomi_wallet.loss_level(x) for x in (-5, 0, 99_999_999, 100_000_000, 350_000_000)],
                         [0, 0, 0, 1, 3])


if __name__ == "__main__":
    unittest.main()
