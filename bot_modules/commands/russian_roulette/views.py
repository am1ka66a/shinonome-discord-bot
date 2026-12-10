"""The buttons of a match: invite, royale lobby, shooting, choosing, rematch and history."""
import asyncio
import random
import typing
from functools import wraps

import discord

from bot_modules import rr_match_repo
from bot_modules.games.roulette import RR_ROYALE_MAX_PLAYERS, RR_ROYALE_MIN_PLAYERS
from bot_modules.maintenance import active_game_action
from bot_modules.runtime.policy import allowed

from . import xiaomi_player
from .runtime import LOGGER, RouletteRuntime, busy_msg, disable_all, quiet_edit, remember_message

DECLINE_REASONS = (
    "好了啦 你愛肛交",
    "不跟菜雞打",
    "老子沒錢",
    "這裡不是林口",
)


class RrView(discord.ui.View):
    def __init__(self, match=None, *, timeout: float, rt: typing.Optional[RouletteRuntime] = None):
        super().__init__(timeout=timeout)
        self.match = match
        self.rt = rt or match.rt

    async def on_error(self, interaction, error, item):
        match = self.match
        if match is not None and not match.settled:
            match.request_restore()
        LOGGER.error("輪盤互動失敗 interaction=%s: %s", interaction.id, error,
                     exc_info=(type(error), error, error.__traceback__))
        try:
            await self.rt.interaction_send(
                interaction,
                f"對局處理暫時未能完成，請先查詢結果；系統會恢復待處理狀態。參考編號：`{interaction.id}`",
                ephemeral=True)
        except discord.HTTPException:
            pass


def match_action(callback):
    """Run a button callback under the match lock, ignoring clicks on views from an earlier phase."""
    @wraps(callback)
    async def guarded(self, *args, **kwargs):
        m = self.match
        rt = m.rt
        interaction = args[0] if args else None
        if interaction is not None:
            await rt.interaction_defer_if_needed(interaction, thinking=False)
        with active_game_action(rt.bot):
            try:
                return await _locked_action(self, interaction, m, callback, args, kwargs)
            except Exception:
                # Includes timeouts and Discord edit failures after an in-memory
                # phase change. Resume from the saved state, never a dead view.
                m.request_restore()
                raise
    return guarded


async def _locked_action(self, interaction, m, callback, args, kwargs):
    async with m.lock:
        # Ignore queued callbacks from an earlier phase of the match.
        view = self.view if isinstance(self, discord.ui.Select) else self
        if m.view is not None and m.view is not view:
            if interaction is not None:
                await m.rt.interaction_send(interaction, "畫面已更新，請使用目前的按鈕。", ephemeral=True)
            return
        return await callback(self, *args, **kwargs)


async def finish_duel(view: discord.ui.View, loser_uid: int, edit, *, timeout: bool = False) -> None:
    """Pay the duel winner and swap in the rematch buttons, by click (edit raises) or by timeout."""
    m = view.match
    await m.settle_duel(loser_uid)
    rematch_view = RrRematchView(
        m.rt, m.guild_id, m.channel_id, m.participant_ids[0], m.participant_ids[1], m.bet_base, match=m
    )
    rematch_view.message = m.message
    disable_all(view)
    await edit(embed=m.build_embed(finished=True, loser_uid=loser_uid, timeout_loss=timeout), view=rematch_view)
    view.stop()


async def finish_turn_timeout(view: discord.ui.View, *, reason: str) -> None:
    m = view.match
    if m.settled:
        return
    actor_uid = int(m.turn_uid or 0)
    m.history.append(f"⌛ <@{actor_uid}> {reason}")
    if m.mode == "duel":
        async def edit(**kwargs):
            await quiet_edit(m.message, content=None, **kwargs)
        await finish_duel(view, actor_uid, edit, timeout=True)
        return
    winner_uid = await m.eliminate_royale(actor_uid, timeout=True)
    disable_all(view)
    if winner_uid:
        await quiet_edit(
            m.message,
            content=None,
            embed=m.build_embed(finished=True, loser_uid=actor_uid, winner_uid=winner_uid, timeout_loss=True),
            view=RrHistoryView(m),
        )
    else:
        play_view = RrShootView(m)
        m.view = play_view
        await m.persist("playing")
        if m.message:
            try:
                await m.message.edit(embed=m.build_embed(), view=play_view)
            except Exception:
                m.request_restore()
        else:
            m.request_restore()
    view.stop()


