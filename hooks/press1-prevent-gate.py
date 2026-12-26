#!/usr/bin/env python3
"""
press1-prevent-gate.py: the prevention companion to /press1-check.

PreToolUse(Bash) hook that AUTO-APPROVES a command (permissionDecision: "allow")
when it is one line of plain reads that your own allowlist already covers, but that
Claude Code's matcher can't recognise.

Why this exists
---------------
Claude Code's permission matcher compares the start of the command with your rules. A
command that leads with an assignment (`WT=/path; git -C "$WT" status`) matches none,
so it prompts although `Bash(git -C:*)` is allowed. Run `/press1-check` to see how many
of your prompts have this shape.

Safety invariant: NO NEW TRUST, AND ONLY READS
----------------------------------------------
Approved only when the whole line fits a small strict grammar (see "The grammar"),
every command in it is a known read, every option is listed by exact name, AND each one
matches a prefix you already allowlisted. Before v1.2.0 any allowlisted command was approved, writes
included, and quoting could hide a second command from the check.

Belt and braces: Claude Code's precedence is deny > ask > defer > allow, and deny and
ask rules in your settings are evaluated whatever a hook answers. So this hook's
`allow` can't bypass a deny rule or a deny-class gate. It can only turn a would-be
prompt into a silent allow, which is why it has to be right about what it approves.

Anything the grammar doesn't cover gets no output, so the normal prompt takes over.
That is always safe.

One limit: a repo's own git settings can start a program on a plain `git diff`,
`git log -p` or `git status`. That comes with the allow rule for git, not with this hook.

Exit code is always 0. Stdlib only, one file, no lib/ needed.

Implements:
  Mechanism #17: Structural checks use hooks, not behavioral rules
  Mechanism #21: Structural intervention beats pattern N+1
See https://github.com/christophecapel/claude-mechanisms
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

# Prefixes we can't statically reason about are dropped from the allowlist.
_UNSAFE_PREFIX_RE = re.compile(r"[*`$()|<>\n]")


# ---------------------------------------------------------------------------
# The grammar. Until v1.2.0 the reader split the command and looked for danger, so anything
# it misread was approved. This one approves only what it can read in full:
#
#   line       = statement ((";" | "&&") statement)*
#   statement  = assignment+ | stage ("|" stage)*
#   stage      = assignment* command word*  ["2>&1"]
#
# on one line, where a word is plain characters, '...', "..." and $NAME, and a command is
# in READ_ONLY below with only the options listed there. Everything else gets the normal
# prompt. When a form is missing, add it here only if bash and zsh read it the same way,
# and run tests/test_press1_prevent_gate.py: it runs generated commands in both.
# ---------------------------------------------------------------------------
_MAX_LENGTH = 8000
_PLAIN = re.compile(r"[A-Za-z0-9_./:@%+,=-]+")
_NAME = re.compile(r"\$(?:([A-Za-z_]\w*)|\{([A-Za-z_]\w*)\})", re.ASCII)
_ASSIGN = re.compile(r"([A-Za-z_]\w*)=", re.ASCII)
_STDERR = re.compile(r"2>&1(?=[ ;|]|&&|$)")
_VALUE = re.compile(r"(?:~/|[A-Za-z0-9_./])[A-Za-z0-9_./:@%+,=-]*", re.ASCII)
# A short name (`W=...; git -C $W ...`) is a shell variable no program reads, except these.
_SHORT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,2}")
_SHORT_BUT_READ = {"IFS", "ENV", "PS1", "PS2", "PS3", "PS4", "PWD", "CC", "CXX", "CPP", "LD", "AR", "AS", "TMP",
                   "UID", "GID", "TTY"}
# Settings allowed in front of a command: only values that start no program.
_SETTINGS = {"GIT_DIR": _VALUE, "GIT_WORK_TREE": _VALUE, "LC_ALL": re.compile(r"[\w.-]+", re.ASCII),
             "LANG": re.compile(r"[\w.-]+", re.ASCII), "NO_COLOR": re.compile(r"1"),
             "GIT_EDITOR": re.compile(r"true"), "GIT_PAGER": re.compile(r"cat"), "GH_PAGER": re.compile(r"cat"),
             "PAGER": re.compile(r"cat"), "GIT_TERMINAL_PROMPT": re.compile(r"0")}


def harmless_assignment(name: str, value: str) -> bool:
    """True when `name=value` on its own can't change which program runs or what a gate checks."""
    if name in _SETTINGS:
        return bool(_SETTINGS[name].fullmatch(value))
    return bool(_SHORT_NAME.fullmatch(name) and _VALUE.fullmatch(value)) \
        and name not in _SHORT_BUT_READ and name not in os.environ


