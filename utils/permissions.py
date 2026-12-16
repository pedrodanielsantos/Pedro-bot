from typing import Optional

import discord
from discord import app_commands

from utils.errors import UserError

# Guild permissions used to gate commands, ordered from least to most privileged.
PRIVILEGE_ORDER = (
    "moderate_members",
    "kick_members",
    "ban_members",
    "administrator",
)

# Permissions that make a role a staff role. Roles granting none of these, such
# as color roles, are ignored when ranking members.
STAFF_PERMISSIONS = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "ban_members",
    "kick_members",
    "moderate_members",
)

# Permissions whose API name doesn't match the label Discord shows in role
# settings. Anything else is title-cased and already matches.
PERMISSION_LABELS = {
    "moderate_members": "Timeout Members",
}


def permission_label(permission: str) -> str:
    """The name a member sees on the permission in role and channel settings."""
    return PERMISSION_LABELS.get(permission, permission.replace("_", " ").title())


async def require_permission(interaction: discord.Interaction, permission: str):
    """Raises UserError unless interaction.user has the given guild permission."""
    guild_permissions = getattr(interaction.user, "guild_permissions", None)
    if guild_permissions and getattr(guild_permissions, permission):
        return

    raise UserError(f"You need the **{permission_label(permission)}** permission to use this command.")


def staff_role(member: discord.Member) -> Optional[discord.Role]:
    """The member's highest role granting a staff permission, or None."""
    return max(
        (
            role for role in member.roles
            if not role.is_default() and any(getattr(role.permissions, name) for name in STAFF_PERMISSIONS)
        ),
        default=None,
    )


def outranks(actor: discord.Member, target: discord.Member) -> bool:
    """Whether actor's staff role is above target's. The server owner outranks everyone."""
    if actor.id == actor.guild.owner_id:
        return True
    target_role = staff_role(target)
    if target_role is None:
        return True
    actor_role = staff_role(actor)
    return actor_role is not None and actor_role > target_role


def require_outranks(interaction: discord.Interaction, target: discord.Member):
    """Raises UserError unless interaction.user may moderate target."""
    if target.id == interaction.user.id:
        raise UserError("You can't use this command on yourself.")
    if target.id == interaction.guild.owner_id:
        raise UserError("You can't use this command on the server owner.")
    if target.id == interaction.client.user.id:
        raise UserError("You can't use this command on me.")
    if not outranks(interaction.user, target):
        raise UserError(f"{target.mention} has a staff role equal to or above yours.")


def require_bot_outranks(target: discord.Member):
    """Raises UserError if Discord would refuse the bot acting on target. Unlike
    outranks(), Discord compares every role."""
    if target.top_role >= target.guild.me.top_role:
        raise UserError(f"My highest role must be above {target.mention}'s highest role, color roles included.")


def visibility_gate(*permissions: str):
    """Hides a command from members who can't use it, in the command picker and
    in /help. Discord only supports this per top-level command, so a group is
    gated by its least privileged subcommand and every command still checks its
    own permission at runtime. A server can narrow it in its Integrations
    settings, but a role granted access there still fails the runtime check.

    Applied to a GroupCog class, or to a standalone command. On a plain Cog the
    class is not a command, so a gate there is silently ignored."""
    weakest = min(permissions, key=PRIVILEGE_ORDER.index)
    return app_commands.default_permissions(**{weakest: True})


def required_permissions(command: app_commands.Command) -> Optional[discord.Permissions]:
    """The gate applied to a command, taken from its group when it has none itself."""
    node = command
    while node is not None:
        if node.default_permissions is not None:
            return node.default_permissions
        node = node.parent
    return None


def is_visible_to(user, command: app_commands.Command) -> bool:
    """Whether a member passes a command's gate. Mirrors the command picker,
    except for per-server overrides, which the bot can't read."""
    required = required_permissions(command)
    if required is None:
        return True

    guild_permissions = getattr(user, "guild_permissions", None)
    return guild_permissions is not None and guild_permissions.is_superset(required)