class RrHistoryButton(discord.ui.Button):
    """任何人都能點，機器人以私人訊息把完整歷程送給點的人。"""

    def __init__(self, match, *, row: typing.Optional[int] = None):
        super().__init__(label="📜 歷程", style=discord.ButtonStyle.secondary, row=row)
        self.match = match

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            embed=self.match.build_history_embed(),
            ephemeral=True,
        )


class RrHistoryView(RrView):
    """對局結束後留在訊息上的歷程按鈕。"""

    def __init__(self, match):
        super().__init__(match, timeout=1800)
        self.add_item(RrHistoryButton(match))

    async def on_timeout(self):
        disable_all(self)
        await quiet_edit(self.match.message, view=self)


class DeclineReasonSelect(discord.ui.Select):
    def __init__(self, match):
        self.match = match
        options = [discord.SelectOption(label=reason, value=reason) for reason in DECLINE_REASONS]
        super().__init__(placeholder="拒絕並選理由…", options=options, min_values=1, max_values=1)

    @match_action
    async def callback(self, interaction: discord.Interaction):
        m = self.match
        rt = m.rt
        view: RrInviteView = self.view  # type: ignore[assignment]
        if interaction.user.id != m.opponent_id:
            return await rt.interaction_send(interaction, "這場對決不是邀請你的。", ephemeral=True)
        if view.resolved or m.settled:
            return await rt.interaction_defer_if_needed(interaction, thinking=False)
        view.resolved = True
        reason = self.values[0]
        await m.refund_participants("俄羅斯輪盤取消退款", [m.challenger_id])
        disable_all(view)
        await interaction.edit_original_response(
            content=(
                f"❌ <@{m.opponent_id}> 拒絕了 <@{m.challenger_id}> 的對決。"
                f"理由：**{reason}**\n"
                f"已退回 `{m.bet_base:,}` 東雲幣。"
            ),
            embed=None,
            view=view,
        )
        view.stop()


