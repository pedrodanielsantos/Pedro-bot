import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import discord

from cogs.commands.moderation import MAX_REASON_LENGTH, Moderation, WarnEscalationView
from db import database
from utils.chrono import parse_duration
from utils.errors import UserError
from utils.paginator import TEXT_DISPLAY_LIMIT
from utils.permissions import outranks, require_bot_outranks, require_outranks

GUILD_ID = 1
OWNER_ID = 10
BOT_ID = 11

# name: (position, permissions)
ROLES = {
    "everyone": (0, {}),
    "moderator": (2, {"moderate_members": True, "kick_members": True, "ban_members": True}),
    "admin": (3, {"administrator": True}),
    "color": (5, {}),
    "bot": (6, {"ban_members": True, "kick_members": True, "moderate_members": True}),
    "color_above_bot": (7, {}),
}


def http_error(cls, status):
    return cls(MagicMock(status=status, reason="test"), "test")


class ModerationCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guild = MagicMock(id=GUILD_ID, owner_id=OWNER_ID)
        self.guild.ban = AsyncMock()
        self.guild.unban = AsyncMock()
        self.roles = {
            name: discord.Role(guild=self.guild, state=None, data={
                # @everyone shares the server's ID.
                "id": GUILD_ID if name == "everyone" else 100 + position,
                "name": name, "position": position,
                "permissions": str(discord.Permissions(**permissions).value),
            })
            for name, (position, permissions) in ROLES.items()
        }
        self.guild.me = self.member(BOT_ID, "bot")

    def member(self, user_id, *role_names):
        roles = [self.roles["everyone"], *(self.roles[name] for name in role_names)]
        permissions = discord.Permissions()
        for role in roles:
            permissions |= role.permissions
        if permissions.administrator or user_id == OWNER_ID:
            permissions = discord.Permissions.all()
        return SimpleNamespace(
            id=user_id, guild=self.guild, roles=roles, top_role=max(roles), mention=f"<@{user_id}>",
            guild_permissions=permissions, timeout=AsyncMock(), kick=AsyncMock(),
        )

    def interaction(self, user):
        return SimpleNamespace(
            user=user, guild=self.guild, guild_id=GUILD_ID,
            client=SimpleNamespace(user=SimpleNamespace(id=BOT_ID)),
            response=AsyncMock(), followup=AsyncMock(), edit_original_response=AsyncMock(),
        )


class RankTest(ModerationCase):
    def test_outranks(self):
        cases = [
            # actor roles, target roles, allowed
            (["moderator"], [], True),
            (["moderator"], ["color"], True),
            (["moderator"], ["admin"], False),
            (["moderator", "color"], ["admin"], False),
            (["moderator"], ["moderator"], False),
            (["moderator", "color"], ["moderator"], False),
            (["admin"], ["moderator", "color"], True),
            ([], ["moderator"], False),
        ]
        for actor, target, allowed in cases:
            with self.subTest(actor=actor, target=target):
                self.assertEqual(outranks(self.member(20, *actor), self.member(21, *target)), allowed)

    def test_owner_outranks_everyone(self):
        self.assertTrue(outranks(self.member(OWNER_ID), self.member(21, "admin")))

    def test_protected_targets(self):
        admin = self.member(20, "admin")
        for target in (admin, self.member(OWNER_ID), self.guild.me):
            with self.subTest(target=target.id), self.assertRaises(UserError):
                require_outranks(self.interaction(admin), target)

    def test_bot_rank_counts_color_roles(self):
        require_bot_outranks(self.member(21, "color"))
        with self.assertRaises(UserError):
            require_bot_outranks(self.member(21, "color_above_bot"))


