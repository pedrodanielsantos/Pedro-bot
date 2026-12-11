"""Regenerate the command reference table in docs/commands.md from the cogs.

This is a dev tool, not part of the running bot. It statically parses every
cog for its slash commands (name + description) and rewrites the block between
the ``<!-- COMMANDS:START -->`` / ``<!-- COMMANDS:END -->`` markers in the doc.
Command categories and their order are read straight from
``cogs/commands/help.py`` so the doc, and the in-Discord /help, stay in sync
from a single source of truth.

Run it from anywhere:

    py -3.13 scripts/gen_readme.py

Exit codes:
    0  the doc was already up to date (no changes written)
    10 the doc was regenerated (changes written)
    1  something went wrong
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COGS_DIR = ROOT / "cogs"
HELP_FILE = COGS_DIR / "commands" / "help.py"
COMMANDS_DOC = ROOT / "docs" / "commands.md"

START_MARKER = "<!-- COMMANDS:START -->"
END_MARKER = "<!-- COMMANDS:END -->"

DEFAULT_DESCRIPTION = "No description provided."


def _literal_assignments(source: str, names: set[str]) -> dict[str, object]:
    """Pull top-level ``NAME = <literal>`` assignments out of a module source."""
    tree = ast.parse(source)
    found: dict[str, object] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id in names:
                found[target.id] = ast.literal_eval(node.value)
    return found


def load_help_config() -> tuple[dict[str, str], list[str], str]:
    """Read the category map / order / default from help.py (no import needed)."""
    cfg = _literal_assignments(
        HELP_FILE.read_text(encoding="utf-8"),
        {"COMMAND_CATEGORIES", "CATEGORY_ORDER", "DEFAULT_CATEGORY"},
    )
    return (
        cfg.get("COMMAND_CATEGORIES", {}),
        cfg.get("CATEGORY_ORDER", []),
        cfg.get("DEFAULT_CATEGORY", "Other"),
    )


def _is_slash_decorator(dec: ast.expr) -> bool:
    """True for @app_commands.command(...) and @commands.hybrid_command(...)."""
    if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
        return False
    if dec.func.attr == "hybrid_command":
        return True
    # Plain "command" must be app_commands.command, not commands.command
    # (the latter are prefix-only owner tools we intentionally skip).
    return (
        dec.func.attr == "command"
        and isinstance(dec.func.value, ast.Name)
        and dec.func.value.id == "app_commands"
    )


def _decorator_kwargs(dec: ast.Call) -> dict[str, str]:
    out: dict[str, str] = {}
    for kw in dec.keywords:
        if kw.arg in ("name", "description") and isinstance(kw.value, ast.Constant):
            out[kw.arg] = kw.value.value
    return out


def _group_name(cls: ast.ClassDef) -> str | None:
    for kw in cls.keywords:
        if kw.arg == "group_name" and isinstance(kw.value, ast.Constant):
            return kw.value.value
    return None


def _subgroups(cls: ast.ClassDef) -> dict[str, str]:
    """Class attributes assigned ``app_commands.Group(name=...)``, attribute name -> group name."""
    found: dict[str, str] = {}
    for node in cls.body:
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)):
            continue
        func = node.value.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr == "Group"
            and isinstance(func.value, ast.Name)
            and func.value.id == "app_commands"
        ):
            continue
        name = _decorator_kwargs(node.value).get("name")
        if not name:
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                found[target.id] = name
    return found


def _subgroup_of(dec: ast.expr, subgroups: dict[str, str]) -> str | None:
    """The subgroup name for ``@<subgroup>.command(...)``, else None."""
    if (
        isinstance(dec, ast.Call)
        and isinstance(dec.func, ast.Attribute)
        and dec.func.attr == "command"
        and isinstance(dec.func.value, ast.Name)
    ):
        return subgroups.get(dec.func.value.id)
    return None


def _module_level_list(tree: ast.Module, name: str) -> list | None:
    """Pull a top-level ``NAME = [...]`` list-of-literals assignment out of a module."""
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            value = node.value
        else:
            continue
        try:
            return ast.literal_eval(value)
        except ValueError:
            return None
    return None


def _factory_loop_commands(cls: ast.ClassDef, tree: ast.Module) -> list[tuple[str, str]]:
    """Detect ``for a, b, ... in TABLE: locals()[a] = factory(...)`` blocks used to
    register commands data-driven from a module-level table (see cogs/commands/image.py),
    and pull (name, description) pairs out of that table.
    """
    results: list[tuple[str, str]] = []
    for item in cls.body:
        if not isinstance(item, ast.For):
            continue
        if not isinstance(item.target, ast.Tuple) or not isinstance(item.iter, ast.Name):
            continue
        var_names = [elt.id for elt in item.target.elts if isinstance(elt, ast.Name)]
        if not var_names:
            continue

        registers_commands = any(
            isinstance(stmt, ast.Assign)
            and isinstance(stmt.targets[0], ast.Subscript)
            and isinstance(stmt.targets[0].value, ast.Call)
            and isinstance(stmt.targets[0].value.func, ast.Name)
            and stmt.targets[0].value.func.id == "locals"
            for stmt in item.body
        )
        if not registers_commands:
            continue

        table = _module_level_list(tree, item.iter.id)
        if not table:
            continue

        name_idx = next((i for i, n in enumerate(var_names) if "name" in n.lower()), None)
        desc_idx = next((i for i, n in enumerate(var_names) if "desc" in n.lower()), None)
        if name_idx is None:
            continue

        for row in table:
            if not isinstance(row, (tuple, list)) or name_idx >= len(row):
                continue
            name = row[name_idx]
            desc = row[desc_idx] if desc_idx is not None and desc_idx < len(row) else DEFAULT_DESCRIPTION
            results.append((name, desc))
    return results


def collect_commands() -> list[tuple[str, str]]:
    """Return (qualified_name, description) for every slash command in cogs/."""
    commands: list[tuple[str, str]] = []
    for path in sorted(COGS_DIR.rglob("*.py")):
        if path.name.startswith("__"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for cls in ast.walk(tree):
            if not isinstance(cls, ast.ClassDef):
                continue
            group = _group_name(cls)
            subgroups = _subgroups(cls)
            for item in cls.body:
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for dec in item.decorator_list:
                    subgroup = _subgroup_of(dec, subgroups)
                    if subgroup is None and not _is_slash_decorator(dec):
                        continue
                    kwargs = _decorator_kwargs(dec)
                    name = kwargs.get("name")
                    if not name:
                        continue
                    qualified = " ".join(part for part in (group, subgroup, name) if part)
                    desc = kwargs.get("description") or DEFAULT_DESCRIPTION
                    commands.append((qualified, desc))
                    break
            for name, desc in _factory_loop_commands(cls, tree):
                qualified = f"{group} {name}" if group else name
                commands.append((qualified, desc))
    return commands


def category_for(qualified: str, categories: dict[str, str], default: str) -> str:
    if qualified in categories:
        return categories[qualified]
    root = qualified.split(" ", 1)[0]
    return categories.get(root, default)


def render_table() -> str:
    categories, order, default = load_help_config()
    commands = collect_commands()

    buckets: dict[str, list[tuple[str, str]]] = {}
    for qualified, desc in commands:
        cat = category_for(qualified, categories, default)
        buckets.setdefault(cat, []).append((qualified, desc))

    ordered = [c for c in order if c in buckets]
    ordered += [c for c in buckets if c not in order]

    lines: list[str] = []
    for cat in ordered:
        lines.append(f"### {cat}")
        lines.append("")
        lines.append("| Command | Description |")
        lines.append("| --- | --- |")
        for qualified, desc in sorted(buckets[cat]):
            lines.append(f"| `/{qualified}` | {desc} |")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    if not COMMANDS_DOC.exists():
        print(f"[gen_readme] doc not found at {COMMANDS_DOC}", file=sys.stderr)
        return 1

    text = COMMANDS_DOC.read_text(encoding="utf-8")
    if START_MARKER not in text or END_MARKER not in text:
        print(
            f"[gen_readme] markers not found; add {START_MARKER} / {END_MARKER} "
            "around the command section in docs/commands.md",
            file=sys.stderr,
        )
        return 1

    before, rest = text.split(START_MARKER, 1)
    _, after = rest.split(END_MARKER, 1)

    table = render_table()
    new_text = f"{before}{START_MARKER}\n\n{table}\n{END_MARKER}{after}"

    if new_text == text:
        print("[gen_readme] docs/commands.md already up to date.")
        return 0

    COMMANDS_DOC.write_text(new_text, encoding="utf-8")
    print("[gen_readme] command table regenerated.")
    return 10


if __name__ == "__main__":
    sys.exit(main())
