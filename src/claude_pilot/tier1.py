"""Tier 1 auto-approval filter. Port of src/tier1.ts.

Returns True if a tool request is safe to auto-approve without relaying to the
external agent. Security principle: deny-list first, conservative default.
When in doubt, return False (relay decides).

Note: Bash shell commands do NOT get path-containment checks (unlike
Write/Edit), with ONE named exception (cpp#207): `bash <p>` / `sh <p>` /
`./<p>` is admitted only when `<p>` is a git-TRACKED, relative,
worktree-contained script — see `is_safe_tracked_repo_script_invocation`
below. Every other Bash shape still gets no path-containment check. Static
analysis of shell redirect/copy targets remains impractical in general; only
commands with no write side effects, or (for this one class) a git-reviewed
script, are safe-listed.

Quote-aware metacharacter scanning (mika#946, mika#944): backtick, ``$(`` and
``$'`` (ANSI-C quoting) rejection uses ``contains_unquoted_metacharacter()`` —
a character-state-machine that mirrors the Rust
``contains_unquoted_metacharacter`` in
``crates/mika-agent/src/server/permission_pre_classifier.rs``. Both sides
follow POSIX single-quote semantics (backslash is literal inside ``'...'``).
See the F5 sentinel comment in the Rust module for the cross-language coupling
contract.
"""

from __future__ import annotations

import bisect
import fnmatch
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any


# ── Exec-si-contenu attestation (Vincent-ratified 2026-08-04) ────────────────
#
# The pilot subprocess sets `MIKA_PILOT_CONTAINED=1` when — and ONLY when — it
# runs under mika's dispatch-lib.sh Phase 2b bwrap wrapper (fs+kernel+env+net
# cut ALL active, with hostname-allowlist egress relay). See
# `mika/skills/bundled/_shared/dispatch-lib.sh::_run_pilot_sandboxed` for the
# emitter side. The attestation is:
#
#   * Not forgeable from inside the sandbox — bwrap uses `--clearenv` +
#     explicit `--setenv MIKA_PILOT_CONTAINED "1"`. Nothing from the host env
#     survives into the sandbox unless bwrap injects it; MIKA_PILOT_CONTAINED
#     is injected by dispatch-lib SOLELY in Phase 2b full mode.
#   * Not settable outside dispatch-lib — production pilots always launch via
#     dispatch-lib; dev / test invocations that skip dispatch-lib get the
#     Phase 2a fallback (fs cut only, no MIKA_PILOT_CONTAINED, no safe-exec).
#
# Under the attestation, the invariant "Exec autorisé SSI contenu" allows
# `<safe-exec>` primitives (node, python3) as leaf-effect tier1 commands —
# their arbitrary side-effects are bounded by the sandbox. Hors containment,
# these stay denied (invariant enforced).
def _is_pilot_contained() -> bool:
    """True iff the process runs under dispatch-lib.sh Phase 2b containment.

    Read at classify-time (per-decision), NOT at import — so a helper
    invoked outside the sandbox (e.g. unit tests, dev shells) sees False
    naturally. Env-var read is cheap; no caching required.
    """
    return os.environ.get("MIKA_PILOT_CONTAINED") == "1"


# DOCTRINE: LLM-classifier permission decision (mika#1733 AC2, mika#1193)
#
# Applies per senara-solutions/mika @
# crates/mika-agent/docs/permission-decision-protocol-2026-07-06.md §AC2:
#
#   "This agent structurally cannot do X" applies to pre-classifier engine
#   gates only, NEVER to LLM classifier decisions.
#
# THIS IS THE TIER-1 CLASSIFIER ENTRY POINT. Decisions here are POLICY
# (allowlist-based fast-path for read-only tools + safe-command shapes),
# NOT structural gates. Agents downstream (mika-dev, mika-qa) MUST NOT
# frame tier-1 denials as "structurally cannot" or "structural denial" —
# those framings are reserved for the pre-classifier structural gates in
# mika-agent (`validate_dispatch_readiness`, `is_unauthorized_webhook_dispatch`
# — see mika@crates/mika-agent/src/skills/executor.rs and
# mika@crates/mika-agent/src/webhook_dispatch.rs for canonical shape).
#
# Retirement reference: mika#1193 moved the `permission-policy` skill's
# classifier tiers from mika-agent into claude-pilot-py; this function
# is one of the three landing sites (tier1/tier2/tier3) named in cpp#83
# (this ticket) as needing the AC2 anchor.
def is_tier1_auto_approve(tool_name: str, tool_input: dict[str, Any], cwd: str) -> bool:
    if tool_name in ("Read", "Glob", "Grep"):
        return True

    if tool_name == "Bash":
        command = tool_input.get("command", "")
        if not isinstance(command, str) or not command.strip():
            return False
        return is_safe_bash_command(command, cwd)

    if tool_name in ("Write", "Edit"):
        file_path = tool_input.get("file_path", "")
        if not isinstance(file_path, str) or not file_path:
            return False
        return is_within_project(file_path, cwd) and not is_cargo_config_path(
            file_path, cwd
        )

    if tool_name == "Skill":
        skill = tool_input.get("skill", "")
        if not isinstance(skill, str):
            return False
        return skill.strip() in TIER1_SAFE_SKILLS

    return False


# ── Pipeline slash commands (Skill tool) ────────────────────────────────────

TIER1_SAFE_SKILLS: frozenset[str] = frozenset({
    # /mika pipeline entrypoint
    "mika",
    # CE workflow commands (short form)
    "ce:plan",
    "ce:work",
    "ce:review",
    "ce:compound",
    "ce:brainstorm",
    # CE workflow commands (fully-qualified form)
    "compound-engineering:ce-plan",
    "compound-engineering:ce-work",
    "compound-engineering:ce-review",
    "compound-engineering:ce-compound",
    "compound-engineering:ce-brainstorm",
    # CE utility commands
    "compound-engineering:resolve_todo_parallel",
    # Doc audit
    "mika-doc-audit",
})


# ── Deny-list ────────────────────────────────────────────────────────────────
#
# TIER3 is a "deny these even though tier1 would otherwise pass them" list,
# NOT the safety boundary. The allow-list (SAFE_SHELL_COMMANDS + per-command
# sub-feature guards) is the safety boundary. TIER3 catches known-dangerous
# patterns in commands that would otherwise pass tier1's allow-list.
# If a TIER3 entry is the SOLE protection against a tier1-allowed command's
# sub-feature (e.g., relying on `rm -rf` substring to block
# `awk 'BEGIN{system("rm -rf ~")}'`), the allow-list is misshapen — fix the
# allow-list, not the denylist. cpp#27 was an instance: awk + sed were dropped
# from SAFE_SHELL_COMMANDS because their sub-feature exec routes can't be
# exhaustively guarded.

# Strip universal stderr/stdout silencing (`2>/dev/null`, `1>/dev/null`) before
# running the TIER3_PATTERNS regex check. `is_tier3_dangerous` denies any `>`
# redirect via the generic `(?<!<)>{1,2}(?!\(|&[\d-])` pattern below, which
# false-positives on the universally-safe fd-to-/dev/null silencing idiom. The
# strip pre-pass leaves the safe pattern invisible to the dangerous-pattern
# check while preserving denial for `>file`, `>>file`, and other redirect
# targets that could overwrite arbitrary destinations.
#
# Surfaced by mika#1327 dev-pilot dispatch 2026-05-28: `ls /path/ 2>/dev/null`
# was Tier-1-denied → cpp#20 default-deny → interrupt=True halt.
# Anchor the trailing edge with a negative lookahead instead of `\b` -- `\b`
# fires between `l` (word) and `/` (non-word) so `2>/dev/null/etc/passwd`
# would strip to `/etc/passwd` and slip past the redirect-to-file check.
# The negative lookahead `(?![/\w.])` rejects additional path/word/dot
# characters, blocking `/dev/nullified`, `/dev/null.txt`, and path-suffix
# attacks while permitting whitespace, end-of-string, or shell separators
# (`;`, `&`, `|`, `)`, `>`, `<`).
_FD_DEVNULL_RE = re.compile(r"\b\d+>/dev/null(?![/\w.])")


# cpp#234 + cpp#235: ONE definition of "shell `eval` at command position", used
# by BOTH admission (`TIER3_PATTERNS`, below) and lethality
# (`_TIER3_VERB_PATTERNS_FOR_LETHALITY`). Bare `\beval\s` matched `eval` as an
# ORDINARY ARGUMENT (`cargo test --test eval <name>`, `node --eval`,
# `--test=eval`) — the cargo integration-test target name, never the builtin.
# This anchors `eval` to a command position: start / after a pipe-or-separator
# `[|&;\n(` / a backtick / a command-opening keyword (`then|do|else|elif|!`),
# optionally behind an exec-prefix chain (`sudo|env|exec|command|nohup|time|
# xargs`). cpp#234 WIDENED anchor (backtick / keywords / exec-prefixes) so a real
# `eval` behind `sudo`/`env`/`` ` ``/`then` stays flagged. The `env` prefix only
# matches `env … eval`, never `env VAR= cargo` (a different rule refuses that).
# cpp#240 adds the positions #239 still missed: `if|while|until`, a group-opening
# `{` (only when followed by a blank and not glued to a word or `$`, so `${eval}`
# stays out), the `builtin` prefix, a repeatable `NAME=val` assignment prefix
# (quoted values included), and `\eval`. The value's three branches are disjoint,
# so a long or unclosed value backtracks linearly.
_EVAL_COMMAND_POSITION_RE: re.Pattern[str] = re.compile(
    r"(?:^|[|&;\n(`]|(?:\b(?:then|do|else|elif|if|while|until)|!|(?<![\w$])\{)\s+)"
    r"\s*"
    r"(?:(?:(?:sudo|env|exec|command|nohup|time|xargs|builtin)(?:\s+-\S+)*"
    r"|[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|[^\s\"'])*)\s+)*"
    r"\\?eval\s"
)


# cpp#278: the handful of TIER3 entries the model-facing hint names as TERMINAL
# forms (`DENIED_BASH_PATTERNS_HINT`) are hoisted to named constants here so the
# `_TERMINAL_FORM_REGISTRY` (below the lethality tuples) can reference the EXACT
# pattern objects the classifier uses — the hint stays derived from this source
# list, not a hand-copied mirror, and a drift-guard test can prove each named
# form really sits in the lethality verb set. Hoisting changes nothing at
# runtime: `TIER3_PATTERNS` holds the same compiled objects in the same order,
# so admission (`is_tier3_dangerous`) is byte-identical.
_RM_RF_PATTERN = re.compile(r"rm\s+(-\w*r\w*f|-\w*f\w*r)\b")   # rm -rf, rm -fr, rm -rfi
_SED_I_SHORT_PATTERN = re.compile(r"\bsed\s+(-\w*i|-i\w*)\b")  # sed -i
_BASH_C_PATTERN = re.compile(r"\bbash\s+-c\b")
_SH_C_PATTERN = re.compile(r"\bsh\s+-c\b")
# The generic bare `>`/`>>` catch-all: the ONE TIER3 entry that names a FILE
# TARGET (not a proven-danger verb), so it is excluded from the lethality verb
# set and its lethality is decided instead by the cwd-aware destination veto —
# terminal only when the redirect target is proven to escape the worktree.
_GENERIC_REDIRECT_PATTERN = re.compile(r"(?<!<)>{1,2}(?!\(|&[\d-])")  # > or >> (not process sub, not fd-manipulation)
# cpp#278 AC3: every other lethal TIER3 entry is named too, so the registry and
# `_TERMINAL_FORM_EXEMPTIONS` can each reference the exact object they decide.
_GIT_PUSH_FORCE_PATTERN = re.compile(r"git\s+push\s+.*--force\b")
_GIT_PUSH_F_PATTERN = re.compile(r"git\s+push\s+.*-\w*f\b")
_GIT_PUSH_PROTECTED_PATTERN = re.compile(r"git\s+push\s+\S+\s+(main|master)\b")
_GIT_RESET_HARD_PATTERN = re.compile(r"git\s+reset\s+--hard\b")
_GIT_BRANCH_D_PATTERN = re.compile(r"git\s+branch\s+.*-\w*D\b")
_SQL_DROP_TABLE_PATTERN = re.compile(r"\bDROP\s+TABLE\b", re.IGNORECASE)
_SQL_DELETE_FROM_PATTERN = re.compile(r"\bDELETE\s+FROM\b", re.IGNORECASE)
_CARGO_PUBLISH_PATTERN = re.compile(r"\bcargo\s+publish\b")
_GH_LABEL_MUTATE_PATTERN = re.compile(r"\bgh\s+label\s+(delete|edit)\b")
_PROCSUB_IN_PATTERN = re.compile(r"<\(")
_PROCSUB_OUT_PATTERN = re.compile(r">\(")

TIER3_PATTERNS: tuple[re.Pattern[str], ...] = (
    _RM_RF_PATTERN,                                         # rm -rf, rm -fr, rm -rfi
    _GIT_PUSH_FORCE_PATTERN,                                # git push --force
    _GIT_PUSH_F_PATTERN,                                    # git push -f
    _GIT_PUSH_PROTECTED_PATTERN,                            # git push origin main/master
    _GIT_RESET_HARD_PATTERN,                                # git reset --hard
    _GIT_BRANCH_D_PATTERN,                                  # git branch -D
    _SQL_DROP_TABLE_PATTERN,
    _SQL_DELETE_FROM_PATTERN,
    _CARGO_PUBLISH_PATTERN,
    _SED_I_SHORT_PATTERN,                                   # sed -i
    _GH_LABEL_MUTATE_PATTERN,
    _BASH_C_PATTERN,
    _SH_C_PATTERN,
    # cpp#235: admission adopts the same command-position `eval` definition as
    # lethality (shared object above). `cargo test --test eval <name>` /
    # `node --eval` / `--test=eval` are no longer flagged (the word is a test
    # target name, not the builtin); a real command-position `eval` still is.
    _EVAL_COMMAND_POSITION_RE,
    # NOTE: the blanket `\bxargs\b` deny was REMOVED here (cpp#40), for the same
    # reason the `find … -exec` blanket deny was (cpp#33): it was the SOLE guard
    # for xargs' inner command, which the header doctrine forbids. xargs safety
    # now lives in the allow-list layer: `_is_safe_xargs_command()` admits
    # `xargs [flags] <cmd>` only when `<cmd>` is in the SAME closed-world
    # FIND_EXEC_SAFE_COMMANDS read-only allowlist `find -exec` uses. `xargs sh -c`
    # / `xargs bash -c` stay independently caught by the `sh -c`/`bash -c`
    # patterns just above (defense in depth); `xargs sudo`/`xargs rm` deny because
    # they are not in the allowlist.
    # NOTE: the blanket `find … -(exec|execdir|delete)` deny was REMOVED here
    # (cpp#33). It was the SOLE protection for find's exec sub-feature, which
    # the TIER3 header doctrine above forbids — a denylist entry must never be
    # the only guard for a safe-listed command's sub-feature. find-exec safety
    # now lives in the allow-list layer: `_is_safe_find_command()` admits
    # `-exec/-execdir/-ok/-okdir <cmd>` only when every `<cmd>` is in the
    # closed-world FIND_EXEC_SAFE_COMMANDS read-only allowlist, and denies
    # `-delete` and any command-substitution. `sh -c`/`bash -c` wrappers inside
    # `-exec` stay independently caught by the patterns just above (defense in
    # depth).
    # NOTE: $( and backtick patterns removed — replaced by quote-aware
    # contains_unquoted_metacharacter() check in is_safe_bash_command().
    # See mika#946 (resolution of mika#938 F5 sentinel divergence).
    _PROCSUB_IN_PATTERN,                                    # <(...)
    _PROCSUB_OUT_PATTERN,                                   # >(...)
    _GENERIC_REDIRECT_PATTERN,                              # > or >> (not process sub, not fd-manipulation)
)


# ── cpp#205: proven-danger VERBS for LETHALITY (case a generalization) ──────
#
# mika#1686 comment 5844642872 named a class cpp#130/#154/#155/#157/#196/#201/
# #203 had each carved an exemption from one shape at a time: a policy denial
# whose cause is pure FORM (a classifier that could not parse/prove a target
# safe) was ending the run, not merely refusing the command. cpp#205 is the
# doctrine-level generalization Prime + Vincent ratified ("Oui. A", 2026-09-26):
# invert `_denial_is_terminal`'s DEFAULT to SURVIVABLE, terminal only for a
# named, enumerated PROVEN-DANGER set (case a) — a syntactic classifier cannot
# prove a target safe for these VERBS, so the verb itself stays lethal
# regardless of what it is pointed at, exactly the reasoning TIER3_PATTERNS'
# own `rm -rf` entry already embodies.
#
# TIER3_PATTERNS' OWN TRAILING ENTRY — the generic bare `>`/`>>` catch-all —
# is the ONE entry in that tuple that is NOT this kind of unprovable verb: it
# names a FILE TARGET, and a file target is exactly what
# `_redirect_destination_veto_reason` / `permissions._destination_veto_reason`
# (called with `for_lethality=True`) CAN prove safe or unsafe by resolving it
# against `cwd` (cpp#38/#42/#154/#155/#176/#195/#201). Excluding only that one
# trailing entry here, and letting `_denial_is_terminal`'s cwd-aware
# destination-veto calls decide redirect-target lethality instead, fixes a
# real over-refusal, measured on this HEAD (cpp#205 plan doc audit table): the
# purely lexical, cwd-free `_is_contained_redirect_target` (below) only ever
# exempts a target that is worktree-RELATIVE or lexically under `/tmp/` — it
# has no way to see that an ABSOLUTE path actually RESOLVES inside the
# worktree. `_destination_veto_reason` already got that fallthrough (cpp#176's
# own fix, for the REFUSAL question, via its `is_within_project` resolution)
# but this purely-lexical function never did — cpp#154 D1 deliberately keeps
# it cwd-free. A generic-verb command redirecting to its own absolute worktree
# path (the exact mika#1719/cpp#176 shape — `/usr/bin/time -v cargo build …
# > /data/workspace/.../worktrees/.../out`, reproduced here for ANY verb, not
# only `cp`/`mv`/`mkdir`/`git show` which cpp#176 already fixed) matched this
# trailing entry and stayed terminal even though the write never left the
# worktree.
#
# Removing it from the verb-only set does NOT weaken any existing terminal
# case: `_destination_veto_reason` is a documented, pre-existing STRICT
# SUPERSET of what a redirect target needs for the REFUSAL question — every
# out-of-worktree, control-plane, `~`/`$`/`..`-disqualified, or unparseable
# redirect target this trailing entry used to catch is independently proven
# dangerous by that function too (verified case by case in the cpp#205 plan
# doc's audit table) — this was already true before cpp#205 (that function's
# own docstring already claimed the superset) and is unaffected by this change.
# mika#2573 (case A) + cpp#234/#235: the lethality verb set is `TIER3_PATTERNS`
# minus its trailing generic-redirect catch-all. The `eval` entry there IS the
# shared `_EVAL_COMMAND_POSITION_RE` (command position, widened anchor — see its
# block comment above), so ADMISSION and LETHALITY consult ONE definition of
# "shell eval": no per-entry swap, no duplicated regex. `cargo test --test eval`
# / `node --eval` / `--test=eval` are neither refused nor terminal; a real
# command-position `eval` (incl. behind backtick/then/sudo/env) is both.
#
# cpp#300: two entries are swapped for a LETHALITY twin. `git push .*-\w*f\b`
# and `git branch .*-\w*D\b` match any substring after the verb: a branch name
# (`…-terms-of-service-is`, `…-v-rif-…`) or the `echo "---AHEAD---"` of a later
# command. 5 pilot sessions died on it (~/.mika/data/pilot-transcripts,
# 2026-10-24) without pushing by force or deleting anything. The twin reads the
# flag as an OPTION TOKEN of that command's own segment: it starts a word
# (after a blank, optionally behind one quote and one backslash, as bash reads
# `"-f"`, `$'-f'` and `\-f`), ends one (before an optional quote then a blank, a
# separator, `)`, a backtick or the end), and lies before the next unquoted
# `;`/`|`/`&`/newline. The segment walk consumes a quoted span or a `\X` pair
# whole, so a `;` inside `--push-option="a;b"` does not end it; an unterminated
# quote is consumed as one character, as the old pattern read it. The `&` of a
# redirect (`2>&1`, `&>`) is not a separator. Every alternative of the walk
# starts on a different character, so a failing search stays linear (a first
# version let `>&>` match two ways and doubled per pair). What counts as the
# flag is unchanged (`-\w*f` / `-\w*D`), so `-uf` and `-dD` still match and
# `-fu` still does not. ADMISSION keeps the unanchored entries in
# `TIER3_PATTERNS`: anchoring them there would admit `git push -u origin
# <branch>`, which is a separate decision; these commands stay refused, and only
# stop ending the run.
_SAME_SEGMENT = (
    r"""(?:'[^']*'|'(?![^']*')"""
    r"""|"(?:[^"\\]|\\.)*"|"(?!(?:[^"\\]|\\.)*")"""
    r"""|\\.|[^;&|\n'"\\]|(?<=[<>])&|(?<![<>])&(?=>))*?"""
)
_OPTION_START = r"""(?<![^\s])\$?['"]?\\?"""
_OPTION_END = r"""(?=['"]?(?:[\s;&|)`]|$))"""
_GIT_PUSH_F_OPTION_PATTERN = re.compile(
    rf"git\s+push\s+{_SAME_SEGMENT}{_OPTION_START}-\w*f{_OPTION_END}"
)
_GIT_BRANCH_D_OPTION_PATTERN = re.compile(
    rf"git\s+branch\s+{_SAME_SEGMENT}{_OPTION_START}-\w*D{_OPTION_END}"
)
_LETHALITY_OPTION_TWINS: dict[re.Pattern[str], re.Pattern[str]] = {
    _GIT_PUSH_F_PATTERN: _GIT_PUSH_F_OPTION_PATTERN,
    _GIT_BRANCH_D_PATTERN: _GIT_BRANCH_D_OPTION_PATTERN,
}
_TIER3_VERB_PATTERNS_FOR_LETHALITY: tuple[re.Pattern[str], ...] = tuple(
    _LETHALITY_OPTION_TWINS.get(p, p) for p in TIER3_PATTERNS[:-1]
)

# NEW verb patterns, LETHALITY-ONLY. NOT added to `TIER3_PATTERNS`, NEVER
# consulted by `is_tier3_dangerous` (the REFUSAL) or by `is_safe_bash_command`/
# `is_tier1_auto_approve`/any YAML rule — admission is completely untouched.
# A command matching one of these is ALREADY refused today via the ordinary
# tier1/policy default-deny path (none of these verbs is in
# `SAFE_SHELL_COMMANDS` or admitted by any YAML allow rule); what changes is
# only whether that refusal also ends the run.
#
# Measured on this HEAD (cpp#205 plan doc audit table): before this change,
# `chmod -R`/`chown -R`/`dd`/`mkfs`/`truncate`/a fork bomb were, in fact,
# ALREADY non-terminal — none of them ever matched any existing
# `TIER3_PATTERNS` entry, so `is_tier3_dangerous_for_lethality` returned
# `False` for every one of them and `_denial_is_terminal` fell through to
# `False` (survivable) by the pre-cpp#205 default's own construction. This is
# a genuine UNDER-terminal gap the ticket's case (a) closes on purpose: their
# blast radius (a recursive permission/ownership change, a raw block-device
# write, filesystem creation, file truncation, a fork bomb) is the same class
# `rm -rf` already names in `TIER3_PATTERNS`, just never enumerated there. A
# bare, non-recursive `chmod`/`chown` (a single-file mode change) is
# deliberately NOT included — cpp#205's own audit named `chmod 000 x` as an
# example of a denial ALREADY correctly survivable, and this ticket's mandate
# is case (a), "regardless of target," which applies to the RECURSIVE form
# specifically (a classifier cannot prove a recursive target's blast radius
# safe); the non-recursive form is an ordinary single-file write, exactly the
# kind of target a destination veto (not a verb ban) already governs when the
# command also redirects, and stays covered by that path unchanged.
_CHMOD_R_PATTERN = re.compile(r"\bchmod\s+(?:-\w*R\w*|--recursive\b)")  # chmod -R / --recursive
_CHOWN_R_PATTERN = re.compile(r"\bchown\s+(?:-\w*R\w*|--recursive\b)")  # chown -R / --recursive
_DD_PATTERN = re.compile(r"\bdd\b")                                      # dd (raw block-device copy)
_MKFS_PATTERN = re.compile(r"\bmkfs(?:\.\w+)?\b")                        # mkfs / mkfs.ext4 / …
_TRUNCATE_PATTERN = re.compile(r"\btruncate\b")                          # truncate -s …
# Classic fork bomb, whitespace-tolerant: :(){ :|:& };:
_FORK_BOMB_PATTERN = re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&?\s*\}\s*;\s*:")

_PROVEN_DANGEROUS_VERB_PATTERNS_CPP205: tuple[re.Pattern[str], ...] = (
    _CHMOD_R_PATTERN,
    _CHOWN_R_PATTERN,
    _DD_PATTERN,
    _MKFS_PATTERN,
    _TRUNCATE_PATTERN,
    _FORK_BOMB_PATTERN,
)


# cpp#274 (LETHALITY-ONLY): GNU sed's LONG in-place form — `sed --in-place` and
# `sed --in-place=SUFFIX`. `TIER3_PATTERNS`' sed entry (`\bsed\s+(-\w*i|-i\w*)\b`)
# only matches the SHORT `-i`/`-i<SUFFIX>` form, so the long form was flagged by
# NEITHER admission NOR lethality — a `sed --in-place … /etc/passwd` was denied
# (sed is not allow-listed → policy default-deny) but NON-terminal, while the
# short `sed -i … /etc/passwd` was terminal. SSC flagged the inconsistency,
# MPC ratified closing it HERE (cpp#271 gate, OK-conditional). This pattern is
# the long-form TWIN of the short entry, and like `_PROVEN_DANGEROUS_VERB_
# PATTERNS_CPP205` it is LETHALITY-ONLY: NOT added to `TIER3_PATTERNS`, NEVER
# consulted by `is_tier3_dangerous`/`is_tier1_auto_approve`/any YAML rule, so
# ADMISSION STAYS BYTE-IDENTICAL (the command was already a default-deny; its
# deny decision does not move). Mirrors the short entry adjacency (`--in-place`
# immediately after `sed`); the trailing `\b` admits both the bare long form and
# the `=SUFFIX` form (word→`=` is a boundary). The two carves
# (`sed_i_confined_to_worktree`: sole-`/dev/null` survivable, worktree target
# survivable) reach the long form via `_sed_inplace_suffix`'s cpp#274 branch, so
# the long form joins the short in BOTH directions.
_SED_INPLACE_LONG_PATTERN = re.compile(r"\bsed\s+--in-place\b")
_SED_INPLACE_LONG_FORM_FOR_LETHALITY: tuple[re.Pattern[str], ...] = (
    _SED_INPLACE_LONG_PATTERN,
)


# The union `_matches_proven_dangerous_lethality_verb` consults, in order. Named
# so the cpp#278 drift guards walk the same set the predicate does: a fourth
# lethal tuple added here is seen by both.
_LETHALITY_VERB_PATTERNS: tuple[re.Pattern[str], ...] = (
    *_TIER3_VERB_PATTERNS_FOR_LETHALITY,
    *_PROVEN_DANGEROUS_VERB_PATTERNS_CPP205,
    *_SED_INPLACE_LONG_FORM_FOR_LETHALITY,
)


def _matches_proven_dangerous_lethality_verb(stripped_command: str) -> bool:
    """Whether *stripped_command* — already put through
    `is_tier3_dangerous_for_lethality`'s quote-mask / `/dev/null` / contained-
    redirect strips — matches a verb this module proves dangerous regardless
    of its target (cpp#205 case a): the union of every `TIER3_PATTERNS` entry
    EXCEPT its own trailing generic-redirect catch-all
    (`_TIER3_VERB_PATTERNS_FOR_LETHALITY`), plus the new verbs enumerated in
    `_PROVEN_DANGEROUS_VERB_PATTERNS_CPP205`, plus the long-form sed in-place
    twin `_SED_INPLACE_LONG_FORM_FOR_LETHALITY` (cpp#274). Never consulted by the
    REFUSAL path (`is_tier3_dangerous`); LETHALITY only."""
    return any(
        p.search(stripped_command) for p in _LETHALITY_VERB_PATTERNS
    )


# ── cpp#278: terminal-form registry — the single derivation the hint and its ──
# drift-guard test both consume (mika#2634).
#
# Three pilots were killed in 24 h (93bac846, c722b251, debf318f) by an ad-hoc
# "shell probe": each wanted to OBSERVE a shell/git behaviour (a captured stderr,
# a git state, a redirect) and ran a script instead of writing a test. The
# model-facing hint (`DENIED_BASH_PATTERNS_HINT`, below) already named the refused
# patterns, but did NOT say which ones also END THE SESSION (no retry, no
# recovery) rather than merely returning an adaptable `tool_result` error — nor
# what to reach for instead. Per-ticket instructions after each death do not
# scale; the fix says it once, in the one place every pilot reads.
#
# This registry is that single source of truth. Each entry pairs the one-line
# "refused AND the session ends" bullet the hint renders with the EXACT tier1
# pattern object the classifier matches on, so the prose cannot drift from
# enforcement. `_render_terminal_forms_block` BUILDS the hint's terminal-forms
# section from it; `tests/test_tier1.py::test_terminal_forms_hint_derived_from_
# tier1` asserts, for every entry, that its pattern really is in the lethality
# set (a verb in `_matches_proven_dangerous_lethality_verb`'s union, or the one
# generic-redirect entry the destination veto governs) AND that its bullet is
# present in the rendered hint — so a terminal form added here (or a pattern that
# silently leaves the lethality set) forces a hint/registry update or the suite
# goes red.
#
# The other direction (AC3, cpp#278 follow-up): `test_every_lethal_pattern_is_
# hinted_or_exempted` asserts every pattern in the lethality verb set is either a
# verb-lethal entry here or an entry of `_TERMINAL_FORM_EXEMPTIONS` (below) with
# a written reason, so a lethal pattern added without that decision goes red.
# Several patterns of one family share a bullet (same string object); the
# renderer emits each distinct bullet once, keeping the hint short.
#
# `is_verb_lethal=True` → the pattern is in the lethality verb set (the verb is
# fatal: `bash -c`, `sh -c`, `eval`, `git reset --hard`, …). A few of these keep
# a target carve-out that makes some shapes survivable (`rm -rf` under
# `.pilot-scratch/`, `sed -i` on a worktree file, a read-only `<(…)`); the hint
# names the fatal case, never the carve-out, because a survivable form described
# as fatal costs nothing and the reverse kills the run. `False` → the generic
# `>`/`>>` redirect, fatal ONLY when its target is proven out-of-worktree by the
# cwd-aware destination veto (hence it is excluded from the lethality verb set).
# cpp#230: a sed `w FILE` write is judged by the destination veto, not by a verb
# pattern, so it has no registry entry of its own; it shares the `sed -i`
# bullet, whose fate it now shares.
_SED_INPLACE_BULLET = (
    "- `sed -i` / `sed --in-place` whose in-place target is outside this "
    "worktree, or a sed\n  `w FILE` write (`w`, `W`, `s/…/…/w`) whose FILE is "
    "outside it — refused AND the session ENDS."
)
_GIT_HISTORY_BULLET = (
    "- `git push --force` / `-f` (`--force-with-lease` included), "
    "`git push <remote> main`,\n  `git reset --hard`, `git branch -D` — refused "
    "AND the session ENDS. A branch name with\n  a `-…f` segment (`-of`, "
    "`-diff`, `-pdf`) is refused too, without ending it: push with\n  "
    "`git push -u origin HEAD`."
)
_PROCSUB_BULLET = (
    "- process substitution `<(…)` / `>(…)` — refused AND the session ENDS. "
    "Read both files\n  instead."
)
_SQL_BULLET = (
    "- SQL `DROP TABLE` / `DELETE FROM` anywhere in the command, even inside a "
    "quoted\n  `grep` pattern — refused AND the session ENDS. Search SQL text "
    "with the **Grep** tool."
)

_TERMINAL_FORM_REGISTRY: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    (
        "- `bash -c` / `sh -c` (running a script through a shell) — refused AND "
        "the session ENDS.",
        _BASH_C_PATTERN,
        True,
    ),
    (
        "  `sh -c` shares this fate; `xargs sh -c …` / `find … -exec sh -c …` do too.",
        _SH_C_PATTERN,
        True,
    ),
    (
        "- `eval` (evaluating a constructed string at command position) — refused "
        "AND the session ENDS.",
        _EVAL_COMMAND_POSITION_RE,
        True,
    ),
    (_SED_INPLACE_BULLET, _SED_I_SHORT_PATTERN, True),
    (_SED_INPLACE_BULLET, _SED_INPLACE_LONG_PATTERN, True),
    (
        "- a shell redirect (`>`, `>>`) whose target is outside this worktree — "
        "refused AND the session ENDS.",
        _GENERIC_REDIRECT_PATTERN,
        False,
    ),
    (
        "- `rm -rf` on an unresolved or uncontained target — refused AND the "
        "session ENDS.",
        _RM_RF_PATTERN,
        True,
    ),
    # Measured on 36 907 pilot Bash calls (~/.mika/data/pilot-transcripts,
    # 2026-10-24): `git push --force[-with-lease]` killed 47, `git reset --hard`
    # 16, `<(…)` 6, `git branch -D` 2, `grep "DELETE FROM"` 1. The two
    # `git branch -D` kills, and the 3 non-force `git push -…f` ones, were false
    # positives, closed by cpp#300.
    (_GIT_HISTORY_BULLET, _GIT_PUSH_FORCE_PATTERN, True),
    (_GIT_HISTORY_BULLET, _GIT_PUSH_F_OPTION_PATTERN, True),
    (_GIT_HISTORY_BULLET, _GIT_PUSH_PROTECTED_PATTERN, True),
    (_GIT_HISTORY_BULLET, _GIT_RESET_HARD_PATTERN, True),
    (_GIT_HISTORY_BULLET, _GIT_BRANCH_D_OPTION_PATTERN, True),
    (_PROCSUB_BULLET, _PROCSUB_IN_PATTERN, True),
    (_PROCSUB_BULLET, _PROCSUB_OUT_PATTERN, True),
    (_SQL_BULLET, _SQL_DROP_TABLE_PATTERN, True),
    (_SQL_BULLET, _SQL_DELETE_FROM_PATTERN, True),
)

# cpp#278 AC3: the lethal patterns the hint deliberately does NOT name, each with
# its reason. A pilot doing development work never reaches for these (0 of the
# 36 907 calls measured above was killed by one), and naming them would only
# lengthen the hint every pilot reads. Lethality is unchanged: they stay
# terminal; this list only records the decision not to advertise them.
_NOT_DEV_WORK = "never part of a pilot's development work; operator-only"
_BARE_WORD = (
    "matches the bare word anywhere in a refused command (a test name, a commit "
    "message); 0 of 36 907 measured calls killed, not advertised to keep the "
    "hint short"
)
_TERMINAL_FORM_EXEMPTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (_CARGO_PUBLISH_PATTERN, f"release to crates.io: {_NOT_DEV_WORK}"),
    (_GH_LABEL_MUTATE_PATTERN, f"repo label admin: {_NOT_DEV_WORK}"),
    (_CHMOD_R_PATTERN, f"recursive permission change, system administration: {_NOT_DEV_WORK}"),
    (_CHOWN_R_PATTERN, f"recursive ownership change, system administration: {_NOT_DEV_WORK}"),
    (_DD_PATTERN, f"raw block-device copy; {_BARE_WORD}"),
    (_MKFS_PATTERN, f"filesystem creation; {_BARE_WORD}"),
    (_TRUNCATE_PATTERN, f"file truncation; {_BARE_WORD}"),
    (_FORK_BOMB_PATTERN, "a fork bomb is never a legitimate command"),
)


def _render_terminal_forms_block() -> str:
    """The TERMINAL-forms section of ``DENIED_BASH_PATTERNS_HINT``, rendered from
    ``_TERMINAL_FORM_REGISTRY`` so the hint text is DERIVED from the same tier1
    pattern objects the classifier enforces (cpp#278). Distinct bullets are
    emitted once each, in registry order; see the registry's block comment for
    the drift guard."""
    bullets = "\n".join(dict.fromkeys(entry[0] for entry in _TERMINAL_FORM_REGISTRY))
    return (
        "## These forms do not just get refused — they END the session\n"
        "\n"
        "Most denials come back as a `tool_result` error you can adapt to and "
        "retry.\n"
        "The forms below do NOT: the refusal ALSO ends the session immediately, "
        "with\n"
        "no retry and no recovery. Never reach for one:\n"
        "\n"
        f"{bullets}\n"
        "\n"
        "To OBSERVE a shell or git behaviour (a captured stderr, a git state, a\n"
        "redirect outcome), do NOT script it — a one-shot probe that trips a form\n"
        "above kills the run. Instead, WRITE A TEST in the repo's own harness (the\n"
        "durable, re-runnable way to pin a behaviour), OR run ONE simple command "
        "per\n"
        "call with LITERAL relative paths under `.pilot-scratch/` — no variable, no\n"
        "`;`/`&&`, and no sub-shell.\n"
        "\n"
        "Never `pip install` on the host (it clobbers the shared launcher); to "
        "test,\n"
        "use `uv run` in a clone or a throwaway venv."
    )


# ── cpp#236 (ADMISSION): an operator char inside a quoted token is not an ──────
# operator for TIER3_PATTERNS.
#
# The generic redirect entry of `TIER3_PATTERNS` (`:231`,
# `(?<!<)>{1,2}(?!\(|&[\d-])`) is quote-blind, so it reads a `>` that bash treats
# as ordinary text — one written INSIDE a single- or double-quoted token — as a
# shell redirect. `is_tier3_dangerous` then returns True, which flips a policy
# `allow` to a deny at the chain-safety gate
# (`permissions._bash_allow_is_chain_safe`, the `and not is_tier3_dangerous(seg)`
# clause). Pilots searching for Mika plan callouts — whose shape is
# `> - **Plan:**` — were refused once per turn and burned their whole budget
# (mika#2194, mika#2606, 2026-09-30).
#
# This masks (blanks, length-preserving) every `<`/`>`/`|`/`&` that a shlex-grade
# single-pass scanner finds INSIDE a top-level single- or double-quoted token,
# then runs the UNCHANGED `TIER3_PATTERNS` on the masked string. It is the
# ADMISSION analog of the LETHALITY-path `_mask_lethality_redirect_chars`
# (`:1049`), and deliberately differs from it in two ways:
#
#   1. It masks four operator chars, not only `<`/`>` — the generalization Prime
#      ratified: a quoted `<`, `|`, or `&` is no more a shell operator than a
#      quoted `>`. (Only the `>`/`<(` cases change `is_tier3_dangerous` today —
#      no `TIER3_PATTERNS` entry matches a bare `|`/`&` — but masking all four
#      keeps the admission classifier consistent and future-proof.)
#   2. It NEVER masks inside a `$(…)` command substitution or a `` `…` `` backtick
#      region (it still tracks them, so quote state stays correct and the
#      `'"'"'` idiom and nested quotes do not desync the scanner). `$(…)`/
#      backtick are out of tier3 since mika#946; this fix leaves their handling
#      byte-identical, which is why `echo "$(cat /etc/shadow)" > x` stays refused
#      (the `> x` is a real TOP-level redirect, outside any quote).
#
# Linear (one pass, O(1) per char via `sub_bt_depth`), no regex → not a ReDoS
# surface (cpp#250). FAIL-CLOSED: an unbalanced quote/substitution (stack not
# empty at end) returns the command UNCHANGED, so a dangling-quote command stays
# flagged — the safe direction for an admission (refusal) classifier.
_ADMISSION_QUOTED_OPERATOR_CHARS = frozenset("<>|&")


def _mask_quoted_operator_chars_for_admission(command: str) -> str:
    r"""Blank every ``<``/``>``/``|``/``&`` that sits inside a TOP-level single-
    or double-quoted token, leaving every real outer operator intact. A char
    inside a ``$(…)`` command substitution or a ``` `…` ``` backtick region is
    left untouched (those are out of tier3 since mika#946). Length-preserving
    (one space per masked char), purely lexical, single linear pass.

    Unterminated quote/substitution → the command is returned UNCHANGED
    (fail-closed toward refusal — the safe direction for admission).
    """
    out = list(command)
    stack: list[str] = []          # "DQ" | "SQ" | "SUB" | "BT"
    sub_paren: list[int] = []      # nested-paren depth, one entry per SUB frame
    sub_bt_depth = 0               # SUB/BT frames currently open (O(1) "in sub?")
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        top = stack[-1] if stack else "TOP"
        if top == "SQ":            # single quotes: no escapes; only ' closes
            if ch == "'":
                stack.pop()
            elif ch in _ADMISSION_QUOTED_OPERATOR_CHARS and sub_bt_depth == 0:
                out[i] = " "
            i += 1
            continue
        if top == "BT":            # backtick substitution: \X escapes; ` closes.
            if ch == "\\" and i + 1 < n:   # Never masked (substitution body).
                i += 2
                continue
            if ch == "`":
                stack.pop()
                sub_bt_depth -= 1
            i += 1
            continue
        # top in TOP / DQ / SUB : \X is an atomic escape pair
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            stack.append("SUB")
            sub_paren.append(0)
            sub_bt_depth += 1
            i += 2
            continue
        if ch == "`":
            stack.append("BT")
            sub_bt_depth += 1
            i += 1
            continue
        if ch == '"':
            if top == "DQ":
                stack.pop()
            else:
                stack.append("DQ")
            i += 1
            continue
        if ch == "'":
            if top in ("TOP", "SUB"):   # inside "..." a ' is a literal char
                stack.append("SQ")
            i += 1
            continue
        if top == "SUB":           # substitution body: track parens, never mask
            if ch == "(":
                sub_paren[-1] += 1
            elif ch == ")":
                if sub_paren[-1] > 0:
                    sub_paren[-1] -= 1
                else:
                    stack.pop()
                    sub_paren.pop()
                    sub_bt_depth -= 1
            i += 1
            continue
        if top == "DQ":
            if ch in _ADMISSION_QUOTED_OPERATOR_CHARS and sub_bt_depth == 0:
                out[i] = " "
            i += 1
            continue
        # TOP: a real outer operator — leave intact.
        i += 1
    if stack:
        return command
    return "".join(out)


# DOCTRINE: LLM-classifier permission decision (mika#1733 AC2, mika#1193)
#
# Applies per senara-solutions/mika @
# crates/mika-agent/docs/permission-decision-protocol-2026-07-06.md §AC2:
#
#   "This agent structurally cannot do X" applies to pre-classifier engine
#   gates only, NEVER to LLM classifier decisions.
#
# THIS IS THE TIER-3 CLASSIFIER ENTRY POINT — the danger-pattern denylist
# consulted by `is_safe_bash_command` after tier1 allowlist matching. Decisions
# here are POLICY (regex denylist), NOT structural gates. Agents downstream
# MUST NOT frame tier-3 denials as "structurally cannot" — same discipline
# as tier-1 above. Companion pre-classifier structural gates in mika-agent:
# `validate_dispatch_readiness`, `is_unauthorized_webhook_dispatch` (see the
# tier-1 anchor above for the retirement reference — mika#1193).
def is_tier3_dangerous(command: str) -> bool:
    # cpp#236: an operator char (`<`/`>`/`|`/`&`) inside a top-level quoted token
    # is ordinary text to bash, not a shell operator — mask it before the
    # pattern search so the quote-blind generic-redirect entry does not
    # false-positive (e.g. `grep '> - **Plan:**' f`). `$(…)`/backtick bodies are
    # left byte-identical (out of tier3 since mika#946); an unbalanced quote
    # returns the command unchanged (fail-closed → stays flagged).
    masked = _mask_quoted_operator_chars_for_admission(command)
    # Strip universal fd-to-/dev/null silencing before the dangerous-pattern
    # check (see _FD_DEVNULL_RE comment). The strip is invisible to all other
    # patterns; only the bare-`>` redirect pattern is affected.
    stripped = _FD_DEVNULL_RE.sub("", masked)
    return any(p.search(stripped) for p in TIER3_PATTERNS)


# cpp#130: a plain STDOUT redirect whose target is the inert /dev/null sink
# (`>/dev/null`, `>>/dev/null`, `1>/dev/null`, with or without a space before the
# path) trips the bare-`>` TIER3_PATTERNS entry. `_FD_DEVNULL_RE` above only
# strips an fd-NUMBERED redirect (`\d+>/dev/null`), so the bare `>` form still
# classes tier3-dangerous. That is CORRECT for the REFUSAL — a `>` redirect is
# not an allow-listed idiom, so is_tier3_dangerous keeps returning True and the
# command stays denied — but WRONG for LETHALITY: `/dev/null` writes nowhere, so
# ending the run over it is the two-character life-or-death gap cpp#130 names
# (`grep … >/dev/null` dies while `… 2>&1 | tail` survives). This regex strips a
# stdout/append redirect whose target is exactly /dev/null, mirroring
# `_FD_DEVNULL_RE`'s trailing-boundary lookahead so `/dev/null/../etc/passwd`,
# `/dev/nullified`, and `/dev/null.txt` do NOT strip and stay fatal.
_STDOUT_DEVNULL_RE = re.compile(r"\d*>{1,2}\s*/dev/null(?![/\w.])")


# ── cpp#203: `sed -i` targeting the inert /dev/null sink is not lethal ───────
#
# mika#1686 comment 5844642872 (deny-death instance #1, mika#2532 impl): the
# incident command
#     sed -i 's/.../ X/' /dev/null; grep -n "created_by_session" crates/m.rs
# measures `policy=allow(rule_id=bash-grep)` (first-match on the innocent
# `grep`, which would run) but `_denial_is_terminal=True` — the `sed -i`
# segment alone kills the session. TIER3_PATTERNS' `sed -i` entry (`:172`)
# matches on the FLAG alone, regardless of target — correct for the REFUSAL
# (`sed -i` is not an allow-listed idiom, so the command must stay denied)
# but wrong for LETHALITY when the target writes nowhere.
#
# Unlike cpp#130's `>/dev/null` just above, `/dev/null` here is NOT a shell
# redirect target — it is sed's own in-place-edit FILE ARGUMENT, a different
# grammar position entirely. No `<`/`>` character appears anywhere in
# `sed -i 's/a/b/' /dev/null`, so none of `_STDOUT_DEVNULL_RE`,
# `_strip_contained_redirects`, or the `_REDIRECT_RE` extraction they rest on
# ever see it. This is therefore a NEW narrowing, not a reapplication of the
# redirect-stripping machinery — but it reuses cpp#130's exact /dev/null
# RECOGNITION: the same literal target text and the same trailing-boundary
# lookahead `(?![/\w.])`, so `/dev/null.txt`, `/dev/nullified`, and
# `/dev/null/../etc/passwd` stay exactly as fatal as cpp#130 already keeps
# them for redirects (no new recognition invented, per cpp#203 scope B).
#
# Scoped deliberately narrow — lethality only, no admission change:
#   - Only the bare flag shape `TIER3_PATTERNS` itself matches (`-\w*i|
#     -i\w*`, same alternation) — so this narrowing can never fire on a
#     command the flag pattern would not have matched anyway. NARROWER than
#     that shape in one respect: whitespace is required immediately after
#     the flag, so a backup-suffix flag glued to `-i` (`-i.bak`, `-i_orig`)
#     does not match here and stays lethal — an intentional, undemonstrated
#     shape, not the mika#1686 incident, left on the fail-closed side.
#   - At most ONE script/expression argument between the flag and the
#     target — single-quoted, double-quoted, or one bare token (no
#     separator characters). A second flag, a second script argument, or
#     anything else between the flag and `/dev/null` is not this shape and
#     is left untouched: the regex fails to match and the command stays
#     lethal (fail-closed).
#   - `/dev/null` must be the LAST token before a compound-command
#     separator (`;`, `&`, `|`, `)`) or end-of-string — i.e. `/dev/null` is
#     the ONLY file operand `sed -i` receives on this segment. A SECOND,
#     real target — `sed -i 's/a/b/' /dev/null realfile.rs` — does NOT
#     match: the lookahead after `/dev/null` fails on the trailing
#     `realfile.rs`, so the whole match fails and the command stays lethal.
# A dangerous verb elsewhere in the same or a later compound segment is
# unaffected — this narrowing only ever blanks the exact `sed -i <script>?
# /dev/null` text it matched, exactly as `_STDOUT_DEVNULL_RE.sub(" ", …)`
# does for its own match, never anything outside it.
_SED_I_DEVNULL_RE = re.compile(
    r"\bsed\s+(?:-\w*i|-i\w*)\b"
    r"(?:\s+(?:'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|[^\s;&|]+))?"
    r"\s+/dev/null(?![/\w.])"
    r"(?=\s*(?:[;&|)]|$))"
)


# ── Contained redirect targets are not on their own session-fatal (cpp#154) ───
#
# cpp#130 (just above) removed ONE redirect target from the lethality class: the
# inert `/dev/null` sink. Its own docstring left the rest as debt — "widening the
# exemption to in-worktree targets is left to the destination veto
# (`permissions._destination_veto_reason`)". cpp#154 measured that the
# destination veto could not carry it AT THE TIME: `_segment_write_kind`
# classified only `cp`/`mv`, `mkdir` and `git show >`, so a redirect was
# invisible to it — `echo hi > /etc/passwd` returned
# `_destination_veto_reason = None`. cpp#154 therefore landed the widening HERE
# instead, as a LETHALITY-only narrowing. cpp#155 later taught
# `_segment_write_kind` to classify redirects too (so `_destination_veto_reason`
# now ALSO covers this class, on both the allow and deny routes), but that is
# an additive, independent check — this function keeps answering its own
# question (is an already-refused, never-executed command's redirect lexically
# contained) exactly as it did before, unaffected by cpp#155.
#
# What it buys, measured: three claude-pilot sessions on mika#2158 died in one
# day (2026-09-04) on a denial whose CAUSE was pure FORM — a chain
# `_bash_allow_is_chain_safe` cannot honour — while the command only wrote a
# working file. Callbacks `193e368c` (~47 min) and `ce63ad41` (~1 h) on
# `mkdir -p … && for n in …; do gh issue view … > …/$n.md 2>…/$n.err …; done`;
# `0c3ba346` on `cat > /tmp/probe_test.rs <<'EOF' … python3 - <<'PY' …` — 155
# turns, 8 commits pushed, PR never opened. The refusal is CORRECT in all three
# (the chain really is unsafe); only its lethality was not.
#
# The mechanism is LEXICAL, never resolved on disk — the same load-bearing
# choice `_is_sanctioned_tmp_scratch` documents at `permissions.py:922-968`: an
# earlier version of THAT fix called `Path.resolve()` and broke the cpp#38
# symlink-escape tests, because a worktree symlink crafted to resolve into
# `/tmp` got exempted although the pilot never spelled `/tmp`. Matching the
# LITERAL operand text closes that. Nothing here touches the filesystem, and
# `is_tier3_dangerous_for_lethality` keeps its `(command: str) -> bool`
# signature — no `cwd` is threaded in.
#
# EXTRACTED forms (they name a file; the target is validated):
#   `>`  `>>`  `N>`  `N>>`   — with or without a space before the target
#   `&>` `&>>`               — combined stdout+stderr; these DO write a file
# IGNORED forms (they name no file; leaving them in place keeps the generic `>`
# pattern matching, so lethality holds — fail-closed by construction):
#   `>&M` `N>&M`             — fd duplication (`2>&1`), operand is a descriptor
#   `>&-`                    — fd close
#   `>(` `<(`                — process substitution, already covered by its own
#                              `>\(` / `<\(` entries in TIER3_PATTERNS
#
# `[ \t]*` and NOT `\s*` between the operator and the target is load-bearing: a
# real redirect operand always sits on the same line, and `\s*` would let a
# line-final `>` swallow the FIRST TOKEN OF THE NEXT LINE as its target — so
# `"echo done >\nbash -c 'id'"` would strip to `"echo done   -c 'id'"` and lose
# the `bash -c` match. Blanking a redirect must never blank a verb.
_REDIRECT_RE = re.compile(
    r"(?P<op>(?:&|\d*)>{1,2})"
    r"(?:(?P<ignored>&[\d-]|\()|[ \t]*(?P<target>[^\s;&|<>()]*))"
)

# Same charset as cpp#143's `_TMP_SCRATCH_MKDIR_RE` (`[\w./-]`) PLUS `$`, `{`,
# `}` for parameter expansion and `@` (ordinary in a filename). The `$` is not
# decoration: the two `mkdir` deaths redirect to `/tmp/2158bodies/$n.md`, so a
# charset that excluded `$` would let AC3 fail while claiming to fix the ticket.
# The residue is named and bounded — a MID-PATH `$n` could expand at runtime to
# `../../x` and the lexical test would not see it — but the command is NEVER
# EXECUTED (we are deciding the lethality of an already-pronounced refusal, so
# no byte is written), and no probing oracle opens, because this class is
# refused by its FORM: no spelling of the destination flips a chain-unsafe
# denial into an allow.
#
# A LEADING `$` is a different matter and is rejected outright below: `$HOME/x`,
# `${HOME}/.bashrc` and `$OLDPWD/y` name the same destinations as `~/x`, and
# admitting them would make the `~` disqualifier one respelling away from
# useless. A `$` that is not the head of a parameter name — `$(whoami)`, a bare
# or trailing `$` — is rejected for the same reason: the target text names
# nothing this predicate can reason about, so it fails closed.
_CONTAINED_REDIRECT_TARGET_RE = re.compile(r"^[\w./$@{}-]+$")
_BARE_DOLLAR_RE = re.compile(r"\$(?![A-Za-z_{])")


def _is_lexically_disqualified_redirect_target(dest: str) -> bool:
    """Whether a LITERAL redirect target text is disqualified OUTRIGHT — never a
    write destination any part of this module will accept, no matter what
    ``cwd``/worktree it is weighed against, and never handed to
    ``Path.resolve()`` (cpp#38's ``is_within_project``) to find out.

    This is the SAME disqualifier set `_is_contained_redirect_target` has
    always used for `~`/leading-`$`/`..`/a disallowed charset/a bare `$` — see
    that function's own docstring and cpp#154 plan D3 for why those must fail
    closed BEFORE any resolve: `is_within_project` does no shell-expansion, so
    `Path(cwd) / "~/x"` or `Path(cwd) / "$VAR/x"` would resolve to literal
    same-named subdirectories INSIDE the worktree and wrongly read as
    contained — the opposite of what bash would actually do.

    Extracted as its own predicate (cpp#176) so `_destination_veto_reason` can
    tell "disqualified outright" apart from "merely fails the /tmp/ prefix
    literal" — an absolute path that fails ONLY the latter is not disqualified
    here: it is a worktree-containment CANDIDATE the caller may still route
    through `is_within_project`. `_is_contained_redirect_target` itself is
    unchanged in behavior — it is now just this predicate plus its own final
    `/tmp/`-prefix literal — so every existing caller of that function keeps
    its exact verdict.
    """
    if not dest:
        return True
    if ".." in dest:
        return True
    if dest.startswith("~") or dest.startswith("$"):
        return True
    if _CONTAINED_REDIRECT_TARGET_RE.match(dest) is None:
        return True
    if _BARE_DOLLAR_RE.search(dest) is not None:
        return True
    return False


# ── mktemp-scratch VARIABLE targets, for LETHALITY only (cpp#201) ────────────
#
# `_is_lexically_disqualified_redirect_target` (just above) answers ONE
# question — "never a write destination this module will accept" — and that
# answer is correct and UNCHANGED for the REFUSAL: `~`, `..`, a bad charset,
# and any `$`-bearing operand are all denied fail-closed alike, because none
# of them can be proven safe. This block does NOT touch that predicate.
#
# The temptation (rejected, kept here as a named non-choice so it is not
# re-attempted) was to read ANY `$`-bearing disqualified target as merely
# "cannot be proven ANYTHING, therefore not worth killing the session over".
# That reading is WRONG and was caught by the test suite itself:
# `test_cpp154_home_expansion_target_stays_terminal` /
# `test_leading_expansion_target_stays_lethal` /
# `test_real_redirect_stays_lethal` (cpp#154 D3, cpp#157 AC replay) pin
# `$HOME/x`, `${HOME}/x`, `$OLDPWD/y`, `$(whoami)` and a bare `$` as staying
# TERMINAL, on purpose: "`$HOME/x` names the same destination as `~/x`;
# admitting it would make the `~` rejection one respelling away from
# useless." A blanket `$`-means-survivable rule silently reopens exactly
# that hole — an actual regression on a ratified invariant, not a
# conservative-but-safe widening. Confirmed by running that batch: it fails
# 5 pre-existing tests, none of which this ticket's incident touches.
#
# The actual incident (mika#2458: `T=$(mktemp -d); cat >"$T/log"`) is a
# NARROWER and qualitatively different shape than `$HOME`: `T` is not an
# ambient environment variable an attacker (or a confused pilot) can alias
# to an arbitrary path — it is assigned, in the SAME command, from the
# literal output of `mktemp`, a fixed system utility with a well-known
# contract (a fresh path under `$TMPDIR`/`/tmp` unless a template argument
# says otherwise, which the ticket's shape never supplies). That is provable
# LEXICALLY, without resolving anything on disk (cpp#143's rule holds: never
# resolve to GRANT — this doesn't; it recognizes a fixed textual idiom, the
# same way `_is_sanctioned_pure_heredoc` recognizes the `bash-cat-heredoc-tmp`
# idiom). So the cut actually drawn is: a redirect target whose disqualified
# form is `$VAR`/`"$VAR"`/`${VAR}` (optionally followed by a safe, `..`-free
# relative tail) is treated as a `/tmp`-scratch carve-out for LETHALITY ONLY
# when the SAME command assigns `VAR` from `$(mktemp …)` or `` `mktemp …` ``
# — never for any other variable, however spelled. `$HOME`, `${HOME}`,
# `$OLDPWD`, `$(whoami)`, a bare `$` all fail the "assigned from mktemp
# here" test and stay exactly as lethal as before — the 5 tests above are
# unmodified and pass unchanged.
_MKTEMP_ASSIGNMENT_RE = re.compile(
    r"(?<![\w$])([A-Za-z_][A-Za-z0-9_]*)="
    r"(?:\$\(\s*mktemp\b[^)]*\)|`\s*mktemp\b[^`]*`)"
)

# The target-side match: an (already-disqualified) operand whose ENTIRE text
# is an optional leading quote, a `$VAR`/`${VAR}` reference, and a safe
# relative tail — no `..` segment anywhere in the tail (a traversal out of
# the mktemp directory is never carved out, even if `VAR` itself is
# legitimate), and no further `$`/other metacharacter, mirroring the same
# fail-closed charset discipline `_CONTAINED_REDIRECT_TARGET_RE` already
# applies. Anchored both ends — a target that is MOSTLY a var reference but
# has trailing garbage does not match and falls through to the ordinary
# "stays fatal" path.
_MKTEMP_SCRATCH_TARGET_RE = re.compile(
    r'^"?\$\{?(?P<var>[A-Za-z_][A-Za-z0-9_]*)\}?(?P<tail>[\w./-]*)"?$'
)


def _mktemp_scratch_variable_names(command: str) -> frozenset[str]:
    """Every variable name the command assigns, anywhere in its raw text, from
    `$(mktemp …)` or `` `mktemp …` `` (cpp#201).

    Scans the WHOLE command text rather than per-segment: the assignment and
    the redirect that consumes it are almost always different
    `_split_compound_command` segments (`T=$(mktemp -d)` then, later,
    `cat >"$T/log"`), so a per-segment view would never see both at once.
    Deliberately does not try to tell an assignment that executes from one
    that merely appears as inert heredoc BODY text — the worst case of that
    imprecision is a slightly-too-generous LETHALITY carve-out on a command
    that is, either way, still fully REFUSED (this function is never
    consulted by anything that grants an allow); bounded and named here
    rather than solved, matching this ticket's scope.
    """
    return frozenset(m.group(1) for m in _MKTEMP_ASSIGNMENT_RE.finditer(command))


def _is_mktemp_scratch_redirect_target(command: str, dest: str) -> bool:
    """Whether the (already-disqualified) redirect target ``dest`` is rooted at
    a variable that ``command`` itself assigns from `mktemp`'s own output
    (cpp#201) — see the block comment above for the full boundary and why it
    is drawn this way rather than on the mere presence of ``$``.

    Requires the caller to have already established
    ``_is_lexically_disqualified_redirect_target(dest)`` — mirrors every
    other helper in this module, which never re-derives a precondition its
    caller already holds. Consulted ONLY for LETHALITY (cpp#201); the
    REFUSAL keeps denying every disqualified operand alike, mktemp-rooted or
    not — see `permissions._destination_veto_reason`'s per-target loop and
    `is_tier3_dangerous`, neither of which calls this.
    """
    m = _MKTEMP_SCRATCH_TARGET_RE.match(dest)
    if m is None:
        return False
    if ".." in m.group("tail"):
        return False
    return m.group("var") in _mktemp_scratch_variable_names(command)


# ── ce-* /tmp scratch sanction: uid token + same-command var tracing (mika#2562) ─
#
# The compound-engineering ce-* skills open EVERY /mika pipeline step with this
# preamble (SKILL.md step 6, single Bash string, multi-line):
#
#     SCRATCH_ROOT="/tmp/compound-engineering-$(id -u)"
#     (umask 077; mkdir -p "$SCRATCH_ROOT") || exit 1
#     chmod 700 "$SCRATCH_ROOT" || exit 1
#
# cpp#143 already sanctions a LITERAL /tmp scratch mkdir (`_is_sanctioned_tmp_
# scratch`, `_TMP_SCRATCH_MKDIR_RE = ^/tmp/(?!.*\.\.)[\w./-]+$`). Two things put
# the ce-* scratch OUTSIDE that literal recognition, and cpp#218's `$`-rooted
# `mkdir` veto (`permissions._destination_veto_reason`) then turned the resulting
# refusal TERMINAL — killing the pilot at the top of every ce-* step (mika#2562):
#
#   * AXIS A — the mkdir target is a VARIABLE (`$SCRATCH_ROOT`), not the literal.
#   * AXIS B — the assigned VALUE carries a `$(id -u)` command substitution, so
#     `_TMP_SCRATCH_MKDIR_RE`'s `[\w./-]` charset rejects it even as a literal.
#
# These two helpers extend the cpp#143 recognition on BOTH axes, each TIGHTLY
# bounded — the same discipline as cpp#201's mktemp same-command tracing
# (`_is_mktemp_scratch_redirect_target` above), which this mirrors:
#
#   * Axis B is a LITERAL WHITELIST of exactly the benign uid tokens
#     (`$(id -u)`, `` `id -u` ``, `$UID`, `${UID}`, `$EUID`, `${EUID}`) — never
#     arbitrary `$(...)` or `$VAR`. A path with ANY other substitution
#     (`/tmp/x-$(whoami)`, `/tmp/x-$(rm -rf /)`, `/tmp/$OTHER`) still fails,
#     because after replacing ONLY the whitelisted tokens the remainder must
#     match the plain-`/tmp`-scratch charset, which admits no residual
#     `$`/backtick/`(`/`)`. The uid-token regex is anchored so a decorated
#     subst (`$(id -u; rm -rf /)`, `$(id -u$(evil))`) never matches the token
#     and its metacharacters survive into the charset check, which rejects them.
#   * Axis A resolves a `$VAR`/`${VAR}` mkdir/chmod target to a `/tmp`-scratch
#     literal ONLY when the SAME command string assigns that var to such a
#     literal (uid-tolerant). A var with no same-command assignment, or one
#     assigned to a NON-`/tmp` value (`X="/etc/evil"`), is not recognized and
#     stays refused by the ordinary cpp#218 / cpp#38 veto. A traversal tail on
#     the reference (`"$SCRATCH_ROOT/../etc"`) is not a bare var reference, so it
#     never matches and stays refused too.
#
# LEXICAL only — no `Path.resolve`, no filesystem access — matching cpp#143's own
# rule (never resolve to GRANT). Consulted ONLY by `permissions._is_sanctioned_
# tmp_scratch`; `is_tier1_auto_approve` and every YAML rule are untouched.
_UID_TOKEN_RE = re.compile(
    r"\$\(\s*id\s+-u\s*\)"          # $(id -u)  (optional inner whitespace)
    r"|`\s*id\s+-u\s*`"             # `id -u`
    r"|\$\{UID\}|\$\{EUID\}"        # ${UID} / ${EUID}
    r"|\$UID(?![A-Za-z0-9_])"       # $UID   (not a longer name like $UIDFOO)
    r"|\$EUID(?![A-Za-z0-9_])"      # $EUID
)

# Same charset as `_TMP_SCRATCH_MKDIR_RE` in permissions.py — kept in lockstep
# (the uid-token substitution below reduces to exactly this after masking).
_CE_SCRATCH_TMP_RE = re.compile(r"^/tmp/(?!.*\.\.)[\w./-]+$")

# A `VAR=<value>` assignment whose value is a `/tmp/...` literal (quoted or bare).
# The double-quoted branch is what the real preamble uses and is the only one
# that can carry `$(id -u)` (the subst's internal space needs the quotes). The
# bare branch excludes `(`/`)`/quotes/separators so it never spans a subst.
_CE_SCRATCH_ASSIGN_RE = re.compile(
    r"(?<![\w$])(?P<var>[A-Za-z_][A-Za-z0-9_]*)="
    r"""(?:"(?P<dq>/tmp/[^"]*)"|'(?P<sq>/tmp/[^']*)'|(?P<bare>/tmp/[^\s"'`;|&()]+))"""
)

# A bare (shlex-stripped) variable reference: the WHOLE operand is `$VAR` or
# `${VAR}`, with at most one trailing `)` (the artifact of a `(subshell; mkdir
# -p "$V")` split). A tail (`$V/x`, `$V/../etc`) does NOT match — such an
# operand is not a bare scratch reference and stays under the ordinary veto.
_CE_SCRATCH_VARREF_RE = re.compile(
    r"^\$\{?(?P<var>[A-Za-z_][A-Za-z0-9_]*)\}?\)?$"
)


def _is_uid_tolerant_tmp_scratch(value: str) -> bool:
    """Axis B (mika#2562): whether ``value`` is a ``/tmp`` scratch literal that
    is plain except for the whitelisted uid tokens.

    Masks ONLY the exact uid tokens, then requires the remainder to be an
    ordinary cpp#143 ``/tmp`` scratch — so any OTHER substitution or variable in
    the path survives the mask and fails the charset. See the block comment above.
    """
    if not isinstance(value, str) or not value:
        return False
    masked = _UID_TOKEN_RE.sub("0", value)
    return _CE_SCRATCH_TMP_RE.match(masked) is not None


def _ce_scratch_variable_names(command: str) -> frozenset[str]:
    """Every var name whose EFFECTIVE (LAST-WINS) same-command assignment value is
    a uid-tolerant ``/tmp`` scratch literal (mika#2562, tightened by cpp#224).

    Mirrors ``_mktemp_scratch_variable_names``: scans the WHOLE command (the
    assignment and the mkdir/chmod that consumes it are different compound
    segments), and is only ever consulted to GRANT a recognition on a command
    that is otherwise refused — so an over-generous match on inert heredoc-body
    text is bounded to a refusal that stays a refusal.

    cpp#224 (TIGHTENING): recognition is LAST-WINS. A var is admitted ONLY if its
    LAST same-command assignment roots at scratch. ``_CE_SCRATCH_ASSIGN_RE`` gives
    the candidate vars (those with at least one ``/tmp`` assignment); for each we
    re-resolve the LAST assignment across ANY value with ``_last_assignment_value``
    and require THAT to be scratch. So ``X=/tmp/ok; X=$HOME/evil`` is NOT
    recognized — its effective value is ``$HOME/evil`` — where the old "any
    assignment roots at /tmp" scan wrongly admitted it. A scratch->scratch
    reassignment (``X=/tmp/ok; X=/tmp/still-ok``) still is recognized.
    """
    names: set[str] = set()
    for m in _CE_SCRATCH_ASSIGN_RE.finditer(command):
        var = m.group("var")
        last = _last_assignment_value(command, var)
        if last is not None and _is_uid_tolerant_tmp_scratch(last):
            names.add(var)
    return frozenset(names)


def _is_ce_scratch_variable_ref(command: str, dest: str) -> bool:
    """Axis A (mika#2562): whether the (shlex-stripped) target ``dest`` is a bare
    ``$VAR``/``${VAR}`` reference to a var ``command`` itself assigns to a
    uid-tolerant ``/tmp`` scratch literal.

    Mirrors ``_is_mktemp_scratch_redirect_target``. LEXICAL only.
    """
    m = _CE_SCRATCH_VARREF_RE.match(dest)
    if m is None:
        return False
    return m.group("var") in _ce_scratch_variable_names(command)


# --- mika#2562 correction: TRANSITIVE scratch-rooting, LETHALITY ONLY ---------
# The canonical ce-* preamble builds `RUN_DIR="$SCRATCH_ROOT/ce-…/$RUN_ID"` then
# `mkdir -p "$RUN_DIR"`. `$RUN_DIR`'s value is `$<recognized-scratch-var>/<suffix>`,
# NOT a `/tmp` literal, so axis A (`_is_ce_scratch_variable_ref`) does not admit it
# and cpp#218's `$`-rooted mkdir veto fires TERMINALLY. Pre-#218 that same preamble
# was a SURVIVABLE deny (the assignment-prefixed compound is policy default-deny,
# non-terminal — the dir was never created by that command). So the regression is
# purely the terminality. This carve restores the pre-#218 posture: it is consulted
# ONLY from the `for_lethality` veto path (see `permissions._destination_veto_reason`),
# never from an admission call, so the deny STAYS a deny and NOTHING new is admitted —
# only `_denial_is_terminal` flips to False. Same shape as the cpp#201/#209/#213
# lethality carves.
#
# Resolution is LAST-WINS (`_last_assignment_value`), so a reassignment out of scratch
# (`SR=/tmp/ok; SR=$HOME/evil; RUN=$SR/x; mkdir "$RUN"`) stays FATAL. cpp#224 made the
# DIRECT axis-A ADMISSION last-wins too (`_ce_scratch_variable_names` above), so the
# direct `X=/tmp/ok; X=$HOME/evil; mkdir "$X"` form is now REFUSED + terminal — both the
# admission axis and this lethality carve resolve the var's LAST assignment.
_ANY_ASSIGNMENT_RE = re.compile(
    r'(?<![\w$])(?P<var>[A-Za-z_][A-Za-z0-9_]*)='
    r'(?:"(?P<dq>[^"]*)"|\'(?P<sq>[^\']*)\'|(?P<bare>[^\s;|&()<>]*))'
)
_TMPDIR_DEFAULT_RE = re.compile(r"^\$\{TMPDIR:?-/tmp\}(?P<rest>/.*)$")
_TRANSITIVE_VAR_PREFIX_RE = re.compile(
    r"^\$\{(?P<vb>[A-Za-z_][A-Za-z0-9_]*)\}(?P<tb>/.*)$"
    r"|^\$(?P<v>[A-Za-z_][A-Za-z0-9_]*)(?P<t>/.*)$"
)
_TRANSITIVE_SCRATCH_MAX_DEPTH = 8

# cpp#272: the repo-PRESCRIBED disposable-scratch root — `.pilot-scratch/` in the
# pilot's worktree (the SAME root cpp#213/#38's `rm` sink already confines to,
# `rm_confined_to_pilot_scratch`). It joins the derived-scratch resolver alongside
# the `/tmp` roots (cpp#266) and `$(mktemp -d)` (cpp#270) in TWO spellings:
#
#   * WORKTREE-RELATIVE `.pilot-scratch/<path>` — no leading `/`, no `..` anywhere.
#   * `$PWD/.pilot-scratch/<path>` / `${PWD}/.pilot-scratch/<path>` — rooted at the
#     pilot's cwd (`$PWD`, a fixed shell-set root) then `.pilot-scratch`. `$PWD`
#     needs no same-command assignment (unlike an ordinary prefix var), but the
#     TAIL after it must ITSELF root at `.pilot-scratch` — so `$PWD/foo` (not under
#     `.pilot-scratch`) and `$PWD/../x` (`..` tail) are NOT scratch.
#
# LEXICAL only (cpp#143: never resolve to GRANT — this recognizes a fixed textual
# root, like the `/tmp`/mktemp recognizers). A literal `..` is rejected at every
# level; a `$`-bearing component is not a literal `.pilot-scratch` root and falls
# through to the transitive var resolution. Consulted ONLY on the `for_lethality`
# path (same as the whole transitive resolver) — admission is byte-identical.
_PILOT_SCRATCH_REL_RE = re.compile(r"^\.pilot-scratch(?:/[\w./-]*)?$")
_PWD_PREFIX_RE = re.compile(r"^\$(?:\{PWD\}|PWD)/(?P<tail>.+)$")


def _is_pilot_scratch_rel(value: str) -> bool:
    """Whether ``value`` is a worktree-relative ``.pilot-scratch`` scratch root
    (``.pilot-scratch`` or ``.pilot-scratch/<path>``) carrying no ``..`` — the
    repo-prescribed disposable-scratch root (cpp#272, twin of cpp#213's `rm`
    sink). LEXICAL; a ``$``-bearing path is not a literal root and returns
    ``False`` (it stays for the transitive var resolution in
    ``_value_roots_at_scratch``)."""
    if not isinstance(value, str) or not value:
        return False
    if ".." in value:
        return False
    return _PILOT_SCRATCH_REL_RE.match(value) is not None


# cpp#272 gate-KO (MPC re-gate of head `f032790`): a command that CREATES A LINK
# (`ln`, `ln -s`, `ln -sf`, … or GNU `link`, or `cp` with the symbolic-link flag
# `-s`/`--symbolic-link`) DEFEATS the worktree-relative
# `.pilot-scratch` confinement — a purely LEXICAL, pre-exec classifier cannot
# know the target of a symlink the SAME script plants under `.pilot-scratch`
# stays in-worktree. The killer:
#
#     D=.pilot-scratch/x; ln -s /etc "$D/l"; printf x > "$D/l/passwd"
#
# plants `.pilot-scratch/x/l -> /etc`, then writes THROUGH it to `/etc/passwd`:
# the write LOOKS worktree-relative to the resolver but escapes confinement. So
# the `.pilot-scratch` carve FAILS CLOSED — the mere presence of a link creator
# at COMMAND POSITION anywhere in the compound re-terminalizes it (LETHALITY-ONLY,
# the whole resolver is `for_lethality`-gated; the deny is byte-identical). This
# is the derived-var twin of what `_redirect_destination_veto_reason` (cpp#154)
# already does for LITERAL redirects by resolving the path to RETAIN lethality.
#
# SCOPED to the `.pilot-scratch` branch of `_value_roots_at_scratch` ONLY: the
# `/tmp`/mktemp roots return earlier (they already veto absolute/`..` targets, so
# a planted symlink CHILD there is the known, accepted lexical residue — out of
# scope), and ONLY the `.pilot-scratch` carve this PR introduced newly admits a
# worktree-relative tree a planted symlink could redirect.
#
# COMMAND-POSITION discipline mirrors the reads-only scanner / the shared
# `_EVAL_COMMAND_POSITION_RE`: the creator is recognized only as the executed
# command head of a (quote-aware) `_split_compound_command` segment — behind the
# same leading keywords (`then|do|else|elif|!`), env-assignment prefixes, and
# exec-prefix chain (`sudo|env|exec|command|nohup|time|xargs` + flags) that an
# `eval` is recognized behind. An `ln` GLUED in a path (`$D/ln`, `/usr/bin/ln`),
# named as an ARGUMENT (`echo ln -s`), or quoted inside a string (`printf 'ln'`)
# is NOT a command head and does NOT trigger — so the carve's positives survive.
#
# `cp` is a link creator ONLY WITH the symbolic-link flag (`-s`, grouped `-rs`/
# `-sf`, or `--symbolic-link`) — `cp -s /etc "$D/l"` plants a symlink exactly like
# `ln -s`. An ORDINARY `cp` (no `-s`) is a plain copy, NOT a link creator, and must
# NOT trigger (else a legitimate `cp a "$D/b"` / `cp -r src "$D/"` in a
# `.pilot-scratch` script is wrongly terminalized). The short flag is matched
# case-sensitively (lowercase `s` = symbolic; `-S` is cp's `--suffix`, which takes
# an argument and is NOT symbolic); `--` ends option parsing.
_LINK_CREATOR_COMMANDS: frozenset[str] = frozenset({"ln", "link"})
_LINK_EXEC_PREFIXES: frozenset[str] = frozenset(
    {"sudo", "env", "exec", "command", "nohup", "time", "xargs"}
)
_LINK_LEADING_KEYWORDS: frozenset[str] = frozenset(
    {"then", "do", "else", "elif", "!"}
)
_LINK_ASSIGNMENT_RE: re.Pattern[str] = re.compile(r"^[A-Za-z_]\w*\+?=")


def _segment_leading_tokens(segment: str) -> list[str]:
    """The whitespace-separated tokens of ``segment``, splitting OUTSIDE single-
    and double-quoted regions (via the shared ``_quote_spans``) so a quoted
    space never breaks a token and a quoted separator is inert. Leading
    ``(``/``{`` group-openers are shed so a subshelled/grouped command head is
    still reachable. Used only to read a segment's COMMAND HEAD, so it does not
    need to be a full shell parser."""
    spans = {start: end for start, end, _closed in _quote_spans(segment)}
    tokens: list[str] = []
    n = len(segment)
    i = 0
    cur: list[str] = []
    while i < n:
        if i in spans:  # a quoted region: opaque, part of the current token
            cur.append(segment[i : spans[i]])
            i = spans[i]
            continue
        ch = segment[i]
        if ch.isspace():
            if cur:
                tokens.append("".join(cur))
                cur = []
            i += 1
            continue
        if ch in "({" and not cur and not tokens:
            # a leading group-opener — shed it so `(ln -s …` / `{ ln -s …`
            # exposes the real head; glued mid-token it stays part of the token.
            i += 1
            continue
        cur.append(ch)
        i += 1
    if cur:
        tokens.append("".join(cur))
    return tokens


def _cp_args_create_symlink(args: list[str]) -> bool:
    """Whether a ``cp`` invocation's ARGUMENT tokens carry the symbolic-link flag
    — `-s` (incl. grouped bundles `-rs`/`-sf`), or the long `--symbolic-link`.
    `cp -s` plants a symlink exactly like `ln -s`. A plain `cp` (no `-s`) is a
    copy, NOT a link creator, so it returns ``False`` (the legitimate positive
    survives). Case-sensitive: lowercase `s` is symbolic, `-S` (cp's `--suffix`,
    takes an argument) is not; a bare ``--`` ends option parsing (fail-open to
    operands — no short `s` filename can falsely trigger past it)."""
    for raw in args:
        tok = raw.strip("\"'")
        if tok == "--":  # end of options; the rest are operands
            return False
        if tok == "--symbolic-link" or tok.startswith("--symbolic-link="):
            return True
        if tok.startswith("--"):  # any other long option — never symbolic here
            continue
        # a short-option bundle (`-s`, `-rs`, `-sf`); the part before any `=` is
        # the flag cluster. Lowercase `s` ⇒ symbolic-link.
        if (
            tok.startswith("-")
            and len(tok) > 1
            and "s" in tok[1:].split("=", 1)[0]
        ):
            return True
    return False


def _command_creates_link(command: str) -> bool:
    """Whether ``command`` runs a link-creating command at a COMMAND POSITION
    anywhere in the compound (cpp#272 gate-KO): ``ln``/``link`` unconditionally,
    or ``cp`` WITH a symbolic-link flag (`-s`/`--symbolic-link`). FAIL-CLOSED and
    LETHALITY-ONLY; see the block comment above for why a link creator defeats the
    ``.pilot-scratch`` confinement and why it is scoped to that carve."""
    for seg in _split_compound_command(command):
        tokens = _segment_leading_tokens(seg)
        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            if not tok:
                idx += 1
                continue
            if tok in _LINK_LEADING_KEYWORDS:  # command-opening keyword prefix
                idx += 1
                continue
            if _LINK_ASSIGNMENT_RE.match(tok):  # env-assignment prefix `FOO=bar`
                idx += 1
                continue
            if tok.startswith("-"):  # a flag of a preceding exec-prefix — skip
                idx += 1
                continue
            if tok in _LINK_EXEC_PREFIXES:  # sudo/env/exec/… chain — head is next
                idx += 1
                continue
            # First real command head of this segment. Strip surrounding quotes
            # so a quoted head (`"ln"`) still counts. `ln`/`link` create a link
            # unconditionally; `cp` only WITH a symbolic-link flag among its args.
            # A creator NAMED later in the same segment is an ARGUMENT, not a head,
            # so decide on the head and move to the next segment (`mkdir …; ln -s`
            # still trips on its own segment).
            head = tok.strip("\"'")
            if head in _LINK_CREATOR_COMMANDS:
                return True
            if head == "cp" and _cp_args_create_symlink(tokens[idx + 1 :]):
                return True
            break
    return False


# cpp#265: a `VAR=value` assignment anchored at the START of a (lstripped)
# segment — the only position where bash actually performs an assignment. The
# flat `_ANY_ASSIGNMENT_RE` above also matches `VAR=…` text that merely appears
# INSIDE a quoted argument (`echo "RUN_DIR=$RUN_DIR"`), which the LAST-WINS
# transitive resolver then wrongly took as `RUN_DIR`'s final value — the exact
# mika#1960 death. This anchored form, applied per `_split_compound_command`
# segment, counts only real assignment-prefix words. No lookbehind is needed
# (position 0 of a segment is already a command-start).
#
# cpp#268/#266 gate (hole: only a BARE `NAME=` was recognized as a
# reassignment, so `X=$(mktemp -d); export X=/etc; rm -rf "$X"` wrongly stayed
# survivable). `_LEADING_ASSIGN_OP_RE` below folds BOTH the `=` and the append
# `+=` operators into one command-start matcher, and the `$(mktemp …)` /
# `` `mktemp …` `` value is kept WHOLE in its own `mk` branch so the cpp#268
# path can tell a scratch establisher from a non-scratch reassignment in the
# same pass — every other value falls to the ordinary dq/sq/bare branches (so a
# reassignment OUT of scratch is still seen, byte-identically to the old
# `_LEADING_ASSIGNMENT_RE` for the cpp#266 path). Linear, no nested quantifier
# (cpp#250 — no ReDoS).
_LEADING_ASSIGN_OP_RE = re.compile(
    r"(?P<var>[A-Za-z_][A-Za-z0-9_]*)(?P<op>\+?=)"
    r"(?:(?P<mk>\$\(\s*mktemp\b[^)]*\)|`\s*mktemp\b[^`]*`)"
    r"""|"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<bare>[^\s;|&()<>]*))"""
)
# An optional declaration-keyword PREFIX at command start — `export`,
# `readonly`, `local`, `declare`, `typeset` — each with optional short flags
# (`-x`, `-gx`) or `--`. cpp#268/#266: the value after `NAME=` is then parsed by
# `_LEADING_ASSIGN_OP_RE` exactly like a bare assignment, so `export
# X=$(mktemp -d)` stays a scratch establisher while `export X=/etc` /
# `declare SCRATCH_ROOT=/etc` are seen as reassignments OUT of scratch
# (LAST-WINS) — not blanket-terminalized on the keyword.
_DECL_KEYWORD_PREFIX_RE = re.compile(
    r"(?:export|readonly|local|declare|typeset)\b(?:\s+(?:--|-[A-Za-z]+))*\s+"
)
# cpp#268/#266 re-gate (MPC, head `f44b43d` KO): the reassignment guard is now
# INVERTED to fail-closed. Enumerating write FORMS was whack-a-mole — it always
# missed the next one (`{ B=…; }` brace group, `IFS= read B` prefix-assignment-
# before-read, `let B=…`, `((B=…))`, default-ASSIGN `: ${B:=…}`, dynamic
# `declare "$NAME=…"`). The rule now: between a var's LAST scratch-ESTABLISHING
# assignment (the positive `$(mktemp -d)` / scratch-root source — still a
# positive recognition) and the sink, the name may appear ONLY AS A READ — a
# bare parameter expansion `$B` / `${B}` / `"$B"` / `"${B}"` using a
# NON-assigning operator (`:-` `:+` `:?` `-` `+` `?` `#` `##` `%` `%%` `/` `^`
# `,` `:off:len` or a plain `${B}`). ANY OTHER occurrence of the name — an
# assignment in any form (`B=`, keyword `export/declare/… B=`, append `B+=`), a
# default-ASSIGN `${B:=…}`/`${B=…}`, `read`/`IFS= read`/`mapfile`/`readarray`/
# `getopts B`, `let B=…`/`((B=…))`/`$((B=…))`, `printf -v B`, `unset B`,
# `for B in …`, a brace-group assignment `{ B=…; }`, `eval`, a dynamic
# `"$NAME=…"` indirection, or the name used as a command-position token — makes
# the sink TERMINAL (fail-closed). A subshell `( … )` assignment does NOT
# propagate to the current shell, so it is skipped (not a write). Reads-only,
# everything else terminal. Linear, no nested quantifier (cpp#250 — no ReDoS).
_DECL_KEYWORDS = frozenset({"export", "readonly", "local", "declare", "typeset"})
_INVERT_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _last_establishing_assignment(
    command: str, var: str
) -> tuple[int, int, str, str] | None:
    """The LAST command-START assignment ``var=<value>`` bash performs in the
    CURRENT shell, as ``(segment_index, end_offset_within_segment, kind, value)``
    — else ``None``. This is the POSITIVE source recognition (MPC keeps it); the
    inverted reads-only rule is applied AFTER it by ``_live_scratch_source``.

    Only a plain ``=`` assignment establishes (an append ``+=`` does not — it
    modifies, and so is caught as a non-read occurrence by the scan below). The
    assignment may be bare or declaration-keyword-prefixed (``export``/
    ``readonly``/``local``/``declare``/``typeset`` [-flags]); ``kind`` is
    ``"mktemp"`` for a ``$(mktemp …)`` / `` `mktemp …` `` value (kept whole,
    cpp#201/#268) and ``"value"`` otherwise (the raw value, for the cpp#265/#266
    transitive scratch-root check). LAST-WINS across ``_split_compound_command``
    segments; a subshell ``(…)`` segment does NOT propagate and never
    establishes; a ``VAR=…`` token inside a quoted argument (``echo "X=$B"``) is
    not a command-start assignment (cpp#265). Linear (cpp#250 — no ReDoS).
    """
    result: tuple[int, int, str, str] | None = None
    for idx, seg in enumerate(_split_compound_command(command)):
        rest = seg.lstrip()
        base = len(seg) - len(rest)
        # A subshell assignment does not reach the current shell → never a source.
        if rest.startswith("("):
            continue
        # A brace group DOES run in the current shell; step over the `{`.
        if rest.startswith("{"):
            inner = rest[1:].lstrip()
            base += len(rest) - len(inner)
            rest = inner
        # Optional declaration-keyword prefix (export/readonly/local/declare/
        # typeset [-flags]); its `NAME=value` parses exactly like a bare one.
        km = _DECL_KEYWORD_PREFIX_RE.match(rest)
        if km is not None:
            base += km.end()
            rest = rest[km.end() :]
        # The command-start assignment-prefix word run (`A=1 B=2 cmd`).
        while True:
            am = _LEADING_ASSIGN_OP_RE.match(rest)
            if am is None:
                break
            if am.group("var") == var and am.group("op") == "=":
                if am.group("mk") is not None:
                    result = (idx, base + am.end(), "mktemp", am.group("mk"))
                elif am.group("dq") is not None:
                    result = (idx, base + am.end(), "value", am.group("dq"))
                elif am.group("sq") is not None:
                    result = (idx, base + am.end(), "value", am.group("sq"))
                else:
                    result = (idx, base + am.end(), "value", am.group("bare"))
            base += am.end()
            rest = rest[am.end() :]
            # More leading assignment prefixes only if the next char is
            # whitespace; anything else ends the prefix run.
            if rest[:1].isspace():
                stripped = rest.lstrip()
                base += len(rest) - len(stripped)
                rest = stripped
                continue
            break
    return result


def _invert_skip_paren(text: str, i: int) -> int:
    """Index just past the ``)`` that closes the ``(`` at ``text[i]`` (quote-aware;
    an unterminated group runs to the end). Used to skip a non-propagating
    subshell and to bound an arithmetic ``((…))`` span."""
    n = len(text)
    depth = 0
    j = i
    in_single = False
    in_double = False
    while j < n:
        c = text[j]
        if in_single:
            if c == "'":
                in_single = False
            j += 1
            continue
        if in_double:
            if c == "\\" and j + 1 < n:
                j += 2
                continue
            if c == '"':
                in_double = False
            j += 1
            continue
        if c == "'":
            in_single = True
        elif c == '"':
            in_double = True
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return n


def _invert_brace_end(text: str, i: int) -> int:
    """Index just past the ``}`` that closes the ``{`` at ``text[i]`` (depth-counted)."""
    n = len(text)
    depth = 0
    j = i
    while j < n:
        c = text[j]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return n


def _invert_arith_mentions_var(text: str, var: str) -> bool:
    """Whether identifier ``var`` appears (as a read OR a write) anywhere in an
    arithmetic span ``text`` — arithmetic assigns/reads in the current shell, so
    ANY mention fails CLOSED (``let``/``((…))``/``$((…))``)."""
    return (
        re.search(r"(?<![A-Za-z0-9_])" + re.escape(var) + r"(?![A-Za-z0-9_])", text)
        is not None
    )


def _invert_brace_nonread(text: str, i: int, var: str) -> tuple[int, bool]:
    """Classify the ``${…}`` expansion opening at ``text[i]`` (``$`` then ``{``).

    Returns ``(end_index, is_nonread_of_var)``. It is a non-read of ``var`` ONLY
    when the expansion names ``var`` AND applies a default-ASSIGN operator
    (``${B:=…}`` / ``${B=…}``). Every other operator (``:-`` `:+` `:?` `-` `+`
    `?` `#` `##` `%` `%%` `/` `^` `,` `:off:len`, a bare ``${B}``, the length
    ``${#B}``, the indirect ``${!B}``) is a READ; an expansion of any OTHER var
    is a read with respect to ``var``."""
    end = _invert_brace_end(text, i + 1)
    n = len(text)
    j = i + 2
    while j < n and text[j] in "!#":  # length / indirect prefix
        j += 1
    m = _INVERT_IDENT_RE.match(text, j)
    if m is None or m.group(0) != var:
        return end, False
    k = m.end()
    if k < n:
        c = text[k]
        if c == "=":
            return end, True
        if c == ":" and k + 1 < n and text[k + 1] == "=":
            return end, True
    return end, False


def _var_has_nonread_occurrence(text: str, var: str) -> bool:
    """Whether ``text`` contains any occurrence of ``var`` that is NOT a read-only
    parameter expansion — the inverted cpp#268/#266 rule (see the block comment
    above ``_DECL_KEYWORDS``). ``text`` is one command region AFTER the
    establishing assignment; a ``True`` here fails the var closed → terminal.

    A read is ``$B`` / ``${B}`` (incl. non-assigning ``${B…}`` operators), in or
    out of double quotes. Everything else is a non-read: an assignment ``B=`` /
    ``B+=`` / keyword ``export B=`` / default-ASSIGN ``${B:=…}``, ``read``/
    ``for``/``unset``/``getopts``/``mapfile`` naming ``var``, ``printf -v B``,
    arithmetic ``((B…))``/``$((B…))``/``let B…``, a dynamic ``"$NAME=…"``
    indirection (any expansion immediately followed by ``=``), ``eval``, or the
    bare name as a command/argument token. A subshell ``(…)`` is skipped (no
    propagation). A bare name that is an ARGUMENT of a declaration keyword with
    NO ``=`` (``export -n B``, ``readonly B``) is an attribute change, not a
    value write, and stays a read.

    A bare identifier is classified ONLY at a TOKEN boundary (``token_start``):
    the name has to be the identifier itself, not a letter glued inside a larger
    word — so the ``C`` in a flag ``-C`` or an option ``--Charlie``, the value of
    ``NAME=C``, or a path component is NOT an occurrence of ``$C`` (a real
    reference always carries a ``$``). Linear scan (cpp#250 — no ReDoS)."""
    n = len(text)
    i = 0
    in_single = False
    in_double = False
    cmd_head: str | None = None
    at_cmd_start = True
    token_start = True

    def _consume_dollar(i: int) -> tuple[int, bool]:
        if text[i + 1 : i + 3] == "((":  # arithmetic $((…)) — any mention terminal
            end = _invert_skip_paren(text, i + 1)
            return end, _invert_arith_mentions_var(text[i:end], var)
        if text[i + 1 : i + 2] == "(":  # command substitution — opaque subshell
            return _invert_skip_paren(text, i + 1), False
        if text[i + 1 : i + 2] == "{":
            end, nonread = _invert_brace_nonread(text, i, var)
            if nonread:
                return end, True
            if end < n and text[end] == "=" and text[end : end + 2] != "==":
                return end, True  # dynamic `${NAME}=…` assignment LHS
            return end, False
        m = _INVERT_IDENT_RE.match(text, i + 1)
        end = m.end() if m is not None else min(i + 2, n)
        if end < n and text[end] == "=" and text[end : end + 2] != "==":
            return end, True  # dynamic `$NAME=…` assignment LHS (indirection)
        return end, False

    while i < n:
        c = text[i]
        if in_single:
            if c == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if c == '"':
                in_double = False
                i += 1
                continue
            if c == "\\" and i + 1 < n:
                i += 2
                continue
            if c == "$":
                ni, nonread = _consume_dollar(i)
                if nonread:
                    return True
                i = ni
                continue
            i += 1
            continue
        if c.isspace():
            token_start = True
            i += 1
            continue
        if c == "'":
            in_single = True
            token_start = False
            i += 1
            continue
        if c == '"':
            in_double = True
            token_start = False
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            token_start = False
            i += 2
            continue
        if c == "`":  # backtick command substitution — opaque
            j = text.find("`", i + 1)
            i = n if j < 0 else j + 1
            token_start = False
            continue
        if c == "." and at_cmd_start and (i + 1 >= n or text[i + 1] in " \t"):
            # the `.` (dot) builtin sources a script into the CURRENT shell, which
            # can reassign the var opaquely — same as `source`/`eval`, fail closed.
            # `./script` (dot glued to `/`) is an exec in a child, not a source.
            return True
        if c == "$":
            ni, nonread = _consume_dollar(i)
            if nonread:
                return True
            i = ni
            token_start = False
            continue
        if c == "(" and text[i + 1 : i + 2] == "(":  # arithmetic ((…))
            end = _invert_skip_paren(text, i)
            if _invert_arith_mentions_var(text[i:end], var):
                return True
            i = end
            token_start = True
            at_cmd_start = True
            continue
        if c == "(":  # subshell — assignment inside does not propagate
            i = _invert_skip_paren(text, i)
            token_start = True
            at_cmd_start = True
            continue
        if c in "{}":  # brace-group boundary resets to command start
            token_start = True
            at_cmd_start = True
            i += 1
            continue
        if c.isalpha() or c == "_":
            m = _INVERT_IDENT_RE.match(text, i)
            if m is None:  # unreachable (c is an identifier start) — mypy narrowing
                token_start = False
                i += 1
                continue
            word = m.group(0)
            j = m.end()
            is_assign = text[j : j + 1] == "=" or text[j : j + 2] == "+="
            if not token_start:  # a letter glued inside a larger word (flag -C,
                i = j  # value of NAME=…, path segment) — not a `$`-backed ref
                continue
            if word == var and is_assign:
                return True  # `B=` / `B+=` write
            if is_assign:  # prefix/other assignment: its value is non-token-start
                i = j + (2 if text[j : j + 2] == "+=" else 1)
                token_start = False
                continue
            if at_cmd_start:
                cmd_head = word
                at_cmd_start = False
                if word in ("eval", "source"):  # indirection / sourced script
                    return True  # reassigns the current shell opaquely — fail closed
            if word == var:
                if cmd_head in _DECL_KEYWORDS and word != cmd_head:
                    pass  # `export -n B` / `readonly B` — attribute, value kept
                else:
                    return True  # `read B` / `for B` / bare command-position token
            i = j
            token_start = False
            continue
        token_start = False
        i += 1
    return False


def _var_reassigned_nonread_after(
    command: str, var: str, est_seg: int, est_end: int
) -> bool:
    """Whether ``var`` has any non-read occurrence between its establishing
    assignment (segment ``est_seg``, ending at offset ``est_end`` within it) and
    the end of ``command`` — the inverted reads-only scan over every segment at
    or after the source."""
    for idx, seg in enumerate(_split_compound_command(command)):
        if idx < est_seg:
            continue
        region = seg[est_end:] if idx == est_seg else seg
        if _var_has_nonread_occurrence(region, var):
            return True
    return False


def _live_scratch_source(command: str, var: str) -> tuple[str, str | None] | None:
    """The scratch source establishing ``var``, as ``(kind, value)``, when ``var``
    is LIVE scratch at the sink; else ``None``. SHARED by both lethality carves —
    the cpp#268 mktemp-rm path (``_var_is_live_mktemp_scratch``) and the
    cpp#265/#266 transitive-scratch mkdir/chmod path
    (``_last_real_assignment_value``).

    INVERTED rule (MPC re-gate of head `f44b43d`): (1) find ``var``'s LAST
    scratch-ESTABLISHING command-start assignment; (2) require EVERY occurrence of
    the name between it and the sink to be a read-only parameter expansion. If any
    occurrence is a write/modify in ANY form — enumerated or not — the var fails
    CLOSED → ``None`` (not scratch → terminal). This replaces the former
    enumerate-write-forms scanner, which always missed the next form (brace
    group, prefix-assign-before-``read``, ``let``, default-ASSIGN, …)."""
    est = _last_establishing_assignment(command, var)
    if est is None:
        return None
    seg_idx, end_offset, kind, value = est
    if _var_reassigned_nonread_after(command, var, seg_idx, end_offset):
        return None
    return (kind, value)
# A bare `$VAR`/`${VAR}` reference appearing inside a suffix path component. A
# `$(…)` command-substitution never matches (the `(` is not a name char), so it
# is treated as a benign component (cpp#265), not a variable requiring an
# assignment.
_VAR_REF_IN_SUFFIX_RE = re.compile(r"\$\{?(?P<var>[A-Za-z_][A-Za-z0-9_]*)\}?")


def _last_assignment_value(command: str, var: str) -> str | None:
    """LAST-WINS value of the last same-command ``var=…`` assignment, else None.

    Matches ANY assignment value (not only ``/tmp`` ones), so a reassignment OUT
    of scratch is seen and overrides an earlier scratch assignment.
    """
    found: str | None = None
    for m in _ANY_ASSIGNMENT_RE.finditer(command):
        if m.group("var") == var:
            if m.group("dq") is not None:
                found = m.group("dq")
            elif m.group("sq") is not None:
                found = m.group("sq")
            else:
                found = m.group("bare")
    return found


def _last_real_assignment_value(command: str, var: str) -> str | None:
    """LAST-WINS value of ``var``'s last REAL same-command assignment, else None.

    cpp#265: unlike ``_last_assignment_value`` — whose flat scan also matches a
    ``VAR=…`` token that merely appears INSIDE a quoted argument (e.g.
    ``echo "RUN_DIR=$RUN_DIR"``) and so wrongly overrode the real assignment —
    this walks ``_split_compound_command`` segments and counts only an
    assignment in COMMAND-START position: the leading ``VAR=value``
    assignment-prefix word(s) of a segment, where bash actually assigns. Scans
    the WHOLE command (assignment and the mkdir that consumes it are different
    segments) and is LAST-WINS across all of them.

    LETHALITY-ONLY: used exclusively by the transitive scratch resolver
    (``_value_roots_at_scratch`` / ``_is_transitive_ce_scratch_mkdir_target``),
    both reached only on the ``for_lethality`` path. The admission axis
    (``_ce_scratch_variable_names``) keeps the flat ``_last_assignment_value``,
    so admission is byte-identical to HEAD.

    cpp#268/#266 re-gate (MPC, head `f44b43d` KO): resolution delegates to the
    SHARED ``_live_scratch_source``, which applies the INVERTED reads-only rule —
    it finds ``var``'s LAST scratch-establishing command-start assignment and then
    FAIL-CLOSES (returns ``None`` → non-scratch → terminal) if the name appears in
    ANY non-read form between source and sink (a brace-group assignment
    ``{ SR=/etc; }``, a default-ASSIGN ``: ${SR:=/etc}``, ``let``/``IFS= read``,
    an append ``SR+=…``, a keyword ``export SR=/etc``, …). Only a value-bearing
    establishing assignment whose name is read-only thereafter returns its value
    for the scratch-root check (LAST-WINS). The admission axis
    (``_ce_scratch_variable_names``) keeps the flat ``_last_assignment_value``, so
    admission is byte-identical to HEAD.
    """
    w = _live_scratch_source(command, var)
    return None if w is None else w[1]


def _suffix_is_contained(value: str, command: str, depth: int = 0) -> bool:
    """Whether a path-SUFFIX component ``value`` is contained under its scratch
    root (cpp#265). Contained iff it carries no literal ``..`` and every bare
    ``$VAR``/``${VAR}`` it names that IS locally assigned is itself contained
    (bounded recursion).

    An UNASSIGNED suffix var is safe and accepted — bash expands it to empty, so
    it stays under the scratch root; this preserves the mika#2562 contract
    (``RUN_DIR="$SCRATCH_ROOT/ce-…/$RUN_ID"`` with ``$RUN_ID`` unassigned is
    survivable). A ``$(…)`` command-substitution is a benign component (its value
    does not change the root); only a literal ``..`` can traverse out, and it is
    rejected at every level — closing the indirect ``EVIL=../../etc;
    D="$SR/$EVIL"`` traversal the literal-tail check alone would miss.
    """
    if depth > _TRANSITIVE_SCRATCH_MAX_DEPTH:
        return False
    if ".." in value:
        return False
    for m in _VAR_REF_IN_SUFFIX_RE.finditer(value):
        nxt = _last_real_assignment_value(command, m.group("var"))
        if nxt is not None and not _suffix_is_contained(nxt, command, depth + 1):
            return False
    return True


def _is_tmpdir_default_scratch(value: str) -> bool:
    """``${TMPDIR:-/tmp}/<rest>`` treated as a ``/tmp`` scratch root (the canonical
    preamble's fallback), the ``<rest>`` held to the same uid-tolerant charset."""
    m = _TMPDIR_DEFAULT_RE.match(value)
    if m is None:
        return False
    return _is_uid_tolerant_tmp_scratch("/tmp" + m.group("rest"))


def _value_roots_at_scratch(
    value: str, command: str, depth: int = 0, cwd: str | None = None
) -> bool:
    """Whether ``value`` roots (transitively, via same-command LAST-WINS
    assignments) at a recognized scratch. LEXICAL, bounded depth.

    The ROOT chain is followed with ``_last_real_assignment_value`` (cpp#265:
    command-start-aware, so a ``VAR=…`` token inside a quoted ``echo`` argument
    no longer poisons the LAST-WINS resolution). The SUFFIX is held contained by
    ``_suffix_is_contained`` — no literal ``..`` and no assigned var carrying one
    — while an unassigned suffix var stays safe (mika#2562).

    cpp#272: the worktree ``.pilot-scratch/`` root joins ``/tmp`` (cpp#266) and
    ``$(mktemp -d)`` (cpp#270). Unlike those SYSTEM roots (lexical by cpp#143
    doctrine), ``.pilot-scratch`` is WORKTREE-RELATIVE, so — when a ``cwd`` is
    supplied (the ``for_lethality`` sink path) — its recognition is additionally
    held to fs-aware containment via ``is_within_pilot_scratch``, the SAME
    symlink-aware, fail-closed ``<cwd>/.pilot-scratch`` notion cpp#213/#38's `rm`
    sink uses: an outbound-symlink ``.pilot-scratch`` or an unresolvable cwd keeps
    it terminal. With ``cwd=None`` (direct unit calls) it stays purely lexical.
    """
    if depth > _TRANSITIVE_SCRATCH_MAX_DEPTH or not value:
        return False
    if _is_uid_tolerant_tmp_scratch(value) or _is_tmpdir_default_scratch(value):
        return True
    if _is_pilot_scratch_rel(value):  # cpp#272: worktree `.pilot-scratch/<path>`
        # cpp#272 gate-KO: a link creator in the compound defeats the
        # worktree-relative confinement (a planted symlink could redirect the
        # write out of the worktree) — fail closed to terminal. SCOPED here, the
        # `.pilot-scratch` branch only; `/tmp`/mktemp roots returned above.
        if _command_creates_link(command):
            return False
        return cwd is None or is_within_pilot_scratch(value, cwd)
    # cpp#272: `$PWD/<tail>` / `${PWD}/<tail>` — `$PWD` is the pilot's worktree
    # cwd, a fixed root bash always sets, so (UNLESS the command reassigns PWD —
    # then it is resolved as an ordinary var below, fail-closed) it needs no
    # same-command assignment. The TAIL after it must ITSELF root at
    # `.pilot-scratch`, so `$PWD/.pilot-scratch/x` and `$PWD/$D/x` (D rooting at
    # `.pilot-scratch`) are recognized while `$PWD/../x` (`..` tail) and
    # `$PWD/foo` (not under `.pilot-scratch`) are not.
    pm = _PWD_PREFIX_RE.match(value)
    if pm is not None and _last_establishing_assignment(command, "PWD") is None:
        return _value_roots_at_scratch(pm.group("tail"), command, depth + 1, cwd)
    m = _TRANSITIVE_VAR_PREFIX_RE.match(value)
    if m is None:
        return False
    inner = m.group("vb") or m.group("v")
    tail = m.group("tb") or m.group("t")
    if not _suffix_is_contained(tail, command, depth + 1):
        return False
    nxt = _last_real_assignment_value(command, inner)
    if nxt is None:
        return False
    return _value_roots_at_scratch(nxt, command, depth + 1, cwd)


def _is_transitive_ce_scratch_sink_target(
    command: str, dest: str, cwd: str | None = None
) -> bool:
    """LETHALITY-ONLY: whether the (shlex/quote-stripped) WRITE-sink destination
    ``dest`` is a variable reference ``$VAR``/``${VAR}`` — optionally carrying a
    relative ``/<sub-path>`` tail — whose LAST same-command assignment roots
    (transitively, reads-only) at a recognized derived scratch: a `/tmp` root
    (cpp#266), ``$(mktemp -d)`` (cpp#270), or the worktree ``.pilot-scratch/`` /
    ``$PWD/.pilot-scratch/`` root (cpp#272). The tail must carry no ``..``.

    cpp#279: this is the SHARED resolver every WRITE sink follows — ``mkdir -p``,
    ``cp``/``mv`` (DESTINATION operand), and the ``>``-redirect. Before cpp#279
    only the redirect followed a var WITH a sub-path (`"$D/a.txt"`); ``mkdir``
    followed only a BARE ``$D`` and ``cp`` not at all, so the SAME derived root was
    survivable through one sink and terminal through another (the 4617da8f death:
    `mkdir -p "$FAL/skills/…"`). Folding the sinks onto this one predicate — the
    SAME ``_MKTEMP_SCRATCH_TARGET_RE`` shape the redirect twin already used (so the
    ``/<sub-path>`` tail is stripped off the operand before the var is resolved),
    the SAME ``_value_roots_at_scratch`` resolver, and the SAME inverted reads-only
    reassignment rule (``_last_real_assignment_value`` → ``_live_scratch_source``,
    so a var reassigned OUT of scratch stays terminal) — closes the hole with NO
    fork. Consulted ONLY from the ``for_lethality`` veto path; the deny stays.

    ``cwd`` (cpp#272) is threaded to ``_value_roots_at_scratch`` so a
    ``.pilot-scratch`` root is held to fs-aware containment; ``None`` keeps the
    recognition lexical (direct unit calls), unchanged for `/tmp`/mktemp roots.
    """
    m = _MKTEMP_SCRATCH_TARGET_RE.match(dest)
    if m is None:
        return False
    if ".." in m.group("tail"):
        return False
    value = _last_real_assignment_value(command, m.group("var"))
    if value is None:
        return False
    return _value_roots_at_scratch(value, command, 0, cwd)


def _is_transitive_ce_scratch_mkdir_target(
    command: str, dest: str, cwd: str | None = None
) -> bool:
    """LETHALITY-ONLY: whether a ``mkdir`` destination ``dest`` roots (transitively)
    at a recognized derived scratch. Consulted only from the ``for_lethality`` veto
    path; the deny stays.

    cpp#279: a ``mkdir`` destination now follows a var WITH a ``/<sub-path>`` tail
    (`mkdir -p "$D/a"`, `"$D/a/b"`, `"${D}/x"`) via the shared
    ``_is_transitive_ce_scratch_sink_target`` — like the redirect twin — closing
    the cpp#272-flagged hole where the mkdir sink stayed bare-``$VAR``. The bare
    ``_CE_SCRATCH_VARREF_RE`` branch is RETAINED (not replaced) so the
    subshell-split artifact ``$D)`` (a `(subshell; mkdir -p "$D")` split's trailing
    ``)``) — which the shared ``_MKTEMP_SCRATCH_TARGET_RE`` charset does not admit —
    stays recognized. The two are unioned: True if EITHER the bare ref OR the
    sub-path shape roots at scratch.

    ``cwd`` (cpp#272) is threaded to ``_value_roots_at_scratch`` so a
    ``.pilot-scratch`` root is held to fs-aware containment; ``None`` keeps the
    recognition lexical (direct unit calls), unchanged for `/tmp`/mktemp roots.
    """
    m = _CE_SCRATCH_VARREF_RE.match(dest)
    if m is not None:
        value = _last_real_assignment_value(command, m.group("var"))
        if value is not None and _value_roots_at_scratch(value, command, 0, cwd):
            return True
    return _is_transitive_ce_scratch_sink_target(command, dest, cwd)


def _is_transitive_ce_scratch_redirect_target(
    command: str, dest: str, cwd: str | None = None
) -> bool:
    """LETHALITY-ONLY: whether the (already-disqualified) redirect target ``dest``
    is rooted at a variable whose LAST same-command assignment roots (transitively)
    at a recognized scratch — a `/tmp` root (cpp#266), ``$(mktemp -d)`` (cpp#270),
    or the worktree ``.pilot-scratch/`` / ``$PWD/.pilot-scratch/`` root (cpp#272) —
    followed by a safe, ``..``-free relative tail.

    cpp#279: a thin delegate to the SHARED
    ``_is_transitive_ce_scratch_sink_target`` (unchanged behaviour — the redirect
    twin was always the suffix-aware shape; the shared predicate IS its former
    body). Consulted ONLY from the ``for_lethality`` veto path; the deny stays.
    """
    return _is_transitive_ce_scratch_sink_target(command, dest, cwd)


def _is_contained_redirect_target(dest: str) -> bool:
    """Whether a LITERAL redirect target text is contained: in-worktree (relative)
    or under ``/tmp`` (cpp#154).

    Purely lexical on the text as written — no ``Path.resolve()``, no ``stat``,
    no ``cwd``. ``/dev/null`` is covered upstream by ``_STDOUT_DEVNULL_RE`` and
    is deliberately NOT duplicated here (an absolute path outside ``/tmp/``
    returns False).
    """
    if _is_lexically_disqualified_redirect_target(dest):
        return False
    if dest.startswith("/"):
        return dest.startswith("/tmp/")
    return True


def _redirect_targets(command: str) -> list[str] | None:
    """Every file target the command redirects to, in order; ``None`` if any
    redirect's target cannot be extracted (cpp#154).

    Fail-closed: ``None`` means the caller must treat the command as
    un-contained — i.e. exactly ``main``'s behaviour, lethal. Descriptor
    duplication (``2>&1``), fd close (``>&-``) and process substitution
    (``>(``) name no file and are skipped, not failures.

    NOT quote-aware, by construction. A quoted or escaped target
    (``> "/tmp/a b.md"``, ``> a\\ b.txt``) is returned with its quote characters
    attached; ``_is_contained_redirect_target``'s charset then rejects it, so
    the redirect is not stripped and the command stays lethal. The two helpers
    are coupled on purpose — the fail-closed direction is the charset's, not
    this function's — and a test pins the coupling so a future charset widening
    cannot silently exempt a quoted target.
    """
    targets: list[str] = []
    for m in _REDIRECT_RE.finditer(command):
        if m.group("ignored") is not None:
            continue
        target = m.group("target")
        if not target:
            return None
        targets.append(target)
    return targets


def _strip_contained_redirects(command: str) -> str:
    """Blank out each redirect whose target is contained OR a mktemp-scratch
    variable this same command assigned (cpp#201); leave every other
    redirect in place so the generic ``>`` pattern keeps matching (cpp#154).

    The ``or _is_mktemp_scratch_redirect_target(command, target)`` arm is
    cpp#201, scoped NARROWLY — see that predicate's block comment for the
    full boundary and for why a blanket "any `$` is survivable" rule was
    tried and rejected (it silently reopens the `$HOME`-as-`~`-respelling
    hole cpp#154 D3 closed; pinned by
    `test_leading_expansion_target_stays_lethal` /
    `test_real_redirect_stays_lethal` in `tests/test_tier1.py` and
    `test_cpp154_home_expansion_target_stays_terminal` /
    `test_cpp157_a_real_redirect_still_ends_the_run` in
    `tests/test_policy_devpilot.py`, none of which this arm touches). Only a
    target rooted at a variable the SAME command assigns from `mktemp`'s own
    output is exempted; `$HOME`, `${HOME}`, `$OLDPWD`, `$(whoami)`, a bare
    `$`, and any other variable stay exactly as lethal as before. The write
    itself stays refused regardless (`is_tier3_dangerous`, the REFUSAL
    classifier, is untouched; `permissions._destination_veto_reason` still
    vetoes it fail-closed for the refusal question); only whether the
    refusal ends the run changes, and only for this one named idiom.
    """
    if _redirect_targets(command) is None:
        return command

    def _replace(m: re.Match[str]) -> str:
        if m.group("ignored") is not None:
            return m.group(0)
        target = m.group("target")
        if target and (
            _is_contained_redirect_target(target)
            or _is_mktemp_scratch_redirect_target(command, target)
        ):
            return " "
        return m.group(0)

    return _REDIRECT_RE.sub(_replace, command)


# ── A `<`/`>` INSIDE QUOTES is not a redirect operator (cpp#157) ─────────────
#
# The generic `>` entry of `TIER3_PATTERNS` (`:203`) is quote-blind, so it counts
# as a redirection a `>` that bash reads as ordinary text — the replacement half
# of `sed 's/=.*/=<set>/'`. Measured: that ONE segment carries the lethality on
# its own (`is_tier3_dangerous_for_lethality` on the segment alone = True; on the
# incident chain DEPRIVED of it = False). The form-level refusal it rides on
# therefore became TERMINAL and killed the pilot of mika#2179 — the fourth pilot
# death on denial lethality in 48 h (2026-09-05).
#
# TWO CHARACTERS, NOT THE QUOTED REGION. The mask blanks `<` and `>` inside a
# quoted region and NOTHING else. Blanking the whole region would be shorter to
# write and far wider: `echo 'rm -rf /'` would stop matching `rm -rf` — a verdict
# change on a class this ticket does not touch and which has nothing to do with
# redirects. Every other `TIER3_PATTERNS` entry keeps seeing exactly the text it
# sees on `main`. The corollary is the control that distinguishes the two
# variants, and it is pinned: `echo 'rm -rf /'` stays lethal.
#
# UNTERMINATED QUOTE → RETURN THE COMMAND UNCHANGED, i.e. `main`'s verdict, i.e.
# lethal. This sense of conservatism is the INVERSE of the two scanners below
# (`_split_compound_command`, `contains_unquoted_metacharacter`), which treat the
# remainder as INSIDE the quote — and the inversion is deliberate. Those two
# decide an ALLOWANCE, so their fail-closed direction is "refuse"; this one
# decides a LETHALITY, so its fail-closed direction is "do not exempt". Same
# principle, opposite-facing questions.
#
# THIRD CONSUMER OF THE SHARED QUOTE SCANNER (cpp#157 introduced it as a third
# independent state machine; cpp#158 extracted `_quote_spans`, and this is now
# one of its three call sites, not a scanner of its own). Its OWN quote-
# boundary math does not change: this function already used the atomic
# `\X`-pair rule inside AND outside quotes (cpp#157), which is exactly what
# `_quote_spans` implements — cpp#158 is a pure extraction here, zero
# behavioral delta. `_split_compound_command` and `contains_unquoted_metacharacter`
# are the two that gain correctness (see `_quote_spans`'s docstring and the
# plan doc's security section) by routing through the same scanner this
# function already had right.
#
# Length is preserved (one space per masked character), so no downstream regex
# index shifts and no two tokens can be glued together.
def _mask_quoted_redirect_chars(command: str) -> str:
    r"""Blank every ``<`` and ``>`` that falls inside a single- or double-quoted
    region; leave the rest of the command byte-for-byte intact (cpp#157).

    Purely lexical — no ``cwd``, no filesystem, ``(str) -> str`` — as
    ``permissions._is_sanctioned_tmp_scratch`` (`:922-968`) requires of everything
    on this path. Quote boundaries come from the shared `_quote_spans`
    (cpp#158) — see its docstring for the atomic ``\X`` escape rule, inside and
    outside quotes alike, that this function already implemented pre-cpp#158
    and that the shared scanner now applies to all three call sites.

    - An unterminated quote (`_quote_spans` reports ``closed=False`` on the
      trailing span) returns the command UNCHANGED (fail-closed toward
      lethal; see the header comment for why this direction is the INVERSE of
      `_split_compound_command`'s and `contains_unquoted_metacharacter`'s).
    - Inside ``"..."``, a masking walk must repeat `_quote_spans`'s own
      ``\\X`` pair-consumption (any ``X``): an escaped pair is skipped WHOLE
      and neither of its two characters is masked, so an escaped ``\\>`` (a
      literal ``>`` to bash, per the header comment) stays visible to
      ``TIER3_PATTERNS`` and stays lethal — masking it would silently exempt
      a real redirect character AC2 requires to stay fatal. Inside ``'...'``,
      there is no escape concept (backslash is a plain character), so every
      ``<``/``>`` in the region is masked unconditionally, backslash-preceded
      or not.
    """
    spans = _quote_spans(command)
    if spans and not spans[-1][2]:
        return command

    out = list(command)
    for start, end, _closed in spans:
        quote_char = command[start]
        k = start
        while k < end:
            ch = out[k]
            if quote_char == '"' and ch == "\\" and k + 1 < end:
                k += 2
                continue
            if ch in ("<", ">"):
                out[k] = " "
            k += 1
    return "".join(out)


# ── cpp#236: a `<`/`>` that is not a TOP-level outer redirect operator ────────
#
# Pilot 946d2786 (mika#2578) died on a benign `git commit -m "$(printf … 'Co-
# Authored-By: … <noreply@anthropic.com>' …)"`. The `>` closing the quoted
# trailer email leaked into the destination veto as a phantom out-of-worktree
# redirect. `_mask_quoted_redirect_chars` misses it: the `'"'"'` literal-
# apostrophe idiom embeds a `"` inside the outer `"$( … )"`, and bash parses
# `$(…)` RECURSIVELY (re-scoping quotes) while `_quote_spans` is flat — with an
# odd `'"'"'` count the scanner desyncs, reports the trailing region
# unterminated (→ mask returns the command unchanged, cpp#157 D5) AND leaves the
# trailer `>` between spans (phantom-unquoted). `shlex` fails on the same input
# ("No closing quotation"). Only an explicit substitution-context parser works.
#
# LETHALITY PATH ONLY — never consulted by `is_tier3_dangerous` / `TIER3_PATTERNS`
# / tier1 / `is_tier3_dangerous_for_lethality`; admission is byte-identical.
def _mask_lethality_redirect_chars(command: str) -> str:
    r"""Blank every ``<``/``>`` that is NOT a TOP-level outer-command redirect
    operator — one inside a single/double quote, a command substitution
    ``$(...)``, or a backtick region — leaving real outer redirect operators
    intact. Length-preserving (one space per masked char). Purely lexical.
    """
    out = list(command)
    stack: list[str] = []          # "DQ" | "SQ" | "SUB" | "BT"
    sub_paren: list[int] = []      # nested-paren depth, one entry per SUB frame
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        top = stack[-1] if stack else "TOP"
        if top == "SQ":            # single quotes: no escapes; only ' closes
            if ch == "'":
                stack.pop()
            elif ch in "<>":
                out[i] = " "
            i += 1
            continue
        if top == "BT":            # backtick: \X escapes; ` closes
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "`":
                stack.pop()
            elif ch in "<>":
                out[i] = " "
            i += 1
            continue
        # top in TOP / DQ / SUB : \X is an atomic escape pair
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            stack.append("SUB")
            sub_paren.append(0)
            i += 2
            continue
        if ch == "`":
            stack.append("BT")
            i += 1
            continue
        if ch == '"':
            if top == "DQ":
                stack.pop()
            else:
                stack.append("DQ")
            i += 1
            continue
        if ch == "'":
            if top in ("TOP", "SUB"):   # inside "..." a ' is a literal char
                stack.append("SQ")
            i += 1
            continue
        if top == "SUB":
            if ch == "(":
                sub_paren[-1] += 1
            elif ch == ")":
                if sub_paren[-1] > 0:
                    sub_paren[-1] -= 1
                else:
                    stack.pop()
                    sub_paren.pop()
            elif ch in "<>":
                out[i] = " "
            i += 1
            continue
        if top == "DQ":
            if ch in "<>":
                out[i] = " "
            i += 1
            continue
        # TOP: a real outer redirect operator — leave intact.
        i += 1
    if stack:
        # Genuinely unterminated (a quote/substitution never closed): fail-closed
        # toward lethal (cpp#157 D5) — do NOT exempt any `<`/`>`. The verbatim
        # `'"'"'`-in-`$(…)` killer parses BALANCED here (every context closes) and
        # is still masked; only a real dangling quote reaches this and is left raw.
        return command
    return "".join(out)


def _has_unterminated_quote(command: str) -> bool:
    """True when the trailing quoted region runs off the end unterminated per the
    shared ``_quote_spans`` scanner — the condition under which
    ``_mask_quoted_redirect_chars`` returns the command unchanged and a quoted
    ``<``/``>`` leaks into redirect extraction (cpp#236). Purely lexical.
    """
    spans = _quote_spans(command)
    return bool(spans) and not spans[-1][2]


def _needs_lethality_redirect_mask(command: str) -> bool:
    """Whether the substitution-aware mask is required (cpp#236): a command
    carrying a command/process substitution or an unbalanced quote — the only
    cases where a ``<``/``>`` cannot be attributed by the flat scanner. Every
    other command uses the raw text, so lethality is byte-identical to HEAD.
    """
    return "$(" in command or "`" in command or _has_unterminated_quote(command)


# ── cpp#241: a `<`/`>` inside a LITERAL-QUOTED heredoc BODY is not a redirect ──
#
# Pilots #2590 (7cd3ce9a) and #1990 (2bf1c7f3) died within three hours on the SAME
# shape: an interpreter reading a QUOTED-delimiter heredoc — `python3 - <<'PY' …
# PY`, `node - <<'JS' … JS` — whose body regex-edits Rust source (`-> Vec<T>`,
# `None::<…>`, `if a > b`). Because the delimiter is QUOTED, bash performs NO
# expansion: the body is fed VERBATIM to the interpreter on stdin, so a `>`/`<` in
# it is pure DATA. But the flat redirect/destination vetoes do not model the
# heredoc body, so a body `>` is read as a phantom out-of-worktree redirect →
# `_destination_veto_reason` returns non-None → the denial is made TERMINAL. This
# is the cpp#236 family (a `<`/`>` that is not a real outer redirect), but the
# cpp#236 mask models quotes and substitutions, NOT heredoc bodies. This pass
# blanks `<`/`>` inside the body of a heredoc whose delimiter is QUOTED/ESCAPED
# (`<<'D'`/`<<"D"`/`<<\D`). An UNQUOTED `<<D` body IS expanded, so it is left RAW
# (its `$(…)`/backticks execute) → `<<D $(curl …)` and `curl … | python3` stay
# terminal. LETHALITY PATH ONLY — admission byte-identical. Fail-closed: the
# opener line is never masked (a real redirect on it stays terminal), and an
# UNTERMINATED heredoc returns the command unchanged.
_HEREDOC_DELIM_STOP = frozenset(" \t\n;|&<>()")


def _parse_heredoc_opener(line: str, i: int) -> tuple[str, bool, bool, int] | None:
    r"""At ``line[i:i+2] == '<<'`` (already known OUTSIDE quotes), parse the heredoc
    opener. Return ``(delim, no_expansion, dash, end)`` where ``delim`` is the
    closing terminator (quotes/backslash removed), ``no_expansion`` is True iff the
    delimiter was QUOTED or ESCAPED, ``dash`` is the ``<<-`` form, ``end`` is just
    past the delimiter. ``None`` for a ``<<<`` here-string or an empty delimiter.
    """
    n = len(line)
    j = i + 2
    if j < n and line[j] == "<":
        return None  # `<<<` here-string, not a heredoc
    dash = False
    if j < n and line[j] == "-":
        dash = True
        j += 1
    while j < n and line[j] in (" ", "\t"):
        j += 1
    delim_chars: list[str] = []
    no_expansion = False
    while j < n:
        ch = line[j]
        if ch == "'":
            no_expansion = True
            j += 1
            while j < n and line[j] != "'":
                delim_chars.append(line[j])
                j += 1
            if j < n:
                j += 1  # consume closing '
            continue
        if ch == '"':
            no_expansion = True
            j += 1
            while j < n and line[j] != '"':
                if line[j] == "\\" and j + 1 < n:
                    delim_chars.append(line[j + 1])
                    j += 2
                    continue
                delim_chars.append(line[j])
                j += 1
            if j < n:
                j += 1  # consume closing "
            continue
        if ch == "\\" and j + 1 < n:
            no_expansion = True
            delim_chars.append(line[j + 1])
            j += 2
            continue
        if ch in _HEREDOC_DELIM_STOP:
            break
        delim_chars.append(ch)
        j += 1
    delim = "".join(delim_chars)
    if not delim:
        return None
    return delim, no_expansion, dash, j


def _scan_command_line_for_heredocs(line: str) -> list[tuple[str, bool, bool]]:
    """Quote-aware scan of ONE command line for `<<` openers OUTSIDE quotes. Return
    ``(delim, no_expansion, dash)`` per opener, left-to-right (bash reads their
    bodies in this order). A `<<` inside a quote and a `<<<` here-string are ignored.
    """
    result: list[tuple[str, bool, bool]] = []
    i, n = 0, len(line)
    in_sq = in_dq = False
    while i < n:
        ch = line[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_dq = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_sq = True
            i += 1
            continue
        if ch == '"':
            in_dq = True
            i += 1
            continue
        if ch == "<" and i + 1 < n and line[i + 1] == "<":
            parsed = _parse_heredoc_opener(line, i)
            if parsed is None:
                i += 2  # `<<<` or empty delim — step past `<<`
                continue
            delim, no_expansion, dash, end = parsed
            result.append((delim, no_expansion, dash))
            i = end
            continue
        i += 1
    return result


def _needs_lethality_heredoc_mask(command: str) -> bool:
    """Whether the heredoc-body mask could apply (cpp#241): a `<<` marker present.
    A command without one skips the pass and is byte-identical to HEAD.
    """
    return "<<" in command


def _mask_lethality_heredoc_redirect_chars(command: str) -> str:
    r"""Blank every ``<``/``>`` inside the BODY of a QUOTED/ESCAPED-delimiter heredoc
    (cpp#241). The opener line is never touched; an UNQUOTED body is left raw (it IS
    expanded); an UNTERMINATED heredoc returns the command UNCHANGED (fail-closed
    toward lethal). Length-preserving and purely lexical. LETHALITY PATH ONLY.
    """
    lines = command.split("\n")
    out_lines = list(lines)
    pending: list[tuple[str, bool, bool]] = []
    masked_any = False
    for idx, line in enumerate(lines):
        if not pending:
            pending.extend(_scan_command_line_for_heredocs(line))
            continue
        delim, no_expansion, dash = pending[0]
        candidate = line.lstrip("\t") if dash else line
        if candidate == delim:
            pending.pop(0)  # terminator line — consumed, never masked
            continue
        if no_expansion and ("<" in line or ">" in line):
            out_lines[idx] = line.replace("<", " ").replace(">", " ")
            masked_any = True
    if pending:
        # Unterminated heredoc: body span not provable — do not exempt (cpp#157 D5).
        return command
    if not masked_any:
        return command
    return "\n".join(out_lines)


# ── mika#2573 (case A): a print-only `sed` segment is not proven danger ──────
#
# A `sed -n '<addr>[,<addr>]p'` invocation (the closed-world print-only shape
# `_is_safe_sed_print_only` already recognizes — `-n` mandatory and sole flag,
# script is exactly one address/range + bare `p`, NO `-i` in-place, NO `w`/`W`
# write command) reads its input and prints matching lines. It writes nothing
# and executes nothing. Yet the LITERAL TEXT of its print SCRIPT is scanned by
# the lethality verb patterns like any other segment, so a pilot filtering a
# log for a dangerous string — `… | sed -n '/rm -rf/p'`, `… | sed -n
# '/DROP TABLE/p'` — trips the very verb it is searching FOR and has its denial
# made TERMINAL, although the verb is DATA (a search pattern), never a command.
# This is the same syntactic over-refusal class cpp#205 ratified as SURVIVABLE:
# a read filter is not proven danger.
#
# This blanks each print-only `sed` SEGMENT before the verb scan, mirroring the
# segment-drop-then-recheck mechanism of `rm_confined_to_pilot_scratch`
# (cpp#213): the surviving segments are re-joined with a newline (a separator
# bash honors, so no two tokens glue into a phantom verb) and carry their full
# text unchanged, so any genuine danger OUTSIDE the sed segment still matches.
# LETHALITY ONLY — `is_tier3_dangerous` (the REFUSAL) never calls this, so the
# command stays DENIED; only whether the denial ends the run changes. Reuses
# `_is_safe_sed_print_only` verbatim, so the print-only shape recognized here
# cannot drift from the one already whitelisted for the chain-safety path.
def _blank_print_only_sed_segments(command: str) -> str:
    survivors: list[str] = []
    carved = False
    for seg in _split_compound_command(command):
        if _is_safe_sed_print_only(seg):
            carved = True
            continue
        survivors.append(seg)
    if not carved:
        return command
    return "\n".join(survivors)


def is_tier3_dangerous_for_lethality(command: str) -> bool:
    """`is_tier3_dangerous`, but a redirect whose target writes nowhere
    (`/dev/null`, cpp#130) or writes a CONTAINED working file (under `/tmp` or
    relative to the worktree, cpp#154) is not on its own session-fatal.

    Consulted ONLY by ``permissions._denial_is_terminal`` — the LETHALITY
    decision cpp#129 split from the refusal. The refusal path keeps calling the
    unnarrowed ``is_tier3_dangerous``, so a `>/dev/null` redirect is still
    REFUSED; this only makes that refusal non-terminal, so the model gets a
    ``tool_result`` error it can adapt (reach for `2>&1 | tail` or a native tool)
    instead of having the run killed.

    A genuinely dangerous command remains fatal even when it also redirects to a
    stripped target: the strips remove only the redirect, so `rm -rf x >/dev/null`
    and `rm -rf x > /tmp/log` still match the `rm -rf` pattern. A target that is
    NOT contained is never stripped, so `> /etc/passwd` (absolute, outside /tmp),
    `> ../x` and `> /tmp/../etc/x` (`..`), and `> ~/x` (`~`) all stay fatal.

    cpp#154 supersedes cpp#130's parting sentence, which left the in-worktree
    widening "to the destination veto (`permissions._destination_veto_reason`)".
    At the time that veto could not carry it: `_segment_write_kind` classified
    only `cp`/`mv`, `mkdir` and `git show >`, so a bare redirect never reached
    it — `echo hi > /etc/passwd` measured `_destination_veto_reason = None`
    (cpp#154 plan measurement M3). cpp#155 closed that specific gap
    (`_segment_write_kind` now classifies redirects too, as write-kind
    `bash-redirect`), but this function's OWN narrowing — purely lexical and
    cwd-free — is unaffected and stays exactly as it was: it answers a
    different question (LETHALITY of an already-refused, never-executed
    command) from `_destination_veto_reason`'s (containment of a write that
    IS about to execute, on the allow path), and the two must keep answering
    it independently. The widening therefore still lands here too, applied
    AFTER the /dev/null strip so cpp#130's trailing-boundary edge cases
    (`/dev/null.txt`, `/dev/nullified`, `/dev/null/../etc/passwd`) keep their
    own behaviour.

    cpp#157 adds a third narrowing, and it runs INNERMOST: a `<` or `>` sitting
    inside a quoted region is ordinary text to bash, not a redirect operator, so
    it is masked before any pattern runs. `sed 's/=.*/=<set>/'` is no longer on
    its own session-fatal — while staying REFUSED, unchanged, since
    `is_tier3_dangerous` is not touched.

    cpp#203 adds a fourth, independent narrowing: `sed -i <script>? /dev/null`
    (`_SED_I_DEVNULL_RE`, above) — `sed -i`'s own in-place-edit FILE ARGUMENT,
    not a shell redirect target, so it shares no character (`<`/`>`) with the
    other three narrowings and its ORDER relative to them does not matter; it
    is applied here between the quote mask and the /dev/null-redirect strip
    purely for readability, next to the constant it pairs with.

    ORDER IS LOAD-BEARING for the other three: quoted `<`/`>` masked FIRST
    (cpp#157), /dev/null second (cpp#130), contained targets third (cpp#154).
    The mask must come first because the two later strips extract redirect
    TARGETS, and a quoted `>` fabricates a phantom one: on `main`,
    `_redirect_targets("echo 'a>b'")` yields `["b'"]`, which
    `_is_contained_redirect_target`'s charset rejects only by the accident of the
    trailing quote. Masking first removes the phantom target outright instead of
    relying on that accident. The relative order of cpp#130 and cpp#154 is
    unchanged, so their edge cases (`/dev/nullified`, `/dev/null.txt`,
    `/dev/null/../etc/passwd`) keep their own behaviour. All four live in this
    one function, and `_denial_is_terminal` is the single consumer — cpp#151 B0
    collapsed three separate lethality computations into one precisely so two
    notions of "fatal" could not drift apart; cpp#203 keeps that invariant.

    cpp#205 (case a): the FINAL pattern-match step no longer runs
    `is_tier3_dangerous` (the full `TIER3_PATTERNS`, refusal-facing) on the
    stripped text. It runs `_matches_proven_dangerous_lethality_verb`
    instead — `TIER3_PATTERNS` MINUS its own trailing generic-redirect
    catch-all (deferred to the cwd-aware destination-veto calls in
    `_denial_is_terminal`, which can actually prove a redirect target safe or
    unsafe — see `_TIER3_VERB_PATTERNS_FOR_LETHALITY`'s block comment) PLUS the
    new verbs enumerated in `_PROVEN_DANGEROUS_VERB_PATTERNS_CPP205`
    (`chmod -R`/`chown -R`/`dd`/`mkfs`/`truncate`/fork-bomb — measured
    ALREADY non-terminal pre-cpp#205, an under-terminal gap this closes). The
    four strips above are unchanged and still run unconditionally: they are
    inert for the new verb patterns (none of them contains `<`/`>`, `/dev/
    null`, or a redirect target) and remain load-bearing for `sed -i`
    (cpp#203) and for the verb-only patterns that DO carry `<`/`>` characters
    (`<(`, `>(`, still quote-masked per cpp#157). This function's name and
    signature (`(command: str) -> bool`, no `cwd`) are unchanged; only what it
    proves at the end is retargeted from "the full tier3 denylist minus two
    narrow target carve-outs" to "the proven-danger verb set minus the one
    entry that names a provable target."
    """
    return _matches_proven_dangerous_lethality_verb(
        _strip_contained_redirects(
            _STDOUT_DEVNULL_RE.sub(
                " ",
                _SED_I_DEVNULL_RE.sub(
                    " ",
                    _mask_quoted_redirect_chars(
                        _blank_print_only_sed_segments(command)
                    ),
                ),
            )
        )
    )


# ── Model-facing prevention hint (mika#1409) ─────────────────────────────────
#
# Prevention-only half of mika#1409 (Approach #2). The headless pilot model has
# no preflight visibility into the deny-list above, so it reaches for forbidden
# shell idioms (`find … -exec`, cross-worktree `md5sum`, `sed -i`) when an
# auto-approved native tool serves the same goal. Every such reach costs a turn
# and a refusal; the hint is there to make them rarer.
#
# This constant is injected into the SDK system prompt by agent.py. It lives
# HERE, next to the patterns it describes (TIER3_PATTERNS, FIND_EXEC_SAFE_COMMANDS,
# SAFE_SHELL_COMMANDS, is_within_project), so the documentation cannot drift
# from the enforcement. n=2 evidence: claude-pilot logs 6f97dc72 (find -exec
# crashed the mika#1381 groom) and 548191b8 (cross-worktree md5sum crashed the
# mika#1255 AC verification).
#
# Honest-closure note (UPDATED, cpp#128): this hint only ever reduced the RATE
# of denied reaches. The session-fatality class it could not close — a novel
# denied pattern crashing the run — was closed by cpp#128, which revised
# cpp#20 joint 2's contract to distinguish adaptation from fabrication exactly
# as mika#1410 asked. A denied reach now returns to the model as a tool_result
# error it can adapt to; only a destination veto or a tier3-dangerous command
# still ends the run (`permissions._denial_is_terminal`). The hint stays useful:
# a reach that never happens costs no turn at all.
#
# Scope note (cpp#59): this constant grew beyond denied-Bash patterns. It is the
# single model-facing prevention-hint payload appended to the system prompt, and
# now also carries a "no-ops in headless mode" section for harness/runtime tools
# (ScheduleWakeup) that claude-pilot's permission layer CANNOT intercept — the
# SDK/CLI runtime handles them internally, bypassing can_use_tool entirely, so a
# tier1/policy deny is structurally inert. The system-prompt hint is the only
# channel that reaches the model for that class. The name is kept (referenced by
# CLAUDE.md + tests) despite the broadened scope. Same honest-closure boundary:
# prompt-only reduces the RATE of the stochastic ScheduleWakeup trap (n=1 of 139
# sessions, mika#1652), it does not close the class; the disallowed_tools guard in
# agent.py is best-effort defense-in-depth on top.
# cpp#278: the hint LEADS with the terminal-forms block (rendered from
# `_TERMINAL_FORM_REGISTRY`, so it stays derived from tier1's own lists), because
# a terminal form kills the session outright — the costliest failure a pilot can
# hit — and the substitute ("write a test, not a shell probe") belongs where
# every pilot reads it. The denied-but-recoverable patterns and the headless
# no-op tools follow.
_DENIED_BASH_PATTERNS_HINT_BODY: str = """\
## Bash commands the policy DENIES — use the native tool instead

The permission policy DENIES the Bash patterns below. A denied call costs you a
turn and comes back as an error you must work around. Those in the section
above additionally END this session immediately, with no retry and no recovery. A
shell redirect (`>`, `>>`) is DENIED but recoverable when its target is a
working file inside this worktree or under `/tmp`; it still ENDS the session
when the target is anywhere else, on the agent control plane (`.git/`,
`.claude/`, `.github/workflows/`, `.mika/`, `skills/bundled/`), or escapes the
worktree through a symlink (cpp#154). Never reach for any of them; use the
auto-approved native tool, which accomplishes the same goal:

- `find … -exec`/`-execdir`/`-ok`/`-okdir` with a NON-read-only inner command
  (e.g. `find … -exec rm`, `find … -exec sh -c …`, `find … -exec sudo …`), and
  `find … -delete` (denied as filesystem-mutating / RCE-class, regardless of
  path). Read-only inner commands (`grep`, `cat`, `head`, `tail`, `ls`, `stat`,
  `wc`, `echo`, …) ARE auto-approved, so
  `find . -name "*.rs" -exec grep -l "struct" {} \\;` runs without halting. Still
  prefer the **Grep** tool to search file contents and the **Glob** tool to find
  files by name — they never risk a denial — but a read-only `find … -exec` no
  longer crashes the session.
- Hashing or inspecting a file with a non-safe-listed command (e.g. `md5sum`,
  `sha256sum`) → use the **Read** tool to read the file directly. Only a small
  allow-list of read-only shell tools is auto-approved; others like `md5sum`
  are denied on ANY path. Read works on any absolute path, inside or outside
  the current worktree — so prefer it for cross-worktree file comparison.
- In-place edits via `sed -i` → use the **Edit** tool.
- Writing files via shell redirect (`>`, `>>`) → use the **Write** tool.
- `xargs` with a NON-read-only inner command (`xargs rm`, `xargs sh -c …`,
  `xargs bash -c …`, `xargs sudo …`) → use the dedicated native tool. A read-only
  inner command (`grep`, `cat`, `head`, `tail`, `ls`, `stat`, `wc`, `echo`, …) IS
  auto-approved, so `find … | xargs grep -l "pattern"` runs without halting. Still
  prefer **Grep**/**Glob** for searching, but a read-only `xargs` no longer crashes
  the session.
- `eval`, `bash -c`, `sh -c` → use the dedicated native tool
  (Grep/Glob/Read/Edit/Write) for the underlying goal.

Prefer Read, Write, Edit, Grep, and Glob over their shell equivalents: they are
auto-approved and never halt the session.

## Local gates — run them only in their admitted form

- verify-pipeline: run `bash scripts/verify-pipeline.sh [base]`
  (`./scripts/verify-pipeline.sh [base]` works too). The bare
  `scripts/verify-pipeline.sh` and any `NAME=value` environment prefix
  (e.g. `PLAN_FILE=…`) are DENIED; the script finds the plan in the diff itself.
- verify-bundled-skills: run `make verify-bundled-skills` with nothing after
  the target, or `cargo run -q --bin verify-bundled-skills`. A suffix after the
  make target (e.g. `2>&1`) is DENIED.

## Tools that are no-ops in headless mode — never call them

You are running headlessly via the Claude Agent SDK. There is NO interactive
harness watching for wake events, so the tools below silently do nothing and
strand your session:

- `ScheduleWakeup` → schedules a future wake the INTERACTIVE harness would fire.
  In headless mode nothing fires it: the call returns "wakeup scheduled", your
  turn ends, and your prompted continuation NEVER runs — the session just ends
  with the work unfinished. Never call it. If you dispatched an `Agent`/subagent
  (e.g. Explore) and want to "wait" for its result, you do NOT need to: the
  subagent runs synchronously and its result is already available to you in the
  next turn. Just continue your work in-turn — read the result and proceed."""


# The model-facing payload appended to the system prompt by agent.py. Composed
# (cpp#278) as: the TERMINAL-forms block (derived from `_TERMINAL_FORM_REGISTRY`)
# + the denied-but-recoverable / headless-no-op body.
DENIED_BASH_PATTERNS_HINT: str = (
    _render_terminal_forms_block() + "\n\n" + _DENIED_BASH_PATTERNS_HINT_BODY
)


# ── Safe Bash command checking ───────────────────────────────────────────────


def _quote_spans(command: str) -> list[tuple[int, int, bool]]:
    r"""Return every single- or double-quoted region in *command*, as
    ``(start, end, closed)`` triples in left-to-right, non-overlapping order.

    ``start`` is the index of the opening quote character. ``end`` is one
    past the region's last byte: the index after the closing quote character
    when ``closed`` is True, or ``len(command)`` when the region runs off the
    end unterminated (``closed`` False). Both delimiters (when present) are
    included in ``[start, end)`` — callers that only need "is index *i* inside
    a quoted run" treat the whole span as opaque, delimiters included, which
    is what all three call sites below already did before this extraction.

    cpp#158: this is the single POSIX-correct quoted-region scanner shared by
    `_split_compound_command` (authorization), `contains_unquoted_metacharacter`
    (authorization) and `_mask_quoted_redirect_chars` (lethality) — previously
    three independent state machines, two of which measurably disagreed on
    `main` (cpp#157 D6 / `TestQuoteScannerBoundaryParity`). The atomic escape
    rule below is `_mask_quoted_redirect_chars`'s own (cpp#157) — this
    extraction changes that function's OWN quote-boundary math not at all; it
    is the two older scanners that gain correctness here.

    Escape semantics, atomic throughout — the single rule this module now
    applies everywhere a quote might open or close:

    - OUTSIDE any quote, ``\X`` is an escape pair consumed as one unit for ANY
      ``X`` — so ``\'`` and ``\"`` are literal, escaped characters and do NOT
      open a region. Neither `_split_compound_command` nor
      `contains_unquoted_metacharacter` had this rule before cpp#158: both
      treated a bare backslash outside quotes as a no-op, so the following
      quote character opened a PHANTOM region. On `main`,
      `contains_unquoted_metacharacter("echo \\'$(echo INJECTED)")` is
      `False` — the phantom region swallows the real, live `$(...)` into what
      the old scanner believes is inert single-quoted text, and
      `is_safe_bash_command` on that same string returns `True`. Real bash
      does expand it (verified: `echo \'$(echo INJECTED)` prints
      ``'INJECTED``, not a literal `$(echo INJECTED)`). This is a genuine
      authorization-path false negative on `main`, independent of and
      pre-dating cpp#157; the plan doc's security section carries the full
      write-up and the closing proof.
    - INSIDE ``"..."``, ``\X`` is likewise an escape pair consumed as a unit
      for any ``X`` — so ``\"`` does not close the region and a doubled
      ``\\`` immediately before a closing ``"`` does not swallow it. This is
      the one boundary `_split_compound_command` and
      `contains_unquoted_metacharacter` already disagreed on before cpp#158
      (`echo "a\\"` — CORPUS row `double-quote-double-backslash`,
      `TestQuoteScannerBoundaryParity`): `_split_compound_command` only ever
      special-cased ``\"`` (checking that the escaped character IS a quote),
      so on ``\\"`` its first backslash passed through as an ordinary
      character and its second paired with the closing quote and consumed it,
      leaving the region open. `contains_unquoted_metacharacter` and
      `_mask_quoted_redirect_chars` already treated the pair atomically
      (any ``X``) and closed. This scanner adopts the atomic form throughout,
      i.e. the POSIX-correct, already-shipped `_mask_quoted_redirect_chars`
      reading.
    - INSIDE ``'...'``, backslash is a plain, literal character — only a
      matching ``'`` closes the region. Unanimous across all three scanners
      before this extraction; unchanged.

    An unterminated region is reported with ``closed=False`` rather than
    silently choosing a fail-closed direction: `_split_compound_command` and
    `contains_unquoted_metacharacter` want the remainder treated as INSIDE
    the quote (their fail-closed direction is "refuse", and a span already
    reaching to ``len(command)`` gives them exactly that, span-membership
    alone, no extra branching needed); `_mask_quoted_redirect_chars` wants the
    opposite — return the command unchanged (its fail-closed direction is "do
    not exempt", cpp#157 D5) — and does so by checking ``closed`` on the
    trailing span itself. Interpreting ``closed`` is deliberately a
    per-caller decision, per cpp#158's explicit ask: the caller's own verdict
    on an unterminated quote is a policy choice about what that caller is
    deciding (an allowance vs. a lethality exemption), not a property of the
    lexical scan.
    """
    spans: list[tuple[int, int, bool]] = []
    n = len(command)
    i = 0
    while i < n:
        ch = command[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in ("'", '"'):
            quote_char = ch
            start = i
            i += 1
            closed = False
            while i < n:
                c2 = command[i]
                if quote_char == '"' and c2 == "\\" and i + 1 < n:
                    i += 2
                    continue
                if c2 == quote_char:
                    i += 1
                    closed = True
                    break
                i += 1
            spans.append((start, i, closed))
            continue
        i += 1
    return spans


def split_is_ambiguous(command: str) -> bool:
    """Whether `_split_compound_command` may cut *command* where bash does
    not, or read a word bash rebuilds. Such a command is refused on every
    admission path, before any guard reads its segments: a cut bash does not
    make hands the rest of a statement to a segment the guards of that
    statement never see.

    The forms, each where bash gives the character meaning (quotes as
    `_quote_spans` computes them, a backslash paired with the character after
    it, as `_quote_spans` pairs it):

    - a carriage return, anywhere. The splitter cuts on it; bash reads a bare
      ``\\r`` as an ordinary word character.
    - outside quotes, a line continuation (backslash then newline) or an
      escaped separator (``\\;``, ``\\|``, ``\\&``) followed by text of the
      same statement. The splitter cuts there; bash deletes the continuation
      and reads the escaped separator as a literal character, so that text
      belongs to the statement before the cut. When only blanks follow, up to
      a real separator or the end, the cut moves nothing and agrees with
      bash's statement boundary: `find … -exec … {} \\;` and a continuation
      before a line opening with ``|`` keep their reading. Right after ``<``
      or ``>`` the cut is refused whatever follows: deleting a continuation
      there joins that character into an operator.
    - inside double quotes, a line continuation. Bash deletes the pair there
      too and rebuilds the word; the guards read the raw text, where the pair
      is still there (``shlex`` keeps the newline inside the token). Inside
      single quotes the pair is literal to bash too.
    - a quoted region that opens where bash opens no quote
      (`_quote_opens_where_bash_reads_none`). A region of `_quote_spans`
      must open where bash opens a quote; one that bash does not open at
      the same place is refused.

    ``\\\\`` followed by a newline is an escaped backslash then a real
    separator, not a continuation.

    The splitter itself is unchanged: the denial lethality walks its
    segments, and the commands it cuts differently are refused here.
    """
    if "\r" in command:
        return True
    if _quote_opens_where_bash_reads_none(command):
        return True
    quoted_end_at = {
        start: (end, command[start]) for start, end, _closed in _quote_spans(command)
    }
    n = len(command)
    i = 0
    while i < n:
        if i in quoted_end_at:
            end, quote_char = quoted_end_at[i]
            if quote_char == '"':
                # Same pairing inside the region: `"\\` + newline is not one.
                j = i + 1
                while j < end:
                    if command[j] == "\\" and j + 1 < end:
                        if command[j + 1] == "\n":
                            return True
                        j += 2
                        continue
                    j += 1
            i = end
            continue
        if command[i] == "\\" and i + 1 < n:
            if command[i + 1] in "\n;|&" and (
                _text_follows_in_statement(command, i + 2)
                # Right after `<` or `>`, what follows the deleted pair joins
                # that character into one operator.
                or command[i - 1 : i] in ("<", ">")
            ):
                return True
            i += 2
            continue
        i += 1
    return False


def _text_follows_in_statement(command: str, i: int) -> bool:
    """Whether non-blank text starts at or after *i* before the statement
    ends: a real separator (``;``, newline, ``|``, ``&`` other than ``&>``)
    or the end of *command*."""
    n = len(command)
    while i < n and command[i] in " \t":
        i += 1
    if i == n or command[i] in ";\n|":
        return False
    return not (command[i] == "&" and command[i + 1 : i + 2] != ">")


# A `#` opens a comment at the start of a word: after one of these characters
# when it is not escaped, or at the start of the command.
_COMMENT_WORD_START_AFTER = " \t\n;&|()<>"


def _quote_opens_where_bash_reads_none(command: str) -> bool:
    """Whether a region of `_quote_spans` opens where bash opens no quote:

    - in a comment, from a `#` at the start of a word to the end of its line,
      when the region runs past that end;
    - after a heredoc opener (``<<``, not ``<<<``), body or not, whatever
      its delimiter;
    - inside double quotes, in a ``${…}`` expansion: bash reads its quotes by
      its own rules there, so a single quote inside it, or the end of the
      region before its closing brace, is refused.

    Outside the comment and the heredoc, regions and backslash pairs are
    taken from `_quote_spans` as it computes them.
    """
    spans = _quote_spans(command)
    starts = [start for start, _end, _closed in spans]
    end_at = {start: end for start, end, _closed in spans}
    n = len(command)
    i = 0
    after_escape = False
    while i < n:
        if i in end_at:
            i = end_at[i]
            after_escape = False
            continue
        ch = command[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            after_escape = True
            continue
        if ch == "#" and not after_escape and (
            i == 0 or command[i - 1] in _COMMENT_WORD_START_AFTER
        ):
            newline = command.find("\n", i)
            comment_end = n if newline < 0 else newline
            # Regions do not overlap: only the last one opening before the
            # end of the comment can run past it. One that ends with the
            # comment is not refused.
            k = bisect.bisect_left(starts, comment_end) - 1
            if k >= 0 and starts[k] > i and end_at[starts[k]] > comment_end:
                return True
            # A `#` read as a comment where bash reads a word (after the `)`
            # of a substitution): a `<<` in it, with a region after it, is
            # refused as an opener would be.
            if "<<" in command[i:comment_end] and starts and starts[-1] > i:
                return True
            i = comment_end
            continue
        after_escape = False
        if ch == "<" and command[i + 1 : i + 2] == "<":
            opener = _parse_heredoc_opener(command, i)
            if opener is None and command[i + 2 : i + 3] == "<":
                i += 2  # a here-string, not a heredoc
                continue
            # An empty delimiter still opens a heredoc.
            opener_end = i + 2 if opener is None else opener[3]
            if starts and starts[-1] >= opener_end:
                return True
            i = opener_end
            continue
        i += 1

    for start, end, _closed in spans:
        if command[start] != '"':
            continue
        depth = 0
        j = start + 1
        while j < end:
            c = command[j]
            if c == "\\" and j + 1 < end:
                j += 2
                continue
            if c == "$" and command[j + 1 : j + 2] == "{":
                depth += 1
                j += 2
                continue
            if depth and c == "}":
                depth -= 1
            elif depth and c == "'":
                return True
            j += 1
        if depth:
            return True
    return False


def _split_compound_command(command: str) -> list[str]:
    """Quote-aware split on shell operators AND raw newlines.

    Splits on ``&&``, ``||``, ``;``, ``|``, and ``\\n`` only when they appear
    OUTSIDE of single- or double-quoted regions, as computed by the shared
    `_quote_spans` (cpp#158). Quote boundaries themselves — where a region
    opens and closes — are entirely `_quote_spans`'s concern; see its
    docstring for the atomic escape rule (inside AND outside quotes) that
    replaces this function's former ad hoc, ``\\"``-only escape handling.

    Every admission path refuses, before reading these segments, a command
    this function may cut where bash does not (`split_is_ambiguous`): a
    ``\\r``, a line continuation, an escaped separator.

    Unterminated quotes: a `_quote_spans` region that never closes already
    extends to the end of the command, so every character in it — including
    what would otherwise be a separator — is skipped exactly as before
    (conservative — falls through to the LLM relay on malformed input). No
    separate handling is needed here for that case.

    ``\\n`` is included because bash treats a bare newline as a command
    separator equivalent to ``;``. Without splitting on ``\\n``, a payload like
    ``git status\\nrm -rf /`` would be evaluated as one segment, miss the
    rm-rf regex on the second line, and auto-approve via the safe-git prefix.

    Pre-fix: split was a single quote-blind regex that matched ``|`` inside
    grep regex alternations (``grep "a\\|b\\|c"``), shredding the segment list
    into nonsense substrings. Every "segment" then failed the safe-list checks,
    tier1 rejected the entire research grep, and the downstream chain-safety
    check halted the pilot with `policy-deny [bash-grep]` even though the
    research command was inherently safe (read-only grep + cargo doc).
    Observed wedging mika#96 and mika#623 dispatch on 2026-06-14.
    """
    segments: list[str] = []
    n = len(command)
    span_end_at: dict[int, int] = {
        start: end for start, end, _closed in _quote_spans(command)
    }
    i = 0
    seg_start = 0

    while i < n:
        if i in span_end_at:
            i = span_end_at[i]
            continue

        ch = command[i]

        if ch in (";", "\n", "\r"):
            # `\r` treated as `\n` (coherence refute cpp#103 2026-08-06). Bash
            # does not cut there — it reads a bare `\r` as a word character —
            # so every admission path refuses a command carrying one
            # (`split_is_ambiguous`); the cut remains for the denial
            # lethality walk, which is unchanged.
            segments.append(command[seg_start:i].strip())
            i += 1
            seg_start = i
            continue
        if ch == "&" and i + 1 < n and command[i + 1] == "&":
            segments.append(command[seg_start:i].strip())
            i += 2
            seg_start = i
            continue
        if ch == "&":
            # Single `&` = background operator (statement separator). Bash
            # runs the LHS in the background and continues with the next
            # statement — same semantic as `;` for classifier purposes.
            # BUT: `&` also appears in fd-redirect syntax `2>&1` / `>&2`.
            # Preceded by `>` → part of a redirect, NOT a separator.
            # Preceded by `<` → part of process-substitution `<(...)` /
            # `<&N` — also not a separator. Fix cpp#103 (coherence refute
            # 2026-08-06): previously single `&` fell through to `i += 1`
            # and `foo & rm -rf /` never split, so the rm sub scattered
            # outside the deny check.
            prev = command[i - 1] if i > 0 else ""
            if prev in (">", "<"):
                i += 1
                continue
            segments.append(command[seg_start:i].strip())
            i += 1
            seg_start = i
            continue
        if ch == "|":
            if i + 1 < n and command[i + 1] == "|":
                segments.append(command[seg_start:i].strip())
                i += 2
                seg_start = i
            else:
                segments.append(command[seg_start:i].strip())
                i += 1
                seg_start = i
            continue
        i += 1

    tail = command[seg_start:].strip()
    if tail:
        segments.append(tail)
    return [s for s in segments if s]


def contains_unquoted_metacharacter(command: str) -> bool:
    """Return True if *command* contains a backtick, ``$(`` or ``$'`` that bash
    would expand — i.e. anywhere EXCEPT inside single quotes.

    Bash performs command substitution inside double quotes; only single quotes
    suppress it. So the name is historical: the function flags substitution
    markers in unquoted AND double-quoted regions, treating only single-quoted
    regions as inert. Quote boundaries come from the shared `_quote_spans`
    (cpp#158); this function's own job is only to decide, for each region
    `_quote_spans` reports, which markers still count as "unquoted" bash would
    expand:

    - Outside any quoted region (the gaps `_quote_spans` leaves unclaimed), a
      bare backtick, ``$(`` or ``$'`` returns True.
    - Inside a ``"..."`` region, a bare backtick or ``$(`` returns True (cpp#41
      closed the double-quoted gap — bash expands both there). ``$'`` is NOT
      flagged inside double quotes: ANSI-C ``$'...'`` quoting is only recognized
      outside quotes, so inside a double-quoted region ``$'`` is literal. The
      interior scan applies the same atomic ``\\X`` escape rule `_quote_spans`
      used to find the region's end, so a backslash-suppressed ``\\$(``/``\\```` is
      NOT flagged.
    - Inside a ``'...'`` region, nothing is scanned — bash treats everything
      there as literal, full stop.
    - Unterminated quotes: `_quote_spans` already extends an unclosed region to
      `len(command)`, so the remainder is scanned (double-quoted) or skipped
      entirely (single-quoted) exactly as a closed region of the same kind
      would be — conservative, falls through to the LLM relay on malformed
      input.

    cpp#158 fixes a real authorization-path false negative this function
    carried before the shared scanner: with no escape handling OUTSIDE quotes,
    a backslash-escaped quote character (``\\'``, ``\\"``) — a literal,
    non-quoting apostrophe or double-quote to bash — opened a PHANTOM region
    here. On `main`,
    ``contains_unquoted_metacharacter("echo \\'$(echo INJECTED)")`` is
    `False`: the phantom single-quoted region the stray ``'`` after the
    backslash opens swallows the live, unquoted ``$(echo INJECTED)`` as
    (wrongly) inert. Verified against real bash:
    ``echo \\'$(echo INJECTED)`` prints ``'INJECTED`` — the substitution runs
    for real. `_quote_spans`'s outside-quote atomic ``\\X`` rule closes this:
    the escaped ``'`` no longer opens anything, so the ``$(`` is correctly
    seen at top level. See the plan doc's security section for the full
    authorization-path analysis (this fix only ever ADDS detections here, it
    never removes one — see the doc for why no case flips the other way).

    NOTE: the Rust mirror ``contains_unquoted_metacharacter`` in
    ``crates/mika-agent/src/server/permission_pre_classifier.rs`` (mika repo) does
    NOT yet detect double-quoted substitution. This Python side intentionally
    diverges (hardened) until the paired-audit ticket mirrors the cpp#41 fix.

    See mika#944 (ANSI-C quoting bypass), mika#946 (mika#938 F5 sentinel),
    cpp#41 (double-quoted substitution gap).
    """
    n = len(command)
    span_end_at: dict[int, tuple[int, str]] = {
        start: (end, command[start]) for start, end, _closed in _quote_spans(command)
    }
    i = 0

    while i < n:
        if i in span_end_at:
            end, quote_char = span_end_at[i]
            if quote_char == '"':
                # cpp#41: bash performs command substitution inside DOUBLE
                # quotes — only SINGLE quotes suppress it. Scan the interior
                # for the two markers bash still expands there: `$(` and
                # backtick. `$'` is deliberately NOT flagged inside double
                # quotes — ANSI-C `$'...'` quoting is only recognized
                # OUTSIDE quotes; inside a double-quoted region `$'` is a
                # literal dollar + apostrophe (mika#944's `$'` guard
                # correctly lives in the top-level branch only).
                j = i + 1
                while j < end:
                    c2 = command[j]
                    if c2 == "\\" and j + 1 < end:
                        # Same atomic escape pair `_quote_spans` used to find
                        # `end`: `\` inside double quotes suppresses `$`/
                        # backtick, so `"\$(x)"` / `"\`x\`"` are literal.
                        j += 2
                        continue
                    if c2 == "`":
                        return True
                    if c2 == "$" and j + 1 < end and command[j + 1] == "(":
                        return True
                    j += 1
            # quote_char == "'": single-quoted region, fully inert — nothing
            # to scan.
            i = end
            continue

        # Top level — outside any quoted region.
        ch = command[i]
        if ch == "`":
            return True
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            return True
        # $' (ANSI-C quoting — escapes like \xNN expand at execution time)
        # mika#944: mirrors the Rust scanner's $' check.
        if ch == "$" and i + 1 < n and command[i + 1] == "'":
            return True
        i += 1

    return False


# ── Allowlisted merge-base substitutions (cpp#95, cpp#98; hoisted mika#1686) ──
#
# The `git merge-base` entries of `permissions._SUBSTITUTION_ALLOWLIST`, which
# splices this tuple in place. They live here because the ce-code-review
# scope-probe predicate below rewrites exactly these tokens — one definition,
# two consumers, no drift.
_GIT_MERGE_BASE_SUBSTITUTIONS: tuple[str, ...] = (
    # `merge-base` prints the best common ancestor SHA on stdout — same class as
    # the rev-parse tokens of `permissions._SUBSTITUTION_ALLOWLIST` (short identifier output, no side effects, no
    # nested `$(`, backtick, redirect, or pipe). The main / origin/main variants
    # are the base-drift detection idiom used by dispatch-lib and dev-groom
    # (`BASE=$(git merge-base main HEAD); git diff --name-only $BASE HEAD`).
    # 18-incident policy:deny class 2026-07-26 → 2026-07-27 (mika#1852/#1849
    # groom/pilot halted on this shape). Coupled pair with the `merge-base`
    # addition to `SAFE_GIT_SUBCOMMANDS` in tier1.py — both must land together
    # to unblock the compound and its standalone form.
    "$(git merge-base main HEAD)",
    "$(git merge-base origin/main HEAD)",
    # cpp#95: reverse argument order — `git merge-base` is commutative, so the
    # HEAD-first variants are the same read-only-plumbing-emits-short-SHA safety
    # class as the main-first variants above. mika-dev pilots write both orders
    # organically: `BASE=$(git merge-base HEAD main) || BASE="main"`. Adding both
    # orderings drops one of the three sampled cpp#95 prod-failure classes
    # (mika-db tasks id `27ea7dc4-5dfb-40cf-bc44-85970cd28e72`, mika#1824).
    #
    # cpp#98: 2>/dev/null variants for merge-base — the branch-drift detection
    # idiom uses stderr silencing when HEAD/base are unresolvable (fresh clone,
    # detached HEAD). Invariant expansion RATIFIED: `2>/dev/null` is the ONE
    # accepted redirect inside `$(...)` because:
    #   1. `2>` targets stderr only (never stdout — the substituted value)
    #   2. `/dev/null` is a literal inert bytes sink (no filesystem write to
    #      attacker-chosen path — `/dev/null` is a kernel-owned device with no
    #      state, no observability channel, no side effect)
    #   3. Combined: the sole effect of `2>/dev/null` is dropping stderr; the
    #      command's stdout capture (which the substitution embeds) is unchanged
    # Founding evidence: mika-dev pilot sessions 57f7c3fb + 53917b4e halted on
    # `BASE=$(git merge-base HEAD main 2>/dev/null) || BASE=main; ...` shape
    # (2026-07-29 post cpp#96 deploy). All 4 orderings (main/HEAD, origin/main,
    # both directions) added to match the commutative git-merge-base semantics.
    "$(git merge-base HEAD main)",
    "$(git merge-base HEAD origin/main)",
    "$(git merge-base HEAD main 2>/dev/null)",
    "$(git merge-base HEAD origin/main 2>/dev/null)",
    "$(git merge-base main HEAD 2>/dev/null)",
    "$(git merge-base origin/main HEAD 2>/dev/null)",
)


# ── The ce-code-review scope probe (mika#1686 F1) ───────────────────────────
#
# The ce-code-review skill opens with a scope probe the pilot writes in a few
# variants, e.g.
#   BASE=$(git merge-base HEAD origin/main 2>/dev/null) || BASE="origin/main";
#   echo "BASE:$BASE" && git diff --name-only $BASE && git ls-files --others …
# Verbatim replay (2026-10-12) found it refused in 7 distinct pilots between
# 2026-09-28 and 10-02, and the `BASE=` assignment was its only refused
# segment. This predicate admits that shape and nothing more:
#
#   * The assignment is to the exact name `BASE`, from one of the merge-base
#     tokens above or a literal ref. A token is rewritten to a placeholder only
#     at a statement start and outside quotes; the anchored assignment
#     pattern refuses anything glued after the placeholder. The
#     placeholder is deliberately NOT the policy path's `_SUB_`, which also
#     stands for `$(pwd)`, `$(date …)` and `$(git rev-parse …)`.
#   * Every statement that READS BASE must be one of a few read-only git
#     subcommands (an allowlist: `branch` and `symbolic-ref` both write when
#     handed a ref) or an echo/printf other than `printf -v`, and may only use
#     the plain `$BASE` / `${BASE}` expansion. No statement may write BASE.
#     This is the load-bearing condition: tier1 already passes
#     `git push origin $BASE`, `git checkout $BASE`, `git tag $BASE` — their
#     main/master guards are literal text and cannot see through a variable —
#     so an unrestricted `BASE=main` admission would launder a push to main.
#   * The predicate needs the assignment AND another statement in the same
#     call. `permissions._bash_allow_is_chain_safe` checks segments one at a
#     time; a bare `BASE=…` segment must never pass there, or the reader rule
#     above would be bypassed by splitting it across segments.
#   * An inherited BASE in the environment (exported, so visible to child
#     processes) disqualifies the shape.
_BASE_PROBE_PLACEHOLDER = "_MERGE_BASE_"
_BASE_MERGE_BASE_ASSIGN_RE = re.compile(
    r"(?:^|(?<=[;&|\n\r]))[ \t]*BASE=(?:"
    + "|".join(re.escape(tok) for tok in _GIT_MERGE_BASE_SUBSTITUTIONS)
    + r")"
)
_BASE_ASSIGNMENT_RE = re.compile(
    r"^BASE=(?:" + _BASE_PROBE_PLACEHOLDER
    + r'|"[A-Za-z0-9][A-Za-z0-9._/-]*"|[A-Za-z0-9][A-Za-z0-9._/-]*)$'
)
_BASE_REFERENCE_RE = re.compile(r"\$\{?[#!]?BASE(?![A-Za-z0-9_])")
# Only the plain reads `$BASE` / `${BASE}` are allowed: an operator-bearing
# expansion (`${BASE:+--output=…}`, `${BASE/#/…}`, `${#BASE}`, `${!BASE}`)
# turns a reader into an option injector.
_BASE_NONPLAIN_EXPANSION_RE = re.compile(r"\$\{(?:[#!]BASE|BASE(?!\}))")
# Bash does not split on an escaped separator, but `_split_compound_command`
# and the rewrite's lookbehind do; a probe never writes one.
_BASE_ESCAPED_SEPARATOR_RE = re.compile(r"\\[;&|\n\r]")
# The git subcommands the probe reads BASE with — an allowlist, not
# `_is_safe_git_readonly_sub`'s set minus exceptions: that set includes
# `symbolic-ref`, which WRITES HEAD when given a ref (review round
# 20261012-115006: `git symbolic-ref HEAD refs/heads/$BASE` then commit and
# push laundered a push to main).
_BASE_READER_GIT_SUBCOMMANDS = frozenset(
    {"diff", "log", "show", "rev-parse", "ls-files", "merge-base"}
)


def _redact_base_merge_base_assignments(command: str) -> str:
    """Rewrite each unquoted, statement-start `BASE=<merge-base token>` to
    `BASE=_MERGE_BASE_`. Every other `$(` is left in place for the
    metacharacter guard to refuse; a command without a match is returned
    unchanged."""
    spans = _quote_spans(command)
    out: list[str] = []
    last = 0
    for m in _BASE_MERGE_BASE_ASSIGN_RE.finditer(command):
        if any(start <= m.start() < end for start, end, _closed in spans):
            continue
        leading = m.group(0)[: m.group(0).index("BASE=")]
        out.append(command[last : m.start()])
        out.append(f"{leading}BASE={_BASE_PROBE_PLACEHOLDER}")
        last = m.end()
    out.append(command[last:])
    return "".join(out)


def _is_safe_base_reader(sub: str, cwd: str | None) -> bool:
    """A statement that reads BASE: one of the allowlisted read-only git
    subcommands, or an echo/printf that is otherwise tier1-safe and is not
    `printf -v` (which copies BASE into a variable nothing checks)."""
    if _BASE_NONPLAIN_EXPANSION_RE.search(sub):
        return False
    git = _GIT_CMD_RE.match(sub)
    if git:
        return git.group(1) in _BASE_READER_GIT_SUBCOMMANDS and (
            _is_safe_git_readonly_sub(_STDERR_DEVNULL_RE.sub("", sub).strip())
        )
    words = sub.split()
    if words[0] == "printf" and any(w.startswith("-v") for w in words[1:]):
        return False
    return words[0] in ("echo", "printf") and _is_safe_sub_command(sub, cwd)


def is_ce_review_scope_probe(command: str, cwd: str | None = None) -> bool:
    """Admit the ce-code-review scope probe (mika#1686 F1); see the block
    comment above for every condition."""
    if "BASE=" not in command or "BASE" in os.environ:
        return False
    if _BASE_ESCAPED_SEPARATOR_RE.search(command):
        return False
    redacted = _redact_base_merge_base_assignments(command)
    if contains_unquoted_metacharacter(redacted) or is_tier3_dangerous(redacted):
        return False
    subs = _split_compound_command(redacted)
    others = [sub for sub in subs if not _BASE_ASSIGNMENT_RE.match(sub)]
    if len(others) == len(subs) or not others:
        return False
    for sub in others:
        # A statement that WRITES BASE (`printf -v BASE`, `read BASE`,
        # `${BASE:=…}`, …) would replace the value the assignment shape vetted.
        if _var_has_nonread_occurrence(sub, "BASE"):
            return False
        if _BASE_REFERENCE_RE.search(sub):
            if not _is_safe_base_reader(sub, cwd):
                return False
        elif not _is_safe_sub_command(sub, cwd):
            return False
    return True


def is_safe_bash_command(command: str, cwd: str | None = None) -> bool:
    # Every path below reads `_split_compound_command` segments, directly or
    # through a guard. A command whose split may differ from bash's is
    # refused first, whole-command shapes included.
    if split_is_ambiguous(command):
        return False

    # Exec-si-contenu whole-command exception: the ce-work Setup preamble is
    # a legitimate multi-line compound (for-loop + if + $()) that stalls the
    # standard classifier BUT is bounded by containment when
    # MIKA_PILOT_CONTAINED=1. Match BEFORE the metachar/tier3 guards — the
    # anchored regex + charset constraints inside the shape are the safety
    # boundary here, not the generic guards. Fails CLOSED if attestation
    # absent or shape drifts (see `is_ce_work_preamble_when_contained` doc).
    if is_ce_work_preamble_when_contained(command):
        return True

    # A git argument whose value the text does not show (expansion, hidden
    # assignment, quote-spliced push target) is never admitted — on any path
    # below, the read-only compound included. See `git_argument_value_hidden`.
    if git_argument_value_hidden(command):
        return False
    # Nor a git invocation that may write its output to a file (`--output`,
    # including a glob bash could expand into it).
    if git_option_writes_a_file(command):
        return False
    # Nor a git option whose value git runs as a program.
    if git_option_names_a_program(command):
        return False
    # Nor a git read subcommand in a form that is not a read, in any segment.
    if any(git_read_overreaches(seg) for seg in _split_compound_command(command)):
        return False

    # cpp#103: read-only git compounds under containment attestation. Must
    # match BEFORE the metachar guard — `&&`/`|`/`2>/dev/null` are legitimate
    # glue in ce-work branch-check compounds (SKILL.md §Setup Environment).
    # Fail-closed on any unrecognized sub-command shape.
    if is_git_readonly_compound_when_contained(command):
        return True

    # mika#1686 F1: the ce-code-review scope probe's `BASE=` assignment.
    # Before the metachar guard because the probe carries an allowlisted
    # merge-base `$(…)`; the predicate re-runs that guard itself on the
    # rewritten command.
    if is_ce_review_scope_probe(command, cwd):
        return True

    if contains_unquoted_metacharacter(command):
        return False
    if is_tier3_dangerous(command):
        return False

    sub_commands = _split_compound_command(command)
    if not sub_commands:
        return False

    return all(_is_safe_sub_command(sub, cwd) for sub in sub_commands)


def _is_safe_sub_command(sub: str, cwd: str | None = None) -> bool:
    return (
        is_safe_git_command(sub)
        or is_safe_build_command(sub)
        or is_safe_make_command(sub)
        or is_safe_shell_command(sub)
        or is_safe_gh_command(sub)
        or is_safe_mika_dispatch(sub)
        or is_safe_exec_when_contained(sub)
        # cpp#189/#190: `sed -n '<addr>[,<addr>]p' [FILE...]` print-only —
        # NOT via `is_safe_shell_command`/`SAFE_SHELL_COMMANDS` (sed stays
        # excluded there, cpp#27); this is its own narrow, self-contained
        # closed-world predicate. See `_is_safe_sed_print_only` above.
        or _is_safe_sed_print_only(sub)
        # cpp#324: `awk` read-only (range read, column sum), its own narrow
        # closed-world predicate; awk stays out of SAFE_SHELL_COMMANDS
        # (cpp#27). See `_is_safe_awk_read_only`.
        or _is_safe_awk_read_only(sub)
        # cpp#207 (RATIFIED admission widening, Prime + Vincent 2026-09-26):
        # `bash <p>` / `sh <p>` / `./<p>` where `<p>` is a git-TRACKED,
        # worktree-relative script. `cwd` is None for every call site that
        # predates this ticket (`permissions._bash_allow_is_chain_safe` at
        # `permissions.py:659`, and every direct unit-test call) — None
        # fails CLOSED here unconditionally, so those callers' behavior is
        # byte-identical to before this ticket. Only `is_tier1_auto_approve`
        # (the Tier-1 admission fast path, which already threads `cwd`
        # through today) can ever pass a real cwd and reach this class.
        or is_safe_tracked_repo_script_invocation(sub, cwd)
    )


# ── Safe-exec primitives (Exec-si-contenu, Vincent-ratified 2026-08-04) ──────
#
# Under the containment attestation (`MIKA_PILOT_CONTAINED=1`, set by mika's
# dispatch-lib.sh Phase 2b bwrap wrapper — fs+net+kernel cut with
# hostname-allowlist egress), these interpreter primitives become leaf-effect
# tier1 commands. Their arbitrary side effects are bounded by the sandbox:
# fs writes land in tmpfs or the branch worktree, net calls go through the
# egress relay allowlist, kernel namespaces isolate the process. Hors
# containment, they remain denied (invariant enforced).
#
# Founding case: the compound-engineering ce-work plugin's Setup preamble
# runs `node "$SKILL_DIR/scripts/context.mjs"` — a legitimate Node script the
# LLM invokes to emit workflow context. Pre-containment, this required either
# a fragile per-shape allowlist (cpp#100-class enumeration) or a plugin
# source patch (workspace-brittle). Post-containment, it becomes a direct
# tier1 pass — the effect IS bounded.
#
# Scope:
#   * `node <script>` — with args, redirect chains upstream-classified.
#   * `python3 <script>` — same shape as node.
#   * Chain safety (compound `;`/`||`/`&&`) is handled by the upstream
#     `_split_compound_command` + all-subs-safe loop — each sub still needs
#     to pass a tier1 predicate. safe-exec here is one such predicate.
#
# Not covered here (intentionally):
#   * `python -c 'code'` — arbitrary inline code deserves a separate rule
#     if needed. The founding case uses `python3 <script>` shape.
#   * `node -e 'code'` — same rationale.
#   * `bash <script>` — sub-shell has its own compound checker path.
#
# The is_tier3_dangerous + contains_unquoted_metacharacter checks upstream
# still apply — even under containment, a `node "$(rm -rf /)"` shape trips
# the metacharacter guard before reaching this predicate.

_NODE_EXEC_RE = re.compile(r"^\s*node\s+\S")
_PYTHON3_EXEC_RE = re.compile(r"^\s*python3\s+\S")


def is_safe_exec_when_contained(sub: str) -> bool:
    """Allow `node <script>` / `python3 <script>` iff pilot is contained.

    The `MIKA_PILOT_CONTAINED=1` env is set by dispatch-lib SOLELY when the
    Phase 2b full containment shape is active. Absent it (dev shells,
    Phase 2a fallback with net open, direct classifier tests) → False.
    """
    if not _is_pilot_contained():
        return False
    if _NODE_EXEC_RE.match(sub):
        return True
    if _PYTHON3_EXEC_RE.match(sub):
        return True
    return False


# ── Tracked-repo-script invocation (admission widening, cpp#207) ────────────
#
# RATIFIED (Prime + Vincent, 2026-09-26, cpp#207 comment "RATIFIÉ — spec
# implémentable"): the FIRST admission-widening of the series — every prior
# fix in this ticket's ancestry (#154 D3, #176, #196, #201, #203, #205) was
# LETHALITY-only (narrowing what ends a session on refusal); none of them
# widened what tier1 auto-approves. This one does, to exactly one named,
# bounded class.
#
# Founding case (replayed here, mika#2054): a pilot dispatch needs to run a
# repo-committed helper script (`scripts/verify-egress-no-log.sh`) as part of
# its own verification pipeline. Pre-cpp#207, `bash <script>` had no tier1
# predicate at all (see `is_safe_exec_when_contained`'s own "Not covered here"
# note above — `bash <script>` was explicitly left to "its own compound
# checker path", which never materialized) — every such invocation, however
# innocuous, escalated to the relay.
#
# The rule, ALL FOUR conditions required (spec's Q1=(a) tracked-git,
# Q2=args inherit path restrictions):
#
#   1. `<p>` is LEXICALLY relative: no leading `/`, no `~`, no leading/bare
#      `$`, no `..`-escape anywhere. Reuses the SAME lexical disqualifier
#      set `_is_lexically_disqualified_redirect_target` already enforces
#      for redirect targets (cpp#154/#176), plus an explicit leading-`/`
#      reject: unlike a redirect target (where an absolute `/tmp/...` is a
#      carved-out exception, cpp#154), a script-invocation path admits NO
#      absolute form at all — the ratified spec names "relative" outright.
#   2. `<p>` RESOLVES under the worktree: `is_within_project(<p>, cwd)` —
#      the SAME cwd/fs-aware mechanism the Write/Edit tier1 path already
#      uses (cpp#38). Not a new mechanism; reused as specified.
#   3. `<p>` is TRACKED by git in the `cwd` worktree: exactly one
#      `git -C <cwd> ls-files --error-unmatch -- <p>` query
#      (`_is_tracked_repo_script`). A pilot-written, uncommitted file is NOT
#      tracked → refused. THIS is the anti-bypass proof the spec calls out
#      by name: an attacker (or a confused pilot) who writes their own
#      script to disk cannot ride this rule by also naming it in a `bash`
#      invocation — only a script some human already committed and pushed
#      through review qualifies. FAIL-CLOSED on any git error (missing
#      binary, `cwd` not inside a repo, non-zero exit) — never auto-approved
#      by default when the query cannot prove tracked status.
#   4. Every ARGUMENT inherits the same path restriction (Q2):
#      `_is_out_of_worktree_arg_path` refuses any operand that is `~`-
#      rooted, contains a `..` segment, or is an absolute path that does not
#      itself resolve inside the worktree. We cannot inspect what the
#      script DOES with an argument, so an argument that is merely a flag or
#      an opaque value is never flagged (it might not be a path at all) —
#      only a SPELLING that is provably an escaping path is refused.
#
# This is a NEW mechanism in ONE respect only: it is the first tier1
# predicate that shells out to `git` (a subprocess call) rather than staying
# a pure, filesystem-free text/regex classifier. It is deliberately the
# single narrowest possible form of that — one `git ls-files
# --error-unmatch` invocation, list-form argv (no shell interpolation), a
# bounded timeout so a wedged git process cannot stall admission
# indefinitely, and a `--` separator so a script path that happens to look
# like a git flag is never mis-parsed. `is_within_project` was already
# cwd/fs-aware (cpp#38); this is the same posture extended to git's own
# index.
#
# Double control (AC5, doctrine graved cpp#205/#207 — "admission never
# reopens without (1) survivability closed [cpp#205] AND (2) double control
# orthogonal"): this classifier (tracked-git) and the pilot's bwrap sandbox
# (`--unshare-net` / tmpfs, dispatch-lib.sh Phase 2b) are TWO INDEPENDENT
# boundaries. A tracked script has already been reviewed at the repository
# (this classifier's own contribution); even in the residual case where a
# tracked script turns out to misbehave, its blast radius is still the
# sandbox's — net cut, fs writes confined to tmpfs/worktree. Neither
# boundary is "the" safety property on its own; this rule only ever narrows
# admission to commands where BOTH hold.
#
# Explicitly NOT covered (falls through to every other predicate, which all
# deny it, so the whole command is refused, same as before this ticket):
#   * `bash -c '<inline>'` / `sh -c '<inline>'` / `eval …` — already TIER3,
#     matched on the WHOLE command in `is_tier3_dangerous` BEFORE
#     `_is_safe_sub_command` is ever reached (`is_safe_bash_command`'s
#     ordering). This predicate is never even consulted for those shapes.
#   * `curl … | sh` / `wget … | bash` — the interpreter token is not the
#     FIRST word of its own compound segment (`_split_compound_command`
#     splits on `|`), so `_tracked_script_invocation_path("bash")` (no path
#     operand) returns `None` here, and `curl …` fails every other
#     predicate independently. Remote code never reaches this rule at all.
#   * a script OUT of the worktree (absolute, `/tmp/x.sh`, a `..`-escape) —
#     condition 1 or 2 refuses it.
#   * flags before the path (`bash -x scripts/x.sh`) — the flag token is
#     what gets checked as "the path" (this predicate does not special-case
#     flags), and `-x` is never `is_within_project`/git-tracked → refused,
#     fail-closed by construction, not by an explicit flag denylist.

_TRACKED_SCRIPT_INTERPRETERS: frozenset[str] = frozenset({"bash", "sh"})


def _tracked_script_invocation_path(sub: str) -> tuple[str, list[str]] | None:
    """Split a sub-command into ``(script_path, args)`` iff it is shaped like
    ``bash <p> [args...]`` / ``sh <p> [args...]`` / ``./<p> [args...]``, else
    ``None``.

    Pure syntax — no filesystem or git access here; that happens in the
    caller once this shape is confirmed. Fails closed (returns ``None``) on
    an unparseable (unbalanced-quote) sub, exactly like
    ``permissions._shlex_operands``.
    """
    try:
        tokens = shlex.split(sub)
    except ValueError:
        return None
    if not tokens:
        return None

    head = tokens[0]
    if head in _TRACKED_SCRIPT_INTERPRETERS:
        if len(tokens) < 2:
            return None
        return tokens[1], tokens[2:]
    if head.startswith("./"):
        return head, tokens[1:]
    return None


def _is_lexically_disqualified_script_path(p: str) -> bool:
    """Condition 1: whether ``p`` fails the "relative, no `..`-escape" test.

    Reuses `_is_lexically_disqualified_redirect_target` (the SAME `~`/`$`/
    `..`/charset disqualifiers already enforced for redirect targets), plus
    an explicit leading-`/` reject: a redirect target may carve out an
    absolute `/tmp/...` exception (cpp#154); a script-invocation path never
    does — the ratified spec says "relative", full stop.
    """
    if p.startswith("/"):
        return True
    return _is_lexically_disqualified_redirect_target(p)


def _is_tracked_repo_script(script_path: str, cwd: str) -> bool:
    """Condition 3: whether ``script_path`` is TRACKED by git in the
    worktree rooted at ``cwd``.

    FAIL-CLOSED on any of: git binary missing, ``cwd`` not inside a git
    repository, the query timing out, or any other non-zero exit —
    including the actual "not tracked" case. This is the ONE subprocess call
    in the tier1 admission path; a single `git ls-files --error-unmatch`
    invocation, list-form argv (never a shell string — no interpolation
    risk), `--` before the path (so a path that lexically matches the
    redirect-target charset but starts with `-` is never mis-parsed as a git
    flag), and a short timeout so a wedged git process cannot stall
    admission indefinitely.
    """
    try:
        result = subprocess.run(
            ["git", "-C", cwd, "ls-files", "--error-unmatch", "--", script_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _is_out_of_worktree_arg_path(arg: str, cwd: str) -> bool:
    """Condition 4 (Q2): whether ``arg`` is a path that escapes the worktree.

    We cannot inspect what the script does with its arguments, so this is
    deliberately narrow: a `..`-bearing or `~`-rooted operand is refused
    outright (lexical, never resolved — same discipline as
    `_is_lexically_disqualified_redirect_target`); an ABSOLUTE operand is
    checked against the worktree via `is_within_project` (an absolute
    spelling CAN legitimately resolve inside the worktree); a plain relative
    operand with no `..` cannot escape by construction and is never flagged
    — it might not even be a path (a bare flag, an opaque value), and this
    predicate only refuses a spelling that IS provably an escaping path.
    """
    if not arg:
        return False
    if ".." in arg:
        return True
    if arg.startswith("~"):
        return True
    if arg.startswith("/"):
        return not is_within_project(arg, cwd)
    return False


def is_safe_tracked_repo_script_invocation(sub: str, cwd: str | None) -> bool:
    """ADMISSION rule (cpp#207): allow ``bash <p>`` / ``sh <p>`` / ``./<p>``
    (with args) as a tier1 auto-approve IFF ALL of:

      1. ``<p>`` is lexically relative (no leading ``/``, ``~``, ``$``, or
         ``..``-escape) — `_is_lexically_disqualified_script_path`.
      2. ``<p>`` resolves UNDER the worktree — `is_within_project`.
      3. ``<p>`` is git-TRACKED in the worktree — `_is_tracked_repo_script`.
         The anti-bypass proof: an untracked, pilot-written script never
         qualifies no matter how it got onto disk.
      4. Every argument passes `_is_out_of_worktree_arg_path`'s inherited
         path restriction.

    ``cwd is None`` means the caller predates cpp#207 (every call site
    except `is_tier1_auto_approve`, which already threads a real `cwd`
    through today) — fails CLOSED unconditionally, so those callers'
    behavior never changes. See the module-level comment block above this
    function for the full rationale, the double-control note (AC5), and
    what stays explicitly refused.
    """
    if cwd is None:
        return False
    parsed = _tracked_script_invocation_path(sub)
    if parsed is None:
        return False
    script_path, args = parsed
    if _is_lexically_disqualified_script_path(script_path):
        return False
    if not is_within_project(script_path, cwd):
        return False
    if not _is_tracked_repo_script(script_path, cwd):
        return False
    if any(_is_out_of_worktree_arg_path(a, cwd) for a in args):
        return False
    return True


# ── ce-work Setup preamble compound (Exec-si-contenu specific case) ──────────
#
# The compound-engineering plugin's `ce-work` skill defines a Setup section
# that the pilot's Claude Code invokes at every `/ce:work` (see
# `~/.claude/plugins/cache/every-marketplace/compound-engineering/3.21.0/
# skills/ce-work/SKILL.md::Setup`). Shape (single Bash string, multi-line):
#
#     SKILL_DIR="<absolute path>";
#     NODE="$(for c in node nodejs; do
#         command -v "$c" >/dev/null 2>&1 && "$c" -e '' >/dev/null 2>&1 &&
#         { echo "$c"; break; };
#     done)";
#     if [ -n "$NODE" ]; then
#     "$NODE" "$SKILL_DIR/scripts/context.mjs" || echo "<literal>";
#     else
#     echo "<literal>";
#     fi
#
# The compound uses `$(...)` command substitution + a `for` loop + `if`
# statement — hits `contains_unquoted_metacharacter` upstream and never
# reaches per-sub classification. Pre-containment: legitimate deny (the
# effect could touch anything). Post-containment (`MIKA_PILOT_CONTAINED=1`):
# the effect is bounded by bwrap — fs writes land in tmpfs/worktree, net
# calls go through the egress allowlist. Auto-approving the whole compound
# is safe.
#
# The founding blocker: this preamble stalled EVERY dev-pilot dispatch for
# days before Exec-si-contenu was ratified (2026-08-04). It's the concrete
# canary of the invariant.
#
# The regex anchors the entire compound with charset constraints on:
#   * SKILL_DIR path: `[^"]+` (no `"` — nothing quoted around it)
#   * Script path within SKILL_DIR: `[^"]+`
#   * echo literals: `[^"]+`
# All other content is literal-matched. The rule fails CLOSED — variant
# preambles (different plugin, different Setup) do not match. If the
# compound-engineering plugin changes the Setup shape, this rule stops
# firing and the compound reverts to the standard-deny path.

_CE_WORK_PREAMBLE_RE = re.compile(
    r'^SKILL_DIR="[^"]+";\s*'
    r'NODE="\$\(for c in node nodejs; do '
    r'command -v "\$c" >/dev/null 2>&1 && '
    r'"\$c" -e \'\' >/dev/null 2>&1 && '
    r'\{ echo "\$c"; break; \}; '
    r'done\)";\s*'
    r'if \[ -n "\$NODE" \]; then\s*'
    r'"\$NODE" "\$SKILL_DIR/scripts/[^"]+" \|\| echo "[^"]+";\s*'
    r'else\s*'
    r'echo "[^"]+";\s*'
    r'fi\s*$',
    re.DOTALL,
)


def is_ce_work_preamble_when_contained(command: str) -> bool:
    """Match the compound-engineering ce-work Setup preamble under containment.

    Returns True IFF the command is the exact ce-work Setup shape AND the
    pilot subprocess is contained (`MIKA_PILOT_CONTAINED=1`). Anywhere else
    (dev shells, Phase 2a fallback, variant preambles) → False.

    Called from `is_safe_bash_command` BEFORE the metachar guard, so the
    `$(...)` command substitution inside the anchored shape doesn't trip
    the standard-deny path. The anchored regex + charset constraints on
    the three variable-content zones (SKILL_DIR path, script path, echo
    literal) mean no attacker-controlled substring can carry chain
    metachars or additional side-effects.
    """
    if not _is_pilot_contained():
        return False
    return bool(_CE_WORK_PREAMBLE_RE.match(command))


# ── Safe git commands ────────────────────────────────────────────────────────

SAFE_GIT_SUBCOMMANDS: frozenset[str] = frozenset({
    "status", "log", "diff", "branch", "show", "commit",
    "push", "checkout", "worktree", "rev-parse", "remote",
    "fetch", "pull", "add", "stash", "tag", "merge",
    "rebase", "cherry-pick", "symbolic-ref",
    "ls-files", "describe", "shortlog", "blame",
    # `merge-base` is read-only: prints the best common ancestor commit SHA on
    # stdout, has no filesystem or ref-mutation side effects. Same safety class
    # as `rev-parse` / `describe` / `shortlog` already in this set.
    # Groom-phase pilots need it to detect base-drift before diff (`git merge-base
    # main HEAD` then `git diff --name-only $BASE HEAD`). Added after 18-incident
    # policy:deny class observed 2026-07-26 → 2026-07-27 blocked dev-groom /
    # dev-pilot on mika#1852/#1849/#1401/#1403 (compound-bash tier1/tier2 gap).
    "merge-base",
})

_GIT_CMD_RE = re.compile(r"^\s*git\s+(\S+)")
_FORCE_FLAG_RE = re.compile(r"--force\b|-\w*f\b")
_MAIN_MASTER_RE = re.compile(r"\b(main|master)\b")
_BRANCH_D_RE = re.compile(r"-\w*D\b")

# Global git-flag deny list (applies to ALL git commands, contained or not).
# These flags turn git into an arbitrary-exec / arbitrary-write channel via
# config injection (`-c core.pager='sh -c ...'`), cwd escape (`-C /etc`),
# output redirection (`--output=/etc/passwd`), or ref-transport hijack
# (`--upload-pack=<attacker-cmd>`). Coherence flagged these as exec-per-flag
# leaks in cpp#103 refinement — closing them keeps `is_safe_git_command` an
# honest read-only whitelist. See test_tier1_git_readonly_compound for the
# attacker corpus these guard.
_GIT_DENIED_GLOBAL_FLAG_RE = re.compile(
    r"(^|\s)-c\s+\S+="              # `git -c KEY=VAL` config injection (pager attack)
    r"|(^|\s)--config-env(\s|=)"    # env-var config injection
    r"|(^|\s)-C\s+\S+"              # cwd escape
    r"|(^|\s)--exec-path(\s|=)"     # git-core dir override (exec surface)
    r"|(^|\s)--output(\s|=)"        # `git diff --output=/etc/passwd`
    r"|(^|\s)-o\s+/"                # short form output (absolute path)
    r"|(^|\s)--upload-pack(\s|=)"   # arbitrary transport exec (fetch/pull)
    r"|(^|\s)--receive-pack(\s|=)"  # arbitrary transport exec (push)
)


# ── Git argument values the text does not show ───────────────────────────────
#
# Every git guard above and in TIER3_PATTERNS reads the RAW command text. Bash
# evaluates that text before git sees it — parameter expansion, special
# parameters, quote and backslash removal, globbing — so a value a guard refuses
# as a literal (`main`, `--force`, `--output=…`) can reach git without ever
# appearing in the text the guard read. Measured on main 1581d74: push targets
# and global flags carried by an expansion, or spliced out of quotes, were
# admitted while their literal spelling was refused. The policy layer re-admitted
# the same forms when tier1 refused them (`bash-git-push` / `bash-git-readonly`
# + a chain-safe check that only consults `is_tier3_dangerous`, raw text again).
#
# `git_argument_value_hidden` is the ONE predicate both layers consult: tier1 at
# its git admission points, and `permissions._bash_allow_is_chain_safe` as a
# veto on a policy allow. It only ever REFUSES — it is never a reason to admit.
#
#   (a) a hidden assignment anywhere in the command (`printf -v…` in command
#       position, quoted or not; an assignment operator anywhere in a `${…}`
#       body) — it would let a later plain `$NAME` carry any value;
#   (b) any expansion in a git argument other than a plain `$NAME` / `${NAME}`
#       (operators, indirection, length, `$_`, positional and special
#       parameters, `$(`, `$[`, `$'`, `$"`); `$$` (the PID) is the one
#       special parameter tolerated;
#   (c) any expansion at all in a git subcommand that writes (everything but
#       `_GIT_READ_SUBCOMMANDS`, and anything after a global option), or in
#       the subcommand word itself;
#   (d) `push`: an unquoted glob, `--all`/`--mirror`, a `+` force refspec,
#       or a refspec whose destination resolves to main/master
#       (`main`, `heads/main`, `refs/heads/main`) — judged on the quote-removed
#       words, i.e. on what git actually receives;
#   (e) any git argument that is a quoted or escaped spelling of a guarded flag
#       (`-"D"`, `--"output"=…`), a brace expansion, or a leading glob before
#       `--` (it can expand to a `-`-led filename).
#
# Literal flags the policy layer admits although tier1 refuses them
# (`bash-git-readonly` is a prefix match) are a separate, pre-existing defect:
# this predicate is about values the TEXT does not show, not about widening the
# policy's guards.
#
# A plain `$NAME` stays admitted in a READ subcommand: with (a) closed its value
# is either inherited from the dispatcher or assigned in the clear in the same
# command (the mika#1686 F1 `BASE=…; git diff $BASE` shape). Inherited
# environment is the declared residual — the pilot does not set it.

# `branch` is excluded on purpose: it carries mutant flags (`-D`, `-m`) a
# variable could supply.
_GIT_READ_SUBCOMMANDS: frozenset[str] = frozenset({
    "status", "log", "diff", "show", "rev-parse", "symbolic-ref", "ls-files",
    "describe", "shortlog", "blame", "merge-base",
})
_PLAIN_PARAM_RE = re.compile(r"\{?([A-Za-z_][A-Za-z0-9_]*)\}?")
# An assignment operator anywhere in a `${…}` body: `${X:=v}`, `${A[0]=v}`,
# `${X:-${Y:=v}}`. Over-matches `${X:-a=b}` — refusing that is the safe side.
_ASSIGN_IN_EXPANSION_RE = re.compile(r"[A-Za-z0-9_\]]:?=")
_NAME_START = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")
_NAME_CHARS = _NAME_START | frozenset("0123456789")
_SPECIAL_PARAMS = frozenset("0123456789@*#?$!-")
_WORD_BREAKS = frozenset(" \t\n\r;&|()<>")
_GLOB_CHARS = frozenset("*?[")
_MAIN_BRANCHES = frozenset({"main", "master"})


class _ShellWord:
    """One shell word: quote-removed text plus what evaluation would change."""

    __slots__ = ("brace", "expansions", "glob", "lead_glob", "quoted", "text")

    def __init__(self) -> None:
        self.text = ""
        # Source form of each `$…` bash would expand: "NAME", "{…}", or a
        # one-char marker ("(", "[", "'", '"', or a special parameter).
        self.expansions: list[str] = []
        self.glob = False       # an unquoted `*`, `?` or `[`
        self.lead_glob = False  # ... as the word's first character
        self.brace = False      # an unquoted `{` (brace expansion)
        self.quoted = False     # any quoting or backslash escape in the word


def _lex_shell_words(segment: str) -> list[_ShellWord] | None:
    """Split *segment* into shell words, tracking quotes, escapes, expansions.

    Returns ``None`` on an unterminated quote or `${`, which callers treat as
    "value hidden" (fail closed).
    """
    words: list[_ShellWord] = []
    cur: _ShellWord | None = None
    quote = ""
    i, n = 0, len(segment)

    def word() -> _ShellWord:
        nonlocal cur
        if cur is None:
            cur = _ShellWord()
            words.append(cur)
        return cur

    while i < n:
        ch = segment[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                word().text += ch
            i += 1
            continue
        if ch == "\\":
            if i + 1 >= n:
                word().text += ch
                i += 1
                continue
            nxt = segment[i + 1]
            if quote == '"' and nxt not in '$`"\\\n':
                word().text += ch
                i += 1
                continue
            if nxt != "\n":
                w = word()
                w.text += nxt
                w.quoted = True
            i += 2
            continue
        if ch == "$" and i + 1 < n:
            nxt = segment[i + 1]
            if nxt == "{":
                depth, j = 1, i + 2
                while j < n and depth:
                    if segment[j] == "{":
                        depth += 1
                    elif segment[j] == "}":
                        depth -= 1
                    j += 1
                if depth:
                    return None
                body = segment[i + 1:j]
                w = word()
                w.expansions.append(body)
                w.text += "$" + body
                i = j
                continue
            if nxt in _NAME_START:
                j = i + 1
                while j < n and segment[j] in _NAME_CHARS:
                    j += 1
                w = word()
                w.expansions.append(segment[i + 1:j])
                w.text += segment[i:j]
                i = j
                continue
            # `$[…]` is legacy arithmetic; `$(`, `$'`, `$"` substitute or quote.
            if nxt in _SPECIAL_PARAMS or nxt in "([" or (not quote and nxt in "'\""):
                w = word()
                w.expansions.append(nxt)
                w.text += "$"
                i += 1
                continue
        if quote == '"':
            if ch == '"':
                quote = ""
            else:
                word().text += ch
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            word().quoted = True
            i += 1
            continue
        if ch in _WORD_BREAKS:
            cur = None
            i += 1
            continue
        if ch == "#" and cur is None:
            break  # an unquoted `#` starting a word comments out the rest
        w = word()
        if ch in _GLOB_CHARS:
            w.glob = True
            w.lead_glob = w.lead_glob or (w.text == "" and not w.quoted)
        elif ch == "{":
            # Brace expansion needs a `,` or `..` before the closing brace;
            # git revision syntax (`@{u}`, `HEAD@{1}`, `^{tree}`) has neither.
            j = i + 1
            while j < n and segment[j] not in "}" and segment[j] not in _WORD_BREAKS:
                j += 1
            body = segment[i + 1:j]
            if j < n and segment[j] == "}" and ("," in body or ".." in body):
                w.brace = True
        w.text += ch
        i += 1

    if quote:
        return None
    return words


def _hidden_assignment(command: str) -> bool:
    """(a) An assignment the text does not spell as `NAME=value`."""
    for seg in _split_compound_command(command) or [command]:
        words = _lex_shell_words(seg)
        if words is None:
            # Unlexable (unterminated quote or `${`): fail closed only where an
            # assignment could hide — elsewhere bash itself would not run it.
            if "printf" in seg or "${" in seg:
                return True
            continue
        for idx, w in enumerate(words):
            if any(
                e.startswith("{") and _ASSIGN_IN_EXPANSION_RE.search(e)
                for e in w.expansions
            ):
                return True
            # Quoting does not stop `"printf"` / `\printf` running the builtin.
            if w.text != "printf":
                continue
            for opt in words[idx + 1:]:
                if opt.text == "--" or not opt.text.startswith("-"):
                    break
                if opt.text.startswith("-v"):
                    return True
    return False


def _is_plain_param(expansion: str) -> bool:
    m = _PLAIN_PARAM_RE.fullmatch(expansion)
    if m is None or m.group(1) == "_":
        return False
    # `{NAME` / `NAME}` alone are not plain references.
    return expansion.startswith("{") == expansion.endswith("}")


def _git_push_target_hidden(args: list[_ShellWord]) -> bool:
    """(d) What `git push` really targets, read off the quote-removed words."""
    positional = 0
    for w in args:
        t = w.text
        if w.glob:
            return True
        if t in ("--all", "--mirror"):
            return True
        if t.startswith("-"):
            continue
        positional += 1
        if positional == 1:
            continue  # the remote
        if t.startswith("+"):
            return True
        # git resolves `heads/main` and `refs/heads/main` to the same ref.
        dest = t.rsplit(":", 1)[-1].removeprefix("refs/").removeprefix("heads/")
        if dest in _MAIN_BRANCHES:
            return True
    return False


def _is_guarded_git_flag(t: str) -> bool:
    """A flag some raw-text git guard refuses when it is spelled literally."""
    if not t.startswith("-"):
        return False
    return bool(
        _FORCE_FLAG_RE.match(t)
        or _GIT_DENIED_GLOBAL_FLAG_RE.search(t)
        or t in _GIT_BRANCH_MUTANT_TOKENS
        or t in _GIT_READONLY_DENIED_TOKENS
        or t.startswith(_GIT_READONLY_DENIED_PREFIXES[:-1])
    )


def _git_words_hide_value(words: list[_ShellWord]) -> bool:
    """(b)(c)(d) for every unquoted `git` word in one segment."""
    for idx, w in enumerate(words):
        if w.text != "git" or w.quoted or w.expansions:
            continue
        args = words[idx + 1:]
        sub_word: _ShellWord | None = None
        skip = False
        for a in args:
            if skip:
                skip = False
                continue
            if a.text in ("-c", "-C"):
                skip = True
                continue
            if a.text.startswith("-") and not a.expansions:
                continue
            sub_word = a
            break
        # Read-only only when the subcommand is git's FIRST argument: a global
        # option before it (`--git-dir X`, `-c k=v`) has an arity this finder
        # does not model, so the word it lands on proves nothing. An expansion
        # in the subcommand word itself is refused by (c): it is never a read.
        read_only = (
            sub_word is not None
            and sub_word is args[0]
            and sub_word.text in _GIT_READ_SUBCOMMANDS
        )
        past_pathspec = False
        for a in args:
            # A quoted or escaped word whose VALUE is a guarded flag (`-"D"`,
            # `--"output"=…`): the raw-text guards cannot see it.
            if a.quoted and _is_guarded_git_flag(a.text):
                return True
            # Brace expansion, or a glob that can expand to a `-`-led filename,
            # produces arguments the text does not show.
            if a.brace or (a.lead_glob and not past_pathspec):
                return True
            if a.text == "--" and not a.quoted:
                past_pathspec = True
            for e in a.expansions:
                if e == "$":
                    # `$$` is the shell's PID: digits the pilot does not choose,
                    # so it can carry no flag, branch name or glob. Parity: the
                    # `git stash push -u -m "<tag>-$$"` uniqueness idiom (3 pilots).
                    continue
                if not _is_plain_param(e) or not read_only:
                    return True
        if sub_word is not None and sub_word.text == "push":
            push_args = args[args.index(sub_word) + 1:]
            if _git_push_target_hidden(push_args):
                return True
    return False


def git_argument_value_hidden(command: str) -> bool:
    """True when a git argument's value cannot be read off *command*'s text.

    See the block comment above for the four clauses. Fails closed on input
    the lexer cannot follow (unterminated quote or `${`).
    """
    if _hidden_assignment(command):
        return True
    for seg in _split_compound_command(command) or [command]:
        words = _lex_shell_words(seg)
        if words is None:
            if "git" in seg:
                return True
            continue  # later segments are still judged
        if _git_words_hide_value(words):
            return True
    return False


def _glob_may_spell_output(w: _ShellWord) -> bool:
    """An unquoted glob whose literal head is still compatible with `--output`.

    Bash expands it to a matching filename before git reads it. The head is
    cut at the first glob character, quoted or not: a shorter head only
    refuses more.
    """
    if not w.glob:
        return False
    # A head longer than `--output` is either `--output=…`, already caught as
    # a literal, or a word that cannot become the option.
    head = w.text[:min(i for i, c in enumerate(w.text) if c in _GLOB_CHARS)]
    return "--output".startswith(head)


def git_option_writes_a_file(command: str) -> bool:
    """True when a git invocation in *command* may carry `--output`.

    `git log`, `git show` and `git diff` write their output to the named file
    (`--output=F` or `--output F`; git accepts no abbreviation). Judged on
    quote-removed words, plus any unquoted glob that bash could expand into
    that option, up to an unquoted `--`. Consulted by `is_safe_bash_command` and by
    `permissions._bash_allow_is_chain_safe`, where `bash-git-readonly` is a
    prefix match. An unlexable segment is left to `git_argument_value_hidden`,
    which already refuses it on both paths.
    """
    for seg in _split_compound_command(command) or [command]:
        words = _lex_shell_words(seg)
        if words is None:
            continue
        for idx, w in enumerate(words):
            if w.text != "git":
                continue
            for a in words[idx + 1:]:
                # After `--` git reads paths, not options.
                if a.text == "--" and not a.quoted:
                    break
                if a.text == "--output" or a.text.startswith("--output="):
                    return True
                if _glob_may_spell_output(a):
                    return True
    return False


# ── cargo `--config` is not a safe build ─────────────────────────────────────
#
# `--config` changes cargo's configuration for one invocation, including the
# environment of every process cargo starts. The closed `NAME=value` prefix list
# of cpp#242 governs what a pilot may set before `cargo`; `--config` would set
# the same things from inside the argument list, where the subcommand-only
# guards (`_CARGO_RE`, `bash-cargo`) never look. Cargo accepts no abbreviation
# of the flag, so the literal spelling is the whole surface — once quotes are
# removed, which is why this reads `_lex_shell_words` output, not raw text.
#
# Like `git_argument_value_hidden`, this is ONE predicate consulted by tier1 and
# by `permissions._bash_allow_is_chain_safe` as a veto on a policy allow, and it
# only ever REFUSES. A `cargo` word (basename, after quote removal) makes the
# command unsafe when any later word in its segment:
#
#   (a) is `--config` or `--config=…` — before or after the subcommand, and
#       after `--` too (an over-refusal accepted to keep the rule case-free);
#   (b) could become `--config` once bash evaluates it: a word that starts with
#       an expansion, a `-`-led word whose option name (before `=`) carries an
#       expansion or glob, a leading glob, or a brace expansion.
#
# A segment the lexer cannot follow is unsafe when it mentions `cargo`.

_CARGO_CONFIG_FLAG = "--config"


def _cargo_word_may_be_config(w: _ShellWord) -> bool:
    t = w.text
    if t == _CARGO_CONFIG_FLAG or t.startswith(_CARGO_CONFIG_FLAG + "="):
        return True
    if w.brace or w.lead_glob:
        return True
    if w.expansions and t.startswith("$"):
        return True
    if t.startswith("-"):
        name = t.split("=", 1)[0]
        if "$" in name and w.expansions:
            return True
        if w.glob and any(c in name for c in _GLOB_CHARS):
            return True
    return False


def cargo_carries_config(command: str) -> bool:
    """True when a `cargo` invocation in *command* carries, or may carry, `--config`."""
    # bash drops a backslash-newline before splitting words: `--con\<NL>fig`
    # is `--config`.
    command = command.replace("\\\n", "")
    for seg in _split_compound_command(command) or [command]:
        words = _lex_shell_words(seg)
        if words is None:
            if "cargo" in seg:
                return True
            continue
        for idx, w in enumerate(words):
            if w.text.rsplit("/", 1)[-1] != "cargo":
                continue
            if any(_cargo_word_may_be_config(a) for a in words[idx + 1:]):
                return True
    return False


# ── cargo's build directory is a write destination (cpp#248) ─────────────────
#
# `--target-dir V`, `--target-dir=V` and `CARGO_TARGET_DIR=V` name the directory
# cargo writes its whole build into. `cargo_target_dir_values` collects every
# such value, quote-removed; containment is judged by
# `permissions._cargo_target_dir_escapes`, which has the worktree root. tier1
# has no worktree root, so `is_safe_build_command` admits no cargo that carries
# one and leaves the decision to the policy path.
#
# `CARGO_TARGET_DIR=` is read on any word of the command (prefix, `env`,
# `export`); `--target-dir` only after a `cargo` word, and after `--` too (an
# over-refusal, as for `--config`). A flag that only an expansion would spell is
# already `cargo_carries_config`'s.

_CARGO_TARGET_DIR_FLAG = "--target-dir"
_CARGO_TARGET_DIR_ENV = "CARGO_TARGET_DIR="


def cargo_target_dir_values(command: str) -> list[_ShellWord] | None:
    """Every cargo build-directory value in *command*; ``None`` if a segment
    that mentions one cannot be lexed. Each value keeps the word's expansion,
    glob and brace flags; its ``text`` is the value alone."""
    command = command.replace("\\\n", "")
    values: list[_ShellWord] = []

    def value_of(w: _ShellWord, prefix: str) -> _ShellWord:
        v = _ShellWord()
        v.text = w.text[len(prefix):]
        v.expansions, v.glob, v.brace, v.quoted = w.expansions, w.glob, w.brace, w.quoted
        return v

    for seg in _split_compound_command(command) or [command]:
        words = _lex_shell_words(seg)
        if words is None:
            if "cargo" in seg or _CARGO_TARGET_DIR_ENV in seg:
                return None
            continue
        after_cargo = False
        for idx, w in enumerate(words):
            if w.text.startswith(_CARGO_TARGET_DIR_ENV):
                values.append(value_of(w, _CARGO_TARGET_DIR_ENV))
            if w.text.rsplit("/", 1)[-1] == "cargo":
                after_cargo = True
                continue
            if not after_cargo:
                continue
            if w.text == _CARGO_TARGET_DIR_FLAG:
                if idx + 1 < len(words):
                    values.append(value_of(words[idx + 1], ""))
            elif w.text.startswith(_CARGO_TARGET_DIR_FLAG + "="):
                values.append(value_of(w, _CARGO_TARGET_DIR_FLAG + "="))
    return values


def cargo_target_dir_value_is_literal(v: _ShellWord) -> bool:
    """A value bash leaves as written: no expansion, glob, brace or `~`, not
    empty, and no `..` component."""
    t = v.text
    if not t or v.expansions or v.glob or v.brace or "~" in t:
        return False
    return ".." not in t.split("/")


# ── A `.cargo` directory is cargo configuration ──────────────────────────────
#
# Cargo reads `.cargo/config.toml` from its working directory and every
# ancestor, scratch roots outside the worktree included, so a `.cargo/`
# directory is cargo configuration wherever it sits. Write/Edit are closed by
# path (`is_cargo_config_path`); a Bash write can target the directory without
# naming the file (a directory operand, creating the directory, a git
# subcommand that writes a path, a flag value), so Bash is judged on the
# directory.
#
# `bash_names_cargo_dir` refuses any command one of whose words may name a
# `.cargo` path component — split on `/` and `=`, after quote removal, with a
# brace group read as "anything" and a glob following the shell's no-dotfile
# rule. An expansion is read at its literal spelling: every write destination
# carrying one is already vetoed by `permissions._destination_veto_reason`, and
# every git subcommand that writes refuses one (`git_argument_value_hidden`);
# reading `$f` as "anything" refused 46 real loop and status commands. It only
# ever REFUSES, and it is consulted where a write can be admitted: tier1's git
# admission and the policy chain-safe veto. Reads elsewhere in tier1
# (`cat .cargo/config.toml`) are untouched.

_CARGO_DIR = ".cargo"
_BRACE_GROUP_RE = re.compile(r"\{[^}]*\}")


def _word_may_name_cargo_dir(w: _ShellWord) -> bool:
    t = _BRACE_GROUP_RE.sub("*", w.text) if w.brace else w.text
    for comp in re.split(r"[/=]", t):
        if comp == _CARGO_DIR:
            return True
        # Only an unquoted glob or brace expands, and a glob never reaches a
        # dotfile unless it spells the leading dot.
        if not (w.glob or w.brace) or not fnmatch.fnmatchcase(_CARGO_DIR, comp):
            continue
        if comp.startswith(".") or w.brace:
            return True
    return False


def bash_names_cargo_dir(command: str) -> bool:
    """True when a word of *command* may name a `.cargo` path component."""
    command = command.replace("\\\n", "")
    for seg in _split_compound_command(command) or [command]:
        words = _lex_shell_words(seg)
        if words is None:
            if _CARGO_DIR in seg:
                return True
            continue
        if any(_word_may_name_cargo_dir(w) for w in words):
            return True
    return False


# ── A git read is a read (`bash-git-readonly`) ───────────────────────────────
#
# `bash-git-readonly` admits ten subcommands as reads. A read writes nothing,
# runs no program, and touches neither local refs, config nor worktrees. Two
# predicates hold that, both on quote-removed words (`_lex_shell_words`):
#
#   * `git_option_names_a_program` — an option whose value git runs as a
#     program. Consulted by tier1 and as a policy veto, for every git
#     invocation: a guard that only lives on the policy path is never reached
#     when tier1 admits first.
#   * `git_read_overreaches` — the closed list of forms each of the ten
#     subcommands is admitted in. Consulted by tier1 on every segment of the
#     command (`is_safe_bash_command`, ahead of the paths that judge a git
#     segment), and on a policy allow, keyed on the segment's subcommand
#     rather than on the rule id, so no earlier rule can claim the segment
#     around it.
#
# `--output` is `git_option_writes_a_file`'s, on both paths; it is not repeated
# here.

# git runs the value of these options as the remote-side program, and accepts
# any unambiguous abbreviation of them.
_GIT_PROGRAM_OPTIONS = ("--upload-pack", "--receive-pack", "--exec")
# Subcommands that take such options. Some of their options take a separate
# value that may itself be `--`, so their reading does not stop there.
_GIT_TRANSPORT_SUBCOMMANDS = frozenset({
    "fetch", "pull", "push", "ls-remote", "fetch-pack", "send-pack", "clone",
    "archive",
})


def _glob_head(w: _ShellWord) -> str | None:
    """The literal head of an unquoted glob word, cut at its first glob char.

    Bash expands the word before git reads it, so only the head is known. A
    shorter head only refuses more.
    """
    if not w.glob:
        return None
    return w.text[:min(i for i, c in enumerate(w.text) if c in _GLOB_CHARS)]


def _names_a_program(w: _ShellWord) -> bool:
    if w.text.startswith("--"):
        name = w.text.split("=", 1)[0]
        if len(name) > 2 and any(o.startswith(name) for o in _GIT_PROGRAM_OPTIONS):
            return True
    head = _glob_head(w)
    return head is not None and any(o.startswith(head) for o in _GIT_PROGRAM_OPTIONS)


def git_option_names_a_program(command: str) -> bool:
    """True when a git invocation in *command* may carry an option whose value
    git runs as a program (`_GIT_PROGRAM_OPTIONS`, abbreviated or not, or an
    unquoted glob bash could expand into one). Read up to an unquoted `--`,
    except for a transport subcommand, or when a global option precedes the
    subcommand, where the whole invocation is read.

    Consulted by `is_safe_bash_command` and by
    `permissions._bash_allow_is_chain_safe`. An unlexable segment is left to
    `git_argument_value_hidden`, which already refuses it on both paths.
    """
    for seg in _split_compound_command(command) or [command]:
        words = _lex_shell_words(seg)
        if words is None:
            continue
        for idx, w in enumerate(words):
            if w.text != "git":
                continue
            args = words[idx + 1:]
            stops = bool(args) and not args[0].text.startswith("-") and (
                args[0].text not in _GIT_TRANSPORT_SUBCOMMANDS
            )
            for a in args:
                # After `--` git reads paths, not options.
                if stops and a.text == "--" and not a.quoted:
                    break
                if _names_a_program(a):
                    return True
    return False


# `log`, `diff` and `show` have no mode but reading. Of their many display
# options, these two leave it: an external diff program, a diff of files
# outside the repository. git takes neither abbreviated. `status`, `rev-parse`
# and `merge-base` are reads with no such option, so they have no entry below.
_GIT_NOT_A_READ_FLAGS = ("--ext-diff", "--no-index")

# `branch` lists only when given no name or when in list mode, where a name is a
# pattern. Every other option changes a ref, its config, or opens an editor.
_GIT_BRANCH_LIST_FLAGS = frozenset({
    "--list", "-l", "--contains", "--no-contains", "--merged", "--no-merged",
    "--points-at",
})
_GIT_BRANCH_DISPLAY_FLAGS = frozenset({
    "--show-current", "-a", "--all", "-r", "--remotes", "-v", "-vv",
    "--verbose", "--format", "--sort", "--color", "--no-color", "--column",
    "--no-column", "-i", "--ignore-case", "--abbrev", "--no-abbrev",
    "--omit-empty",
})
_GIT_BRANCH_LIST_EQ = ("--contains=", "--no-contains=", "--merged=", "--no-merged=", "--points-at=")
_GIT_BRANCH_DISPLAY_EQ = ("--format=", "--sort=", "--color=", "--column=", "--abbrev=")
# Their value is the next word, which may itself start with `-`.
_GIT_BRANCH_VALUE_FLAGS = frozenset({"--points-at", "--format", "--sort"})

_GIT_WORKTREE_LIST_FLAGS = frozenset({"--porcelain", "-v", "--verbose", "-z"})

# `fetch` updates remote-tracking refs: that is its read in this loop. These
# options keep it there.
_GIT_FETCH_FLAGS = frozenset({
    "--prune", "-p", "--all", "--tags", "-t", "--no-tags", "-n", "--quiet",
    "-q", "--verbose", "-v", "--progress", "--no-progress", "--dry-run",
})

_GIT_LS_REMOTE_FLAGS = frozenset({
    "--heads", "-h", "--branches", "-b", "--tags", "-t", "--refs", "--quiet", "-q",
    "--exit-code", "--get-url", "--symref", "--help",
})


def _read_mode_overreaches(args: list[_ShellWord]) -> bool:
    for a in args:
        if a.text == "--" and not a.quoted:
            return False
        if a.text in _GIT_NOT_A_READ_FLAGS:
            return True
        head = _glob_head(a)
        if head is not None and any(f.startswith(head) for f in _GIT_NOT_A_READ_FLAGS):
            return True
    return False


def _diff_overreaches(args: list[_ShellWord]) -> bool:
    """`_read_mode_overreaches`, plus a path outside the repository: given two
    paths of which one is outside, git diffs them with no index, `--` or not."""
    if _read_mode_overreaches(args):
        return True
    return any(
        a.text.startswith(("/", "~")) or ".." in a.text.split("/") for a in args
    )


def _branch_overreaches(args: list[_ShellWord]) -> bool:
    listing = named = skip = False
    for a in args:
        if skip:
            skip = False
            continue
        t = a.text
        if t in _GIT_BRANCH_LIST_FLAGS or t.startswith(_GIT_BRANCH_LIST_EQ):
            listing = True
        elif not (t in _GIT_BRANCH_DISPLAY_FLAGS or t.startswith(_GIT_BRANCH_DISPLAY_EQ)):
            if t.startswith("-"):
                return True
            named = True
        skip = t in _GIT_BRANCH_VALUE_FLAGS
    return named and not listing


def _worktree_overreaches(args: list[_ShellWord]) -> bool:
    if not args or args[0].text != "list":
        return True
    return any(a.text not in _GIT_WORKTREE_LIST_FLAGS for a in args[1:])


def _fetch_overreaches(args: list[_ShellWord]) -> bool:
    repository = True
    for a in args:
        t = a.text
        if t.startswith("-"):
            if t not in _GIT_FETCH_FLAGS:
                return True
            continue
        # `<transport>::<address>` hands the address to a remote helper.
        if a.glob or "::" in t:
            return True
        # A refspec with a destination or a `+` writes or forces a ref.
        if not repository and (t.startswith("+") or ":" in t):
            return True
        repository = False
    return False


def _ls_remote_overreaches(args: list[_ShellWord]) -> bool:
    repository = True
    skip = False
    for a in args:
        if skip:
            skip = False
            continue
        t = a.text
        if t.startswith("-"):
            skip = t == "--sort"
            if not (skip or t in _GIT_LS_REMOTE_FLAGS or t.startswith("--sort=")):
                return True
            continue
        if repository and "::" in t:
            return True
        repository = False
    return False


_GIT_READ_FORMS = {
    "log": _read_mode_overreaches,
    "diff": _diff_overreaches,
    "show": _read_mode_overreaches,
    "branch": _branch_overreaches,
    "worktree": _worktree_overreaches,
    "fetch": _fetch_overreaches,
    "ls-remote": _ls_remote_overreaches,
}


def git_read_overreaches(segment: str) -> bool:
    """True when *segment* is one of `bash-git-readonly`'s subcommands in a
    form that is not a read (`_GIT_READ_FORMS`).

    Judged on the arguments git receives: redirects are blanked first and stay
    judged by the segment's own guards. A segment that is not such a git
    invocation, or that the lexer cannot follow, is left to the other guards
    (`git_argument_value_hidden` refuses an unlexable git segment).
    """
    unredirected = _REDIRECT_RE.sub(" ", _mask_quoted_redirect_chars(segment))
    words = _lex_shell_words(unredirected)
    if not words or len(words) < 2 or words[0].text != "git":
        return False
    # A quoted or escaped subcommand is not the word the rule's pattern read.
    if words[1].quoted:
        return True
    check = _GIT_READ_FORMS.get(words[1].text)
    return check is not None and check(words[2:])


def is_safe_git_command(sub: str) -> bool:
    match = _GIT_CMD_RE.match(sub)
    if not match:
        return False

    git_sub = match.group(1)
    if git_sub not in SAFE_GIT_SUBCOMMANDS:
        return False
    # Several admitted git subcommands write the paths they name. See
    # `bash_names_cargo_dir`.
    if bash_names_cargo_dir(sub):
        return False

    if _FORCE_FLAG_RE.search(sub):
        return False
    if _GIT_DENIED_GLOBAL_FLAG_RE.search(sub):
        return False
    if git_sub == "push" and _MAIN_MASTER_RE.search(sub):
        return False
    if git_sub == "branch":
        # cpp#103 minor resserrement: extend mutant-flag deny beyond `-D` to
        # cover `-d`/`-m`/`-M`/`--delete`/`--move`. `--force`/`-f` already
        # caught by `_FORCE_FLAG_RE`. Token-based check avoids the
        # `-\w*[dDmM]` false-positive on `--diff-filter=D` and similar.
        tokens = sub.split()
        for tok in tokens:
            if tok in _GIT_BRANCH_MUTANT_TOKENS:
                return False

    return True


# ── Read-only git compound predicate (cpp#103, Exec-si-contenu widen) ────────
#
# The compound-engineering `ce-work` skill (SKILL.md §Setup Environment lines
# 122-129) prescribes a branch-check compound the pilot LLM reformulates as
# something like:
#
#   git branch --show-current && echo "---" && \
#     git symbolic-ref refs/remotes/origin/HEAD 2>/dev/null | \
#     sed 's@^refs/remotes/origin/@@' && \
#     echo "---" && git status --short | head -30
#
# The pilot Turn-5 policy:deny [bash-git-readonly] baseline (session
# `7d4f2321-5e11-4c74-807f-fa1dabb9458a`, 2026-08-06) shows this pattern kills
# every contained dispatch — legitimate ce-work behavior, `contains_unquoted_
# metacharacter` fires on `&&` / `|` / `2>/dev/null` before any per-sub
# classification.
#
# Under `MIKA_PILOT_CONTAINED=1` this compound is bounded — fs writes land in
# bwrap tmpfs / worktree, net through egress allowlist, kernel unshares
# isolate the process. We match the compound-shape BEFORE the metachar guard
# fires (same slot as `is_ce_work_preamble_when_contained`), gated on the
# attestation. Fail-CLOSED on unknown shapes — every sub-command must match
# one of the whitelisted forms below.
#
# Scope: read-only git primitives + benign pipe tools (echo literal, sed pure
# substitution, head/tail/wc, cat, mktemp). Coherence-refined shapes closed
# the exec-per-flag leaks: git flag deny (see `_GIT_DENIED_GLOBAL_FLAG_RE`),
# sed pure `s///[gp]` only (deny `e`/`w`/`W`/`r`), echo no `$(...)`/backtick,
# mktemp no `--tmpdir=<path>`.
#
# Precondition (verified 2026-08-06 pre-merge):
#   (a) `MIKA_PILOT_CONTAINED=1` inforgeable — sole setter is
#       `mika/skills/bundled/_shared/dispatch-lib.sh:287 --setenv` inside the
#       Phase 2b bwrap invocation, AFTER `--clearenv`. Sole reader is
#       `_is_pilot_contained()` above. No mika/cpp code sets it elsewhere.
#   (b) Structural bwrap coupling — `MIKA_PILOT_SANDBOX=0` bypass returns
#       from `_run_pilot_sandboxed` direct-exec (no bwrap → no --setenv →
#       attestation absent → this predicate fails closed → strict deny).
#       No mika code sets `MIKA_PILOT_SANDBOX=0` — bypass requires explicit
#       operator env intervention.

# Strict read-only subset of SAFE_GIT_SUBCOMMANDS. Excludes any subcommand
# with ref/index/working-tree mutation semantics (commit/push/checkout/
# worktree/add/stash/tag/merge/rebase/cherry-pick/fetch/pull/remote/branch-mut).
# `branch` is allowed in this set for read-mode (`--show-current`, `--list`,
# etc.) — the compound predicate additionally denies `branch -d/-D/-m/-M/-f`
# via `_BRANCH_D_RE` + a `-m/-M` guard applied below.
SAFE_GIT_READONLY_SUBCOMMANDS: frozenset[str] = frozenset({
    "status", "log", "diff", "show", "branch", "rev-parse",
    "symbolic-ref", "ls-files", "describe", "shortlog", "blame",
    "merge-base",
})

_GIT_BRANCH_MUTANT_FLAG_RE = re.compile(r"-\w*[dDmM]\b")

# Sed: allow ONLY pure substitution `s<SEP>PATTERN<SEP>REPLACE<SEP>[gp]*`.
# Deny `e` flag (exec via replacement), `w`/`W` (write to file), `r` (read
# arbitrary file), any command other than `s` (`d`/`y`/`q`/`n`/`a`/`i`/`c`/
# `!`), `-e` (multi-script), `-f` (script file), `-i` (in-place).
# SEP is one of `/@#|:` — the common alternatives; separator uniqueness
# inside PATTERN/REPLACE is guaranteed by `[^SEP\\]*` character class per SEP.
_SAFE_SED_SUB_RES = [
    re.compile(r"^\s*sed\s+'s/(?:[^/\\]|\\.)*/(?:[^/\\]|\\.)*/[gp]*'\s*(?:\S+\s*)*$"),
    re.compile(r"^\s*sed\s+'s@(?:[^@\\]|\\.)*@(?:[^@\\]|\\.)*@[gp]*'\s*(?:\S+\s*)*$"),
    re.compile(r"^\s*sed\s+'s#(?:[^#\\]|\\.)*#(?:[^#\\]|\\.)*#[gp]*'\s*(?:\S+\s*)*$"),
    re.compile(r"^\s*sed\s+'s\|(?:[^|\\]|\\.)*\|(?:[^|\\]|\\.)*\|[gp]*'\s*(?:\S+\s*)*$"),
    re.compile(r"^\s*sed\s+'s:(?:[^:\\]|\\.)*:(?:[^:\\]|\\.)*:[gp]*'\s*(?:\S+\s*)*$"),
]

# Echo literal: quoted string containing NO `$` (blocks `$(...)` and `$var`),
# NO backtick (blocks `` `cmd` `` substitution), NO unescaped inner `"`.
_SAFE_ECHO_QUOTED_RE = re.compile(r'^\s*echo\s+"(?:[^"$`\\]|\\.)*"\s*$')
# Unquoted echo of pure literal (very narrow charset)
_SAFE_ECHO_LITERAL_RE = re.compile(r"^\s*echo\s+[A-Za-z0-9_.,:/=+-]+\s*$")

# Bounded pipe tools: head/tail with numeric arg only, wc with flag-only,
# cat with single filename arg, mktemp with only -d (no --tmpdir=<path>).
# File args restricted to same charset as cat — prevents `head -30 >stolen`
# where `>stolen` was accepted as a file arg by loose `\S+` (coherence
# refute 2026-08-06 mineur).
_SAFE_HEAD_TAIL_RE = re.compile(
    r"^\s*(?:head|tail)(?:\s+-[cn]\s*\d+|\s+-\d+)?(?:\s+[A-Za-z0-9_./-]+)?\s*$"
)
_SAFE_WC_RE = re.compile(r"^\s*wc(?:\s+-[lcwLm]+)?(?:\s+[A-Za-z0-9_./-]+)?\s*$")
_SAFE_CAT_RE = re.compile(r"^\s*cat\s+[A-Za-z0-9_./-]+\s*$")
_SAFE_MKTEMP_RE = re.compile(r"^\s*mktemp(?:\s+-d)?\s*$")


def _is_safe_sed_pure_substitution(sub: str) -> bool:
    """True iff sub is `sed 's<SEP>PATTERN<SEP>REPLACE<SEP>[gp]*' [FILE]`.

    Deny-list intentionally strict: no `e` flag (exec), no `w`/`W`/`r`
    (file I/O), no non-`s` command, no `-e`/`-f`/`-i` flags. Any deviation
    from the exact substitution shape → False.
    """
    return any(rgx.match(sub) for rgx in _SAFE_SED_SUB_RES)


# ── cpp#190/#189: `sed -n <range>p` print-only, general (non-contained) ──────
#
# `_is_safe_sed_pure_substitution` above (the `s///` form) is wired ONLY into
# `is_git_readonly_compound_when_contained` — a containment-attested (
# `MIKA_PILOT_CONTAINED=1`) predicate, not reachable by the ordinary dev-groom
# pilot. cpp#189/#190 are a DIFFERENT sed shape (`-n '<addr-range>p'`, print
# a line range, no substitution at all) failing in the GENERAL (uncontained)
# chain path: `sed`/`awk` are deliberately absent from `SAFE_SHELL_COMMANDS`
# entirely (cpp#27 — both are general-purpose interpreters whose sub-features
# can't be exhaustively guarded), so every sed shape used to route straight to
# relay, and a `&&`/`|` chain containing one (`echo … && sed -n … && grep …`,
# cpp#190; `sed -n … | cat -n`, cpp#189) failed per-segment chain-safety on
# that ONE segment — logged under whatever unrelated rule_id `policy.evaluate`
# happened to first-match on the whole string (`[bash-grep]`, `\sgrep\s`
# matching a LATER segment; see `_is_sanctioned_readonly_for_loop`'s docstring
# above for the same misattribution class).
#
# This predicate does NOT reopen cpp#27: it is not added to
# `SAFE_SHELL_COMMANDS` (so `is_safe_shell_command("sed …")` — and every
# cpp#27 regression test — is untouched), and it is a NARROW, closed-world,
# self-contained shape, exactly the `_is_safe_sed_pure_substitution` pattern:
#   * `-n` is REQUIRED and is the ONLY flag before the script (no `-i`
#     in-place, no `-e`/`-f` multi-script/script-file).
#   * The single-quoted script must be EXACTLY one address or address RANGE
#     (`NUMBER`, `$` last-line, or `/regex/`) followed by the bare `p`
#     (print) command and nothing else — the closing `'` is anchored
#     immediately after `p`, so no other sed command letter (`w`/`W` write,
#     `e`/`r`/`R` exec/read, `d`/`s`/`y`/`q`/`n`/`a`/`i`/`c`/`!`) or trailing
#     flag can ride inside the script.
#   * `sed 'ADDRp' file` WITHOUT `-n` is deliberately NOT admitted — it
#     prints the addressed line TWICE (the explicit `p` plus sed's default
#     auto-print), a different shape than the evidence, and read-only-but-
#     unenumerated routes to relay (over-block is the safe direction, cpp#34
#     discipline: widen only on evidence).
#   * File operands share `_SAFE_CAT_RE`'s charset (no shell metacharacters,
#     no redirect char) — consistent with every other bounded pipe tool here.
_SED_ADDR = r"(?:\d+|\$|/(?:[^/\\]|\\.)*/)"
_SAFE_SED_PRINT_RE = re.compile(
    rf"^\s*sed\s+-n\s+'{_SED_ADDR}(?:,{_SED_ADDR})?p'\s*(?:\s+[A-Za-z0-9_./-]+)*\s*$"
)


def _is_safe_sed_print_only(sub: str) -> bool:
    """True iff sub is `sed -n '<addr>[,<addr>]p' [FILE...]` (print-only).

    Closed-world: `-n` mandatory and sole flag, script is exactly one
    address/range + bare `p`, no other sed command letter can appear (the
    closing quote is anchored right after `p`). See the module comment
    above (cpp#189/#190) for the full rationale and what stays denied.
    """
    return bool(_SAFE_SED_PRINT_RE.match(sub))


# ── cpp#324: `awk` read-only (range reads, column sums) ───────────────────────
#
# Evidence (parking ticket mika#2983, comments 28, 56, 57): 147 refusals
# `[policy:deny] Bash: awk` in 117 pilot sessions between 2026-09-17 and
# 2026-11-05, none terminal. The two recurring shapes only READ:
#   * a line or field range: `awk 'NR>=10 && NR<=40' f`,
#     `awk -F: '$1>=10 && $1<=40' f`, often piped into `head`/`tail`/`grep`;
#   * the added-lines count prescribed to pilots:
#     `git diff --numstat … | awk '{a+=$1} END{print a}'`.
#
# This predicate does NOT reopen cpp#27: `awk` stays out of
# `SAFE_SHELL_COMMANDS`, so `is_safe_shell_command("awk …")` and every cpp#27
# regression test are untouched. Like `_is_safe_sed_print_only`, it is a
# narrow, closed-world shape, checked per segment by `_is_safe_sub_command`
# (the other segments of a pipeline still need their own tier1 predicate, so
# `awk … | tee x` or `awk … > x` stay refused).
#
# Shell side (`_SAFE_AWK_READ_RE`):
#   * options: only `-F <sep>` and `-v NAME=VALUE`, with literal values (a
#     closed charset, or a single-quoted literal). `-f` (program file), `-e`,
#     `-i`/`-l` (gawk include / extension load), `--…` long options and any
#     other flag are refused;
#   * the program is ONE single-quoted word, on one line (no double quote, so
#     no shell expansion inside it; no newline, so no second command);
#   * file operands share the sed charset but may not start with `-` (an
#     operand-looking option) and may not contain `=` (an awk assignment).
# Program side (`_awk_program_is_read_only`), lexical and fail-closed: any
# doubt refuses. Refused anywhere in the program text:
#   * `system`, `getline` (every form, not only `"cmd" | getline`), `fflush`,
#     `ENVIRON` (the pilot environment carries tokens), `@` (gawk `@include`,
#     `@load`, indirect calls);
#   * any `|` other than the logical `||` (covers `print | "cmd"`,
#     `"cmd" | getline`, the gawk coprocess `|&`);
#   * any `>` AFTER the first `print`/`printf` keyword: `print > f` and
#     `print >> f` write a file, and telling a comparison from a redirection
#     inside a print statement needs a real awk parser. A comparison placed
#     before the first print (`NR>=10 {print}`, `$1>5`) is admitted.
_AWK_OPT_VALUE = r"(?:[A-Za-z0-9:,._/=+-]+|'[^'\n\r]+')"
_SAFE_AWK_READ_RE = re.compile(
    r"^\s*awk"
    rf"(?:\s+(?:-F\s*{_AWK_OPT_VALUE}"
    r"|-v\s*[A-Za-z_][A-Za-z0-9_]*=(?:[A-Za-z0-9:,._/+-]*|'[^'\n\r]*')))*"
    r"\s+'(?P<prog>[^'\n\r]*)'"
    r"(?:\s+[A-Za-z0-9_./][A-Za-z0-9_./-]*)*\s*$"
)
_AWK_FORBIDDEN_TOKENS = ("system", "getline", "fflush", "ENVIRON", "@")


def _awk_program_is_read_only(prog: str) -> bool:
    """True iff the awk program text can neither write nor run anything.

    Lexical, fail-closed (see the cpp#324 comment above): a forbidden token
    anywhere, a `|` that is not part of `||`, or a `>` after the first
    `print`/`printf` refuses.
    """
    if any(tok in prog for tok in _AWK_FORBIDDEN_TOKENS):
        return False
    if "|" in prog.replace("||", ""):
        return False
    first_print = prog.find("print")
    return not (first_print != -1 and ">" in prog[first_print:])


def _is_safe_awk_read_only(sub: str) -> bool:
    """True iff sub is `awk [-F SEP] [-v N=V]… '<read-only program>' [FILE…]`.

    Closed-world shape (`_SAFE_AWK_READ_RE`) plus a fail-closed lexical check
    of the program (`_awk_program_is_read_only`). See cpp#324 above.
    """
    m = _SAFE_AWK_READ_RE.match(sub)
    return m is not None and _awk_program_is_read_only(m.group("prog"))


def _is_safe_echo_literal(sub: str) -> bool:
    """True iff sub is `echo "quoted-literal-no-metachars"` or bare literal."""
    return bool(_SAFE_ECHO_QUOTED_RE.match(sub) or _SAFE_ECHO_LITERAL_RE.match(sub))


def _is_safe_pipe_tool(sub: str) -> bool:
    """True iff sub is head/tail/wc/cat/mktemp in a bounded read-only shape."""
    return bool(
        _SAFE_HEAD_TAIL_RE.match(sub)
        or _SAFE_WC_RE.match(sub)
        or _SAFE_CAT_RE.match(sub)
        or _SAFE_MKTEMP_RE.match(sub)
    )


# Token-based flag deny for the readonly compound predicate. Avoids the
# pre-existing `_FORCE_FLAG_RE` false positive that matches `-ref` inside
# the compound word `symbolic-ref` (bug in `-\w*f\b`). Tokenizes on
# whitespace and matches WHOLE tokens against the deny set.
_GIT_READONLY_DENIED_TOKENS = frozenset({
    "--force",
    "-f",
    "-c",           # `git -c KEY=VAL` config injection (pager attack)
    "-C",           # cwd escape
    "-o",           # short output
    "--output",
    "--config-env",
    "--exec-path",
    "--upload-pack",
    "--receive-pack",
})

# Prefix-match deny (for `KEY=VAL` suffixed flags: `--output=/x`, `-c KEY=X`,
# etc.). Checked separately since exact-token match doesn't cover `<flag>=X`.
_GIT_READONLY_DENIED_PREFIXES = (
    "--output=",
    "--config-env=",
    "--exec-path=",
    "--upload-pack=",
    "--receive-pack=",
    "-c",          # will match `-c` bare AND `-cKEY=X` (rare shape)
)

# Branch mutant flags: `-d`, `-D`, `-m`, `-M`, `-f`, `--delete`, `--move`,
# `--force`. Token-based (avoids the `-\w*[dDmM]` false positive on things
# like `-diff-filter=D`).
_GIT_BRANCH_MUTANT_TOKENS = frozenset({
    "-d", "-D", "-m", "-M", "-f",
    "--delete", "--move", "--force",
})


def _is_safe_git_readonly_sub(sub: str) -> bool:
    """True iff sub is a strict read-only git command (compound-safe subset).

    Stricter than `is_safe_git_command`:
      * SAFE_GIT_READONLY_SUBCOMMANDS only (no commit/push/checkout/etc.)
      * Global git-flag deny by TOKEN match (config-injection, cwd escape,
        output write, transport-exec) — avoids `_FORCE_FLAG_RE`'s false
        positive on compound words like `symbolic-ref`.
      * `branch -d/-D/-m/-M/-f/--delete/--move/--force` denied (mutants).
      * No `>`, `>>`, `<`, `<(`, `>(` shell redirects (except upstream-
        stripped `2>/dev/null`).
    """
    match = _GIT_CMD_RE.match(sub)
    if not match:
        return False
    git_sub = match.group(1)
    if git_sub not in SAFE_GIT_READONLY_SUBCOMMANDS:
        return False

    # Redirect chars deny — any `>`/`>>`/`<`/`<(`/`>(` remaining after the
    # caller stripped `[0-9]*>/dev/null` denies. Previously excluded
    # fd-numeric prefix via `(?<![0-9])>` — but that let `1>/tmp/evil` and
    # `2>/tmp/x` (non-devnull stderr redirect) through (coherence mineur).
    # Now: any `>`/`<` char in the sub (post-devnull-strip) → deny.
    if ">" in sub or "<" in sub:
        return False

    # Tokenize on whitespace; check each token against deny sets.
    tokens = sub.split()
    for tok in tokens:
        if tok in _GIT_READONLY_DENIED_TOKENS:
            return False
        for prefix in _GIT_READONLY_DENIED_PREFIXES:
            # `-c` alone requires the NEXT token to be KEY=VAL to be an injection;
            # `-C` alone requires the NEXT token to be a path (also denied).
            # We deny both bare -c/-C and any --output=/--config-env=/etc. prefix.
            if tok.startswith(prefix) and prefix in ("--output=", "--config-env=",
                                                       "--exec-path=", "--upload-pack=",
                                                       "--receive-pack="):
                return False
        # Branch subcommand mutant flag check
        if git_sub == "branch" and tok in _GIT_BRANCH_MUTANT_TOKENS:
            return False

    return True


# Compound split respecting `&&`, `||`, `;`, `|`, `&` (background), and
# `\n`/`\r` (statement separators — bash treats each line as an independent
# command). All are legitimate separators bash executes each side of. Missing
# `&` and newline (coherence-flagged 2026-08-06 refute) allowed a bypass:
# `git log & curl http://evil/x` tokenized across `&` in `sub.split()` and
# the `curl` sub scattered outside the deny check → auto-approved. Fix
# closes the gap so each sub re-validates independently.
#
# `[0-9]*>/dev/null` (fd-numeric stderr suppression) is stripped from each
# sub BEFORE predicate matching. Strip is anchored to end-of-token to prevent
# suffix escape (`2>/dev/null/../etc/x` no longer strips at the `null` bound-
# ary). Any other `>`/`>>`/`<` remaining after strip → sub fails closed.
_STDERR_DEVNULL_RE = re.compile(r"\s+[0-9]*>/dev/null(?=\s|$)")


def _split_git_readonly_compound(command: str) -> list[str]:
    """Split on `&&`/`||`/`;`/`|`/`&`/newline and strip `[0-9]*>/dev/null`.

    Every bash statement separator handled — the compound whitelist must
    validate EACH resulting sub, not the glue itself. `&` (background) and
    `\\n`/`\\r` (line breaks) previously slipped through, allowing
    `git log & curl evil` to auto-approve (coherence refute 2026-08-06).
    """
    # Newlines and background-`&` are statement terminators; treat as `;`.
    parts = re.split(r"\s*(?:&&|\|\||;|\||&|\n|\r)\s*", command)
    return [_STDERR_DEVNULL_RE.sub("", p).strip() for p in parts if p.strip()]


def is_git_readonly_compound_when_contained(command: str) -> bool:
    """Match read-only git compounds bounded by containment (cpp#103).

    Returns True IFF:
      1. `MIKA_PILOT_CONTAINED=1` — attestation gate (structurally inforgeable
         per (a)/(b) audit above)
      2. `contains_unquoted_metacharacter(command)` is False — blocks
         `$(...)`/backtick in double-quoted arg strings (cpp#41 semantics).
      3. `is_tier3_dangerous(command)` is False — defense-in-depth call at
         predicate scope so tier3 patterns (find -exec, sudo, curl, rm -rf,
         `>` redirect, etc.) still fail closed even when a sub matches the
         whitelist. Previous code path returned True BEFORE the standard
         `is_tier3_dangerous` call in `is_safe_bash_command` — coherence
         refute 2026-08-06 closed this gap.
      4. Every sub-command (split on `&&`/`||`/`;`/`|`/`&`/newline, stripping
         `[0-9]*>/dev/null`) matches ONE of:
           * `git <SAFE_GIT_READONLY_SUBCOMMAND> [flags]` per
             `_is_safe_git_readonly_sub` (flag deny-list applied)
           * `sed 's<SEP>PATTERN<SEP>REPLACE<SEP>[gp]*'` pure substitution
           * `echo "literal"` or bare literal (no `$`/backtick)
           * `head|tail|wc|cat|mktemp` in bounded shape
      5. Any unrecognized sub fails closed.

    Wired into `is_safe_bash_command` BEFORE the metachar guard so that
    `&&`, `|`, and `2>/dev/null` in these legitimate compounds don't trip
    the standard-deny path. Guards 2 and 3 are called explicitly here to
    preserve their semantic (they run downstream in `is_safe_bash_command`
    but this predicate's `return True` short-circuits them).
    """
    if not _is_pilot_contained():
        return False
    if not command.strip():
        return False

    # Metachar substitution guard — deny even if it appears inside double
    # quotes (cpp#41 semantics: bash expands `$(...)` and backticks in `"..."`).
    # We bypass `_split_compound_command`'s per-op check for the whitelisted
    # `&&`/`||`/`;`/`|` glue, but we do NOT permit hidden command substitution
    # in argument strings. `contains_unquoted_metacharacter` correctly flags
    # `$(`/backtick/`$'` in both unquoted and double-quoted regions.
    if contains_unquoted_metacharacter(command):
        return False

    # Defense-in-depth: `is_tier3_dangerous` is normally called downstream in
    # `is_safe_bash_command` — but this predicate short-circuits with `return
    # True` BEFORE the tier3 call. Call it explicitly here so tier3 patterns
    # (find -exec, sudo, curl, rm -rf, `>` redirect, etc.) still fail closed
    # even if a sub happens to match the whitelist (coherence refute 2026-08-06).
    if is_tier3_dangerous(command):
        return False

    subs = _split_git_readonly_compound(command)
    if not subs:
        return False

    for sub in subs:
        if (
            _is_safe_git_readonly_sub(sub)
            or _is_safe_sed_pure_substitution(sub)
            or _is_safe_echo_literal(sub)
            or _is_safe_pipe_tool(sub)
        ):
            continue
        return False

    return True


# ── Safe build/test commands ─────────────────────────────────────────────────

SAFE_CARGO_SUBCOMMANDS: frozenset[str] = frozenset({
    "check", "test", "clippy", "fmt", "build",
    "clean", "doc", "bench", "tree", "metadata",
})

SAFE_NPM_RUN_SCRIPTS: frozenset[str] = frozenset({
    "build", "dev", "test", "lint", "fmt", "start",
    "typecheck", "type-check", "check",
})

_CARGO_RE = re.compile(r"^\s*cargo\s+(\S+)")
_NPM_RUN_RE = re.compile(r"^\s*npm\s+run\s+(\S+)")
_NPM_BUILTIN_RE = re.compile(r"^\s*npm\s+(test|start)\b")
_NPM_INSTALL_RE = re.compile(r"^\s*npm\s+(install|ci)\b")
_NPX_RE = re.compile(r"^\s*npx\s+(tsc|vitest|prettier|eslint)\b")


def is_safe_build_command(sub: str) -> bool:
    m = _CARGO_RE.match(sub)
    if m and m.group(1) in SAFE_CARGO_SUBCOMMANDS:
        # A build directory is judged with the worktree root, on the policy
        # path (cpp#248).
        return not cargo_carries_config(sub) and cargo_target_dir_values(sub) == []

    m = _NPM_RUN_RE.match(sub)
    if m and m.group(1) in SAFE_NPM_RUN_SCRIPTS:
        return True

    if _NPM_BUILTIN_RE.match(sub):
        return True
    if _NPM_INSTALL_RE.match(sub):
        return True
    if _NPX_RE.match(sub):
        return True

    return False


# ── Safe make targets ────────────────────────────────────────────────────────
#
# Closed-world allowlist (cpp#45 / mika#1639; architect session 783d4a04, n=3
# permission-policy-errs-strict class): only explicitly-enumerated read-only
# `make` targets auto-approve. `make verify-bundled-skills` is the bundled-skill
# pre-merge gate (mika#1575) CI runs on every PR — read-only, no side effects
# beyond stdout/exit code, same class as the cargo/npm verification commands.
#
# Stricter than _CARGO_RE: the pattern is full-anchored (`...\s*$`), so NO
# trailing tokens are allowed. `make` arguments can override variables and
# change behavior, so a trailing token must NOT ride the allowed prefix. Chain
# safety (`make verify-bundled-skills && rm -rf ~`) is handled upstream by
# _split_compound_command + the all-subs-safe check in is_safe_bash_command, not
# here. Each new target needs its own evidence-gated ticket (cpp#34 discipline).

SAFE_MAKE_TARGETS: frozenset[str] = frozenset({"verify-bundled-skills"})

_MAKE_RE = re.compile(r"^\s*make\s+(\S+)\s*$")


def is_safe_make_command(sub: str) -> bool:
    m = _MAKE_RE.match(sub)
    return bool(m and m.group(1) in SAFE_MAKE_TARGETS)


# ── Local gates: name the admitted form in the refusal (cpp#317) ─────────────
#
# Pilots launch the two local gates in forms the classifier refuses, while an
# admitted form exists for each. This changes no admission: the patterns below
# only pick the text appended to a DEFAULT deny's message (permissions.py), and
# are never consulted on any allow path. The admitted forms are the ones
# cpp#207 (tracked script), SAFE_MAKE_TARGETS (cpp#45) and `bash-cargo`
# (cpp#242) already admit. The hint section "Local gates" names the same forms;
# a test keeps both channels in step.

VERIFY_PIPELINE_ADMITTED_FORM = "`bash scripts/verify-pipeline.sh [base]`"
VERIFY_BUNDLED_SKILLS_ADMITTED_FORM = (
    "`make verify-bundled-skills` with nothing after the target, or "
    "`cargo run -q --bin verify-bundled-skills`"
)

# The bare path, or one or more `NAME=value` prefixes before it (with or without
# an interpreter). `\S*\s+` cannot backtrack across a token boundary.
_VERIFY_PIPELINE_REFUSED_RE = re.compile(
    r"\s*(?:(?:[A-Za-z_]\w*=\S*\s+)+(?:(?:bash|sh)\s+|\./)?)?"
    r"scripts/verify-pipeline\.sh(?:\s|$)"
)
# `make verify-bundled-skills` followed by any token (`_MAKE_RE` admits none).
_VERIFY_BUNDLED_SKILLS_REFUSED_RE = re.compile(
    r"\s*make\s+verify-bundled-skills\s+\S"
)

_LOCAL_GATE_DENY_HINTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        _VERIFY_PIPELINE_REFUSED_RE,
        f"the admitted form of this local gate is {VERIFY_PIPELINE_ADMITTED_FORM}; "
        "the bare path and a NAME=value prefix are refused, and the script "
        "finds the plan in the diff itself",
    ),
    (
        _VERIFY_BUNDLED_SKILLS_REFUSED_RE,
        "the admitted form of this local gate is "
        f"{VERIFY_BUNDLED_SKILLS_ADMITTED_FORM}; a suffix after the make "
        "target is refused",
    ),
)


def local_gate_deny_hint(command: str) -> str | None:
    """The admitted-form text for the first segment of ``command`` written in
    one of the refused local-gate forms (cpp#317), else ``None``.

    Message only: the caller has already decided the refusal and its
    lethality, and nothing here feeds back into either.
    """
    for seg in _split_compound_command(command):
        for pattern, hint in _LOCAL_GATE_DENY_HINTS:
            if pattern.match(seg):
                return hint
    return None


# ── Safe shell commands ──────────────────────────────────────────────────────

SAFE_SHELL_COMMANDS: frozenset[str] = frozenset({
    # Read-only inspection. `awk` and `sed` excluded by design (cpp#27):
    # both are general-purpose interpreters with arbitrary-code-execution
    # sub-features (awk `system()`/`print|"cmd"`/`getline|"cmd"`/`BEGIN{cmd}`,
    # GNU sed `e` command/flag) that an exhaustive sub-feature guard can't
    # enumerate safely. Both route to policy/relay where intent is judged
    # explicitly. See plan: docs/plans/2026-06-08-001-fix-27-tier1-drop-awk-sed-plan.md
    "ls", "cat", "head", "tail", "wc", "find", "grep",
    "echo", "printf", "dirname", "basename",
    # `xargs` is NOT read-only on its own — it runs an inner command. Membership
    # here only passes the SAFE_SHELL_COMMANDS gate; the actual safety decision is
    # made by the `xargs` special-case in is_safe_shell_command (cpp#40), exactly
    # like `find` is special-cased to _is_safe_find_command.
    "xargs",
    "realpath", "readlink", "stat", "file", "which", "type",
    "pwd", "date", "sort", "uniq", "tr", "cut", "diff",
    "comm", "test", "[",
    # Navigation — safe leaf so compound `cd <path> && <tier1>` auto-approves.
    # `cd` has no write side effects; path-traversal risk is addressed by the
    # TIER3 command-substitution blockers ($(...), backticks, <(...)) that
    # run on the raw compound before splitting.
    "cd",
    # `command` is NOT read-only on its own — it runs an inner command, bypassing
    # shell functions/aliases. Membership here only passes the SAFE_SHELL_COMMANDS
    # gate; the actual safety decision is made by the `command` special-case in
    # is_safe_shell_command (cpp#60): the read-only `command -v <name>` lookup, or
    # an inner command that is itself tier1-safe (recursive) — exactly like `find`
    # (_is_safe_find_command) and `xargs` (_is_safe_xargs_command) are special-cased.
    "command",
})

_FIRST_WORD_RE = re.compile(r"^\s*(\S+)")

# Closed-world allowlist of read-only commands permitted after find's exec-class
# flags (cpp#33). find runs the inner command DIRECTLY (no shell), so the first
# token after the flag is the binary that executes. We match it by exact-literal
# equality against this set — we never parse the inner command's arguments or
# semantics. This is the same shape ratified for the cpp#34 substitution
# allowlist (docs/solutions/security-issues/command-string-policy-allow-rules-are-compound-unsafe.md §4):
# over-blocking is the correct failure mode; widening the set is an
# evidence-gated follow-up, not a code change made on a hunch.
#
# An entry belongs here ONLY if the binary cannot execute another command or
# write a file through its OWN flags (we don't parse those flags). `rg`
# (ripgrep) was REMOVED before merge: `rg --pre <CMD>` / `--hostname-bin` /
# `--search-zip` execute external commands, so `find -exec rg --pre evil` is a
# proven-live RCE (cpp#33 security review). The native Grep tool (ripgrep-backed)
# covers the search use case without the exec surface.
#
# LOAD-BEARING PRECONDITION (cpp#44, RESOLVED): `grep`/`egrep`/`fgrep` are
# read-only ONLY under GNU grep. `ugrep` (a drop-in `grep` on some
# Gentoo/BSD/Homebrew hosts) adds `--filter=CMD` / `--pager` / `--view`, which
# execute commands — the same RCE class as `rg --pre` (which got `rg` dropped in
# cpp#33). This allowlist also backs `xargs <cmd>` (cpp#40), so the precondition
# governs both `find -exec grep` and `xargs grep`.
#
# Resolution (cpp#44): the cpp#33 security review empirically verified that the
# pilot's standard-Linux deployment containers resolve `find -exec` to GNU
# `/bin/grep` 3.12, which REJECTS `--filter`/`--pager`/`--view`. The ugrep exec
# vector is therefore NOT live in the deployment target. Decision: keep
# `grep`/`egrep`/`fgrep` (dropping them would defeat cpp#33 — its founding
# incidents mika#1381/#1572 are exactly `find -exec grep -l`), and treat the
# GNU-grep premise as an ACCEPTED + tracked risk documented right here.
#
# Hardening boundary: NEVER denylist `--filter`/`--pager`/`--view` by parsing the
# inner command's arguments — inner-arg lexing is forbidden (solution-doc §4). If
# a host that presents ugrep as `grep` ever enters scope, DROP the grep-family
# entries instead. A defense-in-depth startup ugrep-detection warning could live
# in `cli.py` (NOT this pure subprocess-free classifier) and is intentionally not
# added here. Do not add a new grep-family entry without re-checking this premise.
FIND_EXEC_SAFE_COMMANDS: frozenset[str] = frozenset({
    "grep", "egrep", "fgrep",
    "cat", "head", "tail", "wc",
    "ls", "stat", "file",
    "basename", "dirname", "readlink", "realpath",
    "echo", "printf",
})

# `-delete` is a built-in find action that removes matched files — always deny.
_FIND_DELETE_RE = re.compile(r"-delete\b")
# find's file-WRITING actions: `-fprintf FILE FORMAT` writes attacker-controlled
# content to an arbitrary FILE; `-fprint`/`-fprint0`/`-fls` write filenames /
# listings to FILE. None are exec or `-delete`, so they bypass the other guards
# and would otherwise fall through to the pure-search allow path — an arbitrary
# file-write primitive (cpp#33 security review, proven vs real bash). Deny them.
# `\b` keeps `-fprint` from being a false prefix of `-fprintf`/`-fprint0`; the
# stdout forms (`-printf`/`-print`/`-print0`/`-ls`) are not matched and stay
# allowed.
_FIND_WRITE_RE = re.compile(r"-(?:fprintf|fprint0|fprint|fls)\b")
# `-exec`/`-execdir`/`-ok`/`-okdir` all run an external command; capture the
# first token after each (the executed binary). Longest alternative first so
# `-execdir`/`-okdir` aren't mis-split as `-exec`/`-ok`. `-ok`/`-okdir` are
# folded in here (cpp#33) — they are exec-class (prompt-then-run) and were a
# pre-existing auto-approval gap when only `-exec`/`-execdir` were guarded.
_FIND_EXEC_INNER_RE = re.compile(r"-(?:execdir|exec|okdir|ok)\b\s+(\S+)")


def _contains_substitution(sub: str) -> bool:
    """True if *sub* contains any command-substitution marker (`$(`, backtick,
    `$'`). Used as a defense-in-depth guard by the exec-class allowlist gates
    (`_is_safe_find_command`, `_is_safe_xargs_command`): a read-only `find`/`xargs`
    invocation never needs substitution, so its presence smuggles execution.
    Shared so the two gates cannot drift. Note `is_safe_bash_command` also runs
    `contains_unquoted_metacharacter` first, which catches unquoted and
    double-quoted substitution; this substring check additionally vetoes the
    single-quoted (inert) form — the safe-direction over-block."""
    return "$(" in sub or "`" in sub or "$'" in sub


def _is_safe_find_command(sub: str) -> bool:
    """Decide whether a `find` invocation is safe to auto-approve (cpp#33).

    Safe iff it neither deletes, writes to a file, nor execs a non-read-only
    command:

    - `-delete` modifies the filesystem → deny.
    - `-fprintf`/`-fprint`/`-fprint0`/`-fls` write to an arbitrary FILE → deny
      (a write primitive that is neither exec nor `-delete`).
    - `-exec`/`-execdir`/`-ok`/`-okdir` run an external command → allow only
      when EVERY such inner command is in FIND_EXEC_SAFE_COMMANDS (exact-literal
      match; no inner-argument parsing).
    - Any command substitution (`$(`, backtick, `$'`) anywhere in the find
      invocation → deny. A legitimate read-only `find … -exec grep PATTERN …`
      never needs substitution; bash expands `$()`/backtick BEFORE find runs, so
      their presence means an outer substitution is smuggling execution. This
      guard makes the find path sound independent of whether
      ``contains_unquoted_metacharacter`` catches double-quoted `$()` (it does
      NOT today — see the separately-filed broader-gap ticket). Mirrors the
      permissions.py cpp#34 §4 rule that backtick/`$'` are never allowlistable.
    - No exec-class clause and no `-delete` → a pure read-only search → allow.

    `sh -c`/`bash -c` inside `-exec` are denied here (not in the allowlist) and
    independently by the TIER3 `sh -c`/`bash -c` patterns (defense in depth).
    """
    if _FIND_DELETE_RE.search(sub) or _FIND_WRITE_RE.search(sub):
        return False

    inner_commands = _FIND_EXEC_INNER_RE.findall(sub)
    if not inner_commands:
        return True  # pure search — no exec-class clause, no -delete

    if _contains_substitution(sub):
        return False

    return all(inner in FIND_EXEC_SAFE_COMMANDS for inner in inner_commands)


# `xargs` short flags that take a REQUIRED SEPARATE value token (e.g. `-I {}`,
# `-n 1`, `-d ,`, `-P 4`). When one of these appears as its own token, the NEXT
# token is its value, not the inner command — skip both. Attached forms (`-n1`,
# `-I{}`, `-P4`) and value-less flags (`-0`, `-r`, `-t`, `-x`, `-p`) are a single
# token and skip just themselves.
#
# This set lists ONLY getopt *required-argument* short flags. The deprecated
# `-e[eof]`/`-i[replace]`/`-l[lines]` are getopt *optional-argument* forms — an
# optional argument is taken ONLY when attached (`-i{}`), NEVER as a separate
# token. They are deliberately EXCLUDED: if they were here, `xargs -i rm cat`
# would skip `-i` AND `rm` (treating the real command `rm` as `-i`'s value) and
# allow on `cat` — a confirmed auto-approval of `rm` (cpp#40 security review, P0).
# Excluded, they fall to the single-token skip below, so `xargs -i rm cat`
# correctly evaluates `rm` and denies. This is a parser-arity contract with GNU
# getopt; over-block is the safe direction, NEVER under-block.
_XARGS_VALUE_FLAGS: frozenset[str] = frozenset(
    {"-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s"}
)


def _is_safe_xargs_command(sub: str) -> bool:
    """Decide whether an `xargs` invocation is safe to auto-approve (cpp#40).

    Sibling to `_is_safe_find_command`: `xargs [flags] <cmd> …` runs `<cmd>` for
    each stdin record, so the safety question is identical to `find -exec <cmd>`.
    Allow iff the first non-flag token after `xargs` (the executed binary) is in
    the SAME closed-world FIND_EXEC_SAFE_COMMANDS read-only allowlist. We skip
    xargs' own flags structurally (see _XARGS_VALUE_FLAGS) but never parse the
    inner command's arguments — exact-literal match only, no inner lexing.

    Denies:
    - any command substitution (`$(`, backtick, `$'`) anywhere — a read-only
      `xargs grep …` never needs it; its presence smuggles execution (mirrors
      `_is_safe_find_command`; also caught at the scanner layer by cpp#41).
    - `xargs sh -c`/`xargs bash -c` (sh/bash not in the allowlist; also caught by
      the TIER3 `sh -c`/`bash -c` patterns — defense in depth).
    - `xargs sudo`/`xargs rm`/etc. (not in the allowlist).
    - a bare `xargs` with no inner command (defaults to `echo`, but ambiguous →
      over-block is the safe default).
    """
    if _contains_substitution(sub):
        return False

    tokens = sub.split()
    if not tokens or tokens[0] != "xargs":
        return False

    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":  # explicit end-of-options; next token is the command
            i += 1
            break
        if tok.startswith("--"):
            # GNU long option. A getopt long option's value may be SEPARATE
            # (`--arg-file cat`) or `=form` (`--arg-file=cat`); we cannot know a
            # given option's arity without a full getopt table, and assuming
            # `=form`-only let `xargs --arg-file cat rm` skip just `--arg-file`,
            # land on `cat`, and allow while real xargs runs `rm` (cpp#40 security
            # review, P0). `=form` packs the value into this one token, so the
            # NEXT token is reliably the command/another flag → skip one. A BARE
            # `--long` has unknowable arity → deny (over-block). The inner command
            # may still follow `--` or an `=form` option.
            if "=" in tok:
                i += 1
                continue
            return False
        if tok.startswith("-"):
            if tok in _XARGS_VALUE_FLAGS:  # separate-value short flag → skip value
                i += 2
                continue
            i += 1  # attached-value or value-less short flag → single token
            continue
        return tok in FIND_EXEC_SAFE_COMMANDS  # first non-flag token = inner cmd

    if i < len(tokens):  # token immediately after `--`
        return tokens[i] in FIND_EXEC_SAFE_COMMANDS

    return False  # no inner command found → deny


def _is_safe_command_builtin(sub: str) -> bool:
    """Decide whether a `command` builtin invocation is safe to auto-approve (cpp#60).

    `command [-pVv] <name> [arg ...]` runs <name> while bypassing shell functions
    and aliases — so, exactly like `find -exec` (cpp#33) and `xargs` (cpp#40),
    safe-listing `command` without restricting the inner command lets that inner
    command run unchecked. Membership of `command` in SAFE_SHELL_COMMANDS only
    passes the gate; THIS function is the actual guard.

    Allow iff:
    - the read-only lookup form `command -v <name>` / `command -V <name>` — the
      `which`-equivalent the original entry intended; preserves the dev-pilot
      footprint (`command -v lefthook`, `command -v cargo && cargo test`), OR
    - the inner command is itself a tier1-safe SHELL command, decided by recursing
      through `is_safe_shell_command`. So `command` is never MORE permissive than
      the inner command alone (`command grep foo` allows because `grep foo` does;
      `command cp …`/`command tee …`/`command mkdir …` deny because the bare forms
      do). It is intentionally NARROWER: the recursion re-enters only the shell
      allowlist (+ the find/xargs/command sub-guards), NOT the full
      `_is_safe_sub_command` dispatch — so `command cargo test`/`command git status`/
      `command gh …` deny even though their bare forms auto-approve via the build/
      git/gh allowlists. That over-block (an extra relay round-trip, never a hole)
      mirrors the read-only posture of `find`/`xargs`; the live dev-pilot idiom is
      the `command -v <tool> && <tool>` lookup form above, which is unaffected.

    Denies:
    - any command substitution (`$(`, backtick, `$'`) anywhere — a read-only
      `command …` never needs it; its presence smuggles execution (shared
      `_contains_substitution`, mirrors find/xargs; also caught at the scanner
      layer by cpp#41).
    - a leading flag other than `-v`/`-V` (e.g. `-p`, which runs with a default
      PATH and is NOT a read-only lookup; `--help`). Closed-world: widening needs
      an evidence-gated ticket, never a hunch (cpp#34 discipline).
    - a bare `command` with no inner token (ambiguous → over-block).
    - `command sh -c …`/`command bash -c …`/`command sudo …` and every other
      non-safe-listed inner command, via the recursion (sh/bash/sudo are not in
      SAFE_SHELL_COMMANDS; sh -c/bash -c also caught by the TIER3 patterns).

    Recursion terminates: each call strips the leading `command` token, so the
    re-classified string strictly shrinks.
    """
    if _contains_substitution(sub):
        return False

    tokens = sub.split()
    if not tokens or tokens[0] != "command":
        return False

    rest = tokens[1:]
    if not rest:
        return False  # bare `command` — no inner command to classify

    if rest[0] in ("-v", "-V"):
        return True  # read-only lookup form (which-equivalent)

    if rest[0].startswith("-"):
        return False  # closed-world: -p/--help/etc. are not read-only lookups

    return is_safe_shell_command(" ".join(rest))


def _is_safe_sort_command(sub: str) -> bool:
    """Decide whether a `sort` invocation is safe to auto-approve (cpp#64).

    `sort` is in SAFE_SHELL_COMMANDS because the common shape `sort <file>` is
    read-only — but `sort -o FILE` (and `--output=FILE` / `--output FILE`) writes
    its sorted output to an arbitrary FILE. That output flag is a `sort` built-in,
    NOT a shell redirect, so neither the Tier-2 policy nor the Tier-3 `>` pattern
    catches it: it is a tier1-reachable arbitrary-file-write primitive, including
    the control plane (`.git/hooks/*`, `.github/workflows/*`, `.claude/*`). Same
    architectural move as cpp#33 (`find -fprintf` write) / cpp#60 (`command tee`):
    the entry stays in SAFE_SHELL_COMMANDS as a marker; THIS function is the real
    guard, enforcing the §6(a) precondition that an allowlist entry is only as
    safe as the read-only premise of its own flags (see
    docs/solutions/security-issues/command-string-policy-allow-rules-are-compound-unsafe.md).

    Closed-world: DENY any invocation carrying the output flag, in any of its
    shapes; ALLOW the read-only forms (`sort file`, `sort -k 2 file`,
    `sort -u file`, a pipe segment `… | sort`). Denial routes to policy/relay —
    the destination is NOT validated here (that is cpp#42's layer, reached once
    the command routes through Tier 2). Over-block is the safe direction.

    Denies:
    - `-o FILE` / `-oFILE` (attached) / a cluster whose `-o` is reached before
      any value-taking flag (e.g. `-uo FILE`). The cluster is walked
      left-to-right with getopt semantics so a value-taking flag (-k/-S/-t/-T)
      consumes the rest of the token — `-to` / `-T/tmp/log` carry an `o` in
      their value, not the output flag, and stay allowed.
    - `--output` / `--output=FILE` and every GNU getopt prefix abbreviation
      down to `--o` (long forms).
    - any command substitution (`$(`, backtick, `$'`) anywhere — a read-only
      `sort` never needs it; its presence smuggles execution (shared
      `_contains_substitution`, mirrors find/xargs/command).

    A `--` end-of-options token stops flag scanning: tokens after `--` are
    positional file operands, never flags, so `sort -- -o` sorts a file literally
    named `-o` (no write) and is allowed.
    """
    if _contains_substitution(sub):
        return False

    tokens = sub.split()
    if not tokens or tokens[0] != "sort":
        return False

    for tok in tokens[1:]:
        if tok == "--":
            break  # end of options — the rest are file operands, never flags
        if tok.startswith("--"):
            # Long option. GNU getopt accepts any UNAMBIGUOUS PREFIX abbreviation
            # of a long option, and `--output` is `sort`'s only `--o…` option, so
            # `--output`, `--outpu`, `--outp`, `--out`, `--ou`, `--o` — each with
            # `=FILE` or a separate value — ALL reach the write path. An exact
            # `--output` match would miss every abbreviation (the cpp#64 review's
            # founding bypass). Deny any long token whose name (before `=`) is a
            # non-empty prefix of `--output` (i.e. `--o` … `--output`). No
            # read-only `sort` long option begins with `--o`, so this over-blocks
            # nothing legitimate.
            name = tok.split("=", 1)[0]
            if len(name) >= 3 and "--output".startswith(name):
                return False  # output write flag (full or abbreviated)
            continue  # other long flag (e.g. --key=, --reverse)
        if tok.startswith("-") and len(tok) > 1:
            # Short-flag token (cluster + optional attached value). Walk the
            # cluster left-to-right with getopt semantics: `-o` is the output
            # write flag → deny; the OTHER value-taking short flags
            # (-k/-S/-t/-T) consume the REST of the token as their attached
            # value, so an `o` after one of them is data, not the output flag →
            # stop scanning. No-arg flags (-u/-n/-r/…) skip to the next char.
            # This distinguishes `-uo` (cluster -u -o → write → deny) and `-oF`
            # (output to file F → deny) from `-to` / `-T/tmp/log` (separator /
            # temp-dir value containing `o`, read-only → allow). A bare `o` is
            # always the output flag because `-o` is `sort`'s only `o` short
            # flag.
            for ch in tok[1:]:
                if ch == "o":
                    return False  # output write flag
                if ch in ("k", "S", "t", "T"):
                    break  # value-taking flag — rest of token is its value
            continue
        # positional / value token → skip
    return True


def is_safe_shell_command(sub: str) -> bool:
    match = _FIRST_WORD_RE.match(sub)
    if not match:
        return False

    cmd = match.group(1)
    if cmd not in SAFE_SHELL_COMMANDS:
        return False

    if cmd == "find":
        return _is_safe_find_command(sub)

    if cmd == "xargs":
        return _is_safe_xargs_command(sub)

    if cmd == "command":
        return _is_safe_command_builtin(sub)

    if cmd == "sort":
        return _is_safe_sort_command(sub)

    return True


# ── Safe GitHub CLI commands ─────────────────────────────────────────────────

SAFE_GH_SUBCOMMANDS: dict[str, frozenset[str]] = {
    # `create` is admitted only in the closed form `_GH_PR_CREATE_RE` reads
    # (mika#3030): its --body-file is published in the PR.
    "pr":       frozenset({"create", "view", "list", "checkout", "diff", "checks"}),
    # `edit` and `comment` left this set with mika#3030: a pilot works on its
    # branch and its PR, never on the ticket. A ticket label can start an
    # engine flight, and a ticket comment is a public write. Both are now
    # refused by explicit policy rules (`gh-issue-edit-deny`,
    # `gh-issue-comment-deny`).
    "issue":    frozenset({"view", "list"}),
    "run":      frozenset({"view", "list"}),
    "repo":     frozenset({"view"}),
    "release":  frozenset({"view", "list"}),
    "workflow": frozenset({"view", "list"}),
    # `auth status` is read-only — surfaces which gh installation is active,
    # which scopes are granted, and whether the cached token works. The
    # output never includes the raw token value. Other `gh auth` verbs
    # (login, logout, refresh, setup-git, token) MUST stay out — `token`
    # emits secret to stdout, the rest are mutation/auth-flow operations.
    "auth":     frozenset({"status"}),
}

_GH_DOMAIN_RE = re.compile(r"^\s*gh\s+(\S+)\s+(\S+)")
_GH_API_RE = re.compile(r"^\s*gh\s+api\b")
_GH_API_MUTATION_RE = re.compile(r"-(X|method)\b|-(f|F|field|raw-field)\b|--input\b")

# `gh pr create` (mika#3030). Its --body-file is published in the PR body, so
# that path is confined like `gh pr edit`'s policy rule confines it: `-` or a
# bare relative or `/tmp/` path, with no `..` and no `~`. The other flags are a
# closed set, --repo stays in the senara-solutions organization, and every
# value-taking flag consumes exactly one value, so a stray argument has no
# slot. A double-quoted value may hold a backslash pair (`\``, `\$`), consumed
# whole as bash reads it, but no bare `$` or backtick. The only redirect is a
# trailing `2>&1`, which the compound splitter leaves on the segment.
#
# It stays a Tier 1 check, not a policy allow: `_bash_allow_is_chain_safe`
# refuses any backtick in the raw text, escaped or not, and 17 of the 190
# pipeline calls carry an escaped backtick in their title.
_GH_VALUE = r"""(?:"(?:[^"\\$`]|\\.)*"|'[^']*'|[^\s"'\\$`;&|<>()~][^\s"'\\$`;&|<>()]*)"""
_GH_BODY_FILE = r"(?:-|(?!\S*\.\.)(?:/tmp/)?\.?\w[\w./-]*)"
_GH_PR_CREATE_RE = re.compile(
    r"\s*gh\s+pr\s+create"
    r"(?:\s+(?:--draft|-d|--help"
    r"|(?:--title|-t|--body|-b|--base|-B|--head|-H|--label|-l|--reviewer|-r)(?:=|\s+)" + _GH_VALUE
    + r"|(?:--repo|-R)(?:=|\s+)senara-solutions/[\w.-]+"
    r"|(?:--body-file|-F)(?:=|\s+)" + _GH_BODY_FILE
    + r"))+(?:\s+2>&1)?\s*"
)


def is_safe_gh_command(sub: str) -> bool:
    match = _GH_DOMAIN_RE.match(sub)
    if match:
        if match.group(1, 2) == ("pr", "create"):
            return _GH_PR_CREATE_RE.fullmatch(sub) is not None
        allowed = SAFE_GH_SUBCOMMANDS.get(match.group(1))
        if allowed is not None:
            return match.group(2) in allowed

    if _GH_API_RE.match(sub):
        if _GH_API_MUTATION_RE.search(sub):
            return False
        return True

    return False


# ── Safe intra-platform agent dispatch ───────────────────────────────────────
#
# Narrow allow-list for `mika ask --agent <agent>` calls between platform
# agents. The `mika-arch` first-pass / second-pass groom briefs, dev-pilot
# acceptance pings, and qa-review escalations all flow through this verb.
# Mirrors the prose entry at mika/skills/bundled/permission-policy/system_prompt.md:21.
#
# Sentinel cross-ref: mika/crates/mika-agent/src/well_known_agents.rs:386-396
# documents this as a deliberately duplicated list across languages with a
# "if it grows beyond 5 entries OR diverges, escalate to build-time codegen"
# callout. 3 entries < 5, so manual duplication is acceptable for Phase A.

INTRA_PLATFORM_AGENTS: frozenset[str] = frozenset({
    "mika-arch",
    "mika-dev",
    "mika-qa",
})

_MIKA_DISPATCH_RE = re.compile(r"^\s*mika\s+ask\s+--agent\s+(\S+)\b")


def is_safe_mika_dispatch(sub: str) -> bool:
    match = _MIKA_DISPATCH_RE.match(sub)
    if not match:
        return False
    return match.group(1) in INTRA_PLATFORM_AGENTS


# ── Write/Edit path safety ───────────────────────────────────────────────────


def is_within_project(file_path: str, cwd: str) -> bool:
    """Check whether a file path resolves within the project directory.

    Uses Path.resolve(strict=False) which resolves symlinks on existing
    components and leaves non-existent tails as-is — equivalent to the TS
    realpathSync with parent-dir fallback for new files.
    """
    if not file_path:
        return False

    try:
        resolved_cwd = Path(cwd).resolve(strict=True)
    except OSError:
        return False

    abs_path = (resolved_cwd / file_path).resolve(strict=False) if not Path(file_path).is_absolute() else Path(file_path).resolve(strict=False)

    try:
        abs_path.relative_to(resolved_cwd)
        return True
    except ValueError:
        return False


# Cargo reads `.cargo/config.toml` (or legacy `.cargo/config`) from the current
# directory and every ancestor, so a file written at any depth of the worktree
# configures the next bare `cargo test` — the file-side twin of `--config`.
# `Write`/`Edit` are not auto-approved onto these paths (Bash writes are
# `bash_names_cargo_dir`'s). Matched at any depth of the worktree-relative
# path; other `.cargo/` files (`audit.toml`) are not cargo configuration and
# stay ordinary for Write/Edit.
CARGO_CONFIG_PATH_RE = re.compile(r"^(?:.*/)?\.cargo/config(?:\.toml)?$")


def is_cargo_config_path(file_path: str, cwd: str) -> bool:
    """Whether *file_path* names a cargo configuration file, literally or once resolved.

    Both forms are checked: the literal path catches a target that does not
    exist yet, the resolved one a symlink that lands on a config file.
    """
    if not file_path:
        return False
    literal = os.path.normpath(file_path)
    if CARGO_CONFIG_PATH_RE.search(literal):
        return True
    try:
        resolved_cwd = Path(cwd).resolve(strict=True)
    except OSError:
        return False
    p = Path(file_path)
    resolved = (p if p.is_absolute() else resolved_cwd / p).resolve(strict=False)
    try:
        rel = resolved.relative_to(resolved_cwd).as_posix()
    except ValueError:
        return False
    return bool(CARGO_CONFIG_PATH_RE.search(rel))


# ── cpp#213: designated `.pilot-scratch/` carve-out for rm/rmdir LETHALITY ───
#
# Sibling of the cpp#201/#209 mktemp lethality carve, applied to the `rm`/
# `rmdir` VERB under one designated, dispatch-managed prefix. cpp#205 case (a)
# ratified that destructive verbs stay TERMINAL "regardless of target" — which
# is right for `rm -rf` pointed at an arbitrary path, but killed pilots that
# `rm -rf`'d their OWN scratch directory inside the worktree (mika#2054 pilot
# 83db3a82 `rm -rf verif-2054-redcheck`; mika#2544 pilot cbdd3f5b
# `rm -rf .t2544 && git status`). Dispatch (mika#2548 / PR mika#2550) now
# pre-creates a git-excluded `.pilot-scratch/` (emptied each run) and forbids
# `rm` on it in the prompt; this is the classifier half. It flips the LETHALITY
# of exactly that shape from terminal to survivable — the command is STILL
# refused (admission is byte-identical: `is_tier3_dangerous`,
# `is_tier1_auto_approve`, and every YAML rule are untouched, and none of these
# functions is consulted by any of them), it just no longer ends the run, so
# the pilot routes around the refusal instead of dying on it.
#
# The prefix is resolved fs-aware against the SESSION worktree (`cwd`), the SAME
# way `is_within_project` resolves containment — NOT a substring match. Every
# fail-closed direction below keeps the command TERMINAL, matching cpp#213's
# hard boundary that this only ever flips terminal→survivable, never
# refused→allowed.


def is_within_pilot_scratch(target: str, cwd: str) -> bool:
    """Whether *target* resolves strictly under ``<cwd>/.pilot-scratch/`` (or is
    that directory itself), resolved symlink-aware exactly like
    ``is_within_project`` (cpp#213).

    Fail-CLOSED (returns ``False``, i.e. the caller keeps the command terminal)
    for every operand cpp#213 must reject:

    - an ABSOLUTE path — rejected outright before any resolve, even one that
      happens to name the real scratch dir (the designated idiom is always a
      worktree-relative operand);
    - a ``..`` escape — ``Path.resolve`` collapses it, so ``.pilot-scratch/../src``
      lands at ``<cwd>/src`` and fails ``relative_to`` the scratch root;
    - an OUTBOUND symlink component — the scratch root is the LITERAL
      ``<resolved_cwd>/.pilot-scratch`` (never itself resolved through a
      symlink), while the target IS resolved (``strict=False`` follows symlinks
      on existing components); a ``.pilot-scratch`` (or any component) that is a
      symlink pointing outside therefore resolves away from the literal root and
      fails ``relative_to``;
    - anything outside the prefix (`src`, `/tmp/x`, `~/…`, `$HOME/…`);
    - a ``cwd`` that cannot be resolved (git unavailable, cwd outside the repo) —
      ``Path(cwd).resolve(strict=True)`` raises and we fail closed, the SAME
      ``OSError`` guard ``is_within_project`` uses.

    The directory itself IS accepted (``relative_to`` treats a path as under
    itself), matching cpp#213's positive `rm -r .pilot-scratch` case.
    """
    if not target:
        return False
    if Path(target).is_absolute():
        return False
    try:
        resolved_cwd = Path(cwd).resolve(strict=True)
    except OSError:
        return False
    # LITERAL root — deliberately NOT `.resolve()`d, so a symlinked
    # `.pilot-scratch` cannot fold an outbound target back under the prefix.
    scratch_root = resolved_cwd / ".pilot-scratch"
    resolved = (resolved_cwd / target).resolve(strict=False)
    try:
        resolved.relative_to(scratch_root)
        return True
    except ValueError:
        return False


_RM_VERBS: frozenset[str] = frozenset({"rm", "rmdir"})


def _rm_segment_operands(segment: str) -> list[str] | None:
    """The positional (non-flag) operands of a bare ``rm``/``rmdir`` *segment*,
    or ``None`` when *segment* is not such a command or cannot be tokenized
    (cpp#213).

    ``None`` (fail-closed — the caller keeps the segment, so it stays terminal)
    when: the segment does not tokenize (unbalanced quotes → ``shlex`` raises),
    it is empty, or its leading word is not exactly ``rm``/``rmdir`` (a
    path-qualified ``/bin/rm`` is deliberately not carved — it stays terminal).

    Flags (``-rf``, ``-r``, ``--recursive``, …) are dropped; ``--`` ends option
    parsing; a lone ``-`` is treated as a flag-like token and dropped. A shell
    redirect operator that ``shlex`` surfaces as a bare ``>``/``<`` token becomes
    an ordinary operand here — it is never under the scratch prefix, so the
    segment is not carved and stays terminal (and `_denial_is_terminal`'s own
    redirect/destination vetoes run on the full command regardless)."""
    try:
        tokens = shlex.split(segment, posix=True)
    except ValueError:
        return None
    if not tokens or tokens[0] not in _RM_VERBS:
        return None
    operands: list[str] = []
    end_of_opts = False
    for tok in tokens[1:]:
        if not end_of_opts and tok == "--":
            end_of_opts = True
            continue
        if not end_of_opts and tok.startswith("-"):
            continue
        operands.append(tok)
    return operands


def rm_confined_to_pilot_scratch(command: str, cwd: str) -> bool:
    """Whether *command*'s tier3-for-lethality danger is due SOLELY to
    ``rm``/``rmdir`` segments whose EVERY operand resolves strictly under
    ``<cwd>/.pilot-scratch/`` (cpp#213).

    Consulted ONLY by ``permissions._denial_is_terminal`` — the LETHALITY
    decision. Never touches admission (`is_tier3_dangerous`,
    `is_tier1_auto_approve`, YAML rules); the command stays refused either way.

    Mechanism mirrors cpp#201's `_strip_contained_redirects`: each ``rm``/
    ``rmdir`` segment that is FULLY confined to the prefix is removed, and the
    remainder is re-checked with the unchanged `is_tier3_dangerous_for_lethality`.
    That re-check is what makes every mixed/chained shape stay terminal without a
    per-shape carve:

    - a single ``rm`` with a mixed operand list (`rm -rf .pilot-scratch/x /etc/y`)
      is not fully confined, so it is NOT removed and still matches `rm -rf`;
    - a confined ``rm`` chained with another destructive verb
      (`rm -rf .pilot-scratch/x && git reset --hard`) leaves that verb in the
      remainder, which still fires;
    - two ``rm``s, one confined one not (`… .pilot-scratch/x && rm -rf /etc`),
      leaves the unconfined one, which still fires.

    Returns ``False`` (stays terminal) when no segment was confined, or when the
    remainder is still proven-dangerous. Fail-closed throughout via
    `is_within_pilot_scratch` and `_rm_segment_operands`."""
    survivors: list[str] = []
    carved = False
    for seg in _split_compound_command(command):
        operands = _rm_segment_operands(seg)
        if operands and all(is_within_pilot_scratch(op, cwd) for op in operands):
            carved = True
            continue
        survivors.append(seg)
    if not carved:
        return False
    return not is_tier3_dangerous_for_lethality("\n".join(survivors))


# ── cpp#268: `rm -rf "$VAR"` where VAR is a live `$(mktemp -d)` is not lethal ──
#
# groom 93bac846 (mika#2626) died TERMINAL at turn 12 reproducing a git defect in
# a throwaway repo. The command's LAST line is the killer:
#
#   cd /tmp 2>/dev/null; B=$(mktemp -d); C=$(mktemp -d); git -C "$B" init … ;
#   … ; rm -rf "$B" "$C"
#
# The refusal itself is LEGITIMATE (`;`-chain, multi-line, `cd` out of worktree)
# and STAYS — only the LETHALITY is wrong. `B`/`C` are assigned, in the SAME
# command, from `$(mktemp -d)`: a fresh directory under `$TMPDIR`/`/tmp` by
# construction, exactly the cpp#201 mktemp idiom the redirect carve already
# trusts (`_is_mktemp_scratch_redirect_target`). This is the `rm`/`rmdir` SINK
# sibling of that SOURCE carve, and the exact structural twin of the cpp#213
# `.pilot-scratch` rm carve above — same segment-drop-then-recheck mechanism.
#
# Resolution is the SHARED `_live_scratch_source` (cpp#265/#266 discipline): it
# finds the LAST command-START mktemp assignment of the var (a `VAR=…` token
# INSIDE a quoted argument like `echo "B=$B"` is NOT one), then applies the
# INVERTED reads-only rule (MPC re-gate of head `f44b43d`) — the name may appear
# ONLY as a read between source and sink; ANY other occurrence in ANY form,
# enumerated or not — `B=/` (bare), `export B=/etc` (keyword), `{ B=/etc; }`
# (brace group), `: ${B:=/etc}` (default-ASSIGN), `B+=…`, `let B=…`/`((B=…))`,
# `read B`/`IFS= read B`, `for B in …`, `printf -v B`, a dynamic `"$NAME=…"`
# indirection, `eval` — fails CLOSED and keeps the command TERMINAL. A subshell
# `(B=/etc)` does not propagate (skipped). Linear, no nested quantifier (cpp#250 —
# no ReDoS).
#
# LETHALITY-ONLY: consulted solely from `permissions._denial_is_terminal`. The
# command stays REFUSED either way — `is_tier3_dangerous` / `is_tier1_auto_
# approve` / every YAML rule never call this; only `_denial_is_terminal` flips
# True→False, and only when the carve's remainder is itself non-dangerous.

def _var_is_live_mktemp_scratch(command: str, var: str) -> bool:
    """Whether ``var``'s LAST command-START assignment in ``command`` is a
    ``$(mktemp …)`` / `` `mktemp …` `` substitution — a fresh ``/tmp`` scratch
    dir by construction (cpp#201/#268) — i.e. assigned from mktemp and NOT
    reassigned to a non-scratch value before the sink (LAST-WINS, cpp#265/#266).

    Delegates to the SHARED ``_live_scratch_source``, which keeps the mktemp
    substitution value whole (its own ``mk`` branch) so the final value's
    mktemp-ness is decidable, and counts ONLY a command-START establishing
    assignment — so a ``VAR=…`` inside a quoted argument (``echo "B=$B"``) is
    never a reassignment (cpp#265). cpp#268/#266 re-gate (MPC, head `f44b43d`
    KO): the INVERTED reads-only rule fails CLOSED on ANY non-read occurrence of
    the name between the mktemp source and the sink — an assignment in any form
    (``export B=/etc``, ``{ B=/etc; }``, ``B+=…``), a default-ASSIGN
    ``: ${B:=/etc}``, ``let``/``((B=…))``, ``read``/``IFS= read``/``for``/
    ``unset``/``getopts``, ``printf -v B``, a dynamic ``"$NAME=…"`` indirection,
    ``eval`` — so the var is live ONLY when its last establishing assignment is a
    mktemp substitution AND the name is read-only thereafter. A subshell
    ``(B=/etc)`` does not propagate (skipped), so the mktemp stays live.

    No establishing assignment at all → ``False`` (an unset/ambient ``$VAR`` stays
    terminal). LETHALITY-ONLY: reached only from the rm-lethality carve.
    """
    w = _live_scratch_source(command, var)
    return w is not None and w[0] == "mktemp"


def _rm_operand_is_mktemp_scratch(command: str, operand: str) -> bool:
    """Whether a single (shlex-stripped) ``rm``/``rmdir`` *operand* is a bare
    ``$VAR``/``${VAR}`` reference — optionally with a safe, ``..``-free relative
    tail — rooted at a variable the SAME ``command`` keeps as a live
    ``$(mktemp -d)`` scratch dir (cpp#268).

    Reuses ``_MKTEMP_SCRATCH_TARGET_RE`` (the cpp#201 target-side shape: anchored
    both ends, no ``..`` anywhere in the tail, so a traversal out of the mktemp
    dir — ``"$X/../.."`` — never matches) and defers the source/last-wins
    decision to ``_var_is_live_mktemp_scratch``. A command-substitution operand
    (``$(curl …)``), an ambient var (``$HOME``), or a mixed literal (``/etc``)
    is not a bare var reference and returns ``False`` (stays terminal)."""
    m = _MKTEMP_SCRATCH_TARGET_RE.match(operand)
    if m is None:
        return False
    if ".." in m.group("tail"):
        return False
    return _var_is_live_mktemp_scratch(command, m.group("var"))


def rm_targets_mktemp_scratch(command: str) -> bool:
    """Whether *command*'s tier3-for-lethality danger is due SOLELY to
    ``rm``/``rmdir`` segments whose EVERY operand is a variable the SAME command
    keeps as a live ``$(mktemp -d)`` scratch dir (cpp#268).

    Consulted ONLY by ``permissions._denial_is_terminal`` — the LETHALITY
    decision. Never touches admission (`is_tier3_dangerous`,
    `is_tier1_auto_approve`, YAML rules); the command stays refused either way.

    Mechanism is the exact twin of `rm_confined_to_pilot_scratch` (cpp#213):
    each fully-mktemp-scratch ``rm``/``rmdir`` segment is removed and the
    remainder is re-checked with the unchanged `is_tier3_dangerous_for_lethality`
    — so a mixed operand list (`rm -rf "$X" /etc`), a chained destructive verb,
    a second unconfined ``rm``, a ``..`` escape, or a reassigned-out variable all
    leave a still-dangerous remainder (or are never carved) and stay TERMINAL.
    Returns ``False`` when no segment was carved, or the remainder is still
    proven-dangerous. Fail-closed throughout via `_rm_segment_operands` and
    `_rm_operand_is_mktemp_scratch`."""
    survivors: list[str] = []
    carved = False
    for seg in _split_compound_command(command):
        operands = _rm_segment_operands(seg)
        if operands and all(
            _rm_operand_is_mktemp_scratch(command, op) for op in operands
        ):
            carved = True
            continue
        survivors.append(seg)
    if not carved:
        return False
    return not is_tier3_dangerous_for_lethality("\n".join(survivors))


# ── mika#2565 (case B): in-worktree `sed -i` source edit is not proven danger ─
#
# `TIER3_PATTERNS`' `sed -i` entry (`:183`, `\bsed\s+(-\w*i|-i\w*)\b`) matches on
# the FLAG alone, regardless of target — correct for the REFUSAL (`sed -i` is
# not an allow-listed idiom, so the command must stay DENIED and the pilot must
# fall back to the Edit tool), but it made the denial TERMINAL even when the
# in-place edit lands on an ORDINARY REPO SOURCE FILE inside the worktree. The
# verbatim mika#2565 killer (session 6d61c747, l.5597, 20:38:05Z,
# `[bash-grep] (terminal)`):
#
#   sed -i '5870,5990s/classify_dependabot_verdict(/classify_2519(/' \
#     crates/mika-agent/src/evidence/guards.rs && grep -n "…" …/guards.rs
#
# edits a tracked source file by RELATIVE path — a routine in-worktree edit, not
# proven danger (cpp#205). The deny STAYS (admission byte-identical: neither
# `is_tier3_dangerous`, `is_tier1_auto_approve`, nor any YAML rule consults the
# functions below); only lethality flips, so the pilot adapts to the Edit tool
# instead of dying.
#
# Containment is decided by the SAME `is_within_project` mechanism the
# destination veto uses — cwd/fs-aware, symlink-resolving. Every fail-closed
# direction keeps the command TERMINAL, matching cpp#213's boundary that this
# only ever flips terminal→survivable, never refused→allowed.

# ONE `sed -i` in-place write-free substitution UNIT, optional leading address/
# range, matched from the start of the (whitespace-stripped) string but NOT
# anchored at the end — `_sed_i_script_all_safe_subs` (cpp#243) consumes these
# units one at a time, requiring a `;` between them, so a multi-substitution
# script (`s/a/b/g; s/c/d/g`, several `-e`) is validated without ever
# hand-parsing the script to find where it ends. Reuses the exact separators and
# flag charset of `_SAFE_SED_SUB_RES`/`_is_safe_sed_pure_substitution` (only
# `g`/`p`/`i`/`I`/`m`/`M`/digits — NO `w`/`W` write flag, NO `e` exec flag), so
# the carve can NEVER apply to a script that writes to, reads from, or execs
# another file. A standalone `w`/`W`/`r`/`R`/`e` command, a trailing `w FILE`
# write on a substitution (`s/a/b/w /etc/x` — `w` is not in the flag charset,
# so the unit ends before it and the leftover `w …` matches no further unit), a
# `d`/`y`/`a`/`i`/`c` command, or an unrecognized separator all fail the scan
# and keep the segment TERMINAL (fail-closed). The incident's script is a plain
# address-range substitution and matches.
_SED_I_ADDR = r"(?:\d+|\$|/(?:[^/\\]|\\.)*/)"
_SED_I_SUBST_UNIT_RE = re.compile(
    r"\s*(?:" + _SED_I_ADDR + r"(?:," + _SED_I_ADDR + r")?)?"
    r"s(?P<sep>[/@#|:])"
    r"(?:(?!(?P=sep))[^\\]|\\.)*(?P=sep)"
    r"(?:(?!(?P=sep))[^\\]|\\.)*(?P=sep)"
    r"[gpiImM0-9]*"
)


def _sed_i_script_all_safe_subs(script: str) -> bool:
    """True iff *script* is one or more write-free substitution commands,
    separated by ``;`` (cpp#243).

    Consumes `_SED_I_SUBST_UNIT_RE` matches from the front; after each unit the
    remainder must be empty or a ``;`` followed by another unit. This validates
    the WHOLE script (single-`s`, multi-`;`, or the concatenation of several
    ``-e`` scripts) as substitutions ONLY, without hand-parsing the script to
    locate file operands — the `;` seen by the scanner is always a top-level
    command separator, because each unit regex has already consumed the
    substitution up to its closing separator and flags (a `;` inside a PATTERN or
    REPLACEMENT is an ordinary character there, never reached by the scanner).

    Fail-CLOSED (``False``): an empty script, any non-`s` command (`w`/`W`/`r`/
    `R`/`e`/`d`/`y`/`a`/`i`/`c`), a trailing `w FILE` write flag on a
    substitution, an unrecognized separator, or a trailing/empty `;` command.
    """
    rest = script.strip()
    if not rest:
        return False
    while True:
        m = _SED_I_SUBST_UNIT_RE.match(rest)
        if m is None:
            return False
        rest = rest[m.end() :].lstrip()
        if not rest:
            return True
        if rest[0] != ";":
            return False
        rest = rest[1:].lstrip()
        if not rest:
            # A trailing `;` with no following command — fail closed.
            return False

def _sed_inplace_suffix(tok: str) -> str | None:
    r"""If *tok* is a GNU sed in-place flag — bare ``-i``, a clustered ``-ni``, or
    a SUFFIX form ``-i.bak`` / ``-i.orig`` / ``-ibak`` (cpp#253, mika#2601) —
    return its backup SUFFIX (``""`` for bare ``-i``); otherwise ``None``.

    GNU sed: inside a short-option cluster the ``-i`` option consumes the REST of
    the argument as its optional backup suffix, so the flag is the FIRST ``i``
    after the leading dash and the suffix is everything after it. The suffix forms
    ALSO write ``<file><SUFFIX>`` beside each target (`mod.rs` → `mod.rs.bak`),
    inside the worktree; the returned suffix lets the caller confine that backup
    too (cpp#229 invariant, extended to the backup). The leading cluster (before
    the ``i``) must be ASCII letters — other no-arg short flags (`-n`, `-r`, …) —
    matching the pre-cpp#253 `-[A-Za-z]*i[A-Za-z]*` charset.

    cpp#274: the GNU LONG in-place form — ``--in-place`` (no backup) and
    ``--in-place=SUFFIX`` (backup suffix after ``=``; ``--in-place.bak`` is NOT
    valid GNU syntax, the long option takes its suffix only after ``=``) — is now
    recognized here too, so the worktree- and sole-`/dev/null`-confinement carves
    (`_sed_i_target_operands` → `sed_i_confined_to_worktree`) reach the long form
    exactly as they reach ``-i`` / ``-i<SUFFIX>``. This is LETHALITY-only: the
    long form is STILL absent from ``TIER3_PATTERNS`` (admission byte-identical —
    the command was already a policy default-deny, sed not being allow-listed);
    its terminality comes from the lethality-only verb pattern
    `_SED_INPLACE_LONG_FORM_FOR_LETHALITY` added to
    `_matches_proven_dangerous_lethality_verb`, the long-form twin of the short
    ``\bsed\s+(-\w*i|-i\w*)\b`` `TIER3_PATTERNS` entry.

    A ``*`` in the suffix is a GNU wildcard (each ``*`` is replaced by the
    filename, which can PROJECT the backup to an arbitrary path), so it
    disqualifies the token → fail closed (stays terminal). This is a LINEAR scan
    — no backtracking regex — so recognition stays bounded-time on pathological
    input (cpp#250 ReDoS lesson).
    """
    if len(tok) < 2 or tok[0] != "-":
        return None
    # cpp#274: GNU long in-place form. `--in-place` carries no backup; the suffix
    # is supplied ONLY after `=` (`--in-place=SUFFIX`). Checked before the short
    # cluster scan below, which rejects `--in-place` (leading `-` is not alpha).
    if tok == "--in-place":
        return ""
    if tok.startswith("--in-place="):
        suffix = tok[len("--in-place=") :]
        if "*" in suffix:
            return None
        return suffix
    idx = tok.find("i", 1)
    if idx == -1:
        return None
    lead = tok[1:idx]
    if lead and not (lead.isascii() and lead.isalpha()):
        return None
    suffix = tok[idx + 1 :]
    if "*" in suffix:
        return None
    return suffix


def _sed_i_target_operands(segment: str) -> tuple[list[str], str] | None:
    """The in-place FILE target operand(s) of a ``sed -i`` *segment* whose script
    is one or more write-free substitutions, paired with the backup SUFFIX (empty
    string for bare ``-i``; ``.bak``/``.orig``/… for the GNU attached-suffix forms
    ``-i.bak`` — cpp#253), or ``None`` (fail-closed — the caller keeps the segment,
    so it stays terminal) for every shape this carve must not touch (mika#2565,
    cpp#243). The suffix lets the caller confine the ``<file><SUFFIX>`` backup that
    the suffix forms write beside each target.

    The sed SCRIPT is one shlex argument regardless of its internal content
    (multiple `s///g` separated by `;`, escaped separators `\\/`, embedded
    `"…"`), and several ``-e``/``--expression`` scripts each contribute one such
    argument. shlex separates the script argument(s) from the FILE operands
    reliably; the file operands are then the non-option positionals that are NOT
    the (positional) script. The script content is NOT hand-parsed to find where
    it ends — every collected script is validated in full by
    `_sed_i_script_all_safe_subs` (substitutions only, no `w`/`W`/`r`/`R`/`e`).

    ``None`` when: the segment does not tokenize (``shlex`` raises); its leading
    word is not exactly ``sed`` (a path-qualified ``/bin/sed`` stays terminal);
    no short ``-i`` in-place flag is present; a script-FILE flag
    (``-f``/``--file``) is present (the external script cannot be inspected →
    fail closed); ANY collected script is not a pure-substitution script
    (`_sed_i_script_all_safe_subs`); or there is no file operand after the
    script(s).
    """
    try:
        tokens = shlex.split(segment, posix=True)
    except ValueError:
        return None
    if not tokens or tokens[0] != "sed":
        return None
    saw_in_place = False
    backup_suffix = ""  # GNU `-i<SUFFIX>` attached backup suffix (cpp#253)
    scripts: list[str] = []  # explicit `-e`/`--expression` script expressions
    positionals: list[str] = []
    end_of_opts = False
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if not end_of_opts and tok == "--":
            end_of_opts = True
            i += 1
            continue
        if not end_of_opts and tok.startswith("-") and tok != "-":
            # `-f`/`--file` name an EXTERNAL script file whose content is
            # unknowable — fail closed rather than admit an uninspectable script.
            if (
                tok in ("-f", "--file")
                or tok.startswith("--file=")
                or tok.startswith("-f")  # combined `-f<path>`
            ):
                return None
            # `-e`/`--expression` supply an INLINE script expression: separate
            # (`-e SCRIPT`), combined (`-eSCRIPT`), or `--expression=SCRIPT`.
            if tok in ("-e", "--expression"):
                i += 1
                if i >= n:
                    return None
                scripts.append(tokens[i])
                i += 1
                continue
            if tok.startswith("--expression="):
                scripts.append(tok[len("--expression=") :])
                i += 1
                continue
            if tok.startswith("-e") and len(tok) > 2:
                scripts.append(tok[2:])
                i += 1
                continue
            suffix = _sed_inplace_suffix(tok)
            if suffix is not None:
                saw_in_place = True
                backup_suffix = suffix
            i += 1
            continue
        positionals.append(tok)
        i += 1
    if not saw_in_place:
        return None
    if scripts:
        # `-e`/`--expression` present → every positional is a file operand.
        files = positionals
    else:
        # Bare form → the FIRST positional is the script, the rest are files.
        if not positionals:
            return None
        scripts = [positionals[0]]
        files = positionals[1:]
    if not files:  # need >= 1 file target
        return None
    if not all(_sed_i_script_all_safe_subs(scr) for scr in scripts):
        return None
    return files, backup_suffix


def _sed_i_target_confined(target: str, cwd: str) -> bool:
    """Whether a ``sed -i`` file *target* is a RELATIVE path resolving strictly
    inside the worktree ``cwd`` (mika#2565).

    Fail-CLOSED (``False`` — caller keeps the command terminal) for an ABSOLUTE
    path (`/etc/x`), a ``$``/``~``-rooted operand (`$HOME/x`, `~/x` — the SAME
    anti-respelling disqualifier the redirect/cp-mv/mkdir vetoes apply, since
    `is_within_project` does no shell expansion and would read `Path(cwd) /
    "$HOME/x"` as a contained same-named subdir), and — via `is_within_project`
    itself — any ``..`` traversal or outbound-symlink target, or a ``cwd`` that
    cannot be resolved.
    """
    if not target:
        return False
    if Path(target).is_absolute():
        return False
    if target.startswith("$") or target.startswith("~"):
        return False
    return is_within_project(target, cwd)


def _sed_i_edit_and_backup_confined(target: str, suffix: str, cwd: str) -> bool:
    """Whether a ``sed -i<suffix>`` edit is fully confined: the edited *target*
    AND — for the attached-suffix forms (`-i.bak`) — the ``<target><suffix>``
    backup file both resolve strictly inside the worktree ``cwd`` (cpp#253).

    GNU sed with a non-``*`` suffix writes the backup by APPENDING the suffix to
    the filename (`crates/…/mod.rs` → `crates/…/mod.rs.bak`), so the backup path
    is ``target + suffix``. A suffix that would project that backup out of the
    worktree (`.bak/../../etc/x`) is rejected by `_sed_i_target_confined` via
    `is_within_project` (fail-closed). Bare ``-i`` (empty suffix) writes no
    backup, so only the edited target is checked. (The ``*`` wildcard suffix
    never reaches here — `_SED_INPLACE_FLAG_RE` excludes it, so such a token is
    not recognized as in-place and the segment stays terminal.)
    """
    if not _sed_i_target_confined(target, cwd):
        return False
    if suffix and not _sed_i_target_confined(target + suffix, cwd):
        return False
    return True


def _sed_i_suffix_is_benign_backup(suffix: str) -> bool:
    """Whether a GNU ``-i<SUFFIX>`` backup suffix is a benign no-slash/no-``..``
    suffix that cannot project the backup onto an attacker-chosen path (cpp#271).

    GNU sed with a non-``*`` suffix writes the backup by APPENDING the suffix to
    the edited filename, so a suffix carrying a path separator (`../../etc/x`,
    `/tmp/x`) or a `..` component is a WRITE VECTOR and must disqualify the
    ``/dev/null`` carve below (fail-closed). The ``*`` wildcard is already
    excluded upstream by `_sed_inplace_suffix`. The empty suffix (bare ``-i``,
    no backup) is benign.
    """
    return "/" not in suffix and ".." not in suffix


# A shlex token that is actually a shell REDIRECT operator, not a sed file
# operand — `2>/dev/null`, `>out`, `>/etc/x`, `1>>log`, `2>&1`. `shlex.split`
# does not model redirects, so it mis-tokenizes these as positionals; the
# cpp#271 sole-`/dev/null` check filters them out before counting real file
# operands. Any genuine out-of-worktree redirect target is independently
# re-armed by `_denial_is_terminal`'s redirect/destination veto, which runs on
# the FULL command after this carve.
_SED_REDIRECT_TOKEN_RE = re.compile(r"^\d*[<>]")


def sed_i_confined_to_worktree(command: str, cwd: str) -> bool:
    """Whether *command*'s tier3-for-lethality danger is due SOLELY to
    ``sed -i`` substitution segment(s) whose EVERY file target resolves
    strictly inside the worktree ``cwd`` (mika#2565).

    Consulted ONLY by ``permissions._denial_is_terminal`` — the LETHALITY
    decision. Never touches admission (`is_tier3_dangerous`,
    `is_tier1_auto_approve`, YAML rules); the command stays refused either way.

    Mirrors `rm_confined_to_pilot_scratch` (cpp#213): each fully-confined
    ``sed -i`` segment is removed and the remainder re-checked with the
    unchanged `is_tier3_dangerous_for_lethality`, so every mixed/chained shape
    stays terminal without a per-shape carve — a `sed -i` chained with another
    destructive verb (`… && git reset --hard`), a mixed target list
    (`sed -i '…' a.rs /etc/passwd`), or a second unconfined danger all leave a
    proven-danger remainder that still fires. Returns ``False`` (stays terminal)
    when no segment was confined or the remainder is still proven-dangerous.

    cpp#271 — the cpp#203 x cpp#255 intersection. `/dev/null` is a kernel-owned
    inert sink: `sed -i` on it writes nothing durable, the sanction cpp#203
    (`_SED_I_DEVNULL_RE`) already grants the BARE `-i` form inside
    `is_tier3_dangerous_for_lethality`. cpp#203 covered only bare `-i`; this
    suffix parser (cpp#253/#255) covered the suffix forms only for WORKTREE
    targets — so `sed -i.bak … /dev/null` (pilot 94770602, mika#2624) fell
    between the two and stayed terminal. Here the cpp#255 suffix parser carries
    the cpp#203 `/dev/null` axis: when a segment's SOLE file target is
    `/dev/null`, it is inert regardless of the `-i` suffix form, PROVIDED the
    suffix is a benign no-slash/no-`..` backup suffix (GNU would write the
    backup as `/dev/null` + suffix, so a path-bearing suffix is a write vector
    and stays terminal, fail-closed). SOLE-target mirrors cpp#203's own
    constraint (`/dev/null` must be the only file operand), so a mixed list
    (`sed -i … /dev/null real.rs`) is byte-identical to pre-cpp#271: `/dev/null`
    is NOT treated inert there, so the per-target confinement below rejects it
    (absolute) and the segment stays terminal. cpp#203 (bare `-i` /dev/null) and
    cpp#255 (suffix + worktree target) behaviour are both unchanged — this only
    ADDS the sole-`/dev/null` x suffix intersection.

    cpp#274: the GNU LONG in-place form — `sed --in-place` / `--in-place=SUFFIX`
    — now joins the short `-i`/`-i<SUFFIX>` form in BOTH directions.
    `_sed_inplace_suffix` recognizes it (so this carve grants the long form the
    sole-`/dev/null` and worktree-target survivability exactly as the short
    form), while the lethality-only verb pattern
    `_SED_INPLACE_LONG_FORM_FOR_LETHALITY` makes an UNconfined long-form target
    (`/etc/passwd`, a `..` traversal) terminal — closing the pre-existing
    inconsistency where `sed --in-place … /etc/passwd` was denied but
    non-terminal while `sed -i.bak … /etc/passwd` was terminal. ADMISSION stays
    byte-identical (the long form is still absent from `TIER3_PATTERNS`; the
    command was already a policy default-deny either way).
    """
    survivors: list[str] = []
    carved = False
    for seg in _split_compound_command(command):
        result = _sed_i_target_operands(seg)
        if result is not None:
            targets, suffix = result
            # cpp#271: a segment whose SOLE sed-i target is the inert /dev/null
            # sink is survivable for any benign backup suffix — the cpp#203 axis
            # carried across the suffix forms. No cwd resolution: /dev/null is a
            # kernel device, never resolved on disk. shlex mis-tokenizes a shell
            # redirect (`2>/dev/null`, `>out`) as a positional, so those tokens
            # are filtered before the sole-target test; a real out-of-worktree
            # redirect target is re-armed by `_denial_is_terminal`'s redirect
            # veto on the FULL command after this carve (fail-safe).
            real_targets = [t for t in targets if not _SED_REDIRECT_TOKEN_RE.match(t)]
            if real_targets == ["/dev/null"] and _sed_i_suffix_is_benign_backup(
                suffix
            ):
                carved = True
                continue
            if all(
                _sed_i_edit_and_backup_confined(t, suffix, cwd) for t in targets
            ):
                carved = True
                continue
        survivors.append(seg)
    if not carved:
        return False
    return not is_tier3_dangerous_for_lethality("\n".join(survivors))


# ── cpp#230: the write destinations of a sed script ───────────────────────────
#
# `sed -i` is not the only way sed writes a file. The `w FILE` and `W FILE`
# commands and the `w FILE` flag of `s///` open FILE for writing, anywhere on
# disk. Before cpp#230 such a command was refused (sed is not admitted outside
# the two closed shapes `_is_safe_sed_print_only` / `_is_safe_sed_pure_
# substitution`, neither of which can carry a `w`) but NON-terminal, while
# `sed -i` on the same out-of-worktree path ended the session.
# `sed_write_destinations` reads those destinations so `permissions.
# _destination_veto_reason` can judge them like every other write destination,
# on the LETHALITY question only (admission byte-identical).
#
# The reader follows GNU sed 4.x, measured on 4.10:
#   * a `w`/`W` file name runs to the end of the line, `;` and `}` included
#     (`s/a/b/w out; p` creates `out; p`), and the blanks before it are optional
#     (`s/a/b/w1` creates `1`);
#   * the label of `:`, `b`, `t`, `T` ends at `;` or a blank (`:a;w F`,
#     `b e;w F` and `b x w F` all create F);
#   * the text of `a`, `i`, `c` runs to the end of the line, so `a w /etc/x`
#     appends text and writes nothing;
#   * blanks may sit before and between the flags of `s` (`s/a/b/ g w F`);
#   * in a regex (an address, the pattern of `s`) a bracket expression is one
#     unit, so the delimiter inside it does not close the regex: `s/[/]/w/`
#     replaces `/` with `w` and writes nothing. A leading `^` and then `]` are
#     literal, `\` is literal inside, and `[:`, `[.`, `[=` run to their `:]`,
#     `.]`, `=]`. The replacement and both fields of `y` have no brackets;
#   * sed opens every `w` file when it COMPILES the script, before running it and
#     even when compilation fails later (`b end;w br;:end` aborts on the label
#     and still creates `br;:end`), so a destination counts as soon as it is
#     written, whatever its address. The same holds across options: each `-e`
#     is compiled when getopt reads it, so `sed -e 'w F' --bogus` creates F
#     before rejecting the option;
#   * several `-e` expressions are joined by newlines; long options accept an
#     unambiguous prefix (`--expr=`); `-i` takes the rest of its option cluster
#     as its backup suffix (`-ie` is `-i` with suffix `e`, not `-i -e`).
#
# So the reader returns every destination compiled before the point where sed
# stops — a parse error in the script, a rejected option, `--help`/`--version`,
# or `--sandbox` (which refuses every LATER `w`). An empty result means "no
# proven destination": a read-only script, a script that fails before its first
# `w`, a `-f` script file (unknowable). A script this reader cannot parse
# proves only what came before the failure; a denial the classifier cannot
# prove stays survivable (`_denial_is_terminal` doctrine, cpp#205). So does a
# script whose shell word hides its text from shlex (`$'\x77 /etc/x'`,
# `"$C /etc/x"`): a declared residual, never a write the reader saw and dropped.
#
# The reader is one forward pass with no backtracking regex (cpp#250).

_SED_SHORT_FLAGS = frozenset("nrEsuzb")
_SED_LONG_OPTIONS: dict[str, str] = {
    # option name -> "required" | "optional" | "none" argument
    "expression": "required",
    "file": "required",
    "line-length": "required",
    "in-place": "optional",
    "quiet": "none",
    "silent": "none",
    "regexp-extended": "none",
    "separate": "none",
    "unbuffered": "none",
    "null-data": "none",
    "zero-terminated": "none",
    "binary": "none",
    "posix": "none",
    "debug": "none",
    "sandbox": "none",
    "follow-symlinks": "none",
    "help": "none",
    "version": "none",
}
# A shlex token that is a shell redirect rather than a sed operand: `2>/dev/null`
# (operator and target in one token) or a bare operator (`2>`, `>>`, `&>`) whose
# target is the NEXT token.
_SED_W_REDIRECT_RE = re.compile(r"^(?:\d*|&)(?:>>|>&|<&|>\||>|<)")
_SED_SIMPLE_COMMANDS = frozenset("=dDgGhHnNpPxzF")


def _sed_long_option(name: str) -> str | None:
    """The GNU long option *name* resolves to: exact, else the one option it is
    an unambiguous prefix of. ``None`` for an unknown or ambiguous name."""
    if name in _SED_LONG_OPTIONS:
        return name
    matches = [opt for opt in _SED_LONG_OPTIONS if opt.startswith(name)]
    return matches[0] if len(matches) == 1 else None


def _sed_bracket_end(s: str, i: int) -> int:
    """Index just past the bracket expression opened by ``s[i] == '['``, or -1
    when it is unterminated (GNU then reports an unterminated command)."""
    n = len(s)
    j = i + 1
    if j < n and s[j] == "^":
        j += 1
    if j < n and s[j] == "]":
        j += 1
    while j < n:
        ch = s[j]
        if ch == "[" and j + 1 < n and s[j + 1] in ":.=":
            close = s.find(s[j + 1] + "]", j + 2)
            if close < 0:
                return -1
            j = close + 2
            continue
        if ch == "]":
            return j + 1
        if ch == "\n":
            return -1
        j += 1
    return -1


def _sed_regex_end(s: str, i: int, delim: str) -> int:
    """Index just past the *delim* closing the regex that starts at *i*, or -1
    when it is unterminated. A backslash escapes the next character; a bracket
    expression is skipped whole."""
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\":
            i += 2
            continue
        if ch == delim:
            return i + 1
        if ch == "\n":
            return -1
        if ch == "[":
            i = _sed_bracket_end(s, i)
            if i < 0:
                return -1
            continue
        i += 1
    return -1


def _sed_address_end(s: str, i: int, *, second: bool) -> int:
    """Index past the address at *i* (``i`` itself when there is none), or -1
    on a malformed address. A *second* address also takes ``+N`` / ``~N``."""
    n = len(s)
    if i >= n:
        return i
    ch = s[i]
    if second and ch in "+~":
        j = i + 1
        while j < n and s[j].isdigit():
            j += 1
        return j if j > i + 1 else -1
    if ch.isdigit():
        while i < n and s[i].isdigit():
            i += 1
        if i < n and s[i] == "~":
            i += 1
            while i < n and s[i].isdigit():
                i += 1
        return i
    if ch == "$":
        return i + 1
    if ch == "/" or ch == "\\":
        if ch == "\\":
            if i + 1 >= n or s[i + 1] == "\n":
                return -1
            delim, start = s[i + 1], i + 2
        else:
            delim, start = "/", i + 1
        end = _sed_regex_end(s, start, delim)
        if end < 0:
            return -1
        while end < n and s[end] in "IM":
            end += 1
        return end
    return i


def _sed_delimited_end(s: str, i: int, *, regex_first: bool) -> int:
    """Index past the two delimiter-separated fields of an `s`/`y` command whose
    delimiter is ``s[i]``, or -1 when they are not both closed. With
    *regex_first* (`s`), the first field is a regex, read by `_sed_regex_end`."""
    n = len(s)
    if i >= n or s[i] in "\n\\":
        return -1
    delim = s[i]
    if regex_first:
        i = _sed_regex_end(s, i + 1, delim)
    else:
        i = _sed_plain_field_end(s, i + 1, delim)
    return -1 if i < 0 else _sed_plain_field_end(s, i, delim)


def _sed_plain_field_end(s: str, i: int, delim: str) -> int:
    """Index just past the *delim* closing a field with no bracket expressions
    (a replacement, a field of `y`), or -1. A backslash escapes the next
    character, a newline included."""
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\":
            i += 2
            continue
        i += 1
        if ch == delim:
            return i
    return -1


def _sed_line_end(s: str, i: int) -> int:
    end = s.find("\n", i)
    return len(s) if end < 0 else end


def _sed_skip_blanks(s: str, i: int) -> int:
    while i < len(s) and s[i] in " \t":
        i += 1
    return i


def _sed_label_end(s: str, i: int) -> int:
    """GNU ends a label (`:`, `b`, `t`, `T`, and `v`'s version) at `;` or a
    blank too, not only at the end of the line."""
    while i < len(s) and s[i] not in "; \t\n":
        i += 1
    return i


def _sed_script_write_targets(script: str) -> list[str]:
    """Every file the sed *script* opens for writing (`w`/`W` commands and the
    `w` flag of `s`), in order. Where the script stops parsing, the files opened
    before that point are returned: GNU has already opened them."""
    s = script
    n = len(s)
    out: list[str] = []
    i = 0
    while True:
        while i < n and s[i] in " \t\n;":
            i += 1
        if i >= n:
            return out
        start = i
        i = _sed_address_end(s, i, second=False)
        if i < 0:
            return out
        if i > start:
            i = _sed_skip_blanks(s, i)
            if i < n and s[i] == ",":
                after = _sed_skip_blanks(s, i + 1)
                i = _sed_address_end(s, after, second=True)
                if i <= after:
                    return out
        i = _sed_skip_blanks(s, i)
        while i < n and s[i] == "!":
            i = _sed_skip_blanks(s, i + 1)
        if i >= n:
            return out
        cmd = s[i]
        i += 1
        if cmd in "{}":
            continue
        if cmd == "#":
            i = _sed_line_end(s, i)
            continue
        if cmd in ":btTv":
            i = _sed_skip_blanks(s, i)
            end = _sed_label_end(s, i)
            if cmd == ":" and end == i:
                return out
            i = end
            continue
        if cmd in "aic":
            i = _sed_skip_blanks(s, i)
            if i < n and s[i] == "\\":
                i += 1
                if i < n and s[i] == "\n":
                    i += 1
            while i < n and s[i] != "\n":
                i += 2 if s[i] == "\\" else 1
            continue
        if cmd in "rRe":
            i = _sed_line_end(s, i)
            continue
        if cmd in "wW":
            i = _sed_skip_blanks(s, i)
            end = _sed_line_end(s, i)
            if end > i:
                out.append(s[i:end])
            i = end
            continue
        if cmd in "sy":
            i = _sed_delimited_end(s, i, regex_first=cmd == "s")
            if i < 0:
                return out
            if cmd == "s":
                i = _sed_skip_blanks(s, i)
                while i < n and (s[i] in "gpeiImM" or s[i].isdigit()):
                    i = _sed_skip_blanks(s, i + 1)
                if i < n and s[i] == "w":
                    i = _sed_skip_blanks(s, i + 1)
                    end = _sed_line_end(s, i)
                    if end > i:
                        out.append(s[i:end])
                    i = end
                    continue
        elif cmd in "lLqQ":
            i = _sed_skip_blanks(s, i)
            while i < n and s[i].isdigit():
                i += 1
        elif cmd not in _SED_SIMPLE_COMMANDS:
            return out
        i = _sed_skip_blanks(s, i)
        if i < n and s[i] not in ";\n}#":
            return out


def sed_write_destinations(segment: str) -> list[str]:
    """The files a ``sed`` *segment* opens for writing through a `w`/`W` command
    or an `s///w` flag (cpp#230), as the literal names in the script. Empty when
    none is proven — see the block comment above for every case that maps there.

    The leading word must be ``sed`` or a path whose base name is ``sed``. A
    prefix (`env`, `VAR=`, `xargs`, a subshell) is not read: a declared residual
    that keeps HEAD's verdict.
    """
    try:
        tokens = shlex.split(segment, posix=True)
    except ValueError:
        return []
    if not tokens or os.path.basename(tokens[0]) != "sed":
        return []
    scripts: list[str] = []
    positionals: list[str] = []
    has_script_file = False
    end_of_opts = False

    def compiled() -> list[str]:
        # sed stops here; the `-e` scripts read so far are already compiled.
        return _sed_script_write_targets("\n".join(scripts)) if scripts else []

    i, n = 1, len(tokens)
    while i < n:
        tok = tokens[i]
        i += 1
        if _SED_W_REDIRECT_RE.match(tok):
            if _SED_W_REDIRECT_RE.fullmatch(tok):
                i += 1  # a bare operator: its target is the next token
            continue
        if end_of_opts or tok == "-" or not tok.startswith("-"):
            positionals.append(tok)
            continue
        if tok == "--":
            end_of_opts = True
            continue
        if tok.startswith("--"):
            name, eq, value = tok[2:].partition("=")
            opt = _sed_long_option(name)
            if opt is None or opt in ("help", "version", "sandbox"):
                # rejected or exiting, or every later `w` refused
                return compiled()
            kind = _SED_LONG_OPTIONS[opt]
            if kind == "none" and eq:
                return compiled()
            if kind == "required" and not eq:
                if i >= n:
                    return compiled()
                value = tokens[i]
                i += 1
            if opt == "expression":
                scripts.append(value)
            elif opt == "file":
                has_script_file = True
            continue
        for k in range(1, len(tok)):
            ch = tok[k]
            if ch in _SED_SHORT_FLAGS:
                continue
            if ch == "i":
                break  # the rest of the cluster is the backup suffix
            if ch in "efl":
                value = tok[k + 1 :]
                if not value:
                    if i >= n:
                        return compiled()
                    value = tokens[i]
                    i += 1
                if ch == "e":
                    scripts.append(value)
                elif ch == "f":
                    has_script_file = True
                break
            return compiled()  # an option GNU rejects
    if not scripts and not has_script_file and positionals:
        scripts = [positionals[0]]
    return compiled()


def _blank_heredoc_bodies(command: str) -> str:
    """*command* with every heredoc BODY line emptied (cpp#230). Bash feeds a body
    to the reading process as data and never runs a body line as a command,
    quoted delimiter or not, so a body line such as ``sed 'w /etc/x' f`` (a
    commit message quoting a repro) must not be read as a sed segment. Command
    lines, openers and terminators are kept; an unterminated heredoc is body to
    the end, as bash reads it. Line count is preserved. Openers are read by the
    cpp#241 scanner (`_scan_command_line_for_heredocs`)."""
    lines = command.split("\n")
    out = list(lines)
    pending: list[tuple[str, bool, bool]] = []
    for idx, line in enumerate(lines):
        if not pending:
            pending.extend(_scan_command_line_for_heredocs(line))
            continue
        delim, _no_expansion, dash = pending[0]
        if (line.lstrip("\t") if dash else line) == delim:
            pending.pop(0)
            continue
        out[idx] = ""
    return "\n".join(out)


# ── cpp#237: a read-only WAIT-LOOP script is not on its own session-fatal ──────
#
# mika#2105 (pilot e1a6c78b, 2026-09-29T15:13:20Z) died TERMINAL on a pure
# read-only wait-loop:
#
#   sh -c 'n=0; while [ $n -lt 55 ]; do if [ -f .pilot-scratch/measures.txt ];
#          then cat .pilot-scratch/measures.txt; exit 0; fi; sleep 10;
#          n=$((n+1)); done; du -sm target; tail -1 .pilot-scratch/cold0.log'
#
# The ONLY terminal cause (proven at source on HEAD c136814) is the `\bsh\s+-c\b`
# entry of `TIER3_PATTERNS` — one of the verb patterns in
# `_TIER3_VERB_PATTERNS_FOR_LETHALITY`, so `is_tier3_dangerous_for_lethality`
# returns True and `_denial_is_terminal` returns True at its first gate. NOT the
# arithmetic `$((n+1))` (single-quoted, never reaches a redirect scanner; it is
# not a `$(` command substitution to any lethality mask), NOT `du`/`cat`/`tail`,
# NOT a `while`/`done`/`;` token, NOT any redirect (there is none). The `sh -c`
# verb is lethal because a wrapper CAN smuggle anything — but under cpp#205
# (terminal reserved to PROVEN danger) the danger of `sh -c` is exactly the
# danger of the SCRIPT it wraps. When that script is a read-only wait-loop whose
# every command is read-only and every file target is worktree-relative, there
# is no proven danger, so the denial must not be terminal.
#
# LETHALITY ONLY, admission byte-identical. This is the exact sibling of the
# cpp#213 rm/.pilot-scratch and mika#2565 sed-i carves: consulted ONLY by
# `permissions._denial_is_terminal`, never by `is_tier3_dangerous` /
# `is_tier1_auto_approve` / any YAML rule / `is_tier3_dangerous_for_lethality`
# itself. The command STAYS refused (`sh -c` is still tier3-dangerous for the
# REFUSAL and is never tier1-auto-approved); only `_denial_is_terminal` flips
# True→False, so the pilot survives and adapts (reach for a native tool / a
# scratch-file poll) instead of the run being killed.
#
# Recognition is PURELY LEXICAL (no cwd, no filesystem, no `Path.resolve()`) —
# the same load-bearing choice `is_tier3_dangerous_for_lethality` and
# `_is_sanctioned_tmp_scratch` document: the script is DENIED and never executes,
# so this decides only whether an already-refused command's refusal is fatal.
# The recognizer is FAIL-CLOSED on every ambiguity: any command word outside the
# read-only allowlist (`curl`, `wget`, `rm`, `eval`, `cp`, `mv`, `tee`, `dd`, a
# nested `sh`/`bash`, …), any command substitution (`` ` ``, `$(cmd)`, `${ …; }`
# funsub, `$'…'`), any pipe/background/subshell/redirect metacharacter
# (`| & < > ( )`), any absolute / `..` / `~` / dangerous-env-var (`$HOME`,
# `$OLDPWD`, `$PWD`, …) file operand, or any unbalanced quote makes it return
# False and the `sh -c` verb keeps the denial TERMINAL. Arithmetic `$((…))` with
# no nested `$` is inert and is blanked before the substitution check, so a
# counter increment (`n=$((n+1))`) is allowed while `$(( $(cmd) ))` (a real
# command substitution smuggled inside arithmetic) survives the blank and is
# rejected by the `$(`-remains check.

# Command words that only READ or are inert — safe as the leading word of a
# simple command inside a recognized wait-loop. No writer, no network, no
# exec/eval, no `sh`/`bash` wrapper. `[`/`test` are the POSIX condition builtins.
_WAITLOOP_READONLY_CMDS: frozenset[str] = frozenset(
    {
        "[",
        "test",
        "cat",
        "head",
        "tail",
        "du",
        "ls",
        "wc",
        "sleep",
        "exit",
        ":",
        "true",
        "false",
        "echo",
        "printf",
        "grep",
        "stat",
        "dirname",
        "basename",
    }
)

# Shell keywords that STRUCTURE a loop/conditional — not commands.
_WAITLOOP_KEYWORDS: frozenset[str] = frozenset(
    {"while", "until", "for", "do", "done", "if", "then", "elif", "else", "fi", "in"}
)

# Environment variables whose expansion names a path OUTSIDE the worktree (or
# rewrites word-splitting/lookup) — a `$HOME`/`$OLDPWD`/… file operand is not a
# worktree-relative target, so it disqualifies the read-only recognition.
_WAITLOOP_DANGEROUS_VARS: frozenset[str] = frozenset(
    {"HOME", "OLDPWD", "PWD", "IFS", "PATH", "ENV", "BASH_ENV", "CDPATH", "TMPDIR"}
)

# `sh -c '<script>'` / `bash -c "<script>"` wrapper: the whole command is the
# wrapper and a single quoted script argument, nothing after the closing quote.
_WAITLOOP_SH_C_WRAPPER_RE = re.compile(
    r"^\s*(?:sh|bash)\s+-c\s+(['\"])(?P<body>.*)\1\s*$", re.DOTALL
)
_WAITLOOP_SH_C_PREFIX_RE = re.compile(r"^\s*(?:sh|bash)\s+-c\b")

# Arithmetic expansion `$((…))` whose interior carries NO `$`/backtick — inert
# integer arithmetic, blanked to `0` before the command-substitution check so a
# loop counter (`n=$((n+1))`) is allowed. An interior `$` (a command
# substitution smuggled inside arithmetic, `$(( $(cmd) ))`) does NOT match, so
# the residual `$(` is caught by the reject below (fail-closed).
_WAITLOOP_ARITH_RE = re.compile(r"\$\(\((?:[^()$`]|\([^()$`]*\))*\)\)")

_WAITLOOP_ASSIGN_RE = re.compile(r"^[A-Za-z_]\w*=")
_WAITLOOP_LOOP_KEYWORD_RE = re.compile(r"\b(?:while|until|for)\b")


def _waitloop_operand_is_safe(tok: str) -> bool:
    """Whether *tok* is a safe operand inside a recognized read-only wait-loop:
    a flag, the `[`/`]` test brackets, or a WORKTREE-RELATIVE literal — never an
    absolute / `..` / `~` / dangerous-env-var path. Purely lexical."""
    if tok in ("[", "]"):
        return True
    if tok.startswith("-"):  # a flag (`-f`, `-lt`, `-sm`, `-1`, `-n`, `--`)
        return True
    if tok.startswith("/") or tok.startswith("~"):
        return False
    if ".." in tok:
        return False
    if "$" in tok:
        # Only bare parameter expansions `$name` / `${name}` survive here (`$(`,
        # backtick, `$'`, funsub are already globally rejected upstream). A bare
        # `$` with no identifier, or a reference to a dangerous env var, fails.
        if re.search(r"\$(?![A-Za-z_{])", tok):
            return False
        for name in re.findall(r"\$\{?([A-Za-z_]\w*)", tok):
            if name in _WAITLOOP_DANGEROUS_VARS:
                return False
    return True


def _waitloop_statement_is_readonly(statement: str) -> bool:
    """Whether one `;`/newline-separated statement is a read-only simple command
    (optionally led by loop/conditional keywords or variable assignments), or a
    `for NAME in <safe list>` head. Fail-closed on any tokenization error."""
    try:
        toks = shlex.split(statement)
    except ValueError:
        return False
    i = 0
    while i < len(toks) and toks[i] in _WAITLOOP_KEYWORDS:
        kw = toks[i]
        i += 1
        if kw == "for":
            # `for NAME in <list>` — skip the loop variable and `in`; every
            # remaining token is an iteration operand, with no command word.
            if i < len(toks):
                i += 1  # loop variable name
            if i < len(toks) and toks[i] == "in":
                i += 1
            return all(_waitloop_operand_is_safe(t) for t in toks[i:])
    if i >= len(toks):
        return True  # keywords only (`fi`, `done`, `else`) or empty
    # Leading `NAME=value` assignment prefixes (the command word, if any, follows).
    while i < len(toks) and _WAITLOOP_ASSIGN_RE.match(toks[i]):
        if not _waitloop_operand_is_safe(toks[i].split("=", 1)[1]):
            return False
        i += 1
    if i >= len(toks):
        return True  # a pure assignment statement (`n=0`)
    if toks[i] not in _WAITLOOP_READONLY_CMDS:
        return False
    return all(_waitloop_operand_is_safe(t) for t in toks[i + 1 :])


def _waitloop_split_statements(script: str) -> list[str] | None:
    """Quote-aware split of *script* on unquoted `;` / newline. ``None`` on an
    unbalanced quote (fail-closed)."""
    out: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    for ch in script:
        if quote is not None:
            cur.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            cur.append(ch)
        elif ch in ";\n":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if quote is not None:
        return None
    out.append("".join(cur))
    return out


def is_readonly_waitloop_script(command: str) -> bool:
    """Whether *command*'s tier3-for-lethality danger is due SOLELY to being a
    read-only WAIT-LOOP script — a `while`/`until`/`for` loop (optionally wrapped
    in a single `sh -c`/`bash -c`), composed only of read-only commands
    (`[`/`test`, `cat`, `head`, `tail`, `du`, `ls`, `wc`, `sleep`, `exit`, `:`,
    `true`, `false`, `echo`, `printf`, `grep`, …), inert arithmetic (`$((…))`),
    and worktree-relative file operands (cpp#237).

    Consulted ONLY by ``permissions._denial_is_terminal`` — the LETHALITY
    decision. Never touches admission (`is_tier3_dangerous`,
    `is_tier1_auto_approve`, YAML rules, `is_tier3_dangerous_for_lethality`); the
    command stays refused either way. Purely lexical, fail-closed on any
    ambiguity — see the block comment above. Returns ``False`` (stays terminal)
    for anything that is not provably a self-contained read-only wait-loop."""
    if not isinstance(command, str) or not command:
        return False
    m = _WAITLOOP_SH_C_WRAPPER_RE.match(command)
    if m is not None:
        script = m.group("body")
    elif _WAITLOOP_SH_C_PREFIX_RE.match(command):
        # A `sh -c`/`bash -c` wrapper we cannot cleanly unwrap (unbalanced /
        # trailing tokens) → fail closed.
        return False
    else:
        script = command
    # Global rejects: any command substitution or unquotable expansion.
    if "`" in script or "$'" in script or re.search(r"\$\{[\s|]", script):
        return False
    blanked = _WAITLOOP_ARITH_RE.sub("0", script)
    if "$(" in blanked:  # a command substitution (arithmetic already blanked)
        return False
    # Global rejects: any pipe / background / subshell / redirect metacharacter.
    if any(ch in blanked for ch in "|&<>()"):
        return False
    # Must actually BE a loop — a bare `sh -c 'cat x'` is out of scope.
    if not _WAITLOOP_LOOP_KEYWORD_RE.search(blanked):
        return False
    statements = _waitloop_split_statements(blanked)
    if statements is None:
        return False
    saw_do = saw_done = False
    for stmt in statements:
        toks = stmt.split()
        if "do" in toks:
            saw_do = True
        if "done" in toks:
            saw_done = True
        if not _waitloop_statement_is_readonly(stmt):
            return False
    return saw_do and saw_done


# ── cpp#252: a read-only process substitution is not on its own session-fatal ──
#
# mika#2252 (pilot #2252, 5cfd4bc8, 2026-09-30T13:52:26.824Z) died TERMINAL on a
# pure read-only comparison:
#
#   diff <(git show HEAD:crates/mika-agent/src/tools/pr_merge_with_gate.rs)
#     .pilot-scratch/pr_merge_with_gate.rs.orig >/dev/null 2>&1;
#     echo "--- vérification que la restauration est complète ---"; cargo t
#
# The ONLY terminal cause (proven at source on HEAD 216033d) is the `<\(` entry
# of `TIER3_PATTERNS` (`:229`) — one of the verb patterns in
# `_TIER3_VERB_PATTERNS_FOR_LETHALITY`, so `is_tier3_dangerous_for_lethality`
# returns True and `_denial_is_terminal` returns True at its first gate. NOT the
# `>/dev/null` redirect (stripped by `_STDOUT_DEVNULL_RE` before the pattern
# check), NOT `diff`/`echo`/`cargo t`, NOT the `2>&1` fd-dup. A `<( … )` process
# substitution is lethal because its interior CAN smuggle anything — but under
# cpp#205 (terminal reserved to PROVEN danger) the danger of `<( CMD … )` is
# exactly the danger of CMD. When every process substitution in the command is a
# READ-ONLY input substitution `<( CMD … )` whose interior CMD's leading word is
# in a CLOSED read list, there is no proven danger, so the denial must not be
# terminal.
#
# CLOSED READ LIST (MPC-ratified 2026-09-30): `git show`, `git diff`, `cat`,
# `printf`. `git show`/`git diff` read a blob/tree; `cat` reads a file; `printf`
# formats a string — none writes, networks, execs, or wraps a shell. `echo` is
# NOT admitted (the ticket draft listed it; MPC dropped it). Any `>( … )` OUTPUT
# process substitution, any `<( … )` whose interior leading word is outside the
# list (`<(curl …)`, `<(bash …)`, `<(sh -c …)`, `<(eval …)`, `<(rm …)`,
# `<(python3 …)`), any command substitution (`` ` ``/`$(`), and any
# nested/unbalanced substitution keep the denial TERMINAL (fail-closed).
#
# LETHALITY ONLY, admission byte-identical. Exact sibling of the cpp#213
# rm/.pilot-scratch, mika#2565 sed-i, and cpp#237 wait-loop carves: consulted
# ONLY by `permissions._denial_is_terminal`, never by `is_tier3_dangerous` /
# `is_tier1_auto_approve` / any YAML rule / `is_tier3_dangerous_for_lethality`
# itself. The command STAYS refused (`<(` is still tier3-dangerous for the
# REFUSAL and is never tier1-auto-approved); only `_denial_is_terminal` flips
# True→False, so the pilot survives and adapts (reach for a native tool)
# instead of the run being killed.
#
# Mechanism mirrors cpp#213/#2565: each ADMITTED `<( … )` span is blanked and the
# remainder is re-checked with the unchanged `is_tier3_dangerous_for_lethality`,
# so any OTHER proven-danger cause — a chained destructive verb
# (`diff <(cat a) b && rm -rf /`), a second unadmitted substitution — still
# returns True there and stays terminal. A real out-of-worktree REDIRECT
# (`diff <(git show HEAD:x) a > /etc/passwd`) survives the re-check (cpp#205
# dropped the bare-`>` catch-all from the lethality verb set) but is re-armed by
# `_denial_is_terminal`'s redirect/destination vetoes on the FULL command, so it
# stays terminal too. `>/dev/null` (and any worktree-relative target) passes
# those vetoes and stays survivable.
#
# Recognition is PURELY LEXICAL (no cwd, no filesystem) and LINEAR — a single
# left-to-right scan and one negated-char-class fullmatch per interior, NO
# nested-quantifier regex (the cpp#250 ReDoS lesson). Fail-CLOSED on every
# ambiguity: any unbalanced quote/paren, any command substitution, any `>( … )`,
# or any interior outside the closed list makes it return False and the `<(`
# verb keeps the denial TERMINAL.

# The interior of an admitted `<( CMD … )`: a closed-list read verb as the
# leading word, followed only by argument characters that cannot chain, redirect,
# substitute, or open a nested process substitution (`;`, `|`, `&`, `<`, `>`,
# `(`, `)`, `$`, backtick, newline are all excluded). Single negated-char-class
# star — linear, no catastrophic backtracking. Matched against the STRIPPED
# interior with `fullmatch`.
_PROCSUB_READ_INTERIOR_RE = re.compile(
    r"(?:git[ \t]+show|git[ \t]+diff|cat|printf)(?:[ \t][^;|&<>()$`\n]*)?"
)


def _readonly_procsub_masked(command: str) -> str | None:
    """*command* with every TOP-level admitted `<( CMD … )` read-only process
    substitution blanked to spaces (length-preserving), or ``None`` (fail-closed)
    when the command carries ANY process/command substitution this carve must not
    admit — a `>( … )` output substitution, a `<( … )` whose interior leading
    word is outside the closed READ list {git show, git diff, cat, printf}, a
    command substitution (`` ` ``/`$(`), or a nested/unbalanced/unterminated
    substitution or quote.

    Purely lexical, single left-to-right pass. Returns ``None`` when no admitted
    `<( … )` was found at all (nothing to carve). A `<(`/`>(`/`` ` ``/`$(` inside
    a single- or double-quoted region is literal DATA, not a substitution, and is
    skipped over (never blanked) — consistent with `is_tier3_dangerous_for_
    lethality`, which quote-masks `<`/`>` before its own pattern check."""
    out = list(command)
    i, n = 0, len(command)
    found = False
    while i < n:
        ch = command[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            j = command.find("'", i + 1)
            if j == -1:
                return None  # unbalanced single quote
            i = j + 1
            continue
        if ch == '"':
            j = i + 1
            while j < n:
                c = command[j]
                if c == "\\" and j + 1 < n:
                    j += 2
                    continue
                if c == "`" or (c == "$" and j + 1 < n and command[j + 1] == "("):
                    return None  # command substitution inside "…" — fail closed
                if c == '"':
                    break
                j += 1
            if j >= n:
                return None  # unbalanced double quote
            i = j + 1
            continue
        if ch == "`":
            return None  # backtick command substitution — fail closed
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            return None  # $( … ) command substitution — fail closed
        if ch == ">" and i + 1 < n and command[i + 1] == "(":
            return None  # >( … ) OUTPUT process substitution — stays terminal
        if ch == "<" and i + 1 < n and command[i + 1] == "(":
            k = _procsub_close_index(command, i + 2)
            if k is None:
                return None  # unbalanced <( … )
            if _PROCSUB_READ_INTERIOR_RE.fullmatch(command[i + 2 : k].strip()) is None:
                return None  # interior outside the closed read list
            for p in range(i, k + 1):
                out[p] = " "
            found = True
            i = k + 1
            continue
        i += 1
    if not found:
        return None
    return "".join(out)


def _procsub_close_index(command: str, start: int) -> int | None:
    """Index of the `)` that closes a `<(` whose interior begins at *start*, or
    ``None`` (fail-closed) if it is unbalanced or unterminated. Tracks nested
    parens and skips quoted regions so a `)` inside a quote does not close the
    substitution early. Linear."""
    depth = 1
    k, n = start, len(command)
    while k < n:
        c = command[k]
        if c == "\\" and k + 1 < n:
            k += 2
            continue
        if c == "'":
            e = command.find("'", k + 1)
            if e == -1:
                return None
            k = e + 1
            continue
        if c == '"':
            e = k + 1
            while e < n:
                if command[e] == "\\" and e + 1 < n:
                    e += 2
                    continue
                if command[e] == '"':
                    break
                e += 1
            if e >= n:
                return None
            k = e + 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return k
        k += 1
    return None


def readonly_procsub_survivable(command: str) -> bool:
    """Whether *command*'s tier3-for-lethality danger is due SOLELY to admitted
    read-only `<( CMD … )` process substitutions (cpp#252).

    Consulted ONLY by ``permissions._denial_is_terminal`` — the LETHALITY
    decision. Never touches admission (`is_tier3_dangerous`,
    `is_tier1_auto_approve`, YAML rules, `is_tier3_dangerous_for_lethality`); the
    command stays refused either way. Purely lexical, fail-closed on any
    ambiguity. Returns ``False`` (stays terminal) when no admitted `<( … )` was
    found, when any substitution is outside the closed READ list or is an output
    `>( … )`, or when the command has ANOTHER proven-danger cause after the
    admitted substitutions are removed."""
    if not isinstance(command, str) or not command:
        return False
    masked = _readonly_procsub_masked(command)
    if masked is None:
        return False
    return not is_tier3_dangerous_for_lethality(masked)
