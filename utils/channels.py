import discord

from db.database import lobby_is_tracked


async def channel_label(channel: discord.abc.GuildChannel) -> str:
    """A channel for a message that stays in chat history: a mention, or the
    bold name for a lobby, whose mention shows as #unknown once it's deleted."""
    if await lobby_is_tracked(channel.id):
        return f"**{discord.utils.escape_markdown(channel.name)}**"
    return channel.mention
