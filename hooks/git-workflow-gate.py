#!/usr/bin/env python3
"""Git workflow gate for Claude Code hooks — Atomic Git Workflow (slim subset).

Called by Claude Code hooks (PreToolUse, PostToolUse) on the Bash tool to
enforce git workflow rules. Non-git commands exit immediately (fast path).

The commands are found by `lib/shell_commands.py`, which reads the string the way the
shell does: `git -C <dir> commit`, `/usr/bin/git commit`, `bash -c '...'` and a call on
the next line are checked, each in the folder it acts on, and a commit message, a
heredoc or a grep pattern that only mentions git is left alone.

Gates:
  Gate 0  — `cd <dir> && git ...` chain detection (PreToolUse)
  Gate 1  — Pre-commit (branch-not-main, commit-msg format)
  Gate 1b — Post-commit (unpushed-commits info nag)
  Gate 2  — Pre-push (rebase-required, frozen-branch on merged PR, force-push warn)
  Gate 3  — Pre-checkout (dirty-tree deny on branch switch)
  Gate 5  — Post-push (PR-existence nag)
  Gate 6  — Session-start (stale merged-branches digest, info nag)

Configuration:
  - Per-repo `.commit-types` file at the repo root overrides ALLOWED_COMMIT_TYPES
    (one type per line, # comments ignored)

Fail-closed: any unhandled exception produces a deny response, never silently passes.
Hook input that isn't the expected shape holds no command to check, so it is ignored.

Exit codes:
  0 = always (Claude Code parses stdout JSON on exit 0)
  stdout JSON with permissionDecision: "deny" = block the tool call
  no stdout = allow the tool call

Implements:
  Mechanism #1  — Discover and derive (paired with mechanism_commit_push_pr_atomic)
  Mechanism #11 — One branch, one scope (commit-on-main + frozen-branch + branch verify)
  Mechanism #17 — Structural checks use hooks, not behavioral rules

See https://github.com/christophecapel/claude-mechanisms

Extracted from myOS scripts/git-workflow-gate.py (~/myOS) — slim subset for
public toolkit use. The full myOS gate adds Linear / spec-doc / memory-index /
session-start / session-end / blocked-remotes / owner-pattern / cross-repo
checks that are myOS-specific.
"""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
try:
    from shell_commands import TooComplex, cd_then_git, git_calls
except ImportError:  # this hook was copied without lib/; main() says so
    cd_then_git = git_calls = None
    TooComplex = ValueError

# --- Configuration ---

# Generic Conventional-Commits-ish set. Per-repo `.commit-types` overrides.
ALLOWED_COMMIT_TYPES = {
    "fix", "refactor", "docs", "feat", "chore", "archive",
    "test", "style", "perf", "ci", "build", "revert",
}

SUBPROCESS_TIMEOUT = 5  # seconds per git/gh call


def get_allowed_commit_types(repo_root):
    """Get allowed commit types, checking for a repo-level .commit-types override.

    If <repo_root>/.commit-types exists, reads one type per line (ignoring blanks
    and # comments). Otherwise falls back to ALLOWED_COMMIT_TYPES.
    """
    commit_types_file = Path(repo_root) / ".commit-types"
    if commit_types_file.exists():
        try:
            types = set()
            for line in commit_types_file.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    types.add(line)
            if types:
                return types
        except OSError:
            pass
    return ALLOWED_COMMIT_TYPES


# --- Helpers ---

def run(cmd, cwd=None, timeout=SUBPROCESS_TIMEOUT):
    """Run a command, return CompletedProcess. Never raises on failure."""
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, cwd=cwd, timeout=timeout
        )
    except (subprocess.TimeoutExpired, OSError, ValueError) as e:
        class FakeResult:
            stdout = ""
            stderr = str(e)
            returncode = 1
        return FakeResult()


def get_repo_name(cwd):
    """Derive repo name from cwd (e.g., /Users/me/myproject -> myproject)."""
    path = Path(cwd)
    for parent in [path] + list(path.parents):
        if (parent / ".git").exists():
            return parent.name
    return path.name


def get_repo_root(cwd):
    """Find the git repo root from cwd."""
    result = run(["git", "rev-parse", "--show-toplevel"], cwd=cwd)
    if result.returncode == 0:
        return result.stdout.strip()
    return cwd


def get_current_branch(cwd):
    """Get current branch name."""
    result = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd)
    return result.stdout.strip() if result.returncode == 0 else ""


# --- Response shapers ---

def deny(reason):
    """Output deny JSON and exit."""
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }))
    sys.exit(0)


