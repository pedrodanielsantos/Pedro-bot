import logging
from datetime import timedelta
from typing import Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from config.constants import EMBED_COLOR
from db.database import (
    get_guild_embed_color, get_moderation_log_channel,
    next_case_number, add_mod_case,
    temp_ban_add, temp_ban_remove, temp_bans_due,
    add_warning, get_warnings, count_warnings, get_all_warnings, clear_warnings,
)
from utils.chrono import parse_duration
from utils.confirm import ConfirmView
from utils.embeds import send_error, success_embed
from utils.errors import UserError
from utils.paginator import TEXT_DISPLAY_LIMIT, PaginatorView, chunk_text
from utils.permissions import require_bot_outranks, require_outranks, require_permission, visibility_gate
from utils.text import plural

logger = logging.getLogger("moderation")

# Required guild permission for each subcommand. Change the value here to
# regate a command, no other code needs to change.
PERMISSIONS = {
    "ban": "ban_members",
    "unban": "ban_members",
    "kick": "kick_members",
    "timeout": "moderate_members",
    "removetimeout": "moderate_members",
    "warn": "moderate_members",
    "warnings": "moderate_members",
    "clearwarnings": "administrator",
}

MAX_TIMEOUT_DURATION = timedelta(days=28)
MAX_TEMP_BAN_DURATION = timedelta(days=3650)

# Values are in seconds. Discord deletes at most 7 days of messages on a ban.
# The names also complete the ban confirmation, in lowercase.
DELETE_MESSAGES_CHOICES = [
    app_commands.Choice(name="Last hour", value=3600),
    app_commands.Choice(name="Last 6 hours", value=21600),
    app_commands.Choice(name="Last 12 hours", value=43200),
    app_commands.Choice(name="Last 24 hours", value=86400),
    app_commands.Choice(name="Last 3 days", value=259200),
    app_commands.Choice(name="Last 7 days", value=604800),
]

# Discord's limit for an audit log reason.
MAX_REASON_LENGTH = 512
Reason = app_commands.Range[str, 1, MAX_REASON_LENGTH]

# Mod log entries show the duration as typed, so this keeps it within an embed field.
MAX_DURATION_LENGTH = 50
Duration = app_commands.Range[str, 1, MAX_DURATION_LENGTH]

# Timeout /moderation warn offers, picked by the member's lifetime warning
# count. Every warning from the third on offers the 7d step.
WARN_TIMEOUT_THRESHOLD = 2
WARN_TIMEOUT_DURATION = timedelta(hours=24)
WARN_ESCALATION_THRESHOLD = 3
WARN_ESCALATION_DURATION = timedelta(days=7)

# Kept under Discord's 15 minute interaction token lifetime, so the expired
# prompt can still be edited.
WARN_PROMPT_TIMEOUT = 600


def ordinal(n: int) -> str:
    if 11 <= n % 100 <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _short_reason(reason: str) -> str:
    """Cuts a reason stored before MAX_REASON_LENGTH applied, so it fits on a page."""
    return reason if len(reason) <= MAX_REASON_LENGTH else f"{reason[:MAX_REASON_LENGTH - 3]}..."


