# Installation

Three install paths. Pick the one that matches how you already use Claude Code.

## Option 1: Install as a Claude Code plugin (one-liner)

```bash
git clone https://github.com/christophecapel/claude-mechanisms-tools.git ~/.claude/plugins/claude-mechanisms-tools
```

Skills (`/check`, `/press1-check`, `/plan-archive`, `/error-audit`) auto-discover from the plugin path. The hooks need one extra step each:

```bash
~/.claude/plugins/claude-mechanisms-tools/hooks/install-hook.sh                       # worktree-edit-gate (v0.1)
~/.claude/plugins/claude-mechanisms-tools/hooks/install-plan-review-gate.sh           # plan-review-gate Phase 1 + Phase 2 (v0.2)
~/.claude/plugins/claude-mechanisms-tools/hooks/install-feedback-memory-gate.sh       # feedback-memory-gate (v0.4)
~/.claude/plugins/claude-mechanisms-tools/hooks/install-git-workflow-gate.sh          # git-workflow-gate 7 gates (v0.5 + Gate 3 in v0.5.1 + Gate 6 in v0.6.0)
~/.claude/plugins/claude-mechanisms-tools/hooks/install-press1-prevent-gate.sh        # press1-prevent-gate (v1.1, reads only since v1.2)
```

All install scripts idempotently add their hook matchers to `~/.claude/settings.json`. Re-runs are safe.

## Option 2: Clone and pick what you want

```bash
git clone https://github.com/christophecapel/claude-mechanisms-tools.git
```

Symlink or copy whatever you want into `~/.claude/skills/` or `~/.claude/commands/`. Three tools share code in [`lib/`](lib/): keep that folder beside `hooks/` and `skills/`, or wire the hooks from the clone.

## Option 3: Copy individual tool

Browse [`skills/`](skills/) or [`hooks/`](hooks/), open the file you want, and copy it into your local config:

