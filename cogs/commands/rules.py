import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from db.database import (
    get_guild_embed_color, rules_get, rule_add, rule_update, rule_delete, rule_move,
    get_rules_settings, set_rules_footer, set_rules_channel, set_rules_message, set_rules_color,
)
from utils.color import parse_hex_color
from utils.embeds import guild_embed, success_embed
from utils.errors import UserError
from utils.permissions import require_permission, visibility_gate

logger = logging.getLogger("rules")

# Required guild permission for each /rule subcommand. Change the value here to
# regate a command, no other code needs to change.
PERMISSIONS = {
    "add": "manage_guild",
    "edit": "manage_guild",
    "delete": "manage_guild",
    "move": "manage_guild",
    "footer": "manage_guild",
    "color": "manage_guild",
    "channel": "manage_guild",
}

# Discord caps a components message at 40 components and 4000 characters of
# text in total. The layout uses 2 components per rule plus up to 6 more.
MAX_RULES = 17
MESSAGE_TEXT_LIMIT = 4000

MAX_TITLE_LENGTH = 100
MAX_DESCRIPTION_LENGTH = 1000
MAX_FOOTER_LENGTH = 200

HEADER = "# Rules"


def _rule_text(number: int, rule: dict) -> str:
    return f"**#{number} | {rule['title']}**\n{rule['description']}"


def _footer_line(footer: str) -> str:
    return f"-# {footer}"


def _active_footer(settings: dict) -> Optional[str]:
    return settings["footer"] if settings["footer_enabled"] else None


def _check_fits(rules: list[dict], footer: Optional[str]):
    """Raises UserError unless the rules message would fit Discord's limits."""
    if len(rules) > MAX_RULES:
        raise UserError(f"A server can have at most **{MAX_RULES}** rules.")

    total = len(HEADER) + sum(len(_rule_text(n, rule)) for n, rule in enumerate(rules, start=1))
    if footer:
        total += len(_footer_line(footer))
    if total > MESSAGE_TEXT_LIMIT:
        raise UserError(
            f"That would make the rules message **{total}** characters long, "
            f"over Discord's limit of **{MESSAGE_TEXT_LIMIT}**. Shorten a rule first."
        )


def _resolve(value: str, rules: list[dict]) -> int:
    """Index of a picked or typed rule number like 2 or #2."""
    try:
        number = int(value.strip().lstrip("#"))
    except ValueError:
        raise UserError("Pick a rule from the list, or type its number.")
    if not 1 <= number <= len(rules):
        raise UserError(f"There's no rule **#{number}**.")
    return number - 1


class RulesView(discord.ui.LayoutView):
    def __init__(self, rules: list[dict], footer: Optional[str], color: discord.Color):
        super().__init__(timeout=None)

        items = [discord.ui.TextDisplay(HEADER), discord.ui.Separator(), discord.ui.Separator(visible=False)]
        for n, rule in enumerate(rules, start=1):
            if n > 1:
                items.append(discord.ui.Separator())
            items.append(discord.ui.TextDisplay(_rule_text(n, rule)))
        # Only reachable on the posted message, after its last rule is deleted.
        if not rules:
            items.append(discord.ui.TextDisplay("*No rules set.*"))
        if footer:
            items += [discord.ui.Separator(visible=False), discord.ui.Separator(), discord.ui.TextDisplay(_footer_line(footer))]

        self.add_item(discord.ui.Container(*items, accent_color=color))


async def build_rules_view(guild_id: int) -> RulesView:
    settings = await get_rules_settings(guild_id)
    color = discord.Color(int(settings["color"], 16)) if settings["color"] else await get_guild_embed_color(guild_id)
    return RulesView(await rules_get(guild_id), _active_footer(settings), color)


class Rules(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="rules", description="Displays the server rules")
    @app_commands.guild_only()
    async def rules(self, interaction: discord.Interaction):
        if not await rules_get(interaction.guild_id):
            raise UserError("This server has no rules yet.")
        await interaction.response.send_message(view=await build_rules_view(interaction.guild_id), ephemeral=True)


