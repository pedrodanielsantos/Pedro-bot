import io
import re
from typing import Optional

import discord

from db.database import (
    get_guild_embed_color, get_rules_settings, get_welcome_channel, get_welcome_message, set_welcome_message,
)
from utils.embeds import guild_embed, success_embed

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
    "`{rules}` the channel set with `/config rules channel`, else the server's rules channel",
    "`{customize}` the Channels & Roles page",
])

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


async def _rules_mention(guild: discord.Guild) -> Optional[str]:
    """The configured rules channel, else the server's own rules channel."""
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


async def build_welcome(member: discord.Member, template: str) -> tuple[discord.Embed, list[discord.File]]:
    """The welcome embed for member, with their avatar attached as its images.
    Raises discord.HTTPException if the avatar can't be downloaded."""
    ext = "gif" if member.display_avatar.is_animated() else "png"
    author_icon_name = f"author_icon.{ext}"
    thumbnail_name = f"thumbnail.{ext}"

    author_icon_bytes = await member.display_avatar.with_size(128).read()
    thumbnail_bytes = await member.display_avatar.with_size(1024).read()

    color = await get_guild_embed_color(member.guild.id)
    embed = discord.Embed(description=await render_message(template, member), color=color)
    embed.set_author(name=member.name, icon_url=f"attachment://{author_icon_name}")
    embed.set_thumbnail(url=f"attachment://{thumbnail_name}")

    files = [
        discord.File(io.BytesIO(author_icon_bytes), filename=author_icon_name),
        discord.File(io.BytesIO(thumbnail_bytes), filename=thumbnail_name),
    ]
    return embed, files


async def send_welcome(member: discord.Member):
    """Posts the welcome message for member, if the guild has a welcome channel."""
    channel_id = await get_welcome_channel(member.guild.id)
    if not channel_id:
        return

    channel = member.guild.get_channel(channel_id)
    if not channel:
        return

    template = await get_welcome_message(member.guild.id) or DEFAULT_MESSAGE
    try:
        embed, files = await build_welcome(member, template)
        await channel.send(embed=embed, files=files)
    except discord.HTTPException:
        pass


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
        # The default is stored as unset, so /config view keeps reporting it as the default.
        await set_welcome_message(interaction.guild_id, None if template == DEFAULT_MESSAGE else template)
        # The preview downloads the avatar, which can outlast the response window.
        await interaction.response.defer(ephemeral=True)

        lines = ["Welcome message saved. The preview below uses you as the new member."]
        if "{rules}" in template and await _rules_mention(interaction.guild) is None:
            lines += ["", f"*There's no rules channel, so `{{rules}}` reads as \"{RULES_FALLBACK}\". Set one with `/config rules channel`.*"]
        if not await get_welcome_channel(interaction.guild_id):
            lines += ["", "*Welcome messages are off, turn them on with `/config welcome channel`.*"]

        try:
            preview, files = await build_welcome(interaction.user, template)
        except discord.HTTPException:
            # Text only, since the attachment:// images would show broken without their files.
            preview, files = await guild_embed(interaction.guild_id, await render_message(template, interaction.user)), []
        await interaction.followup.send(embeds=[success_embed("\n".join(lines)), preview], files=files, ephemeral=True)
