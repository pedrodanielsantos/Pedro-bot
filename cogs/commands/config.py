import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from config.constants import (
    AUTOCOMPLETE_LIMIT, EMBED_COLOR, MUSIC_DEFAULT_VOLUME, MUSIC_MAX_VOLUME, NEW_LOBBY_TRIGGER, VOICE_VIDEO_QUALITY,
)
from db.database import (
    add_autorole, get_autoroles, get_guild_embed_color, get_guild_settings, get_rules_settings,
    get_welcome_message, remove_autorole, rule_add, rule_delete, rule_move, rule_update, rules_get,
    set_commands_log_channel, set_embed_color, set_guild_lobby_region, set_moderation_log_channel,
    set_music_announce_channel, set_music_dj_role, set_music_volume, set_rules_channel, set_rules_color,
    set_rules_footer, set_rules_message, set_welcome_channel, set_welcome_message,
)
from utils.embeds import guild_embed, success_embed
from utils.errors import UserError
from utils.mentions import command_mentions
from utils.parsing import parse_hex_color
from utils.permissions import require_permission, visibility_gate
from utils.regions import AUTOMATIC_LABEL, guild_region, region_choices, region_label, require_region
from utils.rules import active_footer, build_rules_view, check_fits, rule_text
from utils.welcome import DEFAULT_MESSAGE, WelcomeMessageModal, send_welcome

logger = logging.getLogger("config")

PERMISSION = "administrator"

MAX_RULE_TITLE_LENGTH = 100
MAX_RULE_DESCRIPTION_LENGTH = 1000
MAX_RULE_FOOTER_LENGTH = 200

# Shown in /config view wherever a setting has no stored value.
NOT_SET = "*Not set*"


def _format_channel(guild: discord.Guild, channel_id: int | None) -> str:
    """A stored channel id as a mention. A channel deleted since it was configured
    still has its id shown, so the stale setting is obvious rather than silent."""
    if channel_id is None:
        return NOT_SET
    channel = guild.get_channel(channel_id)
    return channel.mention if channel else f"*Deleted channel* (`{channel_id}`)"


def _format_roles(guild: discord.Guild, role_ids: list[int]) -> str:
    """Stored role ids as mentions, deleted ones included the same way."""
    if not role_ids:
        return NOT_SET
    return ", ".join(
        role.mention if (role := guild.get_role(role_id)) else f"*Deleted role* (`{role_id}`)"
        for role_id in role_ids
    )


def _view_section(heading: str, lines: list[str], hints: list[str]) -> discord.ui.TextDisplay:
    """One /config view section, ending with the commands that change it as subtext."""
    return discord.ui.TextDisplay("\n".join([f"### {heading}", *lines, f"-# {' · '.join(hints)}"]))


def _resolve_rule(value: str, rules: list[dict]) -> int:
    """Index of a picked or typed rule number like 2 or #2."""
    try:
        number = int(value.strip().lstrip("#"))
    except ValueError:
        raise UserError("Pick a rule from the list, or type its number.")
    if not 1 <= number <= len(rules):
        raise UserError(f"There's no rule **#{number}**.")
    return number - 1


async def _reply(interaction: discord.Interaction, embed: discord.Embed):
    """Every /config reply is ephemeral, via followup once deferred."""
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


