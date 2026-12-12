import asyncio
import random
import time
import typing

import aiohttp
import discord
from discord import app_commands
from bot_modules.games.blackjack import get_deck, calculate_score, resolve_hand, experience_award
from bot_modules.ui import blackjack as blackjack_ui
from bot_modules.ui.blackjack import check_sidebets
from bot_modules.ui.guards import serialized_action
from bot_modules.runtime.policy import allowed

# Seconds one Discord call may take before it is retried.
DISCORD_CALL_TIMEOUT = 15


async def _bounded(awaitable):
    """Await a Discord call for at most DISCORD_CALL_TIMEOUT seconds."""
    return await asyncio.wait_for(awaitable, DISCORD_CALL_TIMEOUT)


def register_blackjack_commands(bot, ctx: typing.Dict[str, typing.Any]) -> None:
    logger = ctx["logger"]
    feature_toggles = ctx["FEATURE_TOGGLES"]
    get_is_event_active = ctx["get_is_event_active"]
    side_bet_ratio = float(ctx["SIDE_BET_RATIO"])
    ensure_user_exists_async = ctx["ensure_user_exists_async"]
    get_user_stats_async = ctx["get_user_stats_async"]
    try_deduct_balance_async = ctx["try_deduct_balance_async"]
    update_game_result_async = ctx["update_game_result_async"]
    add_user_exp_async = ctx["add_user_exp_async"]
    roll_gamble_exp_from_bet = ctx["roll_gamble_exp_from_bet"]
    interaction_send = ctx["interaction_send"]
    interaction_defer_if_needed = ctx["interaction_defer_if_needed"]
    store = getattr(bot, "game_store", None)

    async def debit_game(inter, uid, amount, reason, sid=None):
        if not await allowed(bot, uid):
            return False
        if store is not None:
            return await store.call("debit", sid or f"bj:{inter.id}", "bj", uid, amount, str(inter.id), reason=reason)
        return await try_deduct_balance_async(uid, amount, reason)

    async def refund_unstarted_game(sid, uid, amount, reason="21點開局發訊失敗退款"):
        try:
            if store is not None and sid:
                await store.finish(sid, {}, reason=reason, refund=True)
            else:
                credit_fn = ctx.get("credit_balance_with_log_async")
                if credit_fn is not None:
                    await credit_fn(uid, amount, reason)
        except Exception:
            logger.exception("21點開局失敗退款異常 session=%s user=%s", sid, uid)


    async def _send_game(
        channel,
        gv: "BlackjackGame",
        interaction: discord.Interaction = None,
        message_obj: discord.Message = None,
        view=None,
        done=False,
        res="",
        profit=0,
        animating=False,
        extra_msg="",
    ) -> discord.Message:
        async def with_discord_retry(
            coro_factory: typing.Callable[[], typing.Awaitable[typing.Any]],
            *,
            action: str,
        ):
            last_exc: typing.Optional[Exception] = None
            for attempt in range(3):
                try:
                    # A dead connection would otherwise hang for aiohttp's 5 minutes
                    # while the game's action lock is held.
                    return await _bounded(coro_factory())
                except discord.DiscordServerError as e:
                    last_exc = e
                except discord.HTTPException as e:
                    if int(getattr(e, "status", 0) or 0) >= 500:
                        last_exc = e
                    else:
                        raise
                except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as e:
                    last_exc = e
                if attempt < 2:
                    await asyncio.sleep(0.6 * (attempt + 1))
            logger.warning("Discord API 臨時失敗（%s）重試後仍失敗: %s", action, last_exc)
            if last_exc:
                raise last_exc
            raise RuntimeError(f"Discord API retry failed: {action}")

        if hasattr(gv, "_build_embed_async"):
            embed = await gv._build_embed_async(
                done=done,
                res=res,
                profit=profit,
                animating=animating,
                extra_msg=extra_msg,
                guild_id=channel.guild.id if channel.guild else None,
            )
        else:
            embed = gv.build_embed(
                done=done,
                res=res,
                profit=profit,
                animating=animating,
                extra_msg=extra_msg,
                guild_id=channel.guild.id if channel.guild else None,
            )
        current_view = view if view is not None else gv

        # Edit through the interaction's webhook, never the bot's own channel access: a
        # game can run where the bot cannot see the channel (403 Missing Access).
        # The InteractionMessage this returns edits through the same webhook later on,
        # so timeouts and dealer animations keep working there too.
        if interaction:
            if interaction.response.is_done():
                return await with_discord_retry(
                    lambda: interaction.edit_original_response(embed=embed, view=current_view, attachments=[]),
                    action="interaction.edit_original_response",
                )
            await with_discord_retry(
                lambda: interaction.response.edit_message(embed=embed, view=current_view, attachments=[]),
                action="interaction.response.edit_message",
            )
            return await with_discord_retry(
                lambda: interaction.original_response(),
                action="interaction.original_response",
            )
        if message_obj:
            return await with_discord_retry(
                lambda: message_obj.edit(embed=embed, view=current_view, attachments=[]),
                action="message_obj.edit",
            )
        return await with_discord_retry(
            lambda: channel.send(embed=embed, view=current_view),
            action="channel.send",
        )

    async def send_game(channel, gv, **kwargs):
        if (
            store is not None
            and getattr(gv, "session_id", None)
            and not getattr(gv, "_game_over", False)
            and not kwargs.get("animating", False)
        ):
            await store.call("checkpoint", gv.session_id, gv.snapshot())
        if not kwargs.get("interaction") and getattr(gv, "message", None) is not None:
            # The last message an interaction returned edits through its webhook;
            # a plain Message from discord would need the bot's channel access.
            kwargs["message_obj"] = gv.message
        message = await _send_game(channel, gv, **kwargs)
        gv.message = message
        return message


    class BetModal(discord.ui.Modal, title="自訂下注金額"):
        def __init__(self, view):
            super().__init__()
            self.view = view
            self.b_input = discord.ui.TextInput(label="主注 (最低 100)", default=str(view.base_bet), required=True)
            self.p_input = discord.ui.TextInput(label="對子旁注", default=str(view.p_bet), required=False)
            self.s_input = discord.ui.TextInput(label="21+3旁注", default=str(view.s_bet), required=False)
            self.add_item(self.b_input)
            self.add_item(self.p_input)
            self.add_item(self.s_input)

        async def on_submit(self, interaction: discord.Interaction):
            try:
                b = int(self.b_input.value)
                p = int(self.p_input.value or 0)
                s = int(self.s_input.value or 0)
                if b < 100 or p < 0 or s < 0:
                    raise ValueError
            except ValueError:
                return await interaction.response.send_message("請輸入有效正整數 (主注最低 100)", ephemeral=True)
            max_side = int(b * side_bet_ratio)
            if p + s > max_side:
                return await interaction.response.send_message(
                    f"旁注總和 ({p+s}) 不能超過主注的 {int(side_bet_ratio*100)}% ({max_side})",
                    ephemeral=True,
                )
            await interaction_defer_if_needed(interaction, thinking=False)
            async with self.view._callback_lock:
                if self.view.is_finished():
                    return await interaction_send(interaction, "這個下注畫面已經使用過了。", ephemeral=True)
                await ensure_user_exists_async(self.view.user.id, 50000)
                stats = await get_user_stats_async(self.view.user.id)
                if stats[0] < (b + p + s):
                    return await interaction_send(interaction, f"餘額不足！你目前有 {stats[0]} 東雲幣", ephemeral=True)
                self.view.base_bet = b
                self.view.max_side = max_side
                self.view.p_bet = p
                self.view.s_bet = s
                await interaction.edit_original_response(embed=await self.view._build_embed_async(), view=self.view)

    class SetupView(discord.ui.View):
        def __init__(self, user, base_bet, p_bet=0, s_bet=0):
            super().__init__(timeout=90)
            self.user, self.base_bet = user, base_bet
            self.p_bet, self.s_bet = p_bet, s_bet
            self.max_side = int(base_bet * side_bet_ratio)
            self._callback_lock = asyncio.Lock()

        async def _build_embed_async(self, err: str = "") -> discord.Embed:
            await ensure_user_exists_async(self.user.id, 50000)
            stats = await get_user_stats_async(self.user.id)
            bal = stats[0] if stats else 0
            embed = discord.Embed(title="🃏 21點 — 下注設定", color=0x2B2D31)
            err_prefix = f"❌ {err}\n" if err else ""
            embed.description = (
                f"{err_prefix}主注：`{self.base_bet}`\n"
                f"旁注剩餘額度：**`{self.max_side - (self.p_bet + self.s_bet)}`**\n"
                f"你的餘額：`{bal}`"
            )
            embed.add_field(name="🧧 對子旁注", value=f"下注金額：`{self.p_bet}`\n**同花對子**: 30倍\n**混合對子**: 5倍", inline=True)
            embed.add_field(name="🎯 21+3旁注", value=f"下注金額：`{self.s_bet}`\n**同花三條**: 50倍\n**同花順**: 25倍\n**三條**: 25倍\n**順子**: 10倍\n**同花**: 5倍", inline=True)
            return embed

        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            if interaction.user.id != self.user.id:
                await interaction.response.send_message("這不是你的牌局！", ephemeral=True)
                return False
            now = asyncio.get_running_loop().time()
            if hasattr(self, "last_action") and now - self.last_action < 2.0:
                await interaction.response.send_message("⚠️ 操作太快了！按鈕有 2 秒冷卻時間。", ephemeral=True)
                return False
            self.last_action = now
            return True

        @discord.ui.button(label="開始遊戲 (再來一局)", style=discord.ButtonStyle.success)
        @serialized_action
        async def start(self, inter, btn):
            if inter.user.id != self.user.id:
                return
            if self.is_finished():
                return await interaction_send(inter, "這個下注畫面已經使用過了。", ephemeral=True)
            if not feature_toggles.get("bj", True) or not get_is_event_active():
                return await inter.response.send_message("打烊", ephemeral=True)
            await inter.response.defer()
            await ensure_user_exists_async(self.user.id, 50000)
            total_cost = self.base_bet + self.p_bet + self.s_bet
            if not await debit_game(inter, self.user.id, total_cost, "21點開局扣款"):
                return await inter.followup.send("餘額不足、牌局已關閉或目前無法下注", ephemeral=True)
            self.stop()
            gv = BlackjackGame(self.user, self.base_bet, self.p_bet, self.s_bet, upfront_cost=total_cost, session_id=f"bj:{inter.id}")
            try:
                msg = await send_game(inter.channel, gv, interaction=inter)
            except Exception:
                logger.exception("21點 SetupView.start：開局畫面送出失敗，立即退款 session=%s user=%s", gv.session_id, inter.user.id)
                gv.stop()
                await refund_unstarted_game(gv.session_id, self.user.id, total_cost)
                try:
                    await interaction_send(inter, "❌ 牌局畫面送出失敗，已自動退回注金。", ephemeral=True)
                except Exception:
                    pass
                return
            if msg is not None:
                await gv.check_auto_bj(msg)
            else:
                logger.error("21點 SetupView.start：_send_game 未回傳訊息，立即退款 user=%s", inter.user.id)
                gv.stop()
                await refund_unstarted_game(gv.session_id, self.user.id, total_cost)

        @discord.ui.button(label="自訂下注金額", style=discord.ButtonStyle.primary)
        async def custom_bet(self, inter, btn):
            if inter.user.id != self.user.id:
                return
            await inter.response.send_modal(BetModal(self))

    class BlackjackGame(discord.ui.View):
        def __init__(self, user, bet, p_bet, s_bet, upfront_cost=0, session_id=None):
            super().__init__(timeout=90)
            self.user, self.bet, self.p_bet, self.s_bet = user, bet, p_bet, s_bet
            self.total_deducted = upfront_cost
            self.session_id = session_id
            self._pending_settlement = None
            self._game_over = False
            self.hand_bets = [bet]
            self.deck = get_deck()
            random.shuffle(self.deck)
            self.hands = [[self.deck.pop(), self.deck.pop()]]
            self.d_hand = [self.deck.pop(), self.deck.pop()]
            self.current_hand = 0
            self.hand_results = [None]
            self._action_lock = asyncio.Lock()
            self._auto_settling = False
            self.message = None
            self._cached_stats = None
            self.side_p, self.side_m = check_sidebets(self.hands[0], self.d_hand[0], p_bet, s_bet)
            self.update_buttons()

        def snapshot(self):
            return {"user_id": self.user.id, "bet": self.bet, "total_deducted": self.total_deducted,
                    "hands": self.hands, "dealer": self.d_hand, "deck": self.deck,
                    "hand_bets": self.hand_bets, "hand_results": self.hand_results,
                    "current_hand": self.current_hand, "side_p": self.side_p}

        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            if interaction.user.id != self.user.id:
                await interaction.response.send_message("這不是你的牌局！", ephemeral=True)
                return False
            if self._pending_settlement and not self._game_over:
                await interaction_defer_if_needed(interaction, thinking=False)
                async with self._action_lock:
                    await self.end(*self._pending_settlement[:4], interaction=interaction,
                                   message_obj=self.message, exp_gain=self._pending_settlement[4],
                                   exp_detail=self._pending_settlement[5])
                return False
            if self._game_over:
                return False
            if self._action_lock.locked():
                await interaction.response.send_message("⏳ 上一個操作仍在處理中，請稍候。", ephemeral=True)
                return False
            if self._auto_settling:
                await interaction.response.send_message("⏳ 起手 BlackJack 結算中，請稍候。", ephemeral=True)
                return False
            now = asyncio.get_running_loop().time()
            if hasattr(self, "last_action") and now - self.last_action < 1.0:
                await interaction.response.send_message("⚠️ 操作太快了！請慢慢點擊。", ephemeral=True)
                return False
            self.last_action = now
            return True

        async def _ack(self, inter):
            """Acknowledge a button press; on a network failure keep playing without it.

            Returns the interaction to render through, or None to edit the game's own
            message (which still works: it was returned by an earlier interaction).
            """
            try:
                await _bounded(inter.response.defer())
                return inter
            except Exception:
                logger.warning("21點按鈕回應失敗，改用原訊息繼續 session=%s user=%s",
                               self.session_id, self.user.id, exc_info=True)
                return None

        async def _edit(self, message=None, extra_msg="", interaction: discord.Interaction = None, done=False, res="", profit=0, animating=False):
            if interaction is None and message is None:
                message = self.message
            try:
                if interaction:
                    await send_game(interaction.channel, self, interaction=interaction, done=done, res=res, profit=profit, animating=animating, extra_msg=extra_msg)
                elif message:
                    await send_game(message.channel, self, message_obj=message, done=done, res=res, profit=profit, animating=animating, extra_msg=extra_msg)
            except Exception:
                logger.exception("21點渲染錯誤 user=%s", self.user.id)

        async def _build_embed_async(self, **kwargs):
            if kwargs.get("animating") and self._cached_stats is not None:
                stats = self._cached_stats
            else:
                stats = await get_user_stats_async(self.user.id)
                self._cached_stats = stats
            return blackjack_ui.build_game_embed(self, stats, **kwargs)

        @property
        def p_hand(self):
            return self.hands[self.current_hand]

        def update_buttons(self):
            if len(self.hands) == 1 and len(self.p_hand) == 2 and calculate_score(self.p_hand) == 21:
                for c in self.children:
                    c.disabled = True
                return
            values = {"2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7, "8": 8, "9": 9, "10": 10, "J": 10, "Q": 10, "K": 10, "A": 11}
            can_split = len(self.hands) == 1 and len(self.p_hand) == 2 and values[self.p_hand[0]["rank"]] == values[self.p_hand[1]["rank"]]
            can_double = len(self.p_hand) == 2
            for c in self.children:
                if c.label == "分牌":
                    c.disabled = not can_split
                elif c.label == "雙倍":
                    c.disabled = not can_double
                elif c.label == "投降":
                    c.disabled = len(self.p_hand) > 2 or len(self.hands) > 1
                elif c.label == "要牌":
                    c.disabled = calculate_score(self.p_hand) > 21

        async def check_auto_bj(self, message):
            if len(self.p_hand) == 2 and calculate_score(self.p_hand) == 21:
                async with self._action_lock:
                    if getattr(self, "_game_over", False):
                        return
                    self._auto_settling = True
                    for c in self.children:
                        c.disabled = True
                    try:
                        await self._edit(message=message, extra_msg="🌟 起手 BlackJack，正在自動結算...")
                        await asyncio.sleep(1.5)
                        await self.advance_hand(message_obj=message)
                    except Exception:
                        logger.exception("21點 check_auto_bj 自動結算失敗 user=%s", self.user.id)
                    finally:
                        self._auto_settling = False

        async def end(self, res, prof, win=False, is_push=False, message_obj=None, interaction=None, exp_gain=0, exp_detail=""):
            if getattr(self, "_game_over", False):
                return
            if interaction is None and message_obj is None:
                message_obj = self.message
            self._pending_settlement = self._pending_settlement or (res, prof, win, is_push, exp_gain, exp_detail)
            res, prof, win, is_push, exp_gain, exp_detail = self._pending_settlement
            total_p = prof + getattr(self, "side_p", 0)
            settlement_credit = self.total_deducted + total_p
            try:
                if store is not None and self.session_id:
                    from bot_modules import domain_sync
                    uid = str(self.user.id)
                    credits = {uid: settlement_credit}
                    reasons = {uid: [[settlement_credit, "21點遊戲結算"]]}
                    if domain_sync.CASINO_RECOVERY_SHARE_ENABLED and total_p < 0:
                        beneficiary = str(domain_sync.CASINO_RECOVERY_SHARE_TARGET_ID or "").strip()
                        share = int(-total_p * domain_sync.CASINO_RECOVERY_SHARE_RATE)
                        if beneficiary and share > 0:
                            credits[beneficiary] = credits.get(beneficiary, 0) + share
                            reasons.setdefault(beneficiary, []).append(
                                [share, f"{domain_sync.CASINO_RECOVERY_SHARE_REASON_PREFIX}｜21點回收切割"])
                    started = time.monotonic()
                    receipt = await store.finish(self.session_id, credits, {uid: (win, total_p, is_push)}, reasons,
                                                 experience={uid: exp_gain})
                    took = time.monotonic() - started
                    if took > 5:
                        logger.warning("21點結算寫入很慢 %.1f 秒 session=%s", took, self.session_id)
                    exp_gain = int(receipt.get("experience", {}).get(uid, 0))
                    if uid not in receipt["results"]:
                        res, prof, exp_gain = "牌局已中斷，已依紀錄退回注金。", 0, 0
                        self.side_p = 0
                else:
                    await update_game_result_async(self.user.id, settlement_credit, total_p, win, is_push)
            except Exception:
                logger.exception("21點結算待恢復 session=%s", self.session_id)
                for c in self.children:
                    c.disabled = c is not self.stand
                # Edit Discord directly without DB checkpoint/stats queries so the retry
                # button actually becomes clickable even while MySQL is down or settling.
                try:
                    if interaction is not None:
                        await _bounded(interaction.edit_original_response(view=self))
                    elif message_obj is not None:
                        await _bounded(message_obj.edit(view=self))
                except Exception:
                    logger.warning("21點結算失敗重啟重試按鈕時更新畫面失敗 session=%s", self.session_id, exc_info=True)
                if interaction:
                    await interaction_send(interaction, "結算暫時失敗，已保留結果；請稍後再按「停牌」按鈕重試。", ephemeral=True)
                return
            self._game_over = True
            self.stop()

            if exp_gain > 0:
                if store is None or not self.session_id:
                    if await allowed(bot, self.user.id):
                        await ensure_user_exists_async(self.user.id, 50000)
                        await add_user_exp_async(self.user.id, exp_gain)
                    else:
                        exp_gain = 0
            if exp_gain > 0:
                res = f"{res}\n✨ 經驗值 `+{exp_gain}`"
            else:
                res = f"{res}\n🧊 本局未發放 EXP"
            if exp_detail:
                res = f"{res}\n{exp_detail}"

            for c in self.children:
                c.disabled = True
            stats = await get_user_stats_async(self.user.id)
            nv = NewGameView(self.user, self.bet, self.p_bet, self.s_bet, stats[0] if stats else 0)
            try:
                await send_game(
                    message_obj.channel if message_obj else interaction.channel,
                    self,
                    interaction=interaction,
                    message_obj=message_obj,
                    view=nv,
                    done=True,
                    res=res,
                    profit=prof,
                )
            except Exception:
                # The payout is already committed; only the result screen failed.
                logger.exception("21點已結算但結果畫面更新失敗 session=%s user=%s", self.session_id, self.user.id)

        async def advance_hand(self, message_obj=None, interaction=None):
            if getattr(self, "_game_over", False):
                return
            if self.current_hand < len(self.hands) - 1:
                self.current_hand += 1
                self.update_buttons()
                await self._edit(message=message_obj, interaction=interaction, extra_msg=f"👉 換第 {self.current_hand+1} 手牌")
                if len(self.p_hand) == 2 and calculate_score(self.p_hand) == 21:
                    await asyncio.sleep(1.5)
                    await self.advance_hand(message_obj=message_obj, interaction=interaction)
            else:
                await self.resolve_dealer(message_obj=message_obj, interaction=interaction)

        async def resolve_dealer(self, message_obj=None, interaction=None):
            if getattr(self, "_game_over", False):
                return
            need_dealer = any(hand is None for hand in self.hand_results)
            for c in self.children:
                c.disabled = True
            await self._edit(message=message_obj, interaction=interaction, animating=True)
            if need_dealer:
                await asyncio.sleep(1.2)
                while calculate_score(self.d_hand) < 17 and len(self.d_hand) < 5:
                    self.d_hand.append(self.deck.pop())
                    await self._edit(message=message_obj, interaction=None, animating=True)
                    await asyncio.sleep(1.2)
            total_prof, final_res_texts = 0, []
            total_exp_gain = 0
            exp_detail_texts = []
            for i, hand in enumerate(self.hands):
                if self.hand_results[i] is not None:
                    r, p, w = self.hand_results[i]
                    final_res_texts.append(f"第 {i+1} 手: {r}" if len(self.hands) > 1 else r)
                    hand_profit = p
                    total_prof += hand_profit
                    hand_exp_base = roll_gamble_exp_from_bet(self.hand_bets[i])
                    hand_exp_award = experience_award(hand_exp_base, hand_profit)
                    total_exp_gain += hand_exp_award
                    if len(self.hands) > 1:
                        exp_detail_texts.append(f"第 {i+1} 手 EXP `+{hand_exp_award}`")
                    continue
                outcome, hand_profit = resolve_hand(hand, self.d_hand, self.hand_bets[i])
                final_res_texts.append(blackjack_ui.OUTCOME_MESSAGES[outcome])
                total_prof += hand_profit
                hand_exp_base = roll_gamble_exp_from_bet(self.hand_bets[i])
                hand_exp_award = experience_award(hand_exp_base, hand_profit)
                total_exp_gain += hand_exp_award
                if len(self.hands) > 1:
                    exp_detail_texts.append(f"第 {i+1} 手 EXP `+{hand_exp_award}`")
            final_msg = "\n".join(final_res_texts)
            total_combined = total_prof + getattr(self, "side_p", 0)
            exp_detail = ""
            if len(self.hands) > 1 and exp_detail_texts:
                exp_detail = "🧮 分牌 EXP 明細\n" + "\n".join(exp_detail_texts)
            await self.end(
                final_msg,
                total_prof,
                total_combined > 0,
                total_combined == 0,
                message_obj=message_obj,
                interaction=interaction,
                exp_gain=total_exp_gain,
                exp_detail=exp_detail,
            )

        @discord.ui.button(label="要牌", style=discord.ButtonStyle.success)
        async def hit(self, inter, btn):
            if inter.user.id != self.user.id:
                return
            async with self._action_lock:
                if getattr(self, "_game_over", False):
                    return
                it = await self._ack(inter)
                self.p_hand.append(self.deck.pop())
                self.update_buttons()
                ps = calculate_score(self.p_hand)
                if ps > 21 or len(self.p_hand) == 5:
                    if ps > 21:
                        self.hand_results[self.current_hand] = ("爆牌輸了", -self.hand_bets[self.current_hand], False)
                    await self.advance_hand(interaction=it, message_obj=self.message)
                else:
                    await self._edit(interaction=it)

        async def on_timeout(self):
            async with self._action_lock:
                if self._auto_settling:
                    return
                if self._pending_settlement and not self._game_over:
                    await self.end(*self._pending_settlement[:4], message_obj=self.message,
                                   exp_gain=self._pending_settlement[4], exp_detail=self._pending_settlement[5])
                    return
                if not getattr(self, "_game_over", False) and self.message:
                    logger.info("21點逾時自動結算 session=%s user=%s", self.session_id, self.user.id)
                    # Resolve the existing hands instead of silently abandoning a paid game.
                    while self.current_hand < len(self.hands) - 1:
                        self.current_hand += 1
                    await self.resolve_dealer(message_obj=self.message)

        @discord.ui.button(label="停牌", style=discord.ButtonStyle.danger)
        async def stand(self, inter, btn):
            if inter.user.id != self.user.id:
                return
            async with self._action_lock:
                if getattr(self, "_game_over", False):
                    return
                it = await self._ack(inter)
                await self.advance_hand(interaction=it, message_obj=self.message)

        @discord.ui.button(label="投降", style=discord.ButtonStyle.secondary)
        async def surrender(self, inter, btn):
            if inter.user.id != self.user.id:
                return
            async with self._action_lock:
                if getattr(self, "_game_over", False):
                    return
                it = await self._ack(inter)
                if len(self.p_hand) > 2 or len(self.hands) > 1:
                    return await interaction_send(inter, "目前無法投降。", ephemeral=True)
                self.hand_results[self.current_hand] = ("這樣就投降了嗎，雜魚～", -(self.hand_bets[self.current_hand] // 2), False)
                await self.advance_hand(interaction=it, message_obj=self.message)

        @discord.ui.button(label="雙倍", style=discord.ButtonStyle.primary)
        async def double_down(self, inter, btn):
            if inter.user.id != self.user.id:
                return
            async with self._action_lock:
                if getattr(self, "_game_over", False):
                    return
                it = await self._ack(inter)
                if len(self.p_hand) != 2:
                    return await interaction_send(inter, "目前無法雙倍加注。", ephemeral=True)
                extra_cost = self.hand_bets[self.current_hand]
                if not await debit_game(inter, self.user.id, extra_cost, "21點雙倍加注", self.session_id):
                    return await inter.followup.send("餘額不足、牌局已關閉或目前無法下注", ephemeral=True)
                self.total_deducted += extra_cost
                self.hand_bets[self.current_hand] *= 2
                self.p_hand.append(self.deck.pop())
                if calculate_score(self.p_hand) > 21:
                    self.hand_results[self.current_hand] = ("你爆牌囉～小丑～", -self.hand_bets[self.current_hand], False)
                await self.advance_hand(interaction=it, message_obj=self.message)

        @discord.ui.button(label="分牌", style=discord.ButtonStyle.primary)
        async def split(self, inter, btn):
            if inter.user.id != self.user.id:
                return
            async with self._action_lock:
                if getattr(self, "_game_over", False):
                    return
                it = await self._ack(inter)
                values = {"2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7, "8": 8, "9": 9, "10": 10, "J": 10, "Q": 10, "K": 10, "A": 11}
                can_split = (
                    len(self.hands) == 1
                    and len(self.p_hand) == 2
                    and values[self.p_hand[0]["rank"]] == values[self.p_hand[1]["rank"]]
                )
                if not can_split:
                    return await interaction_send(inter, "目前無法分牌。", ephemeral=True)
                if not await debit_game(inter, self.user.id, self.bet, "21點分牌加注", self.session_id):
                    return await inter.followup.send("餘額不足、牌局已關閉或目前無法下注", ephemeral=True)
                self.total_deducted += self.bet
                self.is_split, c1, c2 = True, self.hands[0][0], self.hands[0][1]
                self.hands, self.hand_results, self.hand_bets = [[c1, self.deck.pop()], [c2, self.deck.pop()]], [None, None], [self.bet, self.bet]
                self.update_buttons()
                await self._edit(interaction=it, extra_msg="✌️ 你選擇了分牌！")
                if calculate_score(self.p_hand) == 21:
                    await asyncio.sleep(1.5)
                    await self.advance_hand(interaction=None, message_obj=self.message)

    class ConfirmAllInView(discord.ui.View):
        def __init__(self, user, parent_msg, parent_view=None):
            super().__init__(timeout=30)
            self.user, self.parent_msg, self.parent_view = user, parent_msg, parent_view
            self._callback_lock = asyncio.Lock()

        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            if interaction.user.id != self.user.id:
                return False
            return True

        @discord.ui.button(label="確定 All In！", style=discord.ButtonStyle.danger)
        @serialized_action
        async def confirm(self, inter, btn):
            if self.is_finished():
                return await interaction_send(inter, "這個確認畫面已經使用過了。", ephemeral=True)
            if not feature_toggles.get("bj", True) or not get_is_event_active():
                return await inter.response.send_message("打烊", ephemeral=True)
            await interaction_defer_if_needed(inter, thinking=False)

            async def _run_confirm():
                if self.parent_view is not None and self.parent_view.is_finished():
                    self.stop()
                    return await interaction_send(inter, "原結算畫面已使用過，請重新開局。", ephemeral=True)
                stats = await get_user_stats_async(self.user.id)
                all_in_amount = int((stats[0] if stats else 0) or 0)
                if all_in_amount < 100:
                    return await interaction_send(inter, "去乞討吧雜魚", ephemeral=True)
                if not await debit_game(inter, self.user.id, all_in_amount, "21點 All In 開局扣款"):
                    return await interaction_send(inter, "餘額不足（可能剛轉帳/變動），請重新開局。", ephemeral=True)
                if self.parent_view is not None:
                    self.parent_view.stop()
                self.stop()
                try:
                    await inter.edit_original_response(content="🔥 All In 已確認！正在為你開牌...", view=None)
                except Exception:
                    pass
                try:
                    await self.parent_msg.delete()
                except Exception:
                    pass
                gv = BlackjackGame(self.user, all_in_amount, 0, 0, upfront_cost=all_in_amount, session_id=f"bj:{inter.id}")
                try:
                    # A public follow-up: it and its later edits go through the interaction
                    # webhook, so the bot does not need access to the channel.
                    if store is not None:
                        await store.call("checkpoint", gv.session_id, gv.snapshot())
                    msg = await inter.followup.send(embed=await gv._build_embed_async(
                        guild_id=inter.guild.id if inter.guild else None), view=gv, wait=True)
                except Exception:
                    logger.exception("21點 All In 開局畫面送出失敗，立即退款 session=%s user=%s", gv.session_id, self.user.id)
                    gv.stop()
                    await refund_unstarted_game(gv.session_id, self.user.id, all_in_amount)
                    try:
                        await interaction_send(inter, "❌ All In 牌局畫面送出失敗，已自動退回注金。", ephemeral=True)
                    except Exception:
                        pass
                    return
                gv.message = msg
                await gv.check_auto_bj(msg)

            if self.parent_view is not None:
                async with self.parent_view._callback_lock:
                    await _run_confirm()
            else:
                await _run_confirm()

    class NewGameView(discord.ui.View):
        def __init__(self, user, last_bet, last_p_bet, last_s_bet, current_bal):
            super().__init__(timeout=90)
            self.user, self.last_bet, self.last_p_bet, self.last_s_bet, self.current_bal = user, last_bet, last_p_bet, last_s_bet, current_bal
            self._callback_lock = asyncio.Lock()

        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            if interaction.user.id != self.user.id:
                return False
            return True

        @discord.ui.button(label="再來一局", style=discord.ButtonStyle.success)
        @serialized_action
        async def again(self, inter, btn):
            if inter.user.id != self.user.id:
                return
            if self.is_finished():
                return await interaction_send(inter, "這個重賽畫面已經使用過了。", ephemeral=True)
            if not feature_toggles.get("bj", True) or not get_is_event_active():
                return await inter.response.send_message("打烊", ephemeral=True)
            await inter.response.defer()
            total_cost = self.last_bet + self.last_p_bet + self.last_s_bet
            if not await debit_game(inter, self.user.id, total_cost, "21點開局扣款"):
                return await inter.followup.send("餘額不足、牌局已關閉或目前無法下注", ephemeral=True)
            self.stop()
            gv = BlackjackGame(self.user, self.last_bet, self.last_p_bet, self.last_s_bet, upfront_cost=total_cost, session_id=f"bj:{inter.id}")
            try:
                msg = await send_game(inter.channel, gv, interaction=inter)
            except Exception:
                logger.exception("21點 NewGameView.again：開局畫面送出失敗，立即退款 session=%s user=%s", gv.session_id, inter.user.id)
                gv.stop()
                await refund_unstarted_game(gv.session_id, self.user.id, total_cost)
                try:
                    await interaction_send(inter, "❌ 牌局畫面送出失敗，已自動退回注金。", ephemeral=True)
                except Exception:
                    pass
                return
            if msg is not None:
                await gv.check_auto_bj(msg)
            else:
                logger.error("21點 NewGameView.again：_send_game 未回傳訊息，立即退款 user=%s", inter.user.id)
                gv.stop()
                await refund_unstarted_game(gv.session_id, self.user.id, total_cost)

        @discord.ui.button(label="雙倍再局 (Double)", style=discord.ButtonStyle.primary)
        @serialized_action
        async def double_again(self, inter, btn):
            if inter.user.id != self.user.id:
                return
            if self.is_finished():
                return await interaction_send(inter, "這個重賽畫面已經使用過了。", ephemeral=True)
            if not feature_toggles.get("bj", True) or not get_is_event_active():
                return await inter.response.send_message("打烊", ephemeral=True)
            await inter.response.defer()
            new_bet = self.last_bet * 2
            total_cost = new_bet + self.last_p_bet + self.last_s_bet
            if not await debit_game(inter, self.user.id, total_cost, "21點開局扣款"):
                return await inter.followup.send("餘額不足、牌局已關閉或目前無法下注", ephemeral=True)
            self.stop()
            gv = BlackjackGame(self.user, new_bet, self.last_p_bet, self.last_s_bet, upfront_cost=total_cost, session_id=f"bj:{inter.id}")
            try:
                msg = await send_game(inter.channel, gv, interaction=inter)
            except Exception:
                logger.exception("21點 NewGameView.double_again：開局畫面送出失敗，立即退款 session=%s user=%s", gv.session_id, inter.user.id)
                gv.stop()
                await refund_unstarted_game(gv.session_id, self.user.id, total_cost)
                try:
                    await interaction_send(inter, "❌ 牌局畫面送出失敗，已自動退回注金。", ephemeral=True)
                except Exception:
                    pass
                return
            if msg is not None:
                await gv.check_auto_bj(msg)
            else:
                logger.error("21點 NewGameView.double_again：_send_game 未回傳訊息，立即退款 user=%s", inter.user.id)
                gv.stop()
                await refund_unstarted_game(gv.session_id, self.user.id, total_cost)

        @discord.ui.button(label="修改下注", style=discord.ButtonStyle.secondary)
        @serialized_action
        async def modify_bet(self, inter, btn):
            if inter.user.id != self.user.id:
                return
            if self.is_finished():
                return await interaction_send(inter, "這個重賽畫面已經使用過了。", ephemeral=True)
            self.stop()
            # Turn this message into the bet screen in place (through the interaction,
            # so it works where the bot cannot see the channel).
            setup = SetupView(self.user, self.last_bet, self.last_p_bet, self.last_s_bet)
            await inter.response.defer()
            await inter.edit_original_response(embed=await setup._build_embed_async(), view=setup)

        @discord.ui.button(label="All In (全押)", style=discord.ButtonStyle.danger)
        @serialized_action
        async def all_in(self, inter, btn):
            if inter.user.id != self.user.id:
                return
            if self.is_finished():
                return await interaction_send(inter, "這個重賽畫面已經使用過了。", ephemeral=True)
            cv = ConfirmAllInView(self.user, inter.message, parent_view=self)
            await inter.response.send_message("⚠️ 警告：要全押嗎雜魚？", view=cv, ephemeral=True)

    @bot.tree.command(name="bj", description="開始 21 點")
    @app_commands.describe(bet="注額")
    async def bj(interaction: discord.Interaction, bet: int = 1000):
        if not feature_toggles.get("bj", True):
            return await interaction_send(interaction, "⛔ `/bj` 目前暫時關閉中。", ephemeral=True)
        if not get_is_event_active():
            return await interaction_send(interaction, "打烊", ephemeral=True)
        if bet < 100:
            return await interaction_send(interaction, "低消 100", ephemeral=True)
        await interaction_defer_if_needed(interaction)
        await ensure_user_exists_async(interaction.user.id, 50000)
        sv = SetupView(interaction.user, bet)
        await interaction_send(interaction, embed=await sv._build_embed_async(), view=sv)


__all__ = ["register_blackjack_commands"]
