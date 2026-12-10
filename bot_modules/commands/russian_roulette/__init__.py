"""/russian_roulette: 1v1 duels, royale matches and stats.

    runtime.py        shared state and small helpers
    match.py          a live match: funding, settlement, refunds, saving
    views.py          the buttons of each phase
    xiaomi_player.py  小咪 playing by pressing the same buttons
    recovery.py       restoring saved matches after a restart
"""
import asyncio  # noqa: F401  (tests patch russian_roulette.asyncio.sleep)
import typing

import discord
from discord import app_commands

from bot_modules import rr_match_repo
from bot_modules.games.roulette import (
    RR_ROYALE_BASE_PLAYERS, RR_ROYALE_CHAMBERS_PER_EXTRA_PLAYER, RR_ROYALE_MAX_PLAYERS, RR_ROYALE_MIN_PLAYERS,
)

from .match import bind_match_class
from .recovery import register_recovery
from .runtime import RouletteRuntime, busy_msg
from .views import DECLINE_REASONS, RrInviteView, RrRoyaleLobbyView

LEADERBOARD_SIZE = 10


def register_russian_roulette_commands(bot, ctx: typing.Dict[str, typing.Any]) -> None:
    FEATURE_TOGGLES = ctx["FEATURE_TOGGLES"]
    get_is_event_active = ctx["get_is_event_active"]
    fetch_rr_stats_async = ctx["fetch_rr_stats_async"]
    fetch_rr_leaderboard_async = ctx["fetch_rr_leaderboard_async"]
    fetch_rr_rate_leaderboard_async = ctx["fetch_rr_rate_leaderboard_async"]
    resolve_slash_target = ctx["resolve_slash_target"]

    rt = RouletteRuntime(bot, ctx)
    RrMatch = bind_match_class(rt)
    bot.russian_roulette = rt
    interaction_send = rt.interaction_send
    chambers = rt.chambers

    def _validate_bet(amount: int) -> typing.Optional[str]:
        if amount < rt.min_bet or amount > rt.max_bet:
            return f"下注須介於 `{rt.min_bet:,}`～`{rt.max_bet:,}` 東雲幣。"
        return None

    async def _ensure_rr_open(interaction: discord.Interaction) -> bool:
        if not FEATURE_TOGGLES.get("russian_roulette", True) or not get_is_event_active():
            await interaction_send(interaction, "🚫 賭場目前休息中。", ephemeral=True)
            return False
        if not interaction.guild:
            await interaction_send(interaction, "請在伺服器頻道使用。", ephemeral=True)
            return False
        return True

    async def _open_match(interaction, match, *, reason, phase, view_cls, content) -> None:
        """Charge the opener, post the match with its first buttons, and save it."""
        amount = match.bet_base
        if not await match.fund({interaction.user.id: amount}, interaction.id, reason, phase):
            return await interaction_send(interaction, f"餘額不足或目前無法下注，需要 `{amount:,}` 東雲幣。", ephemeral=True)
        async with match.publishing():
            view = view_cls(match)
            match.view = view
            sent = await interaction_send(interaction, content=content, embed=match.build_embed(interaction), view=view)
            try:
                view.message = sent or await interaction.original_response()
                match.message = view.message
            except Exception:
                pass
            await match.persist(phase)

    rr_group = app_commands.Group(name="russian_roulette", description="俄羅斯輪盤對決、淘汰賽與戰績")
    stats_group = app_commands.Group(name="stats", description="俄羅斯輪盤戰績與排行榜", parent=rr_group)

    @rr_group.command(name="duel", description="1v1 對決：空膛可繼續射或換人，每局可加注跳過一次；逾時判負")
    @app_commands.describe(member="對手", bet="雙方下注金額（相同）")
    async def russian_roulette_duel_slash(
        interaction: discord.Interaction,
        member: discord.Member,
        bet: app_commands.Range[int, 1, 10_000_000],
    ):
        if not await _ensure_rr_open(interaction):
            return
        if (member.bot and not rt.is_xiaomi(member.id)) or member.id == interaction.user.id:
            return await interaction_send(interaction, "請指定其他玩家。", ephemeral=True)
        amount = int(bet)
        err = _validate_bet(amount)
        if err:
            return await interaction_send(interaction, err, ephemeral=True)
        busy = rr_match_repo.any_user_busy([interaction.user.id, member.id])
        if busy:
            return await interaction_send(interaction, busy_msg(busy), ephemeral=True)
        await rt.interaction_defer_if_needed(interaction)
        await rt.ensure_user(interaction.user.id)
        await rt.ensure_user(member.id, 0)
        match = RrMatch(
            match_id=rr_match_repo.new_match_id(),
            mode="duel",
            guild_id=interaction.guild.id,
            channel_id=interaction.channel.id,
            bet_base=amount,
            participant_ids=[interaction.user.id, member.id],
            stakes={interaction.user.id: amount},
            challenger_id=interaction.user.id,
            opponent_id=member.id,
        )
        await _open_match(
            interaction, match, reason="俄羅斯輪盤下注", phase="invite", view_cls=RrInviteView,
            content=(
                f"🔫 <@{interaction.user.id}> 向 <@{member.id}> 發起 **俄羅斯輪盤對決**！\n"
                f"注額：各 `{amount:,}` 東雲幣｜**{chambers} 膛 1 彈**\n"
                f"規則：空膛可 **繼續射** 或 **停手換人**；每人每局可 **加注跳過** 一次；**180 秒**未行動判負\n"
                f"<@{member.id}> 請 **120 秒** 內 **接受** 或 **選理由拒絕**；"
                f"發起人可按 **↩️ 撤回** 收回邀請。"
            ))

    @rr_group.command(
        name="royale",
        description=(
            f"淘汰賽：{RR_ROYALE_MIN_PLAYERS}～{RR_ROYALE_MAX_PLAYERS} 人；"
            f"子彈＝人數 − 1，{RR_ROYALE_BASE_PLAYERS} 人 {chambers} 膛、每多 1 人 +{RR_ROYALE_CHAMBERS_PER_EXTRA_PLAYER} 膛"
        ),
    )
    @app_commands.describe(bet="每位玩家入場費（相同）")
    async def russian_roulette_royale_slash(
        interaction: discord.Interaction,
        bet: app_commands.Range[int, 1, 10_000_000],
    ):
        if not await _ensure_rr_open(interaction):
            return
        amount = int(bet)
        err = _validate_bet(amount)
        if err:
            return await interaction_send(interaction, err, ephemeral=True)
        if rr_match_repo.user_active_match_id(interaction.user.id):
            return await interaction_send(interaction, busy_msg(interaction.user.id), ephemeral=True)
        await rt.interaction_defer_if_needed(interaction)
        await rt.ensure_user(interaction.user.id)
        match = RrMatch(
            match_id=rr_match_repo.new_match_id(),
            mode="royale",
            guild_id=interaction.guild.id,
            channel_id=interaction.channel.id,
            bet_base=amount,
            participant_ids=[interaction.user.id],
            stakes={interaction.user.id: amount},
            host_id=interaction.user.id,
        )
        await _open_match(
            interaction, match, reason="俄羅斯輪盤淘汰賽入場", phase="lobby", view_cls=RrRoyaleLobbyView,
            content=(
                f"👥 <@{interaction.user.id}> 開了 **俄羅斯輪盤淘汰賽**！\n"
                f"入場費各 `{amount:,}` 東雲幣｜**{RR_ROYALE_MIN_PLAYERS}～{RR_ROYALE_MAX_PLAYERS}** 人\n"
                f"子彈：**人數 − 1 發**｜彈膛：**{RR_ROYALE_BASE_PLAYERS} 人 {chambers} 膛**，"
                f"每多 1 人 **+{RR_ROYALE_CHAMBERS_PER_EXTRA_PLAYER} 膛**\n"
                f"按 **✅ 加入** 參賽、**🚪 退賽** 可在開打前退出並退款；\n"
                f"主持人湊滿人後按 **🚀 開始**，或按 **🧹 解散** 解除組隊。"
            ))

    async def _render_personal_stats(target: discord.abc.User) -> discord.Embed:
        stats = await fetch_rr_stats_async(target.id)
        emb = discord.Embed(title=f"🔫 {target.display_name} 的俄羅斯輪盤戰績", color=0x5865F2)
        if hasattr(target, "display_avatar"):
            emb.set_thumbnail(url=target.display_avatar.url)
        if stats["games"] <= 0:
            personal = "尚未完成任何對決。"
        else:
            personal = (
                f"局數 `{stats['games']}`｜勝 `{stats['wins']}`｜負 `{stats['losses']}`\n"
                f"勝率 **`{stats['win_rate']:.1f}%`**｜累計 **`{stats['profit']:+,}`** 東雲幣"
            )
            if stats.get("win_rank"):
                personal += f"\n勝場榜 `# {stats['win_rank']}`"
            if stats.get("rate_rank"):
                personal += f"｜勝率榜 `# {stats['rate_rank']}`（至少 3 局）"
        emb.add_field(name="個人戰績", value=personal, inline=False)
        emb.set_footer(text="僅統計已完成對局；邀請逾時／拒絕不計入")
        return emb

    async def _send_board(interaction, fetch, title, color, line) -> None:
        await rt.interaction_defer_if_needed(interaction)
        board = await fetch(LEADERBOARD_SIZE)
        emb = discord.Embed(title=title, color=color)
        if board:
            emb.description = "\n".join(line(i, row) for i, row in enumerate(board, start=1))
            emb.set_footer(text="至少 3 局才上榜")
        else:
            emb.description = "（尚無足夠戰績）"
        await interaction_send(interaction, embed=emb)

    @stats_group.command(name="me", description="查看個人俄羅斯輪盤戰績")
    @app_commands.describe(member="要查看的玩家（留空看自己）", user_id="或填使用者 ID／貼提及")
    async def rr_stats_me_slash(
        interaction: discord.Interaction,
        member: typing.Optional[discord.Member] = None,
        user_id: typing.Optional[str] = None,
    ):
        await rt.interaction_defer_if_needed(interaction)
        target_user, err = await resolve_slash_target(
            interaction, member, user_id, required=False, in_guild_only=False
        )
        if err:
            return await interaction_send(interaction, err, ephemeral=True)
        target = target_user or interaction.user
        if target.id == interaction.user.id:
            await rt.ensure_user(target.id)
        else:
            await rt.ensure_user(target.id, 0)
        await interaction_send(interaction, embed=await _render_personal_stats(target))

    @stats_group.command(name="wins", description="俄羅斯輪盤勝場榜 Top 10")
    async def rr_stats_wins_slash(interaction: discord.Interaction):
        await _send_board(
            interaction, fetch_rr_leaderboard_async, "🏆 俄羅斯輪盤勝場榜", 0xFEE75C,
            lambda i, row: f"{i}. <@{row['user_id']}> — `{row['wins']}` 勝 / `{row['games']}` 局（`{row['win_rate']:.1f}%`）")

    @stats_group.command(name="rate", description="俄羅斯輪盤勝率榜 Top 10")
    async def rr_stats_rate_slash(interaction: discord.Interaction):
        await _send_board(
            interaction, fetch_rr_rate_leaderboard_async, "📈 俄羅斯輪盤勝率榜", 0x57F287,
            lambda i, row: f"{i}. <@{row['user_id']}> — `{row['win_rate']:.1f}%`（`{row['wins']}/{row['games']}`）")

    bot.tree.add_command(rr_group)
    register_recovery(rt)


__all__ = ["DECLINE_REASONS", "register_russian_roulette_commands"]