@app_commands.guild_only()
@visibility_gate(PERMISSION)
class Config(commands.GroupCog, group_name="config", group_description="Configure the bot for this server"):
    lobbies = app_commands.Group(name="lobbies", description="Temporary voice lobbies")
    music = app_commands.Group(name="music", description="Music playback")
    welcome = app_commands.Group(name="welcome", description="The message new members are greeted with")
    rules = app_commands.Group(name="rules", description="Server rules and the rules message")
    autoroles = app_commands.Group(name="autoroles", description="Roles new members are given")
    logs = app_commands.Group(name="logs", description="Log channels")

    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    # Overview

    @app_commands.command(name="view", description="View the server's current bot settings")
    async def view(self, interaction: discord.Interaction):
        await require_permission(interaction, PERMISSION)
        await interaction.response.defer(ephemeral=True)

        settings = await get_guild_settings(interaction.guild_id)
        autoroles = await get_autoroles(interaction.guild_id)
        lobby_label = await region_label(self.bot, settings["lobby_region"])
        embed_color = settings["embed_color"]
        guild = interaction.guild

        dj_role_id = settings["music_dj_role_id"]
        if dj_role_id is None:
            dj_value = f"{NOT_SET}, everyone can control playback"
        else:
            dj_value = _format_roles(guild, [dj_role_id])

        music_volume = settings["music_default_volume"]

        music_channel_id = settings["music_announce_channel_id"]
        if music_channel_id is None:
            music_channel_value = f"{NOT_SET}, follows where /play was last used"
        else:
            music_channel_value = _format_channel(guild, music_channel_id)

        # Unset values name the effective default rather than reading as missing,
        # since they fall back to something rather than being disabled.
        sections = [
            _view_section("General", [
                f"**Embed color:** `#{embed_color}`" if embed_color else f"**Embed color:** `#{EMBED_COLOR:06X}` (default)",
            ], await command_mentions(self.bot, "config color")),
            _view_section("Lobbies", [
                f"**Region:** {lobby_label or f'{AUTOMATIC_LABEL} (default)'}",
            ], await command_mentions(self.bot, "config lobbies region")),
            _view_section("Music", [
                f"**DJ role:** {dj_value}",
                f"**Volume:** {music_volume}%" if music_volume else f"**Volume:** {MUSIC_DEFAULT_VOLUME}% (default)",
                f"**Channel:** {music_channel_value}",
            ], await command_mentions(self.bot, "config music djrole", "config music volume", "config music channel")),
            _view_section("Welcome", [
                f"**Channel:** {_format_channel(guild, settings['welcome_channel_id'])}",
                f"**Message:** {'Custom' if settings['welcome_message'] else f'{NOT_SET}, uses the default'}",
            ], await command_mentions(self.bot, "config welcome channel", "config welcome message")),
            _view_section("Rules", [
                f"**Channel:** {_format_channel(guild, settings['rules_channel_id'])}",
            ], await command_mentions(self.bot, "config rules channel")),
            _view_section("Autoroles", [
                f"**Roles:** {_format_roles(guild, autoroles)}",
            ], await command_mentions(self.bot, "config autoroles add", "config autoroles remove")),
            _view_section("Logs", [
                f"**Commands:** {_format_channel(guild, settings['commands_log_channel_id'])}",
                f"**Moderation:** {_format_channel(guild, settings['moderation_log_channel_id'])}",
            ], await command_mentions(self.bot, "config logs commands", "config logs moderation")),
        ]

        header = discord.ui.TextDisplay(
            f"## Server Config\n-# Bot settings for {discord.utils.escape_markdown(guild.name)}"
        )
        if guild.icon:
            header = discord.ui.Section(header, accessory=discord.ui.Thumbnail(guild.icon.url))

        container = discord.ui.Container(header, accent_color=await get_guild_embed_color(interaction.guild_id))
        for section in sections:
            container.add_item(discord.ui.Separator())
            container.add_item(section)

        view = discord.ui.LayoutView()
        view.add_item(container)
        await interaction.followup.send(view=view, ephemeral=True)

    # General

    @app_commands.command(name="color", description="Set or reset the server's embed color")
    @app_commands.describe(hex_code="The hex color code (leave empty to reset)")
    async def color(self, interaction: discord.Interaction, hex_code: Optional[str] = None):
        await require_permission(interaction, PERMISSION)
        if not hex_code:
            await set_embed_color(interaction.guild_id, None, interaction.user.id)
            embed = discord.Embed(description="Embed color has been reset to default.", color=discord.Color(EMBED_COLOR))
            await _reply(interaction, embed)
            return

        try:
            color = parse_hex_color(hex_code)
        except ValueError as e:
            raise UserError(str(e))

        # Stored without the #.
        clean_hex = f"{color.value:06X}"
        await set_embed_color(interaction.guild_id, clean_hex, interaction.user.id)

        embed = discord.Embed(description=f"Embed color has been updated to `#{clean_hex}`.", color=color)
        await _reply(interaction, embed)

    # Lobbies

    @lobbies.command(name="setup", description="Set up temporary voice lobbies in a category")
    @app_commands.describe(category="The category where lobby channels will be created")
    async def lobbies_setup(self, interaction: discord.Interaction, category: discord.CategoryChannel):
        await require_permission(interaction, PERMISSION)
        await interaction.response.defer(ephemeral=True)

        trigger = discord.utils.get(category.voice_channels, name=NEW_LOBBY_TRIGGER)
        if trigger is None:
            trigger = await category.create_voice_channel(
                NEW_LOBBY_TRIGGER,
                position=0,
                bitrate=category.guild.bitrate_limit,
                video_quality_mode=discord.VideoQualityMode(VOICE_VIDEO_QUALITY),
                rtc_region=await guild_region(self.bot, interaction.guild_id),
            )

        await _reply(interaction, success_embed(f"Lobby system set in **{category.name}**:\n- {trigger.mention}"))

    @lobbies.command(name="region", description="Set or reset the voice region new lobbies are created in")
    @app_commands.describe(region="The region to use (leave empty to let Discord choose)")
    async def lobbies_region(self, interaction: discord.Interaction, region: Optional[str] = None):
        await require_permission(interaction, PERMISSION)
        await interaction.response.defer(ephemeral=True)

        if not region:
            await set_guild_lobby_region(interaction.guild_id, None)
            await _reply(interaction, success_embed("Lobby region has been reset, Discord will choose it automatically."))
            return

        label = await require_region(self.bot, region)

        await set_guild_lobby_region(interaction.guild_id, region)
        await _reply(interaction, success_embed(f"New lobbies will now be created in **{label}**."))

    @lobbies_region.autocomplete("region")
    async def lobbies_region_autocomplete(self, interaction: discord.Interaction, current: str):
        return await region_choices(self.bot, current)

    # Music

    @music.command(name="djrole", description="Set or reset the role required to control music playback")
    @app_commands.describe(role="The DJ role (leave empty to let everyone control playback)")
    async def music_djrole(self, interaction: discord.Interaction, role: Optional[discord.Role] = None):
        await require_permission(interaction, PERMISSION)

        if not role:
            await set_music_dj_role(interaction.guild_id, None)
            await _reply(interaction, success_embed("DJ role has been reset, everyone can control playback."))
            return

        await set_music_dj_role(interaction.guild_id, role.id)
        # The gate only applies while others are listening, so say so rather than
        # implying it locks the commands outright.
        await _reply(interaction, success_embed(
            f"{role.mention} is now the DJ role. Members without it can still control "
            "playback when nobody else is listening."
        ))

    @music.command(name="volume", description="Set or reset the volume new players start at")
    @app_commands.describe(percent=f"1 to {MUSIC_MAX_VOLUME} (leave empty to reset to {MUSIC_DEFAULT_VOLUME})")
    async def music_volume(self, interaction: discord.Interaction, percent: Optional[int] = None):
        await require_permission(interaction, PERMISSION)

        if percent is None:
            await set_music_volume(interaction.guild_id, None)
            await _reply(interaction, success_embed(f"Starting volume has been reset to **{MUSIC_DEFAULT_VOLUME}%**."))
            return

        if not 1 <= percent <= MUSIC_MAX_VOLUME:
            raise UserError(f"Volume must be between 1 and {MUSIC_MAX_VOLUME}.")

        await set_music_volume(interaction.guild_id, percent)
        await _reply(interaction, success_embed(f"New players will start at **{percent}%** volume."))

    @music.command(name="channel", description="Set or reset the channel music announcements are posted in")
    @app_commands.describe(channel="The channel to announce in (leave empty to follow wherever /play was last used)")
    async def music_channel(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
        await require_permission(interaction, PERMISSION)

        if channel is None:
            await set_music_announce_channel(interaction.guild_id, None)
            await _reply(interaction, success_embed(
                "Music channel has been reset, announcements follow the channel "
                "`/play` or `/insert` was last used in."
            ))
            return

        # Sends there fail silently, so a channel the bot can't post in would
        # read as announcements stopping.
        permissions = channel.permissions_for(interaction.guild.me)
        if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
            raise UserError(f"I need permission to view, send messages and embed links in {channel.mention}.")

        await set_music_announce_channel(interaction.guild_id, channel.id)
        await _reply(interaction, success_embed(
            f"Music announcements and playback changes will now be posted in {channel.mention}. "
            "Commands still work in any channel."
        ))

    # Welcome

    @welcome.command(name="channel", description="Set or disable the welcome message channel")
    @app_commands.describe(channel="The channel to send welcome messages in (leave empty to disable)")
    async def welcome_channel(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
        await require_permission(interaction, PERMISSION)

        if channel is None:
            await set_welcome_channel(interaction.guild_id, None)
            await _reply(interaction, success_embed("Welcome messages have been disabled."))
            return

        await set_welcome_channel(interaction.guild_id, channel.id)
        await _reply(interaction, success_embed(f"Welcome messages will now be sent in {channel.mention}."))

    @welcome.command(name="message", description="Edit or reset the welcome message text")
    @app_commands.describe(reset="Go back to the default message instead of editing it")
    async def welcome_message(self, interaction: discord.Interaction, reset: bool = False):
        await require_permission(interaction, PERMISSION)

        if reset:
            await set_welcome_message(interaction.guild_id, None)
            await _reply(interaction, success_embed(f"Welcome message reset to the default:\n>>> {DEFAULT_MESSAGE}"))
            return

        current = await get_welcome_message(interaction.guild_id) or DEFAULT_MESSAGE
        await interaction.response.send_modal(WelcomeMessageModal(current))

    @welcome.command(name="test", description="Simulate a member joining to test the welcome message")
    async def welcome_test(self, interaction: discord.Interaction):
        await require_permission(interaction, PERMISSION)
        await interaction.response.defer(ephemeral=True)

        # Sent for the bot itself, which the member join listener would skip.
        await send_welcome(interaction.guild.me)
        await _reply(interaction, success_embed("Simulated a member joining, with the bot as the member."))

    # Rules

    async def _refresh_rules(self, guild: discord.Guild) -> Optional[str]:
        """Brings the rules channel in line with the DB: edits the stored message, or
        posts a new one when it isn't in the rules channel. Returns a note for the
        reply, or None when the message was edited in place or there's nothing to post."""
        settings = await get_rules_settings(guild.id)
        if not settings["channel_id"]:
            return "There's no rules channel yet, use `/config rules channel` to post the rules."

        # Kept stored, like the welcome channel, so /config view shows it as deleted.
        channel = guild.get_channel_or_thread(settings["channel_id"])
        if channel is None:
            return "The rules channel was deleted, use `/config rules channel` to set a new one."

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

    async def _rules_reply(self, interaction: discord.Interaction, text: str):
        """Refreshes the posted message, then confirms the change."""
        note = await self._refresh_rules(interaction.guild)
        if note:
            text += f"\n\n*{note}*"
        await _reply(interaction, success_embed(text))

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
        return choices[:AUTOCOMPLETE_LIMIT]

    @rules.command(name="add", description="Add a server rule")
    @app_commands.describe(
        title="Rule title, without the number",
        description="Rule text",
        position="Where to insert it, e.g. 1 for first (leave empty to add it at the end)",
    )
    async def rules_add(
        self, interaction: discord.Interaction,
        title: app_commands.Range[str, 1, MAX_RULE_TITLE_LENGTH],
        description: app_commands.Range[str, 1, MAX_RULE_DESCRIPTION_LENGTH],
        position: Optional[app_commands.Range[int, 1, None]] = None,
    ):
        await require_permission(interaction, PERMISSION)
        await interaction.response.defer(ephemeral=True)

        rules = await rules_get(interaction.guild_id)
        index = len(rules) if position is None else min(position, len(rules) + 1) - 1
        planned = rules.copy()
        planned.insert(index, {"title": title, "description": description})
        check_fits(planned, active_footer(await get_rules_settings(interaction.guild_id)))

        await rule_add(interaction.guild_id, index + 1, title, description)
        await self._rules_reply(interaction, f"Added rule **#{index + 1} | {title}**.")

    @rules.command(name="edit", description="Edit a server rule's title, description, or both")
    @app_commands.describe(
        rule="The rule to edit",
        title="New title (leave empty to keep it)",
        description="New rule text (leave empty to keep it)",
    )
    @app_commands.autocomplete(rule=_rule_autocomplete)
    async def rules_edit(
        self, interaction: discord.Interaction, rule: str,
        title: Optional[app_commands.Range[str, 1, MAX_RULE_TITLE_LENGTH]] = None,
        description: Optional[app_commands.Range[str, 1, MAX_RULE_DESCRIPTION_LENGTH]] = None,
    ):
        await require_permission(interaction, PERMISSION)
        if title is None and description is None:
            raise UserError("Give a new title, a new description, or both.")
        await interaction.response.defer(ephemeral=True)

        rules = await rules_get(interaction.guild_id)
        index = _resolve_rule(rule, rules)
        planned = rules.copy()
        planned[index] = {
            "title": title if title is not None else rules[index]["title"],
            "description": description if description is not None else rules[index]["description"],
        }
        check_fits(planned, active_footer(await get_rules_settings(interaction.guild_id)))

        await rule_update(interaction.guild_id, index + 1, title, description)
        await self._rules_reply(interaction, f"Updated rule **#{index + 1} | {planned[index]['title']}**.")

    @rules.command(name="delete", description="Delete a server rule")
    @app_commands.describe(rule="The rule to delete")
    @app_commands.autocomplete(rule=_rule_autocomplete)
    async def rules_delete(self, interaction: discord.Interaction, rule: str):
        await require_permission(interaction, PERMISSION)
        await interaction.response.defer(ephemeral=True)

        rules = await rules_get(interaction.guild_id)
        index = _resolve_rule(rule, rules)
        await rule_delete(interaction.guild_id, index + 1)
        # Full text is echoed back so the rule can be re-added.
        await self._rules_reply(interaction, f"Deleted rule {rule_text(index + 1, rules[index])}")

    @rules.command(name="move", description="Move a server rule to another position")
    @app_commands.describe(rule="The rule to move", position="Its new number, e.g. 1 for first")
    @app_commands.autocomplete(rule=_rule_autocomplete)
    async def rules_move(
        self, interaction: discord.Interaction, rule: str, position: app_commands.Range[int, 1, None],
    ):
        await require_permission(interaction, PERMISSION)
        await interaction.response.defer(ephemeral=True)

        rules = await rules_get(interaction.guild_id)
        index = _resolve_rule(rule, rules)
        new = min(position, len(rules))
        if new == index + 1:
            raise UserError(f"That rule is already **#{new}**.")

        # A move only reorders the numbers, so the message length can't change.
        await rule_move(interaction.guild_id, index + 1, new)
        await self._rules_reply(interaction, f"Moved **{rules[index]['title']}** from **#{index + 1}** to **#{new}**.")

    @rules.command(name="footer", description="Set the rules footer text, or turn it on or off")
    @app_commands.describe(
        text="Footer text (setting it turns the footer on, unless enabled is also given)",
        enabled="Show or hide the footer, the text is kept either way",
    )
    async def rules_footer(
        self, interaction: discord.Interaction,
        text: Optional[app_commands.Range[str, 1, MAX_RULE_FOOTER_LENGTH]] = None,
        enabled: Optional[bool] = None,
    ):
        await require_permission(interaction, PERMISSION)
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
            check_fits(await rules_get(interaction.guild_id), new_text)

        await set_rules_footer(interaction.guild_id, new_text, enabled)
        if enabled:
            await self._rules_reply(interaction, f"Footer is on: {new_text}")
        else:
            await self._rules_reply(interaction, "Footer is off. Its text is kept for when it's turned back on.")

    @rules.command(name="color", description="Set or reset the rules message color")
    @app_commands.describe(hex_code="The hex color code (leave empty to use the server's embed color)")
    async def rules_color(self, interaction: discord.Interaction, hex_code: Optional[str] = None):
        await require_permission(interaction, PERMISSION)

        if not hex_code:
            await interaction.response.defer(ephemeral=True)
            await set_rules_color(interaction.guild_id, None)
            await self._rules_reply(interaction, "Rules color reset, it now follows the server's embed color.")
            return

        try:
            parsed = parse_hex_color(hex_code)
        except ValueError as e:
            raise UserError(str(e))

        await interaction.response.defer(ephemeral=True)
        clean_hex = f"{parsed.value:06X}"
        await set_rules_color(interaction.guild_id, clean_hex)
        await self._rules_reply(interaction, f"Rules color set to `#{clean_hex}`.")

    @rules.command(name="channel", description="Set or disable the channel the rules message is kept in")
    @app_commands.describe(channel="The channel to post the rules in (leave empty to disable)")
    async def rules_channel(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
        await require_permission(interaction, PERMISSION)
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
            await _reply(interaction, success_embed(text))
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

        refreshed = await self._refresh_rules(interaction.guild)
        if refreshed:
            notes.insert(0, refreshed)
        elif not (await get_rules_settings(interaction.guild_id))["message_id"]:
            notes.insert(0, "The rules are posted there once one is added with `/config rules add`.")

        text += "".join(f"\n\n*{note}*" for note in notes)
        # Neutral when the channel was already set and the refresh had nothing to report.
        if channel.id == settings["channel_id"] and not refreshed:
            embed = await guild_embed(interaction.guild_id, text)
        else:
            embed = success_embed(text)
        await _reply(interaction, embed)

    # Autoroles

    @autoroles.command(name="add", description="Add a role new members are given automatically")
    @app_commands.describe(role="The role to give new members")
    async def autoroles_add(self, interaction: discord.Interaction, role: discord.Role):
        await require_permission(interaction, PERMISSION)
        # A failure when someone joins is only logged, so it's caught here.
        if role.is_default() or role.managed:
            raise UserError(f"{role.mention} can't be given to members by hand, so it can't be an autorole.")
        if not interaction.guild.me.guild_permissions.manage_roles:
            raise UserError("I need the **Manage Roles** permission to give roles to new members.")
        if not role.is_assignable():
            raise UserError(f"My highest role must be above {role.mention} to give it to new members.")

        await add_autorole(interaction.guild_id, role.id)
        await _reply(interaction, success_embed(f"New members will now be given {role.mention}."))

    @autoroles.command(name="remove", description="Stop giving new members a role")
    @app_commands.describe(role="The role to stop giving new members")
    async def autoroles_remove(self, interaction: discord.Interaction, role: discord.Role):
        await require_permission(interaction, PERMISSION)
        await remove_autorole(interaction.guild_id, role.id)
        await _reply(interaction, success_embed(f"New members will no longer be given {role.mention}."))

    # Logs

    @logs.command(name="commands", description="Set or disable the log channel for every command used")
    @app_commands.describe(channel="The channel to send command logs in (leave empty to disable)")
    async def logs_commands(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
        await require_permission(interaction, PERMISSION)
        if channel is None:
            await set_commands_log_channel(interaction.guild_id, None)
            await _reply(interaction, success_embed("Command logging has been disabled."))
            return

        await set_commands_log_channel(interaction.guild_id, channel.id)
        await _reply(interaction, success_embed(f"Commands will now be logged in {channel.mention}."))

    @logs.command(name="moderation", description="Set or disable the moderation log channel")
    @app_commands.describe(channel="The channel to send moderation logs in (leave empty to disable)")
    async def logs_moderation(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
        await require_permission(interaction, PERMISSION)
        if channel is None:
            await set_moderation_log_channel(interaction.guild_id, None)
            await _reply(interaction, success_embed("Moderation logging has been disabled."))
            return

        await set_moderation_log_channel(interaction.guild_id, channel.id)
        await _reply(interaction, success_embed(f"Moderation actions will now be logged in {channel.mention}."))


async def setup(bot: commands.Bot):
    await bot.add_cog(Config(bot))
