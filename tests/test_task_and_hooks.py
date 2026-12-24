import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TaskHookTests(unittest.TestCase):
    def test_task_scoped_precompact_checkpoint(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".git").mkdir()
            (repo / "scripts/leanloop").mkdir(parents=True)
            for name in ("task.py", "leanloop_common.py"):
                shutil.copy2(ROOT / "scripts/leanloop" / name, repo / "scripts/leanloop" / name)
            hooks = repo / ".claude/hooks"
            shutil.copytree(ROOT / ".claude/hooks", hooks)
            cp = subprocess.run([sys.executable, "scripts/leanloop/task.py", "start", "feature-x"], cwd=repo, text=True, capture_output=True)
            self.assertEqual(cp.returncode, 0)
            payload = json.dumps({"cwd": str(repo), "trigger": "auto"})
            hook = subprocess.run([sys.executable, ".claude/hooks/precompact_checkpoint.py"], cwd=repo, input=payload, text=True, capture_output=True)
            self.assertEqual(hook.returncode, 0)
            checkpoint = repo / "state/tasks/feature-x/CHECKPOINT.md"
            self.assertTrue(checkpoint.exists())
            self.assertIn("feature-x", checkpoint.read_text())


GUIDANCE_PREFIX = "KEEP: architectural decisions"


def make_installed_project(base: Path, name: str = "proj with spaces") -> Path:
    """Build a project with the installed kit hook layout and a Git marker."""
    project = base / name
    (project / ".git").mkdir(parents=True)
    shutil.copytree(ROOT / ".claude/hooks", project / ".leanloop/kit/.claude/hooks")
    return project


def run_hook(project_hooks: Path, name: str, payload: str, cwd: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "LEANLOOP_TASK"}
    return subprocess.run(
        [sys.executable, str(project_hooks / name)],
        cwd=cwd, input=payload, text=True, capture_output=True, env=env,
    )


class StatusLineTests(unittest.TestCase):
    def test_nested_cwd_reads_the_checkout_task(self):
        with tempfile.TemporaryDirectory() as td:
            project = make_installed_project(Path(td))
            nested = project / "state/reports"
            nested.mkdir(parents=True)
            (project / "state/CURRENT_TASK").write_text("review-ci", encoding="utf-8")
            result = run_hook(project / ".leanloop/kit/.claude/hooks", "statusline.py",
                              json.dumps({"cwd": str(nested)}), nested)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("task review-ci", result.stdout)


