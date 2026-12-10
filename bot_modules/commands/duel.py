import asyncio
import logging
import random
import time
import typing
from types import SimpleNamespace

import discord
from discord import app_commands
from bot_modules.ui.guards import serialized_action
from bot_modules.runtime.policy import allowed
from bot_modules.maintenance import active_game_action

_LOGGER = logging.getLogger("shinonome_bot")


async def _edit_match_message(message, channel=None, **kwargs):
    """Edit via InteractionMessage first, falling back to channel partial message if webhook token expired."""
    if message is None:
        return None
    try:
        return await message.edit(**kwargs)
    except discord.HTTPException as exc:
        status = int(getattr(exc, "status", 0) or 0)
        code = int(getattr(exc, "code", 0) or 0)
        if status in (401, 404) or code in (10015, 50027):
            target_ch = channel or getattr(message, "channel", None)
            msg_id = getattr(message, "id", None)
            if target_ch is not None and msg_id and hasattr(target_ch, "get_partial_message"):
                partial = target_ch.get_partial_message(msg_id)
                return await partial.edit(**kwargs)
        raise


def register_duel_commands(bot, ctx: typing.Dict[str, typing.Any]) -> None:
    interaction_send = ctx["interaction_send"]
    interaction_defer_if_needed = ctx["interaction_defer_if_needed"]
    ensure_user_exists_async = ctx["ensure_user_exists_async"]
    try_deduct_balance_async = ctx["try_deduct_balance_async"]
    credit_balance_with_log_async = ctx["credit_balance_with_log_async"]
    settle_duel_payouts_with_log_async = ctx["settle_duel_payouts_with_log_async"]
    feature_toggles = ctx["FEATURE_TOGGLES"]
    store = getattr(bot, "game_store", None)

    async def debit(inter, uid, amount, sid):
        if not await allowed(bot, uid):
            return False
        if store is not None:
            return await store.call("debit", sid, "duel", uid, amount, str(inter.id), reason="E卡決鬥下注")
        return await try_deduct_balance_async(uid, amount, "E卡決鬥下注")

    # ---- 小咪 as an E-card player, staking the owner's money ----
    XIAOMI_MAX_BET = 10_000_000
    xiaomi_sessions: typing.Set[str] = set()
    xiaomi_tasks: typing.Set[asyncio.Task] = set()

    def _xiaomi():
        return getattr(bot, "xiaomi", None)

    def _is_xiaomi(uid) -> bool:
        wallet = _xiaomi()
        return uid is not None and wallet is not None and wallet.is_xiaomi(uid)

    def _schedule(coro) -> None:
        task = asyncio.create_task(coro)
        xiaomi_tasks.add(task)
        task.add_done_callback(xiaomi_tasks.discard)

    def _xiaomi_done(session_id, channel_id) -> None:
        """Her duel is over (paid, refunded or declined); her winnings stay in her account."""
        xiaomi_sessions.discard(session_id)

    duel_cards = {
        "king": ("👑", "王"),
        "citizen": ("🧑", "民"),
        "slave": ("🗡️", "奴"),
    }

    def duel_resolve_round(em_pick: str, sl_pick: str) -> str:
        if em_pick == "citizen" and sl_pick == "citizen":
            return "draw"
        if em_pick == "king" and sl_pick == "slave":
            return "slave"
        return "emperor"

    class EDuelInviteView(discord.ui.View):
        def __init__(self, challenger: discord.Member, opponent: discord.Member, bet: int, session_id=None):
            super().__init__(timeout=120)
            self.challenger = challenger
            self.opponent = opponent
            self.bet = int(bet)
            self.session_id = session_id
            self.message: typing.Optional[discord.Message] = None
            self._message_ready = asyncio.Event()
            self.resolved = False
            self._callback_lock = asyncio.Lock()
            if _is_xiaomi(opponent.id):
                xiaomi_sessions.add(session_id)
                _schedule(self.xiaomi_answer())

        async def _refund_challenger(self):
            try:
                if store is not None and self.session_id:
                    return await store.finish(self.session_id, {}, reason="E卡決鬥取消退款", refund=True)
                await credit_balance_with_log_async(self.challenger.id, self.bet, "E卡決鬥取消退款")
            finally:
                _xiaomi_done(self.session_id, self.message.channel.id if self.message else None)

        async def xiaomi_answer(self):
            """Accept with her own money (the owner covers any shortfall), or turn it down."""
            await asyncio.sleep(random.uniform(1.5, 3))
            if self.message is None:
                try:
                    await asyncio.wait_for(self._message_ready.wait(), timeout=10.0)
                except asyncio.TimeoutError:
                    pass
            wallet = _xiaomi()
            with active_game_action(bot):
                async with self._callback_lock:
                    if self.resolved or self.message is None:
                        return
                    channel = self.message.channel
                    funded = await wallet.top_up(self.bet, channel.id) and await debit(
                        SimpleNamespace(id=time.time_ns()), self.opponent.id, self.bet, self.session_id)
                    self.resolved = True
                    for child in self.children:
                        child.disabled = True
                    if not funded:
                        await self._refund_challenger()
                        try:
                            await _edit_match_message(
                                self.message,
                                channel,
                                content=(
                                    f"❌ {self.opponent.mention} 沒有接受 {self.challenger.mention} 的 E 卡決鬥，"
                                    f"已退回挑戰者注金 `{self.bet:,}`。"),
                                view=self,
                            )
                        except Exception:
                            pass
                        self.stop()
                        return await wallet.say(channel.id, "broke")
                    match = EDuelMatch(self.challenger, self.opponent, self.bet, self.session_id)
                    play = EDuelPlayView(match)
                    match.view = play
                    match.channel = channel
                    match.message = self.message
                    try:
                        await _edit_match_message(
                            self.message,
                            channel,
                            content=None,
                            embed=match.build_selection_embed(),
                            view=play,
                        )
                    except Exception:
                        _LOGGER.exception("E卡決鬥小咪接受後更新訊息失敗，立即退回雙方注金 session=%s", self.session_id)
                        play.stop()
                        self.stop()
                        try:
                            await match._refund_both("E卡決鬥開局發訊失敗退款")
                        finally:
                            _xiaomi_done(self.session_id, channel.id if channel else None)
                        return
                    self.stop()
                    match.xiaomi_maybe_pick()
            await wallet.say(channel.id, "accept")

        @discord.ui.button(label="接受", style=discord.ButtonStyle.success)
        @serialized_action
        async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.user.id != self.opponent.id:
                return await interaction.response.send_message("這場決鬥不是邀請你的。", ephemeral=True)
            if self.resolved:
                return await interaction.response.defer()
            await interaction_defer_if_needed(interaction, thinking=False)
            if not await allowed(bot, self.opponent.id):
                return await interaction_send(interaction, "❌ 你目前在黑名單中，無法參與決鬥。", ephemeral=True)
            if not _is_xiaomi(self.opponent.id):
                await ensure_user_exists_async(self.opponent.id, 50000)
            if not await debit(interaction, self.opponent.id, self.bet, self.session_id):
                return await interaction_send(interaction,
                    f"❌ 你的餘額不足，需要 `{self.bet:,}` 東雲幣才能接受此決鬥。",
                    ephemeral=True,
                )
            self.resolved = True
            for child in self.children:
                child.disabled = True
            match = EDuelMatch(self.challenger, self.opponent, self.bet, self.session_id)
            play = EDuelPlayView(match)
            match.view = play
            match.channel = interaction.channel
            try:
                await interaction.edit_original_response(
                    content=None,
                    embed=match.build_selection_embed(),
                    view=play,
                )
            except Exception:
                _LOGGER.exception("E卡決鬥接受後更新訊息失敗，立即退回雙方注金 session=%s", self.session_id)
                play.stop()
                self.stop()
                await match._refund_both("E卡決鬥開局發訊失敗退款")
                try:
                    await interaction_send(interaction, "❌ 決鬥畫面送出失敗，已自動退回雙方注金。", ephemeral=True)
                except Exception:
                    pass
                return
            try:
                match.message = await interaction.original_response()
            except Exception:
                pass
            self.stop()

        @discord.ui.button(label="拒絕", style=discord.ButtonStyle.danger)
        @serialized_action
        async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
            if interaction.user.id != self.opponent.id:
                return await interaction.response.send_message("這場決鬥不是邀請你的。", ephemeral=True)
            if self.resolved:
                return await interaction.response.defer()
            await interaction_defer_if_needed(interaction, thinking=False)
            await self._refund_challenger()
            self.resolved = True
            for child in self.children:
                child.disabled = True
            await interaction.edit_original_response(
                content=(
                    f"❌ {self.opponent.mention} 拒絕了 {self.challenger.mention} 的 E 卡決鬥。"
                    f"已退回挑戰者注金 `{self.bet:,}`。"
                ),
                view=self,
            )
            self.stop()

        @serialized_action
        async def on_timeout(self):
            if self.resolved:
                return
            await self._refund_challenger()
            self.resolved = True
            for child in self.children:
                child.disabled = True
            try:
                if self.message:
                    await _edit_match_message(
                        self.message,
                        getattr(self.message, "channel", None),
                        content=(
                            f"⌛ {self.opponent.mention} 未在時限內回應 {self.challenger.mention} 的 E 卡決鬥邀請，"
                            f"挑戰者注金 `{self.bet:,}` 已退回。"
                        ),
                        view=self,
                    )
            except Exception:
                pass

    class DuelCardButton(discord.ui.Button):
        def __init__(self, key: str, match: "EDuelMatch", picker_id: int, count: int):
            emoji, label = duel_cards[key]
            super().__init__(
                style=discord.ButtonStyle.primary,
                label=f"{label} ×{count}",
                emoji=emoji,
            )
            self.key = key
            self.match = match
            self.picker_id = picker_id
            self.round_key = (match.game_no, match.round_in_game)

        async def callback(self, interaction: discord.Interaction):
            await self.match.record_pick(interaction, self.picker_id, self.key, self.round_key)

    class EDuelPickerView(discord.ui.View):
        def __init__(self, match: "EDuelMatch", picker_id: int):
            super().__init__(timeout=120)
            hand = match.hands.get(picker_id, {})
            for key in ("king", "citizen", "slave"):
                cnt = int(hand.get(key, 0) or 0)
                if cnt <= 0:
                    continue
                self.add_item(DuelCardButton(key, match, picker_id, cnt))

    class EDuelMatch:
        def __init__(self, challenger: discord.Member, opponent: discord.Member, bet: int, session_id=None):
            self.challenger = challenger
            self.opponent = opponent
            self.bet = int(bet)
            self.session_id = session_id
            self.pending_outcome = None
            first_emperor = random.choice([challenger.id, opponent.id])
            first_slave = opponent.id if first_emperor == challenger.id else challenger.id
            self.game_roles: typing.List[typing.Dict[int, str]] = [
                {first_emperor: "emperor", first_slave: "slave"},
                {first_emperor: "slave", first_slave: "emperor"},
            ]
            self.game_no = 1
            self.round_in_game = 1
            self.scores: typing.Dict[int, int] = {challenger.id: 0, opponent.id: 0}
            self.round_history: typing.List[typing.Dict[str, typing.Any]] = []
            self.last_round: typing.Optional[typing.Dict[str, typing.Any]] = None
            self.picks: typing.Dict[int, str] = {}
            self.hands: typing.Dict[int, typing.Dict[str, int]] = self._make_hands(0)
            self.channel: typing.Optional[discord.abc.Messageable] = None
            self.view: typing.Optional["EDuelPlayView"] = None
            self.message: typing.Optional[discord.Message] = None
            self.settled = False
            self._callback_lock = asyncio.Lock()

        @property
        def xiaomi_uid(self) -> typing.Optional[int]:
            for uid in (self.challenger.id, self.opponent.id):
                if _is_xiaomi(uid):
                    return uid
            return None

        def xiaomi_maybe_pick(self) -> None:
            uid = self.xiaomi_uid
            if uid is not None and not self.settled and not self.pending_outcome and uid not in self.picks:
                _schedule(self._xiaomi_pick(uid, (self.game_no, self.round_in_game)))

        async def _xiaomi_pick(self, uid: int, round_key) -> None:
            """Pick a card uniformly from what she holds, so no fixed pattern can be read."""
            await asyncio.sleep(random.uniform(2, 4))
            with active_game_action(bot):
                async with self._callback_lock:
                    if (self.settled or self.pending_outcome or uid in self.picks
                            or round_key != (self.game_no, self.round_in_game)):
                        return
                    cards = [key for key, n in self.hands.get(uid, {}).items() for _ in range(int(n or 0))]
                    if not cards:
                        return
                    self.picks[uid] = random.choice(cards)
                    if len(self.picks) < 2:
                        await self._refresh_message()
                    else:
                        await self._process_round()

        def _make_hands(self, game_idx: int) -> typing.Dict[int, typing.Dict[str, int]]:
            roles = self.game_roles[game_idx]
            return {
                uid: ({"king": 1, "citizen": 4} if r == "emperor" else {"slave": 1, "citizen": 4})
                for uid, r in roles.items()
            }

        def _role_of(self, uid: int, game_no: typing.Optional[int] = None) -> str:
            gn = game_no or self.game_no
            return self.game_roles[gn - 1].get(uid, "emperor")

        def _uid_for_role(self, role: str, game_no: typing.Optional[int] = None) -> int:
            gn = game_no or self.game_no
            for uid, r in self.game_roles[gn - 1].items():
                if r == role:
                    return uid
            return 0

        def _member_for_uid(self, uid: int) -> discord.Member:
            return self.challenger if self.challenger.id == uid else self.opponent

        def _format_hand(self, uid: int) -> str:
            h = self.hands.get(uid, {})
            role = self._role_of(uid)
            if role == "emperor":
                return f"👑 ×{int(h.get('king', 0) or 0)}　🧑 ×{int(h.get('citizen', 0) or 0)}"
            return f"🗡️ ×{int(h.get('slave', 0) or 0)}　🧑 ×{int(h.get('citizen', 0) or 0)}"

        def _role_label(self, role: str) -> str:
            return "👑 國王方" if role == "emperor" else "🗡️ 奴隸方"

        def _player_status_value(self, uid: int) -> str:
            return "✅ 已選牌" if uid in self.picks else "⏳ 等待選牌中…"

        def _last_round_outcome_text(self) -> str:
            entry = self.last_round
            if not entry:
                return ""
            em_member = self._member_for_uid(entry["em_uid"])
            sl_member = self._member_for_uid(entry["sl_uid"])
            em_e, em_l = duel_cards[entry["em_pick"]]
            sl_e, sl_l = duel_cards[entry["sl_pick"]]
            if entry["result"] == "draw":
                tag = "🤝 平手（民 vs 民），雙方消耗該牌"
            elif entry["result"] == "emperor":
                tag = f"🏆 {em_member.display_name}（👑 國王方）+1"
            else:
                tag = f"🏆 {sl_member.display_name}（🗡️ 奴隸方）+3"
            return (
                f"第 {entry['game']} 大局・第 {entry['round']} 小局　"
                f"👑 {em_e} {em_l}　vs　🗡️ {sl_e} {sl_l}　— {tag}"
            )

        def build_selection_embed(self) -> discord.Embed:
            em_uid = self._uid_for_role("emperor")
            sl_uid = self._uid_for_role("slave")
            em_member = self._member_for_uid(em_uid)
            sl_member = self._member_for_uid(sl_uid)
            emb = discord.Embed(
                title=f"⚔️ 第 {self.game_no} 大局・第 {self.round_in_game} 小局｜選牌中",
                description=(
                    f"{self.challenger.mention}　**VS**　{self.opponent.mention}\n"
                    f"注額：`{self.bet:,}`　｜　彩池：`{self.bet * 2:,}` 東雲幣\n"
                    f"本大局陣營：👑 {em_member.mention}　vs　🗡️ {sl_member.mention}\n"
                    "勝：👑 > 🧑、🧑 > 🗡️、🗡️ > 👑（民vs民平手繼續）\n"
                    "計分：奴隸贏王 +3｜其餘決勝 +1"
                ),
                color=0x5865F2,
            )
            if self.last_round:
                emb.add_field(name="上一小局結果", value=self._last_round_outcome_text(), inline=False)
            emb.add_field(
                name=f"{em_member.display_name}　👑 國王方｜剩餘",
                value=self._format_hand(em_uid),
                inline=True,
            )
            emb.add_field(name="\u200b", value="⚔️", inline=True)
            emb.add_field(
                name=f"{sl_member.display_name}　🗡️ 奴隸方｜剩餘",
                value=self._format_hand(sl_uid),
                inline=True,
            )
            emb.add_field(
                name="目前積分",
                value=(
                    f"{self.challenger.display_name}: `{self.scores[self.challenger.id]}`　｜　"
                    f"{self.opponent.display_name}: `{self.scores[self.opponent.id]}`"
                ),
                inline=False,
            )
            emb.add_field(
                name=self.challenger.display_name,
                value=self._player_status_value(self.challenger.id),
                inline=True,
            )
            emb.add_field(name="\u200b", value="\u200b", inline=True)
            emb.add_field(
                name=self.opponent.display_name,
                value=self._player_status_value(self.opponent.id),
                inline=True,
            )
            emb.set_footer(text="第二大局會交換陣營｜長時間未動作將退款")
            return emb

        def build_picker_embed(self, picker_id: int) -> discord.Embed:
            h = self.hands.get(picker_id, {})
            role = self._role_of(picker_id)
            order = ("king", "citizen") if role == "emperor" else ("slave", "citizen")
            parts = []
            for key in order:
                e, l = duel_cards[key]
                cnt = int(h.get(key, 0) or 0)
                if cnt > 0:
                    parts.append(f"{e} {l} ×{cnt}")
            hand_text = "　".join(parts) if parts else "（已無牌）"
            emb = discord.Embed(
                title=f"🎴 第 {self.game_no} 大局・第 {self.round_in_game} 小局｜選牌",
                description=(
                    f"你本大局：{self._role_label(role)}\n"
                    f"你的剩餘持牌：{hand_text}\n"
                    "勝：👑 > 🧑、🧑 > 🗡️、🗡️ > 👑"
                ),
                color=0x5865F2,
            )
            emb.set_footer(text="送出後不可更改｜長時間未動作將退款")
            return emb

        async def _refresh_message(self) -> None:
            if store is not None and self.session_id:
                try:
                    await store.call("checkpoint", self.session_id, {
                        "scores": self.scores, "hands": self.hands, "picks": self.picks,
                        "game_no": self.game_no, "round_in_game": self.round_in_game,
                        "history": self.round_history, "roles": self.game_roles,
                    })
                except Exception:
                    _LOGGER.warning("E卡決鬥 checkpoint 寫入失敗，繼續刷新畫面 session=%s", self.session_id, exc_info=True)
            self.xiaomi_maybe_pick()
            if not self.message or not self.view:
                return
            try:
                await _edit_match_message(self.message, self.channel, embed=self.build_selection_embed(), view=self.view)
            except Exception:
                pass

        def _format_history(self) -> str:
            if not self.round_history:
                return "（尚無紀錄）"
            lines = []
            last_game = 0
            for entry in self.round_history:
                if entry["game"] != last_game:
                    last_game = entry["game"]
                    lines.append(f"**第 {last_game} 大局**")
                em_e, _ = duel_cards[entry["em_pick"]]
                sl_e, _ = duel_cards[entry["sl_pick"]]
                em_member = self._member_for_uid(entry["em_uid"])
                sl_member = self._member_for_uid(entry["sl_uid"])
                res = entry["result"]
                if res == "draw":
                    tag = "🤝 平手"
                elif res == "emperor":
                    tag = f"🏆 {em_member.display_name} +1"
                else:
                    tag = f"🏆 {sl_member.display_name} +3"
                lines.append(f"　第 {entry['round']} 小局：👑 {em_e}　vs　🗡️ {sl_e}　— {tag}")
            return "\n".join(lines)

        async def _refund_both(self, reason: str) -> None:
            if store is not None and self.session_id:
                return await store.finish(self.session_id, {}, reason=reason, refund=True)
            await credit_balance_with_log_async(self.challenger.id, self.bet, reason)
            await credit_balance_with_log_async(self.opponent.id, self.bet, reason)

        async def _settle_match(self) -> typing.Dict[str, int]:
            pot = self.bet * 2
            s_a = self.scores[self.challenger.id]
            s_b = self.scores[self.opponent.id]
            total = s_a + s_b
            if total <= 0:
                a_amt = self.bet
                b_amt = pot - a_amt
            else:
                a_amt = pot * s_a // total
                b_amt = pot - a_amt
            if store is not None and self.session_id:
                receipt = await store.finish(self.session_id, {self.challenger.id: a_amt, self.opponent.id: b_amt},
                                             reason=f"E卡決鬥分配（積分 {s_a}:{s_b}）")
                a_amt = receipt["credits"].get(str(self.challenger.id), 0)
                b_amt = receipt["credits"].get(str(self.opponent.id), 0)
                self.interrupted = "退回" in str(receipt["reason"])
            else:
                await settle_duel_payouts_with_log_async(self.challenger.id, self.opponent.id, a_amt, b_amt, s_a, s_b)
            return {"a": a_amt, "b": b_amt, "s_a": s_a, "s_b": s_b}

        def _xiaomi_result(self, payouts, channel_id) -> None:
            uid = self.xiaomi_uid
            if uid is None:
                return
            wallet = _xiaomi()
            other = self.opponent.id if uid == self.challenger.id else self.challenger.id
            if uid == self.challenger.id:
                mine, theirs = payouts["s_a"], payouts["s_b"]
            else:
                mine, theirs = payouts["s_b"], payouts["s_a"]
            if channel_id is not None and mine != theirs and not getattr(self, "interrupted", False):
                if mine > theirs:
                    kind = "win_owner" if other == wallet.owner_id else "win"
                else:
                    kind = "lose_owner" if other == wallet.owner_id else "lose"
                _schedule(wallet.say(channel_id, kind, loser=f"<@{other}>"))
            _xiaomi_done(self.session_id, channel_id)

        def _build_final_embed(self, payouts: typing.Dict[str, int]) -> discord.Embed:
            s_a = payouts["s_a"]
            s_b = payouts["s_b"]
            a_amt = payouts["a"]
            b_amt = payouts["b"]
            if s_a == s_b:
                outcome = f"🤝 兩大局後積分平手 **{s_a} : {s_b}**，平分彩池。"
                color = 0xFFD166
            elif s_a > s_b:
                outcome = f"🏆 {self.challenger.mention} 以 **{s_a} : {s_b}** 勝出！"
                color = 0x57F287
            else:
                outcome = f"🏆 {self.opponent.mention} 以 **{s_b} : {s_a}** 勝出！"
                color = 0x57F287
            emb = discord.Embed(title="⚔️ E 卡決鬥｜整場結算", description=outcome, color=color)
            if getattr(self, "interrupted", False):
                emb.title = "E 卡決鬥｜中斷退款"
                emb.description = "此局已中斷，以下為實際退回的注金。"
            emb.add_field(
                name="積分",
                value=(
                    f"{self.challenger.display_name}: `{s_a}`　｜　"
                    f"{self.opponent.display_name}: `{s_b}`"
                ),
                inline=False,
            )
            emb.add_field(
                name="彩池分配",
                value=(
                    f"{self.challenger.display_name}: `{a_amt:,}`　｜　"
                    f"{self.opponent.display_name}: `{b_amt:,}`"
                ),
                inline=False,
            )
            emb.add_field(name="對戰過程", value=self._format_history()[:1024], inline=False)
            emb.set_footer(text="計分：奴贏王 +3｜其餘決勝 +1｜兩大局制（第二大局交換陣營）")
            return emb

        @serialized_action
        async def record_pick(self, interaction: discord.Interaction, picker_id: int, key: str, round_key):
            if interaction.user.id != picker_id:
                return await interaction.response.send_message("這個按鈕不是給你的。", ephemeral=True)
            if round_key != (self.game_no, self.round_in_game):
                return await interaction.response.send_message("這是上一小局的選牌，請重新開啟選牌。", ephemeral=True)
            if self.settled:
                return await interaction.response.send_message("此場決鬥已結束。", ephemeral=True)
            if self.pending_outcome:
                await interaction_defer_if_needed(interaction, ephemeral=True, thinking=False)
                return await self.finish_pending()
            if picker_id in self.picks:
                return await interaction.response.send_message("你本小局已經選過了。", ephemeral=True)
            if int(self.hands.get(picker_id, {}).get(key, 0) or 0) <= 0:
                return await interaction.response.send_message("你已沒有這張牌。", ephemeral=True)
            self.picks[picker_id] = key
            emoji, label = duel_cards[key]
            confirm_emb = discord.Embed(
                title=f"✅ 已送出（第 {self.game_no} 大局・第 {self.round_in_game} 小局）",
                description=f"你出的是：{emoji} **{label}**\n等待對手出牌與翻牌結算…",
                color=0x57F287,
            )
            try:
                await interaction.response.edit_message(content=None, embed=confirm_emb, view=None)
            except Exception:
                _LOGGER.warning("E卡決鬥選牌確認訊息更新失敗，繼續推進回合 session=%s user=%s", self.session_id, picker_id, exc_info=True)
            if not self.settled and len(self.picks) < 2:
                await self._refresh_message()
            if len(self.picks) == 2 and not self.settled:
                await self._process_round()

        async def _process_round(self):
            em_uid = self._uid_for_role("emperor")
            sl_uid = self._uid_for_role("slave")
            em_pick = self.picks[em_uid]
            sl_pick = self.picks[sl_uid]
            em_hand = self.hands[em_uid]
            sl_hand = self.hands[sl_uid]
            em_hand[em_pick] = max(0, int(em_hand.get(em_pick, 0)) - 1)
            sl_hand[sl_pick] = max(0, int(sl_hand.get(sl_pick, 0)) - 1)
            result = duel_resolve_round(em_pick, sl_pick)
            if result == "emperor":
                self.scores[em_uid] += 1
            elif result == "slave":
                self.scores[sl_uid] += 3
            entry = {
                "game": self.game_no,
                "round": self.round_in_game,
                "em_uid": em_uid,
                "sl_uid": sl_uid,
                "em_pick": em_pick,
                "sl_pick": sl_pick,
                "result": result,
            }
            self.round_history.append(entry)
            self.last_round = entry

            if result == "draw":
                self.picks.clear()
                self.round_in_game += 1
                await self._refresh_message()
                return

            if self.game_no < 2:
                self.game_no = 2
                self.round_in_game = 1
                self.hands = self._make_hands(1)
                self.picks.clear()
                await self._refresh_message()
                return

            self.pending_outcome = "payout"
            await self.finish_pending()

        async def finish_pending(self):
            if self.settled:
                return
            channel_id = getattr(self.channel, "id", None)
            if self.pending_outcome == "refund":
                await self._refund_both("E卡決鬥逾時退款")
                self.settled = True
                if self.view:
                    self.view.stop()
                _xiaomi_done(self.session_id, channel_id)
                return
            payouts = await self._settle_match()
            self.settled = True
            self._xiaomi_result(payouts, channel_id)
            if self.message and self.view:
                for child in self.view.children:
                    child.disabled = True
                self.view.stop()
                try:
                    await _edit_match_message(self.message, self.channel, embed=self._build_final_embed(payouts), view=None)
                except Exception:
                    pass

        @serialized_action
        async def handle_timeout(self, view: "EDuelPlayView") -> None:
            if self.settled or self.view is not view:
                return
            if self.pending_outcome == "payout":
                return await self.finish_pending()
            self.pending_outcome = "refund"
            await self.finish_pending()
            pending = []
            if self.challenger.id not in self.picks:
                pending.append(self.challenger.mention)
            if self.opponent.id not in self.picks:
                pending.append(self.opponent.mention)
            try:
                for child in view.children:
                    child.disabled = True
                if self.message:
                    await _edit_match_message(
                        self.message,
                        self.channel,
                        content=(
                            f"⌛ E 卡決鬥逾時（第 {self.game_no} 大局・第 {self.round_in_game} 小局未完成；"
                            f"未選：{', '.join(pending) or '—'}）。雙方注金 `{self.bet:,}` 已退回。"
                        ),
                        embed=None,
                        view=view,
                    )
            except Exception:
                pass

    class EDuelPlayView(discord.ui.View):
        def __init__(self, match: EDuelMatch):
            super().__init__(timeout=300)
            self.match = match

        @discord.ui.button(label="選牌（私下）", style=discord.ButtonStyle.primary, emoji="🎴")
        async def pick(self, interaction: discord.Interaction, button: discord.ui.Button):
            m = self.match
            if interaction.user.id not in (m.challenger.id, m.opponent.id):
                return await interaction.response.send_message("你不是這場決鬥的玩家。", ephemeral=True)
            if m.settled:
                return await interaction.response.send_message("此場決鬥已結束。", ephemeral=True)
            if m.pending_outcome:
                await interaction_defer_if_needed(interaction, ephemeral=True, thinking=False)
                async with m._callback_lock:
                    await m.finish_pending()
                return
            if interaction.user.id in m.picks:
                return await interaction.response.send_message(
                    "你本小局已經選過了，等對手出牌。", ephemeral=True
                )
            view = EDuelPickerView(m, interaction.user.id)
            await interaction.response.send_message(
                embed=m.build_picker_embed(interaction.user.id),
                view=view,
                ephemeral=True,
            )

        async def on_timeout(self):
            await self.match.handle_timeout(self)

    @bot.tree.command(
        name="duel",
        description="E 卡決鬥（賭博默示錄風）：兩大局制，第二大局交換陣營，依積分分配彩池",
    )
    @app_commands.describe(member="對手", bet="雙方下注金額（兩邊相同）")
    async def duel_slash(
        interaction: discord.Interaction,
        member: discord.Member,
        bet: int,
    ):
        if not feature_toggles.get("duel", True):
            return await interaction_send(interaction, "⛔ `/duel` 目前暫時關閉中。", ephemeral=True)
        if not interaction.guild:
            return await interaction_send(interaction, "請在伺服器頻道使用。", ephemeral=True)
        if member.bot and not _is_xiaomi(member.id):
            return await interaction_send(interaction, "不能對機器人發起決鬥。", ephemeral=True)
        if _is_xiaomi(member.id) and bet > XIAOMI_MAX_BET:
            return await interaction_send(interaction, f"跟小咪決鬥的注金上限是 `{XIAOMI_MAX_BET:,}`。", ephemeral=True)
        if member.id == interaction.user.id:
            return await interaction_send(interaction, "不能對自己發起決鬥。", ephemeral=True)
        if bet <= 0:
            return await interaction_send(interaction, "注金需大於 0。", ephemeral=True)
        await interaction_defer_if_needed(interaction)
        await ensure_user_exists_async(interaction.user.id, 50000)
        await ensure_user_exists_async(member.id, 0)
        session_id = f"duel:{interaction.id}"
        if not await debit(interaction, interaction.user.id, bet, session_id):
            return await interaction_send(
                interaction,
                f"❌ 餘額不足或賭場目前休息中，需要 `{bet:,}` 東雲幣才能發起決鬥。",
                ephemeral=True,
            )
        view = EDuelInviteView(interaction.user, member, bet, session_id)
        try:
            sent = await interaction_send(
                interaction,
                content=(
                    f"⚔️ {interaction.user.mention} 向 {member.mention} 發起 **E 卡決鬥**！\n"
                    f"注額：`{bet:,}` 東雲幣\n"
                    f"持牌：國王方 👑×1+🧑×4　奴隸方 🗡️×1+🧑×4\n"
                    f"勝：👑 > 🧑、🧑 > 🗡️、🗡️ > 👑\n"
                    f"計分：奴贏王 +3｜其餘決勝 +1\n"
                    f"規則：兩大局制，第一大局隨機分派陣營，第二大局交換；依積分分配彩池\n"
                    f"{member.mention} 請於 **120 秒** 內點 **接受** 或 **拒絕**。"
                ),
                view=view,
            )
            try:
                view.message = sent or await interaction.original_response()
            except Exception:
                view.message = sent
        except Exception:
            _LOGGER.exception("E卡決鬥邀請訊息送出失敗，立即退回挑戰者注金 session=%s", session_id)
            async with view._callback_lock:
                view.resolved = True
                view.stop()
                await view._refund_challenger()
            raise
        finally:
            view._message_ready.set()


__all__ = ["register_duel_commands"]
