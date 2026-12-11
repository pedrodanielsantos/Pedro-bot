import discord
from discord.ext import commands

from db.database import get_autoroles
from utils.welcome import send_welcome


class MemberJoin(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot:
            return
        # Roles first, so the greeting lands once the member has them.
        await self._assign_autoroles(member)
        await send_welcome(member)

    async def _assign_autoroles(self, member: discord.Member):
        roles = [role for role_id in await get_autoroles(member.guild.id) if (role := member.guild.get_role(role_id))]
        if not roles:
            return
        try:
            await member.add_roles(*roles, reason="Autorole")
        except discord.HTTPException:
            pass


async def setup(bot: commands.Bot):
    await bot.add_cog(MemberJoin(bot))
