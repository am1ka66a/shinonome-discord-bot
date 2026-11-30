"""小咪's own wallet: top-ups from the owner, red packets and the 100M apology."""
import contextlib
import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from bot_modules.xiaomi import lines as xiaomi_lines, repo as xiaomi_repo
from bot_modules.xiaomi import wallet as xiaomi_wallet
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

    def test_top_up_takes_only_the_shortfall_from_the_owner(self):
        self.assertEqual(xiaomi_repo.top_up_sync(OWNER, XIAOMI, 300), 300)
        self.assertEqual((self.balance(OWNER), self.balance(XIAOMI)), (700, 300))
        self.assertEqual(xiaomi_repo.top_up_sync(OWNER, XIAOMI, 200), 0)  # she already holds enough
        self.conn.db.execute("UPDATE users SET balance=100 WHERE user_id='2'")  # she spent some
        self.assertEqual(xiaomi_repo.top_up_sync(OWNER, XIAOMI, 250), 150)
        self.assertEqual((self.balance(OWNER), self.balance(XIAOMI)), (550, 250))
        self.assertIsNone(xiaomi_repo.top_up_sync(OWNER, XIAOMI, 5000))  # owner short: nothing moves
        self.assertEqual((self.balance(OWNER), self.balance(XIAOMI)), (550, 250))
        self.assertEqual(xiaomi_repo.owner_net_sync(OWNER), -450)

    def test_winnings_stay_with_her(self):
        xiaomi_repo.top_up_sync(OWNER, XIAOMI, 300)
        self.conn.db.execute("UPDATE users SET balance=900 WHERE user_id='2'")  # she won 600
        self.assertEqual(xiaomi_repo.top_up_sync(OWNER, XIAOMI, 500), 0)
        self.assertEqual((self.balance(OWNER), self.balance(XIAOMI)), (700, 900))

    def log(self, uid, amount, reason):
        self.conn.db.execute("INSERT INTO casino_logs (user_id, amount, reason) VALUES (?,?,?)", (str(uid), amount, reason))

    def test_owner_transfers_count_toward_what_he_gave(self):
        xiaomi_repo.top_up_sync(OWNER, XIAOMI, 300)
        self.log(OWNER, -200, f"轉帳給 {XIAOMI}")
        self.log(OWNER, -50, f"轉帳給 {XIAOMI}（備註: 零用錢）")
        self.log(OWNER, -999, f"轉帳給 {XIAOMI}9")   # a different, longer id
        self.assertEqual(xiaomi_repo.owner_net_sync(OWNER, XIAOMI), -550)
        self.assertEqual(xiaomi_repo.owner_net_sync(OWNER), -300)

    def test_wallet_summary(self):
        xiaomi_repo.top_up_sync(OWNER, XIAOMI, 300)
        self.log(XIAOMI, 70, f"收到 {PLAYER} 的轉帳")
        self.log(XIAOMI, 30, f"收到 {PLAYER} 的轉帳（備註: 給你）")
        self.log(XIAOMI, 500, f"收到 {OWNER} 的轉帳")          # the owner's own gifts are counted separately
        xiaomi_repo.gift_sync(XIAOMI, PLAYER, 120)
        info = xiaomi_repo.summary_sync(OWNER, XIAOMI)
        self.assertEqual((info["gifts"], info["gift_count"]), (100, 2))
        self.assertEqual((info["redpackets"], info["redpacket_count"]), (120, 1))
        self.assertEqual((info["balance"], info["owner_given"]), (180, 300))

    def test_red_packet_comes_from_her_account_or_not_at_all(self):
        xiaomi_repo.top_up_sync(OWNER, XIAOMI, 400)
        self.assertTrue(xiaomi_repo.gift_sync(XIAOMI, PLAYER, 400))
        self.assertEqual((self.balance(XIAOMI), self.balance(PLAYER)), (0, 400))
        self.assertFalse(xiaomi_repo.gift_sync(XIAOMI, PLAYER, 1))


class WalletTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        bot = SimpleNamespace(user=SimpleNamespace(id=XIAOMI))
        self.wallet = xiaomi_wallet.XiaomiWallet(bot, owner_id=OWNER, logger=logging.getLogger("test"))
        self.wallet.say = AsyncMock()

    async def check(self, net, channel=9):
        with patch.object(xiaomi_repo, "owner_net_sync", return_value=net):
            await self.wallet.check_apology(channel)

    async def test_apologizes_once_per_new_100m_in_the_game_channel(self):
        with patch.object(xiaomi_repo, "owner_net_sync", return_value=-50_000_000):
            await self.wallet.prime()          # startup: remember where the total already is
        await self.check(-120_000_000)         # crossed 100M
        await self.check(-180_000_000)         # same level: quiet
        await self.check(-420_000_000)         # jumped two levels at once: one apology
        self.assertEqual(self.wallet.say.await_count, 2)
        self.assertEqual(self.wallet.say.await_args_list[0].args[:2], (9, "apology"))
        self.assertEqual(self.wallet.say.await_args.kwargs["amount"], "420,000,000")

    async def test_apology_ignores_owner_gifts_and_follows_a_lower_total(self):
        calls = []

        def net(owner_id, bot_id=None):
            calls.append(bot_id)
            return -50_000_000

        with patch.object(xiaomi_repo, "owner_net_sync", side_effect=net):
            await self.wallet.prime()
        self.assertEqual(calls, [None])            # gifts via /transfer are not counted
        self.wallet.notified_level = 8             # left over from the old count
        await self.check(-50_000_000)
        self.assertEqual(self.wallet.notified_level, 0)
        await self.check(-150_000_000)             # a real new 100M after that still apologizes
        self.wallet.say.assert_awaited_once()

    async def test_restart_does_not_repeat_old_apologies(self):
        with patch.object(xiaomi_repo, "owner_net_sync", return_value=-250_000_000):
            await self.wallet.prime()
        await self.check(-260_000_000)
        self.wallet.say.assert_not_awaited()

    async def test_top_up_reports_shortfall_and_checks_apology_only_when_money_moved(self):
        self.wallet.check_apology = AsyncMock()
        with patch.object(xiaomi_repo, "top_up_sync", return_value=0):
            self.assertTrue(await self.wallet.top_up(100, 9))
        self.wallet.check_apology.assert_not_awaited()
        with patch.object(xiaomi_repo, "top_up_sync", return_value=100):
            self.assertTrue(await self.wallet.top_up(100, 9))
        self.wallet.check_apology.assert_awaited_once_with(9)
        with patch.object(xiaomi_repo, "top_up_sync", return_value=None):
            self.assertFalse(await self.wallet.top_up(100, 9))

    def redpacket_message(self, uid=PLAYER):
        return SimpleNamespace(author=SimpleNamespace(id=uid), channel=SimpleNamespace(id=9), reply=AsyncMock())

    async def test_red_packet_odds_once_a_day(self):
        self.wallet.give = AsyncMock(return_value=True)
        self.wallet.random = lambda: 0.1          # under 20%: she gives
        first = self.redpacket_message()
        await self.wallet.handle_redpacket_request(first)
        receiver, amount, channel = self.wallet.give.await_args.args
        self.assertEqual((receiver, channel), (PLAYER, 9))
        self.assertTrue(50_000 <= amount <= 1_000_000)
        self.assertIn(f"{amount:,}", first.reply.await_args.args[0])
        again = self.redpacket_message()
        await self.wallet.handle_redpacket_request(again)  # second ask the same day
        self.assertEqual(self.wallet.give.await_count, 1)
        self.assertIn(again.reply.await_args.args[0], xiaomi_lines.LINES["redpacket_again"])

    async def test_red_packet_refusal_does_not_use_up_the_day_but_has_a_cooldown(self):
        now = [0.0]
        self.wallet.clock = lambda: now[0]
        self.wallet.give = AsyncMock(return_value=True)
        self.wallet.random = lambda: 0.5          # over 20%: she refuses
        refused = self.redpacket_message()
        await self.wallet.handle_redpacket_request(refused)
        self.assertIn(refused.reply.await_args.args[0], xiaomi_lines.LINES["redpacket_refuse"])
        self.wallet.random = lambda: 0.0
        now[0] = 30                               # still cooling down: only a reaction
        early = self.redpacket_message()
        early.add_reaction = AsyncMock()
        await self.wallet.handle_redpacket_request(early)
        early.add_reaction.assert_awaited_once_with("⏳")
        early.reply.assert_not_awaited()
        self.wallet.give.assert_not_awaited()
        now[0] = 61                               # after the cooldown the refusal did not count
        await self.wallet.handle_redpacket_request(self.redpacket_message())
        self.wallet.give.assert_awaited_once()

    async def test_failed_payout_does_not_use_up_the_day(self):
        now = [0.0]
        self.wallet.clock = lambda: now[0]
        self.wallet.random = lambda: 0.0
        self.wallet.give = AsyncMock(return_value=False)
        await self.wallet.handle_redpacket_request(self.redpacket_message())
        self.wallet.give = AsyncMock(return_value=True)
        now[0] = 100
        later = self.redpacket_message()
        await self.wallet.handle_redpacket_request(later)
        self.assertIn(later.reply.await_args.args[0][:2], [line[:2] for line in xiaomi_lines.LINES["redpacket_give"]])

    async def test_red_packet_when_short_and_when_owner_asks(self):
        self.wallet.clock = lambda: 0.0
        self.wallet.give = AsyncMock(return_value=False)
        self.wallet.random = lambda: 0.0
        short = self.redpacket_message()
        await self.wallet.handle_redpacket_request(short)
        self.assertIn(short.reply.await_args.args[0], xiaomi_lines.LINES["redpacket_broke"])
        owner = self.redpacket_message(OWNER)
        await self.wallet.handle_redpacket_request(owner)
        self.assertEqual(self.wallet.give.await_count, 2)     # the owner can ask too
        self.assertIn(owner.reply.await_args.args[0], xiaomi_lines.LINES["redpacket_broke_owner"])

    async def test_owner_wins_once_a_day_with_own_lines(self):
        self.wallet.clock = lambda: 0.0
        self.wallet.give = AsyncMock(return_value=True)
        self.wallet.random = lambda: 0.0
        first = self.redpacket_message(OWNER)
        await self.wallet.handle_redpacket_request(first)
        self.assertEqual(self.wallet.give.await_args.args[0], OWNER)
        self.assertIn("東雲幣", first.reply.await_args.args[0])
        again = self.redpacket_message(OWNER)
        await self.wallet.handle_redpacket_request(again)
        self.assertIn(again.reply.await_args.args[0], xiaomi_lines.LINES["redpacket_again_owner"])
        self.assertEqual(self.wallet.give.await_count, 1)

    async def test_give_tops_up_first_then_pays_from_her_account(self):
        self.wallet.top_up = AsyncMock(return_value=True)
        with patch.object(xiaomi_repo, "gift_sync", return_value=True) as gift:
            self.assertTrue(await self.wallet.give(PLAYER, 500, 9))
        self.wallet.top_up.assert_awaited_once_with(500, 9)
        gift.assert_called_once_with(XIAOMI, PLAYER, 500)
        self.wallet.top_up = AsyncMock(return_value=False)
        self.assertFalse(await self.wallet.give(PLAYER, 500, 9))

    def test_red_packet_request_wording(self):
        ask = xiaomi_wallet.is_redpacket_request
        for text in ("小咪給我紅包", "紅包發一個來", "發個紅包", "給我一個大紅包", "我要紅包", "求紅包",
                     "討個紅包", "紅包拿來", "紅包呢", "紅包快給我", "可以給我紅包嗎", "來個紅包吧",
                     "小咪發紅包給我"):
            self.assertTrue(ask(text), text)
        for text in ("昨天那個紅包好好笑", "紅包要怎麼玩", "紅包是什麼", "發紅包的規則", "紅包機率多少",
                     "我昨天發紅包給阿明", "我發了紅包", "你發紅包給阿明好不好", "紅包好難搶",
                     "我要去搶阿明的紅包了", "小咪你今天發了幾個紅包"):
            self.assertFalse(ask(text), text)

    def test_preset_lines_fill_in_and_win_lines_ping_the_loser(self):
        fields = {"loser": "<@3>", "owner": "<@1>", "giver": "<@4>", "amount": "100,000,000"}
        for kind, lines in xiaomi_lines.LINES.items():
            for line in lines:
                text = line.format(**fields)
                self.assertNotIn("{", text, kind)
                self.assertLessEqual(sum(text.count(w) for w in ("雜魚", "呆貨", "呆子")), 1, text)
                self.assertNotIn("呆瓜", text)
        self.assertTrue(all(line.startswith("{loser}") for line in xiaomi_lines.LINES["win"]))
        self.assertTrue(all("呆" not in line and "雜魚" not in line
                            for line in xiaomi_lines.LINES["win_owner"] + xiaomi_lines.LINES["lose_owner"]))

    def test_loss_level(self):
        self.assertEqual([xiaomi_wallet.loss_level(x) for x in (-5, 0, 99_999_999, 100_000_000, 350_000_000)],
                         [0, 0, 0, 1, 3])


if __name__ == "__main__":
    unittest.main()
