"""Which git and gh commands a shell command really runs, and in which folder.

Used by:
- `hooks/git-workflow-gate.py` (git calls, `cd` followed by git)
- `hooks/plan-review-gate.py` (`gh pr create` / `gh pr edit`)

A hook gets the command as one string. Matching words in it misses real calls
(`git -C <dir> commit`, `bash -c '...'`, a call on the next line) and fires on text that
only mentions one (a commit message, a heredoc, a grep pattern). This reads the string
the way the shell does: quotes, heredocs, comments, `$(...)`, subshells, variables set
in the same command, and `cd`.

Not a full shell: a script file isn't opened, and a value only the shell can work out
stays as written. Use it to find commands to check, never to approve one: when it
misreads something, a check is missed, not a permission granted.

Stdlib only.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_VAR_RE = re.compile(r"\$\{(\w+)\}|\$(\w+)")
_HEREDOC = re.compile(r"<<(-?)[ \t]*(?:(['\"])([^'\"\n]+)\2|\\?([A-Za-z_]\w*))")
# Stands in for one `$(...)` or backtick substitution inside a stage's words, so
# the text in it is never split or read as this stage's arguments.
_SUB = "$(\x01)"
# A `$` or backtick that is only text (single quotes, a backslash), until `_plain`.
_TEXT_DOLLAR, _TEXT_TICK = "\x02", "\x03"
# Runs of characters that mean nothing to the scanner, taken in one go: one by one, a
# command of a few hundred KB takes seconds, because each step copies the whole text.
_ORDINARY = re.compile(r"""(?:[^\\'"`$<>#;\n&|()]+|\$(?!['"(])|\\[^\n$`]"""
                       r"""|(?<!\$)'[^'$`]*'|(?<!\$)"[^"\\$`]*")+""")
_ORDINARY_QUOTED = re.compile(r"""(?:[^\\"`$]+|\$(?!\()|\\[^$`])+""", re.S)


def _as_text(quoted: str) -> str:
    return quoted.replace("$", _TEXT_DOLLAR).replace("`", _TEXT_TICK)


def _plain(word: str) -> str:
    return word.replace(_TEXT_DOLLAR, "$").replace(_TEXT_TICK, "`")


def _subst(token: str, env: dict) -> str:
    """`token` with the variables in `env` filled in; the others stay as written."""
    return _VAR_RE.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), token)


@dataclass
class _Stage:
    """One command between separators. `words` is its source without comments and
    heredocs, each substitution replaced by _SUB (the originals are in `subs`)."""
    scope: tuple
    words: str = ""
    subs: list = field(default_factory=list)
    stdin: str | None = None  # body of the stage's own heredoc
    opens: int = 0  # subshell "(" before the command
    piped: bool = False  # it reads the output of the stage before it
    closes: int = 0


class TooComplex(ValueError):
    """The command is longer or nested deeper than this reads. Say it wasn't checked."""


_MAX_LENGTH = 100_000  # about half a second in the worst case
_MAX_DEPTH = 50