_WARNINGS = []


def warn_later(message):
    """Keep a warning until every command in the call is checked: a later one may be denied."""
    _WARNINGS.append(message)


def warn(message):
    """Output warning via additionalContext (non-blocking)."""
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": message,
        }
    }))
    sys.exit(0)


def info(message, event_name="PostToolUse"):
    """Output informational additionalContext (non-blocking)."""
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "additionalContext": message,
        }
    }))
    sys.exit(0)


def allow():
    """Allow silently (no output)."""
    sys.exit(0)


# --- Parsers ---

# `cd <dir> && git ...` or with `;`, written plainly: denied. The other ways to move first
# (pushd, `cd` on a line of its own, `cd $(...)`...) are often normal work: warned about.
_PLAIN_CD_CHAIN = re.compile(
    r"\bcd\s+\S+(?:\s*(?:&&|;)\s*[^&;\n]+?)*?\s*(?:&&|;)\s*git\b(?!\s+-C)[^\n;]*")


def detect_cd_git_chain(command_str):
    """Detect a `cd <dir>` followed by a bare `git ...` in one command.

    Chained `cd` leaks shell state and has caused wrong-directory commits.
    Use `git -C <dir> ...` or the Bash tool's `cwd` parameter instead.
    Returns a short form of the pair if found, else None.
    """
    if not re.search(r"\b(?:cd|pushd)\b", command_str):
        return None
    return cd_then_git(command_str)


def extract_git_commands(command_str):
    """The text of each git command in a shell command, without git's own options
    (`git -C /repo commit` reads as `git commit`)."""
    return [call.text for call in git_calls(command_str, os.getcwd())]


_HEREDOC_BODY_RE = re.compile(r"<<-?\s*[\\'\"]?(\w+)[^\n]*\n(.*)", re.DOTALL)


def _heredoc_first_line(text):
    """The first non-empty line of the first heredoc in `text`, or None."""
    m = _HEREDOC_BODY_RE.search(text)
    for line in m.group(2).split("\n") if m else []:
        if line.strip() == m.group(1):
            return None
        if line.strip():
            return line.strip()
    return None


def _split_words(git_cmd):
    try:
        return shlex.split(git_cmd)
    except ValueError:  # quotes that don't balance
        return git_cmd.split()


def parse_commit_message(git_cmd):
    """The subject line given in a git commit command, or None when there is none to
    read: no -m, a file, or a message the shell only fills in later."""
    words = _split_words(git_cmd)
    value = None
    for i, word in enumerate(words):
        if word == "--":
            break
        if word == "--message" or re.match(r"^-[a-zA-Z]*m$", word):
            value = words[i + 1] if i + 1 < len(words) else None
            break
        attached = re.match(r"^(?:--message=|-a?m)(.+)", word, re.DOTALL)
        if attached:
            value = attached.group(1)
            break
    if not value or not value.strip():
        return None
    if value.lstrip().startswith(("$", "`")):  # "$(cat <<'EOF' ...)", or a variable
        return _heredoc_first_line(value)
    return value.strip().split("\n")[0].strip()


def parse_push_remote(git_cmd):
    """Extract the remote name from a git push command. Returns None if not specified."""
    parts = git_cmd.split()
    i = 1
    if i < len(parts) and parts[i] == "push":
        i += 1
    else:
        return None
    while i < len(parts) and parts[i].startswith("-"):
        flag = parts[i]
        if flag in ("--repo", "--push-option", "-o", "--signed"):
            i += 2
            continue
        i += 1
    if i < len(parts) and not parts[i].startswith("-"):
        return parts[i]
    return None


def is_file_restore(git_cmd):
    """Check if a git checkout/switch/restore command is a file restore (not branch switch).

    Returns True for:
      git checkout -- <file>       (file restore)
      git checkout HEAD -- <file>  (file restore with ref)
      git restore <file>           (explicit restore command)
      git restore --staged <file>  (unstage)
    Returns False for:
      git checkout <branch>        (branch switch)
      git checkout -b <branch>     (branch creation)
      git switch <branch>          (branch switch)
    """
    parts = git_cmd.split()
    if len(parts) < 2:
        return False
    if parts[1] == "restore":
        return True
    if "--" in parts:
        return True
    return False


def creates_branch(words):
    """True for `git checkout -b` and `git switch -c`: dirty work may move to a new branch."""
    return any(word in ("-b", "-B", "-c", "-C") for word in words)


