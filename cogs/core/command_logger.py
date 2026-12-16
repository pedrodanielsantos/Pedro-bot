import asyncio
import logging

import discord
from discord.ext import commands

from config.constants import EMBED_COLOR
from db.database import get_commands_log_channel

logger = logging.getLogger("commands")

EMBED_DESCRIPTION_LIMIT = 4096

class CommandLogger(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # asyncio only keeps weak references to running tasks.
        self._tasks: set[asyncio.Task] = set()
        self.bot.tree.interaction_check = self.log_interaction

    async def log_interaction(self, interaction: discord.Interaction) -> bool:
        # The tree check also runs for autocomplete, which might fire multiple
        # times while typing.
        if interaction.type is not discord.InteractionType.application_command:
            return True

        if interaction.command is None or interaction.guild is None:
            return True

        # In the background, since the command only runs once this returns and
        # has three seconds to respond.
        task = asyncio.create_task(self._post(interaction))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def _post(self, interaction: discord.Interaction):
        log_channel_id = await get_commands_log_channel(interaction.guild_id)
        if not log_channel_id:
            return

        log_channel = interaction.guild.get_channel(log_channel_id)
        if log_channel is None:
            return

        options = interaction.namespace.__dict__
        options_str = ", ".join(f"{option_name}: {option_value}" for option_name, option_value in options.items()) if options else None

        description = f"**/{interaction.command.qualified_name}** used by {interaction.user.mention} in {interaction.channel.mention}"
        if options_str:
            description += f"\n{options_str}"

        if len(description) > EMBED_DESCRIPTION_LIMIT:
            description = description[:EMBED_DESCRIPTION_LIMIT - 3] + "..."

        # Log entries always use the default color, not the guild's embed color.
        embed = discord.Embed(description=description, color=EMBED_COLOR)
        embed.timestamp = discord.utils.utcnow()
        embed.set_footer(text=f"User ID: {interaction.user.id}")

        try:
            await log_channel.send(embed=embed)
        except discord.HTTPException as e:
            logger.warning(f"Could not log a command in channel {log_channel.id} of guild {interaction.guild_id}: {e}")

async def setup(bot: commands.Bot):
    await bot.add_cog(CommandLogger(bot))
