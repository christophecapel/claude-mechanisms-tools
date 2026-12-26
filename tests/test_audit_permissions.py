"""Tests for skills/press1-check/audit-permissions.py: which rules it calls safe to add."""
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "skills" / "press1-check" / "audit-permissions.py"
_spec = importlib.util.spec_from_file_location("audit_permissions", SCRIPT)
audit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(audit)


class TestRisk(unittest.TestCase):
    """A rule covers the whole program, so only a program that can't do harm is LOW."""

    NEVER_SAFE = (
        "bash sh zsh dash ksh fish python python3 python3.12 node deno bun ruby perl php lua osascript "
        "eval exec source . command builtin xargs env sudo doas su time nohup nice timeout watch parallel "
        "find fd awk gawk sed vim ssh scp sftp curl wget nc rsync npm npx yarn pnpm pip pip3 uv brew make cargo go "
        "docker podman kubectl git gh rm rmdir mv cp tee dd ln truncate chmod chown kill pkill touch mkdir tar "
        "jq sort uniq diff file tree less rg date cd export set trap crontab launchctl security defaults open "
        "for while if until { ! some-tool-nobody-listed ./ls /tmp/cat LS").split()

    def risk(self, command):
        return audit.explain_risk(command)[0]

    def test_programs_that_run_others_or_change_things_are_never_safe(self):
        for program in self.NEVER_SAFE:
            for command in (program, f"{program} --version", f"pwd && {program} x", f"cat f | {program}",
                            f"ls\n{program} x", f"X=1 {program} x", f"ls & {program} x"):
                self.assertNotEqual(self.risk(command), "LOW", command)
            self.assertNotEqual(self.risk(f"/usr/bin/{program} x"), "LOW")

    def test_programs_that_run_anything_are_high(self):
        for program in "bash python3 python3.12 node eval xargs env sudo find awk sed ssh npx make".split():
            risk, reason = audit.explain_risk(f"{program} x")
            self.assertEqual((risk, reason), ("HIGH", "can run any other program"), program)

    def test_known_reads_are_safe(self):
        for command in ("ls", "ls -la ~/x", "cat a b", "head -5 f | wc -l", "grep -rn 'rm -rf; kill' src", "pwd; ls",
                        "ls missing 2>/dev/null | head", "cat f 2>&1", "echo done", "cut -d: -f1 f || true"):
            self.assertEqual(audit.explain_risk(command), ("LOW", "read-only"), command)

    def test_a_hidden_command_is_never_safe(self):
        for command in ("ls $(rm x)", "ls `rm x`", "ls <(python3 x)", "(rm x)", "ls > f", "ls ;> f rm x", "cat <<E\nx\nE",
                        "ls # '\nrm x #'", "ls $'a\\'' ; rm x '", "ls 'open", "ls \\' ; python3 x \\'", "pwd; ls$X y",
                        "ls;$X y", "ls ${x:-y}", "ls;''rm x", "ls |& python3", "", "'ls' x"):
            self.assertNotEqual(self.risk(command), "LOW", command)

    def test_unknown_says_why(self):
        self.assertEqual(audit.explain_risk("frobnicate -x"),
                         ("MEDIUM", "not on the short list of known read-only commands"))
        self.assertIn("starts with a variable", audit.explain_risk("W=/x")[1])
        self.assertEqual(audit.explain_risk("ls | python3 -"), ("HIGH", "seen with python3, which can run any other program"))

    def test_dangerous_subcommands_stay_high(self):
        for command in ("git reset --hard", "git push --force", "gh pr merge 3", "git branch -D x"):
            self.assertEqual(self.risk(command), "HIGH", command)
        self.assertEqual(self.risk("git status"), "MEDIUM")

    def test_a_rule_keeps_its_highest_risk(self):
        items = [dict(command=c, **dict(zip(("risk", "reason"), audit.explain_risk(c))))
                 for c in ("ls -l", "ls; rm x", "cat f", "W=1 ls")]
        rules = {rule: risk for rule, risk, _ in audit.suggest_rules(items)}
        self.assertEqual(rules, {"Bash(cat:*)": "LOW", "Bash(ls:*)": "HIGH", "Bash(W=*)": "MEDIUM"})


class TestRiskEndToEnd(unittest.TestCase):
    """The real script on a transcript in a throwaway HOME."""

    def run_on(self, commands, *args):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            project = home / ".claude" / "projects" / "-p"
            project.mkdir(parents=True)
            (home / ".claude" / "settings.json").write_text('{"permissions": {"allow": []}}')
            (project / "s.jsonl").write_text("".join(json.dumps(
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": c}}]}}) + "\n" for c in commands))
            result = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True,
                                    env={"HOME": tmp, "PATH": "/usr/bin:/bin"}, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            pending = home / ".claude" / "hooks-state" / "press1-check-pending.json"
            return result.stdout, json.loads(pending.read_text()) if pending.exists() else None

    def test_the_list_says_why(self):
        out, _ = self.run_on(["bash x.sh", "cat f", "frob"], "--days", "1")
        self.assertIn('SUMMARY: 1 low, 1 medium, 1 high', out)
        self.assertIn('"Bash(cat:*)",  -- SAFE TO ADD -- read-only', out)
        self.assertIn('"Bash(bash:*)",  -- KEEP GATED -- can run any other program', out)
        self.assertIn('"Bash(frob:*)",  -- REVIEW -- not on the short list', out)
        self.assertEqual(out.count("SAFE TO ADD"), 1)

    def test_the_stop_hook_only_suggests_known_reads(self):
        _, pending = self.run_on(["bash x.sh", "python3 x", "cat f"], "--auto-stop-hook")
        self.assertEqual((pending["low_count"], pending["low_suggestions"]), (1, ["Bash(cat:*)"]))
        self.assertIsNone(self.run_on(["bash x.sh", "eval x", "xargs rm"], "--auto-stop-hook")[1])


if __name__ == "__main__":
    unittest.main()
