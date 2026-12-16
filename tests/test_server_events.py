import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import discord

from cogs.commands import config
from cogs.core import command_logger, member_join
from utils.errors import UserError


class AutoroleTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_refused_role_does_not_block_the_rest(self):
        roles = {1: MagicMock(id=1), 2: MagicMock(id=2)}
        refused = discord.Forbidden(MagicMock(status=403, reason="test"), "test")
        member = MagicMock(add_roles=AsyncMock(side_effect=[refused, None]))
        member.guild.get_role = roles.get
        with (
            patch.object(member_join, "get_autoroles", AsyncMock(return_value=[1, 2])),
            self.assertLogs("autoroles", "WARNING"),
        ):
            await member_join.MemberJoin(None)._assign_autoroles(member)
        self.assertEqual([call.args for call in member.add_roles.await_args_list], [(roles[1],), (roles[2],)])

    async def test_unassignable_roles_are_refused(self):
        # default, managed, bot has Manage Roles, assignable, accepted
        cases = [
            (False, False, True, True, True),
            (True, False, True, False, False),
            (False, True, True, False, False),
            (False, False, False, True, False),
            (False, False, True, False, False),
        ]
        for default, managed, manage_roles, assignable, accepted in cases:
            with self.subTest(default=default, managed=managed, manage_roles=manage_roles, assignable=assignable):
                role = MagicMock(id=5, managed=managed)
                role.is_default.return_value = default
                role.is_assignable.return_value = assignable
                interaction = MagicMock(guild_id=1, response=MagicMock(send_message=AsyncMock()))
                interaction.response.is_done.return_value = False
                interaction.guild.me.guild_permissions.manage_roles = manage_roles
                with patch.object(config, "add_autorole", AsyncMock()) as add:
                    try:
                        await config.Config.autoroles_add.callback(MagicMock(), interaction, role)
                    except UserError:
                        pass
                self.assertEqual(add.await_count, int(accepted))


class CommandLoggerTest(unittest.IsolatedAsyncioTestCase):
    async def test_command_does_not_wait_for_the_log_post(self):
        release = asyncio.Event()
        sent = []

        async def send(embed):
            await release.wait()
            sent.append(embed)

        interaction = MagicMock(
            type=discord.InteractionType.application_command,
            namespace=SimpleNamespace(data="x" * 6000),
        )
        interaction.guild.get_channel.return_value = MagicMock(send=send)
        cog = command_logger.CommandLogger(MagicMock())
        with patch.object(command_logger, "get_commands_log_channel", AsyncMock(return_value=3)):
            self.assertTrue(await asyncio.wait_for(cog.log_interaction(interaction), timeout=1))
            self.assertEqual(sent, [])
            release.set()
            await asyncio.gather(*cog._tasks)
        self.assertEqual(len(sent[0].description), command_logger.EMBED_DESCRIPTION_LIMIT)


if __name__ == "__main__":
    unittest.main()
