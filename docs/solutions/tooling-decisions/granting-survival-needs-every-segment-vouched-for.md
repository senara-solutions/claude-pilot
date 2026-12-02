---
title: "Granting survival to a refusal needs every segment vouched for, not only the vetoed destinations"
date: 2026-12-01
last_updated: 2026-12-01
module: claude_pilot.permissions
component: permission-classifier
problem_type: design_decision
category: tooling-decisions
severity: high
tags: [permissions, lethality, destination-veto, control-plane, containment, symlink, mv, cd, fail-closed, claude-pilot-323, claude-pilot-280, claude-pilot-273, claude-pilot-42]
applies_when: "carving a survivable exception out of a terminal refusal class on the strength of a containment proof"
---

# Granting survival needs every segment vouched for

## Context

cpp#323 (form A, operator decision of 2026-12-01, lethality only) made a
destination veto survivable when every vetoed destination is contained in the
worktree and lies on the cpp#42 control plane. Two pilots had died restoring
their own `skills/bundled/_shared/dispatch-lib.sh` (a file of the mika
repository, where those pilots worked) from their `.pilot-scratch/` run
directory.

The first version proved containment over the vetoed destinations only: it
re-ran the three veto walks (`_destination_veto_reason`,
`_redirect_destination_veto_reason`, `_sed_write_veto_reason`) with the
control-plane check switched off, and spared the refusal when none of them
returned a reason. That already avoided the first trap, deciding on the text of
the first reason (`cp a .claude/x && cp b esc/y` returns the control-plane
reason although its second segment escapes).

Code review then reproduced four commands, all terminal on `main`, that this
version made survivable while a write left the worktree:

- `mv esc/passwd skills/bundled/x`, where `esc` is a symlink out. A `mv`
  deletes its source. The cpp#280 helper `_mv_has_escaping_source` is lexical
  and reads a clean relative source as contained without resolving it.
- `ln -s /etc .claude/l && cp b .claude/l/y`. The path is resolved before the
  command runs, when `.claude/l` does not exist yet, so it reads as contained.
- `cd /etc && cp a .claude/x`. Every relative destination is resolved against
  the worktree; a change of directory voids that.
- `cp a .claude/x; tee /etc/x < f`. The walks see only the writes they model.
  `tee`, `touch`, `install` and `curl -o` are invisible to them.

## Guidance

**A carve that makes a refusal LESS lethal must vouch for the whole command,
not only for what the veto walks can see.** A containment proof over the
vetoed destinations answers "is what we refused contained?". Survival needs
"is everything this command would do contained?", and the walks are blind to
part of it. In `_dest_veto_is_contained_control_plane_only`, the benefit is
withheld when:

- any `mv` source does not parse, is rooted at `$` or `~`, or has a parent
  directory that does not resolve inside the worktree (`mv` moves the last
  component itself without following it, so the parent is the right thing to
  resolve);
- the command creates a link anywhere (`tier1._command_creates_link`, the
  guard cpp#273 already used for its own carve);
- a segment changes directory (`cd`, `pushd`, `popd`);
- a segment is neither a modelled write (`_segment_write_kind`, or a sed `w`)
  nor one tier1 reads as safe (`_is_safe_sub_command`).

Each of these makes the predicate return `False`, which keeps the refusal
terminal. None of them changes admission: the predicate is consulted only once
a veto has already refused the command.

**Resolving in the granting direction is admissible only because the write is
refused anyway.** cpp#143 warns against resolving symlinks to grant an
exemption, because the filesystem can change between decision and execution.
Here the exemption is lethality only: the command never runs, so a symlink
swapped after the decision cannot turn the refusal into a write. Without that
property, this design would be wrong.

**An unmodelled writer alone was already survivable on `main`** (the residual
gap named in the doctrine block above `_denial_is_terminal`). The rule above
does not close that gap; it only stops a control-plane write from lending its
survival to a writer next to it.

## Prevention

The negatives are pinned in
`tests/test_cpp323_control_plane_dest_veto_survivable.py` (`TERMINAL_ADMISSION`
and `TERMINAL_REFUSAL`), one per class above, with the admission of each
command frozen to its `main` value. A future carve of the same kind should
start from that list: for each class, ask what the command does that the
walks cannot see.

## Related

- [a refusal and its lethality are two decisions](./a-refusal-and-its-lethality-are-two-decisions-not-one.md)
- [a syntactic classifier cannot prove a target is safe](./a-syntactic-classifier-cannot-prove-a-target-is-safe-prove-it-outside.md)
- [a destructive verb under a designated scratch prefix need not be lethal](./a-destructive-verb-under-a-designated-scratch-prefix-need-not-be-lethal.md)
