import os
import re
from pathlib import Path
from unittest import mock

from support import ROOT, IsolatedTestCase

from agent_keys import __version__, skill

NAME = "use-agent-keys"


class BundledSkillTest(IsolatedTestCase):
    def test_bundled_skills(self):
        self.assertEqual(skill.names(), ["run-as", "use-agent-keys"])

    def test_frontmatter_follows_the_agent_skills_format(self):
        for name in skill.names():
            with self.subTest(name=name):
                text = skill.bundled(name).decode()
                front = text.split("\n---\n", 1)[0]
                self.assertTrue(front.startswith("---\n"))
                self.assertIn(f"\nname: {name}\n", front)
                self.assertIn("\ndescription: >-\n", front)
                description = re.search(r"description: >-\n((?:  .*\n)+)", front + "\n").group(1)
                self.assertLessEqual(len(" ".join(line.strip() for line in description.splitlines())), 1024)
                keys = {line.split(":")[0] for line in front.splitlines()[1:] if line and not line.startswith(" ")}
                allowed = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
                self.assertLessEqual(keys, allowed)
                self.assertNotIn("vanguard", front)
                self.assertLess(len(text.splitlines()), 500)

    def test_packaged(self):
        self.assertIn('"skills/*/SKILL.md"', (ROOT / "pyproject.toml").read_text())
        self.assertTrue(__version__)


class InstallTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.home.mkdir()
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_user_install_status_and_force(self):
        code, out, err = self.cli("skill", "install", "--user")
        self.assertEqual(code, 0, err)
        for name in skill.names():
            for directory in (".agents", ".claude"):
                installed = self.home / directory / "skills" / name / "SKILL.md"
                self.assertEqual(installed.read_bytes(), skill.bundled(name))
        self.assertEqual(self.cli("skill", "status", "--user")[0], 0)

        stale = self.home / ".claude" / "skills" / NAME / "SKILL.md"
        stale.write_text("old version\n")
        code, out, _ = self.cli("skill", "status", "--user")
        self.assertEqual(code, 1)
        self.assertIn("differs", out)
        code, _, err = self.cli("skill", "install", "--user")
        self.assertNotEqual(code, 0)
        self.assertIn("--force", err)
        self.assertEqual(stale.read_text(), "old version\n")
        code, out, _ = self.cli("skill", "install", "--user", "--force")
        self.assertEqual(code, 0)
        self.assertIn("updated", out)
        self.assertEqual(stale.read_bytes(), skill.bundled(NAME))

    def test_select_one_skill(self):
        code, _, err = self.cli("skill", "install", "--user", "--skill", "run-as")
        self.assertEqual(code, 0, err)
        self.assertTrue((self.home / ".agents/skills/run-as/SKILL.md").exists())
        self.assertFalse((self.home / ".agents/skills" / NAME).exists())
        self.assertEqual(self.cli("skill", "install", "--user", "--skill", "nope")[0], 2)

    def test_project_agents_layout(self):
        project = self.tmp / "project"
        project.mkdir()
        code, out, err = self.cli("skill", "install", "--project", str(project))
        self.assertEqual(code, 0, err)
        canonical = project / ".agents" / "skills" / NAME / "SKILL.md"
        adapter = project / ".claude" / "skills" / NAME / "SKILL.md"
        self.assertEqual(canonical.read_bytes(), skill.bundled(NAME))
        text = adapter.read_text()
        self.assertTrue(text.startswith(skill.bundled(NAME).decode().split("\n---\n", 1)[0]))
        link = re.search(r"\]\(([^)]+)\)", text).group(1)
        self.assertEqual((adapter.parent / link).resolve(), canonical.resolve())
        self.assertIn(f"[`.agents/skills/{NAME}/SKILL.md`]", text)
        self.assertTrue((project / ".claude/skills/run-as/SKILL.md").exists())
        code, out, _ = self.cli("skill", "install", "--project", str(project))
        self.assertIn("already current", out)

    def test_project_skills_layout_and_symlinked_adapters(self):
        project = self.tmp / "generated"
        (project / "skills").mkdir(parents=True)
        (project / ".agents" / "skills").mkdir(parents=True)
        os.symlink(f"../../skills/{NAME}", project / ".agents" / "skills" / NAME)
        code, _, err = self.cli("skill", "install", "--project", str(project))
        self.assertEqual(code, 2)
        self.assertIn("--layout skills", err)
        code, out, err = self.cli("skill", "install", "--project", str(project), "--layout", "skills")
        self.assertEqual(code, 0, err)
        self.assertEqual((project / "skills" / NAME / "SKILL.md").read_bytes(), skill.bundled(NAME))
        self.assertIn("adapters", out)

    def test_errors(self):
        self.assertEqual(self.cli("skill", "install", "--project", str(self.tmp / "missing"))[0], 2)
        code, out, _ = self.cli("skill", "path")
        self.assertEqual([Path(line) for line in out.split()], [skill.BUNDLED_ROOT / n for n in skill.names()])