class WarnEscalationView(ConfirmView):
    """Warn confirmation that lets the moderator apply or skip the escalation timeout."""

    def __init__(
        self, cog: "Moderation", member: discord.Member, case_number: int, count: int,
        reason: str, duration: timedelta, duration_label: str,
    ):
        super().__init__(
            f"Warned {member.mention} (`{member.id}`). This is warning **#{count}**.",
            f"Since this is their **{ordinal(count)}** warning, "
            f"you can auto-escalate it to a **{duration_label}** timeout.",
            confirm_label="Escalate",
            cancel_label="Skip",
            expired_outcome="Auto-escalation prompt expired, no timeout applied.",
            timeout=WARN_PROMPT_TIMEOUT,
        )
        self.cog = cog
        self.member = member
        self.case_number = case_number
        self.count = count
        self.reason = reason
        self.duration = duration
        self.duration_label = duration_label

    async def on_confirm(self, interaction: discord.Interaction):
        try:
            await self.cog._check_permission(interaction, "warn")
        except UserError as e:
            await send_error(interaction, str(e))
            return

        # Claimed before the first API call, so a double click can't apply it twice.
        self.resolved = True
        await interaction.response.defer()

        guild = interaction.guild
        escalation_reason = f"Auto: {ordinal(self.count)} warning"
        try:
            # Fetched, since roles can change while the prompt is open.
            member = await guild.fetch_member(self.member.id)
            require_outranks(interaction, member)
            await member.timeout(self.duration, reason=escalation_reason)
        except UserError as e:
            self.resolve(f"Auto-escalation failed: {e}")
        except discord.NotFound:
            self.resolve("Auto-escalation failed: member is no longer in the server.")
        except discord.Forbidden:
            self.resolve("Auto-escalation failed: I don't have permission to time out that member.")
        except discord.HTTPException as e:
            logger.warning(f"Auto-escalation for case #{self.case_number} failed: {e}")
            self.resolve("Auto-escalation failed: Discord returned an error, no timeout applied.")
        else:
            await self.cog._log_case(
                guild, "Timeout", self.member.id, self.cog.bot.user.id, escalation_reason, self.duration_label,
            )
            self.resolve(f"Auto-escalation: member has been **timed out for {self.duration_label}**.")
            await self._alert_owner(interaction)

        await interaction.edit_original_response(view=self)

    async def on_cancel(self, interaction: discord.Interaction):
        self.resolve("Auto-escalation skipped, no timeout applied.")
        await interaction.response.edit_message(view=self)

    async def _alert_owner(self, interaction: discord.Interaction):
        guild = interaction.guild
        # No alert when the owner is the one escalating.
        if interaction.user.id == guild.owner_id:
            return

        alert = discord.Embed(
            title="Warning escalation",
            description=(
                f"In **{guild.name}**, {self.member.mention} (`{self.member.id}`) was timed out for "
                f"**{self.duration_label}** on their **{ordinal(self.count)}** warning."
            ),
            color=await get_guild_embed_color(guild.id),
        )
        alert.add_field(name=f"Latest warning | Case #{self.case_number}", value=self.reason, inline=False)
        alert.add_field(name="Responsible Moderator", value=interaction.user.mention, inline=False)
        alert.timestamp = discord.utils.utcnow()
        alert.set_footer(text=f"User ID: {self.member.id}")
        await self.cog._notify_owner(guild, alert)