class _Unsure(Exception):
    """The command isn't in the grammar: no approval."""


def _word(s: str, i: int, env: dict) -> tuple[str, bool, int]:
    """(the word at `i` with variables filled in, True when it is plain text, index after it)."""
    out, plain, start = [], True, i
    while i < len(s) and s[i] not in " ;|&":
        c = s[i]
        if c == "'":
            end = s.find("'", i + 1)
            if end < 0:
                raise _Unsure
            out.append(s[i + 1:end])
            plain, i = False, end + 1
        elif c == '"':
            i, plain = i + 1, False
            while i < len(s) and s[i] != '"':
                if s[i] in "`!" or (s[i] == "\\" and s[i + 1:i + 2] in ("", "\\", "$", "`", '"', "!")):
                    raise _Unsure  # any other backslash stays as it is, in both shells
                if s[i] == "$":
                    value, i = _variable(s, i, env)
                    out.append(value)
                else:
                    out.append(s[i])
                    i += 1
            if i >= len(s):
                raise _Unsure
            i += 1
        elif c == "$":
            value, i = _variable(s, i, env)
            out.append(value)
            plain = False
        elif c == "~" and (s[i + 1:i + 2] in ("/", "", " ") and i == start or
                           s[i + 1:i + 2].isdigit() and i > start):  # ~/x, HEAD~1
            out.append(c)
            i += 1
        else:
            m = _PLAIN.match(s, i)
            if not m or (c == "=" and i == start):  # zsh looks up `=name`
                raise _Unsure
            out.append(m.group(0))
            i = m.end()
    return "".join(out), plain, i


def _variable(s: str, i: int, env: dict) -> tuple[str, int]:
    m = _NAME.match(s, i)
    name = m and (m.group(1) or m.group(2))
    # zsh reads `$W:h` and `$W[1]` as part of the variable; `${W}:h` is the same in both.
    after = s[m.end():m.end() + 1] if m else ""
    if not m or name not in env or (m.group(1) and (after in (":", "[") if after.isascii() else True)):
        raise _Unsure
    return env[name], m.end()


def read_line(s: str) -> list[list[str]]:
    """The commands of `s`, word by word. Raises _Unsure for anything outside the grammar."""
    if len(s) > _MAX_LENGTH or not s.isprintable():  # a newline isn't printable
        raise _Unsure
    env: dict[str, str] = {}
    commands: list[list[str]] = []
    i, piped = 0, False
    while True:
        stage: list[str] = []
        assigned: dict[str, str] = {}
        ended = False  # after `2>&1` only a separator can follow
        while True:
            while s[i:i + 1] == " ":
                i += 1
            if i >= len(s) or s[i] in ";|&":
                break
            if ended and not _STDERR.match(s, i):
                raise _Unsure
            m = _STDERR.match(s, i)
            if m:
                if not stage:
                    raise _Unsure
                ended, i = True, m.end()
                continue
            assign = _ASSIGN.match(s, i) if not stage else None
            if assign:
                name = assign.group(1)
                value, _, i = _assigned(s, i + len(name) + 1, env)
                if name in env or name in assigned or not harmless_assignment(name, value):
                    raise _Unsure
                assigned[name] = value
                continue
            word, plain, i = _word(s, i, env)
            if not stage and not plain:  # `$W -rf x`, `"rm"`
                raise _Unsure
            stage.append(word)
        sep = "&&" if s.startswith("&&", i) else s[i:i + 1]
        if sep == "&" or s.startswith("||", i):
            raise _Unsure
        if stage:
            commands.append(stage)  # `assigned` is this command's own: never filled in later
        elif assigned and not piped and sep != "|":
            env.update(assigned)
        elif assigned or piped or sep:
            raise _Unsure
        if not sep:
            return commands
        piped = sep == "|"
        i += len(sep)