class PreCompactOutputTests(unittest.TestCase):
    def test_plain_stdout_from_nested_cwd_in_path_with_spaces(self):
        with tempfile.TemporaryDirectory() as td:
            project = make_installed_project(Path(td))
            hooks = project / ".leanloop/kit/.claude/hooks"
            nested = project / "state/reports"
            nested.mkdir(parents=True)
            hook = run_hook(hooks, "precompact_checkpoint.py", json.dumps({"cwd": str(nested), "trigger": "manual"}), nested)
            self.assertEqual(hook.returncode, 0)
            self.assertEqual(hook.stderr, "")
            self.assertTrue(hook.stdout.startswith(GUIDANCE_PREFIX), hook.stdout)
            self.assertTrue(hook.stdout.rstrip().endswith("Durable checkpoint: state/CHECKPOINT.md."), hook.stdout)
            with self.assertRaises(json.JSONDecodeError):
                json.loads(hook.stdout)
            self.assertTrue((project / "state/CHECKPOINT.md").exists())
            self.assertFalse((nested / "state").exists())

    def test_malformed_input_falls_back_to_hook_checkout(self):
        for payload in ("{bad json", "[1, 2, 3]", json.dumps({"cwd": 12345}), ""):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as td:
                project = make_installed_project(Path(td))
                outside = Path(td) / "outside"
                outside.mkdir()
                hook = run_hook(project / ".leanloop/kit/.claude/hooks", "precompact_checkpoint.py", payload, outside)
                self.assertEqual(hook.returncode, 0)
                self.assertEqual(hook.stderr, "")
                self.assertTrue(hook.stdout.startswith(GUIDANCE_PREFIX))
                self.assertTrue((project / "state/CHECKPOINT.md").exists())
                self.assertEqual(list(outside.iterdir()), [])

    def test_blocked_checkpoint_write_drops_only_the_pointer(self):
        with tempfile.TemporaryDirectory() as td:
            project = make_installed_project(Path(td))
            (project / "state").write_text("not a directory\n", encoding="utf-8")
            hook = run_hook(project / ".leanloop/kit/.claude/hooks", "precompact_checkpoint.py", json.dumps({"cwd": str(project)}), project)
            self.assertEqual(hook.returncode, 0)
            self.assertEqual(hook.stderr, "")
            self.assertTrue(hook.stdout.startswith(GUIDANCE_PREFIX))
            self.assertNotIn("Durable checkpoint", hook.stdout)

    def test_existing_checkpoint_is_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            project = make_installed_project(Path(td))
            checkpoint = project / "state/CHECKPOINT.md"
            checkpoint.parent.mkdir()
            body = "# CHECKPOINT\n\n- PLAN step: real step with enough detail to keep\n"
            checkpoint.write_text(body, encoding="utf-8")
            before = checkpoint.read_bytes()
            hook = run_hook(project / ".leanloop/kit/.claude/hooks", "precompact_checkpoint.py", json.dumps({"cwd": str(project)}), project)
            self.assertEqual(hook.returncode, 0)
            self.assertEqual(checkpoint.read_bytes(), before)

    def test_nested_foreign_git_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            project = make_installed_project(Path(td))
            inner = project / "vendor/lib"
            (inner / ".git").mkdir(parents=True)
            hook = run_hook(project / ".leanloop/kit/.claude/hooks", "precompact_checkpoint.py", json.dumps({"cwd": str(inner)}), inner)
            self.assertEqual(hook.returncode, 0)
            self.assertTrue((project / "state/CHECKPOINT.md").exists())
            self.assertFalse((inner / "state").exists())

    def test_linked_worktree_resolves_to_its_own_root(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            main = base / "main checkout"
            main.mkdir()
            git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
            subprocess.run(["git", "init", "-q"], cwd=main, check=True)
            shutil.copytree(ROOT / ".claude/hooks", main / ".leanloop/kit/.claude/hooks")
            (main / "src/deep").mkdir(parents=True)
            (main / "src/deep/keep.txt").write_text("x\n", encoding="utf-8")
            subprocess.run([*git, "add", "-A"], cwd=main, check=True)
            subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=main, check=True)
            tree = base / "linked tree"
            subprocess.run([*git, "worktree", "add", "-q", "--detach", str(tree)], cwd=main, check=True)
            self.assertTrue((tree / ".git").is_file())
            nested = tree / "src/deep"
            hook = run_hook(main / ".leanloop/kit/.claude/hooks", "precompact_checkpoint.py", json.dumps({"cwd": str(nested)}), nested)
            self.assertEqual(hook.returncode, 0, hook.stderr)
            self.assertTrue((tree / "state/CHECKPOINT.md").exists())
            self.assertFalse((main / "state").exists())
            self.assertFalse((nested / "state").exists())

    def test_session_start_uses_project_root_from_nested_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            project = make_installed_project(Path(td))
            (project / "PLAN.md").write_text("# Plan\n", encoding="utf-8")
            nested = project / "docs/sub"
            nested.mkdir(parents=True)
            hook = run_hook(project / ".leanloop/kit/.claude/hooks", "session_start.py", json.dumps({"cwd": str(nested)}), nested)
            self.assertEqual(hook.returncode, 0)
            context = json.loads(hook.stdout)["hookSpecificOutput"]
            self.assertEqual(context["hookEventName"], "SessionStart")
            self.assertIn("PLAN.md", context["additionalContext"])


if __name__ == "__main__":
    unittest.main()
