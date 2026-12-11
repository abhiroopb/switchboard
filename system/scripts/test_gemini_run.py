#!/usr/bin/env python3
"""gemini-run.sh: the home fix, API-key auth from the key file, no prompts, and no secret in doctor.

rt-f326dcd62574: GEMINI_CLI_HOME named <config>\\.gemini, the CLI appended .gemini,
and headless runs found no settings or sign-in (exit 41). Every case runs the wrapper against a stub
gemini in a throwaway folder, so no case calls Google or reads the real key file.

  python3 system/scripts/test_gemini_run.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
WRAPPER = SCRIPTS / "gemini-run.sh"
FAKE_KEY = "invented-test-key-123"


def find_bash() -> str | None:
    """Git Bash or a real Unix bash; WSL's System32 launcher cannot read these Windows paths."""
    if os.name == "nt":
        for candidate in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe"):
            if Path(candidate).exists():
                return candidate
        return None
    return shutil.which("bash")


BASH = find_bash()


def posix(path: Path) -> str:
    return str(path).replace("\\", "/")


STUB = """#!/usr/bin/env bash
if [ "${1:-}" = "--version" ]; then echo 9.9.9; exit 0; fi
{
  echo "args=$*"
  echo "home=${GEMINI_CLI_HOME:-}"
  echo "override=${GEMINI_CLI_AUTH_OVERRIDE:-}"
  echo "no_browser=${NO_BROWSER:-}"
  echo "surface=${SURFACE:-}"
  if [ -n "${GEMINI_API_KEY:-}" ]; then echo "key=${GEMINI_API_KEY}"; else echo "key="; fi
} > "$STUB_OUT"
case " $* " in
  *" -o stream-json "*)
    printf '%s
' '{"type":"init","model":"gemini-4-hydrogen"}'
    printf '%s
' '{"type":"message","role":"assistant","content":"stub ","delta":true}'
    printf '%s
' '{"type":"message","role":"assistant","content":"ok","delta":true}'
    printf '%s
' '{"type":"result","status":"success","stats":{"models":{"gemini-4-hydrogen":{"total_tokens":1100,"input_tokens":1000,"output_tokens":100,"cached":0,"input":1000}}}}' ;;
  *) echo "stub ok" ;;
esac
exit "${STUB_RC:-0}"
"""


