import discord
from discord import app_commands
from discord.ext import commands

from db.database import get_autoroles, get_guild_embed_color, get_guild_settings
from config.constants import EMBED_COLOR, MUSIC_DEFAULT_VOLUME
from utils.mentions import command_mention
from utils.panel import PanelSection, panel_view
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

        async def mentions(*names: str) -> list[str]:
            return [await command_mention(self.bot, name) for name in names]

        # Unset values name the effective default rather than reading as missing,
        # since both fall back to something rather than being disabled.
        sections = [
            PanelSection("General", [
                f"**Embed color:** `#{embed_color}`" if embed_color else f"**Embed color:** `#{EMBED_COLOR:06X}` (default)",
                f"**Lobby region:** {lobby_label or f'{AUTOMATIC_LABEL} (default)'}",
            ], await mentions("set embedcolor", "set lobbyregion")),
            PanelSection("Members", [
                f"**Welcome channel:** {format_channel(guild, settings['welcome_channel_id'])}",
                f"**Welcome message:** {'Custom' if settings['welcome_message'] else f'{NOT_SET}, uses the default'}",
                f"**Rules channel:** {format_channel(guild, settings['rules_channel_id'])}",
                f"**Autoroles:** {format_roles(guild, autoroles)}",
            ], await mentions("welcome channel", "welcome message", "rule channel", "autorole add", "autorole remove")),
            PanelSection("Logging", [
                f"**Commands log:** {format_channel(guild, settings['commands_log_channel_id'])}",
                f"**Moderation log:** {format_channel(guild, settings['moderation_log_channel_id'])}",
            ], await mentions("log commands", "log moderation")),
            PanelSection("Music", [
                f"**DJ role:** {dj_value}",
                f"**Volume:** {music_volume}%" if music_volume else f"**Volume:** {MUSIC_DEFAULT_VOLUME}% (default)",
                f"**Channel:** {music_channel_value}",
            ], await mentions("set djrole", "set musicvolume", "set musicchannel")),
        ]

        color = await get_guild_embed_color(interaction.guild_id)
        view = panel_view(
            "Server Config",
            f"Bot settings for {discord.utils.escape_markdown(guild.name)}",
            sections,
            color,
            thumbnail_url=guild.icon.url if guild.icon else None,
        )
        await interaction.followup.send(view=view, ephemeral=True)

async def setup(bot: commands.Bot):
    await bot.add_cog(ServerConfig(bot))