def _assigned(s: str, i: int, env: dict) -> tuple[str, bool, int]:
    if i >= len(s) or s[i] in " ;|&=":
        raise _Unsure  # an empty value
    return _word(s, i, env)


# ---- What may run ----------------------------------------------------------
# Command -> the options it may have. Not here: anything that writes, starts another
# program (awk, xargs, env, python3, find -exec) or opens an app.
# Options are listed by exact name, never by the look of them: git reads `-q-output=x` as
# `--output=x`, so a pattern such as "a dash and some letters" approves a write. A word that
# starts with a dash must be one of:
#   letters  one or more of these single letters behind one dash; none of them takes a value
#   exact    the whole word, as written here
#   values   an option with its value in the same word, and what that value may look like
# The value of `-n 5` is the next word: if it starts with a dash it has to be listed too.
def _options(letters: str = "", exact: str = "", values: str = r"(?!)"):
    cluster = re.compile(f"-[{letters}]+" if letters else r"(?!)", re.ASCII)
    names, valued = set(exact.split()), re.compile(values, re.ASCII)
    return lambda args: all(a in names or cluster.fullmatch(a) or valued.fullmatch(a)
                            for a in args if a.startswith("-") and a != "-")


_GIT_LONG = (
    "-- --oneline --stat --numstat --shortstat --name-only --name-status --cached --staged --all --graph --decorate "
    "--reverse --follow --merges --no-merges --first-parent --no-color --short --branch --porcelain --show-toplevel "
    "--show-current --verify --quiet --git-dir --git-common-dir --abbrev-ref --count --left-right --no-patch --patch "
    "--exit-code --check --others --exclude-standard --full-name --tags --branches --remotes --is-ancestor "
    "--word-diff --no-renames --ignored --since --until --after --before --author --grep --max-count ")
# A commit format is read whole: text without a `%`, or a `%` directly followed by a listed
# placeholder (hashes, people, dates, subject, body, refs, colours, `%n`, `%x25`), which may
# have `+`, `-`, a space or one padding in front. `%G?` starts gpg, and so does `%+%G?`: git
# reads `%%` in more than one way, so it isn't listed. Any other name (`--pretty=x`) is
# looked up in the repo's settings.
_PLACEHOLDER = (r"(?:%(?:<|>|>>|><)\|?\([\w ,-]*\))?%[-+ ]?(?:[HhTtPpdDSesfbBNmn]|[ac][nNeElLdDrtiIsh]|"
                r"g[dDnNeEs]|x[0-9a-fA-F]{2}|C(?:red|green|blue|reset|\([\w #,-]*\))|w\([\d,]*\))")
_FORMAT = (rf"(?:t?format:(?:[^%]|{_PLACEHOLDER})*|[^%]*{_PLACEHOLDER}(?:[^%]|{_PLACEHOLDER})*|"
           r"|oneline|short|medium|full|fuller|reference|email|mboxrd|raw)")
_GIT_VALUES = (rf"--(?:format|pretty)={_FORMAT}|" r"--(?:since|until|after|before|author|grep|date)=.*|"
               r"--(?:unified|max-count|abbrev|short)=\d+|--stat=[\d,]+|--diff-filter=[A-Za-z]+|"
               r"--(?:color|untracked-files|word-diff)=[a-z]+|--porcelain=(?:v?\d)")
_LOG = _options("abcEFgimpPqRstuwWz", _GIT_LONG + "-n -S -G -L -M -C -B",
                _GIT_VALUES + r"|-n?\d+|-U\d+|-[SG][\w. ]+|-L\d+,\+?\d+(?::.*)?")
