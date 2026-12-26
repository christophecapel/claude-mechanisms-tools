"""Tests for lib/shell_commands.py: which git and gh commands a shell command runs, and where.

Nothing here is executed; the reader only looks at the text.
Run: python3 -m unittest tests.test_shell_commands -v
"""

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
from shell_commands import TooComplex, cd_then_git, git_calls, pr_calls  # noqa: E402


class GitCalls(unittest.TestCase):
    def _one(self, command, cwd="/base"):
        got = [(c.sub, str(c.folder) if c.folder else None) for c in git_calls(command, cwd)]
        self.assertEqual(len(got), 1, (command, got))
        return got[0]

    def test_folder(self):
        home = str(Path.home() / "x")
        for command, folder in (
                ("git commit", "/base"), ("git -C /a commit", "/a"), ("git -C '/a b' commit", "/a b"),
                ("git -C a -C ../b commit", "/base/b"), ("git -C ~/x commit", home),
                ('git -C "$HOME/x" commit', home), ("A=/a; git -C $A/b commit", "/a/b"),
                ("git --git-dir=/a/.git commit", "/a"), ("git --git-dir /a/.git commit", "/a"),
                ("GIT_DIR=/a/.git git commit", "/a"), ("export GIT_DIR=/a/.git; git commit", "/a"),
                ("cd /a; git commit", "/a"), ("cd a && git commit", "/base/a"),
                ('git -C "$(git rev-parse --show-toplevel)" commit', "/base"),
                ("A=$(mktemp -d); git -C $A commit", None), ("git -C $NOT_SET_ANYWHERE commit", None),
                ("for d in a b; do git -C $d commit; done", None)):
            with self.subTest(command):
                got = [c for c in git_calls(command, "/base") if c.sub == "commit"]
                self.assertEqual([str(c.folder) if c.folder else None for c in got], [folder])

    def test_ways_to_run_it(self):
        for command in ("/usr/bin/git commit", 'A=1 B="x y" git commit', "env A=1 git commit", "sudo git commit",
                        "timeout 5 git commit", "command git commit", "git -c a.b=c --no-pager commit",
                        "bash -c 'git commit'", "bash -lc 'cd . && git commit'", "eval 'git commit'",
                        "bash <<'EOF'\ngit commit\nEOF", "if true; then git commit; fi", "{ git commit; }",
                        "(git commit)", "x=$(git commit)", 'echo "$(git commit)"', "echo `git commit`",
                        "cat <<EOF\n$(git commit)\nEOF", "find . -exec git commit \\;"):
            with self.subTest(command):
                self.assertEqual(self._one(command)[0], "commit")

    def test_pushd_and_popd(self):
        self.assertEqual(self._one("pushd /x; popd; git status")[1], "/base")
        self.assertEqual(self._one("pushd /x; pushd /y; popd; git status")[1], "/x")
        self.assertEqual(self._one("popd; git status")[1], "/base")
        self.assertIsNone(cd_then_git("pushd /x; popd; git status"))

    def test_text_piped_into_a_shell(self):
        self.assertEqual(git_calls("echo 'git push -f' | bash", "/")[0].text, "git push -f")
        self.assertEqual(git_calls("cat <<E | bash\ngit push -f\nE", "/")[0].text, "git push -f")
        for pipe in ("cat - <<E | sh", "cat <<E | tee f | bash", "cat -u <<E | cat | bash", "tee f <<E | sh"):
            with self.subTest(pipe):
                self.assertEqual(git_calls(pipe + "\ngit push -f\nE", "/")[0].text, "git push -f")
        self.assertEqual(git_calls("cat f <<E | sh\ngit push -f\nE", "/"), [])
        self.assertEqual(git_calls("cat <<E | grep x\ngit push -f\nE", "/"), [])
        self.assertEqual(git_calls("cat <<E > f\ngit push -f\nE", "/"), [])
        self.assertEqual(git_calls("echo -e 'git push' | sudo sh -s", "/")[0].text, "git push")
        self.assertEqual(git_calls("echo 'git push' ; bash", "/"), [])
        self.assertEqual(git_calls("echo 'git push' | cat", "/"), [])

    def test_caps(self):
        for command in ("$(" * 900 + ")" * 900, "''" * 150000):
            with self.assertRaises(TooComplex):
                git_calls(command, "/")

    def test_a_subshell_keeps_its_folder_to_itself(self):
        got = [(c.sub, str(c.folder)) for c in git_calls("(cd /a && git push); git commit", "/base")]
        self.assertEqual(got, [("push", "/a"), ("commit", "/base")])

    def test_separators(self):
        for sep in ("\n", ";", "&&", "||", "|", "&", " \\\n && "):
            with self.subTest(sep):
                self.assertEqual([c.sub for c in git_calls(f"git add .{sep}git commit", "/")], ["add", "commit"])
        self.assertEqual(git_calls("git commit \\\n  -m 'x' 2>&1 | tail -1", "/")[0].args, ["-m", "x"])

    def test_text_is_not_a_call(self):
        for command in ("echo 'x; git push'", "grep 'git push' f", "grep -rn 'x; git push' .", "cat <<'EOF'\ngit push\nEOF",
                        "ls # git push", "command -v git", "legit push", "echo git push", "A=(git push)",
                        "find . -name git push", "gh pr create --body \"$(cat <<'EOF'\nsay \"a\"; git push\nEOF\n)\""):
            with self.subTest(command):
                self.assertEqual(git_calls(command, "/"), [])

    def test_message_is_kept(self):
        call, = git_calls("git commit -m \"$(cat <<'EOF'\nfix: a && b\n\ndon't\nEOF\n)\"", "/")
        self.assertIn("fix: a && b", call.args[1])
        call, = git_calls("git commit -F - <<'M'\nfix: a\nM", "/")
        self.assertEqual(call.args, ["-m", "fix: a"])

    def test_odd_input_never_raises(self):
        pieces = ["'", '"', "\\", "$(", "`", ")", "(", "<<EOF\n", "\nEOF\n", "\n", ";", "&&", "|", "&", "#", " ", "git",
                  "commit", "-C", "/x", "cd ", "~x", "$W", "W=1 ", "bash -c ", "eval ", "gh pr create", "$((", "$'", "<("]
        rnd = random.Random(5)
        commands = ["".join(rnd.choice(pieces) for _ in range(rnd.randint(1, 20))) for _ in range(2000)]
        for command in commands + ["git -C", "git -C '' commit", "git <<EOF", "a <<'EOF\n"]:
            git_calls(command, "/")
            pr_calls(command, "/")
            cd_then_git(command)