class RrRematchView(RrView):
    def __init__(self, rt: RouletteRuntime, guild_id: int, channel_id: int, uid_a: int, uid_b: int,
                 bet: int, *, match=None):
        super().__init__(timeout=120, rt=rt)
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.uid_a = uid_a
        self.uid_b = uid_b
        self.bet = int(bet)
        self.accepted: typing.Set[int] = set()
        self.message: typing.Optional[discord.Message] = None
        self.finished_match = match
        self._callback_lock = asyncio.Lock()
        self.started = False
        if match is not None:
            self.add_item(RrHistoryButton(match))

    async def _try_start(self, interaction: discord.Interaction) -> None:
        rt = self.rt
        if self.started:
            return await rt.interaction_send(interaction, "重賽已經開始。", ephemeral=True)
        if self.accepted != {self.uid_a, self.uid_b}:
            await rt.interaction_send(interaction,
                f"重賽確認：`{len(self.accepted)}/2`（需雙方都按 🔁 重賽）",
                ephemeral=True,
            )
            return
        busy = rr_match_repo.any_user_busy([self.uid_a, self.uid_b])
        if busy:
            return await rt.interaction_send(interaction, busy_msg(busy), ephemeral=True)
        guild = interaction.guild or rt.bot.get_guild(self.guild_id)
        if not guild:
            return await rt.interaction_send(interaction, "無法取得伺服器。", ephemeral=True)
        match = rt.Match(
            match_id=rr_match_repo.new_match_id(),
            mode="duel",
            guild_id=guild.id,
            channel_id=self.channel_id,
            bet_base=self.bet,
            participant_ids=[self.uid_a, self.uid_b],
            stakes={self.uid_a: self.bet, self.uid_b: self.bet},
            invite_resolved=True,
            challenger_id=self.uid_a,
            opponent_id=self.uid_b,
            turn_uid=random.choice([self.uid_a, self.uid_b]),
        )
        match.message = self.message
        if not await match.fund({self.uid_a: self.bet, self.uid_b: self.bet}, interaction.id,
                                "俄羅斯輪盤重賽下注", "playing"):
            return await rt.interaction_send(interaction, "其中一方餘額不足或目前無法下注，雙方均未扣款。", ephemeral=True)
        self.started = True
        async with match.publishing():
            play_view = RrShootView(match)
            match.view = play_view
            disable_all(self)
            await interaction.edit_original_response(
                content=f"🔁 重賽開始！各 `{self.bet:,}` 東雲幣",
                embed=match.build_embed(),
                view=play_view,
            )
            await remember_message(match, interaction)
            await match.persist("playing")
            self.stop()

    @discord.ui.button(label="🔁 重賽", style=discord.ButtonStyle.primary)
    async def rematch(self, interaction: discord.Interaction, button: discord.ui.Button):
        rt = self.rt
        if interaction.user.id not in (self.uid_a, self.uid_b):
            return await interaction.response.send_message("這場重賽與你無關。", ephemeral=True)
        await rt.interaction_defer_if_needed(interaction, thinking=False)
        if not await allowed(rt.bot, interaction.user.id):
            return await rt.interaction_send(interaction, "❌ 你目前在黑名單中，無法進行遊戲。", ephemeral=True)
        if not rt.is_open():
            return await rt.interaction_send(interaction, "🚫 賭場或俄羅斯輪盤目前關閉中。", ephemeral=True)
        with active_game_action(rt.bot):
            async with self._callback_lock:
                if self.started or self.is_finished():
                    return await rt.interaction_send(interaction, "這場重賽已開始或已逾時。", ephemeral=True)
                busy = rr_match_repo.any_user_busy([self.uid_a, self.uid_b])
                if busy:
                    return await rt.interaction_send(interaction, busy_msg(busy), ephemeral=True)
                self.accepted.add(interaction.user.id)
                for uid in (self.uid_a, self.uid_b):
                    if rt.is_xiaomi(uid) and uid not in self.accepted:
                        if not await rt.xiaomi().top_up(self.bet, self.channel_id):
                            rt.schedule(rt.xiaomi().say(self.channel_id, "broke"))
                            return await rt.interaction_send(interaction, "小咪這次不接受重賽。", ephemeral=True)
                        self.accepted.add(uid)
                await self._try_start(interaction)

    async def on_timeout(self):
        async with self._callback_lock:
            if self.started:
                return
            self.started = True
            # 重賽逾時後只留下歷程按鈕，讓大家還能回顧這場
            if self.finished_match is not None:
                replacement: discord.ui.View = RrHistoryView(self.finished_match)
            else:
                disable_all(self)
                replacement = self
            await quiet_edit(self.message, view=replacement)
            self.stop()