_GIT_READS = {
    "log": _LOG, "show": _LOG,
    "diff": _options("abpqRsuwWz", _GIT_LONG + "-S -G -M -C -B", _GIT_VALUES + r"|-U\d+|-[SG][\w. ]+"),
    "status": _options("bsvz", _GIT_LONG + "-uno -uall -unormal", _GIT_VALUES),
    "blame": _options("befnpstw", _GIT_LONG + "-L -M -C", _GIT_VALUES + r"|-L\d+,\+?\d+"),
    "grep": _options("acEFGhHiIlLnopPqvwWz", _GIT_LONG + "-e -A -B -C -m", _GIT_VALUES + r"|-[ABCm]?\d+"),
    "shortlog": _options("cens", _GIT_LONG, _GIT_VALUES), "rev-parse": _options("q", _GIT_LONG, _GIT_VALUES),
    "rev-list": _options("", _GIT_LONG + "-n", _GIT_VALUES + r"|-n?\d+"),
    "ls-files": _options("cdmostuvz", _GIT_LONG, _GIT_VALUES), "ls-tree": _options("dlrtz", _GIT_LONG, _GIT_VALUES),
    "merge-base": _options("a", _GIT_LONG, _GIT_VALUES),
}
_GIT_LISTS = {
    "branch": re.compile(r"-[arv]+|--(?:show-current|list|all|remotes)"),
    "remote": re.compile(r"-v"),
    "worktree": re.compile(r"list|--porcelain"),
    "stash": re.compile(r"list"),
}


def _git(args: list) -> bool:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-C" and i + 1 < len(args) and not args[i + 1].startswith("-"):
            i += 2
        elif args[i] == "--no-pager" or re.fullmatch(r"--(?:git-dir|work-tree)=.+", args[i]):
            i += 1
        else:
            return False
    sub, rest = (args[i], args[i + 1:]) if i < len(args) else ("", [])
    if sub in _GIT_LISTS:
        if sub in ("worktree", "stash") and rest[:1] != ["list"]:
            return False
        return all(_GIT_LISTS[sub].fullmatch(a) for a in rest)
    return sub in _GIT_READS and _GIT_READS[sub](rest)


_GH_OPTIONS = _options("", (
    "-R -q -L -s -H -B -S -A -l -a -c -j --repo --json --jq --state --limit --head --base --search --author --label "
    "--comments --name-only --log --log-failed --workflow --branch --required --job --watch --interval --exit-status"),
    r"--(?:repo|json|jq|state|limit|head|base|search|author|label|workflow|branch|job|interval)=.*")
_GH_READS = {"pr": {"view", "list", "checks", "diff", "status"}, "run": {"view", "list", "watch"},
             "issue": {"view", "list", "status"}, "repo": {"view", "list"}, "label": {"list"},
             "workflow": {"list", "view"}, "release": {"view", "list"}}


# `env` and `$ENV` in a jq filter print the environment, tokens included. `.env` is only a field.
_JQ_ENV = re.compile(r"(?<![.\w])(?:env|ENV)\b")


def _gh_api_read(args: list) -> bool:
    """One path on GitHub itself, read only. Without -X, -f or --input `gh api` is a GET;
    a full address or a host option would send the call elsewhere."""
    paths, i = [], 0
    while i < len(args):
        if args[i] in ("-q", "--jq"):
            i += 1
        elif args[i].startswith("-"):
            if not re.fullmatch(r"--paginate|--jq=.*", args[i]):
                return False
        else:
            paths.append(args[i])
        i += 1
    return len(paths) == 1 and paths[0] != "graphql" and "://" not in paths[0] and not paths[0].startswith("//")


# A repo is owner/name on github.com, nothing else: `git@host:o/r`, `host/o/r` and links to
# other places send the call there.
_REPO = re.compile(r"(?:(?:https://)?github\.com/)?[\w.-]+/[\w.-]+", re.ASCII)
_GITHUB_LINK = re.compile(r"https://github\.com/[\w./#?=&%+-]+", re.ASCII)
_GH_NAME = re.compile(r"(?!.*//)[\w./#:+-]+", re.ASCII)  # a number, a branch, a tag, a workflow file
_GH_TAKES_VALUE = set("-R -q -L -s -H -B -S -A -l -a -j --repo --json --jq --state --limit --head --base --search "
                      "--author --label --workflow --branch --job --interval".split())