class CdThenGit(unittest.TestCase):
    def test_found(self):
        for command in ("cd /a && git status", "cd /a; git status", "cd /a\ngit status", 'cd "/a b" && git status',
                        "pushd /a && git status", "cd /a && A=1 git status", "cd /a || exit 1; git status"):
            with self.subTest(command):
                self.assertIn("/a", cd_then_git(command))

    def test_not_found(self):
        for command in ("cd /a && git -C /b status", "cd /a && ls", 'echo "cd x && git push"',
                        "cat > f <<'EOF'\nnever cd x && git push\nEOF", "git status # cd x && git push"):
            with self.subTest(command):
                self.assertIsNone(cd_then_git(command))


class PrCalls(unittest.TestCase):
    def test_action_head_and_folder(self):
        for command, expected in (
                ("gh pr create --title x", ("create", None, "/base")), ("gh pr new -H b", ("create", "b", "/base")),
                ("cd /w && gh pr create --head=b", ("create", "b", "/w")), ("gh pr edit 5 --body y", ("edit", None, "/base")),
                ("GIT_DIR=/w/.git gh pr create --repo o/r --head b", ("create", "b", "/w")),
                ("gh pr -R o/r create -t 'x --head no'", ("create", None, "/base")),
                ("cd /w && gh pr create --head b --body-file - <<'EOF'\nit's\nEOF", ("create", "b", "/w"))):
            with self.subTest(command):
                call, = pr_calls(command, "/base")
                self.assertEqual((call.action, call.head, str(call.folder)), expected)

    def test_text_is_not_a_call(self):
        for command in ("python3 - <<'PY'\nprint('gh pr create')\nPY", 'grep -n "gh pr create" f', "echo gh pr create",
                        "cat > f <<'EOF'\ngh pr create --title x\nEOF", "gh pr", "gh issue list"):
            with self.subTest(command):
                self.assertEqual(pr_calls(command, "/base"), [])


if __name__ == "__main__":
    unittest.main()