def switches_to(call):
    """The branch a `git checkout` or `git switch` leaves the folder on, when that is sure:
    a new branch that doesn't exist yet, or an existing one. None otherwise."""
    if is_file_restore(call.text):
        return None
    create = next((i for i, a in enumerate(call.args) if a in ("-b", "-B", "-c", "-C")), None)
    if create is not None:
        name = call.args[create + 1] if create + 1 < len(call.args) else None
    else:
        name = next((a for a in call.args if not a.startswith("-")), None)
    if not name:
        return None
    exists = run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{name}"],
                 cwd=str(call.folder)).returncode == 0
    must_exist = create is None
    if exists == must_exist or (create is not None and call.args[create] in ("-B", "-C")):
        return name
    return None


# --- Gates ---

def gate_pre_checkout(git_cmd, cwd):
    """Gate 3: Pre-Checkout dirty-tree deny.

    Branch switching with modified or staged tracked files silently carries
    those changes onto the target branch, and in-progress edits get swept along.
    A warning was not enough to stop it, so this denies (mechanism #17).

    Skips (silent allow):
      - File-restoration forms (via `is_file_restore()`):
          git checkout -- <path> / git checkout <ref> -- <path> / git restore <path>
      - New-branch creation: `-c`/`-C` (git switch) / `-b`/`-B` (git checkout)
        — those legitimately move dirty work to a new branch
      - Untracked-only working tree: untracked files don't travel on switch
    """
    if is_file_restore(git_cmd):
        return

    if creates_branch(git_cmd.split()):
        return

    repo_root = get_repo_root(cwd)
    result = run(["git", "status", "--porcelain"], cwd=repo_root)
    if result.returncode != 0:
        return

    tracked_dirty = [
        line for line in result.stdout.splitlines()
        if line and not line.startswith("??")
    ]
    if not tracked_dirty:
        return

    file_count = len(tracked_dirty)
    sample = ", ".join(line[3:] for line in tracked_dirty[:3])
    if file_count > 3:
        sample += f", and {file_count - 3} more"

    deny(
        f"Uncommitted changes ({file_count} file(s): {sample}). "
        f"Switching branches carries these onto the target branch and can sweep "
        f"in-progress edits silently. Commit or stash before switching: "
        f"`git stash push -m '<message>'` or `git add -A && git commit -m '<type>: <message>'`."
    )


def gate_pre_commit(git_cmd, cwd, branch=None):
    """Gate 1: Pre-Commit checks (branch-not-main + commit-msg format). `branch` is set
    when an earlier command in the same call switches to it. Denies, or returns."""
    branch = branch or get_current_branch(cwd)
    repo_root = get_repo_root(cwd)

    # BLOCK: commit on main
    if branch in ("main", "master"):
        deny(
            "Cannot commit to main. Create a branch first: "
            "`git checkout -b <type>/<description>`"
        )

    # WARN: amend
    if "--amend" in _split_words(git_cmd):
        warn_later("Amending previous commit. Verify this is intentional and not destroying prior work.")
        return

    # BLOCK: commit message format
    allowed_types = get_allowed_commit_types(repo_root)
    message = parse_commit_message(git_cmd)
    if message:
        match = re.match(r'^(\w+)(?:\([^)]*\))?:\s+\S', message)
        if not match:
            deny(
                f"Commit message format invalid: '{message[:60]}...'. "
                f"Required format: '<type>: <description>'. "
                f"Allowed types: {', '.join(sorted(allowed_types))}"
            )
        commit_type = match.group(1)
        if commit_type not in allowed_types:
            deny(
                f"Unknown commit type '{commit_type}'. "
                f"Allowed types: {', '.join(sorted(allowed_types))}"
            )


def gate_pre_push(git_cmd, cwd, branch=None):
    """Gate 2: Pre-Push checks (rebase-required + frozen-branch + force-push warn).
    `branch` is set when an earlier command in the same call switches to it.
    Denies, or returns.
    """
    branch = branch or get_current_branch(cwd)
    repo_root = get_repo_root(cwd)

    # WARN: force push
    if any(re.match(r"--force|-[a-zA-Z]*f", word) for word in _split_words(git_cmd)):
        warn_later("Force push detected. Verify this is intentional.")
        return

    # BLOCK: branch behind origin/main (needs rebase)
    run(["git", "fetch", "origin", "main"], cwd=repo_root, timeout=10)
    result = run(["git", "rev-list", "--count", "HEAD..origin/main"], cwd=repo_root)
    if result.returncode == 0:
        try:
            behind = int(result.stdout.strip() or "0")
        except ValueError:
            behind = 0
        if behind > 0:
            deny(
                f"Branch is behind origin/main by {behind} commit(s). "
                f"Run: `git fetch origin main && git rebase origin/main` then retry push."
            )

    # BLOCK: branch has a merged PR (pushing to dead branch — frozen scope)
    if branch and branch not in ("main", "master"):
        result = run(
            ["gh", "pr", "list", "--head", branch, "--state", "merged", "--json", "url"],
            cwd=repo_root,
        )
        if result.returncode == 0 and result.stdout.strip() not in ("", "[]"):
            deny(
                f"Branch '{branch}' already has a merged PR. "
                f"Create a new branch: `git checkout main && git pull --rebase && "
                f"git checkout -b <new-branch>`"
            )