def _on_github(args: list) -> bool:
    """No word of `gh <group> <action> ...` sends the call to another host."""
    before = ""
    for a in args[2:]:
        if before in ("-R", "--repo") or a.startswith("--repo="):
            if not _REPO.fullmatch(a[len("--repo="):] if a.startswith("--repo=") else a):
                return False
        elif before not in _GH_TAKES_VALUE and not a.startswith("-"):
            if args[0] == "repo":
                named = _REPO.fullmatch(a) or re.fullmatch(r"[\w.-]+", a, re.ASCII)  # `repo list owner`
            else:
                named = _GITHUB_LINK.fullmatch(a) or _GH_NAME.fullmatch(a)
            if not named:
                return False
        before = a
    return True


def _gh(args: list) -> bool:
    if any(_JQ_ENV.search(a) for i, a in enumerate(args) if a.startswith("--jq=") or args[i - 1:i] in (["-q"], ["--jq"])):
        return False
    if args[:1] == ["api"]:
        return _gh_api_read(args[1:])
    return _on_github(args) and args[1:2] != [] and args[1] in _GH_READS.get(args[0], ()) and _GH_OPTIONS(args[2:])


_SED_PRINTS = re.compile(r"(?:\d+|\$)(?:,(?:\d+|\$))?p(?:;(?:\d+|\$)(?:,(?:\d+|\$))?p)*")
_JQ_OPTIONS = _options("cCeMnrsS", "--arg --raw-output")
_NUMBER = r"-\d+|-[nc]\d+"
_SORT_KEY = r"\d+(?:\.\d+)?[bdfgiMnhrRV]*"
READ_ONLY = {
    "git": _git, "gh": _gh,
    "ls": _options("aAbBcCdfFgGhHiklLmnopqrRsStTuUxX1@", "-D"), "cat": _options("AbeEnstTuv"), "wc": _options("clLmw"),
    "pwd": _options("LP"), "echo": lambda args: True,
    "head": _options("qv", "-n -c", _NUMBER), "tail": _options("qrv", "-n -c", _NUMBER + r"|-[nc]\+\d+"),
    "grep": _options("abcEFGhHiIlLnoPqrRsvwxy", "-- -e -A -B -C -m",
                     r"-[ABCm]?\d+|--(?:include|exclude|exclude-dir|color)=.*"),
    "cut": _options("s", "-d -f -c -b", r"-d.|-[fcb][\d,-]+"), "tr": _options("cCds"),
    "sort": _options("bdfghiMnrRuV", "-k -t", rf"-t.|-k{_SORT_KEY}(?:,{_SORT_KEY})?"),
    "uniq": lambda args: all(re.fullmatch(r"-[cdiu]+", a) for a in args),  # a second name is written to
    "diff": _options("abBcdeiNpqrstuwy", "-U -C", r"-[UC]\d+"),  # not -l: it starts pr
    "stat": _options("FLlnqrsx", "-f -c"), "file": _options("bhiIL"),  # not -C: it writes a file
    "date": lambda args: all(re.fullmatch(r"-u|\+.*", a) for a in args),  # `date 0101` sets the clock
    "which": _options("a"), "readlink": _options("fn"), "basename": _options("a"), "dirname": _options(),
    "cd": lambda args: len(args) == 1 and not args[0].startswith("-"),
    "sleep": lambda args: len(args) == 1 and args[0].isdigit(),
    "find": _options("", "-name -iname -path -type -maxdepth -mindepth -mtime -mmin -size -newer -not -o -a -print"),
    "jq": lambda args: _JQ_OPTIONS(args) and not any(_JQ_ENV.search(a) for a in args),
    "sed": lambda args: len(args) > 1 and args[0] == "-n" and bool(_SED_PRINTS.fullmatch(args[1]))
    and not any(a.startswith("-") for a in args[2:]),
}


def allow(reason: str) -> None:
    """Emit a permission-granting decision (suppresses the prompt) and exit."""
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "permissionDecisionReason": reason,
        }
    }))
    sys.exit(0)