class RrInviteView(RrView):
    def __init__(self, match):
        super().__init__(match, timeout=120)
        self.resolved = False
        self.add_item(DeclineReasonSelect(match))
        if self.rt.is_xiaomi(match.opponent_id) and not match.settled:
            self.rt.schedule(xiaomi_player.answer_invite(self))

    @discord.ui.button(label="接受", style=discord.ButtonStyle.success)
    @match_action
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        m = self.match
        rt = self.rt
        if interaction.user.id != m.opponent_id:
            return await rt.interaction_send(interaction, "這場對決不是邀請你的。", ephemeral=True)
        if self.resolved or m.settled:
            return await rt.interaction_defer_if_needed(interaction, thinking=False)
        if not await allowed(rt.bot, m.opponent_id):
            return await rt.interaction_send(interaction, "❌ 你目前在黑名單中，無法參與對決。", ephemeral=True)
        if not rt.is_xiaomi(m.opponent_id):
            await rt.ensure_user(m.opponent_id)
        next_turn = random.choice(m.participant_ids)
        candidate = m.to_payload()
        candidate.update(invite_resolved=True, turn_uid=next_turn)
        candidate["stakes"][str(m.opponent_id)] = m.bet_base
        if not await m.fund({m.opponent_id: m.bet_base}, interaction.id, "俄羅斯輪盤下注", "playing", candidate):
            return await rt.interaction_send(interaction,
                f"❌ 餘額不足，需要 `{m.bet_base:,}` 東雲幣才能接受。",
                ephemeral=True,
            )
        self.resolved = True
        m.invite_resolved = True
        m.stakes[int(m.opponent_id)] = m.bet_base
        m.turn_uid = next_turn
        disable_all(self)
        play_view = RrShootView(m)
        m.view = play_view
        await interaction.edit_original_response(content=None, embed=m.build_embed(interaction), view=play_view)
        await remember_message(m, interaction)
        await m.persist("playing")
        self.stop()

    @discord.ui.button(label="↩️ 撤回", style=discord.ButtonStyle.secondary)
    @match_action
    async def withdraw(self, interaction: discord.Interaction, button: discord.ui.Button):
        m = self.match
        rt = self.rt
        if interaction.user.id != m.challenger_id:
            return await rt.interaction_send(interaction, "只有發起人可以撤回這場邀請。", ephemeral=True)
        if self.resolved or m.settled:
            return await rt.interaction_defer_if_needed(interaction, thinking=False)
        self.resolved = True
        await m.refund_participants("俄羅斯輪盤邀請撤回退款", [m.challenger_id])
        disable_all(self)
        await interaction.edit_original_response(
            content=(
                f"↩️ <@{m.challenger_id}> 撤回了對 <@{m.opponent_id}> 的對決邀請，"
                f"已退回 `{m.bet_base:,}` 東雲幣。"
            ),
            embed=None,
            view=self,
        )
        self.stop()

    @match_action
    async def on_timeout(self):
        m = self.match
        if self.resolved or m.settled:
            return
        self.resolved = True
        await m.refund_participants("俄羅斯輪盤邀請逾時退款", [m.challenger_id])
        disable_all(self)
        await quiet_edit(
            m.message,
            content=f"⌛ <@{m.opponent_id}> 未回應邀請，<@{m.challenger_id}> 的 `{m.bet_base:,}` 已退回。",
            embed=None,
            view=self,
        )


