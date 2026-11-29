"""小咪 plays games with the owner's money; this keeps her wallet and talks for her.

* ``top_up`` moves just enough from the owner before 小咪 stakes anything.
* Once no game of hers is running, ``sweep_if_idle`` moves everything back.
* After each sweep or red packet the owner's realized loss is checked; each time
  it passes another 100,000,000 she apologizes to the owner in the channel of the
  game that pushed it over (once per event, even if it jumps two levels).
"""
import asyncio
import datetime
import random
import re
import typing

from bot_modules import xiaomi_lines, xiaomi_repo

APOLOGY_STEP = 100_000_000
REDPACKET_CHANCE = 0.20
REDPACKET_MIN = 50_000
REDPACKET_MAX = 1_000_000
REDPACKET_REASON = "小咪紅包"
_TW = datetime.timezone(datetime.timedelta(hours=8))
# "紅包" plus a word that asks for one, so a passing mention of red packets is not a request.
REDPACKET_ASK = re.compile(r"紅包.*[給發要討求來]|[給發要討求來].*紅包")


def is_redpacket_request(text: str) -> bool:
    return bool(REDPACKET_ASK.search(text or ""))


def _tw_day() -> str:
    return datetime.datetime.now(_TW).date().isoformat()


def loss_level(loss: int, step: int = APOLOGY_STEP) -> int:
    return max(0, int(loss)) // step


class XiaomiWallet:
    def __init__(self, bot, *, owner_id: int, logger, busy_checks: typing.Iterable[typing.Callable[[int], bool]] = ()):
        self.bot = bot
        self.owner_id = int(owner_id)
        self.logger = logger
        self.busy_checks = list(busy_checks)
        self.notified_level: typing.Optional[int] = None
        self.last_channel_id: typing.Optional[int] = None
        # Who already asked for a red packet today (kept in memory: a restart lets people ask again).
        self.redpacket_day = _tw_day()
        self.redpacket_asked: typing.Set[int] = set()
        self.random = random.random
        self._sweep_lock = asyncio.Lock()

    @property
    def bot_id(self) -> typing.Optional[int]:
        user = getattr(self.bot, "user", None)
        return getattr(user, "id", None)

    def is_xiaomi(self, uid) -> bool:
        return self.bot_id is not None and int(uid) == int(self.bot_id)

    def add_busy_check(self, check: typing.Callable[[int], bool]) -> None:
        self.busy_checks.append(check)

    def busy(self) -> bool:
        bot_id = self.bot_id
        return bot_id is None or any(check(bot_id) for check in self.busy_checks)

    async def top_up(self, need: int) -> bool:
        try:
            return await asyncio.to_thread(xiaomi_repo.top_up_sync, self.owner_id, self.bot_id, int(need))
        except Exception:
            self.logger.exception("小咪向主人調度資金失敗 need=%s", need)
            return False

    async def sweep_if_idle(self, channel_id: typing.Optional[int] = None) -> int:
        """Return 小咪's money to the owner once none of her games is running."""
        if channel_id is not None:
            self.last_channel_id = int(channel_id)
        async with self._sweep_lock:
            if self.busy():
                return 0
            moved = await asyncio.to_thread(xiaomi_repo.sweep_sync, self.owner_id, self.bot_id)
            if moved:
                self.logger.info("小咪對局資金已轉回主人 %s", moved)
        await self.check_apology(self.last_channel_id)
        return moved

    def sweep_soon(self, channel_id: typing.Optional[int] = None, delay: float = 3) -> None:
        if channel_id is not None:
            self.last_channel_id = int(channel_id)

        async def later():
            await asyncio.sleep(delay)
            try:
                await self.sweep_if_idle()
            except Exception:
                self.logger.exception("小咪資金轉回失敗，背景任務會再試")
        asyncio.create_task(later())

    async def pay_from_owner(self, receiver_id: int, amount: int, reason: str,
                             channel_id: typing.Optional[int] = None) -> bool:
        try:
            paid = await asyncio.to_thread(xiaomi_repo.pay_from_owner_sync, self.owner_id, receiver_id, amount, reason)
        except Exception:
            self.logger.exception("小咪用主人的錢付款失敗 receiver=%s amount=%s", receiver_id, amount)
            return False
        if paid:
            await self.check_apology(channel_id)
        return paid

    async def handle_redpacket_request(self, message) -> None:
        """Each member may ask once a day; 20% of asks get 50,000 to 1,000,000 from the owner."""
        uid = int(message.author.id)
        channel_id = message.channel.id
        day = _tw_day()
        if day != self.redpacket_day:
            self.redpacket_day, self.redpacket_asked = day, set()
        if uid == self.owner_id:
            kind, fields = "redpacket_owner", {}
        elif uid in self.redpacket_asked:
            kind, fields = "redpacket_again", {}
        else:
            self.redpacket_asked.add(uid)
            if self.random() >= REDPACKET_CHANCE:
                kind, fields = "redpacket_refuse", {}
            else:
                amount = random.randint(REDPACKET_MIN, REDPACKET_MAX)
                if await self.pay_from_owner(uid, amount, REDPACKET_REASON, channel_id):
                    kind, fields = "redpacket_give", {"amount": f"{amount:,}"}
                    self.logger.info("小咪發紅包給 %s：%s（主人出資）", uid, amount)
                else:
                    kind, fields = "redpacket_broke", {}
        try:
            await message.reply(xiaomi_lines.pick(kind, **fields), mention_author=True)
        except Exception:
            self.logger.exception("小咪回覆紅包請求失敗 user=%s", uid)

    async def check_apology(self, channel_id: typing.Optional[int] = None) -> None:
        """Apologize in the game's channel each time realized loss passes another 100,000,000."""
        try:
            net = await asyncio.to_thread(xiaomi_repo.owner_net_sync, self.owner_id, self.bot_id)
        except Exception:
            self.logger.exception("查詢小咪累計盈虧失敗")
            return
        loss = max(0, -net)
        level = loss_level(loss)
        if self.notified_level is None:  # first check after start: remember, don't repeat old news
            self.notified_level = level
            return
        if level <= self.notified_level:
            return
        self.notified_level = level  # one apology per event, even if it jumped several levels
        if channel_id is None:
            self.logger.warning("小咪累計虧損 %s，但不知道在哪個頻道道歉", loss)
            return
        await self.say(channel_id, "apology", owner=f"<@{self.owner_id}>", amount=f"{loss:,}")

    async def say(self, channel_id: int, kind: str, **fields) -> None:
        try:
            channel = self.bot.get_channel(int(channel_id)) or await self.bot.fetch_channel(int(channel_id))
            await channel.send(xiaomi_lines.pick(kind, **fields))
        except Exception:
            self.logger.exception("小咪發話失敗 channel=%s", channel_id)

    async def run(self, interval_seconds: float = 60) -> None:
        """Background: sweep leftovers back (after crashes or restarts) and keep the apology count current."""
        while not self.bot.is_closed():
            try:
                await self.sweep_if_idle()
            except Exception:
                self.logger.exception("小咪資金巡檢失敗")
            await asyncio.sleep(interval_seconds)
