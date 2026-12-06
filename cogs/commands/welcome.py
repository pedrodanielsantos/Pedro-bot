import io
import re
import discord
from discord import app_commands
from discord.ext import commands
from typing import Optional

from db.database import (
    get_guild_embed_color, get_rules_settings, get_welcome_channel, get_welcome_message,
    set_welcome_channel, set_welcome_message,
)
from utils.embeds import guild_embed, success_embed
from utils.errors import UserError
from utils.permissions import require_permission, visibility_gate

DEFAULT_MESSAGE = "Welcome to {server} {user}!"

MAX_MESSAGE_LENGTH = 2000
EMBED_DESCRIPTION_LIMIT = 4096

# Stands in for {rules} when the server has no rules channel.
RULES_FALLBACK = "the rules"

PLACEHOLDER_GUIDE = "\n".join([
    "These are filled in for each new member:",
    "`{user}` the new member, as a mention",
    "`{username}` their username",
    "`{server}` the server name",
    "`{member_count}` the server's member count",
    "`{rules}` the channel set with `/rule channel`, else the server's rules channel",
    "`{customize}` the Channels & Roles page",
])

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


async def _rules_mention(guild: discord.Guild) -> Optional[str]:
    """The /rule channel, else the server's own rules channel."""
    channel_id = (await get_rules_settings(guild.id))["channel_id"]
    channel = (guild.get_channel(channel_id) if channel_id else None) or guild.rules_channel
    return channel.mention if channel else None


async def render_message(template: str, member: discord.Member) -> str:
    """Fills in the placeholders. Anything else in braces is left as typed."""
    guild = member.guild
    values = {
        "user": member.mention,
        "username": member.name,
        "server": guild.name,
        "member_count": str(guild.member_count or len(guild.members)),
        "rules": await _rules_mention(guild) or RULES_FALLBACK,
        "customize": "<id:customize>",
    }
    text = _PLACEHOLDER.sub(lambda m: values.get(m[1], m[0]), template)
    # Placeholders can render longer than they're typed.
    if len(text) > EMBED_DESCRIPTION_LIMIT:
        text = text[:EMBED_DESCRIPTION_LIMIT - 3] + "..."
    return text


class WelcomeMessageModal(discord.ui.Modal, title="Welcome message"):
    guide = discord.ui.TextDisplay(PLACEHOLDER_GUIDE)
    message = discord.ui.Label(
        text="Message",
        description="Line breaks are kept. Markdown and raw mentions like <#id> work too.",
        component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder=DEFAULT_MESSAGE,
            max_length=MAX_MESSAGE_LENGTH,
        ),
    )

    def __init__(self, current: str):
        super().__init__()
        self.message.component.default = current

    async def on_submit(self, interaction: discord.Interaction):
        template = self.message.component.value.strip() or DEFAULT_MESSAGE
        # The default is stored as unset, so /serverconfig keeps reporting it as the default.
        await set_welcome_message(interaction.guild_id, None if template == DEFAULT_MESSAGE else template)

        lines = ["Welcome message saved. The preview below uses you as the new member."]
        if "{rules}" in template and await _rules_mention(interaction.guild) is None:
            lines += ["", f"*There's no rules channel, so `{{rules}}` reads as \"{RULES_FALLBACK}\". Set one with `/rule channel`.*"]
        if not await get_welcome_channel(interaction.guild_id):
            lines += ["", "*Welcome messages are off, turn them on with `/welcome channel`.*"]

        preview = await guild_embed(interaction.guild_id, await render_message(template, interaction.user))
        await interaction.response.send_message(embeds=[success_embed("\n".join(lines)), preview], ephemeral=True)


@visibility_gate("administrator")
class Welcome(commands.GroupCog, group_name="welcome"):
    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
        await self._send_welcome(member)

    async def _send_welcome(self, member: discord.Member):
        channel_id = await get_welcome_channel(member.guild.id)
        if not channel_id:
            return

        channel = member.guild.get_channel(channel_id)
        if not channel:
            return

        color = await get_guild_embed_color(member.guild.id)

        template = await get_welcome_message(member.guild.id) or DEFAULT_MESSAGE
        description = await render_message(template, member)

        ext = "gif" if member.display_avatar.is_animated() else "png"
        author_icon_name = f"author_icon.{ext}"
        thumbnail_name = f"thumbnail.{ext}"

        embed = discord.Embed(description=description, color=color)
        embed.set_author(name=member.name, icon_url=f"attachment://{author_icon_name}")
        embed.set_thumbnail(url=f"attachment://{thumbnail_name}")

        try:
            author_icon_bytes = await member.display_avatar.with_size(128).read()
            thumbnail_bytes = await member.display_avatar.with_size(1024).read()
        except discord.HTTPException:
            return

        files = [
            discord.File(io.BytesIO(author_icon_bytes), filename=author_icon_name),
            discord.File(io.BytesIO(thumbnail_bytes), filename=thumbnail_name),
        ]

        try:
            await channel.send(embed=embed, files=files)
        except (discord.Forbidden, discord.HTTPException):
            pass

    @app_commands.command(name="channel", description="Set or disable the welcome message channel")
    @app_commands.describe(channel="The channel to send welcome messages in (leave empty to disable)")
    async def channel(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
        await require_permission(interaction, "administrator")

        if channel is None:
            await set_welcome_channel(interaction.guild_id, None)
            embed = success_embed("Welcome messages have been disabled.")
        else:
            await set_welcome_channel(interaction.guild_id, channel.id)
            embed = success_embed(f"Welcome messages will now be sent in {channel.mention}.")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="message", description="Edit or reset the welcome message text")
    @app_commands.describe(reset="Go back to the default message instead of editing it")
    async def message(self, interaction: discord.Interaction, reset: bool = False):
        await require_permission(interaction, "administrator")

        if reset:
            await set_welcome_message(interaction.guild_id, None)
            embed = success_embed(f"Welcome message reset to the default:\n>>> {DEFAULT_MESSAGE}")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        current = await get_welcome_message(interaction.guild_id) or DEFAULT_MESSAGE
        await interaction.response.send_modal(WelcomeMessageModal(current))

    @app_commands.command(name="test", description="Simulate a member joining to test the welcome message")
    async def test(self, interaction: discord.Interaction):
        if not interaction.guild:
            raise UserError("This command can only be used in a server.")

        await require_permission(interaction, "administrator")

        await interaction.response.defer(ephemeral=True)

        # Bypass the on_member_join bot-guard since this is an explicit test invocation
        await self._send_welcome(interaction.guild.me)

        embed = success_embed("Simulated `on_member_join` event with the bot as the member.")
        await interaction.followup.send(embed=embed, ephemeral=True)

async def setup(bot: commands.Bot):
    await bot.add_cog(Welcome(bot))