def gate_post_commit(git_cmd, cwd):
    """Gate 1b: Post-Commit informational reminder.

    After a successful git commit, checks if the branch has unpushed commits
    and reminds to push + create PR. Excludes --amend commits.
    """
    if "--amend" in _split_words(git_cmd):
        return

    repo_root = get_repo_root(cwd)
    branch = get_current_branch(cwd)

    if not branch or branch in ("main", "master"):
        return

    # Check if remote tracking branch exists
    verify_result = run(
        ["git", "rev-parse", "--verify", f"origin/{branch}"],
        cwd=repo_root,
    )

    if verify_result.returncode != 0:
        # No remote tracking branch — all commits are unpushed (new branch)
        info(
            f"POST-COMMIT: Unpushed commits on '{branch}' (no remote tracking branch). "
            f"Remote is source of truth.\n"
            f"Run: `git push origin {branch}`, then create PR with `gh pr create`."
        )
        return

    # Remote exists — check for unpushed commits
    log_result = run(
        ["git", "log", f"origin/{branch}..HEAD", "--oneline"],
        cwd=repo_root,
    )
    if log_result.returncode == 0 and log_result.stdout.strip():
        count = len(log_result.stdout.strip().splitlines())
        info(
            f"POST-COMMIT: {count} unpushed commit(s) on '{branch}'. "
            f"Remote is source of truth.\n"
            f"Run: `git push origin {branch}`, then create PR with `gh pr create`."
        )


def gate_session_start_stale_branches(cwd):
    """Gate 6: SessionStart — list local merged branches awaiting cleanup.

    Scans `git branch --merged main` for the current repo, then for each
    candidate checks `gh pr list --head <branch> --state merged` to confirm
    the branch's PR has merged on GitHub. Emits a single info-nag listing
    cleanup commands. Fires once per Claude Code session via the
    SessionStart hook event.

    Behavior:
      - Caps inspection at 20 branches (avoid scaling issues in large repos)
      - Skips main / master from candidate list
      - Silent on pass (HWW #20) — no merged branches found, no output
      - Info-only — never auto-deletes (HWW #18: safest path first)

    Slim subset for v0.6.0: drops Linear / daily-plan / bot-issues /
    repo-pair-drift / error-audit-triage digests (myOS-specific).
    """
    repo_root = get_repo_root(cwd)

    # List local branches reachable from main
    result = run(
        ["git", "branch", "--merged", "main", "--format=%(refname:short)"],
        cwd=repo_root,
    )
    if result.returncode != 0:
        return  # Not a git repo, no main branch, or other error

    candidates = [
        line.strip() for line in result.stdout.splitlines()
        if line.strip() and line.strip() not in ("main", "master")
    ][:20]

    if not candidates:
        return

    # For each candidate, check whether a merged PR exists on GitHub
    merged = []
    for branch in candidates:
        pr_result = run(
            ["gh", "pr", "list", "--head", branch, "--state", "merged",
             "--limit", "1", "--json", "number"],
            cwd=repo_root,
        )
        if pr_result.returncode == 0 and pr_result.stdout.strip() not in ("", "[]"):
            merged.append(branch)

    if not merged:
        return

    count = len(merged)
    cleanup_cmds = "\n  ".join(f"git branch -d {b}" for b in merged[:5])
    if count > 5:
        cleanup_cmds += f"\n  # ... and {count - 5} more"

    info(
        f"STALE BRANCHES: {count} merged branch(es) awaiting cleanup in this repo. "
        f"Run:\n  {cleanup_cmds}\n"
        f"Reflog preserves recovery (~90d).",
        event_name="SessionStart",
    )


