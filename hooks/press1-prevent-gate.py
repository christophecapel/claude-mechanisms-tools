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
# `--output=x`, so a pattern such as "a dash and some letters" approves a write.
#
# `_read` goes through the words once and gives back options, their values and the other
# words. Every check uses that result; none goes through the words again. A second reader
# took the value in `-q -q <address>` for an option, and so missed the address.
class _Spec:
    """The options of one program.
      letters  one or more of these single letters behind one dash; none of them takes a value
      flags    whole words that take no value
      values   options with a value: `-n 5`, `--name 5` or `--name=5`
      glued    options whose value is in the same word only: `-n5`, `--stat=80`
      count    True when `-5` is an option by itself
      pairs    options that take the next two words: `--arg name value`
      dash     the few options whose value may be a number with a dash in front: `cut -c -80`
    `values` and `glued` map names to what the value may look like."""

    def __init__(self, letters="", flags="", values=None, glued=None, count=False, pairs="", dash=""):
        self.cluster = re.compile(f"-[{letters}]+" if letters else r"(?!)", re.ASCII)
        self.flags, self.count = set(flags.split()), count
        self.pairs, self.dash = set(pairs.split()), set(dash.split())
        self.values, self.glued = ({name: re.compile(look, re.ASCII) for names, look in (table or {}).items()
                                    for name in names.split()} for table in (values, glued))


class _Read:
    def __init__(self):
        self.options: list[tuple[str, str]] = []  # (name, value); a flag has the value ""
        self.words: list[str] = []                # everything that is neither
        self.rest: list[str] = []                 # after the first word, with `first_word_ends`

    def all(self) -> list[str]:
        return [value for _, value in self.options] + self.words


def _read(args: list, spec: _Spec, first_word_ends: bool = False) -> _Read:
    """The one reader of options. Raises _Unsure for a word that isn't listed."""
    out, i = _Read(), 0

    def value_of(name: str, value: str, look) -> None:
        if look is None or not look.fullmatch(value) \
                or value.startswith("-") and not (name in spec.dash and re.fullmatch(r"-\d+", value)):
            raise _Unsure
        out.options.append((name, value))

    while i < len(args):
        word = args[i]
        i += 1
        if word == "-" or not word.startswith("-"):
            out.words.append(word)
            if first_word_ends:
                out.rest = args[i:]
                return out
        elif word in spec.values:
            if i >= len(args):
                raise _Unsure
            value_of(word, args[i], spec.values[word])
            i += 1
        elif word in spec.pairs:
            if i + 2 > len(args) or any(a.startswith("-") for a in args[i:i + 2]):
                raise _Unsure
            out.options += [(word, args[i]), (word, args[i + 1])]
            i += 2
        elif word == "--" and word in spec.flags:
            if any(a.startswith("-") for a in args[i:]):
                raise _Unsure
            out.words += args[i:]
            return out
        elif word in spec.flags or spec.cluster.fullmatch(word):
            out.options.append((word, ""))
        elif spec.count and re.fullmatch(r"-\d+", word, re.ASCII):
            out.options.append(("-n", word[1:]))
        elif word.startswith("--"):
            name, equals, value = word.partition("=")
            value_of(name, value, (spec.values.get(name) or spec.glued.get(name)) if equals else None)
        else:
            value_of(word[:2], word[2:], spec.glued.get(word[:2]))
    return out


def _plain(*spec, **more):
    """A program that only needs its options read."""
    listed = _Spec(*spec, **more)
    return lambda args: bool(_read(args, listed))


_N = r"\d+"
_ANY = r".+"
_GIT_LONG = (
    "-- --oneline --stat --numstat --shortstat --name-only --name-status --cached --staged --all --graph --decorate "
    "--reverse --follow --merges --no-merges --first-parent --no-color --short --branch --porcelain --show-toplevel "
    "--show-current --verify --quiet --git-dir --git-common-dir --abbrev-ref --count --left-right --no-patch --patch "
    "--exit-code --check --others --exclude-standard --full-name --tags --branches --remotes --is-ancestor "
    "--word-diff --no-renames --ignored ")
# A commit format is read whole: text without a `%`, or a `%` directly followed by a listed
# placeholder (hashes, people, dates, subject, body, refs, colours, `%n`, `%x25`), which may
# have `+`, `-`, a space or one padding in front. `%G?` starts gpg, and so does `%+%G?`: git
# reads `%%` in more than one way, so it isn't listed. Any other name (`--pretty=x`) is
# looked up in the repo's settings.
_PLACEHOLDER = (r"(?:%(?:<|>|>>|><)\|?\([\w ,-]*\))?%[-+ ]?(?:[HhTtPpdDSesfbBNmn]|[ac][nNeElLdDrtiIsh]|"
                r"g[dDnNeEs]|x[0-9a-fA-F]{2}|C(?:red|green|blue|reset|\([\w #,-]*\))|w\([\d,]*\))")
_FORMAT = (rf"(?:t?format:(?:[^%]|{_PLACEHOLDER})*|[^%]*{_PLACEHOLDER}(?:[^%]|{_PLACEHOLDER})*|"
           r"|oneline|short|medium|full|fuller|reference|email|mboxrd|raw)")