@app_commands.guild_only()
@visibility_gate(*PERMISSIONS.values())
class Rule(commands.GroupCog, group_name="rule"):
    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    async def _check_permission(self, interaction: discord.Interaction, command_name: str):
        await require_permission(interaction, PERMISSIONS[command_name])

    async def _refresh_posted(self, guild: discord.Guild) -> Optional[str]:
        """Brings the rules channel in line with the DB: edits the stored message, or
        posts a new one when it isn't in the rules channel. Returns a note for the
        reply, or None when the message was edited in place or there's nothing to post."""
        settings = await get_rules_settings(guild.id)
        if not settings["channel_id"]:
            return "There's no rules channel yet, use `/rule channel` to post the rules."

        # Kept stored, like the welcome channel, so /serverconfig shows it as deleted.
        channel = guild.get_channel_or_thread(settings["channel_id"])
        if channel is None:
            return "The rules channel was deleted, use `/rule channel` to set a new one."

        view = await build_rules_view(guild.id)
        if settings["message_id"]:
            try:
                await channel.get_partial_message(settings["message_id"]).edit(view=view)
                return None
            except discord.NotFound:
                await set_rules_message(guild.id, None)
            except discord.HTTPException as e:
                logger.warning(f"Couldn't update the rules message in guild {guild.id}: {e}")
                return f"Couldn't update the rules message, check my permissions in {channel.mention}."

        # A missing message is only replaced while there are rules to show.
        if not await rules_get(guild.id):
            return None

        try:
            message = await channel.send(view=view)
        except discord.HTTPException as e:
            logger.warning(f"Couldn't post the rules message in guild {guild.id}: {e}")
            return f"Couldn't post the rules message, check my permissions in {channel.mention}."
        await set_rules_message(guild.id, message.id)

        if settings["message_id"]:
            return f"The rules message wasn't found in {channel.mention}, so a new one was posted at {message.jump_url}."
        return f"Rules posted at {message.jump_url}."

    async def _reply(self, interaction: discord.Interaction, text: str):
        """Refreshes the posted message, then confirms the change."""
        note = await self._refresh_posted(interaction.guild)
        if note:
            text += f"\n\n*{note}*"
        await interaction.followup.send(embed=success_embed(text), ephemeral=True)

    async def _rule_autocomplete(self, interaction: discord.Interaction, current: str):
        current = current.lower().lstrip("#")
        choices = []
        for n, rule in enumerate(await rules_get(interaction.guild_id), start=1):
            if current and current not in str(n) and current not in rule["title"].lower():
                continue
            # Discord rejects a choice name over 100 characters.
            name = f"#{n} | {rule['title']}"
            if len(name) > 100:
                name = name[:97] + "..."
            choices.append(app_commands.Choice(name=name, value=str(n)))
        return choices[:25]

    @app_commands.command(name="add", description="Adds a server rule")
    @app_commands.describe(
        title="Rule title, without the number",
        description="Rule text",
        position="Where to insert it, e.g. 1 for first (leave empty to add it at the end)",
    )
    async def add(
        self, interaction: discord.Interaction,
        title: app_commands.Range[str, 1, MAX_TITLE_LENGTH],
        description: app_commands.Range[str, 1, MAX_DESCRIPTION_LENGTH],
        position: Optional[app_commands.Range[int, 1, None]] = None,
    ):
        await self._check_permission(interaction, "add")
        await interaction.response.defer(ephemeral=True)

        rules = await rules_get(interaction.guild_id)
        index = len(rules) if position is None else min(position, len(rules) + 1) - 1
        planned = rules.copy()
        planned.insert(index, {"title": title, "description": description})
        _check_fits(planned, _active_footer(await get_rules_settings(interaction.guild_id)))

        await rule_add(interaction.guild_id, index + 1, title, description)
        await self._reply(interaction, f"Added rule **#{index + 1} | {title}**.")

    @app_commands.command(name="edit", description="Edits a server rule's title, description, or both")
    @app_commands.describe(
        rule="The rule to edit",
        title="New title (leave empty to keep it)",
        description="New rule text (leave empty to keep it)",
    )
    @app_commands.autocomplete(rule=_rule_autocomplete)
    async def edit(
        self, interaction: discord.Interaction, rule: str,
        title: Optional[app_commands.Range[str, 1, MAX_TITLE_LENGTH]] = None,
        description: Optional[app_commands.Range[str, 1, MAX_DESCRIPTION_LENGTH]] = None,
    ):
        await self._check_permission(interaction, "edit")
        if title is None and description is None:
            raise UserError("Give a new title, a new description, or both.")
        await interaction.response.defer(ephemeral=True)

        rules = await rules_get(interaction.guild_id)
        index = _resolve(rule, rules)
        planned = rules.copy()
        planned[index] = {
            "title": title if title is not None else rules[index]["title"],
            "description": description if description is not None else rules[index]["description"],
        }
        _check_fits(planned, _active_footer(await get_rules_settings(interaction.guild_id)))

        await rule_update(interaction.guild_id, index + 1, title, description)
        await self._reply(interaction, f"Updated rule **#{index + 1} | {planned[index]['title']}**.")

    @app_commands.command(name="delete", description="Deletes a server rule")
    @app_commands.describe(rule="The rule to delete")
    @app_commands.autocomplete(rule=_rule_autocomplete)
    async def delete(self, interaction: discord.Interaction, rule: str):
        await self._check_permission(interaction, "delete")
        await interaction.response.defer(ephemeral=True)

        rules = await rules_get(interaction.guild_id)
        index = _resolve(rule, rules)
        await rule_delete(interaction.guild_id, index + 1)
        # Full text is echoed back so the rule can be re-added.
        await self._reply(interaction, f"Deleted rule {_rule_text(index + 1, rules[index])}")

    @app_commands.command(name="move", description="Moves a server rule to another position")
    @app_commands.describe(rule="The rule to move", position="Its new number, e.g. 1 for first")
    @app_commands.autocomplete(rule=_rule_autocomplete)
    async def move(
        self, interaction: discord.Interaction, rule: str, position: app_commands.Range[int, 1, None],
    ):
        await self._check_permission(interaction, "move")
        await interaction.response.defer(ephemeral=True)

        rules = await rules_get(interaction.guild_id)
        index = _resolve(rule, rules)
        new = min(position, len(rules))
        if new == index + 1:
            raise UserError(f"That rule is already **#{new}**.")

        # A move only reorders the numbers, so the message length can't change.
        await rule_move(interaction.guild_id, index + 1, new)
        await self._reply(interaction, f"Moved **{rules[index]['title']}** from **#{index + 1}** to **#{new}**.")

    @app_commands.command(name="footer", description="Sets the rules footer text, or turns it on or off")
    @app_commands.describe(
        text="Footer text (setting it turns the footer on, unless enabled is also given)",
        enabled="Show or hide the footer, the text is kept either way",
    )
    async def footer(
        self, interaction: discord.Interaction,
        text: Optional[app_commands.Range[str, 1, MAX_FOOTER_LENGTH]] = None,
        enabled: Optional[bool] = None,
    ):
        await self._check_permission(interaction, "footer")
        if text is None and enabled is None:
            raise UserError("Give new footer text, turn it on or off, or both.")
        await interaction.response.defer(ephemeral=True)

        settings = await get_rules_settings(interaction.guild_id)
        new_text = text if text is not None else settings["footer"]
        if enabled is None:
            enabled = True if text is not None else settings["footer_enabled"]
        if enabled and not new_text:
            raise UserError("There's no footer text yet, set it with `text`.")
        if enabled:
            _check_fits(await rules_get(interaction.guild_id), new_text)

        await set_rules_footer(interaction.guild_id, new_text, enabled)
        if enabled:
            await self._reply(interaction, f"Footer is on: {new_text}")
        else:
            await self._reply(interaction, "Footer is off. Its text is kept for when it's turned back on.")

    @app_commands.command(name="color", description="Set or reset the rules message color")
    @app_commands.describe(hex_code="The hex color code (leave empty to use the server's embed color)")
    async def color(self, interaction: discord.Interaction, hex_code: Optional[str] = None):
        await self._check_permission(interaction, "color")

        if not hex_code:
            await interaction.response.defer(ephemeral=True)
            await set_rules_color(interaction.guild_id, None)
            await self._reply(interaction, "Rules color reset, it now follows the server's embed color.")
            return

        try:
            parsed = parse_hex_color(hex_code)
        except ValueError as e:
            raise UserError(str(e))

        await interaction.response.defer(ephemeral=True)
        clean_hex = f"{parsed.value:06X}"
        await set_rules_color(interaction.guild_id, clean_hex)
        await self._reply(interaction, f"Rules color set to `#{clean_hex}`.")

    @app_commands.command(name="channel", description="Set or disable the channel the rules message is kept in")
    @app_commands.describe(channel="The channel to post the rules in (leave empty to disable)")
    async def channel(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
        await self._check_permission(interaction, "channel")
        await interaction.response.defer(ephemeral=True)

        settings = await get_rules_settings(interaction.guild_id)

        if channel is None:
            if not settings["channel_id"]:
                raise UserError("There's no rules channel set.")
            await set_rules_channel(interaction.guild_id, None)
            text = "Rules channel disabled."
            if settings["message_id"]:
                text += (
                    f"\n\n*The rules message stays in <#{settings['channel_id']}> and is no longer updated. "
                    "Setting that channel again picks it back up.*"
                )
            await interaction.followup.send(embed=success_embed(text), ephemeral=True)
            return

        notes = []
        if channel.id == settings["channel_id"]:
            text = f"The rules channel is already {channel.mention}."
        else:
            text = f"Rules channel set to {channel.mention}."
            # Moving away from a set channel starts a new message. With no channel set,
            # the stored message is kept, so the refresh takes it over if it's in this one.
            if settings["channel_id"] and settings["message_id"]:
                await set_rules_message(interaction.guild_id, None)
                notes.append(f"The rules message in <#{settings['channel_id']}> is no longer updated.")
            await set_rules_channel(interaction.guild_id, channel.id)

        refreshed = await self._refresh_posted(interaction.guild)
        if refreshed:
            notes.insert(0, refreshed)
        elif not (await get_rules_settings(interaction.guild_id))["message_id"]:
            notes.insert(0, "The rules are posted there once one is added with `/rule add`.")

        text += "".join(f"\n\n*{note}*" for note in notes)
        # Neutral when the channel was already set and the refresh had nothing to report.
        if channel.id == settings["channel_id"] and not refreshed:
            embed = await guild_embed(interaction.guild_id, text)
        else:
            embed = success_embed(text)
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Rules(bot))
    await bot.add_cog(Rule(bot))