class _Scanner:
    """One pass over a shell command: its stages, nested ones too.

    A substitution's own stages come before the stage that contains it and carry
    a longer `scope`. Not a full shell parser: when quotes don't balance, the
    rest is one stage.
    """

    def __init__(self, command: str):
        if len(command) > _MAX_LENGTH:
            raise TooComplex("too long")
        self.s, self.n = command, len(command)
        self.stages: list[_Stage] = []
        self._pending: list[tuple[bool, str, bool, _Stage]] = []
        self._ids = 0
        self._list(0, "", ())

    def _nested(self, i: int, closer: str, scope: tuple) -> int:
        if len(scope) >= _MAX_DEPTH:
            raise TooComplex("nested too deep")
        self._ids += 1
        return self._list(i, closer, scope + (self._ids,))

    def _bodies(self, i: int) -> int:
        """`i` is a line end with heredocs pending: skip their bodies."""
        for dash, word, quoted, stage in self._pending:
            body = []
            while i < self.n:
                end = self.s.find("\n", i + 1)
                end = self.n if end < 0 else end
                line = self.s[i + 1:end]
                i = end
                if (line.lstrip("\t") if dash else line) == word:
                    break
                body.append(line)
            text = "\n".join(body)
            stage.stdin = text
            if not quoted:
                self._run_in_body(text, stage)
        self._pending = []
        return i

    def _run_in_body(self, body: str, stage: _Stage) -> None:
        """The shell runs the `$(...)` in a heredoc whose marker isn't quoted."""
        inner = object.__new__(_Scanner)
        inner.s, inner.n, inner.stages = body, len(body), []
        inner._pending, inner._ids = [], self._ids
        i = 0
        while i < inner.n:
            end = inner._substitution(i, _Stage(stage.scope), stage.scope) if body[i] in "$`" else i
            i = end if end > i else i + (2 if body[i] == "\\" else 1)
        self.stages += inner.stages
        self._ids = inner._ids

    def _substitution(self, i: int, stage: _Stage, scope: tuple) -> int:
        """A `$(...)`, `$((...))` or backtick at `i`, or `i` when there is none."""
        s = self.s
        if s.startswith("$((", i):
            end = s.find("))", i)
            end = self.n if end < 0 else end + 2
        elif s.startswith("$(", i):
            end = self._nested(i + 2, ")", scope)
        elif s[i] == "`":
            end = self._nested(i + 1, "`", scope)
        else:
            return i
        stage.words += _SUB
        stage.subs.append(s[i:end])
        return end

    def _double_quoted(self, i: int, stage: _Stage, scope: tuple, closer: str) -> int:
        s = self.s
        stage.words += '"'
        i += 1
        while i < self.n:
            run = _ORDINARY_QUOTED.match(s, i)
            if run:
                stage.words += run.group()
                i = run.end()
                continue
            if s[i] == "\\":
                stage.words += _as_text(s[i + 1]) if s[i + 1:i + 2] in ("$", "`") else s[i:i + 2]
                i += 2
                continue
            if s[i] == "$" or (s[i] == "`" and closer != "`"):
                end = self._substitution(i, stage, scope)
                if end != i:
                    i = end
                    continue
            stage.words += s[i]
            i += 1
            if s[i - 1] == '"':
                break
        return i

    def _list(self, i: int, closer: str, scope: tuple) -> int:
        """Read stages until the unquoted `closer`; returns the index after it."""
        s, n = self.s, self.n
        cur = _Stage(scope)
        parens = 0

        def add(piece: str) -> None:
            cur.words += piece

        def finish(pipe: bool = False) -> None:
            nonlocal cur
            cur.words = cur.words.strip()
            if cur.words or cur.opens or cur.closes:
                self.stages.append(cur)
            cur = _Stage(scope, piped=pipe)

        while i < n:
            run = _ORDINARY.match(s, i)
            if run:
                add(run.group())
                i = run.end()
                continue
            c = s[i]
            if c == closer and not parens:
                finish()
                return i + 1
            if c == "\\":
                if s[i + 1:i + 2] == "\n":
                    add(" ")
                else:
                    cur.words += _as_text(s[i + 1]) if s[i + 1:i + 2] in ("$", "`") else s[i:i + 2]
                i += 2
            elif c == "'":
                j = i + 1
                if cur.words.endswith("$"):  # $'...' allows \' and \n
                    while j < n and s[j] != "'":
                        j += 2 if s[j] == "\\" else 1
                    plain = s[i + 1:j].replace("\\n", "\n").replace("\\'", "'")
                    cur.words = cur.words[:-1] + shlex.quote(_as_text(plain))
                else:
                    j = s.find("'", j)
                    j = n if j < 0 else j
                    cur.words += _as_text(s[i:j + 1])
                i = j + 1
            elif c == '"':
                i = self._double_quoted(i, cur, scope, closer)
            elif c == "`" or s.startswith("$(", i):
                i = self._substitution(i, cur, scope)
            elif s.startswith(("<(", ">("), i):
                add(c)
                end = self._nested(i + 2, ")", scope)
                cur.words += _SUB
                cur.subs.append(s[i + 1:end])
                i = end
            elif c == "#" and (i == 0 or s[i - 1] in " \t\n;&|("):
                j = s.find("\n", i)
                i = n if j < 0 else j
            elif s.startswith("<<<", i):
                add("<<<")
                i += 3
            elif s.startswith("<<", i) and _HEREDOC.match(s, i):
                m = _HEREDOC.match(s, i)
                self._pending.append((m.group(1) == "-", m.group(3) or m.group(4),
                                      bool(m.group(3)) or "\\" in m.group(0), cur))
                i = m.end()
            elif c == "\n":
                finish()
                i = self._bodies(i) if self._pending else i + 1
            elif s[i:i + 2] in ("&&", "||"):
                finish()
                i += 2
            elif c == ";" or (c == "|" and s[i - 1:i] != ">") or (
                    c == "&" and s[i + 1:i + 2] != ">" and s[i - 1:i] not in (">", "<")):
                finish(pipe=c == "|")
                i += 1
            elif c == "(":
                before = cur.words.strip()
                if not before or before.split()[-1] in _KEYWORDS:
                    cur.opens += 1
                    parens += 1
                    i += 1
                elif s[i + 1:i + 2] == ")":  # f() { ...
                    finish()
                    i += 2
                else:  # NAME=(...), [[ (...) ]], a glob: words, not commands
                    kept, self.stages = self.stages, []
                    end = self._nested(i + 1, ")", scope)
                    self.stages = kept
                    cur.words += _SUB
                    cur.subs.append(s[i:end])
                    i = end
            elif c == ")":
                if parens:
                    cur.closes += 1
                    parens -= 1
                else:  # a `case` pattern
                    finish()
                i += 1
            else:
                add(c)
                i += 1
        finish()
        return n


