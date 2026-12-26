# Changelog

All notable changes to `claude-mechanisms-tools` are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [v1.2.0] - 2026-12-26 - Security: hooks that read the command

**Upgrade if you use `press1-prevent-gate` or `/press1-check`.** Before this version the first could be made to approve a command it had not checked, and the second called rules safe that let any program run.

9 distinct tools, 313 tests.

### Security

- **`press1-prevent-gate` could approve a hidden second command.** It split the command loosely and trusted the pieces, so quoting could hide a second command from the check, and that command then ran without a prompt. It also didn't look at options, so an allowlisted read could be given one that writes a file. It could also approve a `gh api` call to a host other than GitHub. Affected: v1.1.0. Not affected: anyone who never installed this hook. `deny` rules kept working throughout.
- **`/press1-check` called unsafe rules "SAFE TO ADD".** Every command that matched no danger pattern was LOW, including shells and interpreters such as `bash` and `python3`, and `eval`, `xargs`, `env` and `find`. An allow rule for one of those lets any program run without a prompt. Affected: v0.1.0 to v1.1.0. **If you added rules on its advice, look through the `Bash(...)` entries in `~/.claude/settings.json` and remove the ones that name such a program.** The new version does not remove them for you.

### Changed

- **`/press1-check` calls a command LOW only when it is on a short list of known reads.** A command it doesn't know is MEDIUM, and one that can run other programs is HIGH. `jq` is MEDIUM: `jq -n env` prints the environment, tokens included. Each suggestion now ends with the reason in a few words. The flags, the layout and the pending file are the same; expect far fewer LOW suggestions.
- **You will see more prompts from `press1-prevent-gate`. This is on purpose.** It now approves reads only (`git status`, `git log`, `ls`, `grep`, `gh pr view` and similar). `git add`, `git commit`, `git push`, `gh pr create` and every other write go to Claude Code's normal prompt, even when your allowlist covers them. Why: an approver that skips the prompt has to be right every time, and a mistake about a read costs far less than a mistake about a write.
  - It approves a line only when it can read all of it, every command in it is a known read, every option is on that command's list by exact name, and each one matches a rule you already have. Anything else gets no answer from the hook, so the normal prompt appears.
  - Every `%` in a commit format must be directly followed by a listed placeholder (one that checks signatures starts gpg; `%%` is refused, `%x25` prints a percent sign). `gh` takes a repo only as owner/name or a https://github.com/ link, and any word that reads as another host's address gets the prompt. So does an option value that starts with a dash. A jq filter that prints the environment gets the prompt.
  - One limit: a repo's own git settings can start a program on a plain `git diff`, `git log -p` or `git status`. That comes with your allow rule for git, not with this hook.
  - Git in another folder (`cd <dir> && git status`, `GIT_DIR=...`) also needs a rule that allows git in any folder: `Bash(git -C:*)` or `Bash(git:*)`.
- **`git-workflow-gate` sees the commands it used to miss.** `git -C <dir> commit`, `/usr/bin/git push`, `bash -c '...'`, variables in front, chains and new lines are checked, each in the folder the command acts on. Every command in a chain is checked, not only the first commit or push. The seven gates are the same.
  - When the folder comes from something the gate can't read (`for r in a b; do git -C "$r" push; done`), it warns that the call wasn't checked and lets it run.
  - The message format is now also checked for `git commit -am "..."`, `--message=` and `-F -` with a heredoc. `git commit -am wip`, `git commit -mwip` and `git commit -m wip --no-verify` used to pass and are now denied.
  - `cd <dir> && git ...` is still denied. Other ways to move first used to pass unseen and now get a warning: `pushd <dir>; git status`, `cd <dir>` on a line of its own before git, `cd $(...) && git ...`, `cd <dir> || exit 1; git ...`, a quoted folder with a space, and a variable in front of git. A commit or push after one of them is checked in the folder it acts on, so a commit on main is denied. The exception is a folder that comes from a substitution, as in `cd $(echo <dir>) && git commit`: the gate can't work it out, so even a commit on main only gets a warning.
  - Text piped into a shell is read too: `echo '...' | bash`, `cat <<E | bash` and `cat <<E | tee f | bash`. Known limit: text that another program changes on the way (`sed`, `base64`) isn't.
  - A command longer than 100,000 characters or nested more than 50 levels deep isn't checked; the gate says so.
