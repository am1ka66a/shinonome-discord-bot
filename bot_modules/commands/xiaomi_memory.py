"""/xiaomi_memory: what 小咪 remembers about you, and the server memory admins keep for her."""
import asyncio
import typing

import discord
from discord import app_commands

from bot_modules.xiaomi import memory


def register_xiaomi_memory_commands(bot, ctx: typing.Dict[str, typing.Any]) -> None:
    hosts = ctx["ALLOWED_HOST_IDS"]
    interaction_send = ctx["interaction_send"]
    interaction_defer_if_needed = ctx["interaction_defer_if_needed"]
    logger = ctx["logger"]

    group = app_commands.Group(name="xiaomi_memory", description="小咪記得你的事，以及伺服器記憶")

    async def _reply(interaction, title: str, text: str, color: int = 0xF4A7C3) -> None:
        await interaction_send(interaction, embed=discord.Embed(title=title, description=text, color=color),
                               ephemeral=True)

    async def _run(interaction, func, *args):
        """Run a blocking memory call as (ok, result); on failure tell the person and return (False, None)."""
        await interaction_defer_if_needed(interaction, ephemeral=True)
        try:
            return True, await asyncio.to_thread(func, *args)
        except Exception:
            logger.exception("小咪記憶指令失敗 user=%s", interaction.user.id)
            await interaction_send(interaction, "記憶暫時無法存取，請稍後再試。", ephemeral=True)
            return False, None

    async def _hosts_only(interaction, refusal: str = "只有主人可以修改伺服器記憶。") -> bool:
        if interaction.user.id in hosts:
            return True
        await interaction_send(interaction, refusal, ephemeral=True)
        return False

    @group.command(name="list", description="查看小咪記得你的哪些事（只有你看得到）")
    async def list_mine(interaction: discord.Interaction):
        ok, notes = await _run(interaction, memory.list_user_sync, interaction.user.id)
        if not ok:
            return
        about = (f"小咪會在跟你聊天時自己記下關於你的事，最多 {memory.USER_MAX_ITEMS} 件，"
                 f"記滿會忘掉最舊的；{memory.EXPIRE_DAYS} 天沒跟她說話就會全部忘記。\n"
                 "不雅內容、跟小咪的戀愛關係（小咪跟大家都是朋友）和要她改規則的話不會被記住；"
                 "你自己的伴侶或家人是誰可以記。")
        if not notes:
            text = f"小咪還沒記住你任何事。\n\n{about}"
        else:
            text = f"{memory.format_list(notes)}\n\n{about}\n用 `/xiaomi_memory forget` 刪除。"
        await _reply(interaction, "🧠 小咪記得你的事", text)

    @group.command(name="forget", description="讓小咪忘記你的某件事，或全部忘記")
    @app_commands.describe(number="要刪的編號（看 /xiaomi_memory list）；留空就全部忘記")
    async def forget_mine(interaction: discord.Interaction,
                          number: typing.Optional[app_commands.Range[int, 1, memory.USER_MAX_ITEMS]] = None):
        ok, removed = await _run(interaction, memory.remove_user_sync, interaction.user.id, number)
        if not ok:
            return
        if not removed:
            return await interaction_send(interaction, "沒有可以刪除的記憶。", ephemeral=True)
        await _reply(interaction, "🧹 已忘記", "\n".join(f"- {n}" for n in removed))

    @group.command(name="server_list", description="查看小咪的伺服器記憶")
    async def server_list(interaction: discord.Interaction):
        ok, notes = await _run(interaction, memory.list_server_sync)
        if not ok:
            return
        text = memory.format_list(notes) if notes else "目前沒有伺服器記憶。"
        if len(text) > 3950:
            text = text[:3940].rstrip() + f"\n…（已達顯示上限，共 {len(notes)} 條）"
        await _reply(interaction, "📌 伺服器記憶", text, color=0x5865F2)

    @group.command(name="server_add", description="[主人] 新增一條伺服器記憶，例如固定人設或伺服器梗")
    @app_commands.describe(text=f"{memory.SERVER_ITEM_CHARS} 字以內")
    async def server_add(interaction: discord.Interaction, text: str):
        if not await _hosts_only(interaction):
            return
        from bot_modules.xiaomi.chat import to_traditional
        note = to_traditional(memory.clean_text(text))
        problem = memory.server_note_problem(note)
        if problem in ("empty", "too_long"):
            return await interaction_send(interaction, f"請輸入 1～{memory.SERVER_ITEM_CHARS} 個字。", ephemeral=True)
        if problem:
            return await interaction_send(interaction, "伺服器記憶不能包含髒話、歧視或不雅的字眼。", ephemeral=True)
        ok, count = await _run(interaction, memory.add_server_sync, note, interaction.user.id)
        if not ok:
            return
        if count is None:
            return await interaction_send(
                interaction, f"伺服器記憶已滿 {memory.SERVER_MAX_ITEMS} 條，請先刪除一條。", ephemeral=True)
        logger.info("伺服器記憶新增 by=%s 第 %s 條", interaction.user.id, count)
        await _reply(interaction, "📌 已新增伺服器記憶", f"`{count}.` {note}", color=0x5865F2)

    @group.command(name="server_remove", description="[主人] 刪除一條伺服器記憶")
    @app_commands.describe(number="要刪的編號（看 /xiaomi_memory server_list）")
    async def server_remove(interaction: discord.Interaction,
                            number: app_commands.Range[int, 1, memory.SERVER_MAX_ITEMS]):
        if not await _hosts_only(interaction):
            return
        ok, removed = await _run(interaction, memory.remove_server_sync, number)
        if not ok:
            return
        if not removed:
            return await interaction_send(interaction, "沒有這個編號。", ephemeral=True)
        logger.info("伺服器記憶刪除 by=%s 第 %s 條", interaction.user.id, number)
        await _reply(interaction, "🧹 已刪除伺服器記憶", removed[0], color=0x5865F2)

    @group.command(name="user_list", description="[主人] 查看小咪記得某位成員的哪些事")
    @app_commands.describe(member="要查看的成員")
    async def user_list(interaction: discord.Interaction, member: discord.User):
        if not await _hosts_only(interaction, "只有主人可以查看別人的記憶。"):
            return
        ok, notes = await _run(interaction, memory.list_user_sync, member.id)
        if not ok:
            return
        logger.info("主人查看成員記憶 by=%s target=%s", interaction.user.id, member.id)
        text = memory.format_list(notes) if notes else "小咪沒有記住這個人任何事。"
        if notes:
            text += "\n\n用 `/xiaomi_memory user_forget` 刪除。"
        await _reply(interaction, f"🧠 小咪記得 {member.display_name} 的事", text, color=0x5865F2)

    @group.command(name="user_forget", description="[主人] 刪除小咪記得某位成員的一件事，或全部")
    @app_commands.describe(member="要刪除記憶的成員",
                           number="要刪的編號（看 /xiaomi_memory user_list）；留空就全部刪除")
    async def user_forget(interaction: discord.Interaction, member: discord.User,
                          number: typing.Optional[app_commands.Range[int, 1, memory.USER_MAX_ITEMS]] = None):
        if not await _hosts_only(interaction, "只有主人可以刪除別人的記憶。"):
            return
        ok, removed = await _run(interaction, memory.remove_user_sync, member.id, number)
        if not ok:
            return
        if not removed:
            return await interaction_send(interaction, "沒有可以刪除的記憶。", ephemeral=True)
        logger.info("主人刪除成員記憶 by=%s target=%s 筆數=%s", interaction.user.id, member.id, len(removed))
        await _reply(interaction, f"🧹 已刪除 {member.display_name} 的記憶",
                     "\n".join(f"- {n}" for n in removed), color=0x5865F2)

    bot.tree.add_command(group)


__all__ = ["register_xiaomi_memory_commands"]