# Words that can stand before a command without changing which command it is.
_KEYWORDS = {"then", "do", "else", "elif", "if", "while", "until", "!", "{", "time",
             "command", "builtin", "exec", "nohup", "noglob", "env"}
# git's own options that take the next word as their value.
_GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path",
                      "--config-env", "--super-prefix", "--attr-source"}
_REDIRECT = re.compile(r"^(?:\d*|&)(?:>>?|<)[&|]?(.*)$")
_SHELLS = {"bash", "sh", "zsh", "dash"}
# Commands that run the command given in their arguments.
_WRAPPERS = {"sudo", "doas", "nice", "ionice", "caffeinate", "stdbuf", "setsid", "arch", "env", "time",
             "timeout", "gtimeout", "nohup", "xargs", "find", "watch"}


def _name(word: str) -> str:
    """`/usr/bin/git` is git."""
    return word.rsplit("/", 1)[-1]


def _path(text: str) -> Path:
    try:
        return Path(text).expanduser()
    except RuntimeError:  # `~name` of a user this machine doesn't have
        return Path(text)


def _tokens(stage: str) -> list[str]:
    try:
        return shlex.split(stage, comments=False, posix=True)
    except ValueError:  # quotes that don't balance
        return stage.split()


@dataclass
class _Command:
    words: list           # known variables filled in; assignments in front removed
    given: dict           # variables the command gets: exported ones and those in front
    workdir: Path | None  # None when no starting folder was given and nothing set one
    stdin: str | None     # the body of its heredoc


_THIS_FOLDER = re.compile(r"(?:\$\(|`)\s*(?:pwd|git\s+rev-parse\s+--show-toplevel)\s*[)`]")


def _filled(sub: str, workdir: Path | None) -> str:
    """A substitution's source as plain text. The two that name the folder in effect (for
    git, any folder of a repo is the same repo) are filled in."""
    return str(workdir) if workdir is not None and _THIS_FOLDER.fullmatch(sub) else _as_text(sub)