class CommandTest(ModerationCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with patch.object(database, "DB_FILE", os.path.join(directory.name, "test.db")):
            await database.initialize_databases()
        self.bot = MagicMock()
        self.bot.user.id = BOT_ID
        self.bot.get_guild.return_value = self.guild
        self.cog = Moderation(self.bot)

    async def asyncTearDown(self):
        await database.close_all_databases()

    async def timers(self):
        return [user_id for _, user_id, _ in await database.temp_bans_due(2**40)]

    async def ban(self, actor, target, duration=None):
        self.guild.get_member.side_effect = lambda user_id: target if user_id == target.id else None
        await Moderation.ban.callback(self.cog, self.interaction(actor), str(target.id), "reason", duration)

    async def test_member_commands_refuse_higher_staff(self):
        moderator, admin = self.member(20, "moderator"), self.member(21, "admin")
        for name, args in (("kick", ()), ("timeout", ("1h",)), ("removetimeout", ()), ("warn", ())):
            with self.subTest(command=name), self.assertRaises(UserError):
                command = getattr(Moderation, name)
                await command.callback(self.cog, self.interaction(moderator), admin, "reason", *args)
        admin.kick.assert_not_awaited()
        admin.timeout.assert_not_awaited()
        self.assertEqual(await database.count_warnings(GUILD_ID, admin.id), 0)

    async def test_member_commands_allow_color_roles(self):
        moderator, target = self.member(20, "moderator"), self.member(21, "color")
        await Moderation.kick.callback(self.cog, self.interaction(moderator), target, "reason")
        await Moderation.timeout.callback(self.cog, self.interaction(moderator), target, "reason", "1h")
        await Moderation.warn.callback(self.cog, self.interaction(moderator), target, "reason")
        target.kick.assert_awaited_once()
        target.timeout.assert_awaited_once()
        self.assertEqual(await database.count_warnings(GUILD_ID, target.id), 1)

    async def test_clearwarnings_on_self_is_owner_only(self):
        admin, owner = self.member(20, "admin"), self.member(OWNER_ID)
        for member in (admin, owner):
            await database.add_warning(GUILD_ID, member.id, member.id, 99, "reason")

        with self.assertRaises(UserError):
            await Moderation.clearwarnings.callback(self.cog, self.interaction(admin), admin, "reason")
        await Moderation.clearwarnings.callback(self.cog, self.interaction(owner), owner, "reason")

        self.assertEqual(await database.count_warnings(GUILD_ID, admin.id), 1)
        self.assertEqual(await database.count_warnings(GUILD_ID, owner.id), 0)

    async def test_ban_refuses_higher_staff(self):
        with self.assertRaises(UserError):
            await self.ban(self.member(20, "moderator"), self.member(21, "admin"))
        self.guild.ban.assert_not_awaited()

    async def test_ban_fetches_a_member_missing_from_the_cache(self):
        self.guild.get_member.return_value = None
        self.guild.fetch_member = AsyncMock(return_value=self.member(21, "admin"))
        with self.assertRaises(UserError):
            await Moderation.ban.callback(self.cog, self.interaction(self.member(20, "moderator")), "21", "reason")
        self.guild.ban.assert_not_awaited()

    async def test_ban_allows_a_user_outside_the_server(self):
        self.guild.get_member.return_value = None
        self.guild.fetch_member = AsyncMock(side_effect=http_error(discord.NotFound, 404))
        await Moderation.ban.callback(self.cog, self.interaction(self.member(20, "moderator")), "21", "reason")
        self.guild.ban.assert_awaited_once()

    async def test_permanent_ban_drops_the_temporary_one(self):
        moderator, target = self.member(20, "moderator"), self.member(21)
        await self.ban(moderator, target, "1h")
        self.assertEqual(await self.timers(), [target.id])
        await self.ban(moderator, target)
        self.assertEqual(await self.timers(), [])

    async def test_unban_in_discord_drops_the_temporary_ban(self):
        await database.temp_ban_add(GUILD_ID, 21, 0, 1)
        await self.cog.on_member_unban(self.guild, SimpleNamespace(id=21))
        self.assertEqual(await self.timers(), [])

    async def test_too_long_durations_are_refused_before_banning(self):
        for duration in ("9999999d", "99999999999d"):
            with self.subTest(duration=duration), self.assertRaises(UserError):
                await self.ban(self.member(20, "moderator"), self.member(21), duration)
        self.guild.ban.assert_not_awaited()

    async def test_expired_ban_is_retried_until_it_succeeds(self):
        await database.temp_ban_add(GUILD_ID, 21, 0, 1)
        for error in (http_error(discord.Forbidden, 403), OSError("offline")):
            self.guild.unban.side_effect = error
            await self.cog.check_temp_bans()
            self.assertEqual(await self.timers(), [21])

        self.guild.unban.side_effect = None
        await self.cog.check_temp_bans()
        self.assertEqual(await self.timers(), [])

    async def test_expired_ban_already_lifted_is_dropped(self):
        await database.temp_ban_add(GUILD_ID, 21, 0, 1)
        self.guild.unban.side_effect = http_error(discord.NotFound, 404)
        await self.cog.check_temp_bans()
        self.assertEqual(await self.timers(), [])

    async def test_escalation_checks_current_roles(self):
        moderator = self.member(20, "moderator")
        for role, allowed in (("color", True), ("admin", False)):
            with self.subTest(role=role):
                current = self.member(21, role)
                self.guild.fetch_member = AsyncMock(return_value=current)
                view = WarnEscalationView(
                    self.cog, self.member(21), 1, 2, "reason", timedelta(hours=24), "24h",
                )
                with patch.object(view, "_alert_owner", AsyncMock()):
                    await view.on_confirm(self.interaction(moderator))
                self.assertEqual(current.timeout.await_count, int(allowed))


    async def test_warn_works_after_a_case_reset(self):
        moderator, target = self.member(20, "moderator"), self.member(21)
        await Moderation.warn.callback(self.cog, self.interaction(moderator), target, "reason")
        await database.reset_case_counter(GUILD_ID)
        self.assertEqual(await database.count_warnings(GUILD_ID, target.id), 0)
        await Moderation.warn.callback(self.cog, self.interaction(moderator), target, "reason")
        self.assertEqual(await database.count_warnings(GUILD_ID, target.id), 1)

    async def warning_pages(self, member=None):
        interaction = self.interaction(self.member(20, "moderator"))
        await Moderation.warnings.callback(self.cog, interaction, member)
        return interaction.followup.send.await_args.kwargs["view"].pages

    async def test_long_warning_lists_are_paged(self):
        target = self.member(21)
        # Longer than a whole page, as a reason stored before the cap can be.
        for case in range(1, 21):
            await database.add_warning(GUILD_ID, case, target.id, 20, "x" * 6000)
        pages = await self.warning_pages(target)
        self.assertGreater(len(pages), 1)
        self.assertLessEqual(max(map(len, pages)), TEXT_DISPLAY_LIMIT)
        for case in range(1, 21):
            self.assertEqual(sum(f"`#{case}`" in page for page in pages), 1)

    async def test_long_member_lists_are_paged(self):
        self.guild.members = [self.member(10**17 + n) for n in range(300)]
        for case, member in enumerate(self.guild.members, start=1):
            await database.add_warning(GUILD_ID, case, member.id, 20, "reason")
        pages = await self.warning_pages()
        self.assertGreater(len(pages), 1)
        self.assertLessEqual(max(map(len, pages)), TEXT_DISPLAY_LIMIT)
        self.assertEqual(sum(page.count("<@") for page in pages), 300)

    async def test_every_reason_is_capped(self):
        reasons = [p for c in self.cog.walk_app_commands() for p in c.parameters if p.name == "reason"]
        self.assertEqual([p.max_value for p in reasons], [MAX_REASON_LENGTH] * 7)

    async def test_failed_mod_log_post_is_reported(self):
        channel = MagicMock(id=30)
        channel.send = AsyncMock(side_effect=http_error(discord.Forbidden, 403))
        self.guild.get_channel.return_value = channel
        await database.set_moderation_log_channel(GUILD_ID, channel.id)
        with self.assertLogs("moderation", "WARNING"):
            await self.cog._log_case(self.guild, "Kick", 21, 20, "reason", None)


class DurationTest(unittest.TestCase):
    def test_parse_duration(self):
        self.assertEqual(parse_duration("1d12h"), timedelta(days=1, hours=12))
        for value in ("", "0m", "abc", "99999999999d"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_duration(value)


if __name__ == "__main__":
    unittest.main()
