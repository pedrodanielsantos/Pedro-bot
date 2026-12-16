import discord
from discord import app_commands
from discord.ext import commands
from db.database import get_guild_embed_color

class ServerInfo(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="serverinfo", description="Displays server statistics")
    @app_commands.guild_only()
    async def serverinfo(self, interaction: discord.Interaction):
        """Shows server information."""
        guild = interaction.guild
        lines = [
            f"**ID:** `{guild.id}`",
            f"**Created:** {guild.created_at.strftime('%Y-%m-%d %H:%M:%S')}",
            f"**Owner:** <@{guild.owner_id}>",
            f"**Members:** {guild.member_count}",
        ]

        # Title and list share a Section so the icon sits beside them.
        texts = [
            discord.ui.TextDisplay(f"## {discord.utils.escape_markdown(guild.name)}"),
            discord.ui.TextDisplay("\n".join(lines)),
        ]
        if guild.icon:
            texts = [discord.ui.Section(*texts, accessory=discord.ui.Thumbnail(guild.icon.url))]

        color = await get_guild_embed_color(interaction.guild_id)
        view = discord.ui.LayoutView()
        view.add_item(discord.ui.Container(*texts, accent_color=color))
        # The reply is public, so the owner mention must not ping.
        await interaction.response.send_message(view=view, allowed_mentions=discord.AllowedMentions.none())

async def setup(bot: commands.Bot):
    await bot.add_cog(ServerInfo(bot))