def _commands(command: str, cwd: str | Path | None, outer: dict):
    """Yield each command the shell would run, with the variables and folder in effect
    at that point. A folder that can't be worked out keeps its `$`."""
    start = {k: _as_text(v) for k, v in os.environ.items() if not k.startswith("GIT_")}
    # One state per scope: [variables, exported ones, folder, folders pushd left behind].
    scopes: dict[tuple, list] = {(): [[{**start, **outer}, dict(outer), Path(cwd) if cwd else None, ()]]}
    printed = None  # what the last command prints, when it is an echo, or a cat or tee passing on what it got
    for stage in _Scanner(command).stages:
        for depth in range(1, len(stage.scope) + 1):  # a substitution starts as a copy
            key = stage.scope[:depth]
            if key not in scopes:
                env, exported, *folders = scopes[key[:-1]][-1]
                scopes[key] = [[dict(env), dict(exported), *folders]]
        stack = scopes[stage.scope]
        for _ in range(stage.opens):
            stack.append([dict(stack[-1][0]), dict(stack[-1][1]), *stack[-1][2:]])
        env, exported, workdir, _ = state = stack[-1]
        if workdir is not None:
            env["PWD"] = str(workdir)
        subs = iter(stage.subs)
        tokens = [re.sub(re.escape(_SUB), lambda _m: _filled(next(subs, "$(...)"), workdir), t)
                  for t in _tokens(stage.words)]
        local, at = _leading_words(tokens, env)
        received = printed if stage.piped and stage.stdin is None else stage.stdin
        words = [_plain(_subst(t, {**env, **local})) for t in tokens[at:]]
        if not words:
            env.update(local)
            exported.update({k: v for k, v in local.items() if k in exported})
        elif not _changes_state(tokens[at:], words, state):
            given = {k: _plain(v) for k, v in {**exported, **local}.items()}
            yield _Command(words, given, workdir, received)
        echo = words[:1] in (["echo"], ["printf"])
        printed = " ".join(w for w in words[1:] if not re.fullmatch(r"-[neE]+", w)) if echo else None
        if words[:1] == ["tee"] or words[:1] == ["cat"] and all(
                w.startswith("-") for w in _without_redirects(words)[1:]):
            printed = received  # they pass on what they get: cat <<E | tee f | bash
        for _ in range(min(stage.closes, len(stack) - 1)):
            stack.pop()


def _leading_words(tokens: list, env: dict) -> tuple[dict, int]:
    """(assignments in front of the command, index of the command itself)."""
    local: dict[str, str] = {}
    i, keyword = 0, ""
    while i < len(tokens):
        tok = tokens[i]
        if ASSIGN_RE.match(tok):
            key, val = tok.split("=", 1)
            local[key] = _subst(val, env)
        elif tok in _KEYWORDS:
            keyword = tok
        elif keyword in ("env", "command", "exec", "time") and tok.startswith("-"):
            if keyword == "command" and re.match(r"-\w*[vV]", tok):
                return local, tokens.index("command")  # `command -v gh` only looks it up
            i += tok in ("-u", "--unset", "-C", "--chdir", "-P", "-a")
        elif tok in ("timeout", "gtimeout"):
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                i += 2 if tokens[i] in ("-s", "-k", "--signal", "--kill-after") else 1
        else:
            break
        i += 1
    return local, i


def _changes_state(tokens: list, words: list, state: list) -> bool:
    """Apply `cd`, `export` and the like to `state`. False for any other command."""
    env, exported, workdir, left = state
    name = words[0]
    if name in ("export", "declare", "typeset", "local", "readonly"):
        exports = name == "export" or any(re.match(r"-\w*x", w) for w in words[1:])
        for tok in tokens[1:]:
            key, eq, val = tok.partition("=")
            if eq and ASSIGN_RE.match(tok):
                env[key] = _subst(val, env)
            if exports and key in env:
                exported[key] = env[key]
    elif name == "unset":
        for key in words[1:]:
            env.pop(key, None)
            exported.pop(key, None)
    elif name in ("for", "read", "select"):  # its value is only known while it runs
        for key in words[1:2] if name != "read" else words[1:]:
            env.pop(key, None)
    elif name == "popd":
        if left:
            state[2], state[3] = left[-1], left[:-1]
    elif name in ("cd", "pushd"):
        if name == "pushd":
            state[3] = left + (workdir,)
        args = [w for w in words[1:] if not w.startswith("-") and not _REDIRECT.match(w)]
        if args:
            to = _path(args[0])
            state[2] = to if to.is_absolute() or workdir is None or args[0].startswith("$") else workdir / to
        else:
            state[2] = Path.home() if len(words) == 1 else Path("$OLDPWD")
    else:
        return False
    return True


