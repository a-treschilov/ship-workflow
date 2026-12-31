"""Installer contract on a temporary project; no network or model gateway."""

import json
import os
import shlex
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve()
INSTALLED = HERE.parents[4].name == ".agents"
PACKAGE = HERE.parents[4]
INSTALLER = PACKAGE / "install/install.sh"


@unittest.skipIf(INSTALLED, "package installation test only")
class InstallerTests(unittest.TestCase):
    def setUp(self):
        scratch = os.environ.get("SHIP_TEST_TMPDIR")
        if not scratch:
            self.fail("Set SHIP_TEST_TMPDIR to the session scratchpad")
        self.temp = tempfile.TemporaryDirectory(dir=scratch, prefix="installer-")
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name) / "project with spaces"
        (self.project / ".agents").mkdir(parents=True)

    def install(self, ref="HEAD", host="both", models=None):
        env = os.environ.copy()
        env["SHIP_SRC"] = str(PACKAGE)
        command = [str(INSTALLER), ref, "--dev", "--host", host, "--sync"]
        if models:
            command.extend(["--models", models])
        return subprocess.run(
            command,
            cwd=self.project,
            env=env,
            capture_output=True,
            text=True,
        )

    def test_installed_skills_default_to_autonomous_and_keep_history_reference(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        for name in ("ship", "fix"):
            skill = self.project / ".agents/skills" / name
            entry = (skill / "SKILL.md").read_text()
            self.assertIn(f"ship_run.py auto --workflow {name}", entry)
            self.assertIn("autonomous blocker diagnosis and recovery procedure", entry)
            self.assertTrue((skill / "references/legacy.md").is_file())
            self.assertIn("--resume-run RUN_DIR", entry)
            claude = self.project / ".claude/skills" / name
            self.assertEqual(entry, (claude / "SKILL.md").read_text())
            self.assertTrue((claude / "references/legacy.md").is_file())
        workflow = self.project / ".agents/workflows/ship-fix"
        self.assertTrue((workflow / "lib/preflight_recovery.py").is_file())
        help_result = subprocess.run(["python3", "-I", "-B", str(workflow / "scripts/ship_run.py"),
                                      "recover-preflight", "--help"], cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, help_result.returncode, help_result.stderr)
        self.assertIn("--reason", help_result.stdout)

    def test_first_review_rubric_and_project_override(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        launcher = self.project / "ship-view"
        self.assertTrue(os.access(launcher, os.X_OK))
        helper = self.project / ".agents/workflows/ship-fix/scripts/ship_state.py"
        def rubric(repo):
            result = subprocess.run(["python3", "-I", "-B", str(helper), "review-rubric", "--repo-path", str(repo)],
                                    cwd=self.project, capture_output=True, text=True, check=True)
            return json.loads(result.stdout)
        default = rubric(self.project)
        self.assertEqual("default", default["source"])
        self.assertEqual(["logic", "security", "coverage"], default["ids"])
        target = Path(self.temp.name) / "separate repo"
        project_rubric = target / ".agents/skills/review/SKILL.md"
        project_rubric.parent.mkdir(parents=True)
        project_rubric.write_text("# Project review\n\n## custom\nCheck the project invariant.\n")
        before = project_rubric.read_bytes()
        selected = rubric(target)
        self.assertEqual("project", selected["source"])
        self.assertEqual(before.decode(), selected["content"])
        own_rubric = self.project / ".agents/skills/review/SKILL.md"
        own_rubric.parent.mkdir(parents=True)
        own_rubric.write_bytes(before)
        self.assertEqual(0, self.install().returncode)
        self.assertEqual(before, own_rubric.read_bytes())
        self.assertEqual("project", rubric(self.project)["source"])

    def test_unreadable_project_rubric_does_not_fall_back(self):
        self.assertEqual(0, self.install().returncode)
        rubric = self.project / ".agents/skills/review/SKILL.md"
        rubric.parent.mkdir(parents=True)
        rubric.symlink_to("missing-user-rubric")
        helper = self.project / ".agents/workflows/ship-fix/scripts/ship_state.py"
        result = subprocess.run(["python3", "-I", "-B", str(helper), "review-rubric",
                                 "--repo-path", str(self.project)], cwd=self.project,
                                capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Blocked:", result.stderr)
        self.assertTrue(rubric.is_symlink())

    def test_view_launcher_install_upgrade_and_uninstall(self):
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        launcher = self.project / 'ship-view'
        self.assertTrue(os.access(launcher, os.X_OK))
        result = subprocess.run([str(launcher), '--help'], cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(0, self.install().returncode)
        result = subprocess.run(['python3', '-I', '-B', str(PACKAGE / 'install/uninstall.py'), str(self.project)], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertFalse(launcher.exists())

    def test_helpers_load_internal_modules_through_host_script_links(self):
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        for host in ('.claude', '.codex'):
            for helper in ('ship_state.py', 'ship_artifacts.py'):
                result = subprocess.run(['python3', '-I', '-B', f'{host}/scripts/{helper}', '--help'],
                                        cwd=self.project, capture_output=True, text=True)
                self.assertEqual(0, result.returncode, result.stderr)

    def test_installed_analyzer_and_view_load_internal_modules(self):
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        analyzer = self.project / '.agents/skills/ship-analyze/analyze.py'
        viewer = self.project / '.agents/workflows/ship-fix/scripts/ship_view.py'
        for script in (analyzer, viewer):
            result = subprocess.run(['python3', '-I', '-B', str(script), '--help'], cwd=self.project,
                                    capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
        runner = self.project / '.agents/workflows/ship-fix/scripts/ship_run.py'
        contract = self.project / 'unstarted' / 'contract.json'
        result = subprocess.run(['python3', '-I', '-B', str(runner), 'status', '--contract', str(contract)],
                                cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        status = json.loads(result.stdout)
        self.assertEqual('uncertain', status['status'], result.stdout)
        self.assertTrue(status['reconciliation_required'])
        self.assertIn('contract.json', status['reason'])
        self.assertEqual('inspect-evidence', status['diagnosis']['next_action'])

    def test_installed_helpers_execute_from_canonical_and_host_paths(self):
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        paths = ('.agents/workflows/ship-fix/scripts/ship_state.py',
                 '.claude/scripts/ship_state.py', '.codex/scripts/ship_state.py')
        for index, helper in enumerate(paths):
            run = self.project / 'plans' / '.fix-runs' / f'installed-{index}'
            command = ['python3', '-I', '-B', helper, 'init-run', '--run-dir', str(run),
                       '--workflow', 'fix', '--repo', 'repo', '--description', 'Installed helper test']
            result = subprocess.run(command, cwd=self.project, capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual(f'installed-{index}', json.loads((run / 'run.json').read_text())['run_id'])
            contract = run / 'contract.json'
            contract.write_text('{}')
            command = ['python3', '-I', '-B', helper, 'digest', '--contract', str(contract), '--repo', 'repo']
            result = subprocess.run(command, cwd=self.project, capture_output=True, text=True)
            self.assertEqual(1, result.returncode, result.stderr)
            self.assertEqual('failed', json.loads(result.stdout)['status'])

    def test_view_launcher_conflict_is_preserved(self):
        launcher = self.project / 'ship-view'
        launcher.write_text('user file')
        result = self.install()
        self.assertNotEqual(0, result.returncode)
        self.assertEqual('user file', launcher.read_text())

    def test_old_snapshot_launcher_cleanup_and_failed_switch_rollback(self):
        config = (PACKAGE / 'install/templates/agent-models.yaml').read_bytes()
        (self.project / '.agents/agent-models.yaml').write_bytes(config)
        self.assertEqual(0, self.install(host='claude').returncode)
        launcher = self.project / 'ship-view'
        original = launcher.read_bytes()
        old_source = Path(self.temp.name) / 'old-source'
        shutil.copytree(PACKAGE, old_source, ignore=shutil.ignore_patterns('.git', '.agents', '.claude', '__pycache__'))
        shutil.rmtree(old_source / 'workflows/ship-fix/view')
        subprocess.run(['git', 'init', '-q', str(old_source)], check=True)
        subprocess.run(['git', '-C', str(old_source), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(old_source), '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
                        'commit', '-qm', 'Fixture'], check=True)
        env = {**os.environ, 'SHIP_SRC': str(old_source)}
        (self.project / '.agents/agent-models.yaml').write_text('invalid configuration\n')
        failure = subprocess.run([str(INSTALLER), 'HEAD', '--dev', '--host', 'codex'], cwd=self.project,
                                 env=env, capture_output=True, text=True)
        self.assertNotEqual(0, failure.returncode)
        self.assertEqual(original, launcher.read_bytes())

        (self.project / '.agents/agent-models.yaml').write_bytes(config)
        self.assertEqual(0, self.install(host='claude').returncode)
        result = subprocess.run([str(INSTALLER), 'HEAD', '--dev', '--host', 'codex'], cwd=self.project,
                                env=env, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertFalse(launcher.exists())
        marker = json.loads((self.project / '.agents/.ship-version').read_text())
        self.assertNotIn('ship-view', marker.get('managed_files', {}))

        self.assertEqual(0, self.install(host='claude').returncode)
        result = subprocess.run([str(INSTALLER), 'HEAD', '--dev', '--host', 'claude'], cwd=self.project,
                                env=env, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertFalse(launcher.exists())
        marker = json.loads((self.project / '.agents/.ship-version').read_text())
        self.assertNotIn('ship-view', marker.get('managed_files', {}))

    def test_installs_portable_roles_and_resolvable_links(self):
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        for path in ('.agents/workflows/ship-fix/AGENTS.md',
                     '.agents/workflows/ship-fix/scripts/tests/AGENTS.md',
                     '.agents/skills/ship-analyze/AGENTS.md'):
            self.assertFalse((self.project / path).exists())
        self.assertEqual(
            ["implementer.md", "plan-checker.md", "reviewer.md", "slicer.md"],
            sorted(path.name for path in (self.project / ".agents/roles").glob("*.md")),
        )
        protocol = self.project / ".claude/references/ship-protocol.md"
        self.assertTrue(protocol.is_symlink())
        self.assertEqual(
            (self.project / ".agents/workflows/ship-fix/PROTOCOL.md").resolve(),
            protocol.resolve(),
        )
        self.assertTrue((self.project / ".claude/agents/implementer.md").is_file())
        self.assertTrue((self.project / ".codex/agents/implementer.toml").is_file())
        version = json.loads((self.project / ".agents/.ship-version").read_text())
        self.assertEqual("HEAD", version["ref"])
        self.assertNotEqual("unknown", version["commit"])
        settings = json.loads((self.project / ".claude/settings.json").read_text())
        command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        env = os.environ.copy()
        env["CLAUDE_PROJECT_DIR"] = str(self.project)
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(self.project.resolve()),
                   "tool_input": {"command": "python3 -I -B .agents/workflows/ship-fix/scripts/agent_models.py check"}}
        hook = subprocess.run(["bash", "-c", command], cwd=self.project, env=env,
                              input=json.dumps(payload), capture_output=True, text=True)
        self.assertEqual(0, hook.returncode, hook.stderr)
        self.assertEqual("allow", json.loads(hook.stdout)["hookSpecificOutput"]["permissionDecision"])

    def test_upgrade_preserves_project_configuration(self):
        config = self.project / ".agents/agent-models.yaml"
        config.write_text("custom: project configuration\n")
        result = self.install()
        self.assertNotEqual(0, result.returncode)
        self.assertEqual("custom: project configuration\n", config.read_text())

    def test_failed_upgrade_restores_existing_installation(self):
        self.assertEqual(0, self.install().returncode)
        helper = self.project / ".agents/workflows/ship-fix/PROTOCOL.md"
        marker = self.project / ".agents/.ship-version"
        original_helper, original_marker = helper.read_bytes(), marker.read_bytes()
        config = self.project / ".agents/agent-models.yaml"
        config.write_text("invalid: project configuration\n")
        result = self.install()
        self.assertNotEqual(0, result.returncode)
        self.assertEqual(original_helper, helper.read_bytes())
        self.assertEqual(original_marker, marker.read_bytes())
        self.assertEqual("invalid: project configuration\n", config.read_text())

    def test_failed_restore_continues_and_retains_backup(self):
        self.assertEqual(0, self.install().returncode)
        marker = self.project / ".agents/.ship-version"
        original_marker = marker.read_bytes()
        (self.project / ".agents/agent-models.yaml").write_text("invalid: project configuration\n")
        bin_dir = Path(self.temp.name) / "bin"
        bin_dir.mkdir()
        cp = bin_dir / "cp"
        real_cp = shutil.which("cp")
        cp.write_text("#!/bin/sh\ncase \"$*\" in\n"
                      "  *'/files/.agents/workflows/ship-fix '*) exit 7 ;;\n"
                      "esac\nexec " + shlex.quote(real_cp) + " \"$@\"\n")
        cp.chmod(0o755)
        env = os.environ.copy()
        env["SHIP_SRC"] = str(PACKAGE)
        env["PATH"] = str(bin_dir) + os.pathsep + env["PATH"]
        result = subprocess.run([str(INSTALLER), "HEAD", "--dev", "--host", "both"], cwd=self.project,
                                env=env, capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Failed to restore managed path", result.stderr)
        backup = result.stderr.split("backup retained at ")[-1].splitlines()[0].rstrip('.')
        self.assertTrue((Path(backup) / ".agents/workflows/ship-fix/PROTOCOL.md").is_file())
        self.assertEqual(original_marker, marker.read_bytes())
        shutil.rmtree(Path(backup).parent)

    def test_existing_settings_are_merged_idempotently(self):
        path = self.project / ".claude/settings.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"permissions": {"deny": ["Bash(rm *)"]}, "env": {"CUSTOM": "yes"}}))
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        first = json.loads(path.read_text())
        self.assertEqual(["Bash(rm *)"], first["permissions"]["deny"])
        self.assertEqual("yes", first["env"]["CUSTOM"])
        self.assertNotIn("WorktreeCreate", first["hooks"])
        self.assertIn("PreToolUse", first["hooks"])
        self.assertTrue(any("claude_usage.py" in hook.get("command", "")
                            for group in first["hooks"]["PreToolUse"] for hook in group["hooks"]))
        codex = json.loads((self.project / ".codex/hooks.json").read_text())
        self.assertTrue(any("codex_usage.py" in hook.get("command", "")
                            for group in codex["hooks"]["PreToolUse"] for hook in group["hooks"]))
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(first, json.loads(path.read_text()))

    def test_codex_only_install_uses_inherited_model(self):
        result = self.install(host="codex")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue((self.project / ".codex/agents/implementer.toml").is_file())
        self.assertFalse((self.project / ".claude/agents/implementer.md").exists())
        version = json.loads((self.project / ".agents/.ship-version").read_text())
        self.assertEqual("codex", version["host"])
        check = subprocess.run(["python3", "-I", "-B", ".agents/workflows/ship-fix/scripts/agent_models.py", "check"],
                               cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, check.returncode, check.stderr)

    def test_install_in_git_project(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        result = self.install(host="claude")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue((self.project / ".claude/agents/implementer.md").is_file())
        self.assertFalse((self.project / ".codex/agents/implementer.toml").exists())

    def test_upgrade_can_change_host_and_preserve_model_config(self):
        result = self.install(host="both")
        self.assertEqual(0, result.returncode, result.stderr)
        config = self.project / ".agents/agent-models.yaml"
        original = config.read_bytes()
        result = self.install(host="codex", models="ocx")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(original, config.read_bytes())
        self.assertFalse((self.project / ".claude/agents/implementer.md").exists())
        self.assertTrue((self.project / ".codex/agents/implementer.toml").is_file())
        self.assertEqual("codex", json.loads((self.project / ".agents/.ship-version").read_text())["host"])
        result = subprocess.run(["python3", "-I", "-B", str(PACKAGE / "install/uninstall.py"), str(self.project)],
                                cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_ocx_opt_in_and_legacy_role_names(self):
        result = self.install(host="both", models="ocx")
        self.assertEqual(0, result.returncode, result.stderr)
        config = self.project / ".agents/agent-models.yaml"
        self.assertIn('implementer: "gpt-6-luna"', config.read_text())
        for role in ("reviewer", "plan-checker", "slicer"):
            self.assertIn(f'{role}: "gpt-6.2-sol"', config.read_text())
            self.assertIn('model = "gpt-6.2-sol"', (self.project / f".codex/agents/{role}.toml").read_text())
            self.assertIn('model: ocx-claude-native--gpt-6.2-sol[1m]', (self.project / f".claude/agents/{role}.md").read_text())
        assignments, remaining = config.read_text().split("ocx_models:\n", 1)
        for role in ("implementer", "reviewer", "plan-checker", "slicer"):
            assignments = assignments.replace(f"  {role}:", f"  prior-{role}:")
        legacy = assignments + "ocx_models:\n" + remaining
        config.write_text(legacy)
        result = self.install(host="both")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(legacy, config.read_text())
        self.assertIn('model = "gpt-6-luna"', (self.project / ".codex/agents/implementer.toml").read_text())

    def test_existing_worktree_hooks_are_preserved(self):
        path = self.project / ".claude/settings.json"
        path.parent.mkdir()
        custom = {"hooks": [{"type": "command", "command": "custom"}]}
        path.write_text(json.dumps({"hooks": {"WorktreeCreate": [custom]}}))
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual([custom], json.loads(path.read_text())["hooks"]["WorktreeCreate"])

    def test_upgrade_removes_owned_worktree_commands_preserving_neighbors(self):
        self.assertEqual(0, self.install().returncode)
        path = self.project / ".claude/settings.json"
        marker = self.project / ".agents/.ship-version"
        settings = json.loads(path.read_text())
        version = json.loads(marker.read_text())
        managed = version["managed_settings"][".claude/settings.json"]["hooks"]
        for event, name in (("WorktreeCreate", "worktree-create.sh"), ("WorktreeRemove", "worktree-remove.sh")):
            hook = {"type": "command", "command": "${CLAUDE_PROJECT_DIR}/.claude/hooks/" + name}
            owned = {"hooks": [hook]}
            managed[event] = [owned]
            settings["hooks"][event] = [{"hooks": [hook, {"type": "command", "command": "custom"}]}]
        path.write_text(json.dumps(settings))
        marker.write_text(json.dumps(version))
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        result_settings = json.loads(path.read_text())
        for event in ("WorktreeCreate", "WorktreeRemove"):
            self.assertEqual([{"hooks": [{"type": "command", "command": "custom"}]}], result_settings["hooks"][event])
        self.assertEqual(0, self.install().returncode)

    def test_upgrade_migrates_legacy_hooks_without_ownership_metadata(self):
        self.assertEqual(0, self.install().returncode)
        path = self.project / ".claude/settings.json"
        marker = self.project / ".agents/.ship-version"
        settings = json.loads(path.read_text())
        version = json.loads(marker.read_text())
        del version["managed_settings"]
        for event, name in (("WorktreeCreate", "worktree-create.sh"), ("WorktreeRemove", "worktree-remove.sh")):
            (self.project / ".claude/hooks" / name).write_text("legacy")
            settings["hooks"][event] = [{"hooks": [{"type": "command", "command":
                "${CLAUDE_PROJECT_DIR}/.claude/hooks/" + name}]}]
        path.write_text(json.dumps(settings))
        marker.write_text(json.dumps(version))
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        hooks = json.loads(path.read_text())["hooks"]
        self.assertNotIn("WorktreeCreate", hooks)
        self.assertNotIn("WorktreeRemove", hooks)

    def test_host_switch_removes_old_owned_worktree_hook(self):
        self.assertEqual(0, self.install(host="both").returncode)
        path = self.project / ".claude/settings.json"
        marker = self.project / ".agents/.ship-version"
        settings, version = json.loads(path.read_text()), json.loads(marker.read_text())
        hook = {"hooks": [{"type": "command", "command":
                          "${CLAUDE_PROJECT_DIR}/.claude/hooks/worktree-create.sh"}]}
        settings["hooks"]["WorktreeCreate"] = [hook, {"hooks": [{"type": "command", "command": "custom"}]}]
        version["managed_settings"][".claude/settings.json"]["hooks"]["WorktreeCreate"] = [hook]
        path.write_text(json.dumps(settings))
        marker.write_text(json.dumps(version))
        result = self.install(host="codex")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual([{"hooks": [{"type": "command", "command": "custom"}]}],
                         json.loads(path.read_text())["hooks"]["WorktreeCreate"])

    def test_uninstall_removes_owned_worktree_hook_from_mixed_group(self):
        self.assertEqual(0, self.install(host="claude").returncode)
        path = self.project / ".claude/settings.json"
        marker = self.project / ".agents/.ship-version"
        settings, version = json.loads(path.read_text()), json.loads(marker.read_text())
        hook = {"type": "command", "command": "${CLAUDE_PROJECT_DIR}/.claude/hooks/worktree-remove.sh"}
        settings["hooks"]["WorktreeRemove"] = [{"hooks": [hook, {"type": "command", "command": "custom"}]}]
        version["managed_settings"][".claude/settings.json"]["hooks"]["WorktreeRemove"] = [{"hooks": [hook]}]
        path.write_text(json.dumps(settings))
        marker.write_text(json.dumps(version))
        result = subprocess.run(["python3", "-I", "-B", str(PACKAGE / "install/uninstall.py"), str(self.project)],
                                cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual([{"hooks": [{"type": "command", "command": "custom"}]}],
                         json.loads(path.read_text())["hooks"]["WorktreeRemove"])

    def test_unmanaged_agent_collision_refused_without_overwrite(self):
        path = self.project / ".claude/agents/implementer.md"
        path.parent.mkdir(parents=True)
        path.write_text("custom agent")
        result = self.install(host="both")
        self.assertNotEqual(0, result.returncode)
        self.assertEqual("custom agent", path.read_text())
        self.assertFalse((self.project / ".agents/workflows/ship-fix").exists())
        result = self.install(host="codex")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("custom agent", path.read_text())

    def test_symlinked_settings_refused_without_external_write(self):
        external = Path(self.temp.name) / "external.json"
        external.write_text('{}')
        path = self.project / ".claude/settings.json"
        path.parent.mkdir()
        path.symlink_to(external)
        result = self.install()
        self.assertNotEqual(0, result.returncode)
        self.assertEqual('{}', external.read_text())
        self.assertFalse((self.project / ".agents/workflows/ship-fix").exists())

    def test_symlinked_agent_directory_refused(self):
        external = Path(self.temp.name) / "external-agents"
        external.mkdir()
        (external / "implementer.md").write_text("custom")
        path = self.project / ".claude/agents"
        path.parent.mkdir()
        path.symlink_to(external, target_is_directory=True)
        result = self.install(host="claude")
        self.assertNotEqual(0, result.returncode)
        self.assertEqual("custom", (external / "implementer.md").read_text())

    def test_uninstall_removes_owned_hooks_and_preserves_existing_settings(self):
        path = self.project / ".claude/settings.json"
        path.parent.mkdir()
        defaults = json.loads((PACKAGE / "install/templates/claude-settings.json").read_text())
        preserved_hook = {"hooks": [{"type": "command", "command": "${CLAUDE_PROJECT_DIR}/.claude/hooks/worktree-create.sh"}]}
        path.write_text(json.dumps({"hooks": {"WorktreeCreate": [preserved_hook]},
                                    "permissions": {"deny": ["Bash(rm *)"]}}))
        result = self.install()
        self.assertEqual(0, result.returncode, result.stderr)
        result = subprocess.run(["python3", "-I", "-B", str(PACKAGE / "install/uninstall.py"), str(self.project)],
                                cwd=self.project, capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Unowned workflow hook", result.stderr)
        self.assertTrue((self.project / ".agents/workflows/ship-fix").exists())
        existing = json.loads(path.read_text())
        del existing["hooks"]["WorktreeCreate"]
        path.write_text(json.dumps(existing))
        result = subprocess.run(["python3", "-I", "-B", str(PACKAGE / "install/uninstall.py"), str(self.project)],
                                cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        settings = json.loads(path.read_text())
        self.assertNotIn("WorktreeRemove", settings.get("hooks", {}))
        self.assertEqual(["Bash(rm *)"], settings["permissions"]["deny"])
        self.assertFalse((self.project / ".agents/workflows/ship-fix").exists())
        self.assertFalse((self.project / ".codex/hooks.json").read_text().find("codex_pre_tool_use.py") >= 0)
        self.assertFalse((self.project / ".agents/roles/implementer.md").exists())
        self.assertFalse((self.project / ".agents/platforms/codex/roles.json").exists())

    def test_rejects_unknown_ref(self):
        result = self.install("nonexistent-release-ref")
        self.assertNotEqual(0, result.returncode)
        self.assertFalse((self.project / ".agents/.ship-version").exists())

    def test_pinned_ref_uses_committed_bytes(self):
        env = os.environ.copy()
        env["SHIP_SRC"] = str(PACKAGE)
        result = subprocess.run([str(INSTALLER), "HEAD", "--host", "both"], cwd=self.project, env=env,
                                capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        expected = subprocess.run(["git", "-C", str(PACKAGE), "show", "HEAD:skills/ship/SKILL.md"],
                                  check=True, capture_output=True).stdout
        self.assertEqual(expected, (self.project / ".agents/skills/ship/SKILL.md").read_bytes())

    def test_source_instructions_excluded_from_pinned_and_remote_installs(self):
        source = Path(self.temp.name) / 'source'
        shutil.copytree(PACKAGE, source, ignore=shutil.ignore_patterns('.git', '__pycache__', '.ruff_cache'))
        subprocess.run(['git', 'init', '-q', str(source)], check=True)
        subprocess.run(['git', '-C', str(source), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(source), '-c', 'core.hooksPath=/dev/null',
                        '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '-qm', 'Fixture snapshot'], check=True)
        for kind in ('local', 'remote'):
            project = Path(self.temp.name) / kind
            (project / '.agents').mkdir(parents=True)
            env = os.environ.copy()
            env.pop('SHIP_SRC', None)
            env.pop('SHIP_REMOTE', None)
            env['SHIP_SRC' if kind == 'local' else 'SHIP_REMOTE'] = str(source)
            result = subprocess.run([str(INSTALLER), 'HEAD', '--host', 'both'], cwd=project, env=env,
                                    capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            for path in ('.agents/workflows/ship-fix/AGENTS.md',
                         '.agents/workflows/ship-fix/scripts/tests/AGENTS.md',
                         '.agents/skills/ship-analyze/AGENTS.md'):
                self.assertFalse((project / path).exists())
            self.assertTrue((project / '.agents/workflows/ship-fix/PROTOCOL.md').is_file())

    def test_remote_install_accepts_commit_ref(self):
        revision = subprocess.run(["git", "-C", str(PACKAGE), "rev-parse", "HEAD"], check=True,
                                  capture_output=True, text=True).stdout.strip()
        env = os.environ.copy()
        env.pop("SHIP_SRC", None)
        env["SHIP_REMOTE"] = str(PACKAGE)
        result = subprocess.run([str(INSTALLER), revision, "--host", "both"], cwd=self.project,
                                env=env, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        version = json.loads((self.project / ".agents/.ship-version").read_text())
        self.assertEqual(revision, version["commit"])

    def test_legacy_pinned_ref_uses_its_own_ocx_profile(self):
        if subprocess.run(["git", "-C", str(PACKAGE), "rev-parse", "--verify", "v1.1.0^{commit}"],
                          capture_output=True).returncode:
            self.skipTest("v1.1.0 is not present in this checkout")
        env = os.environ.copy()
        env["SHIP_SRC"] = str(PACKAGE)
        result = subprocess.run([str(INSTALLER), "v1.1.0", "--host", "both", "--models", "ocx"],
                                cwd=self.project, env=env, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        config = (self.project / ".agents/agent-models.yaml").read_text()
        self.assertNotIn('reviewer: "inherit"', config)
        self.assertTrue((self.project / ".codex/agents/reviewer.toml").is_file())

    def test_rejects_a_local_checkout_at_another_ref(self):
        result = self.install("HEAD~1")
        self.assertEqual(2, result.returncode)
        self.assertIn("SHIP_SRC is at", result.stderr)
        self.assertFalse((self.project / ".agents/.ship-version").exists())


if __name__ == "__main__":
    unittest.main()