def abstain() -> None:
    """Silent no-opinion (mechanism #20): fall through to the normal permission flow."""
    sys.exit(0)


def settings_paths() -> list[str]:
    """The settings cascade whose allow rules we re-apply.

    `CLAUDE_PRESS1_PREVENT_SETTINGS` (colon-separated) overrides for testing.
    """
    override = os.environ.get("CLAUDE_PRESS1_PREVENT_SETTINGS")
    if override:
        return [p for p in override.split(":") if p]
    home = Path.home()
    cwd = Path.cwd()
    return [
        str(home / ".claude" / "settings.json"),
        str(home / ".claude" / "settings.local.json"),
        str(cwd / ".claude" / "settings.json"),
        str(cwd / ".claude" / "settings.local.json"),
    ]


def load_allow_prefixes(paths: list[str]) -> list[tuple[str, bool]]:
    """Union of `Bash(...)` allow rules → [(prefix, is_prefix_match), ...].

    `Bash(git add:*)` -> ("git add", True)   prefix match
    `Bash(git status)` -> ("git status", False)  exact match
    Rules whose prefix contains characters we can't reason about are skipped.
    """
    out: list[tuple[str, bool]] = []
    for p in paths:
        try:
            with open(p) as fh:
                rules = json.load(fh)["permissions"]["allow"]
        except (OSError, ValueError, KeyError, TypeError, RecursionError):  # not there, or not the usual shape
            continue
        for rule in rules if isinstance(rules, list) else []:
            if not isinstance(rule, str):
                continue
            m = re.match(r"^Bash\((.*)\)$", rule)
            if not m:
                continue
            inner = m.group(1)
            if inner.endswith(":*"):
                pref, is_prefix = inner[:-2], True
            else:
                pref, is_prefix = inner, False
            pref = pref.strip()
            if not pref or _UNSAFE_PREFIX_RE.search(pref):
                continue
            out.append((pref, is_prefix))
    return out


def _matches(words: list[str], prefixes: list[tuple[str, bool]]) -> bool:
    """Word by word: `"git status"` in quotes is one word, a program of that name."""
    for pref, is_prefix in prefixes:
        wanted = pref.split()
        if words[:len(wanted)] == wanted and (is_prefix or len(words) == len(wanted)):
            return True
    return False


_NAMES_A_REPO = re.compile(r"\bGIT_(?:DIR|WORK_TREE)=")


def evaluate(command: str, prefixes: list[tuple[str, bool]]) -> bool:
    """True iff every command in the line is a read this file knows, already on the user's
    allowlist, and the line has something that defeats Claude Code's own matcher (a variable
    in front, or several commands). A single plain command is left to it (mechanism #20)."""
    try:
        commands = read_line(command.strip(" "))
    except _Unsure:
        return False
    for words in commands:
        check = READ_ONLY.get(words[0])
        if check is None or not check(words[1:]) or not _matches(words, prefixes):
            return False
    # A repo's own settings can start a program, so git in another folder needs the rule
    # that says git may work in any folder: Bash(git -C:*) or Bash(git:*).
    programs = {words[0] for words in commands}
    if programs & {"git", "gh"} and ("cd" in programs or _NAMES_A_REPO.search(command)) \
            and not _matches(["git", "-C", "anywhere"], prefixes):
        return False
    return bool(commands) and (len(commands) > 1 or bool(_ASSIGN.match(command.strip(" "))))


def main() -> None:
    try:
        hook_input = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        abstain()
    if not isinstance(hook_input, dict):
        abstain()
    if (hook_input.get("tool_name") or hook_input.get("toolName", "")) != "Bash":
        abstain()
    tool_input = hook_input.get("tool_input") or hook_input.get("toolInput", {})
    command = tool_input.get("command") if isinstance(tool_input, dict) else ""
    if not isinstance(command, str) or not command.strip():
        abstain()
    prefixes = load_allow_prefixes(settings_paths())
    if not prefixes:
        abstain()
    if evaluate(command, prefixes):
        allow("press1-prevent: a line of plain reads, each one already on your "
              "allowlist (no new trust; deny rules still apply)")
    abstain()


if __name__ == "__main__":
    main()
