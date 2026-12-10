"""Shared state and helpers for one registration of the Russian roulette commands."""
import asyncio
import contextlib
import logging
import typing

import discord

from bot_modules.config import DEFAULT_STARTUP_BALANCE

LOGGER = logging.getLogger("shinonome_bot")
STARTING_BALANCE = DEFAULT_STARTUP_BALANCE


class RouletteRuntime:
    """What the matches, views and recovery share: the bot, its helpers, and recovery bookkeeping."""

    def __init__(self, bot, ctx: typing.Dict[str, typing.Any]):
        self.bot = bot
        self.feature_toggles = ctx.get("FEATURE_TOGGLES") or {}
        self.get_is_event_active = ctx.get("get_is_event_active") or (lambda: True)
        self.chambers = ctx["RUSSIAN_ROULETTE_CHAMBERS"]
        self.min_bet = ctx["COINFLIP_MIN_BET"]
        self.max_bet = ctx["COINFLIP_MAX_BET"]
        self.interaction_send = ctx["interaction_send"]
        self.interaction_defer_if_needed = ctx["interaction_defer_if_needed"]
        self.ensure_user_exists_async = ctx["ensure_user_exists_async"]
        self.save_rr_match_async = ctx["save_rr_match_async"]
        self.delete_rr_match_async = ctx["delete_rr_match_async"]
        self.fetch_active_rr_matches_async = ctx["fetch_active_rr_matches_async"]
        # Recovery bookkeeping: which saved matches have a live view, and which asked to be reloaded.
        self.recovery_lock = asyncio.Lock()
        self.recovered_matches: typing.Set[str] = set()
        self.restore_requests: typing.Dict[str, int] = {}
        self.cache_initialized = False
        self.xiaomi_tasks: typing.Set[asyncio.Task] = set()
        self.Match = None  # set by match.bind_match_class

    async def ensure_user(self, uid: int, initial_balance: int = STARTING_BALANCE) -> None:
        await self.ensure_user_exists_async(uid, initial_balance)

    def is_open(self) -> bool:
        return bool(self.feature_toggles.get("russian_roulette", True)) and bool(self.get_is_event_active())

    def xiaomi(self):
        return getattr(self.bot, "xiaomi", None)

    def is_xiaomi(self, uid) -> bool:
        wallet = self.xiaomi()
        return uid is not None and wallet is not None and wallet.is_xiaomi(uid)

    def schedule(self, coro) -> None:
        """Run 小咪's side work in the background, keeping a reference so it is not garbage collected."""
        task = asyncio.create_task(coro)
        self.xiaomi_tasks.add(task)
        task.add_done_callback(self.xiaomi_tasks.discard)


def busy_msg(uid: int) -> str:
    return f"<@{uid}> 已有進行中的俄羅斯輪盤，請先完成或等待該場結束。"


def disable_all(view: discord.ui.View) -> None:
    for child in view.children:
        child.disabled = True


async def quiet_edit(message, **kwargs) -> None:
    """Edit a match message when there is one; fall back to bot token if webhook token expired."""
    if message is None:
        return
    try:
        await message.edit(**kwargs)
    except discord.HTTPException as exc:
        status = int(getattr(exc, "status", 0) or 0)
        code = int(getattr(exc, "code", 0) or 0)
        if status in (401, 404) or code in (10015, 50027):
            channel = getattr(message, "channel", None)
            msg_id = getattr(message, "id", None)
            if channel is not None and msg_id and hasattr(channel, "get_partial_message"):
                with contextlib.suppress(Exception):
                    await channel.get_partial_message(msg_id).edit(**kwargs)
    except Exception:
        pass


async def remember_message(match, interaction) -> None:
    """Point the match at the message this interaction edited, if Discord tells us."""
    with contextlib.suppress(Exception):
        match.message = await interaction.original_response()
