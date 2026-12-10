"""小咪 as a player: she presses the same buttons players press."""
import asyncio
import random
import time
from types import SimpleNamespace

from bot_modules.games.roulette import hit_probability

from .runtime import LOGGER, disable_all, quiet_edit


async def _ignore(*args, **kwargs):
    return None


class XiaomiInteraction:
    """Stands in for a button click by 小咪; replies go nowhere, edits go to the match message."""

    def __init__(self, match):
        bot = match.rt.bot
        self.match = match
        self.user = bot.user
        self.id = time.time_ns()
        self.guild = bot.get_guild(match.guild_id)
        self.response = SimpleNamespace(is_done=lambda: True)
        self.followup = SimpleNamespace(send=_ignore)

    async def edit_original_response(self, **kwargs):
        if self.match.message is not None:
            await self.match.message.edit(**kwargs)

    async def original_response(self):
        return self.match.message


async def press(view, name: str) -> None:
    try:
        await getattr(type(view), name)(view, XiaomiInteraction(view.match), None)
    except Exception:
        LOGGER.exception("小咪操作輪盤失敗 match=%s action=%s", view.match.match_id, name)


async def take_turn(view) -> None:
    """Pull the trigger, or spend her one paid skip when the next shot is 50% or worse."""
    from .views import RrChoiceView

    await asyncio.sleep(random.uniform(2.5, 4.5))
    m = view.match
    rt = m.rt
    if m.settled or m.view is not view or not rt.is_xiaomi(m.turn_uid):
        return
    prob = hit_probability(m.remaining_chambers, m.remaining_bullets())
    if isinstance(view, RrChoiceView):
        # A blank was just fired: passing is free, so mostly pass; sometimes push her luck.
        name = "continue_shoot" if prob <= 20 and random.random() < 0.3 else "pass_turn"
        return await press(view, name)
    if prob >= 50 and m.can_raise_skip(m.turn_uid) and await rt.xiaomi().top_up(m.bet_base, m.channel_id):
        await press(view, "raise_skip")
        if rt.bot.user.id in m.raised_ids:
            await rt.xiaomi().say(m.channel_id, "raise_skip")
            return
    await press(view, "pull_trigger")


def maybe_act(view) -> None:
    m = view.match
    if not m.settled and m.rt.is_xiaomi(m.turn_uid):
        m.rt.schedule(take_turn(view))


async def answer_invite(view) -> None:
    """Accept a duel aimed at 小咪, funded by the owner, or turn it down if he is short."""
    await asyncio.sleep(random.uniform(1.5, 3))
    m = view.match
    wallet = m.rt.xiaomi()
    if view.resolved or m.settled or m.view is not view:
        return
    if await wallet.top_up(m.bet_base, m.channel_id):
        await press(view, "accept")
        if view.resolved and not m.settled:
            await wallet.say(m.channel_id, "accept")
            return
    async with m.lock:
        if view.resolved or m.settled:
            return
        view.resolved = True
        await m.refund_participants("俄羅斯輪盤取消退款", [m.challenger_id])
        disable_all(view)
        await quiet_edit(m.message,
                         content=f"❌ <@{m.opponent_id}> 沒有接受對決，已退回 `{m.bet_base:,}` 東雲幣。",
                         embed=None, view=view)
    view.stop()
    await wallet.say(m.channel_id, "broke")
