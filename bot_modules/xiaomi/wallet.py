"""小咪's own wallet, topped up from the owner when she is short; also talks for her.

* Her winnings stay in her account.
* ``top_up`` moves only the shortfall from the owner before she bets or gives.
* After each top-up the owner's total spend on her is checked; each time it passes
  another 100,000,000 she apologizes to the owner in that game's channel (once
  per event, even if it jumps two levels).
"""
import asyncio
import contextlib
import datetime
import random
import re
import time
import typing

from bot_modules.xiaomi import lines as xiaomi_lines, repo as xiaomi_repo

APOLOGY_STEP = 100_000_000
REDPACKET_CHANCE = 0.20
REDPACKET_MIN = 50_000
REDPACKET_MAX = 1_000_000
# Seconds between one member's asks, so a refusal (which costs nothing) cannot be spammed.
REDPACKET_COOLDOWN = 60
_TW = datetime.timezone(datetime.timedelta(hours=8))
# Phrasings that ask 小咪 for a red packet: "給我紅包", "發個紅包", "要紅包", "紅包拿來", "紅包呢"...
REDPACKET_ASK = re.compile(
    r"(給|發|包|賞|送|來)(我|個|一個|一下|點|些)*(大)?紅包"
    r"|(要|討|求|想要|想拿)(個|一個|點)?(大)?紅包"
    r"|紅包(快)?(給我|發我|發一?個|來|拿來|呢|勒|咧|在哪)"
)
# Questions about red packets ("紅包要怎麼發"), polite declines/negations ("不要給我紅包",
# "謝謝你上次給的紅包"), and talk of giving one to someone else go to AI chat instead.
REDPACKET_NOT_ASK = re.compile(
    r"怎麼|怎樣|如何|什麼|甚麼|為什麼|為何|規則|玩法|機率|能不能發|可以發嗎"
    r"|不要|別[再給發送包要討求]|不用|不必|不想|謝謝|感謝|多謝|上次|昨天|前天|已經(拿|領|收)過"
    r"|紅包給(?!我)[^\s，。！？,.!?]"
    r"|(?<![給叫跟找向])我.{0,4}(發|包|送)了?.{0,2}紅包"
)


def is_redpacket_request(text: str) -> bool:
    if not text:
        return False
    from bot_modules.xiaomi.chat import to_traditional
    normalized = to_traditional(text)
    return bool(REDPACKET_ASK.search(normalized)) and not REDPACKET_NOT_ASK.search(normalized)


def _tw_day() -> str:
    return datetime.datetime.now(_TW).date().isoformat()


def loss_level(loss: int, step: int = APOLOGY_STEP) -> int:
    return max(0, int(loss)) // step