- **`git-workflow-gate` leaves text alone.** Commit messages, heredocs, quoted text and grep patterns that only mention git no longer set it off.
- **`plan-review-gate`** finds `gh pr create` the same way in pre-PR mode, and compares the plan with the diff of the folder the command runs in.

### Added

- **`lib/shell_commands.py`**: the shared reader both gates use. Stdlib only.
- **`tests/test_audit_permissions.py`**: `/press1-check` had no tests in this repo.
- **`tests/test_shell_commands.py`**, and a fuzz test for `press1-prevent-gate` that runs what the hook approves: in bash and zsh, failing if a hidden command runs, and in a real git repo with mixed-up options, failing if a file changes or another program starts. `gh` runs behind a stand-in proxy with a made-up token, failing if it asks for a host other than GitHub's, and its option lists are compared with its help text. CI now runs both suites; the `press1-prevent-gate` suite was missing from CI before.

### Fixed

- Hook input of an unexpected shape (`[]`, `null`, a string where an object belongs) no longer crashes `press1-prevent-gate`, `git-workflow-gate` or `plan-review-gate`. The same goes for a settings file of an unexpected shape.

### How to upgrade

- **Cloned the repo:** `git -C ~/.claude/plugins/claude-mechanisms-tools pull`. The hook paths are the same, so there is no installer to run again.
- **Copied single files:** copy the hook again. `git-workflow-gate.py` and `plan-review-gate.py` now also need `lib/shell_commands.py`, in a `lib/` folder beside `hooks/` or in the same folder as the hook. If it is missing, the hook says so.
- **Can't upgrade now:** remove the `press1-prevent-gate.py` entry from `~/.claude/settings.json`. You get the normal prompts back.