@unittest.skipUnless(BASH, "bash not found")
class GeminiRunTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gemini-run-"))
        self.config = self.tmp / "gemini-config"
        (self.config / ".gemini").mkdir(parents=True)
        (self.config / ".gemini" / "settings.json").write_text(
            '{"security":{"auth":{"selectedType":"oauth-personal"}}}', encoding="utf-8")
        self.stub = self.tmp / "gemini-stub"
        self.stub.write_text(STUB, encoding="utf-8", newline="\n")
        self.stub.chmod(0o755)
        self.out = self.tmp / "stub-out.txt"
        self.key_file = self.tmp / "gemini-api-key.txt"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_wrapper(self, *args: str, **env_extra: str) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items()
               if k not in ("GEMINI_API_KEY", "GEMINI_CLI_AUTH_OVERRIDE", "GEMINI_CLI_HOME", "NO_BROWSER")}
        env.update({
            "GEMINI_BIN": posix(self.stub),
            "STUB_OUT": posix(self.out),
            "SWITCHBOARD_GEMINI_KEY_FILE": posix(self.key_file),
            "HOME": posix(self.tmp / "home"),
            "SWITCHBOARD_GEMINI_LEDGER_DIR": posix(self.tmp / "ledger"),
            "SWITCHBOARD_GEMINI_ALERTS": "off",
            "SWITCHBOARD_TASK_ID": "rt-test",
            "SWITCHBOARD_TEST_SANDBOX": "1",
        })
        env.update(env_extra)
        return subprocess.run([BASH, posix(WRAPPER), *args], env=env, capture_output=True, text=True, timeout=60,
                              cwd=str(SCRIPTS))

    def stub_seen(self) -> dict[str, str]:
        lines = self.out.read_text(encoding="utf-8").splitlines()
        return dict(line.split("=", 1) for line in lines)

    def test_old_home_value_moves_up_one_folder(self) -> None:
        old = str(self.config / ".gemini")
        result = self.run_wrapper("home", GEMINI_CLI_HOME=old)
        self.assertEqual(result.stdout.strip(), posix(self.config))

    def test_old_home_value_moves_up_even_with_a_stray_nested_settings_file(self) -> None:
        stray = self.config / ".gemini" / ".gemini"
        stray.mkdir()
        (stray / "settings.json").write_text("{}", encoding="utf-8")
        result = self.run_wrapper("home", GEMINI_CLI_HOME=str(self.config / ".gemini"))
        self.assertEqual(result.stdout.strip(), posix(self.config))

    def test_correct_home_value_is_kept(self) -> None:
        result = self.run_wrapper("home", GEMINI_CLI_HOME=str(self.config))
        self.assertEqual(result.stdout.strip(), posix(self.config))

    def test_run_without_key_keeps_settings_auth_and_never_prompts(self) -> None:
        result = self.run_wrapper("-m", "gemini-4-hydrogen", "-p", "say ok", GEMINI_CLI_HOME=str(self.config / ".gemini"))
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = self.stub_seen()
        self.assertTrue(seen["args"].startswith("--skip-trust --admin-policy "), seen["args"])
        self.assertTrue(seen["args"].endswith("gemini-worker-policy.toml -m gemini-4-hydrogen -p say ok"), seen["args"])
        self.assertEqual(seen["home"], posix(self.config))
        self.assertEqual(seen["no_browser"], "true")
        self.assertEqual(seen["surface"], "Github")
        self.assertEqual(seen["override"], "")
        self.assertEqual(seen["key"], "")

    def test_key_file_selects_api_key_auth(self) -> None:
        self.key_file.write_text(FAKE_KEY + "\r\n", encoding="utf-8")
        result = self.run_wrapper("-m", "gemini-4-hydrogen", "-p", "say ok", GEMINI_CLI_HOME=str(self.config))
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = self.stub_seen()
        self.assertEqual(seen["key"], FAKE_KEY)
        self.assertEqual(seen["override"], "gemini-api-key")
        self.assertIn("-o stream-json", seen["args"])
        self.assertEqual(result.stdout.strip(), "stub ok")
        ledger = (self.tmp / "ledger").glob("*.jsonl")
        text = "".join(f.read_text(encoding="utf-8") for f in ledger)
        self.assertIn('"kind":"settle"', text)
        self.assertNotIn(FAKE_KEY, text)

    def test_keyed_json_output_is_rebuilt_from_the_stream(self) -> None:
        self.key_file.write_text(FAKE_KEY, encoding="utf-8")
        result = self.run_wrapper("-m", "gemini-4-hydrogen", "-o", "json", "-p", "say ok", GEMINI_CLI_HOME=str(self.config))
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["response"], "stub ok")
        self.assertEqual(data["status"], "success")

    def test_stub_and_policy_overrides_need_the_test_sandbox(self) -> None:
        result = self.run_wrapper("home", GEMINI_CLI_HOME=str(self.config), SWITCHBOARD_TEST_SANDBOX="0")
        self.assertEqual(result.returncode, 0)
        result = self.run_wrapper("-m", "gemini-4-hydrogen", "-p", "say ok", GEMINI_CLI_HOME=str(self.config),
                                  SWITCHBOARD_TEST_SANDBOX="0", GEMINI_RUN_TIMEOUT="1", PATH="/usr/bin:/bin")
        self.assertFalse(self.out.exists(), "outside the test sandbox GEMINI_BIN must be ignored")

    def test_keyed_call_without_a_priced_model_is_refused(self) -> None:
        self.key_file.write_text(FAKE_KEY, encoding="utf-8")
        result = self.run_wrapper("-m", "gemini-unpriced-model", "-p", "say ok", GEMINI_CLI_HOME=str(self.config))
        self.assertEqual(result.returncode, 3)
        self.assertFalse(self.out.exists(), "the CLI must not run when the budget refuses")

    def assert_denied(self, result: subprocess.CompletedProcess) -> None:
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("deny list", result.stderr)
        self.assertIn("Antigravity", result.stderr)
        self.assertFalse(self.out.exists(), "the CLI must never run for a denied model")
        ledger = list((self.tmp / "ledger").glob("*.jsonl"))
        self.assertEqual(ledger, [], "a denied model is refused before the budget, with nothing reserved")

    def test_neon_is_refused_with_the_key_before_any_call(self) -> None:
        # rt-02fc2696bd41: no money is spent on Neon.
        self.key_file.write_text(FAKE_KEY, encoding="utf-8")
        for model in ("gemini-4-neon", "gemini-4-neon-high", "GEMINI-4-NEON-XHIGH", "models/gemini-4-neon",
                      "gemini-5-neon-preview"):
            with self.subTest(model=model):
                self.assert_denied(self.run_wrapper("-m", model, "-p", "say ok", GEMINI_CLI_HOME=str(self.config)))
        self.assert_denied(self.run_wrapper("--model=gemini-4-neon", "-p", "say ok", GEMINI_CLI_HOME=str(self.config)))

    def test_neon_is_refused_without_the_key_too(self) -> None:
        self.assert_denied(self.run_wrapper("-m", "gemini-4-neon", "-p", "say ok", GEMINI_CLI_HOME=str(self.config)))

    def test_neon_from_gemini_model_or_settings_is_refused(self) -> None:
        self.assert_denied(self.run_wrapper("-p", "say ok", GEMINI_CLI_HOME=str(self.config), GEMINI_MODEL="gemini-4-neon"))
        (self.config / ".gemini" / "settings.json").write_text(
            '{"model":{"name":"gemini-4-neon-medium"},"security":{"auth":{"selectedType":"oauth-personal"}}}',
            encoding="utf-8")
        self.assert_denied(self.run_wrapper("-p", "say ok", GEMINI_CLI_HOME=str(self.config)))
        # An explicit allowed -m wins over the settings default, as it does in the CLI.
        result = self.run_wrapper("-m", "gemini-4-hydrogen", "-p", "say ok", GEMINI_CLI_HOME=str(self.config))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_auth_failure_prints_hint(self) -> None:
        result = self.run_wrapper("-p", "say ok", GEMINI_CLI_HOME=str(self.config), STUB_RC="41")
        self.assertEqual(result.returncode, 41)
        self.assertIn("Workers never sign in", result.stderr)

    def test_doctor_never_prints_the_key(self) -> None:
        self.key_file.write_text(FAKE_KEY, encoding="utf-8")
        result = self.run_wrapper("doctor", GEMINI_CLI_HOME=str(self.config))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("API-key auth", result.stdout)
        self.assertIn("oauth-personal", result.stdout)
        self.assertNotIn(FAKE_KEY, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
