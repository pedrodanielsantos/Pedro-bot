import discord
from discord import app_commands
from discord.ext import commands

from db.database import rules_get
from utils.errors import UserError
from utils.rules import build_rules_view


class Rules(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="rules", description="Displays the server rules")
    @app_commands.guild_only()
    async def rules(self, interaction: discord.Interaction):
        if not await rules_get(interaction.guild_id):
            raise UserError("This server has no rules yet.")
        await interaction.response.send_message(view=await build_rules_view(interaction.guild_id), ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Rules(bot))