Tool names, install paths, hook commands and output formats are unchanged. Implements mechanism [#17](https://github.com/christophecapel/claude-mechanisms/blob/main/mechanisms/17-structural-checks-use-hooks.md) (structural checks use hooks).

## [v1.1.0] — 2026-06-13 — Permission friction: press1-prevent-gate

The prevention companion to `/press1-check` (audit → prevent). 9 distinct tools, 254 tests.

### Added

- **`hooks/press1-prevent-gate.py`** — PreToolUse hook on `Bash`. Emits `permissionDecision: "allow"` when, after stripping a leading env-var-assignment prefix (`WT=...; git -C "$WT" ...`) and splitting on `;`/`&&`/`|`, **every** stage already matches a `Bash(...)` rule in the user's settings allowlist. Closes the gap where Claude Code's deterministic prefix matcher prompts on a command it would otherwise allow but for the leading assignment masking it.
  - **No new trust** — re-applies only existing allow rules. Claude Code precedence is `deny > ask > defer > allow`, so it can never bypass a deny rule or a deny-class gate (e.g. branch protection). Silent abstain on any uncertainty (`$(`/backtick, pipe-to-non-allowlisted, file redirection, `||`/background `&`, unresolved command verb, parse failure).
  - Implements mechanisms [#17](https://github.com/christophecapel/claude-mechanisms/blob/main/mechanisms/17-structural-checks-use-hooks.md) (structural checks use hooks) and [#21](https://github.com/christophecapel/claude-mechanisms/blob/main/mechanisms/21-structural-intervention-beats-pattern-n-plus-1.md) (structural intervention beats pattern N+1 — prevent vs. endlessly adding allowlist entries).
- **`hooks/install-press1-prevent-gate.sh`** — idempotent installer.
- **`tests/test_press1_prevent_gate.py`** — 23 cases (masked git/gh/pipe approvals; no-new-trust abstains; dangerous-construct abstains).

## [v1.0.0] — 2026-05-10 — Stability release & public-repo polish

No-code release that marks the universal-applicability subset of the toolkit as feature-complete + stable. Bundles standard public-repo artifacts that were missing.

Tracks [CC-180](https://linear.app/christophec/issue/CC-180).

### Added

- **`CONTRIBUTING.md`** — How to propose new tools, the bundle pattern (mechanism + tool cross-link), test expectations, PR shape
- **`CODE_OF_CONDUCT.md`** — Contributor Covenant 2.1
- **`SECURITY.md`** — Disclosure policy: GitHub private vulnerability reporting; 90-day responsible-disclosure default
- **`.github/ISSUE_TEMPLATE/bug_report.md`** + **`feature_request.md`** — issue templates
- **`.github/PULL_REQUEST_TEMPLATE.md`** — PR template with mechanism cross-link checklist
- **`.gitignore`** — `.claude/`, `.DS_Store`, `__pycache__/`, etc.
- **README "Stability commitment" section** — explicit v1.x compatibility guarantees: tool names, install paths, hook commands, CLI flags, `tools.yaml` schema, cross-link contract, hook JSON output shapes

### Changed

- **GitHub repo metadata** — description refreshed (was stale at v0.1); homepage cross-links to [`claude-mechanisms`](https://github.com/christophecapel/claude-mechanisms); 8 topics added for discoverability; Discussions enabled; Wiki disabled
- **`tools.yaml`** — `release: v1.0.0`, `updated: 2026-05-10`
- **`README.md`** — version badge → v1.0.0, stability badge added, roadmap row marked current

### Stability commitment

v1.0.0 means the existing tool surface is permanent: tool names, install paths, hook commands, `tools.yaml` schema, hook JSON output shapes. Breaking changes ship as v2.0 with a deprecation cycle. New features ship as v1.x minor/patch additively. See README's "Stability commitment" section.

## [v0.6.0] — 2026-05-10 — Stale-branches digest (Gate 6, SessionStart)

Adds Gate 6 — a SessionStart hook that scans the current repo for local feature branches whose PRs have merged on GitHub but were never deleted locally. Emits a single info-nag listing cleanup commands. Fires once per Claude Code session, never blocks.

Surfaced from a real failure: at v0.5.1 close on 2026-05-10, both `claude-mechanisms` and `myOS` had accumulated 5 stale merged feature branches each. Behavioral rule "delete merged branches" failed under cognitive load (HWW #17). The structural fix is a SessionStart digest that surfaces the work-to-do once per session.

Tracks [CC-179](https://linear.app/christophec/issue/CC-179).

### Added

- **Gate 6 — SessionStart stale-branches digest**: scans `git branch --merged main` (capped at 20 candidates), validates each via `gh pr list --head <branch> --state merged`, emits info-nag listing cleanup commands. Skips `main` / `master`. Silent on pass (HWW #20). Info-only — never auto-deletes (HWW #18: safest path first).
- New `--session-start` mode in `git-workflow-gate.py` `main()` dispatcher.
- New `install_session_start()` helper in `install-git-workflow-gate.sh` — wires SessionStart hook in `~/.claude/settings.json` (no matcher — different shape from PreToolUse/PostToolUse). Idempotent.
- 7 new tests in `tests/test_git_workflow_gate.py` (`TestGate6SessionStartStaleBranches`). Total toolkit suite: 231 tests pass.

### Out of scope (stays myOS-only)

- Auto-deletion of merged branches — info-nag only (HWW #18).
- Linear ticket digest, daily-plan priorities, bot-issues digest, repo-pair-drift detection, error-audit-triage, investing alerts — myOS-specific.
- Cross-repo digest — one repo at a time.
- BLOCKED_REMOTES env-var, OWNER_PATTERN env-var — deferred to v0.6.1+ if demand.

## [v0.5.1] — 2026-05-10 — Dirty-tree pre-checkout (Gate 3)

Patch follow-up to v0.5.0. Adds Gate 3 — denies `git checkout` / `git switch` when the working tree has uncommitted tracked-file changes. Branch switching with a dirty tree silently carries those changes onto the target branch and was the root cause of a real edit-sweeping incident in the source-of-truth myOS gate (warn-only proved insufficient under cognitive load → promoted to deny per HWW #18).

### Added

- **Gate 3 — pre-checkout** (PreToolUse on `Bash`): denies branch-switching commands when `git status --porcelain` shows modified or staged tracked files. Skips (silent allow):
  - File-restoration forms via the new `is_file_restore()` parser: `git checkout -- <path>`, `git checkout <ref> -- <path>`, `git restore <path>`, `git restore --staged <path>`
  - New-branch creation: `git checkout -b/-B <branch>`, `git switch -c/-C <branch>` — those legitimately move dirty work to a new branch
  - Untracked-only working tree (untracked files don't travel on switch)
- New parser helper `is_file_restore(git_cmd)` extracted verbatim from myOS source.
- 14 new tests in `tests/test_git_workflow_gate.py` (`TestIsFileRestore` × 6 + `TestGate3PreCheckout` × 8). Total toolkit suite: 224 tests pass.

### Out of scope (stays myOS-only)

- `RELATED_REPOS` cross-repo dirty-state check
- `_concurrent_session_active` (`.claude-session-lock` protocol)

Tracks [CC-178](https://linear.app/christophec/issue/CC-178).

## [v0.5.0] — 2026-05-09 — Atomic Git Workflow

One tool, five gates. Slim subset of the myOS git-workflow gate that's stayed myOS-private until now because it carried Linear/spec-doc/memory-index/SessionStart/SessionEnd coupling. The slim version drops the myOS-specific checks and ships the universally-applicable discipline.

### Added

- **`git-workflow-gate`** — five gates on Bash via PreToolUse + PostToolUse:
  - **Gate 0 — cd-chain detection** (PreToolUse): blocks `cd <dir> && git ...` chains. Use `git -C <dir>` or the Bash tool's `cwd` parameter instead. Chained `cd` leaks shell state and has caused wrong-directory commits.
  - **Gate 1 — pre-commit** (PreToolUse): blocks commits to `main`/`master`. Validates commit-message format (`<type>: <description>` with allowed type from `ALLOWED_COMMIT_TYPES` or per-repo `.commit-types`). Warns on `--amend`.
  - **Gate 1b — post-commit** (PostToolUse): info-nag listing unpushed commits on the current branch. Skips on `--amend`.
  - **Gate 2 — pre-push** (PreToolUse): blocks pushing if branch is behind `origin/main` (rebase required). Blocks pushing to a branch with a merged PR (frozen scope per HWW #11). Warns on `--force` push.
  - **Gate 5 — post-push** (PostToolUse): info-nag if no PR exists for the pushed branch.
- **`hooks/install-git-workflow-gate.sh`** — idempotent installer for both PreToolUse and PostToolUse phases.
- **38 unit tests** covering all 5 gates + parsers (`detect_cd_git_chain`, `extract_git_commands`, `parse_commit_message`, `parse_push_remote`, `get_allowed_commit_types`) + main dispatch fast paths + non-bash silence.

### Configuration

| Mechanism | How |
|---|---|
| Per-repo allowed commit types | Drop a `.commit-types` file at the repo root; one type per line, `#` comments ignored. Fully replaces `ALLOWED_COMMIT_TYPES` for that repo. |

### Default `ALLOWED_COMMIT_TYPES`

`fix`, `refactor`, `docs`, `feat`, `chore`, `archive`, `test`, `style`, `perf`, `ci`, `build`, `revert` (Conventional-Commits-ish core).

### Implements

- Mechanism #1 — Discover and derive (paired with `mechanism_commit_push_pr_atomic`: post-commit + post-push nags reinforce the atomic commit→push→PR flow)
- Mechanism #11 — One branch, one scope (commit-on-main block + frozen-branch-on-merged-PR block)
- Mechanism #17 — Structural checks use hooks, not behavioral rules (fourth implementation alongside `worktree-edit-gate`, `plan-review-gate`, `feedback-memory-gate`)

### Out of scope (stays myOS-only or v0.5.1+)

The full myOS gate (~2,017 LOC) includes additional checks that are myOS-specific or require per-user configuration not in v0.5:

- Blocked-remotes registry (myOS interview-coach-skill upstream-fork case)
- Owner-pattern enforcement (no per-user config in v0.5)
- Spec-doc pairing (myOS-specific `SPEC_DOC_PAIRS`)
- CHANGELOG / session-learnings / memory-index integrity (myOS lifecycle)
- `gate_pre_checkout` (uses myOS `RELATED_REPOS` + `.claude-session-lock` protocol)
- `gate_session_start` / `gate_session_end` (Linear / GH-issues / daily-plan / bot-issues / config-drift / repo-pair-drift digests)
- `gate_post_pr` (Linear ticket auto-Done suggestion — known misfire pattern)

### Cross-repo changes

- `claude-mechanisms` v2.7 — extends `implementations:` on #1, #11, and #17 to include `git-workflow-gate` (v0.5.0).

[v0.5.0]: https://github.com/christophecapel/claude-mechanisms-tools/releases/tag/v0.5.0

## [v0.4.0] — 2026-05-09 — Memory Discipline

One small tool. When a feedback memory describes a bug, it should link to a Linear ticket so the broken behavior is tracked toward remediation. This gate enforces that link as a structural check (not a behavioral rule the model has to remember).

### Added

- **`feedback-memory-gate`** — PostToolUse hook on `Write` matcher. Fast-paths to silent on non-feedback-memory writes. When a `claude-memory/feedback_*.md` file is written and its content matches bug indicators (`bug`, `broken`, `fails`, `error`, `wrong`, `fix`, `crash`, `missing`, etc.) but lacks a `**Linear:** CC-NN` reference, emits an `additionalContext` nudge to create one. **Soft warning, not a hard block** — fail-open on errors. 14 unit tests covering positive, negative, and edge fixtures (case-insensitive matching, fast-path behavior, exception handling).
- **`hooks/install-feedback-memory-gate.sh`** — idempotent installer. Re-runs are safe.

### Why this tool, this release

Battle-tested for 4+ weeks during memory-promotion work in myOS. Caught the missing `**Linear:** CC-NN` on `feedback_repo_pair_naming.md` during the v0.2 ship session itself, which led directly to capturing the rule in `feedback_options_table_not_open_questions.md`. Memory hygiene without a hook decays under cognitive load — exactly the failure mode mechanism #17 exists to prevent.

### Implements

- Mechanism #17 — Structural checks use hooks, not behavioral rules (third implementation alongside `worktree-edit-gate` v0.1 and `plan-review-gate` v0.2)
- Mechanism #5 — Deferred work needs persistent markers (Linear ticket IS the persistent marker linking the feedback to its remediation)

### Cross-repo changes

- `claude-mechanisms` v2.6 — extends `implementations:` on #17 with `feedback-memory-gate` (v0.4.0); adds `feedback-memory-gate` to #5.

[v0.4.0]: https://github.com/christophecapel/claude-mechanisms-tools/releases/tag/v0.4.0

## [v0.3.0] — 2026-05-09 — Detection & Audit

One tool that closes the loop between failure observation and pattern recognition. After a few weeks of working with Claude Code, errors stop being noise and start being signal — but only if you can cluster them by root cause and see which ones recur.

### Added

- **`/error-audit`** — scans every Claude Code session transcript under `~/.claude/projects/*.jsonl` for 7 error classes (`tool_error`, `validation_error`, `permission_denial`, `hook_block`, `bash_fail`, `retry_storm`, `read_before_edit`), normalises signatures (strips paths, IDs, UUIDs, timestamps), clusters by `class:tool:signature`, and surfaces top N with suggested remediation tiers. Default output is human-readable; `--json` is machine-readable for piping into other tools. 26 unit tests covering all 7 classes + clustering + suppression handling. Implements mechanisms #19, #21.
- **`skills/error-audit/suppressions.md`** — ships with one default entry (the plan-review-gate's intentional `permission_denial:ExitPlanMode` blocks). Add your own to silence known-good clusters.

### Configuration

| Env var | Purpose | Default |
|---|---|---|
| `CLAUDE_ERROR_AUDIT_SUPPRESSIONS` | Suppressions file path | `skills/error-audit/suppressions.md` (ships with toolkit) |

CLI flags: `--projects-dir`, `--suppressions-path`, `--no-suppressions`, `--show-suppressed`, `--since`, `--top`, `--json`. All path defaults are CLI-overridable.

### Cross-repo changes

- `claude-mechanisms` v2.5 — extends `implementations:` on #19 and #21 to include `/error-audit` alongside the existing `/press1-check` from v0.1.0.

### Out of scope

- `error-audit-post.py` (myOS-specific GitHub health-check issue format) — stays myOS-only.
- `/error-audit-triage` (interactive remediation flow with Linear ticket creation) — agent-path + Linear flow coupling, deferred to v0.3.1+.

[v0.3.0]: https://github.com/christophecapel/claude-mechanisms-tools/releases/tag/v0.3.0

## [v0.2.0] — 2026-05-08 — Plan Discipline

Two tools that turn plan-mode from a habit into a mechanism. Phase 1 enforces the plan's own structural contract; Phase 2 enforces the plan's contract with the PR.

### Added

- **`plan-review-gate`** — two-phase PreToolUse hook. Phase 1 (matcher: `ExitPlanMode`) blocks plan approval if required sections are missing (`Context`, `Implementation`, `Tests`, `Verification`, `Pre-flight`, `Files`). Phase 2 (matcher: `Bash`, `--mode=pre-pr`) blocks `gh pr create` if the PR diff is missing files the plan claimed it would touch. Hardened in CC-174 (`parse_head_branch` + `head_ref` for accurate diff resolution against `--head` branches) and CC-175 (token-aware command matcher via `shlex.split`, eliminates substring false-fires when commit/PR bodies mention `gh pr create` verbatim). 24 new unit tests covering positive, negative, and edge fixtures. Implements mechanisms #14, #16, #17.
- **`/plan-archive`** — link plan-mode files to their merged PRs. Plans accumulate on every `ExitPlanMode`; this skill groups them by the PR that executed them and moves the bundle into `~/.claude/plans/archive/by-pr/PR-<num>-<branch-slug>/` with `_meta.yaml` linking back to the PR + Linear tickets + commits. Modes: `--mode=audit` (read-only listing), `--mode=archive-pr --pr=N`, `--mode=backfill --since=14d`. All modes default to `--dry-run`; `--execute` actually moves files. Implements mechanism #5.
- **`lib/plan_files_lib.py`** — shared parsing for plan-review-gate (Phase 2) and plan-archive. Single source of truth for `## Files` section extraction so the two tools can never disagree on which files a plan declares.

### Configuration

Both tools auto-detect repo context from cwd's git metadata:

| Env var | Purpose | Default |
|---|---|---|
| `CLAUDE_PLAN_REPO_PREFIXES` | Path prefixes treated as repo-relative when matching plan files to PR diffs | auto-detect via `git rev-parse --show-toplevel` |
| `CLAUDE_PLAN_PR_URL_TEMPLATE` | GitHub PR URL template with `{number}` placeholder, used in `plan-archive`'s `_meta.yaml` | auto-detect from `git remote get-url origin` |

### Cross-repo changes

- `claude-mechanisms` — adds `implementations:` field to `mechanisms.yaml` for #5, #14, #16, #17. Each entry points back to the corresponding tool here.

[v0.2.0]: https://github.com/christophecapel/claude-mechanisms-tools/releases/tag/v0.2.0

## [v0.1.0] — 2026-05-08 — Session Hygiene

Initial release. Three tools that close the most common silent failure modes around the end of a Claude Code session.

### Added

- **`/check`** — session-close audit skill. Builds a session-scoped manifest from chat-context (PRs, commits, Linear tickets, memory files, edited files), then routes open items into two sections: in-session (blocks close) and adjacent context (informational only). Emits a decisive close signal (✅ ready / ❌ not ready / ⚠️ caveat). Pre-render check validates PR-merge dependencies before flagging rows as blocked. Implements mechanisms #16, #11, #1.
- **`worktree-edit-gate`** — PreToolUse hook for `Edit | Write | MultiEdit | NotebookEdit`. Warns when an absolute-path edit targets a location inside the parent repo but outside the currently active worktree. Catches the silent-miss failure where edits intended for a worktree branch land in the main checkout instead. Warn-only mode for v0.1; promote to block in a later release after warnings accumulate. Implements mechanisms #17, #11.
- **`/press1-check`** — Bash permission audit. Scans Claude Code session logs for commands that triggered manual approval prompts and proposes safe LOW-risk additions to `~/.claude/settings.json`. State-tracked to avoid re-surfacing already-reviewed commands. Absorbs the previously standalone `claude-code-press1-check` repo (archived 2026-05-08). Implements mechanisms #21, #19.
- **`tools.yaml`** — declarative manifest of every tool in this repo with bidirectional cross-links to the mechanisms it implements. Mirrors `mechanisms.yaml` in `claude-mechanisms`.
- **Plugin install path** — `git clone … ~/.claude/plugins/claude-mechanisms-tools` mirrors the install model in `claude-mechanisms`. Skills auto-discover; hooks need a one-liner setup script.

### Cross-repo changes

- `claude-mechanisms` v1.6 — adds `implementations:` field to `mechanisms.yaml` for #1, #11, #16, #17, #19, #21. Each implementation entry points to the corresponding tool here.
- `claude-code-press1-check` — archived. README updated with one-line move notice. Zero adoption confirmed via Traffic API (0 stars, 0 forks, 1 unique viewer over 14 days).

[v0.1.0]: https://github.com/christophecapel/claude-mechanisms-tools/releases/tag/v0.1.0
