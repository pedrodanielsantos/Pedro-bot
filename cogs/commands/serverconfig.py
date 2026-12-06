import discord
from discord import app_commands
from discord.ext import commands

from db.database import get_autoroles, get_guild_embed_color, get_guild_settings
from config.constants import EMBED_COLOR, MUSIC_DEFAULT_VOLUME
from utils.permissions import require_permission, visibility_gate
from utils.regions import AUTOMATIC_LABEL, region_label
from utils.settings import NOT_SET, format_channel, format_roles

class ServerConfig(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # Gated on the command, not the class: a class-level gate only takes effect
    # on a GroupCog, so on a plain Cog it would silently do nothing.
    @app_commands.command(name="serverconfig", description="View the server's current bot settings")
    @visibility_gate("administrator")
    async def serverconfig(self, interaction: discord.Interaction):
        await require_permission(interaction, "administrator")
        await interaction.response.defer(ephemeral=True)

        settings = await get_guild_settings(interaction.guild_id)
        autoroles = await get_autoroles(interaction.guild_id)
        lobby_label = await region_label(self.bot, settings["lobby_region"])
        embed_color = settings["embed_color"]
        guild = interaction.guild

        dj_role_id = settings["music_dj_role_id"]
        dj_role = guild.get_role(dj_role_id) if dj_role_id else None
        if dj_role_id is None:
            dj_value = f"{NOT_SET}, everyone can control playback"
        else:
            dj_value = dj_role.mention if dj_role else f"*Deleted role* (`{dj_role_id}`)"

        music_volume = settings["music_default_volume"]

        music_channel_id = settings["music_announce_channel_id"]
        if music_channel_id is None:
            music_channel_value = f"{NOT_SET}, follows where /play was last used"
        else:
            music_channel_value = format_channel(guild, music_channel_id)

        # Unset values name the effective default rather than reading as missing,
        # since both fall back to something rather than being disabled.
        lines = [
            f"**Embed color:** `#{embed_color}`" if embed_color else f"**Embed color:** `#{EMBED_COLOR:06X}` (default)",
            f"**Lobby region:** {lobby_label or f'{AUTOMATIC_LABEL} (default)'}",
            f"**Welcome channel:** {format_channel(guild, settings['welcome_channel_id'])}",
            f"**Welcome message:** {'Custom' if settings['welcome_message'] else f'{NOT_SET}, uses the default'}",
            f"**Rules channel:** {format_channel(guild, settings['rules_channel_id'])}",
            f"**Commands log:** {format_channel(guild, settings['commands_log_channel_id'])}",
            f"**Moderation log:** {format_channel(guild, settings['moderation_log_channel_id'])}",
            f"**Autoroles:** {format_roles(guild, autoroles)}",
            f"**DJ role:** {dj_value}",
            f"**Music volume:** {music_volume}%" if music_volume else f"**Music volume:** {MUSIC_DEFAULT_VOLUME}% (default)",
            f"**Music channel:** {music_channel_value}",
        ]

        color = await get_guild_embed_color(interaction.guild_id)
        embed = discord.Embed(title="Server Config", description="\n".join(lines), color=color)
        embed.set_footer(text="Change these with /set, /log, /setup, /autorole, /welcome and /rule.")
        await interaction.followup.send(embed=embed, ephemeral=True)

async def setup(bot: commands.Bot):
    await bot.add_cog(ServerConfig(bot))
