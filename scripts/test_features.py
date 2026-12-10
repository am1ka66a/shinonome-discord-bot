"""Controller tests with immediate mocked I/O; no event-loop sockets or login."""
import asyncio
import inspect
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import aiohttp
import discord
from discord.ext import commands
from bot_modules import admin_commands, bot_core, state_repo
from bot_modules.commands import blackjack, duel, economy, fun
from bot_modules.runtime import policy
from test_regressions import context, interaction, nested_class, ROOT

class FeatureTests(unittest.TestCase):
    def setUp(self):
        self.bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        self.ctx = context()
        self.ctx["ALLOWED_HOST_IDS"] = [2]
        self.ctx["get_user_stats_async"] = AsyncMock(return_value=(1000, 0, 0, 0))
        self.ctx["roll_gamble_exp_from_bet"] = lambda bet: 0
        # Discord View only needs a completion Future during these unit tests.
        # Scheduling/concurrency is tested separately by CI's real event loop.
        self.loop = Mock()
        self.loop.get_debug.return_value = False
        self.loop.create_future.side_effect = lambda: asyncio.Future(loop=self.loop)
        # Time limits need a real loop; here calls simply run to completion.
        async def passthrough(awaitable):
            return await awaitable
        patcher = patch.object(blackjack, "_bounded", passthrough)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_now(self, coroutine):
        try:
            with patch("asyncio.get_running_loop", return_value=self.loop):
                try:
                    yielded = coroutine.send(None)
                except StopIteration as done:
                    return done.value
                self.fail(f"Unexpected unmocked scheduling: {yielded!r}")
        finally:
            coroutine.close()

    def make_view(self, cls, *args, **kwargs):
        with patch("asyncio.get_running_loop", return_value=self.loop):
            view = cls(*args, **kwargs)
        self.addCleanup(view.stop)
        return view

    def test_blackjack_failed_payout_keeps_result_for_retry(self):
        self.bot.game_store = SimpleNamespace(finish=AsyncMock(side_effect=[RuntimeError("DB failed"),
            {"results": {"1": [True, 100, False]}, "credits": {"1": 200}}]), call=AsyncMock())
        blackjack.register_blackjack_commands(self.bot, self.ctx)
        setup = nested_class(self.bot, "bj", "SetupView")
        game_cls = inspect.getclosurevars(setup.start.__wrapped__).nonlocals["BlackjackGame"]
        game = self.make_view(game_cls, SimpleNamespace(id=1, display_name="a"), 100, 0, 0,
                              upfront_cost=100, session_id="bj:1")
        game.message = SimpleNamespace(channel=SimpleNamespace(guild=None), edit=AsyncMock())
        self.run_now(game.end("贏", 100, True, False, message_obj=game.message))
        self.assertFalse(game._game_over)
        self.run_now(game.end("不可覆蓋原結果", 999, False, message_obj=game.message))
        self.assertTrue(game._game_over)
        self.assertEqual(self.bot.game_store.finish.await_args_list[0], self.bot.game_store.finish.await_args_list[1])

    def test_duel_failed_payout_timeout_retries_payout_without_refund(self):
        self.bot.game_store = SimpleNamespace(finish=AsyncMock(side_effect=[RuntimeError("DB failed"),
            {"credits": {"1": 150, "2": 50}, "reason": "分配"}]))
        duel.register_duel_commands(self.bot, self.ctx)
        invite = nested_class(self.bot, "duel", "EDuelInviteView")
        match_cls = inspect.getclosurevars(invite.accept.__wrapped__).nonlocals["EDuelMatch"]
        match = match_cls(SimpleNamespace(id=1), SimpleNamespace(id=2), 100, "duel:1")
        match.scores = {1: 3, 2: 1}
        match.pending_outcome = "payout"
        match.view = SimpleNamespace(stop=Mock())
        with self.assertRaises(RuntimeError):
            self.run_now(match.finish_pending())
        self.assertFalse(match.settled)
        self.run_now(match.handle_timeout(match.view))
        self.assertTrue(match.settled)
        self.assertEqual(self.bot.game_store.finish.await_args_list[0], self.bot.game_store.finish.await_args_list[1])
        self.assertNotIn("refund", self.bot.game_store.finish.call_args.kwargs)

    def test_blackjack_edits_through_the_interaction_not_the_bots_channel_access(self):
        # The bot may not see the channel (403 Missing Access): every screen, the result
        # included, must go through the interaction webhook, never Message.edit.
        self.bot.game_store = SimpleNamespace(finish=AsyncMock(return_value={
            "results": {"1": [True, 100, False]}, "credits": {"1": 200}}), call=AsyncMock())
        blackjack.register_blackjack_commands(self.bot, self.ctx)
        setup = nested_class(self.bot, "bj", "SetupView")
        game_cls = inspect.getclosurevars(setup.start.__wrapped__).nonlocals["BlackjackGame"]
        game = self.make_view(game_cls, SimpleNamespace(id=1, display_name="a"), 100, 0, 0,
                              upfront_cost=100, session_id="bj:hook")
        channel = SimpleNamespace(guild=None)
        hooked = SimpleNamespace(channel=channel, edit=AsyncMock())
        raw = SimpleNamespace(channel=channel, edit=AsyncMock(side_effect=AssertionError("needs channel access")))
        inter = SimpleNamespace(channel=channel, message=raw,
                                response=SimpleNamespace(is_done=lambda: True),
                                edit_original_response=AsyncMock(return_value=hooked))
        self.run_now(game._edit(interaction=inter, extra_msg="hit"))
        inter.edit_original_response.assert_awaited_once()
        self.assertIs(game.message, hooked)
        self.run_now(game._edit(message=raw, animating=True))   # dealer animation / timeout: no interaction
        hooked.edit.assert_awaited_once()
        self.run_now(game.end("贏", 100, True, False, message_obj=raw, interaction=inter))
        self.assertTrue(game._game_over)
        self.assertEqual(inter.edit_original_response.await_count, 2)
        raw.edit.assert_not_awaited()

    def blackjack_game(self, sid):
        self.bot.game_store = SimpleNamespace(finish=AsyncMock(return_value={
            "results": {"1": [True, 100, False]}, "credits": {"1": 200}}), call=AsyncMock())
        blackjack.register_blackjack_commands(self.bot, self.ctx)
        setup = nested_class(self.bot, "bj", "SetupView")
        game_cls = inspect.getclosurevars(setup.start.__wrapped__).nonlocals["BlackjackGame"]
        game = self.make_view(game_cls, SimpleNamespace(id=1, display_name="a"), 100, 0, 0,
                              upfront_cost=100, session_id=sid)
        game.hands = [[{"rank": "2", "suit": "♠"}, {"rank": "3", "suit": "♠"}]]
        game.deck.append({"rank": "4", "suit": "♥"})
        game.message = SimpleNamespace(channel=SimpleNamespace(guild=None), edit=AsyncMock())
        return game

    def test_blackjack_keeps_playing_when_a_button_ack_fails(self):
        # A dropped connection on the button's acknowledgement must not freeze the game:
        # the card is still dealt and shown on the game's own message.
        game = self.blackjack_game("bj:ack")
        inter = SimpleNamespace(user=SimpleNamespace(id=1),
                                response=SimpleNamespace(defer=AsyncMock(side_effect=aiohttp.ClientOSError(104, "reset"))))
        shown = game.message
        self.run_now(game.hit.callback(inter))
        self.assertEqual(len(game.hands[0]), 3)
        shown.edit.assert_awaited_once()

    def test_blackjack_retries_a_discord_call_after_a_connection_reset(self):
        game = self.blackjack_game("bj:retry")
        shown = game.message
        shown.edit = AsyncMock(side_effect=[aiohttp.ClientOSError(104, "reset"), shown])
        with patch("asyncio.sleep", AsyncMock()):
            self.run_now(game._edit(extra_msg="retry"))
        self.assertEqual(shown.edit.await_count, 2)
        self.assertIs(game.message, shown)

    def test_blackjack_uses_committed_experience_receipt_without_second_award(self):
        self.bot.game_store=SimpleNamespace(finish=AsyncMock(return_value={
            'results':{'1':[True,100,False]},'credits':{'1':200},'experience':{'1':50}}),call=AsyncMock())
        blackjack.register_blackjack_commands(self.bot,self.ctx)
        setup=nested_class(self.bot,'bj','SetupView')
        game_cls=inspect.getclosurevars(setup.start.__wrapped__).nonlocals['BlackjackGame']
        game=self.make_view(game_cls,SimpleNamespace(id=1,display_name='a'),100,0,0,upfront_cost=100,session_id='bj:exp')
        game.message=SimpleNamespace(channel=SimpleNamespace(guild=None),edit=AsyncMock())
        self.run_now(game.end('win',100,True,False,message_obj=game.message,exp_gain=50))
        self.assertTrue(game._game_over)
        self.ctx['add_user_exp_async'].assert_not_awaited()
        self.assertEqual(self.bot.game_store.finish.call_args.kwargs['experience'],{'1':50})

    def test_banned_user_cannot_claim_existing_packet(self):
        self.bot.blacklist_checker = AsyncMock(return_value=True)
        economy.register_economy_commands(self.bot, self.ctx)
        packet = self.make_view(nested_class(self.bot, "redpacket", "RedPacketView"), 1, 100, 1)
        self.run_now(packet.children[0].callback(interaction()))
        self.ctx["credit_balance_with_log_async"].assert_not_awaited()
        self.assertEqual(packet.left_amount, 100)

    def test_banned_user_cannot_use_old_blackjack_start_button(self):
        self.bot.blacklist_checker = AsyncMock(return_value=True)
        blackjack.register_blackjack_commands(self.bot, self.ctx)
        view = self.make_view(nested_class(self.bot, "bj", "SetupView"), SimpleNamespace(id=2), 100)
        self.run_now(view.children[0].callback(interaction()))
        self.ctx["try_deduct_balance_async"].assert_not_awaited()

    def audit_case(self, audit):
        self.bot.message_audit = audit
        fun.register_fun_commands(self.bot, self.ctx)
        inter = interaction(command="say")
        inter.guild = SimpleNamespace(id=1)
        channel = Mock(spec=discord.TextChannel)
        channel.guild, channel.id, channel.mention = inter.guild, 2, "<#2>"
        channel.send = AsyncMock(return_value=SimpleNamespace(id=30, jump_url="https://discord.com/channels/1/2/30"))
        inter.channel = channel
        async def direct(function, *args):
            return function(*args)
        with patch.object(fun.asyncio, "to_thread", new=direct):
            self.run_now(self.bot.tree.get_command("say").callback(inter, text="announcement"))
        return inter, channel

    def test_say_audit_unavailable_prevents_unrecorded_send(self):
        with self.assertLogs("bot_modules.commands.fun", level="ERROR"):
            inter, channel = self.audit_case(Mock(side_effect=RuntimeError("audit unavailable")))
        channel.send.assert_not_awaited()
        self.assertIn("尚未發送", inter.followup.send.call_args.args[0])

    def test_say_sent_but_final_audit_failed_is_not_sent_again(self):
        with self.assertLogs("bot_modules.commands.fun", level="ERROR"):
            inter, channel = self.audit_case(Mock(side_effect=[None, RuntimeError("audit unavailable")]))
        channel.send.assert_awaited_once()
        self.assertIn("已發送", inter.followup.send.call_args.args[0])
        self.assertIn("保留此訊息連結", inter.followup.send.call_args.args[0])

    def test_feature_setting_is_saved_before_memory_changes(self):
        self.bot.settings_lock = asyncio.Lock()
        self.ctx["FEATURE_TOGGLES"] = {"bj": True}
        admin_commands.register_admin_commands(self.bot, self.ctx)
        async def direct(function, *args):
            return function(*args)
        with patch.object(state_repo, "save_setting", side_effect=RuntimeError("DB unavailable")), \
                patch.object(admin_commands.asyncio, "to_thread", new=direct), self.assertRaises(RuntimeError):
            self.run_now(self.bot.tree.get_command("admin_feature_toggle").callback(interaction(), "bj", False))
        self.assertTrue(self.ctx["FEATURE_TOGGLES"]["bj"])

    def test_reset_requires_owner_confirmation_and_runs_once(self):
        from bot_modules import maintenance
        admin_commands.register_admin_commands(self.bot, self.ctx)
        async def direct(function, *args):
            return function(*args)
        with patch.object(admin_commands.asyncio, "to_thread", new=direct), \
                patch.object(maintenance, "preview_reset", return_value=(2, 3000)), \
                patch.object(maintenance, "reset_balances", return_value={"accounts": 2}) as reset:
            inter = interaction(command="resetall_zero")
            self.run_now(self.bot.tree.get_command("resetall_zero").callback(inter))
            view = inter.followup.send.call_args.kwargs["view"]
            self.addCleanup(view.stop)
            reset.assert_not_called()
            self.run_now(view.children[0].callback(interaction(uid=99)))
            reset.assert_not_called()
            self.run_now(view.children[0].callback(interaction()))
            self.run_now(view.children[0].callback(interaction()))
            reset.assert_called_once_with(str(inter.id), 2, 0, False)

    def test_full_registration_installs_durable_services_without_connecting(self):
        source = (ROOT / "bot.py").read_text(encoding="utf-8").split("MEMBERS_INTENT_FALLBACK_FLAG =")[0]
        namespace = {"__name__": "offline_registration_test", "__file__": str(ROOT / "bot.py")}
        with patch("dotenv.load_dotenv"), patch.object(bot_core, "configure_stdio_line_buffering"), \
                patch("bot_modules.db.get_db_connection", side_effect=AssertionError("unexpected DB access")):
            exec(compile(source, str(ROOT / "bot.py"), "exec"), namespace)
        bot = namespace["bot"]
        self.assertIsNotNone(bot.game_store)
        self.assertIsNotNone(bot.blacklist_checker)
        self.assertIsNotNone(bot.message_audit)
        self.assertIn("game_recovery_task", namespace["_event_tasks"])
        self.assertIsNone(bot.tree.get_command("admin_milestone_guild"))
        self.assertIsNotNone(bot.tree.get_command("level"))
        self.assertIsNotNone(bot.tree.get_command("setlevel"))
        audit = bot.tree.get_command("admin_audit")
        self.assertEqual({cmd.name for cmd in audit.commands}, {"account", "resets", "pending", "health", "reconcile", "ai"})
        self.assertEqual(audit.default_permissions, discord.Permissions(administrator=True))

    def test_level_query_keeps_progress_without_milestone_rewards(self):
        self.ctx["resolve_slash_target"].return_value = (None, None)
        self.ctx["get_level_stats_async"].return_value = (12345, 20)
        self.ctx["calc_level_from_exp"] = lambda exp: (20, 45, 100)
        self.ctx["build_exp_progress_bar"] = lambda cur, need: "progress"
        retired_query = AsyncMock(side_effect=AssertionError("retired rewards must not be queried"))
        self.ctx["get_claimed_milestones_async"] = retired_query
        economy.register_economy_commands(self.bot, self.ctx)
        inter = interaction(command="level")
        inter.user.display_name = "player"
        inter.user.mention = "<@2>"
        self.run_now(self.bot.tree.get_command("level").callback(inter))
        self.ctx["get_level_stats_async"].assert_awaited_once_with(2)
        retired_query.assert_not_awaited()
        embed = inter.followup.send.call_args.kwargs["embed"]
        self.assertIn("Lv.20", embed.description)
        self.assertIn("12,345", embed.description)
        self.assertIn("45 / 100", embed.description)
        self.assertEqual(len(embed.fields), 0)

    def test_policy_blocks_all_commands_for_blacklisted_users(self):
        self.bot.tree.interaction_check = AsyncMock(return_value=True)
        previous = self.bot.tree.interaction_check
        policy.install_policy(self.bot, [], Mock())
        self.bot.blacklist_checker = AsyncMock(return_value=True)
        async def immediate(awaitable, timeout):
            return await awaitable
        inter = interaction()
        inter.command.qualified_name = "transfer"
        with patch.object(policy.asyncio, "wait_for", new=immediate):
            self.assertFalse(self.run_now(self.bot.tree.interaction_check(inter)))
            previous.assert_not_awaited()
            inter.command.qualified_name = "russian_roulette stats me"
            self.assertFalse(self.run_now(self.bot.tree.interaction_check(inter)))
            previous.assert_not_awaited()

if __name__ == "__main__":
    unittest.main()