@app_commands.guild_only()
@visibility_gate(*PERMISSIONS.values())
class Moderation(commands.GroupCog, group_name="moderation"):
    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot
        # (guild id, user id) of expired temp bans whose unban failed, so each is logged once.
        self._failed_unbans: set[tuple[int, int]] = set()

    async def cog_load(self):
        if not self.check_temp_bans.is_running():
            self.check_temp_bans.start()

    def cog_unload(self):
        self.check_temp_bans.cancel()

    async def _check_permission(self, interaction: discord.Interaction, command_name: str):
        await require_permission(interaction, PERMISSIONS[command_name])

    async def _find_member(self, guild: discord.Guild, user_id: int) -> Optional[discord.Member]:
        """The member with this ID, or None if they aren't in the server."""
        member = guild.get_member(user_id)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(user_id)
        except discord.NotFound:
            return None

    async def _log_case(
        self, guild: discord.Guild, action: str, target_id: int,
        moderator_id: int, reason: str, duration: Optional[str],
    ) -> int:
        case_number = await next_case_number(guild.id)
        await add_mod_case(guild.id, case_number, action, target_id, moderator_id, reason, duration)

        channel_id = await get_moderation_log_channel(guild.id)
        if not channel_id:
            return case_number

        channel = guild.get_channel(channel_id)
        if not channel:
            return case_number

        # Log entries always use the default color, not the guild's embed color.
        embed = discord.Embed(title=f"{action} | Case #{case_number}", color=EMBED_COLOR)
        embed.add_field(name="Offender", value=f"<@{target_id}>", inline=False)
        embed.add_field(name="Reason", value=reason, inline=False)
        if duration:
            embed.add_field(name="Duration", value=duration, inline=False)
        embed.add_field(name="Responsible Moderator", value=f"<@{moderator_id}>", inline=False)
        embed.timestamp = discord.utils.utcnow()
        embed.set_footer(text=f"User ID: {target_id}")

        try:
            await channel.send(embed=embed)
        except discord.HTTPException as e:
            logger.warning(f"Could not log case #{case_number} in channel {channel.id} of guild {guild.id}: {e}")

        return case_number

    async def _notify_owner(self, guild: discord.Guild, embed: discord.Embed):
        """DMs the guild owner, falling back to a ping in the moderation log channel
        when the DM fails. Returns True if the alert reached either destination."""
        owner = guild.owner
        if owner is None and guild.owner_id:
            try:
                owner = await self.bot.fetch_user(guild.owner_id)
            except discord.HTTPException:
                owner = None

        if owner is not None:
            try:
                await owner.send(embed=embed)
                return True
            except (discord.Forbidden, discord.HTTPException):
                pass

        channel_id = await get_moderation_log_channel(guild.id)
        channel = guild.get_channel(channel_id) if channel_id else None
        if channel is not None:
            try:
                await channel.send(content=f"<@{guild.owner_id}>", embed=embed)
                return True
            except (discord.Forbidden, discord.HTTPException):
                pass

        logger.warning(f"Could not deliver an owner alert for guild {guild.id}")
        return False

    @app_commands.command(name="ban", description="Bans a user from the server")
    @app_commands.describe(
        user_id="The ID of the user to ban",
        reason="Reason for the ban",
        duration="How long the ban should last, e.g. 30m, 12h, 7d (leave empty for a permanent ban)",
        delete_messages="How far back to delete the user's messages (leave empty to delete none)",
    )
    @app_commands.choices(delete_messages=DELETE_MESSAGES_CHOICES)
    async def ban(
        self, interaction: discord.Interaction, user_id: str, reason: Reason,
        duration: Optional[Duration] = None, delete_messages: Optional[app_commands.Choice[int]] = None,
    ):
        await self._check_permission(interaction, "ban")

        try:
            target_id = int(user_id)
        except ValueError:
            raise UserError("Invalid user ID. Please enter a numeric Discord user ID.")

        parsed_duration = None
        if duration is not None:
            try:
                parsed_duration = parse_duration(duration)
            except ValueError as e:
                raise UserError(str(e))
            if parsed_duration > MAX_TEMP_BAN_DURATION:
                raise UserError(
                    f"A temporary ban can last at most **{MAX_TEMP_BAN_DURATION.days // 365}** years. "
                    "Leave the duration empty for a permanent ban."
                )

        await interaction.response.defer(ephemeral=True)

        # A user outside the server can be banned too, and has no roles to compare.
        member = await self._find_member(interaction.guild, target_id)
        if member is not None:
            require_outranks(interaction, member)
            require_bot_outranks(member)

        try:
            await interaction.guild.ban(
                discord.Object(id=target_id), reason=reason,
                delete_message_seconds=delete_messages.value if delete_messages else 0,
            )
        except discord.NotFound:
            raise UserError("That user doesn't exist.")
        except discord.Forbidden:
            raise UserError("I don't have permission to ban that user.")

        if parsed_duration:
            unban_at = int((discord.utils.utcnow() + parsed_duration).timestamp())
            case_number = await self._log_case(interaction.guild, "Ban", target_id, interaction.user.id, reason, duration)
            await temp_ban_add(interaction.guild_id, target_id, unban_at, case_number)
            description = f"Banned <@{target_id}> (`{target_id}`) for `{duration}`"
        else:
            # An earlier temporary ban would otherwise still expire.
            await temp_ban_remove(interaction.guild_id, target_id)
            await self._log_case(interaction.guild, "Ban", target_id, interaction.user.id, reason, None)
            description = f"Banned <@{target_id}> (`{target_id}`)"

        if delete_messages:
            description += f" and deleted their messages from the {delete_messages.name.lower()}"

        embed = success_embed(f"{description}.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="unban", description="Unbans a user from the server")
    @app_commands.describe(user_id="The ID of the user to unban", reason="Reason for the unban")
    async def unban(self, interaction: discord.Interaction, user_id: str, reason: Reason):
        await self._check_permission(interaction, "unban")

        try:
            target_id = int(user_id)
        except ValueError:
            raise UserError("Invalid user ID. Please enter a numeric Discord user ID.")

        await interaction.response.defer(ephemeral=True)

        try:
            await interaction.guild.unban(discord.Object(id=target_id), reason=reason)
        except discord.NotFound:
            raise UserError("That user isn't banned.")
        except discord.Forbidden:
            raise UserError("I don't have permission to unban that user.")

        await temp_ban_remove(interaction.guild_id, target_id)
        await self._log_case(interaction.guild, "Unban", target_id, interaction.user.id, reason, None)

        embed = success_embed(f"Unbanned <@{target_id}> (`{target_id}`).")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="kick", description="Kicks a member from the server")
    @app_commands.describe(member="The member to kick", reason="Reason for the kick")
    async def kick(self, interaction: discord.Interaction, member: discord.Member, reason: Reason):
        await self._check_permission(interaction, "kick")
        require_outranks(interaction, member)
        require_bot_outranks(member)

        await interaction.response.defer(ephemeral=True)

        try:
            await member.kick(reason=reason)
        except discord.Forbidden:
            raise UserError("I don't have permission to kick that member.")

        await self._log_case(interaction.guild, "Kick", member.id, interaction.user.id, reason, None)

        embed = success_embed(f"Kicked {member.mention} (`{member.id}`).")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="timeout", description="Times out a member")
    @app_commands.describe(
        member="The member to time out",
        reason="Reason for the timeout",
        duration="How long to time out for, e.g. 10m, 1h, 7d (max 28 days)",
    )
    async def timeout(
        self, interaction: discord.Interaction, member: discord.Member, reason: Reason, duration: Duration,
    ):
        await self._check_permission(interaction, "timeout")
        require_outranks(interaction, member)
        require_bot_outranks(member)

        try:
            parsed_duration = parse_duration(duration)
        except ValueError as e:
            raise UserError(str(e))

        if parsed_duration > MAX_TIMEOUT_DURATION:
            raise UserError("Timeout duration cannot exceed 28 days.")

        await interaction.response.defer(ephemeral=True)

        try:
            await member.timeout(parsed_duration, reason=reason)
        except discord.Forbidden:
            raise UserError("I don't have permission to time out that member.")

        await self._log_case(interaction.guild, "Timeout", member.id, interaction.user.id, reason, duration)

        embed = success_embed(f"Timed out {member.mention} (`{member.id}`) for `{duration}`.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="removetimeout", description="Removes an active timeout from a member")
    @app_commands.describe(member="The member to remove the timeout from", reason="Reason for removing the timeout")
    async def removetimeout(self, interaction: discord.Interaction, member: discord.Member, reason: Reason):
        await self._check_permission(interaction, "removetimeout")
        require_outranks(interaction, member)
        require_bot_outranks(member)

        await interaction.response.defer(ephemeral=True)

        try:
            await member.timeout(None, reason=reason)
        except discord.Forbidden:
            raise UserError("I don't have permission to remove that member's timeout.")

        await self._log_case(interaction.guild, "Timeout Removed", member.id, interaction.user.id, reason, None)

        embed = success_embed(f"Removed timeout from {member.mention} (`{member.id}`).")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="warn", description="Warns a member")
    @app_commands.describe(member="The member to warn", reason="Reason for the warning")
    async def warn(self, interaction: discord.Interaction, member: discord.Member, reason: Reason):
        await self._check_permission(interaction, "warn")
        require_outranks(interaction, member)

        await interaction.response.defer(ephemeral=True)

        case_number = await self._log_case(interaction.guild, "Warn", member.id, interaction.user.id, reason, None)
        await add_warning(interaction.guild_id, case_number, member.id, interaction.user.id, reason)
        count = await count_warnings(interaction.guild_id, member.id)

        if count >= WARN_ESCALATION_THRESHOLD:
            escalation = (WARN_ESCALATION_DURATION, "7d")
        elif count == WARN_TIMEOUT_THRESHOLD:
            escalation = (WARN_TIMEOUT_DURATION, "24h")
        else:
            embed = success_embed(f"Warned {member.mention} (`{member.id}`). This is warning **#{count}**.")
            await interaction.followup.send(embed=embed, ephemeral=True)
            return

        duration, duration_label = escalation
        view = WarnEscalationView(self, member, case_number, count, reason, duration, duration_label)
        view.message = await interaction.followup.send(view=view, ephemeral=True)

    async def _send_pages(self, interaction: discord.Interaction, title: str, lines: list[str]):
        """Sends lines under a title as a private followup, split into pages."""
        header = f"## {title}\n"
        chunks = chunk_text("\n".join(lines), TEXT_DISPLAY_LIMIT - len(header))
        view = PaginatorView(
            [header + chunk for chunk in chunks], await get_guild_embed_color(interaction.guild_id),
        )
        view.message = await interaction.followup.send(view=view, ephemeral=True)

    @app_commands.command(name="warnings", description="Lists warnings for a member, or every member currently in the server")
    @app_commands.describe(member="Leave empty to list warnings for every member currently in the server")
    async def warnings(self, interaction: discord.Interaction, member: Optional[discord.Member] = None):
        await self._check_permission(interaction, "warnings")

        await interaction.response.defer(ephemeral=True)

        if member is not None:
            rows = await get_warnings(interaction.guild_id, member.id)
            if not rows:
                raise UserError(f"{member.mention} has no warnings.")

            lines = [
                f"`#{case}` <t:{created_at}:R> by <@{mod_id}>: {_short_reason(reason)}"
                for case, mod_id, reason, created_at in rows
            ]
            await self._send_pages(interaction, f"Warnings for {discord.utils.escape_markdown(str(member))}", lines)
            return

        rows = await get_all_warnings(interaction.guild_id)
        member_ids = {m.id for m in interaction.guild.members}

        grouped: dict[int, list] = {}
        for case, target_id, mod_id, reason, created_at in rows:
            if target_id not in member_ids:
                continue
            grouped.setdefault(target_id, []).append((case, mod_id, reason, created_at))

        if not grouped:
            raise UserError("No members currently in the server have any warnings.")

        lines = [
            f"<@{target_id}>: **{len(entries)}** {plural(len(entries), 'warning')}"
            for target_id, entries in grouped.items()
        ]
        await self._send_pages(interaction, "Warnings", lines)

    @app_commands.command(name="clearwarnings", description="Clears every warning for a member")
    @app_commands.describe(member="The member whose warnings should be cleared", reason="Reason for clearing the warnings")
    async def clearwarnings(self, interaction: discord.Interaction, member: discord.Member, reason: Reason):
        await self._check_permission(interaction, "clearwarnings")
        # The owner can clear anyone's, their own included.
        if interaction.user.id != interaction.guild.owner_id:
            require_outranks(interaction, member)

        await interaction.response.defer(ephemeral=True)

        count = await count_warnings(interaction.guild_id, member.id)
        if count == 0:
            raise UserError(f"{member.mention} has no warnings to clear.")

        await clear_warnings(interaction.guild_id, member.id)
        await self._log_case(
            interaction.guild, "Warnings Cleared", member.id, interaction.user.id,
            f"{reason}\nCleared {count} {plural(count, 'warning')}.", None,
        )

        embed = success_embed(f"Cleared **{count}** {plural(count, 'warning')} for {member.mention}.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User):
        # Covers unbans made in Discord, so an old expiry can't lift a later ban.
        self._failed_unbans.discard((guild.id, user.id))
        await temp_ban_remove(guild.id, user.id)

    @tasks.loop(seconds=60)
    async def check_temp_bans(self):
        # Guards against ticking before the guild cache is populated: is_ready()
        # is a plain attribute check, safe even before login (unlike
        # wait_until_ready(), which would raise if called this early during
        # the very first cog_load, since bot.start() hasn't run yet at that point).
        if not self.bot.is_ready():
            return

        now_ts = int(discord.utils.utcnow().timestamp())
        for guild_id, user_id, case_number in await temp_bans_due(now_ts):
            # Isolated per row: tasks.loop only auto-retries on network errors, so any
            # other unhandled exception here would kill the loop permanently and silently.
            try:
                guild = self.bot.get_guild(guild_id)
                if not guild:
                    continue

                # The row is only removed once the user is unbanned, so a failure is retried.
                try:
                    await guild.unban(discord.Object(id=user_id), reason="Temporary ban expired")
                except discord.NotFound:
                    # Already unbanned.
                    await temp_ban_remove(guild_id, user_id)
                    continue
                except (discord.HTTPException, aiohttp.ClientError, OSError) as e:
                    if (guild_id, user_id) not in self._failed_unbans:
                        self._failed_unbans.add((guild_id, user_id))
                        logger.warning(
                            f"Could not unban user {user_id} in guild {guild_id} after a temporary ban, "
                            f"retrying every minute: {e}"
                        )
                    continue

                self._failed_unbans.discard((guild_id, user_id))
                await temp_ban_remove(guild_id, user_id)
                await self._log_case(guild, "Unban", user_id, self.bot.user.id, "Temporary ban expired", None)
            except Exception:
                logger.exception(f"Failed to process expired temp ban for user {user_id} in guild {guild_id}")

    @check_temp_bans.error
    async def check_temp_bans_error(self, error: BaseException):
        logger.exception("check_temp_bans loop crashed", exc_info=error)

async def setup(bot: commands.Bot):
    await bot.add_cog(Moderation(bot))