- `skills/check/check.md` → `~/.claude/commands/check.md`
- `skills/press1-check/SKILL.md` → `~/.claude/skills/press1-check/SKILL.md`
- `skills/plan-archive/SKILL.md` → `~/.claude/skills/plan-archive/SKILL.md`
- `hooks/worktree-edit-gate.py` → wire as a `PreToolUse` hook (see [Hooks](#hooks-setup) below)
- `hooks/plan-review-gate.py` + `lib/plan_files_lib.py` + `lib/shell_commands.py` → wire as two `PreToolUse` hooks (Phase 1 on `ExitPlanMode`, Phase 2 on `Bash`)
- `hooks/feedback-memory-gate.py` → wire as a `PostToolUse` hook on `Write`
- `hooks/git-workflow-gate.py` + `lib/shell_commands.py` → wire as TWO hooks: `PreToolUse` on `Bash` (with `--pre-tool-use` mode arg) and `PostToolUse` on `Bash` (with `--post-tool-use` mode arg)
- `hooks/press1-prevent-gate.py` → wire as a `PreToolUse` hook on `Bash`; it needs no other file

A hook looks for its `lib/` files in the `lib/` folder beside its own folder (`~/.claude/hooks/x.py` uses `~/.claude/lib/`), then in its own folder.

## Upgrading to v1.2

v1.2.0 fixes security problems in `press1-prevent-gate` and `/press1-check`. See the [changelog](CHANGELOG.md).

- **Cloned the repo:** `git -C ~/.claude/plugins/claude-mechanisms-tools pull`. The hook paths are the same, so there is no installer to run again.
- **Copied single files:** copy the hook again, and add `lib/shell_commands.py` for `git-workflow-gate.py` and `plan-review-gate.py`.
- **What you will notice:** `press1-prevent-gate` approves reads only, so `git commit`, `git push` and other writes go to the normal prompt.
- **Look at your allow rules once:** if you added rules because `/press1-check` called them safe, remove the ones in `~/.claude/settings.json` that name a shell, an interpreter or a program that runs others (`bash`, `python3`, `xargs`, `env`, `find` and similar).

## Hooks setup

The `worktree-edit-gate.py` hook needs to be wired into `~/.claude/settings.json` as a `PreToolUse` matcher for `Edit | Write | MultiEdit | NotebookEdit`. The included `install-hook.sh` does this idempotently:

```bash
~/.claude/plugins/claude-mechanisms-tools/hooks/install-hook.sh
```

Or wire it manually — add this entry under `hooks.PreToolUse`:

```json
{
  "matcher": "Edit|Write|MultiEdit|NotebookEdit",
  "hooks": [
    {
      "type": "command",
      "command": "python3 ~/.claude/plugins/claude-mechanisms-tools/hooks/worktree-edit-gate.py"
    }
  ]
}
```

The hook is silent on pass (Mechanism [#20](https://github.com/christophecapel/claude-mechanisms/blob/main/mechanisms/20-hooks-silent-on-pass.md)). It only emits an `additionalContext` warning when an absolute-path edit would land outside the active worktree.

### feedback-memory-gate (v0.4)

PostToolUse on `Write` matcher. The included `install-feedback-memory-gate.sh` wires it idempotently:

```bash
~/.claude/plugins/claude-mechanisms-tools/hooks/install-feedback-memory-gate.sh
```

Or manually — add this entry under `hooks.PostToolUse`:

```json
{
  "matcher": "Write",
  "hooks": [
    {
      "type": "command",
      "command": "python3 ~/.claude/plugins/claude-mechanisms-tools/hooks/feedback-memory-gate.py"
    }
  ]
}
```

The hook fast-paths to silent on non-feedback-memory writes. It only emits an `additionalContext` nudge when a `claude-memory/feedback_*.md` file describes a bug (matched against bug-indicator keywords) without a `**Linear:** CC-NN` reference.

### git-workflow-gate (v0.5)

Two PreToolUse + PostToolUse entries on `Bash` matcher. The included `install-git-workflow-gate.sh` wires both idempotently:

```bash
~/.claude/plugins/claude-mechanisms-tools/hooks/install-git-workflow-gate.sh
```

Or manually — add these two entries:

```json
{
  "PreToolUse": [{
    "matcher": "Bash",
    "hooks": [{
      "type": "command",
      "command": "python3 ~/.claude/plugins/claude-mechanisms-tools/hooks/git-workflow-gate.py --pre-tool-use"
    }]
  }],
  "PostToolUse": [{
    "matcher": "Bash",
    "hooks": [{
      "type": "command",
      "command": "python3 ~/.claude/plugins/claude-mechanisms-tools/hooks/git-workflow-gate.py --post-tool-use"
    }]
  }]
}
```

The gate is silent on pass. It checks each git command in the folder it acts on (`git -C <dir>`, `bash -c` and chains included), and leaves text that only mentions git alone. It emits when:
- `cd <dir> && git ...` chain detected (deny — use `git -C` instead)
- Commit attempted on `main`/`master` (deny — branch first)
- Commit message format invalid or unknown type (deny — fix the message)
- Push attempted while behind `origin/main` (deny — rebase first)
- Push attempted to a branch with a merged PR (deny — frozen scope, new branch)
- Branch switch attempted with dirty tracked-file changes (deny — commit/stash first; v0.5.1, skips file-restore + new-branch creation)
- Session starts in a repo with merged feature branches awaiting cleanup (info nag; v0.6.0, lists `git branch -d <name>` cleanup commands; capped at 20)
- `--force` push (warn)
- Commit succeeded but unpushed (info nag — push + open PR)
- Push succeeded but no PR exists (info nag — open PR)

**Per-repo override**: drop a `.commit-types` file at the repo root with one type per line to extend or replace the default `ALLOWED_COMMIT_TYPES`. Default set: `fix`, `refactor`, `docs`, `feat`, `chore`, `archive`, `test`, `style`, `perf`, `ci`, `build`, `revert`.

### press1-prevent-gate (v1.1, reads only since v1.2)

PreToolUse on `Bash` matcher. The included `install-press1-prevent-gate.sh` wires it idempotently:

```bash
~/.claude/plugins/claude-mechanisms-tools/hooks/install-press1-prevent-gate.sh
```

Or manually, add this entry under `hooks.PreToolUse`:

```json
{
  "matcher": "Bash",
  "hooks": [
    {
      "type": "command",
      "command": "python3 ~/.claude/plugins/claude-mechanisms-tools/hooks/press1-prevent-gate.py"
    }
  ]
}
```

It approves a line only when it can read all of it, every command in it is a known read, and each one matches a `Bash(...)` rule you already have. For everything else it says nothing and the normal prompt appears. Git in another folder (`cd <dir> && git status`) also needs `Bash(git -C:*)` or `Bash(git:*)`.

### plan-review-gate (v0.2)

Two PreToolUse entries — Phase 1 on `ExitPlanMode`, Phase 2 on `Bash` (matches `gh pr create`). The included `install-plan-review-gate.sh` wires both idempotently:

```bash
~/.claude/plugins/claude-mechanisms-tools/hooks/install-plan-review-gate.sh
```

Or manually — add these two entries under `hooks.PreToolUse`:

```json
{
  "matcher": "ExitPlanMode",
  "hooks": [
    {
      "type": "command",
      "command": "python3 ~/.claude/plugins/claude-mechanisms-tools/hooks/plan-review-gate.py"
    }
  ]
},
{
  "matcher": "Bash",
  "hooks": [
    {
      "type": "command",
      "command": "python3 ~/.claude/plugins/claude-mechanisms-tools/hooks/plan-review-gate.py --mode=pre-pr"
    }
  ]
}
```

Optional configuration via env vars (see also `lib/plan_files_lib.py` and `skills/plan-archive/SKILL.md`):

| Env var | Purpose | Default |
|---|---|---|
| `CLAUDE_PLAN_REPO_PREFIXES` | Path prefixes treated as repo-relative when matching plan files to PR diffs | auto-detect via `git rev-parse --show-toplevel` |
| `CLAUDE_PLAN_PR_URL_TEMPLATE` | GitHub PR URL template with `{number}` placeholder | auto-detect from `git remote get-url origin` |

## Customization

These tools are opinionated. They reflect how one person works with Claude Code. Fork the repo, remove what doesn't fit, add your own. Each tool's `mechanism_ids:` in `tools.yaml` should reference a real mechanism in [`claude-mechanisms`](https://github.com/christophecapel/claude-mechanisms) — that's the cross-link discipline.
