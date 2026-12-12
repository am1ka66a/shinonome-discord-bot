"""One policy for Slash commands, components and passive rewards."""
import asyncio
import logging
import time

import discord

from bot_modules.user_repo import fetch_all_blacklisted_ids, is_blacklisted
from bot_modules.discord_helpers import interaction_defer_if_needed, interaction_send

BLACKLIST_CACHE_TTL_SECONDS = 60.0

READ_COMMANDS = {
    "help", "adminhelp", "balance", "level", "record", "leaderboard", "lvleaderboard",
    "casino_stats", "share_stats", "wanted_status", "wanted_list", "good_citizen_list",
    "profile", "cooldowns", "compare", "rank", "xiaomi",
    "admin_audit account", "admin_audit resets", "admin_audit pending",
    "admin_audit health", "admin_audit reconcile", "admin_audit ai",
}


async def allowed(bot, uid):
    # Tests can inject a checker; production installs it before command registration.
    checker = getattr(bot, "blacklist_checker", None)
    if checker is None:
        return True
    try:
        return not await checker(uid)
    except Exception:
        logging.getLogger(__name__).exception("黑名單查詢失敗 user=%s", uid)
        return False


def install_policy(bot, host_ids, logger):
    cache_lock = asyncio.Lock()
    cached_ids = None
    cache_expires = 0.0

    def invalidate_blacklist_cache():
        nonlocal cached_ids, cache_expires
        cached_ids = None
        cache_expires = 0.0

    async def checker(uid):
        nonlocal cached_ids, cache_expires
        now = time.monotonic()
        ids = cached_ids
        if ids is not None and now < cache_expires:
            return str(uid) in ids
        async with cache_lock:
            now = time.monotonic()
            if cached_ids is not None and now < cache_expires:
                return str(uid) in cached_ids
            fresh = await asyncio.to_thread(fetch_all_blacklisted_ids)
            cached_ids = fresh
            cache_expires = time.monotonic() + BLACKLIST_CACHE_TTL_SECONDS
            return str(uid) in fresh

    bot.blacklist_checker = checker
    bot.invalidate_blacklist_cache = invalidate_blacklist_cache
    previous = bot.tree.interaction_check

    async def check(interaction):
        # Suggestions have their own response type and do not run the command.
        if getattr(interaction, "type", None) is discord.InteractionType.autocomplete:
            return await previous(interaction)
        ready = getattr(bot, "_db_ready_event", None)
        name = getattr(interaction.command, "qualified_name", "")
        if ready is not None and not ready.is_set() and name != "admin_audit health":
            await interaction_send(interaction, "機器人正在初始化，請稍後再試。", ephemeral=True)
            return False
        command = interaction.command
        name = getattr(command, "qualified_name", "")
        if interaction.user.id not in host_ids:
            try:
                permit = await asyncio.wait_for(allowed(bot, interaction.user.id), timeout=1.5)
            except Exception:
                logger.exception("黑名單檢查失敗")
                permit = False
            if not permit:
                await interaction_send(interaction, "❌ 你目前在黑名單中，無法使用任何指令。", ephemeral=True)
                return False
        return await previous(interaction)

    bot.tree.interaction_check = check
    # Existing paid games may finish/refund. New debits/claims check again at
    # their economic entry points, including buttons sent before /ban.


async def require_allowed(bot, interaction):
    await interaction_defer_if_needed(interaction, ephemeral=True, thinking=False)
    if not await allowed(bot, interaction.user.id):
        await interaction_send(interaction, "你目前無法進行遊戲或經濟操作。", ephemeral=True)
        return False
    return True