def gate_post_push(git_cmd, cwd):
    """Gate 5: Post-Push informational checks (PR-existence only — slim subset).

    Drops changelog / session-learnings / memory-index / spec-doc checks
    (all myOS-specific) — they ship in the full myOS gate, not here.
    """
    repo_root = get_repo_root(cwd)
    branch = get_current_branch(cwd)

    if branch in ("main", "master"):
        info("Pushed to main.")
        return

    # Check if PR exists
    result = run(
        ["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "url"],
        cwd=repo_root,
    )
    if result.returncode == 0 and result.stdout.strip() in ("", "[]"):
        info(
            f"ACTION REQUIRED: No PR for branch '{branch}'. "
            f"Create one now with `gh pr create`."
        )
    else:
        allow()


# --- Main dispatch ---

def check_git_calls(calls):
    """Pre-check every git command of one Bash call, each in the folder it acts on.

    Nothing has run yet, so what an earlier command in the call will change (the branch,
    uncommitted files) is carried along instead of read from the repo."""
    switched, saved = {}, set()  # by folder: the branch switched to; commit or stash ran
    for call in calls:
        gated = call.sub in ("commit", "push") or (
            call.sub in ("checkout", "switch") and not is_file_restore(call.text))
        if call.folder is None:
            if gated and not creates_branch(call.args):
                warn_later(
                    f"Not checked: the folder of this `git {call.sub}` comes from a variable or a "
                    f"command this gate can't read. With the folder written out it is checked: "
                    f"`git -C /full/path {call.sub} ...`."
                )
            continue
        folder = str(call.folder)
        if call.sub == "commit":
            gate_pre_commit(call.text, folder, switched.get(folder))
            saved.add(folder)
        elif call.sub == "stash" and (call.args[:1] or ["push"])[0] in ("push", "save", "-m", "-u"):
            saved.add(folder)
        elif call.sub == "push":
            gate_pre_push(call.text, folder, switched.get(folder))
        elif gated:
            if folder not in saved:
                gate_pre_checkout(call.text, folder)
            switched[folder] = switches_to(call) or switched.get(folder)
    if _WARNINGS:
        warn("\n".join(_WARNINGS))


def read_input():
    """The hook input as a dict; {} for anything else (`[]`, `null`, broken JSON)."""
    try:
        hook_input = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return {}
    return hook_input if isinstance(hook_input, dict) else {}


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    hook_input = read_input()

    cwd = hook_input.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        cwd = os.getcwd()

    # SessionStart mode has no tool_name, so handle it before the Bash check
    if mode == "--session-start":
        gate_session_start_stale_branches(cwd)
        allow()

    # PreToolUse and PostToolUse: only care about Bash tool
    if (hook_input.get("tool_name") or hook_input.get("toolName", "")) != "Bash":
        allow()

    tool_input = hook_input.get("tool_input") or hook_input.get("toolInput", {})
    command = tool_input.get("command") if isinstance(tool_input, dict) else None

    # Fast path: no git command can be in this string (`g\\it` and `g''it` are git too)
    if not isinstance(command, str) or "git" not in re.sub(r"[\\'\"\n]", "", command):
        allow()

    if git_calls is None:
        if mode == "--pre-tool-use":
            deny(
                "git-workflow-gate can't check this command: lib/shell_commands.py is missing. "
                "Copy it from claude-mechanisms-tools to the lib/ folder beside hooks/, or into "
                "the same folder as this hook."
            )
        allow()

    try:
        calls = git_calls(command, cwd)
    except TooComplex as e:
        if mode == "--pre-tool-use":
            warn(f"git-workflow-gate didn't check this command: {e}. Run its git commands on their own.")
        allow()

    # Gate 0: BLOCK `cd <dir> && git ...` chains (PreToolUse only)
    if mode == "--pre-tool-use":
        offender = detect_cd_git_chain(command)
        if offender:
            (deny if _PLAIN_CD_CHAIN.search(command) else warn_later)(
                f"Do not chain `cd <dir> && git ...`. Found: `{offender}`. "
                f"Use `git -C <dir> ...` or the Bash tool's `cwd` parameter "
                f"instead. Chained `cd` leaks shell state and has caused "
                f"wrong-directory commits."
            )
        check_git_calls(calls)  # denies or warns (exits), or returns

    elif mode == "--post-tool-use":
        for call in calls:
            if call.folder is None:
                continue
            if call.sub == "commit":
                gate_post_commit(call.text, str(call.folder))
            elif call.sub == "push":
                gate_post_push(call.text, str(call.folder))

    allow()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # Fail-closed: output deny JSON on any exception
        sys.stderr.write(f"git-workflow-gate error: {e}\n")
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": f"Gate script error: {e}. Fix before proceeding.",
            }
        }))
        sys.exit(0)