_GIT_VALUES = {"--since --until --after --before --author --grep": _ANY, "--max-count": _N}
_GIT_GLUED = {"--format --pretty": _FORMAT, "--date": _ANY, "--unified --abbrev --short": _N, "--stat": r"[\d,]+",
              "--diff-filter": r"[A-Za-z]+", "--color --untracked-files --word-diff": r"[a-z]+", "--porcelain": r"v?\d"}


def _git_spec(letters="", flags="", values=None, glued=None, **more) -> _Spec:
    return _Spec(letters, _GIT_LONG + flags, {**_GIT_VALUES, **(values or {})}, {**_GIT_GLUED, **(glued or {})}, **more)


_LOG = _git_spec("abcEFgimpPqRstuwWz", "-M -C -B", {"-n": _N, "-S -G -L": _ANY},
                 {"-n -U": _N, "-S -G": r"[\w. ]+", "-L": r"\d+,\+?\d+(?::.*)?"}, count=True)
_GIT_READS = {
    "log": _LOG, "show": _LOG,
    "diff": _git_spec("abpqRsuwWz", "-M -C -B", {"-S -G": _ANY}, {"-U": _N, "-S -G": r"[\w. ]+"}),
    "status": _git_spec("bsvz", "-uno -uall -unormal"),
    "blame": _git_spec("befnpstw", "-M -C", {"-L": _ANY}, {"-L": r"\d+,\+?\d+"}),
    "grep": _git_spec("acEFGhHiIlLnopPqvwWz", "", {"-e": _ANY, "-A -B -C -m": _N}, {"-A -B -C -m": _N}, count=True),
    "shortlog": _git_spec("cens"), "rev-parse": _git_spec("q"),
    "rev-list": _git_spec("", "", {"-n": _N}, {"-n": _N}, count=True),
    "ls-files": _git_spec("cdmostuvz"), "ls-tree": _git_spec("dlrtz"), "merge-base": _git_spec("a"),
}
# These change something when they get another word, so the words are listed too.
_GIT_LISTS = {
    "branch": (_Spec("arv", "--show-current --list --all --remotes"), []),
    "remote": (_Spec("", "-v"), []),
    "worktree": (_Spec("", "--porcelain"), ["list"]),
    "stash": (_Spec(), ["list"]),
}
_GIT_FIRST = _Spec("", "--no-pager", {"-C": _ANY}, {"--git-dir --work-tree": _ANY})


def _git(args: list) -> bool:
    first = _read(args, _GIT_FIRST, first_word_ends=True)
    sub = first.words[0] if first.words else ""
    if sub in _GIT_LISTS:
        spec, words = _GIT_LISTS[sub]
        return _read(first.rest, spec).words == words
    return sub in _GIT_READS and bool(_read(first.rest, _GIT_READS[sub]))


# A repo is owner/name on github.com, nothing else: `git@host:o/r`, `host/o/r` and links to
# other places send the call there.
_REPO = r"(?:https://github\.com/)?[\w.-]+/[\w.-]+"
_GH_WORD = re.compile(r"https://github\.com/[\w./#?=&%+-]+|(?!.*//)[\w./#:+-]+", re.ASCII)  # a number, branch, tag, file
_GH_REPO = re.compile(_REPO + r"|[\w.-]+", re.ASCII)  # `repo list owner`
# Whatever its place, a word that reads as an address gets the prompt: `://` or `ssh:` for
# anything but https://github.com/, `user@host`, host/owner/name. (`@me` and jq's `@tsv` don't.)
_ADDRESS = re.compile(r"(?<![a-z0-9+.-])(?!https://github\.com/)[a-z0-9+.-]*://|\w@\w|"
                      r"^\s*(?:git\+)?(?:ssh|https?|git|ftp):(?!//)|^\s*//", re.ASCII | re.IGNORECASE)
_HOST_REPO = re.compile(r"\s*[\w.:-]+/[\w.-]+/[\w.-]+\s*", re.ASCII)
# `env` and `$ENV` in a jq filter print the environment, tokens included. `.env` is only a field.
_JQ_ENV = re.compile(r"(?<![.\w])(?:env|ENV)\b")


def _gh_spec(flags="", values="", repo="-R --repo", jq="-q --jq --json") -> _Spec:
    return _Spec("", flags, {repo: _REPO, jq: _ANY, values: _ANY})


