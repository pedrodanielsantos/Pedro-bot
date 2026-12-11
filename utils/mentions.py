import discord
from discord import app_commands


def remember_command_ids(bot: discord.Client, synced: list[app_commands.AppCommand]):
    """Caches root slash command ids by name, from a global sync or fetch."""
    bot.command_ids = {
        cmd.name: cmd.id for cmd in synced
        if cmd.type == discord.AppCommandType.chat_input
    }


async def command_mention(bot: discord.Client, qualified_name: str) -> str:
    """A clickable mention for a slash command, or its plain name if the id is unknown."""
    if getattr(bot, "command_ids", None) is None:
        try:
            remember_command_ids(bot, await bot.tree.fetch_commands())
        except discord.HTTPException:
            return f"/{qualified_name}"
    # Subcommands are mentioned with their root command's id.
    root_id = bot.command_ids.get(qualified_name.split(" ", 1)[0])
    return f"</{qualified_name}:{root_id}>" if root_id else f"/{qualified_name}"


async def command_mentions(bot: discord.Client, *qualified_names: str) -> list[str]:
    """command_mention() for each name, in order."""
    return [await command_mention(bot, name) for name in qualified_names]
