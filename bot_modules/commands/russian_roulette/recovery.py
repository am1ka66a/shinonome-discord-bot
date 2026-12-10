"""Bring saved matches back after a restart: finish saved payouts, then restore the buttons or refund."""
import asyncio
import typing

import discord

from bot_modules import rr_match_repo

from .runtime import LOGGER, RouletteRuntime
from .views import RrChoiceView, RrInviteView, RrRoyaleLobbyView, RrShootView


async def recover_one(rt: RouletteRuntime, record: typing.Dict[str, typing.Any]) -> None:
    record = await asyncio.to_thread(rr_match_repo.fetch_match_sync, record["match_id"], lock=True)
    if record is None:
        return
    pending = record["payload"].get(rr_match_repo.PENDING_EVENT_KEY)
    if pending:
        await asyncio.to_thread(rr_match_repo.apply_pending_event_sync, record["match_id"])
        current = await asyncio.to_thread(rr_match_repo.fetch_match_sync, record["match_id"], lock=True)
        if current is None:
            # A finished payout must never be replaced by a recovery refund,
            # including when the original message/channel cannot be fetched.
            return
        record = current
    match = rt.Match.from_record(record)
    refund_reason = "俄羅斯輪盤恢復失敗退款"
    refund_targets = (
        list(match.alive_ids)
        if match.mode == "royale" and match.lobby_started
        else list(match.participant_ids)
    )
    guild = rt.bot.get_guild(match.guild_id)
    channel = (
        (guild.get_channel_or_thread(match.channel_id) if hasattr(guild, "get_channel_or_thread") else guild.get_channel(match.channel_id))
        if guild
        else rt.bot.get_channel(match.channel_id)
    )
    if not isinstance(channel, discord.abc.Messageable):
        await match.refund_participants(refund_reason, refund_targets)
        return
    message = None
    if record.get("message_id"):
        try:
            message = await channel.fetch_message(int(record["message_id"]))
        except (discord.NotFound, discord.Forbidden):
            message = None
        except discord.HTTPException as exc:
            if exc.status >= 500 or exc.status == 429:
                raise
            message = None
    if message is None:
        await match.refund_participants(refund_reason, refund_targets)
        return
    match.message = message
    phase = str(record.get("phase") or "")
    if match.mode == "duel" and phase == "invite" and not match.invite_resolved:
        view: discord.ui.View = RrInviteView(match)
    elif match.mode == "royale" and phase == "lobby" and not match.lobby_started:
        view = RrRoyaleLobbyView(match)
    elif phase == "choice":
        view = RrChoiceView(match)
    else:
        view = RrShootView(match)
    match.view = view
    try:
        await message.edit(embed=match.build_embed(), view=view)
    except discord.HTTPException as exc:
        if exc.status >= 500 or exc.status == 429:
            match.view = None
            view.stop()
            raise
        match.view = None
        view.stop()
        await match.refund_participants(refund_reason, refund_targets)
    except Exception:
        match.view = None
        view.stop()
        await match.refund_participants(refund_reason, refund_targets)


def register_recovery(rt: RouletteRuntime) -> None:
    bot = rt.bot

    @bot.listen("on_ready")
    async def _recover_rr_matches_on_ready():
        async with rt.recovery_lock:
            if getattr(bot, "_rr_recovered", False):
                return
            ready = getattr(bot, "_db_ready_event", None)
            if ready is not None:
                await ready.wait()
            try:
                initial_requests = dict(rt.restore_requests)
                if not rt.cache_initialized:
                    records = await rt.fetch_active_rr_matches_async()
                    rt.cache_initialized = True
                else:
                    records = await asyncio.to_thread(rr_match_repo.fetch_active_matches_sync, rebuild_cache=False)
                record_ids = {record["match_id"] for record in records}
                rt.recovered_matches.intersection_update(record_ids)
                for record in records:
                    mid = record["match_id"]
                    request = rt.restore_requests.get(mid)
                    if mid not in rt.recovered_matches or request is not None:
                        await recover_one(rt, record)
                        rt.recovered_matches.add(mid)
                        if rt.restore_requests.get(mid) == request:
                            rt.restore_requests.pop(mid, None)
                for mid, request in initial_requests.items():
                    if mid not in record_ids and rt.restore_requests.get(mid) == request:
                        rt.restore_requests.pop(mid, None)
                bot._rr_recovered = not rt.restore_requests
            except Exception:
                LOGGER.exception("輪盤恢復失敗，保留存檔供下次連線重試")

    bot.recover_rr_matches = _recover_rr_matches_on_ready