# `gh <group> <action>`: the same letter takes a value in one and not in another (`-a`, `-c`),
# so each has its own list. A test compares them with the help text of gh itself.
_GH_READS = {
    "pr view": _gh_spec("-c --comments"),
    "pr list": _gh_spec("", "-a -A --author -B --base -H --head -l --label -L --limit -S --search -s --state"),
    "pr checks": _gh_spec("--required --watch", "--interval"), "pr diff": _gh_spec("--name-only", jq=""),
    "pr status": _gh_spec("-c"), "run view": _gh_spec("--log --log-failed --exit-status", "-j --job"),
    "run list": _gh_spec("-a", "--branch -L --limit -s --workflow"),
    "run watch": _gh_spec("--exit-status", "--interval", jq=""), "issue view": _gh_spec("-c --comments"),
    "issue list": _gh_spec("", "-a -A --author -l --label -L --limit -S --search -s --state"),
    "issue status": _gh_spec(), "repo view": _gh_spec("", "--branch", repo=""),
    "repo list": _gh_spec("", "-l -L --limit", repo=""), "label list": _gh_spec("", "-L --limit -S --search"),
    "workflow list": _gh_spec("-a", "-L --limit"), "workflow view": _gh_spec(jq=""), "release view": _gh_spec(),
    "release list": _gh_spec("", "-L --limit"),
}
# One path on GitHub itself, read only. Without -X, -f or --input `gh api` is a GET.
_GH_API = _Spec("", "--paginate", {"-q --jq": _ANY})


def _gh(args: list) -> bool:
    if args[:1] == ["api"]:
        read = _read(args[1:], _GH_API)
        if len(read.words) != 1 or read.words[0] == "graphql":
            return False
        repos = [value for _, value in read.options]  # the path itself is `repos/owner/name`
    else:
        spec = _GH_READS.get(" ".join(args[:2]))
        if spec is None:
            return False
        read = _read(args[2:], spec)
        look = _GH_REPO if args[0] == "repo" else _GH_WORD
        if not all(look.fullmatch(word) for word in read.words):
            return False
        repos = read.all()
    return not any(_ADDRESS.search(word) for word in read.all()) \
        and not any(_HOST_REPO.fullmatch(word) for word in repos) \
        and not any(_JQ_ENV.search(value) for name, value in read.options if name in ("-q", "--jq"))


_SED_PRINTS = re.compile(r"(?:\d+|\$)(?:,(?:\d+|\$))?p(?:;(?:\d+|\$)(?:,(?:\d+|\$))?p)*")


def _sed(args: list) -> bool:
    read = _read(args, _Spec("", "-n"))
    return read.options == [("-n", "")] and bool(_SED_PRINTS.fullmatch("".join(read.words[:1])))


_JQ = _Spec("cCeMnrsS", "--raw-output", pairs="--arg")
_COUNTS = {"-n -c": r"\+?\d+"}
_SORT_KEY = r"\d+(?:\.\d+)?[bdfgiMnhrRV]*"
READ_ONLY = {
    "git": _git, "gh": _gh, "sed": _sed,
    "ls": _plain("aAbBcCdfFgGhHiklLmnopqrRsStTuUxX1@", "", {"-D": _ANY}), "cat": _plain("AbeEnstTuv"),
    "wc": _plain("clLmw"), "pwd": _plain("LP"), "echo": lambda args: True,
    "head": _plain("qv", "", _COUNTS, {"-n -c": _N}, count=True), "tail": _plain("qrv", "", _COUNTS, _COUNTS, count=True),
    "grep": _plain("abcEFGhHiIlLnoPqrRsvwxy", "--", {"-e": _ANY, "-A -B -C -m": _N},
                   {"-A -B -C -m": _N, "--include --exclude --exclude-dir --color": _ANY}, count=True),
    "cut": _plain("s", "", {"-d": ".", "-f -c -b": r"[\d,-]+"}, {"-d": ".", "-f -c -b": r"[\d,-]+"}, dash="-f -c -b"),
    "tr": _plain("cCds"),
    "sort": _plain("bdfghiMnrRuV", "", {"-k": rf"{_SORT_KEY}(?:,{_SORT_KEY})?", "-t": _ANY},
                   {"-k": rf"{_SORT_KEY}(?:,{_SORT_KEY})?", "-t": "."}),
    "uniq": lambda args: not _read(args, _Spec("cdiu")).words,  # a second name is written to
    "diff": _plain("abBcdeiNpqrstuwy", "", {"-U -C": _N}, {"-U -C": _N}),  # not -l: it starts pr
    "stat": _plain("FLlnqrsx", "", {"-f -c": _ANY}), "file": _plain("bhiIL"),  # not -C: it writes a file
    "date": lambda args: all(w.startswith("+") for w in _read(args, _Spec("", "-u")).words),  # `date 0101` sets the clock
    "which": _plain("a"), "readlink": _plain("fn"), "basename": _plain("a"), "dirname": _plain(),
    "cd": lambda args: "-" not in (words := _read(args, _Spec()).words) and len(words) == 1,
    "sleep": lambda args: bool(re.fullmatch(r"\d+", " ".join(_read(args, _Spec()).words), re.ASCII)),
    "find": _plain("", "-not -o -a -print",
                   {"-name -iname -path -type -maxdepth -mindepth -mtime -mmin -size -newer": _ANY}),
    "jq": lambda args: not any(_JQ_ENV.search(word) for word in _read(args, _JQ).all()),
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
        for words in commands:
            check = READ_ONLY.get(words[0])
            if check is None or not check(words[1:]) or not _matches(words, prefixes):
                return False
    except _Unsure:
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
