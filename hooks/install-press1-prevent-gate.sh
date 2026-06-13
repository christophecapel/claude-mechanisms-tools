#!/usr/bin/env bash
# Idempotent installer for the press1-prevent-gate PreToolUse hook.
#
# Adds an entry to ~/.claude/settings.json under hooks.PreToolUse that runs
# press1-prevent-gate.py on Bash tool calls. The hook auto-approves a command
# (permissionDecision: "allow") only when, after neutralising a leading env-var
# assignment prefix and splitting on ;/&&/|, EVERY stage already matches a
# Bash(...) rule in your settings allowlist. No new trust; silent abstain on any
# uncertainty (falls through to the normal prompt).
#
# Re-runs are safe — checks for an existing entry pointing at the script before
# adding. If found, exits without changes.
#
# Implements:
#   Mechanism #17 — Structural checks use hooks, not behavioral rules
#   Mechanism #21 — Structural intervention beats pattern N+1
#     (the prevention companion to the /press1-check audit)
#     https://github.com/christophecapel/claude-mechanisms

set -euo pipefail

SETTINGS="${HOME}/.claude/settings.json"
HOOK_PATH="$(cd "$(dirname "$0")" && pwd)/press1-prevent-gate.py"
MATCHER="Bash"

if [[ ! -f "${SETTINGS}" ]]; then
    mkdir -p "$(dirname "${SETTINGS}")"
    echo '{"hooks":{"PreToolUse":[]}}' > "${SETTINGS}"
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: python3 not found in PATH. press1-prevent-gate needs Python 3.8+." >&2
    exit 1
fi

if ! command -v jq >/dev/null 2>&1; then
    echo "ERROR: jq not found in PATH. Install jq (https://jqlang.github.io/jq/) and re-run." >&2
    exit 1
fi

# Check if the hook is already wired
ALREADY_INSTALLED="$(jq --arg matcher "${MATCHER}" --arg path "${HOOK_PATH}" \
    '.hooks.PreToolUse // [] | map(select(.matcher == $matcher) | .hooks // [] | map(.command) | map(select(contains($path)))) | flatten | length' \
    "${SETTINGS}")"

if [[ "${ALREADY_INSTALLED}" -gt 0 ]]; then
    echo "OK: press1-prevent-gate already wired in ${SETTINGS}."
    exit 0
fi

# Add the hook entry
TMP="$(mktemp)"
jq --arg matcher "${MATCHER}" --arg cmd "python3 ${HOOK_PATH}" \
    '.hooks //= {} | .hooks.PreToolUse //= [] |
     .hooks.PreToolUse += [{matcher: $matcher, hooks: [{type: "command", command: $cmd}]}]' \
    "${SETTINGS}" > "${TMP}"
mv "${TMP}" "${SETTINGS}"

echo "OK: press1-prevent-gate added to ${SETTINGS}."
echo "    matcher: ${MATCHER} (PreToolUse)"
echo "    command: python3 ${HOOK_PATH}"
echo
echo "Next session start picks it up automatically. The hook is silent on pass —"
echo "it only emits when it can safely auto-approve a command your allowlist"
echo "already covers but a leading env-var-assignment prefix was hiding."
