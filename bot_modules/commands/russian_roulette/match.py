"""A live match: its state plus funding, settlement, refunds and saving."""
import asyncio
import contextlib
import typing

from bot_modules import rr_match_repo
from bot_modules.db import is_transient_db_error
from bot_modules.games.roulette import RouletteState
from bot_modules.runtime.policy import allowed
from bot_modules.ui import roulette as roulette_ui

from .runtime import LOGGER, RouletteRuntime


class RrMatch(RouletteState):
    rt: RouletteRuntime  # set on the subclass made by bind_match_class

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.message = None
        self.view = None
        self.lock = asyncio.Lock()

    def build_embed(self, interaction=None, **kwargs):
        return roulette_ui.build_embed(self, interaction, **kwargs)

    def build_history_embed(self):
        return roulette_ui.build_history_embed(self)

    def request_restore(self):
        """Freeze this match and have recovery reload it from the saved record."""
        rt = self.rt
        self.settled = True
        if self.view is not None:
            self.view.stop()
        rt.recovered_matches.discard(self.match_id)
        rt.restore_requests[self.match_id] = rt.restore_requests.get(self.match_id, 0) + 1
        rt.bot._rr_recovered = False

    @contextlib.asynccontextmanager
    async def publishing(self):
        try:
            async with self.lock:
                yield
        except BaseException:
            self.request_restore()
            raise

    async def fund(self, charges, interaction_id, reason, phase, payload=None):
        rt = self.rt
        for uid in charges:
            if not await allowed(rt.bot, uid):
                return False
            if rt.is_xiaomi(uid):
                await rt.ensure_user(uid, 0)
            else:
                await rt.ensure_user(uid)
        try:
            async with rt.recovery_lock:
                funded = await asyncio.to_thread(
                    rr_match_repo.fund_match_sync, charges=charges,
                    event_key=str(interaction_id), reason=reason, match_id=self.match_id,
                    guild_id=self.guild_id, channel_id=self.channel_id,
                    message_id=self.message.id if self.message else None, mode=self.mode,
                    phase=phase, payload=payload or self.to_payload())
                if funded:
                    rt.recovered_matches.add(self.match_id)
                return funded
        except Exception:
            # A lost commit response is ambiguous. Freeze this view and reload
            # the canonical state instead of accepting bets from stale memory.
            self.request_restore()
            raise

    async def settle_event(self, **kwargs):
        delay = 5
        failures = 0
        while True:
            try:
                applied = await asyncio.to_thread(rr_match_repo.settle_event_sync, **kwargs)
                if kwargs.get("finished"):
                    self.rt.recovered_matches.discard(self.match_id)
                return applied
            except Exception as error:
                if not is_transient_db_error(error):
                    raise
                failures += 1
                if failures == 1:
                    LOGGER.warning("輪盤結算暫時失敗，保留結果並自動重試 match=%s", self.match_id)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def persist(self, phase: str) -> None:
        # 結算後才落盤會留下幽靈對局，把玩家永久卡在「進行中」
        if self.settled:
            return
        try:
            await self.rt.save_rr_match_async(
                match_id=self.match_id,
                guild_id=self.guild_id,
                channel_id=self.channel_id,
                message_id=self.message.id if self.message else None,
                mode=self.mode,
                phase=phase,
                payload=self.to_payload(),
            )
        except Exception:
            self.request_restore()
            raise

    async def clear_persist(self) -> None:
        await self.rt.delete_rr_match_async(self.match_id, self.to_payload())

    async def payout_duel(self, loser_uid: int, winner_uid: int) -> None:
        pot = self.pot
        win_stake = self.stake_of(winner_uid)
        lose_stake = self.stake_of(loser_uid)
        await self.settle_event(
            match_id=self.match_id, event_key="duel", credits={winner_uid: pot},
            results={winner_uid: (True, pot - win_stake), loser_uid: (False, -lose_stake)},
            reason="俄羅斯輪盤勝利", payload=self.to_payload(), finished=True)
        await self.xiaomi_after(winner_uid=winner_uid, loser_uid=loser_uid, finished=True)

    async def xiaomi_after(self, *, winner_uid=None, loser_uid=None, finished: bool) -> None:
        """小咪 says her line when she wins or is knocked out; her winnings stay in her account."""
        rt = self.rt
        wallet = rt.xiaomi()
        if wallet is None:
            return
        if rt.is_xiaomi(winner_uid):
            if loser_uid == wallet.owner_id:
                rt.schedule(wallet.say(self.channel_id, "win_owner"))
            else:
                rt.schedule(wallet.say(self.channel_id, "win", loser=f"<@{loser_uid}>"))
        elif rt.is_xiaomi(loser_uid):
            rt.schedule(wallet.say(self.channel_id, "lose_owner" if winner_uid == wallet.owner_id else "lose"))

    async def settle_duel(self, loser_uid: int) -> int:
        """Pay the duel winner once, however many callers race to finish it."""
        winner_uid = self.other_uid_duel(loser_uid)
        if self.mark_settled():
            await self.payout_duel(loser_uid, winner_uid)
        return winner_uid

    async def payout_royale(self, loser_uid: int, winner_uid: typing.Optional[int]) -> None:
        lose_stake = self.stake_of(loser_uid)
        results = {loser_uid: (False, -lose_stake)}
        credits = {}
        if winner_uid is not None:
            credits[winner_uid] = self.pot
            results[winner_uid] = (True, self.pot - self.stake_of(winner_uid))
        await self.settle_event(
            match_id=self.match_id, event_key=f"eliminate:{loser_uid}", credits=credits,
            results=results, reason="俄羅斯輪盤淘汰賽勝利", payload=self.to_payload(),
            finished=winner_uid is not None)
        await self.xiaomi_after(winner_uid=winner_uid, loser_uid=loser_uid, finished=winner_uid is not None)

    async def eliminate_royale(self, uid: int, *, timeout: bool = False) -> typing.Optional[int]:
        winner_uid = self.apply_royale_elimination(uid)
        await self.payout_royale(int(uid), winner_uid)
        return winner_uid

    async def refund_participants(self, reason: str, uids: typing.Iterable[int]) -> None:
        if self.settled:
            return
        self.settled = True
        credits = {uid: self.stake_of(uid) for uid in uids if self.stake_of(uid) > 0}
        await self.settle_event(
            match_id=self.match_id, event_key="refund", credits=credits, results={},
            reason=reason, payload=self.to_payload(), finished=True)
        await self.xiaomi_after(finished=True)


def bind_match_class(rt: RouletteRuntime) -> typing.Type[RrMatch]:
    """A match class tied to this registration's runtime, so from_record() and views can build matches."""
    cls = type("RrMatch", (RrMatch,), {"rt": rt, "default_chambers": rt.chambers})
    rt.Match = cls
    return cls
