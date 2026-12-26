"""A repository's agent instructions have one entry point: ``AGENTS.md``.

Codex reads ``AGENTS.md`` and does not follow an ``@`` import. Claude Code
reads ``CLAUDE.md`` and does. So the instructions live in ``AGENTS.md`` and
``CLAUDE.md`` is the one line ``@AGENTS.md``: both agents then read the same
text. Anything else in ``CLAUDE.md`` reaches one agent and not the other, and
a sentence around the import ("see @AGENTS.md") is where that starts.

Both files are looked for at the repository root: the nearest directory, at
or above the project this kit measures, that holds ``.git``. A monorepo keeps
its kit instances in subdirectories, and a linked worktree's ``.git`` is a
file. A tree with no ``.git`` above it (an exported commit) is not checked.

They are two files. Where one is a link to the other, writing the import line
to ``CLAUDE.md`` writes it over the instructions, so a linked pair is refused
with its own fix and never the general one. A link whose target is not there
is refused before anything else is said, for the same reason: text written to
the target would be overwritten through the link. An ``AGENTS.md`` whose every
line is an import holds nothing Codex reads, and is refused as well.

This is a convention, not an architectural invariant. A repository that
organises its instructions another way turns the check off in
``docs/architecture.toml``::

    [conventions]
    agent_instructions = false
"""

from __future__ import annotations

import os
import pathlib
import re

import pytest

from tests.guardrail._common import REPO_ROOT, load_architecture

INSTRUCTIONS = "AGENTS.md"
ENTRY = "CLAUDE.md"
IMPORT_LINE = "@" + INSTRUCTIONS
# A line that is an import and nothing else, however its path is spelt.
_IMPORT_ONLY = re.compile(r"@\S+")
# Git's spelling of a path from the top of the repository, good in any directory.
_HISTORY = f"git log -- :/{INSTRUCTIONS} :/{ENTRY}"
SETTING = "agent_instructions"
# A lone line up to this long is quoted back; anything more is counted.
_QUOTABLE = 60


def _conventions() -> object:
    """The ``[conventions]`` table, whatever the config holds under that name."""
    return load_architecture().get("conventions", {})


def _repository_root() -> pathlib.Path | None:
    """The nearest directory at or above the measured project holding ``.git``."""
    for directory in (REPO_ROOT, *REPO_ROOT.parents):
        if (directory / ".git").exists():
            return directory
    return None


def _text(path: pathlib.Path) -> str | None:
    """The file's text with the white space around it gone; None if no file."""
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace").strip()


def _one_file(instructions: pathlib.Path, entry: pathlib.Path) -> bool:
    """Whether the two names reach one file: a link, either way round."""
    try:
        return instructions.samefile(entry)
    except OSError:
        return False


def _instructions_problem(instructions: str | None) -> str | None:
    """What is wrong with ``AGENTS.md``, with its fix; None if nothing is."""
    if not instructions:
        state = "missing" if instructions is None else "empty"
        return f"{INSTRUCTIONS} is {state}. Fix: write the agent instructions in it."
    lines = [line.strip() for line in instructions.splitlines() if line.strip()]
    if all(_IMPORT_ONLY.fullmatch(line) for line in lines):
        only = f"the import {lines[0]}" if len(lines) == 1 else f"{len(lines)} imports"
        return (
            f"{INSTRUCTIONS} is only {only}, so it holds no instructions: Codex "
            + "follows no import. Fix: write the agent instructions in it. If they "
            + f"were there before, restore them: {_HISTORY}"
        )
    return None


def _dangling(path: pathlib.Path) -> str | None:
    """What to do about a link whose target is not there; None if not one."""
    if not path.is_symlink() or path.exists():
        return None
    return (
        f"{path.name} is a link to {os.readlink(path)}, which is not there. "
        + f"Fix: delete the link {path.name} before writing either file, because "
        + "text written to its target would be overwritten through it. Then run "
        + "this check again."
    )


def _link_problem(instructions: pathlib.Path, entry: pathlib.Path) -> str:
    """How to part a linked pair without losing the text both names reach."""
    warning = f"Writing {IMPORT_LINE} to either name overwrites the instructions."
    fresh = f"create a new file {ENTRY} whose only line is {IMPORT_LINE}."
    if entry.is_symlink():
        found = f"{ENTRY} is a link to {INSTRUCTIONS}"
        fix = f"delete the link {ENTRY}, then {fresh}"
    elif instructions.is_symlink():
        found = f"{INSTRUCTIONS} is a link to {ENTRY}"
        fix = (
            f"delete the link {INSTRUCTIONS}, rename {ENTRY} to {INSTRUCTIONS} so "
            + f"the instructions keep their text, then {fresh}"
        )
    else:
        found = f"{ENTRY} and {INSTRUCTIONS} are one file under two names"
        fix = f"delete {ENTRY} ({INSTRUCTIONS} keeps the text), then {fresh}"
    return f"{found}. {warning} Fix: {fix}"


def _entry_problem(entry: str | None) -> str | None:
    """What is wrong with a ``CLAUDE.md`` of its own, with its fix."""
    if not entry:
        state = "missing" if entry is None else "empty"
        return f"{ENTRY} is {state}. Fix: make {IMPORT_LINE} its only line."
    if entry == IMPORT_LINE:
        return None
    lines = [line for line in entry.splitlines() if line.strip()]
    if len(lines) == 1 and len(entry) <= _QUOTABLE:
        found = f'reads "{entry}"'
    else:
        found = f"has {len(lines)} line{'s' if len(lines) > 1 else ''} of text"
    return (
        f"{ENTRY} {found}. Fix: move what {INSTRUCTIONS} does not already say "
        + f"into {INSTRUCTIONS}, then make {IMPORT_LINE} its only line."
    )


def _problems(root: pathlib.Path) -> list[str]:
    """What is wrong with the two files at ``root``, each with its fix."""
    instructions, entry = root / INSTRUCTIONS, root / ENTRY
    dangling = [problem for problem in map(_dangling, (instructions, entry)) if problem]
    if dangling:
        return dangling  # no advice to write a file until the link is gone
    linked = _one_file(instructions, entry)
    found = [
        _instructions_problem(_text(instructions)),
        _link_problem(instructions, entry) if linked else _entry_problem(_text(entry)),
    ]
    return [problem for problem in found if problem]


def test_conventions_settings_are_known() -> None:
    """A misspelt switch would leave the check on with nothing to say why."""
    conventions = _conventions()
    assert isinstance(conventions, dict), "[conventions] must be a table"
    unknown = sorted(set(conventions) - {SETTING})
    assert not unknown, (
        f"Unknown [conventions] settings in docs/architecture.toml: {unknown}. "
        + f"The one setting is {SETTING} (true or false)."
    )
    value = conventions.get(SETTING, True)
    assert isinstance(value, bool), f"[conventions] {SETTING} must be true or false, not {value!r}."


def test_claude_md_is_the_one_line_import_of_agents_md() -> None:
    conventions = _conventions()
    if isinstance(conventions, dict) and conventions.get(SETTING) is False:
        pytest.skip(f"[conventions] {SETTING} = false in docs/architecture.toml")
    root = _repository_root()
    if root is None:
        pytest.skip(f"no .git at or above {REPO_ROOT}: not a repository checkout")
    problems = _problems(root)
    assert not problems, (
        f"Agent instructions at the repository root ({root}):\n"
        + "\n".join(f"  - {problem}" for problem in problems)
        + f"\n{INSTRUCTIONS} holds the instructions and {ENTRY} is the one line "
        + f"{IMPORT_LINE}, so Codex and Claude Code read the same text."
    )
