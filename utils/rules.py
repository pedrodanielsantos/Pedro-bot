from typing import Optional

import discord

from db.database import get_guild_embed_color, get_rules_settings, rules_get
from utils.errors import UserError

# Discord caps a components message at 40 components and 4000 characters of
# text in total. The layout uses 2 components per rule plus up to 6 more.
MAX_RULES = 17
MESSAGE_TEXT_LIMIT = 4000

HEADER = "# Rules"


def rule_text(number: int, rule: dict) -> str:
    return f"**#{number} | {rule['title']}**\n{rule['description']}"


def _footer_line(footer: str) -> str:
    return f"-# {footer}"


def active_footer(settings: dict) -> Optional[str]:
    return settings["footer"] if settings["footer_enabled"] else None


def check_fits(rules: list[dict], footer: Optional[str]):
    """Raises UserError unless the rules message would fit Discord's limits."""
    if len(rules) > MAX_RULES:
        raise UserError(f"A server can have at most **{MAX_RULES}** rules.")

    total = len(HEADER) + sum(len(rule_text(n, rule)) for n, rule in enumerate(rules, start=1))
    if footer:
        total += len(_footer_line(footer))
    if total > MESSAGE_TEXT_LIMIT:
        raise UserError(
            f"That would make the rules message **{total}** characters long, "
            f"over Discord's limit of **{MESSAGE_TEXT_LIMIT}**. Shorten a rule first."
        )


class RulesView(discord.ui.LayoutView):
    def __init__(self, rules: list[dict], footer: Optional[str], color: discord.Color):
        super().__init__(timeout=None)

        items = [discord.ui.TextDisplay(HEADER), discord.ui.Separator(), discord.ui.Separator(visible=False)]
        for n, rule in enumerate(rules, start=1):
            if n > 1:
                items.append(discord.ui.Separator())
            items.append(discord.ui.TextDisplay(rule_text(n, rule)))
        # Only reachable on the posted message, after its last rule is deleted.
        if not rules:
            items.append(discord.ui.TextDisplay("*No rules set.*"))
        if footer:
            items += [discord.ui.Separator(visible=False), discord.ui.Separator(), discord.ui.TextDisplay(_footer_line(footer))]

        self.add_item(discord.ui.Container(*items, accent_color=color))


async def build_rules_view(guild_id: int) -> RulesView:
    settings = await get_rules_settings(guild_id)
    color = discord.Color(int(settings["color"], 16)) if settings["color"] else await get_guild_embed_color(guild_id)
    return RulesView(await rules_get(guild_id), active_footer(settings), color)
