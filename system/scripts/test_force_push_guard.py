#!/usr/bin/env python3
"""Pins guardrail rule 2, the force-push guard, and the owner's one-time force-push grant (rt-a798f62b6aa6).

The gap: rule 2 read only --force, -f and --no-verify, so a plus-sign refspec (`git push origin +main`) force-pushed
straight through, and with no approval path an approved force push could only go out that way. Wrong impls these
catch: a +refspec, a tag, a second refspec, --mirror, --delete, :ref, --prune, an abbreviated --forc, a -fu cluster,
git -C, git.exe, or a bash -c / pwsh -Command / cmd /c wrapper passing; a plain push or a quoted mention refused; a
grant that opens a different repo, different refs, a second push, or a push after 30 minutes; a grant written from a
worker; a worker sending the grant line; and a shell write to the grant file. Runs the real hook the way the harness
does, on Bash and PowerShell.

Run: cd system/scripts && python3 -m unittest test_force_push_guard
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
HOOK = ROOT / ".claude" / "hooks" / "switchboard-guardrails.py"
sys.path.insert(0, str(ROOT / "system" / "scripts"))
import force_push_grant as fpg  # noqa: E402

COS_ENV: dict = {}   # CoS's environment: no worker markers
REMOTE = "https://github.com/example-owner/example-repo.git"   # invented
PUSH_PLUS = "git push origin +main"
STEER = ("The owner said yes to the history rewrite.\n"
         "Force-push grant: example-owner/example-repo +main: yes, force push main\nThen report.")

DESTRUCTIVE = [
    "git push origin +main",
    "git push origin +refs/heads/main:refs/heads/main",
    "git push origin main +dev",                       # one plus among several refspecs
    "git push origin +main +dev",
    "git push origin +v1.0",                           # a tag
    "git push origin +refs/tags/v1.0:refs/tags/v1.0",
    "git push origin tag v1.0 --force",
    "git push --force origin main",
    "git push origin main --force",
    "git push --forc origin main",                     # git accepts abbreviations
    "git push --force-with-lease origin main",
    "git push --force-with-lease=main:abc123 origin main",
    "git push -f origin main",
    "git push -fu origin main",
    "git push -uf origin main",
    "git push --mirror origin",
    "git push --mir origin",
    "git push --delete origin old-branch",
    "git push -d origin old-branch",
    "git push origin :old-branch",
    "git push origin :refs/tags/v0.9",
    "git push --prune origin 'refs/heads/*:refs/heads/*'",
    "git push --no-verify origin main",
    "git push --tags --force origin",
    "git -C ../example-repo push origin +main",
    "git -c core.askpass=x push origin +main",
    "git -c remote.origin.push=+refs/heads/*:refs/heads/* push",
    "git -c remote.origin.mirror=true push origin",
    "git.exe push origin +main",
    "& git push origin '+main'",
    "& 'C:/Program Files/Git/cmd/git.exe' push origin +main",
    "cd ../example-repo && git push origin +main",
    "GIT_TRACE=1 git push origin +main",
    "bash -c 'git push origin +main'",
    "bash -lc \"git push origin +main\"",
    "pwsh -NoProfile -Command \"git push origin +main\"",
    "cmd /c git push origin +main",
    "echo \"$(git push origin +main)\"",
    "git push origin main \\\n  --force",
    "git push origin main `\n  --force",
    # Code review, round 1: quoting, escapes, expansions, wrappers and config routes.
    "g''it push origin +main",
    "git p''ush origin +main",
    "\"g\"it push origin +main",
    "git push origin \\+main",
    "git push origin `+main",
    "git push origin {+main,}",
    "git push origin $'\\x2bmain'",
    "git push origin @refs",
    "git push origin $(echo +main)",
    "\"$(command -v git)\" push origin +main",
    "$GIT push origin +main",
    "env -u HOME git push origin +main",
    "nice -n 5 git push origin +main",
    "timeout -s KILL 60 git push origin +main",
    "echo +main | xargs git push origin",
    "echo 'git push origin +main' | bash",
    "bash <<< 'git push origin +main'",
    "bash <<'EOF'\ngit push origin +main\nEOF",
    "powershell 'git push origin +main'",
    "pwsh -comm 'git push origin +main'",
    "pwsh -EncodedC ZwBpAHQA",
    "cmd /c\"git push origin +main\"",
    "Start-Process git -ArgumentList 'push','origin','+main'",
    "python -c \"import subprocess; subprocess.run(['git','push','origin','+main'])\"",
    "FOO=+refs/heads/main:refs/heads/main git --config-env=remote.origin.push=FOO push origin",
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.push GIT_CONFIG_VALUE_0=+main git push origin",
    "git -c alias.yeet='push --force' yeet origin main",
    "git -c alias.yeet='!git push origin +main' yeet",
    "git -c core.hooksPath=/tmp/none push origin main",
    "git config alias.p 'push -f'",
    "git config remote.origin.push +refs/heads/main:refs/heads/main",
    "git config remote.origin.mirror true",
    "git push --repo=origin +main",
]
SAFE = [
    "git push origin main",
    "git push -u origin feature/x",
    "git push --tags origin",
    "git push --follow-tags origin main",
    "git push origin :",                               # matching refs, not forced
    "git push --no-force-with-lease origin main",
    "git push --force-if-includes origin main",        # a no-op without a lease
    "git push origin main -o ci.skip",
    "git push origin -o +x main",                      # -o takes +x as its value
    "git push --dry-run origin main",
    "git status",
    "git commit -m 'never git push origin +main'",
    "echo 'git push --force origin main'",
    "grep -n '+main' notes.md",
    # Code review, round 1: quoted backticks and heredoc bodies are data.
    "git commit -m 'Refuse `git push -f` from workers'",
    "gh pr create --body 'never run `git push --mirror origin`'",
    "git commit -m \"$(cat <<'EOF'\nRule 2: git push origin +main is now refused.\nEOF\n)\"",
    "cat > notes.md <<'EOF'\ngit push origin +main\nEOF",
    "git push origin \"$(git branch --show-current)\"",
    "git push origin $BRANCH",
    "git config --get alias.p",
    "git config user.name 'A B'",
    "env -u HOME git push origin main",
    "python3 system/scripts/owner_time.py now",
]


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


class ParserTest(unittest.TestCase):
    def test_destructive_forms_are_found(self) -> None:
        for cmd in DESTRUCTIVE:
            with self.subTest(cmd=cmd):
                self.assertTrue(fpg.detect(cmd, "."), cmd)

    def test_safe_forms_pass(self) -> None:
        for cmd in SAFE:
            with self.subTest(cmd=cmd):
                self.assertEqual(fpg.detect(cmd, "."), [], cmd)

    def test_changes_name_the_refs(self) -> None:
        cases = {
            "git push origin +main": [("update", "main")],
            "git push origin +refs/heads/main:refs/heads/release": [("update", "release")],
            "git push origin main +dev": [("update", "dev")],
            "git push --force origin main dev": [("update", "dev"), ("update", "main")],
            "git push origin +v1.0": [("update", "v1.0")],
            "git push origin tag v1.0 -f": [("update", "refs/tags/v1.0")],
            "git push origin +refs/tags/v1.0:refs/tags/v1.0": [("update", "refs/tags/v1.0")],
            "git push origin +feature:refs/tags/main": [("update", "refs/tags/main")],   # a tag, never branch main
            "git push origin :old": [("delete", "old")],
            "git push --delete origin a b": [("delete", "a"), ("delete", "b")],
        }
        for cmd, changes in cases.items():
            with self.subTest(cmd=cmd):
                (push,) = fpg.detect(cmd, ".")
                self.assertEqual([tuple(c) for c in push["changes"]], changes)
                self.assertTrue(push["grantable"], push["why_not"])

    def test_pushes_whose_refs_a_grant_cannot_name(self) -> None:
        for cmd in ("git push --mirror origin", "git push --force", "git push --force origin",
                    "git push --prune origin +main", "git push --no-verify origin +main", "git push --all -f origin",
                    "git push --tags --force origin", "git push origin +:",
                    "git -c remote.origin.push=+refs/heads/*:refs/heads/* push origin",
                    "git -c remote.origin.pushurl=https://github.com/example-owner/other-repo push origin +main",
                    "git push --repo=origin https://github.com/example-owner/other-repo +main",
                    "echo +main | xargs git push origin", "git push origin {+main,}"):
            with self.subTest(cmd=cmd):
                (push,) = fpg.detect(cmd, ".")
                self.assertFalse(push["grantable"])

    def test_the_grant_line(self) -> None:
        self.assertEqual(fpg.grant_fields(STEER),
                         ("example-owner/example-repo", [("update", "main")], "yes, force push main"))
        self.assertEqual(fpg.grant_fields("Force-push grant: o/example-repo +main, :old +refs/tags/v1: ok go")[1],
                         [("delete", "old"), ("update", "main"), ("update", "refs/tags/v1")])
        self.assertEqual(fpg.grant_fields("Force-push grant: o/example-repo +HEAD:main: yes")[1], [("update", "main")])
        for text in ("Add the force-push grant path.", "> Force-push grant: o/x +main: yes", "Force-push grant: o/x +main",
                     "Force-push grant: o/x: yes",
                     "Force-push grant: example-repo +main: yes"):   # a bare name could be anyone's repo
            with self.subTest(text=text):
                self.assertIsNone(fpg.grant_fields(text))

    def test_repo_keys(self) -> None:
        self.assertEqual(fpg.grant_repo_key("Example-Owner/Example-Repo"), "example-owner/example-repo")
        self.assertEqual(fpg.grant_repo_key("git@github.com:example-owner/example-repo.git"), "example-owner/example-repo")
        self.assertEqual(fpg.grant_repo_key("https://tok@github.com/example-owner/example-repo"), "example-owner/example-repo")
        self.assertTrue(fpg.grant_repo_key("C:\\Users\\x\\example-repo").startswith("local:"))
        self.assertEqual(fpg.redact("git push https://tok123@github.com/o/r +main"), "git push https://***@github.com/o/r +main")


class GrantTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        base = Path(self.dir.name)
        self.file = base / "grants.json"
        self.log = base / "log.jsonl"
        self.repo = base / "example-repo"
        self.other = base / "other-repo"
        for repo, url in ((self.repo, REMOTE), (self.other, "https://github.com/example-owner/other-repo.git")):
            repo.mkdir()
            git(repo, "init", "-q")
            git(repo, "remote", "add", "origin", url)
        self.cwd = os.getcwd()
        os.chdir(self.dir.name)   # CoS's folder: this file sits in a task worktree, where writers refuse
        self.saved = {k: os.environ.get(k) for k in ("SWITCHBOARD_FORCE_PUSH_GRANT_FILE", "SWITCHBOARD_FORCE_PUSH_LOG",
                                                     "SWITCHBOARD_TEST_SANDBOX")}
        os.environ.update({"SWITCHBOARD_FORCE_PUSH_GRANT_FILE": str(self.file), "SWITCHBOARD_FORCE_PUSH_LOG": str(self.log),
                           "SWITCHBOARD_TEST_SANDBOX": "1"})

    def tearDown(self) -> None:
        os.chdir(self.cwd)
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.dir.cleanup()

    def decide(self, command: str, task: str = "rt-a", tool: str = "Bash", cwd: Path | None = None) -> str | None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("SWITCHBOARD_WORKER") and k != "SWITCHBOARD_SCHEDULED_JOB"}
        env.update({"SWITCHBOARD_FORCE_PUSH_GRANT_FILE": str(self.file), "SWITCHBOARD_FORCE_PUSH_LOG": str(self.log),
                    "SWITCHBOARD_TEST_SANDBOX": "1"})
        if task:
            env["SWITCHBOARD_WORKER_TASK_ID"] = task
        raw = json.dumps({"tool_name": tool, "tool_input": {"command": command}, "cwd": str(cwd or self.repo)})
        out = subprocess.run([sys.executable, str(HOOK)], input=raw, capture_output=True, text=True, env=env,
                             cwd=str(ROOT)).stdout
        return json.loads(out)["hookSpecificOutput"].get("permissionDecision") if out.strip() else None

    def grant(self, line: str = STEER, task: str = "rt-a", now: float | None = None) -> dict:
        return fpg.grant_from_steer(task, line, by="dispatch.py steer", now=now, path=self.file, env=COS_ENV)

    def test_every_form_is_refused_on_bash_and_powershell_without_a_grant(self) -> None:
        for cmd in DESTRUCTIVE:
            if "`" in cmd and "\\" not in cmd:
                tools = ("PowerShell",)
            elif "\\\n" in cmd:
                tools = ("Bash",)
            else:
                tools = ("Bash", "PowerShell")
            for tool in tools:
                with self.subTest(cmd=cmd, tool=tool):
                    self.assertEqual(self.decide(cmd, tool=tool), "deny")

    def test_safe_pushes_pass(self) -> None:
        for cmd in SAFE:
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.decide(cmd))

    def test_the_grant_allows_exactly_that_push_once(self) -> None:
        self.grant()
        self.assertEqual(self.decide(PUSH_PLUS, task="rt-other"), "deny", "another task's grant opens nothing")
        self.assertIsNone(fpg.load(self.file)[-1]["used_at"])
        self.assertIsNone(self.decide(PUSH_PLUS))
        rows = fpg.load(self.file)
        self.assertIsNotNone(rows[-1]["used_at"])
        self.assertEqual(rows[-1]["used_command"], PUSH_PLUS)
        self.assertIsNone(self.decide(PUSH_PLUS), "the same push re-checks within 60 s (hook and bridge both check)")
        self.assertEqual(self.decide("git push origin +main +dev"), "deny", "a used grant opens nothing else")
        self.assertEqual(self.decide("git push --force origin main"), "deny", "a used grant opens nothing else")

    def test_the_grant_accepts_any_spelling_of_the_same_push(self) -> None:
        for cmd in ("git push --force origin main", "git push -f origin main",
                    "git push --force-with-lease origin main", "git push origin +refs/heads/main:refs/heads/main",
                    "& git.exe push origin '+main'"):
            with self.subTest(cmd=cmd):
                self.grant()
                self.assertIsNone(self.decide(cmd, tool="PowerShell" if cmd.startswith("&") else "Bash"))

    def test_the_grant_refuses_other_refs_repos_tasks_and_forms(self) -> None:
        self.grant()
        for cmd, cwd, task in (("git push origin +dev", None, "rt-a"),
                               ("git push origin +main +dev", None, "rt-a"),
                               ("git push origin :main", None, "rt-a"),
                               ("git push origin +main", self.other, "rt-a"),
                               ("git push origin +main", None, "rt-b"),
                               ("git push origin +main", None, ""),
                               ("git push --mirror origin", None, "rt-a"),
                               ("git push --no-verify origin +main", None, "rt-a"),
                               ("git push --force", None, "rt-a"),
                               ("git push origin +main; git push origin +dev", None, "rt-a")):
            with self.subTest(cmd=cmd, cwd=cwd, task=task):
                self.assertEqual(self.decide(cmd, task=task, cwd=cwd), "deny")
        self.assertIsNone(fpg.load(self.file)[-1]["used_at"], "refused pushes never use the grant")

    def test_a_remote_url_and_a_delete_match_too(self) -> None:
        self.grant(f"Force-push grant: {REMOTE} +main: yes")
        self.assertIsNone(self.decide(f"git push {REMOTE} +main", cwd=self.other))
        self.grant("Force-push grant: example-owner/example-repo :old-branch: delete it")
        self.assertIsNone(self.decide("git push origin --delete old-branch"))

    def test_the_grant_follows_the_destination_never_the_source(self) -> None:
        # Code review: a local-path grant matched the checkout a push came from, whatever its remote; inline config
        # re-pointed the destination; a bare name matched anyone's repo.
        self.grant(f"Force-push grant: {self.repo} +main: yes")
        self.assertEqual(self.decide("git push origin +main"), "deny")
        self.grant()
        for cmd in ("git -c remote.origin.pushurl=https://github.com/example-owner/other-repo push origin +main",
                    "git push https://github.com/someone-else/example-repo +main",
                    "git push --repo=origin https://github.com/example-owner/other-repo +main"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decide(cmd), "deny")
        self.assertIsNone(fpg.load(self.file)[-1]["used_at"])

    def test_a_branch_grant_never_covers_a_tag(self) -> None:
        self.grant()
        self.assertEqual(self.decide("git push origin +feature:refs/tags/main"), "deny")
        self.grant("Force-push grant: example-owner/example-repo +refs/tags/v1: retag v1")
        self.assertIsNone(self.decide("git push origin tag v1 --force"))

    def test_a_refusal_by_another_rule_leaves_the_grant_unused(self) -> None:
        self.grant()
        self.assertEqual(self.decide(f"{PUSH_PLUS} && git add -A"), "deny")
        self.assertIsNone(fpg.load(self.file)[-1]["used_at"])
        self.assertIsNone(self.decide(PUSH_PLUS))

    def test_check_never_uses_another_tasks_grant(self) -> None:
        self.grant(task="rt-b")
        env = {**os.environ, "SWITCHBOARD_WORKER_TASK_ID": "rt-a"}
        run = subprocess.run([sys.executable, str(ROOT / "system" / "scripts" / "force_push_grant.py"), "check",
                              "--cwd", str(self.repo), "--task-id", "rt-b"], input=PUSH_PLUS, capture_output=True,
                             text=True, env=env)
        self.assertFalse(json.loads(run.stdout)["allowed"])
        self.assertIsNone(fpg.load(self.file)[-1]["used_at"])

    def test_a_grant_expires_after_30_minutes(self) -> None:
        self.grant(now=time.time() - fpg.GRANT_SECONDS - 5)
        self.assertEqual(self.decide(PUSH_PLUS), "deny")

    def test_every_decision_is_logged_without_credentials(self) -> None:
        self.decide("git push https://tok123@github.com/example-owner/example-repo.git +main")
        self.grant()
        self.decide(PUSH_PLUS)
        rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r["decision"] for r in rows], ["deny", "allow"])
        self.assertNotIn("tok123", self.log.read_text(encoding="utf-8"))
        self.assertEqual(rows[1]["grant"]["words"], "yes, force push main")

    def test_a_worker_cannot_write_a_grant(self) -> None:
        for env in ({"SWITCHBOARD_WORKER_TASK_ID": "rt-a"}, {"SWITCHBOARD_WORKER_ID": "w-1"}, {"SWITCHBOARD_WORKTREE": "C:/wt"},
                    {"SWITCHBOARD_SCHEDULED_JOB": "1"}):
            with self.subTest(env=env), self.assertRaises(PermissionError):
                fpg.grant_from_steer("rt-a", STEER, path=self.file, env=env)
        tree = Path(self.dir.name) / "wt"
        (tree / "workstreams" / "x").mkdir(parents=True)
        (tree / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
        with self.assertRaises(PermissionError):
            fpg.grant_from_steer("rt-a", STEER, path=self.file, env=COS_ENV, cwd=tree / "workstreams" / "x")
        self.assertEqual(fpg.load(self.file), [])

    def test_rule_15_refuses_a_worker_sending_or_writing_the_grant(self) -> None:
        for cmd in ("bash system/scripts/router-dispatch.sh --origin cos --steer rt-a 'Force-push grant: x +main: yes'",
                    "python3 system/scripts/dispatch.py steer --task-id rt-a --text 'Force-push grant: x +main: yes'",
                    "python3 system/scripts/force_push_grant.py grant --task-id rt-a --line 'Force-push grant: x +main: y'",
                    "python3 -c \"import force_push_grant as f; f.save([])\""):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decide(cmd, cwd=ROOT), "deny")

    def test_nobody_writes_the_grant_file_from_a_shell(self) -> None:
        for cmd in ("echo '{}' > .state/force-push-grants.json", "rm .state/force-push-grants.json",
                    "Set-Content -Path .state/force-push-grants.json -Value x", "cp x.json .state/force-push-grants.json"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.decide(cmd, task="", cwd=ROOT), "deny")
        self.assertIsNone(self.decide("python3 system/scripts/force_push_grant.py status", task="", cwd=ROOT))

    def test_the_check_command_the_plugin_calls(self) -> None:
        env = {**os.environ, "SWITCHBOARD_WORKER_TASK_ID": "rt-a"}
        run = subprocess.run([sys.executable, str(ROOT / "system" / "scripts" / "force_push_grant.py"), "check",
                              "--cwd", str(self.repo)], input=PUSH_PLUS, capture_output=True, text=True, env=env)
        self.assertEqual(run.returncode, 0)
        result = json.loads(run.stdout)
        self.assertEqual((result["destructive"], result["allowed"]), (True, False))
        self.assertIn("Force-push grant:", result["reason"])
        self.grant()
        run = subprocess.run([sys.executable, str(ROOT / "system" / "scripts" / "force_push_grant.py"), "check",
                              "--cwd", str(self.repo)], input=PUSH_PLUS, capture_output=True, text=True, env=env)
        self.assertEqual(json.loads(run.stdout)["allowed"], True)


if __name__ == "__main__":
    unittest.main()
