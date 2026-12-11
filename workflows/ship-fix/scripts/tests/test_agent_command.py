"""Check host role command construction against installed role files."""

import importlib.util
from pathlib import Path
import tempfile
import unittest


MODULE = Path(__file__).resolve().parents[2] / "lib" / "agent_command.py"
spec = importlib.util.spec_from_file_location("agent_command", MODULE)
agent_command = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent_command)


class AgentCommandTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        (self.root / ".codex/agents").mkdir(parents=True)
        (self.root / ".claude/agents").mkdir(parents=True)
        (self.root / ".codex/agents/reviewer.toml").write_text(
            'name = "reviewer"\nmodel = "review-model"\ndeveloper_instructions = "Review the scope"\n')
        (self.root / ".claude/agents/reviewer.md").write_text('---\nname: reviewer\n---\nReview the scope\n')

    def test_codex_uses_role_model_and_read_only_sandbox(self):
        argv = agent_command.command("codex", "codex", self.root, "reviewer")
        self.assertIn("read-only", argv)
        self.assertIn("developer_instructions=\"Review the scope\"", argv)
        self.assertIn("review-model", argv)
        self.assertEqual("-", argv[-1])

    def test_claude_uses_named_role_and_noninteractive_plan_mode(self):
        argv = agent_command.command("claude", "claude", self.root, "reviewer")
        self.assertEqual("reviewer", argv[argv.index("--agent") + 1])
        self.assertEqual("plan", argv[argv.index("--permission-mode") + 1])
        self.assertEqual("none", argv[argv.index("--permission-prompts") + 1])

    def test_resume_uses_exact_session(self):
        codex = agent_command.command("codex", "codex", self.root, "reviewer", session_id="thread-1")
        claude = agent_command.command("claude", "claude", self.root, "reviewer", session_id="session-1")
        self.assertEqual("thread-1", codex[codex.index("resume") + 1])
        self.assertEqual("session-1", claude[claude.index("--resume") + 1])

    def test_only_implementer_receives_the_assigned_writable_directory(self):
        (self.root / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        (self.root / ".claude/agents/implementer.md").write_text("Implement\n")
        repo = self.root / "assigned"
        repo.mkdir()
        for host in ("codex", "claude"):
            for session in (None, "session-1"):
                with self.subTest(host=host, session=session):
                    argv = agent_command.command(host, host, self.root, "implementer", session_id=session,
                                                 writable_paths=[str(repo)])
                    self.assertEqual(str(repo), argv[argv.index("--add-dir") + 1])
                    self.assertEqual(1, argv.count("--add-dir"))
        with self.assertRaisesRegex(ValueError, "Only an implementer"):
            agent_command.command("codex", "codex", self.root, "reviewer", writable_paths=[str(repo)])
        with self.assertRaisesRegex(ValueError, "absolute"):
            agent_command.command("codex", "codex", self.root, "implementer", writable_paths=["relative"])

    def test_implementer_can_be_dispatched_read_only(self):
        (self.root / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        (self.root / ".claude/agents/implementer.md").write_text("Implement\n")
        codex = agent_command.command("codex", "codex", self.root, "implementer", read_only=True)
        claude = agent_command.command("claude", "claude", self.root, "implementer", read_only=True)
        self.assertEqual("read-only", codex[codex.index("-s") + 1])
        self.assertEqual("plan", claude[claude.index("--permission-mode") + 1])
        with self.assertRaisesRegex(ValueError, "Read-only"):
            agent_command.command("codex", "codex", self.root, "implementer", read_only=True,
                                  writable_paths=[str(self.root)])

    def test_unknown_role_and_missing_config_are_refused(self):
        with self.assertRaisesRegex(ValueError, "Unknown"):
            agent_command.command("codex", "codex", self.root, "other")
        with self.assertRaises(FileNotFoundError):
            agent_command.command("codex", "codex", self.root, "implementer")
        with self.assertRaisesRegex(ValueError, "session ID"):
            agent_command.command("codex", "codex", self.root, "reviewer", session_id="--last")


if __name__ == "__main__":
    unittest.main()
