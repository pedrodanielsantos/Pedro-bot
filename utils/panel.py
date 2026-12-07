from dataclasses import dataclass, field

import discord


@dataclass
class PanelSection:
    """One headed group of lines, with optional hints (e.g. command mentions) as subtext."""
    heading: str
    lines: list[str]
    hints: list[str] = field(default_factory=list)


def _section_text(section: PanelSection) -> discord.ui.TextDisplay:
    parts = [f"### {section.heading}", *section.lines]
    if section.hints:
        # Empty line keeps the hints from crowding the last line.
        parts += ["", f"-# {' · '.join(section.hints)}"]
    return discord.ui.TextDisplay("\n".join(parts))


def panel_view(
    title: str,
    subtitle: str,
    sections: list[PanelSection],
    color,
    thumbnail_url: str | None = None,
) -> discord.ui.LayoutView:
    """Sections in one accent-colored container, a separator before each."""
    header = discord.ui.TextDisplay(f"## {title}\n-# {subtitle}")
    if thumbnail_url:
        header = discord.ui.Section(header, accessory=discord.ui.Thumbnail(thumbnail_url))

    container = discord.ui.Container(header, accent_color=color)
    for section in sections:
        container.add_item(discord.ui.Separator())
        container.add_item(_section_text(section))

    view = discord.ui.LayoutView()
    view.add_item(container)
    return view
