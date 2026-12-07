import discord
from discord import app_commands
from discord.ext import commands

from db.database import get_guild_embed_color, get_guild_lobby_region, get_user_lobby_region
from utils.mentions import command_mention
from utils.panel import PanelSection, panel_view
from utils.regions import AUTOMATIC_LABEL, region_label
from utils.settings import NOT_SET

class Settings(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="settings", description="View your personal settings")
    async def settings(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        user_region = await region_label(self.bot, await get_user_lobby_region(interaction.user.id))
        if user_region:
            region_value = f"**{user_region}**"
        elif interaction.guild_id:
            # Without a personal default, lobbies fall back to the guild's.
            # See default_region_for() in utils/regions.py.
            guild_region = await region_label(self.bot, await get_guild_lobby_region(interaction.guild_id))
            region_value = f"{NOT_SET}, this server uses **{guild_region or AUTOMATIC_LABEL}**"
        else:
            region_value = NOT_SET

        sections = [
            PanelSection("Lobbies", [
                f"**Default region:** {region_value}",
            ], [await command_mention(self.bot, "region")]),
        ]

        color = await get_guild_embed_color(interaction.guild_id)
        view = panel_view(
            "Your Settings",
            "These apply in every server",
            sections,
            color,
            thumbnail_url=interaction.user.display_avatar.url,
        )
        await interaction.followup.send(view=view, ephemeral=True)

async def setup(bot: commands.Bot):
    await bot.add_cog(Settings(bot))