class RrRoyaleLobbyView(RrView):
    def __init__(self, match):
        super().__init__(match, timeout=600)

    @discord.ui.button(label="✅ 加入", style=discord.ButtonStyle.success)
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
        rt = self.rt
        await rt.interaction_defer_if_needed(interaction, thinking=False)
        m = self.match
        with active_game_action(rt.bot):
            async with m.lock:
                if m.lobby_started or m.settled:
                    return await rt.interaction_send(interaction, "這場已開始或結束。", ephemeral=True)
                uid = interaction.user.id
                if uid == m.host_id:
                    return await rt.interaction_send(interaction, "主持人無需重複加入。", ephemeral=True)
                if uid in m.participant_ids:
                    return await rt.interaction_send(interaction, "你已經在名單裡。", ephemeral=True)
                if len(m.participant_ids) >= RR_ROYALE_MAX_PLAYERS:
                    return await rt.interaction_send(interaction, "名額已滿。", ephemeral=True)
                if rr_match_repo.user_active_match_id(uid):
                    return await rt.interaction_send(interaction, "你已有進行中的輪盤。", ephemeral=True)
                candidate = m.to_payload()
                candidate["participant_ids"] = [*m.participant_ids, uid]
                candidate["alive_ids"] = list(candidate["participant_ids"])
                candidate["stakes"][str(uid)] = m.bet_base
                if not await m.fund({uid: m.bet_base}, interaction.id, "俄羅斯輪盤淘汰賽入場", "lobby", candidate):
                    return await rt.interaction_send(interaction,
                        f"❌ 餘額不足，需要 `{m.bet_base:,}` 東雲幣。",
                        ephemeral=True,
                    )
                m.participant_ids.append(uid)
                m.stakes[uid] = m.bet_base
                m.alive_ids = list(m.participant_ids)
                await interaction.edit_original_response(embed=m.build_embed(interaction), view=self)
                await remember_message(m, interaction)
                await m.persist("lobby")

    @discord.ui.button(label="🤖 邀請小咪", style=discord.ButtonStyle.primary)
    async def invite_xiaomi(self, interaction: discord.Interaction, button: discord.ui.Button):
        rt = self.rt
        bot = rt.bot
        await rt.interaction_defer_if_needed(interaction, thinking=False)
        m = self.match
        if interaction.user.id != m.host_id:
            return await rt.interaction_send(interaction, "只有主持人可以邀請小咪。", ephemeral=True)
        if not await allowed(bot, interaction.user.id):
            return await rt.interaction_send(interaction, "❌ 你目前在黑名單中，無法操作。", ephemeral=True)
        if not rt.is_open():
            return await rt.interaction_send(interaction, "🚫 賭場或俄羅斯輪盤目前關閉中。", ephemeral=True)
        wallet = rt.xiaomi()
        if wallet is None or bot.user is None:
            return await rt.interaction_send(interaction, "小咪現在不能參加。", ephemeral=True)
        with active_game_action(bot):
            async with m.lock:
                if m.lobby_started or m.settled:
                    return await rt.interaction_send(interaction, "這場已開始或結束。", ephemeral=True)
                if bot.user.id in m.participant_ids:
                    return await rt.interaction_send(interaction, "小咪已經在名單裡了。", ephemeral=True)
                if len(m.participant_ids) >= RR_ROYALE_MAX_PLAYERS:
                    return await rt.interaction_send(interaction, "名額已滿。", ephemeral=True)
                if rr_match_repo.user_active_match_id(bot.user.id):
                    rt.schedule(wallet.say(m.channel_id, "busy"))
                    return await rt.interaction_send(interaction, "小咪正在別場對局中。", ephemeral=True)
                if not await wallet.top_up(m.bet_base, m.channel_id):
                    rt.schedule(wallet.say(m.channel_id, "broke"))
                    return await rt.interaction_send(interaction, "小咪這次不參加。", ephemeral=True)
                uid = bot.user.id
                candidate = m.to_payload()
                candidate["participant_ids"] = [*m.participant_ids, uid]
                candidate["alive_ids"] = list(candidate["participant_ids"])
                candidate["stakes"][str(uid)] = m.bet_base
                if not await m.fund({uid: m.bet_base}, interaction.id, "俄羅斯輪盤淘汰賽入場", "lobby", candidate):
                    return await rt.interaction_send(interaction, "小咪這次不參加。", ephemeral=True)
                m.participant_ids.append(uid)
                m.stakes[uid] = m.bet_base
                m.alive_ids = list(m.participant_ids)
                await interaction.edit_original_response(embed=m.build_embed(interaction), view=self)
                await remember_message(m, interaction)
                await m.persist("lobby")
        rt.schedule(wallet.say(m.channel_id, "join"))

    @discord.ui.button(label="🚪 退賽", style=discord.ButtonStyle.secondary)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        rt = self.rt
        await rt.interaction_defer_if_needed(interaction, thinking=False)
        m = self.match
        uid = interaction.user.id
        with active_game_action(rt.bot):
            async with m.lock:
                if m.lobby_started or m.settled:
                    return await rt.interaction_send(interaction, "這場已經開打了，無法退賽。", ephemeral=True)
                if uid == m.host_id:
                    return await rt.interaction_send(interaction,
                        "你是主持人，請改用 **🧹 解散** 解除組隊（會退款給所有人）。",
                        ephemeral=True,
                    )
                if uid not in m.participant_ids:
                    return await rt.interaction_send(interaction, "你不在這場的名單裡。", ephemeral=True)
                refund = m.remove_participant(uid)
                await m.settle_event(match_id=m.match_id, event_key=f"leave:{interaction.id}",
                    credits={uid: refund}, results={}, reason="俄羅斯輪盤淘汰賽退賽退款",
                    payload=m.to_payload(), finished=False, next_phase="lobby")
                await interaction.edit_original_response(embed=m.build_embed(interaction), view=self)
                await remember_message(m, interaction)
        await interaction.followup.send(f"🚪 已退出這場淘汰賽，退回 `{refund:,}` 東雲幣。", ephemeral=True)

    @discord.ui.button(label="🧹 解散", style=discord.ButtonStyle.secondary)
    async def disband(self, interaction: discord.Interaction, button: discord.ui.Button):
        rt = self.rt
        await rt.interaction_defer_if_needed(interaction, thinking=False)
        m = self.match
        with active_game_action(rt.bot):
            async with m.lock:
                if m.lobby_started or m.settled:
                    return await rt.interaction_send(interaction, "這場已開始或結束。", ephemeral=True)
                if interaction.user.id != m.host_id:
                    return await rt.interaction_send(interaction, "只有主持人可以解散這場淘汰賽。", ephemeral=True)
                refunded = list(m.participant_ids)
                total = m.pot
                await m.refund_participants("俄羅斯輪盤淘汰賽解散退款", refunded)
                disable_all(self)
                await interaction.edit_original_response(
                    content=(
                        f"🧹 <@{m.host_id}> 解散了淘汰賽，"
                        f"已退回共 `{total:,}` 東雲幣給 {len(refunded)} 位玩家。"
                    ),
                    embed=None,
                    view=self,
                )
        self.stop()

    @discord.ui.button(label="🚀 開始", style=discord.ButtonStyle.danger)
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button):
        rt = self.rt
        await rt.interaction_defer_if_needed(interaction, thinking=False)
        m = self.match
        with active_game_action(rt.bot):
            async with m.lock:
                if m.lobby_started or m.settled:
                    return await rt.interaction_send(interaction, "這場已開始或結束。", ephemeral=True)
                if interaction.user.id != m.host_id:
                    return await rt.interaction_send(interaction, "只有主持人可以開始。", ephemeral=True)
                if len(m.participant_ids) < RR_ROYALE_MIN_PLAYERS:
                    return await rt.interaction_send(
                        interaction,
                        f"至少需要 {RR_ROYALE_MIN_PLAYERS} 人才能開始。",
                        ephemeral=True,
                    )
                m.lobby_started = True
                m.configure_royale_gun()
                m.turn_uid = random.choice(m.alive_ids)
                play_view = RrShootView(m)
                m.view = play_view
                bullet_count = len(m.bullet_positions)
                await interaction.edit_original_response(
                    content=(
                        f"🚀 淘汰賽開始！共 {len(m.participant_ids)} 人｜"
                        f"**{m.chambers}** 膛 **{bullet_count}** 彈"
                    ),
                    embed=m.build_embed(interaction),
                    view=play_view,
                )
                await remember_message(m, interaction)
                await m.persist("playing")
        self.stop()

    async def on_timeout(self):
        m = self.match
        with active_game_action(self.rt.bot):
            try:
                async with m.lock:
                    if m.settled or m.lobby_started:
                        return
                    await m.refund_participants("俄羅斯輪盤淘汰賽報名逾時退款", m.participant_ids)
                    disable_all(self)
                    await quiet_edit(m.message, content="⌛ 淘汰賽報名逾時，已退款。", embed=None, view=self)
            except Exception:
                m.request_restore()
                raise