def _real_commands(command: str, cwd: str | Path | None, outer: dict | None = None, depth: int = 0):
    """`_commands`, also inside `bash -c`, a heredoc given to a shell, `eval`, `sudo`,
    `xargs` and `find -exec`."""
    for cmd in _commands(command, cwd, outer or {}):
        words, inner = cmd.words, None
        if _name(words[0]) in _WRAPPERS:
            at = next((i for i, w in enumerate(words) if i and _name(w) in _SHELLS | {"git", "gh", "eval"}
                       and (_name(words[0]) != "find" or words[i - 1] in ("-exec", "-execdir", "-ok"))), None)
            if at:
                for w in words[1:at]:
                    if ASSIGN_RE.match(w):
                        key, val = w.split("=", 1)
                        cmd.given[key] = val
                words = words[at:]
        name = _name(words[0])
        if name in _SHELLS:
            at = next((i for i, w in enumerate(words[1:], 1) if re.fullmatch(r"-[a-z]*c", w)), None)
            if at:
                inner = " ".join(words[at + 1:at + 2])
            elif all(w.startswith("-") or _REDIRECT.match(w) for w in words[1:]):
                inner = cmd.stdin  # no script file: it runs what it reads
        elif name == "eval":
            inner = " ".join(words[1:])
        if inner and depth < 5:
            yield from _real_commands(inner, cmd.workdir or cwd, cmd.given, depth + 1)
        elif name not in _SHELLS and name != "eval":
            cmd.words = words
            yield cmd


def _git_folder(gitdir: Path) -> Path:
    """The working tree a git folder belongs to (its own path when it has none)."""
    if gitdir.name == ".git":
        return gitdir.parent
    try:  # .git/worktrees/<name>/gitdir holds "<worktree>/.git"
        return Path((gitdir / "gitdir").read_text().strip()).parent
    except OSError:
        return gitdir


def _known(folder: Path) -> Path | None:
    """`folder` tidied up, or None while part of it is a variable or a command."""
    return None if "$" in str(folder) or "`" in str(folder) else Path(os.path.normpath(folder))


def _without_redirects(words: list) -> list:
    args, i = [], 0
    while i < len(words):
        redirect = _REDIRECT.match(words[i])
        if not redirect:
            args.append(words[i])
        elif not redirect.group(1):
            i += 1  # `> file`: its file is the next word
        i += 1
    return args


@dataclass
class GitCall:
    """One git command as the shell would run it."""
    sub: str             # "commit", "push", ...
    args: list           # everything after the subcommand, redirects removed
    folder: Path | None  # the folder it acts on; None when it can't be worked out
    text: str            # "git <sub> <args>", without git's own options


