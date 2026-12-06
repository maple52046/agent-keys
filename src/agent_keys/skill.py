"""Install the bundled agent skills (use-agent-keys, run-as) into a project or into the user's skill directories.

The skills ship with the package so they always match the installed CLI. Installation copies files (no symlinks),
so re-run it after upgrading agent-keys; `status` tells whether an installed copy is current.

Where the tools look (user level): Cursor and Codex read ~/.agents/skills, Claude Code reads ~/.claude/skills.
Project layout "agents" puts each skill in .agents/skills (Cursor, Codex, Gemini CLI, Antigravity) plus a Claude Code
adapter in .claude/skills; layout "skills" writes only skills/<name>/ for projects that generate adapters themselves.
"""

from dataclasses import dataclass
from pathlib import Path

from .errors import AgentKeysError, UsageError

BUNDLED_ROOT = Path(__file__).parent / "skills"
LAYOUTS = ("agents", "skills")


@dataclass
class Target:
    path: Path
    content: bytes
    label: str


def names() -> list[str]:
    return sorted(p.name for p in BUNDLED_ROOT.iterdir() if (p / "SKILL.md").is_file())


def bundled(name: str) -> bytes:
    return (BUNDLED_ROOT / name / "SKILL.md").read_bytes()


def _frontmatter(text: str) -> str:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise AgentKeysError("a bundled skill has no frontmatter")
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "".join(lines[: index + 1])
    raise AgentKeysError("a bundled skill's frontmatter is not closed")


def claude_adapter(name: str, canonical_link: str) -> bytes:
    """A Claude Code wrapper: the same frontmatter, and a body that points at the canonical copy."""
    shown = canonical_link
    while shown.startswith("../"):
        shown = shown[3:]
    body = (
        f"\n# {name}\n\n"
        f"Claude Code adapter for [`{shown}`]({canonical_link}).\n"
        "Read that file and follow it; this adapter carries discovery metadata only.\n"
    )
    return (_frontmatter(bundled(name).decode()) + body).encode()


def _select(wanted: list[str] | None) -> list[str]:
    available = names()
    if not wanted:
        return available
    if unknown := sorted(set(wanted) - set(available)):
        raise UsageError(f"unknown skill {', '.join(unknown)}; bundled: {', '.join(available)}")
    return sorted(set(wanted))


def targets(user: bool, project: str | None, layout: str = "agents", wanted: list[str] | None = None) -> list[Target]:
    selected = _select(wanted)
    if user:
        home = Path.home()
        return [
            target
            for name in selected
            for target in (
                Target(home / ".agents" / "skills" / name / "SKILL.md", bundled(name), "Cursor and Codex"),
                Target(home / ".claude" / "skills" / name / "SKILL.md", bundled(name), "Claude Code"),
            )
        ]
    if not project:
        raise UsageError("choose --user or --project DIR")
    root = Path(project).expanduser()
    if not root.is_dir():
        raise UsageError(f"{root} is not a directory")
    if layout not in LAYOUTS:
        raise UsageError(f"layout must be one of {', '.join(LAYOUTS)}")
    planned = []
    for name in selected:
        if layout == "skills":
            planned.append(
                Target(root / "skills" / name / "SKILL.md", bundled(name), "canonical copy; generate adapters")
            )
            continue
        agents_dir = root / ".agents" / "skills" / name
        if agents_dir.is_symlink():
            raise UsageError(f"{agents_dir} is a symlink (adapters generated from skills/); use --layout skills")
        planned.append(Target(agents_dir / "SKILL.md", bundled(name), "Cursor, Codex, Gemini CLI, Antigravity"))
        planned.append(
            Target(
                root / ".claude" / "skills" / name / "SKILL.md",
                claude_adapter(name, f"../../../.agents/skills/{name}/SKILL.md"),
                "Claude Code adapter",
            )
        )
    return planned


def status(target: Target) -> str:
    if not target.path.exists():
        return "missing"
    return "current" if target.path.read_bytes() == target.content else "differs"


def install(planned: list[Target], force: bool) -> list[tuple[Target, str]]:
    states = [(t, status(t)) for t in planned]
    blocked = [str(t.path) for t, state in states if state == "differs"]
    if blocked and not force:
        raise AgentKeysError(
            "these copies differ from the bundled skill (older version or local edits); "
            f"rerun with --force to replace them: {', '.join(blocked)}"
        )
    results = []
    for target, state in states:
        if state == "current":
            results.append((target, "already current"))
            continue
        target.path.parent.mkdir(parents=True, exist_ok=True)
        target.path.write_bytes(target.content)
        results.append((target, "installed" if state == "missing" else "updated"))
    return results
