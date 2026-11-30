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

    async def _hosts_only(interaction) -> bool:
        if interaction.user.id in hosts:
            return True
        await interaction_send(interaction, "只有主人可以修改伺服器記憶。", ephemeral=True)
        return False

    @group.command(name="list", description="查看小咪記得你的哪些事（只有你看得到）")
    async def list_mine(interaction: discord.Interaction):
        ok, notes = await _run(interaction, memory.list_user_sync, interaction.user.id)
        if not ok:
            return
        if not notes:
            text = "小咪還沒記住你任何事。\n對她說「小咪記住我…」或用 `/xiaomi_memory add`。"
        else:
            text = memory.format_list(notes) + f"\n\n最多 {memory.USER_MAX_ITEMS} 件；用 `/xiaomi_memory forget` 刪除。"
        await _reply(interaction, "🧠 小咪記得你的事", text)

    @group.command(name="add", description="請小咪記住一件關於你的事")
    @app_commands.describe(text=f"例如：叫我阿明、我是學生（{memory.USER_ITEM_CHARS} 字以內）")
    async def add_mine(interaction: discord.Interaction, text: str):
        note = memory.clean_text(text)
        problem = memory.user_note_problem(note)
        if problem == "too_long":
            return await interaction_send(interaction, f"太長了，請在 {memory.USER_ITEM_CHARS} 個字以內。", ephemeral=True)
        if problem == "forbidden":
            return await interaction_send(interaction, "這段內容不能記，例如主人、規則、指令或 @ 別人。", ephemeral=True)
        if problem:
            return await interaction_send(interaction, "請輸入要記住的內容。", ephemeral=True)
        ok, count = await _run(interaction, memory.add_user_sync, interaction.user.id, note)
        if not ok:
            return
        if count is None:
            return await interaction_send(
                interaction, f"已經記滿 {memory.USER_MAX_ITEMS} 件了，請先用 `/xiaomi_memory forget` 刪掉一件。",
                ephemeral=True)
        await _reply(interaction, "🧠 記住了", f"「{note}」\n目前記得你 {count} 件事。")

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
        await _reply(interaction, "📌 伺服器記憶", text[:4000], color=0x5865F2)

    @group.command(name="server_add", description="[主人] 新增一條伺服器記憶，例如固定人設或伺服器梗")
    @app_commands.describe(text=f"{memory.SERVER_ITEM_CHARS} 字以內")
    async def server_add(interaction: discord.Interaction, text: str):
        if not await _hosts_only(interaction):
            return
        note = memory.clean_text(text)
        if not note or len(note) > memory.SERVER_ITEM_CHARS:
            return await interaction_send(interaction, f"請輸入 1～{memory.SERVER_ITEM_CHARS} 個字。", ephemeral=True)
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

    bot.tree.add_command(group)


__all__ = ["register_xiaomi_memory_commands"]
