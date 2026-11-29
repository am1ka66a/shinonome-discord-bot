import asyncio
import contextlib
import logging
import random
import time
import typing
from types import SimpleNamespace
from bot_modules.runtime.policy import allowed
from bot_modules.maintenance import active_game_action
from functools import wraps

import discord
from discord import app_commands

from bot_modules.games.roulette import (
    RouletteState, hit_probability, RR_ROYALE_MIN_PLAYERS, RR_ROYALE_MAX_PLAYERS,
    RR_ROYALE_BASE_PLAYERS, RR_ROYALE_CHAMBERS_PER_EXTRA_PLAYER,
)
from bot_modules.ui import roulette as roulette_ui
from bot_modules import rr_match_repo
from bot_modules.db import is_transient_db_error

DECLINE_REASONS = (
    "好了啦 你愛肛交",
    "不跟菜雞打",
    "老子沒錢",
    "這裡不是林口",
)


def register_russian_roulette_commands(bot, ctx: typing.Dict[str, typing.Any]) -> None:
    FEATURE_TOGGLES = ctx["FEATURE_TOGGLES"]
    get_is_event_active = ctx["get_is_event_active"]
    COINFLIP_MIN_BET = ctx["COINFLIP_MIN_BET"]
    COINFLIP_MAX_BET = ctx["COINFLIP_MAX_BET"]
    RUSSIAN_ROULETTE_CHAMBERS = ctx["RUSSIAN_ROULETTE_CHAMBERS"]
    ensure_user_exists_async = ctx["ensure_user_exists_async"]
    interaction_send = ctx["interaction_send"]
    interaction_defer_if_needed = ctx["interaction_defer_if_needed"]
    fetch_rr_stats_async = ctx["fetch_rr_stats_async"]
    fetch_rr_leaderboard_async = ctx["fetch_rr_leaderboard_async"]
    fetch_rr_rate_leaderboard_async = ctx["fetch_rr_rate_leaderboard_async"]
    save_rr_match_async = ctx["save_rr_match_async"]
    delete_rr_match_async = ctx["delete_rr_match_async"]
    fetch_active_rr_matches_async = ctx["fetch_active_rr_matches_async"]
    resolve_slash_target = ctx["resolve_slash_target"]

    class RrView(discord.ui.View):
        async def on_error(self, interaction, error, item):
            match = getattr(self, "match", None)
            if match is not None and not match.settled:
                match.request_restore()
            logging.getLogger("shinonome_bot").error("輪盤互動失敗 interaction=%s: %s",interaction.id,error,
                exc_info=(type(error),error,error.__traceback__))
            try:
                await interaction_send(interaction,
                    f"對局處理暫時未能完成，請先查詢結果；系統會恢復待處理狀態。參考編號：`{interaction.id}`",ephemeral=True)
            except discord.HTTPException:
                pass

    def match_action(callback):
        @wraps(callback)
        async def guarded(self, *args, **kwargs):
            m = self.match
            interaction = args[0] if args else None
            if interaction is not None:
                await interaction_defer_if_needed(interaction, thinking=False)
            with active_game_action(bot):
                try:
                    return await locked_action(self, interaction, m, callback, args, kwargs)
                except Exception:
                    # Includes timeouts and Discord edit failures after an in-memory
                    # phase change. Resume from the saved state, never a dead view.
                    m.request_restore()
                    raise
        return guarded

    async def locked_action(self, interaction, m, callback, args, kwargs):
        async with m.lock:
            # Ignore queued callbacks from an earlier phase of the match.
            view = self.view if isinstance(self, discord.ui.Select) else self
            if m.view is not None and m.view is not view:
                if interaction is not None:
                    await interaction_send(interaction, "畫面已更新，請使用目前的按鈕。", ephemeral=True)
                return
            return await callback(self, *args, **kwargs)


    def _busy_msg(uid: int) -> str:
        return f"<@{uid}> 已有進行中的俄羅斯輪盤，請先完成或等待該場結束。"

    # ---- 小咪 as a player: she presses the same buttons players press. ----
    def _xiaomi():
        return getattr(bot, "xiaomi", None)

    def _is_xiaomi(uid) -> bool:
        wallet = _xiaomi()
        return uid is not None and wallet is not None and wallet.is_xiaomi(uid)

    async def _ignore(*args, **kwargs):
        return None

    class XiaomiInteraction:
        """Stands in for a button click by 小咪; replies go nowhere, edits go to the match message."""

        def __init__(self, match):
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

    async def _xiaomi_press(view, name: str) -> None:
        try:
            await getattr(type(view), name)(view, XiaomiInteraction(view.match), None)
        except Exception:
            logging.getLogger("shinonome_bot").exception("小咪操作輪盤失敗 match=%s action=%s", view.match.match_id, name)

    def _schedule(coro) -> None:
        task = asyncio.create_task(coro)
        _xiaomi_tasks.add(task)
        task.add_done_callback(_xiaomi_tasks.discard)

    _xiaomi_tasks: typing.Set[asyncio.Task] = set()

    async def _xiaomi_turn(view) -> None:
        """Pull the trigger, or spend her one paid skip when the next shot is 50% or worse."""
        await asyncio.sleep(random.uniform(2.5, 4.5))
        m = view.match
        if m.settled or m.view is not view or not _is_xiaomi(m.turn_uid):
            return
        prob = hit_probability(m.remaining_chambers, m.remaining_bullets())
        if isinstance(view, RrChoiceView):
            # A blank was just fired: passing is free, so mostly pass; sometimes push her luck.
            name = "continue_shoot" if prob <= 20 and random.random() < 0.3 else "pass_turn"
            return await _xiaomi_press(view, name)
        if prob >= 50 and m.can_raise_skip(m.turn_uid) and await _xiaomi().top_up(m.bet_base):
            await _xiaomi_press(view, "raise_skip")
            if bot.user.id in m.raised_ids:
                await _xiaomi().say(m.channel_id, "raise_skip")
            return
        await _xiaomi_press(view, "pull_trigger")

    def _xiaomi_maybe_act(view) -> None:
        m = view.match
        if not m.settled and _is_xiaomi(m.turn_uid):
            _schedule(_xiaomi_turn(view))

    async def _xiaomi_answer_invite(view) -> None:
        """Accept a duel aimed at 小咪, funded by the owner, or turn it down if he is short."""
        await asyncio.sleep(random.uniform(1.5, 3))
        m = view.match
        if view.resolved or m.settled:
            return
        if await _xiaomi().top_up(m.bet_base):
            await _xiaomi_press(view, "accept")
            if view.resolved and not m.settled:
                await _xiaomi().say(m.channel_id, "accept")
                return
        async with m.lock:
            if view.resolved or m.settled:
                return
            view.resolved = True
            await m.refund_participants("俄羅斯輪盤取消退款", [m.challenger_id])
            for child in view.children:
                child.disabled = True
            if m.message is not None:
                with contextlib.suppress(Exception):
                    await m.message.edit(
                        content=f"❌ <@{m.opponent_id}> 沒有接受對決，已退回 `{m.bet_base:,}` 東雲幣。",
                        embed=None, view=view)
        view.stop()
        await _xiaomi().say(m.channel_id, "broke")

    class RrMatch(RouletteState):
        default_chambers = RUSSIAN_ROULETTE_CHAMBERS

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
            self.settled = True
            if self.view is not None:
                self.view.stop()
            recovered_matches.discard(self.match_id)
            restore_requests[self.match_id] = restore_requests.get(self.match_id,0)+1
            bot._rr_recovered = False

        @contextlib.asynccontextmanager
        async def publishing(self):
            try:
                async with self.lock:
                    yield
            except BaseException:
                self.request_restore()
                raise

        async def fund(self, charges, interaction_id, reason, phase, payload=None):
            for uid in charges:
                if not await allowed(bot,uid):
                    return False
                await ensure_user_exists_async(uid,50000)
            try:
                async with recovery_lock:
                    funded = await asyncio.to_thread(rr_match_repo.fund_match_sync,charges=charges,
                        event_key=str(interaction_id),reason=reason,match_id=self.match_id,
                        guild_id=self.guild_id,channel_id=self.channel_id,
                        message_id=self.message.id if self.message else None,mode=self.mode,
                        phase=phase,payload=payload or self.to_payload())
                    if funded:
                        recovered_matches.add(self.match_id)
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
                        recovered_matches.discard(self.match_id)
                    return applied
                except Exception as error:
                    if not is_transient_db_error(error):
                        raise
                    failures += 1
                    if failures == 1:
                        logging.getLogger("shinonome_bot").warning("輪盤結算暫時失敗，保留結果並自動重試 match=%s", self.match_id)
                    await asyncio.sleep(delay)
                    delay = min(delay*2,30)

        async def persist(self, phase: str) -> None:
            # 結算後才落盤會留下幽靈對局，把玩家永久卡在「進行中」
            if self.settled:
                return
            msg_id = self.message.id if self.message else None
            try:
                await save_rr_match_async(
                    match_id=self.match_id,
                    guild_id=self.guild_id,
                    channel_id=self.channel_id,
                    message_id=msg_id,
                    mode=self.mode,
                    phase=phase,
                    payload=self.to_payload(),
                )
            except Exception:
                self.request_restore()
                raise


        async def clear_persist(self) -> None:
            await delete_rr_match_async(self.match_id, self.to_payload())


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
            """小咪 says her line when she wins or is knocked out; her money goes home when the match ends."""
            wallet = _xiaomi()
            if wallet is None or not any(_is_xiaomi(uid) for uid in self.participant_ids):
                return
            if _is_xiaomi(winner_uid):
                if loser_uid == wallet.owner_id:
                    _schedule(wallet.say(self.channel_id, "win_owner"))
                else:
                    _schedule(wallet.say(self.channel_id, "win", loser=f"<@{loser_uid}>"))
            elif _is_xiaomi(loser_uid):
                _schedule(wallet.say(self.channel_id, "lose_owner" if winner_uid == wallet.owner_id else "lose"))
            if finished:
                wallet.sweep_soon(self.channel_id)


        async def settle_duel(self, loser_uid: int) -> int:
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


    async def _finish_turn_timeout(view: discord.ui.View, *, reason: str) -> None:
        m: RrMatch = view.match  # type: ignore[attr-defined]
        if m.settled:
            return
        actor_uid = int(m.turn_uid or 0)
        m.history.append(f"⌛ <@{actor_uid}> {reason}")
        if m.mode == "duel":
            await m.settle_duel(actor_uid)
            rematch_view = RrRematchView(
                m.guild_id, m.channel_id, m.participant_ids[0], m.participant_ids[1], m.bet_base, match=m
            )
            rematch_view.message = m.message
            for child in view.children:
                child.disabled = True
            try:
                if m.message:
                    await m.message.edit(
                        content=None,
                        embed=m.build_embed(finished=True, loser_uid=actor_uid, timeout_loss=True),
                        view=rematch_view,
                    )
            except Exception:
                pass
        else:
            winner_uid = await m.eliminate_royale(actor_uid, timeout=True)
            for child in view.children:
                child.disabled = True
            try:
                if m.message:
                    if winner_uid:
                        await m.message.edit(
                            content=None,
                            embed=m.build_embed(finished=True, loser_uid=actor_uid, winner_uid=winner_uid, timeout_loss=True),
                            view=RrHistoryView(m),
                        )
                    else:
                        play_view = RrShootView(m)
                        m.view = play_view
                        await m.message.edit(embed=m.build_embed(), view=play_view)
                        await m.persist("playing")
            except Exception:
                pass
        view.stop()

    class RrHistoryButton(discord.ui.Button):
        """任何人都能點，機器人以私人訊息把完整歷程送給點的人。"""

        def __init__(self, match: "RrMatch", *, row: typing.Optional[int] = None):
            super().__init__(label="📜 歷程", style=discord.ButtonStyle.secondary, row=row)
            self.match = match

        async def callback(self, interaction: discord.Interaction):
            await interaction.response.send_message(
                embed=self.match.build_history_embed(),
                ephemeral=True,
            )

    class RrHistoryView(RrView):
        """對局結束後留在訊息上的歷程按鈕。"""

        def __init__(self, match: "RrMatch"):
            super().__init__(timeout=1800)
            self.match = match
            self.add_item(RrHistoryButton(match))

        async def on_timeout(self):
            for child in self.children:
                child.disabled = True
            try:
                if self.match.message:
                    await self.match.message.edit(view=self)
            except Exception:
                pass

    class DeclineReasonSelect(discord.ui.Select):
        def __init__(self, match: RrMatch):
            self.match = match
            options = [
                discord.SelectOption(label=reason, value=reason)
                for reason in DECLINE_REASONS
            ]
            super().__init__(
                placeholder="拒絕並選理由…",
                options=options,
                min_values=1,
                max_values=1,
            )

        @match_action
        async def callback(self, interaction: discord.Interaction):
            m = self.match
            view: RrInviteView = self.view  # type: ignore[assignment]
            if interaction.user.id != m.opponent_id:
                return await interaction_send(interaction, "這場對決不是邀請你的。", ephemeral=True)
            if view.resolved or m.settled:
                return await interaction_defer_if_needed(interaction, thinking=False)
            view.resolved = True
            reason = self.values[0]
            await m.refund_participants("俄羅斯輪盤取消退款", [m.challenger_id])
            for child in view.children:
                child.disabled = True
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
        def __init__(
            self,
            guild_id: int,
            channel_id: int,
            uid_a: int,
            uid_b: int,
            bet: int,
            *,
            match: typing.Optional["RrMatch"] = None,
        ):
            super().__init__(timeout=120)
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
            if self.started:
                return await interaction_send(interaction, "重賽已經開始。", ephemeral=True)
            if self.accepted != {self.uid_a, self.uid_b}:
                await interaction_send(interaction,
                    f"重賽確認：`{len(self.accepted)}/2`（需雙方都按 🔁 重賽）",
                    ephemeral=True,
                )
                return
            busy = rr_match_repo.any_user_busy([self.uid_a, self.uid_b])
            if busy:
                return await interaction_send(interaction, _busy_msg(busy), ephemeral=True)
            guild = interaction.guild or bot.get_guild(self.guild_id)
            if not guild:
                return await interaction_send(interaction, "無法取得伺服器。", ephemeral=True)
            match_id = rr_match_repo.new_match_id()
            match = RrMatch(
                match_id=match_id,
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
            if not await match.fund({self.uid_a:self.bet,self.uid_b:self.bet},interaction.id,
                                    "俄羅斯輪盤重賽下注","playing"):
                return await interaction_send(interaction,"其中一方餘額不足或目前無法下注，雙方均未扣款。",ephemeral=True)
            self.started = True
            async with match.publishing():
                play_view = RrShootView(match)
                match.view = play_view
                for child in self.children:
                    child.disabled = True
                await interaction.edit_original_response(
                    content=f"🔁 重賽開始！各 `{self.bet:,}` 東雲幣",
                    embed=match.build_embed(),
                    view=play_view,
                )
                try:
                    match.message = await interaction.original_response()
                except Exception:
                    pass
                await match.persist("playing")
                self.stop()

        @discord.ui.button(label="🔁 重賽", style=discord.ButtonStyle.primary)
        async def rematch(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.user.id not in (self.uid_a, self.uid_b):
                return await interaction.response.send_message("這場重賽與你無關。", ephemeral=True)
            await interaction_defer_if_needed(interaction, thinking=False)
            async with self._callback_lock:
                self.accepted.add(interaction.user.id)
                for uid in (self.uid_a, self.uid_b):
                    if _is_xiaomi(uid) and uid not in self.accepted:
                        if not await _xiaomi().top_up(self.bet):
                            _schedule(_xiaomi().say(self.channel_id, "broke"))
                            return await interaction_send(interaction, "小咪這次不接受重賽。", ephemeral=True)
                        self.accepted.add(uid)
                await self._try_start(interaction)

        async def on_timeout(self):
            # 重賽逾時後只留下歷程按鈕，讓大家還能回顧這場
            if self.finished_match is not None:
                replacement: discord.ui.View = RrHistoryView(self.finished_match)
            else:
                for child in self.children:
                    child.disabled = True
                replacement = self
            try:
                if self.message:
                    await self.message.edit(view=replacement)
            except Exception:
                pass
            self.stop()

    class RrInviteView(RrView):
        def __init__(self, match: RrMatch):
            super().__init__(timeout=120)
            self.match = match
            self.resolved = False
            self.add_item(DeclineReasonSelect(match))
            if _is_xiaomi(match.opponent_id) and not match.settled:
                _schedule(_xiaomi_answer_invite(self))

        @discord.ui.button(label="接受", style=discord.ButtonStyle.success)
        @match_action
        async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
            m = self.match
            if interaction.user.id != m.opponent_id:
                return await interaction_send(interaction, "這場對決不是邀請你的。", ephemeral=True)
            if self.resolved or m.settled:
                return await interaction_defer_if_needed(interaction, thinking=False)
            next_turn = random.choice(m.participant_ids)
            candidate = m.to_payload()
            candidate.update(invite_resolved=True,turn_uid=next_turn)
            candidate["stakes"][str(m.opponent_id)] = m.bet_base
            if not await m.fund({m.opponent_id:m.bet_base},interaction.id,"俄羅斯輪盤下注","playing",candidate):
                return await interaction_send(interaction,
                    f"❌ 餘額不足，需要 `{m.bet_base:,}` 東雲幣才能接受。",
                    ephemeral=True,
                )
            self.resolved = True
            m.invite_resolved = True
            m.stakes[int(m.opponent_id)] = m.bet_base
            m.turn_uid = next_turn
            for child in self.children:
                child.disabled = True
            play_view = RrShootView(m)
            m.view = play_view
            await interaction.edit_original_response(
                content=None,
                embed=m.build_embed(interaction),
                view=play_view,
            )
            try:
                m.message = await interaction.original_response()
            except Exception:
                pass
            await m.persist("playing")
            self.stop()

        @discord.ui.button(label="↩️ 撤回", style=discord.ButtonStyle.secondary)
        @match_action
        async def withdraw(self, interaction: discord.Interaction, button: discord.ui.Button):
            m = self.match
            if interaction.user.id != m.challenger_id:
                return await interaction_send(interaction,
                    "只有發起人可以撤回這場邀請。",
                    ephemeral=True,
                )
            if self.resolved or m.settled:
                return await interaction_defer_if_needed(interaction, thinking=False)
            self.resolved = True
            for child in self.children:
                child.disabled = True
            await interaction.edit_original_response(
                content=(
                    f"↩️ <@{m.challenger_id}> 撤回了對 <@{m.opponent_id}> 的對決邀請，"
                    f"已退回 `{m.bet_base:,}` 東雲幣。"
                ),
                embed=None,
                view=self,
            )
            await m.refund_participants("俄羅斯輪盤邀請撤回退款", [m.challenger_id])
            self.stop()

        @match_action
        async def on_timeout(self):
            m = self.match
            if self.resolved or m.settled:
                return
            self.resolved = True
            await m.refund_participants("俄羅斯輪盤邀請逾時退款", [m.challenger_id])
            for child in self.children:
                child.disabled = True
            try:
                if m.message:
                    await m.message.edit(
                        content=(
                            f"⌛ <@{m.opponent_id}> 未回應邀請，"
                            f"<@{m.challenger_id}> 的 `{m.bet_base:,}` 已退回。"
                        ),
                        embed=None,
                        view=self,
                    )
            except Exception:
                pass

    class RrRoyaleLobbyView(RrView):
        def __init__(self, match: RrMatch):
            super().__init__(timeout=600)
            self.match = match

        @discord.ui.button(label="✅ 加入", style=discord.ButtonStyle.success)
        async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction_defer_if_needed(interaction, thinking=False)
            m = self.match
            async with m.lock:
                if m.lobby_started or m.settled:
                    return await interaction_send(interaction, "這場已開始或結束。", ephemeral=True)
                uid = interaction.user.id
                if uid == m.host_id:
                    return await interaction_send(interaction, "主持人無需重複加入。", ephemeral=True)
                if uid in m.participant_ids:
                    return await interaction_send(interaction, "你已經在名單裡。", ephemeral=True)
                if len(m.participant_ids) >= RR_ROYALE_MAX_PLAYERS:
                    return await interaction_send(interaction, "名額已滿。", ephemeral=True)
                if rr_match_repo.user_active_match_id(uid):
                    return await interaction_send(interaction, "你已有進行中的輪盤。", ephemeral=True)
                candidate = m.to_payload()
                candidate["participant_ids"] = [*m.participant_ids,uid]
                candidate["alive_ids"] = list(candidate["participant_ids"])
                candidate["stakes"][str(uid)] = m.bet_base
                if not await m.fund({uid:m.bet_base},interaction.id,"俄羅斯輪盤淘汰賽入場","lobby",candidate):
                    return await interaction_send(interaction,
                        f"❌ 餘額不足，需要 `{m.bet_base:,}` 東雲幣。",
                        ephemeral=True,
                    )
                m.participant_ids.append(uid)
                m.stakes[uid] = m.bet_base
                m.alive_ids = list(m.participant_ids)
                await interaction.edit_original_response(embed=m.build_embed(interaction), view=self)
                try:
                    m.message = await interaction.original_response()
                except Exception:
                    pass
                await m.persist("lobby")

        @discord.ui.button(label="🤖 邀請小咪", style=discord.ButtonStyle.primary)
        async def invite_xiaomi(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction_defer_if_needed(interaction, thinking=False)
            m = self.match
            wallet = _xiaomi()
            if wallet is None or bot.user is None:
                return await interaction_send(interaction, "小咪現在不能參加。", ephemeral=True)
            if bot.user.id in m.participant_ids:
                return await interaction_send(interaction, "小咪已經在名單裡了。", ephemeral=True)
            if m.lobby_started or m.settled:
                return await interaction_send(interaction, "這場已開始或結束。", ephemeral=True)
            if rr_match_repo.user_active_match_id(bot.user.id):
                _schedule(wallet.say(m.channel_id, "busy"))
                return await interaction_send(interaction, "小咪正在別場對局中。", ephemeral=True)
            if not await wallet.top_up(m.bet_base):
                _schedule(wallet.say(m.channel_id, "broke"))
                return await interaction_send(interaction, "小咪這次不參加。", ephemeral=True)
            await type(self).join(self, XiaomiInteraction(m), None)
            if bot.user.id in m.participant_ids:
                _schedule(wallet.say(m.channel_id, "join"))
            else:
                wallet.sweep_soon(m.channel_id)

        @discord.ui.button(label="🚪 退賽", style=discord.ButtonStyle.secondary)
        async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction_defer_if_needed(interaction, thinking=False)
            m = self.match
            uid = interaction.user.id
            async with m.lock:
                if m.lobby_started or m.settled:
                    return await interaction_send(interaction,
                        "這場已經開打了，無法退賽。",
                        ephemeral=True,
                    )
                if uid == m.host_id:
                    return await interaction_send(interaction,
                        "你是主持人，請改用 **🧹 解散** 解除組隊（會退款給所有人）。",
                        ephemeral=True,
                    )
                if uid not in m.participant_ids:
                    return await interaction_send(interaction, "你不在這場的名單裡。", ephemeral=True)
                refund = m.remove_participant(uid)
                await m.settle_event(match_id=m.match_id,event_key=f"leave:{interaction.id}",
                    credits={uid:refund},results={},reason="俄羅斯輪盤淘汰賽退賽退款",
                    payload=m.to_payload(),finished=False,next_phase="lobby")
                await interaction.edit_original_response(embed=m.build_embed(interaction), view=self)
                try:
                    m.message = await interaction.original_response()
                except Exception:
                    pass
            await interaction.followup.send(
                f"🚪 已退出這場淘汰賽，退回 `{refund:,}` 東雲幣。",
                ephemeral=True,
            )

        @discord.ui.button(label="🧹 解散", style=discord.ButtonStyle.secondary)
        async def disband(self, interaction: discord.Interaction, button: discord.ui.Button):
            m = self.match
            async with m.lock:
                if m.lobby_started or m.settled:
                    return await interaction.response.send_message("這場已開始或結束。", ephemeral=True)
                if interaction.user.id != m.host_id:
                    return await interaction.response.send_message(
                        "只有主持人可以解散這場淘汰賽。",
                        ephemeral=True,
                    )
                refunded = list(m.participant_ids)
                total = m.pot
                for child in self.children:
                    child.disabled = True
                await interaction.response.edit_message(
                    content=(
                        f"🧹 <@{m.host_id}> 解散了淘汰賽，"
                        f"已退回共 `{total:,}` 東雲幣給 {len(refunded)} 位玩家。"
                    ),
                    embed=None,
                    view=self,
                )
                await m.refund_participants("俄羅斯輪盤淘汰賽解散退款", refunded)
            self.stop()

        @discord.ui.button(label="🚀 開始", style=discord.ButtonStyle.danger)
        async def start(self, interaction: discord.Interaction, button: discord.ui.Button):
            m = self.match
            async with m.lock:
                if m.lobby_started or m.settled:
                    return await interaction.response.send_message("這場已開始或結束。", ephemeral=True)
                if interaction.user.id != m.host_id:
                    return await interaction.response.send_message("只有主持人可以開始。", ephemeral=True)
                if len(m.participant_ids) < RR_ROYALE_MIN_PLAYERS:
                    return await interaction.response.send_message(
                        f"至少需要 {RR_ROYALE_MIN_PLAYERS} 人才能開始。",
                        ephemeral=True,
                    )
                m.lobby_started = True
                m.configure_royale_gun()
                m.turn_uid = random.choice(m.alive_ids)
                play_view = RrShootView(m)
                m.view = play_view
                bullet_count = len(m.bullet_positions)
                await interaction.response.edit_message(
                    content=(
                        f"🚀 淘汰賽開始！共 {len(m.participant_ids)} 人｜"
                        f"**{m.chambers}** 膛 **{bullet_count}** 彈"
                    ),
                    embed=m.build_embed(interaction),
                    view=play_view,
                )
                try:
                    m.message = await interaction.original_response()
                except Exception:
                    pass
                await m.persist("playing")
            self.stop()

        async def on_timeout(self):
            m = self.match
            async with m.lock:
                if m.settled or m.lobby_started:
                    return
                await m.refund_participants("俄羅斯輪盤淘汰賽報名逾時退款", m.participant_ids)
                for child in self.children:
                    child.disabled = True
                try:
                    if m.message:
                        await m.message.edit(content="⌛ 淘汰賽報名逾時，已退款。", embed=None, view=self)
                except Exception:
                    pass

    class RrShootView(RrView):
        def __init__(self, match: RrMatch):
            super().__init__(timeout=180)
            self.match = match
            self.add_item(RrHistoryButton(match))
            _xiaomi_maybe_act(self)

        async def _finish_duel(self, interaction: discord.Interaction, loser_uid: int, *, timeout: bool = False):
            m = self.match
            winner_uid = m.other_uid_duel(loser_uid)
            owns_payout = m.mark_settled()
            if owns_payout:
                await m.payout_duel(loser_uid, winner_uid)
            rematch_view = RrRematchView(
                m.guild_id, m.channel_id, m.participant_ids[0], m.participant_ids[1], m.bet_base, match=m
            )
            rematch_view.message = m.message
            for child in self.children:
                child.disabled = True
            await interaction.edit_original_response(
                embed=m.build_embed(finished=True, loser_uid=loser_uid, timeout_loss=timeout),
                view=rematch_view,
            )
            self.stop()

        async def _finish_royale_hit(self, interaction: discord.Interaction, loser_uid: int):
            m = self.match
            m.history.append(f"💥 第 {m.trigger_index + 1} 發 — <@{loser_uid}> 中彈！")
            winner_uid = m.apply_royale_elimination(loser_uid)
            for child in self.children:
                child.disabled = True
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
            self.stop()

        async def _fire(self, interaction: discord.Interaction) -> None:
            m = self.match
            if m.settled:
                await interaction_send(interaction, "對決已結束。", ephemeral=True)
                return
            if interaction.user.id != m.turn_uid:
                return await interaction_send(interaction,
                    f"現在輪到 <@{m.turn_uid}>。",
                    ephemeral=True,
                )
            m.ensure_chambers_for_royale()
            actor_uid = interaction.user.id
            if m.trigger_index in m.bullet_positions:
                if m.mode == "duel":
                    m.history.append(f"💥 第 {m.trigger_index + 1} 發 — <@{actor_uid}> 中彈！")
                    await self._finish_duel(interaction, actor_uid)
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
            uid = interaction.user.id
            if m.settled:
                return await interaction_send(interaction, "對決已結束。", ephemeral=True)
            if uid != m.turn_uid:
                return await interaction_send(interaction, f"現在輪到 <@{m.turn_uid}>。", ephemeral=True)
            if not m.can_raise_skip(uid):
                return await interaction_send(interaction, "這局你已經用過加注跳過了。", ephemeral=True)
            next_uid = m.next_turn_uid(uid)
            note = f"💰 <@{uid}> 加注 `{m.bet_base:,}`，跳過這一輪"
            candidate = m.to_payload()
            candidate["stakes"][str(uid)] = m.stake_of(uid) + m.bet_base
            candidate["raised_ids"] = [*m.raised_ids, uid]
            candidate["turn_uid"] = next_uid
            candidate["history"] = [*m.history, note]
            if not await m.fund({uid: m.bet_base}, interaction.id, "俄羅斯輪盤加注", "playing", candidate):
                return await interaction_send(interaction,
                    f"❌ 餘額不足，加注需要 `{m.bet_base:,}` 東雲幣。", ephemeral=True)
            # The checkpoint above already holds this state.
            m.stakes[uid] = m.stake_of(uid) + m.bet_base
            m.raised_ids.append(uid)
            m.turn_uid = next_uid
            m.history.append(note)
            shoot_view = RrShootView(m)
            m.view = shoot_view
            await interaction.edit_original_response(embed=m.build_embed(interaction), view=shoot_view)
            self.stop()

        @match_action
        async def on_timeout(self):
            await _finish_turn_timeout(self, reason="逾時未扣扳機")

    class RrChoiceView(RrView):
        def __init__(self, match: RrMatch):
            super().__init__(timeout=180)
            self.match = match
            self.add_item(RrHistoryButton(match))
            _xiaomi_maybe_act(self)

        @discord.ui.button(label="🔫 繼續射", style=discord.ButtonStyle.danger)
        @match_action
        async def continue_shoot(self, interaction: discord.Interaction, button: discord.ui.Button):
            m = self.match
            if m.settled:
                return await interaction_send(interaction, "對決已結束。", ephemeral=True)
            if interaction.user.id != m.turn_uid:
                return await interaction_send(interaction,
                    f"請由 <@{m.turn_uid}> 決定。",
                    ephemeral=True,
                )
            shoot_view = RrShootView(m)
            m.view = shoot_view
            self.stop()
            await shoot_view._fire(interaction)

        @discord.ui.button(label="🛑 停手換人", style=discord.ButtonStyle.secondary)
        @match_action
        async def pass_turn(self, interaction: discord.Interaction, button: discord.ui.Button):
            m = self.match
            if m.settled:
                return await interaction_send(interaction, "對決已結束。", ephemeral=True)
            if interaction.user.id != m.turn_uid:
                return await interaction_send(interaction,
                    f"請由 <@{m.turn_uid}> 決定。",
                    ephemeral=True,
                )
            m.history.append(f"🛑 <@{interaction.user.id}> 停手換人")
            if m.mode == "duel":
                m.turn_uid = m.other_uid_duel(m.turn_uid)
            else:
                m.turn_uid = m.next_alive_uid(m.turn_uid)
            shoot_view = RrShootView(m)
            m.view = shoot_view
            await interaction.edit_original_response(embed=m.build_embed(interaction), view=shoot_view)
            await m.persist("playing")
            self.stop()

        @match_action
        async def on_timeout(self):
            await _finish_turn_timeout(self, reason="逾時未選擇（視同落敗）")

    def _validate_bet(amount: int) -> typing.Optional[str]:
        if amount < COINFLIP_MIN_BET or amount > COINFLIP_MAX_BET:
            return f"下注須介於 `{COINFLIP_MIN_BET:,}`～`{COINFLIP_MAX_BET:,}` 東雲幣。"
        return None

    async def _ensure_rr_open(interaction: discord.Interaction) -> bool:
        if not FEATURE_TOGGLES.get("russian_roulette", True) or not get_is_event_active():
            await interaction_send(interaction, "🚫 賭場目前休息中。", ephemeral=True)
            return False
        if not interaction.guild:
            await interaction_send(interaction, "請在伺服器頻道使用。", ephemeral=True)
            return False
        return True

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
        if (member.bot and not _is_xiaomi(member.id)) or member.id == interaction.user.id:
            return await interaction_send(interaction, "請指定其他玩家。", ephemeral=True)
        amount = int(bet)
        err = _validate_bet(amount)
        if err:
            return await interaction_send(interaction, err, ephemeral=True)
        busy = rr_match_repo.any_user_busy([interaction.user.id, member.id])
        if busy:
            return await interaction_send(interaction, _busy_msg(busy), ephemeral=True)
        await interaction_defer_if_needed(interaction)
        await ensure_user_exists_async(interaction.user.id, 50000)
        await ensure_user_exists_async(member.id, 50000)
        match_id = rr_match_repo.new_match_id()
        match = RrMatch(
            match_id=match_id,
            mode="duel",
            guild_id=interaction.guild.id,
            channel_id=interaction.channel.id,
            bet_base=amount,
            participant_ids=[interaction.user.id, member.id],
            stakes={interaction.user.id: amount},
            challenger_id=interaction.user.id,
            opponent_id=member.id,
        )
        if not await match.fund({interaction.user.id:amount},interaction.id,"俄羅斯輪盤下注","invite"):
            return await interaction_send(interaction,f"餘額不足或目前無法下注，需要 `{amount:,}` 東雲幣。",ephemeral=True)
        async with match.publishing():
            view = RrInviteView(match)
            sent = await interaction_send(
                interaction,
                content=(
                    f"🔫 <@{interaction.user.id}> 向 <@{member.id}> 發起 **俄羅斯輪盤對決**！\n"
                    f"注額：各 `{amount:,}` 東雲幣｜**{RUSSIAN_ROULETTE_CHAMBERS} 膛 1 彈**\n"
                    f"規則：空膛可 **繼續射** 或 **停手換人**；每人每局可 **加注跳過** 一次；**180 秒**未行動判負\n"
                    f"<@{member.id}> 請 **120 秒** 內 **接受** 或 **選理由拒絕**；"
                    f"發起人可按 **↩️ 撤回** 收回邀請。"
                ),
                embed=match.build_embed(interaction),
                view=view,
            )
            try:
                view.message = sent or await interaction.original_response()
                match.message = view.message
            except Exception:
                pass
            await match.persist("invite")

    @rr_group.command(
        name="royale",
        description=(
            f"淘汰賽：{RR_ROYALE_MIN_PLAYERS}～{RR_ROYALE_MAX_PLAYERS} 人；"
            f"子彈＝人數 − 1，{RR_ROYALE_BASE_PLAYERS} 人 {RUSSIAN_ROULETTE_CHAMBERS} 膛、每多 1 人 +{RR_ROYALE_CHAMBERS_PER_EXTRA_PLAYER} 膛"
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
            return await interaction_send(interaction, _busy_msg(interaction.user.id), ephemeral=True)
        await interaction_defer_if_needed(interaction)
        await ensure_user_exists_async(interaction.user.id, 50000)
        match_id = rr_match_repo.new_match_id()
        match = RrMatch(
            match_id=match_id,
            mode="royale",
            guild_id=interaction.guild.id,
            channel_id=interaction.channel.id,
            bet_base=amount,
            participant_ids=[interaction.user.id],
            stakes={interaction.user.id: amount},
            host_id=interaction.user.id,
        )
        if not await match.fund({interaction.user.id:amount},interaction.id,"俄羅斯輪盤淘汰賽入場","lobby"):
            return await interaction_send(interaction,f"餘額不足或目前無法下注，需要 `{amount:,}` 東雲幣。",ephemeral=True)
        async with match.publishing():
            view = RrRoyaleLobbyView(match)
            sent = await interaction_send(
                interaction,
                content=(
                    f"👥 <@{interaction.user.id}> 開了 **俄羅斯輪盤淘汰賽**！\n"
                    f"入場費各 `{amount:,}` 東雲幣｜**{RR_ROYALE_MIN_PLAYERS}～{RR_ROYALE_MAX_PLAYERS}** 人\n"
                    f"子彈：**人數 − 1 發**｜彈膛：**{RR_ROYALE_BASE_PLAYERS} 人 {RUSSIAN_ROULETTE_CHAMBERS} 膛**，"
                    f"每多 1 人 **+{RR_ROYALE_CHAMBERS_PER_EXTRA_PLAYER} 膛**\n"
                    f"按 **✅ 加入** 參賽、**🚪 退賽** 可在開打前退出並退款；\n"
                    f"主持人湊滿人後按 **🚀 開始**，或按 **🧹 解散** 解除組隊。"
                ),
                embed=match.build_embed(interaction),
                view=view,
            )
            try:
                view.message = sent or await interaction.original_response()
                match.message = view.message
            except Exception:
                pass
            await match.persist("lobby")

    async def _render_personal_stats(target: discord.abc.User) -> discord.Embed:
        stats = await fetch_rr_stats_async(target.id)
        emb = discord.Embed(
            title=f"🔫 {target.display_name} 的俄羅斯輪盤戰績",
            color=0x5865F2,
        )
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

    @stats_group.command(name="me", description="查看個人俄羅斯輪盤戰績")
    @app_commands.describe(member="要查看的玩家（留空看自己）", user_id="或填使用者 ID／貼提及")
    async def rr_stats_me_slash(
        interaction: discord.Interaction,
        member: typing.Optional[discord.Member] = None,
        user_id: typing.Optional[str] = None,
    ):
        await interaction_defer_if_needed(interaction)
        target_user, err = await resolve_slash_target(
            interaction, member, user_id, required=False, in_guild_only=False
        )
        if err:
            return await interaction_send(interaction, err, ephemeral=True)
        target = target_user or interaction.user
        await ensure_user_exists_async(target.id, 50000)
        emb = await _render_personal_stats(target)
        await interaction_send(interaction, embed=emb)

    @stats_group.command(name="wins", description="俄羅斯輪盤勝場榜 Top 10")
    async def rr_stats_wins_slash(interaction: discord.Interaction):
        await interaction_defer_if_needed(interaction)
        board = await fetch_rr_leaderboard_async(10)
        emb = discord.Embed(title="🏆 俄羅斯輪盤勝場榜", color=0xFEE75C)
        if board:
            lines = [
                f"{i}. <@{row['user_id']}> — `{row['wins']}` 勝 / `{row['games']}` 局（`{row['win_rate']:.1f}%`）"
                for i, row in enumerate(board, start=1)
            ]
            emb.description = "\n".join(lines)
            emb.set_footer(text="至少 3 局才上榜")
        else:
            emb.description = "（尚無足夠戰績）"
        await interaction_send(interaction, embed=emb)

    @stats_group.command(name="rate", description="俄羅斯輪盤勝率榜 Top 10")
    async def rr_stats_rate_slash(interaction: discord.Interaction):
        await interaction_defer_if_needed(interaction)
        board = await fetch_rr_rate_leaderboard_async(10)
        emb = discord.Embed(title="📈 俄羅斯輪盤勝率榜", color=0x57F287)
        if board:
            lines = [
                f"{i}. <@{row['user_id']}> — `{row['win_rate']:.1f}%`（`{row['wins']}/{row['games']}`）"
                for i, row in enumerate(board, start=1)
            ]
            emb.description = "\n".join(lines)
            emb.set_footer(text="至少 3 局才上榜")
        else:
            emb.description = "（尚無足夠戰績）"
        await interaction_send(interaction, embed=emb)

    bot.tree.add_command(rr_group)

    async def _recover_one(record: typing.Dict[str, typing.Any]) -> None:
        record = await asyncio.to_thread(rr_match_repo.fetch_match_sync,record["match_id"],lock=True)
        if record is None:
            return
        pending = record["payload"].get(rr_match_repo.PENDING_EVENT_KEY)
        if pending:
            await asyncio.to_thread(rr_match_repo.apply_pending_event_sync, record["match_id"])
            current = await asyncio.to_thread(rr_match_repo.fetch_match_sync, record["match_id"],lock=True)
            if current is None:
                # A finished payout must never be replaced by a recovery refund,
                # including when the original message/channel cannot be fetched.
                return
            record = current
        match = RrMatch.from_record(record)
        guild = bot.get_guild(match.guild_id)
        if not guild:
            await match.refund_participants("俄羅斯輪盤恢復失敗退款", match.participant_ids)
            return
        channel = guild.get_channel(match.channel_id)
        if not isinstance(channel, discord.TextChannel):
            await match.refund_participants("俄羅斯輪盤恢復失敗退款", match.participant_ids)
            return
        message = None
        if record.get("message_id"):
            try:
                message = await channel.fetch_message(int(record["message_id"]))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None
        if message is None:
            await match.refund_participants("俄羅斯輪盤恢復失敗退款", match.participant_ids)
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
        except Exception:
            await match.refund_participants("俄羅斯輪盤恢復失敗退款", match.participant_ids)

    recovery_lock = asyncio.Lock()
    recovered_matches = set()
    restore_requests = {}
    cache_initialized = False

    @bot.listen("on_ready")
    async def _recover_rr_matches_on_ready():
        nonlocal cache_initialized
        async with recovery_lock:
            if getattr(bot, "_rr_recovered", False):
                return
            ready = getattr(bot, "_db_ready_event", None)
            if ready is not None:
                await ready.wait()
            try:
                initial_requests = dict(restore_requests)
                if not cache_initialized:
                    records = await fetch_active_rr_matches_async()
                    cache_initialized = True
                else:
                    records = await asyncio.to_thread(rr_match_repo.fetch_active_matches_sync, rebuild_cache=False)
                record_ids = {record['match_id'] for record in records}
                recovered_matches.intersection_update(record_ids)
                for record in records:
                    mid = record['match_id']
                    request = restore_requests.get(mid)
                    if mid not in recovered_matches or request is not None:
                        await _recover_one(record)
                        recovered_matches.add(mid)
                        if restore_requests.get(mid) == request:
                            restore_requests.pop(mid,None)
                for mid,request in initial_requests.items():
                    if mid not in record_ids and restore_requests.get(mid) == request:
                        restore_requests.pop(mid,None)
                bot._rr_recovered = not restore_requests
            except Exception:
                logging.getLogger("shinonome_bot").exception("輪盤恢復失敗，保留存檔供下次連線重試")

    bot.recover_rr_matches = _recover_rr_matches_on_ready


__all__ = ["register_russian_roulette_commands"]