def git_calls(command: str, cwd: str | Path) -> list[GitCall]:
    """Every git command in `command`: its real subcommand and the folder it acts on.

    Reads past `-C` (repeated, relative, `~`, quoted, `$VAR`), git's other options,
    GIT_DIR, assignments and `cd`. Text that only mentions git (quotes, heredoc
    bodies, comments, grep or echo arguments) is never a call.
    """
    calls = []
    for cmd in _real_commands(command, cwd):
        if _name(cmd.words[0]) != "git":
            continue
        folder = cmd.workdir or Path(cwd)
        gitdir = cmd.given.get("GIT_DIR")
        words, i = cmd.words, 1
        while i < len(words) and words[i].startswith("-"):
            name, eq, val = words[i].partition("=")
            if not eq and name in _GIT_VALUE_OPTIONS:
                i += 1
                val = words[i] if i < len(words) else ""
            if name == "-C" and val:
                folder = Path(val) if val.startswith("$") else folder / _path(val)
            elif name == "--git-dir":
                gitdir = val
            i += 1
        if i >= len(words):
            continue
        if gitdir:
            path = _path(gitdir)
            folder = _git_folder(path if gitdir.startswith("$") else folder / path)
        args = _without_redirects(words[i + 1:])
        if cmd.stdin is not None:  # `-F -` with a heredoc is a message given in the command
            for k in range(len(args)):
                if args[k:k + 2] in (["-F", "-"], ["--file", "-"]):
                    args[k:k + 2] = ["-m", cmd.stdin]
                elif args[k:k + 1] in (["-F-"], ["--file=-"]):
                    args[k:k + 1] = ["-m", cmd.stdin]
        calls.append(GitCall(words[i], args, _known(folder), shlex.join(["git", words[i], *args])))
    return calls


def cd_then_git(command: str) -> str | None:
    """`cd X ... git status` when a git command relies on an earlier `cd` or `pushd` of
    the same command, else None. One that names its folder (`-C`, `--git-dir`, GIT_DIR)
    doesn't. Read without a starting folder, so any folder in effect comes from the
    command itself."""
    for cmd in _real_commands(command, None):
        words = cmd.words
        if cmd.workdir is None or _name(words[0]) != "git" or cmd.given.get("GIT_DIR"):
            continue
        i = 1
        while i < len(words) and words[i].startswith("-"):
            if words[i] == "-C" or words[i].startswith("--git-dir"):
                break
            i += 2 if words[i] in _GIT_VALUE_OPTIONS else 1
        else:
            return f"cd {cmd.workdir} ... git {' '.join(words[1:3])}".rstrip()
    return None


@dataclass
class PrCall:
    """One `gh pr <action>` as the shell would run it."""
    action: str          # "create", "edit", ... ("new" reads as "create")
    head: str | None     # the branch given with --head or -H
    folder: Path | None  # the folder it runs in; None when it can't be worked out


def pr_calls(command: str, cwd: str | Path) -> list[PrCall]:
    """Every `gh pr ...` in `command`. Same reader as git_calls: a title, a body, a commit
    message or a heredoc that only mentions one is never a call."""
    calls = []
    for cmd in _real_commands(command, cwd):
        words = cmd.words
        if _name(words[0]) != "gh":
            continue
        if words[1:2] != ["pr"]:
            continue
        args, i, action, head = words[2:], 0, None, None
        while i < len(args):
            if args[i] in ("-R", "--repo") or args[i] in _PR_VALUE_OPTIONS:
                if args[i] in ("-H", "--head"):
                    head = args[i + 1] if i + 1 < len(args) else None
                i += 1
            elif args[i].startswith("--head="):
                head = args[i].split("=", 1)[1]
            elif action is None and not args[i].startswith("-"):
                action = args[i]
            i += 1
        if action is None:
            continue
        folder = cmd.workdir or Path(cwd)
        gitdir = cmd.given.get("GIT_DIR")
        if gitdir:
            path = _path(gitdir)
            folder = _git_folder(path if gitdir.startswith("$") else folder / path)
        calls.append(PrCall({"new": "create"}.get(action, action), head, _known(folder)))
    return calls


# Options of `gh pr create` and `gh pr edit` that take the next word as their value.
_PR_VALUE_OPTIONS = {"-a", "--assignee", "-B", "--base", "-b", "--body", "-F", "--body-file", "-H", "--head",
                     "-l", "--label", "-m", "--milestone", "-p", "--project", "--recover", "-r", "--reviewer",
                     "-T", "--template", "-t", "--title", "--add-assignee", "--add-label", "--add-project",
                     "--add-reviewer", "--remove-assignee", "--remove-label", "--remove-project",
                     "--remove-reviewer"}