class XiaomiWallet:
    def __init__(self, bot, *, owner_id: int, logger):
        self.bot = bot
        self.owner_id = int(owner_id)
        self.logger = logger
        self.notified_level: typing.Optional[int] = None
        # Who already got a red packet today (also saved through daily_store, so a deploy
        # does not let them win again), and when each member last asked (memory only).
        self.redpacket_day = _tw_day()
        self.redpacket_won: typing.Set[int] = set()
        self.redpacket_last_ask: typing.Dict[int, float] = {}
        # bot_modules.xiaomi.daily_state, or None to keep today's winners in memory only.
        self.daily_store = None
        self.random = random.random
        self.clock = time.monotonic
        self._wallet_lock = asyncio.Lock()
        self._lock_owner_task: typing.Optional[asyncio.Task] = None

    @property
    def bot_id(self) -> typing.Optional[int]:
        user = getattr(self.bot, "user", None)
        return getattr(user, "id", None)

    def is_xiaomi(self, uid) -> bool:
        return self.bot_id is not None and uid is not None and int(uid) == int(self.bot_id)

    @contextlib.asynccontextmanager
    async def _acquire_wallet_lock(self):
        current = asyncio.current_task()
        if current is not None and self._lock_owner_task is current:
            yield
            return
        async with self._wallet_lock:
            self._lock_owner_task = current
            try:
                yield
            finally:
                self._lock_owner_task = None

    async def top_up(self, need: int, channel_id: typing.Optional[int] = None) -> bool:
        """Make sure 小咪 holds ``need``, taking only the shortfall from the owner; False if he can't cover it."""
        async with self._acquire_wallet_lock():
            try:
                moved = await asyncio.to_thread(xiaomi_repo.top_up_sync, self.owner_id, self.bot_id, int(need))
            except Exception:
                self.logger.exception("小咪向主人調度資金失敗 need=%s", need)
                return False
            if moved is None:
                return False
            if moved:
                self.logger.info("小咪錢不夠，從主人帳戶補了 %s", moved)
                ai = getattr(self.bot, "ai_chat", None)
                if ai is not None and hasattr(ai, "invalidate_owner_given_cache"):
                    ai.invalidate_owner_given_cache()
                await self.check_apology(channel_id)
            return True

    async def handle_redpacket_request(self, message) -> None:
        """20% of asks get 50,000 to 1,000,000 from 小咪's account, at most once a day per member.

        The owner plays by the same rules, with lines of their own.

        A refusal or a failed payout does not use up the day; asks are spaced by a short cooldown.
        """
        uid = int(message.author.id)
        channel_id = message.channel.id
        day = _tw_day()
        if day != self.redpacket_day:
            self.redpacket_day, self.redpacket_won = day, set()
            self.redpacket_last_ask.clear()
        owner = uid == self.owner_id
        if uid in self.redpacket_won:
            kind, fields = "redpacket_again", {}
        else:
            now = self.clock()
            last = self.redpacket_last_ask.get(uid)
            if last is not None and now - last < REDPACKET_COOLDOWN:
                try:
                    await message.add_reaction("⏳")
                except Exception:
                    pass
                return
            self.redpacket_last_ask[uid] = now
            if self.random() >= REDPACKET_CHANCE:
                kind, fields = "redpacket_refuse", {}
            else:
                amount = random.randint(REDPACKET_MIN, REDPACKET_MAX)
                if await self.give(uid, amount, channel_id):
                    self.redpacket_won.add(uid)
                    await self._save_winner(day, uid)
                    kind, fields = "redpacket_give", {"amount": f"{amount:,}"}
                else:
                    kind, fields = "redpacket_broke", {}
        if owner:
            kind += "_owner"
        try:
            await message.reply(xiaomi_lines.pick(kind, **fields), mention_author=True)
        except Exception:
            self.logger.exception("小咪回覆紅包請求失敗 user=%s", uid)

    async def give(self, receiver_id: int, amount: int, channel_id: typing.Optional[int] = None) -> bool:
        async with self._acquire_wallet_lock():
            if not await self.top_up(amount, channel_id):
                return False
            try:
                paid = await asyncio.to_thread(xiaomi_repo.gift_sync, self.bot_id, receiver_id, amount)
            except Exception:
                self.logger.exception("小咪發紅包失敗 receiver=%s amount=%s", receiver_id, amount)
                return False
            if paid:
                self.logger.info("小咪發紅包給 %s：%s", receiver_id, amount)
            return paid

    async def _spent(self) -> typing.Optional[int]:
        """What 小咪 has used up of the owner's money: top-ups only, not coins he chose to give her."""
        try:
            net = await asyncio.to_thread(xiaomi_repo.owner_net_sync, self.owner_id)
        except Exception:
            self.logger.exception("查詢小咪用掉主人多少錢失敗")
            return None
        return max(0, -net)

    async def _save_winner(self, day: str, uid: int) -> None:
        if self.daily_store is None:
            return
        try:
            await asyncio.to_thread(self.daily_store.add_redpacket_winner_sync, day, uid)
        except Exception:
            self.logger.exception("小咪紅包得主存檔失敗 user=%s（這次重啟前仍有效）", uid)

    async def restore_daily(self) -> bool:
        """After a restart, bring back who already got a red packet today."""
        if self.daily_store is None:
            return True
        day = _tw_day()
        try:
            won = await asyncio.to_thread(self.daily_store.load_redpacket_winners_sync, day)
        except Exception:
            self.logger.exception("讀取今天的小咪紅包得主失敗")
            return False
        if day != self.redpacket_day:
            self.redpacket_day, self.redpacket_won = day, set()
            self.redpacket_last_ask.clear()
        self.redpacket_won |= won
        return True

    async def prime(self) -> bool:
        """Remember how far her spending already is, so only new 100M steps get an apology."""
        if self.notified_level is not None:
            return True
        spent = await self._spent()
        if spent is None:
            return False
        self.notified_level = loss_level(spent)
        return True

    async def check_apology(self, channel_id: typing.Optional[int] = None) -> None:
        """Apologize in the game's channel each time her spending passes another 100,000,000."""
        if self.notified_level is None:
            await self.prime()
            if self.notified_level is None:
                return
        loss = await self._spent()
        if loss is None:
            return
        level = loss_level(loss)
        if level < self.notified_level:  # the total went down (e.g. a corrected count): follow it
            self.notified_level = level
        if level <= self.notified_level:
            return
        self.notified_level = level  # one apology per event, even if it jumped several levels
        if channel_id is None:
            self.logger.warning("主人為小咪累計出資 %s，但不知道在哪個頻道道歉", loss)
            return
        await self.say(channel_id, "apology", owner=f"<@{self.owner_id}>", amount=f"{loss:,}")

    async def say(self, channel_id: int, kind: str, **fields) -> None:
        try:
            channel = self.bot.get_channel(int(channel_id)) or await self.bot.fetch_channel(int(channel_id))
            await channel.send(xiaomi_lines.pick(kind, **fields))
        except Exception:
            self.logger.exception("小咪發話失敗 channel=%s", channel_id)