class RrShootView(RrView):
    def __init__(self, match):
        super().__init__(match, timeout=180)
        self.add_item(RrHistoryButton(match))
        xiaomi_player.maybe_act(self)

    async def _finish_royale_hit(self, interaction: discord.Interaction, loser_uid: int):
        m = self.match
        m.history.append(f"💥 第 {m.trigger_index + 1} 發 — <@{loser_uid}> 中彈！")
        winner_uid = m.apply_royale_elimination(loser_uid)
        disable_all(self)
        if winner_uid:
            await m.payout_royale(loser_uid, winner_uid)
            await interaction.edit_original_response(
                embed=m.build_embed(finished=True, loser_uid=loser_uid, winner_uid=winner_uid),
                view=RrHistoryView(m),
            )
            self.stop()
            return
        m.trigger_index += 1
        await m.payout_royale(loser_uid, None)
        play_view = RrShootView(m)
        m.view = play_view
        await interaction.edit_original_response(embed=m.build_embed(interaction), view=play_view)
        await remember_message(m, interaction)
        self.stop()

    async def _fire(self, interaction: discord.Interaction) -> None:
        m = self.match
        rt = self.rt
        if m.settled:
            await rt.interaction_send(interaction, "對決已結束。", ephemeral=True)
            return
        if interaction.user.id != m.turn_uid:
            return await rt.interaction_send(interaction, f"現在輪到 <@{m.turn_uid}>。", ephemeral=True)
        m.ensure_chambers_for_royale()
        actor_uid = interaction.user.id
        if m.trigger_index in m.bullet_positions:
            if m.mode == "duel":
                m.history.append(f"💥 第 {m.trigger_index + 1} 發 — <@{actor_uid}> 中彈！")
                await finish_duel(self, actor_uid, interaction.edit_original_response)
                return
            await self._finish_royale_hit(interaction, actor_uid)
            return

        m.history.append(f"😮‍💨 第 {m.trigger_index + 1} 發 — <@{actor_uid}> 空膛")
        m.trigger_index += 1
        choice_view = RrChoiceView(m)
        m.view = choice_view
        await interaction.edit_original_response(
            embed=m.build_embed(interaction, awaiting_choice=True),
            view=choice_view,
        )
        await remember_message(m, interaction)
        await m.persist("choice")
        self.stop()

    @discord.ui.button(label="🔫 扣扳機", style=discord.ButtonStyle.danger)
    @match_action
    async def pull_trigger(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._fire(interaction)

    @discord.ui.button(label="💰 加注跳過（每局一次）", style=discord.ButtonStyle.primary)
    @match_action
    async def raise_skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Pay one more base bet into the pot to pass this turn without pulling the trigger."""
        m = self.match
        rt = self.rt
        uid = interaction.user.id
        if m.settled:
            return await rt.interaction_send(interaction, "對決已結束。", ephemeral=True)
        if uid != m.turn_uid:
            return await rt.interaction_send(interaction, f"現在輪到 <@{m.turn_uid}>。", ephemeral=True)
        if not m.can_raise_skip(uid):
            return await rt.interaction_send(interaction, "這局你已經用過加注跳過了。", ephemeral=True)
        next_uid = m.next_turn_uid(uid)
        note = f"💰 <@{uid}> 加注 `{m.bet_base:,}`，跳過這一輪"
        candidate = m.to_payload()
        candidate["stakes"][str(uid)] = m.stake_of(uid) + m.bet_base
        candidate["raised_ids"] = [*m.raised_ids, uid]
        candidate["turn_uid"] = next_uid
        candidate["history"] = [*m.history, note]
        if not await m.fund({uid: m.bet_base}, interaction.id, "俄羅斯輪盤加注", "playing", candidate):
            return await rt.interaction_send(interaction,
                f"❌ 餘額不足，加注需要 `{m.bet_base:,}` 東雲幣。", ephemeral=True)
        # The checkpoint above already holds this state.
        m.stakes[uid] = m.stake_of(uid) + m.bet_base
        m.raised_ids.append(uid)
        m.turn_uid = next_uid
        m.history.append(note)
        shoot_view = RrShootView(m)
        m.view = shoot_view
        await interaction.edit_original_response(embed=m.build_embed(interaction), view=shoot_view)
        await remember_message(m, interaction)
        self.stop()

    @match_action
    async def on_timeout(self):
        await finish_turn_timeout(self, reason="逾時未扣扳機")


class RrChoiceView(RrView):
    def __init__(self, match):
        super().__init__(match, timeout=180)
        self.add_item(RrHistoryButton(match))
        xiaomi_player.maybe_act(self)

    async def _check_turn(self, interaction: discord.Interaction) -> bool:
        m = self.match
        if m.settled:
            await self.rt.interaction_send(interaction, "對決已結束。", ephemeral=True)
            return False
        if interaction.user.id != m.turn_uid:
            await self.rt.interaction_send(interaction, f"請由 <@{m.turn_uid}> 決定。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="🔫 繼續射", style=discord.ButtonStyle.danger)
    @match_action
    async def continue_shoot(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_turn(interaction):
            return
        m = self.match
        shoot_view = RrShootView(m)
        m.view = shoot_view
        self.stop()
        await shoot_view._fire(interaction)

    @discord.ui.button(label="🛑 停手換人", style=discord.ButtonStyle.secondary)
    @match_action
    async def pass_turn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_turn(interaction):
            return
        m = self.match
        m.history.append(f"🛑 <@{interaction.user.id}> 停手換人")
        if m.mode == "duel":
            m.turn_uid = m.other_uid_duel(m.turn_uid)
        else:
            m.turn_uid = m.next_alive_uid(m.turn_uid)
        shoot_view = RrShootView(m)
        m.view = shoot_view
        await interaction.edit_original_response(embed=m.build_embed(interaction), view=shoot_view)
        await remember_message(m, interaction)
        await m.persist("playing")
        self.stop()

    @match_action
    async def on_timeout(self):
        await finish_turn_timeout(self, reason="逾時未選擇（視同落敗）")
