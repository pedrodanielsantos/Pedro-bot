import discord
from discord import app_commands
from discord.ext import commands
from db.database import get_guild_embed_color
from utils.errors import UserError

class UserInfo(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="userinfo", description="Displays information about a user")
    @app_commands.describe(
        member="A member of this server",
        user_id="The user ID to look up"
    )
    async def userinfo(self, interaction: discord.Interaction, member: discord.Member = None, user_id: str = None):
        """Shows user information."""
        is_member = False

        if member:
            target = member
            is_member = True
        elif user_id:
            try:
                uid = int(user_id)
            except ValueError:
                raise UserError("That doesn't look like a valid user ID.")

            guild_member = interaction.guild.get_member(uid) if interaction.guild else None
            if guild_member:
                target = guild_member
                is_member = True
            else:
                try:
                    target = await self.bot.fetch_user(uid)
                except discord.NotFound:
                    raise UserError("No user found with that ID.")
                except discord.HTTPException:
                    raise UserError("Failed to fetch that user's information.")
        else:
            target = interaction.user
            is_member = isinstance(target, discord.Member)

        lines = [
            f"**Username:** {discord.utils.escape_markdown(str(target))}",
            f"**ID:** `{target.id}`",
            f"**Created:** {target.created_at.strftime('%Y-%m-%d %H:%M:%S')}",
        ]
        # No guild means a DM, where membership has no meaning.
        if interaction.guild:
            if is_member:
                # Member.joined_at is Optional in discord.py.
                joined = target.joined_at.strftime('%Y-%m-%d %H:%M:%S') if target.joined_at else "Unknown"
                lines.append(f"**Joined:** {joined}")
            else:
                lines.append("*Not a member of this server*")

        # Title and list share a Section so the avatar sits beside them.
        section = discord.ui.Section(
            discord.ui.TextDisplay(f"## {discord.utils.escape_markdown(target.display_name)}"),
            discord.ui.TextDisplay("\n".join(lines)),
            accessory=discord.ui.Thumbnail(target.display_avatar.url),
        )

        color = await get_guild_embed_color(interaction.guild_id)
        view = discord.ui.LayoutView()
        view.add_item(discord.ui.Container(section, accent_color=color))
        await interaction.response.send_message(view=view)

async def setup(bot: commands.Bot):
    await bot.add_cog(UserInfo(bot))