"""Install the bundled agent skill, use-agent-keys, into a project or into the user's skill directories.

The skill ships with the package so it always matches the installed CLI. Installation copies files (no symlinks),
so re-run it after upgrading agent-keys; `status` tells whether an installed copy is current.

Where the tools look (user level): Cursor and Codex read ~/.agents/skills, Claude Code reads ~/.claude/skills.
Project layout "agents" puts the skill in .agents/skills (Cursor, Codex, Gemini CLI, Antigravity) plus a Claude Code
adapter in .claude/skills; layout "skills" writes only skills/<name>/ for projects that generate adapters themselves.
"""

from dataclasses import dataclass
from pathlib import Path

from .errors import AgentKeysError, UsageError

SKILL_NAME = "use-agent-keys"
BUNDLED = Path(__file__).parent / "skills" / SKILL_NAME
LAYOUTS = ("agents", "skills")


@dataclass
class Target:
    path: Path
    content: bytes
    label: str


def bundled() -> bytes:
    return (BUNDLED / "SKILL.md").read_bytes()


def _frontmatter(text: str) -> str:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise AgentKeysError("the bundled skill has no frontmatter")
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "".join(lines[: index + 1])
    raise AgentKeysError("the bundled skill's frontmatter is not closed")


def claude_adapter(canonical_link: str) -> bytes:
    """A Claude Code wrapper: the same frontmatter, and a body that points at the canonical copy."""
    shown = canonical_link
    while shown.startswith("../"):
        shown = shown[3:]
    body = (
        f"\n# {SKILL_NAME}\n\n"
        f"Claude Code adapter for [`{shown}`]({canonical_link}).\n"
        "Read that file and follow it; this adapter carries discovery metadata only.\n"
    )
    return (_frontmatter(bundled().decode()) + body).encode()


def targets(user: bool, project: str | None, layout: str = "agents") -> list[Target]:
    skill = bundled()
    if user:
        home = Path.home()
        return [
            Target(home / ".agents" / "skills" / SKILL_NAME / "SKILL.md", skill, "Cursor and Codex"),
            Target(home / ".claude" / "skills" / SKILL_NAME / "SKILL.md", skill, "Claude Code"),
        ]
    if not project:
        raise UsageError("choose --user or --project DIR")
    root = Path(project).expanduser()
    if not root.is_dir():
        raise UsageError(f"{root} is not a directory")
    if layout not in LAYOUTS:
        raise UsageError(f"layout must be one of {', '.join(LAYOUTS)}")
    if layout == "skills":
        return [Target(root / "skills" / SKILL_NAME / "SKILL.md", skill, "canonical copy; generate adapters")]
    agents_dir = root / ".agents" / "skills" / SKILL_NAME
    if agents_dir.is_symlink():
        raise UsageError(f"{agents_dir} is a symlink (adapters generated from skills/); use --layout skills")
    return [
        Target(agents_dir / "SKILL.md", skill, "Cursor, Codex, Gemini CLI, Antigravity"),
        Target(
            root / ".claude" / "skills" / SKILL_NAME / "SKILL.md",
            claude_adapter(f"../../../.agents/skills/{SKILL_NAME}/SKILL.md"),
            "Claude Code adapter",
        ),
    ]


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
