#!/usr/bin/env python3
"""
press1-prevent-gate.py — the prevention companion to /press1-check.

PreToolUse(Bash) hook that AUTO-APPROVES a command (permissionDecision: "allow")
when, after neutralising a leading env-var-assignment prefix, every sub-command
already matches a `Bash(...)` prefix rule in the user's own settings allowlist.

Why this exists
---------------
Claude Code's permission matcher is deterministic prefix string-matching. A
command that leads with an inline assignment — `WT=/path; git -C "$WT" add x` or
`WT=...; GIT_DIR="$WT/.git" gh pr create ...` — never matches an allow rule (the
leading `WT=` token matches nothing and `$WT` can't be statically resolved), so
the matcher conservatively PROMPTS even though `Bash(git -C:*)`, `Bash(gh pr:*)`
etc. are already allowlisted. Worktree-heavy workflows hit this constantly: the
allowlist is fine, the command *shape* defeats it. This gate closes that gap —
run `/press1-check` to see how many of your prompts are this exact prefix-mask.

Safety invariant — NO NEW TRUST
-------------------------------
The gate auto-approves a command IFF every segment, after stripping recorded
assignments, matches a prefix the user ALREADY allowlisted. It grants exactly
what the user granted; it only fixes the mechanical failure where a leading
assignment blocks the match. It can never approve anything not already allowed.

Belt-and-braces: Claude Code precedence is deny > ask > defer > allow, and
settings deny/ask rules are evaluated regardless of any hook `allow`. So this
hook's `allow` can NEVER bypass a deny rule or a deny-class gate (e.g.
git-workflow-gate's branch protection). It can only upgrade a would-be *prompt*
into a silent *allow*.

Conservative by construction: on ANY uncertainty (dangerous metacharacter,
unparseable segment, a segment that doesn't match the allowlist, no env-var
prefix present) the hook ABSTAINS — silent exit 0 — and the normal permission
flow (prompt) takes over. Abstaining is always safe: worst case is the status quo.

Exit code is always 0. Stdlib only. No myOS-specific deps (so it ports verbatim
to the public claude-mechanisms-tools toolkit).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_VAR_RE = re.compile(r"\$\{(\w+)\}|\$(\w+)")
# Prefixes we can't statically reason about are dropped from the allowlist.
_UNSAFE_PREFIX_RE = re.compile(r"[*`$()|<>\n]")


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
    """Silent no-opinion (HWW #20): fall through to the normal permission flow."""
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
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        rules = (data.get("permissions") or {}).get("allow") or []
        for rule in rules:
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


_FD_DUP_4 = ("2>&1", "1>&2")
_FD_DUP_3 = (">&1", ">&2")


def scan_and_split(cmd: str):
    """Quote-aware validate + split into stages on top-level `;`, `&&`, and `|`.

    Pipe handling (same no-new-trust invariant): a pipe is just another stage
    boundary — every stage is independently required to match the allowlist by
    the caller, so `git ... | tail` auto-approves only if BOTH `git ...` and
    `tail` are allowlisted. `cmd | sh` never approves (sh isn't allowlisted).

    Returns the list of stages, or None if the command contains any shell
    construct we refuse to reason about: command substitution (`$(`/backtick,
    even inside double quotes), file redirection (`>`/`<` other than the
    harmless `2>&1`/`>&1` fd-dup), subshells `()`, background/`||` `&`/`|` pairs
    we don't model, newlines, or unbalanced quotes. Metacharacters INSIDE quotes
    are literal text (except `$(`/backtick in double quotes, which the shell
    still expands).
    """
    segments: list[str] = []
    cur: list[str] = []
    in_single = in_double = False
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        nxt = cmd[i + 1] if i + 1 < n else ""
        if in_single:
            if c == "'":
                in_single = False
            cur.append(c)
            i += 1
            continue
        if in_double:
            if c == "`":
                return None
            if c == "$" and nxt == "(":
                return None
            if c == '"':
                in_double = False
            cur.append(c)
            i += 1
            continue
        # outside quotes
        if c == "'":
            in_single = True
            cur.append(c)
            i += 1
            continue
        if c == '"':
            in_double = True
            cur.append(c)
            i += 1
            continue
        if c == "`" or (c == "$" and nxt == "("):
            return None
        if c == "\n":
            return None
        # fd-dup (`2>&1`, `>&2`, ...) is a harmless no-op for our purposes; any
        # OTHER `>`/`<` is file redirection -> refuse.
        if cmd[i:i + 4] in _FD_DUP_4:
            i += 4
            continue
        if cmd[i:i + 3] in _FD_DUP_3:
            i += 3
            continue
        if c in "<>()":
            return None
        if c == "&":
            if nxt == "&":
                segments.append("".join(cur))
                cur = []
                i += 2
                continue
            return None  # single & = background
        if c == "|":
            if nxt == "|":
                return None  # logical-or: don't reason about it
            segments.append("".join(cur))  # pipe stage boundary
            cur = []
            i += 1
            continue
        if c == ";":
            segments.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    if in_single or in_double:
        return None  # unbalanced quotes
    segments.append("".join(cur))
    return segments


def _subst(token: str, env: dict[str, str]) -> str:
    def repl(m: re.Match) -> str:
        name = m.group(1) or m.group(2)
        return env.get(name, m.group(0))
    return _VAR_RE.sub(repl, token)


def _matches(effective: str, prefixes: list[tuple[str, bool]]) -> bool:
    for pref, is_prefix in prefixes:
        if is_prefix:
            if effective == pref or effective.startswith(pref + " "):
                return True
        elif effective == pref:
            return True
    return False


def evaluate(command: str, prefixes: list[tuple[str, bool]]) -> bool:
    """True iff the command is safe to auto-approve.

    Requires: parses cleanly; EVERY real (sub)command matches an existing allow
    prefix; and the command has a feature that defeats Claude Code's static
    matcher and would otherwise prompt — a leading env-var assignment OR more
    than one stage (`;`/`&&`/`|`). A single bare already-allowlisted command
    isn't emitted on (HWW #20: it already passes without us).
    """
    segments = scan_and_split(command)
    if segments is None:
        return False
    env: dict[str, str] = {}
    saw_assignment = False
    real_cmds = 0
    for seg in segments:
        seg = seg.strip()
        if not seg:
            continue
        try:
            tokens = shlex.split(seg)
        except ValueError:
            return False
        if not tokens:
            continue
        i = 0
        while i < len(tokens) and ASSIGN_RE.match(tokens[i]):
            name, _, val = tokens[i].partition("=")
            env[name] = val
            saw_assignment = True
            i += 1
        rest = tokens[i:]
        if not rest:
            continue  # pure-assignment segment
        resolved = [_subst(tok, env) for tok in rest]
        # The command name must be fully resolved — never auto-approve a command
        # whose verb is still an unknown variable (`$CMD -rf /`).
        if "$" in resolved[0]:
            return False
        effective = " ".join(resolved)
        if not _matches(effective, prefixes):
            return False
        real_cmds += 1
    if real_cmds == 0:
        return False
    return saw_assignment or real_cmds > 1


def main() -> None:
    try:
        hook_input = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        abstain()
    if (hook_input.get("tool_name") or hook_input.get("toolName", "")) != "Bash":
        abstain()
    tool_input = hook_input.get("tool_input") or hook_input.get("toolInput", {})
    command = (tool_input or {}).get("command", "") or ""
    if not command.strip():
        abstain()
    prefixes = load_allow_prefixes(settings_paths())
    if not prefixes:
        abstain()
    if evaluate(command, prefixes):
        allow("press1-prevent: matches an existing allowlist rule masked by an "
              "env-var-assignment prefix (no new trust; deny rules still apply)")
    abstain()


if __name__ == "__main__":
    main()
