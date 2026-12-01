"""cpp#323 : un dest-veto sur le plan de contrôle, DANS le worktree, est survivable.

Forme A, décision de l'opérateur du 2026-12-01, **létalité seule** :

* un refus de destination dont TOUTES les destinations refusées sont contenues
  dans le worktree ET sur le plan de contrôle (liste cpp#42) devient un refus
  survivable : le refus reste entier, la session continue ;
* une seule destination hors du worktree, ou non prouvée contenue, rend tout le
  refus terminal, comme avant ;
* rien de neuf n'est admis : la décision d'admission de chaque commande de ce
  module est figée à sa valeur de `main` (AC4).

Deux vols de même forme sont morts sur la commande d'AC1 (2026-11-07, tour 54 ;
2026-10-15, après 107 tours) : le pilote recopiait sa propre version de
`skills/bundled/_shared/dispatch-lib.sh` depuis `.pilot-scratch/`.

Le piège qu'AC2 nomme : `_destination_veto_reason` rend la PREMIÈRE raison
trouvée. Sur `cp a .claude/x && cp b esc/y` elle rend la raison du plan de
contrôle, alors que le second segment sort du worktree par un lien symbolique.
La létalité ne se décide donc jamais sur le texte de la raison : les tests du
composé mixte, dans les deux ordres et sur les deux chemins, le fixent.
"""

from __future__ import annotations

import asyncio
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from claude_pilot import agent as agent_module
from claude_pilot import permissions as permissions_module
from claude_pilot.guardrails import SessionGuardrails
from claude_pilot.permissions import (
    _bash_allow_is_chain_safe,
    _denial_is_terminal,
    _destination_veto_reason,
    create_permission_handler,
)
from claude_pilot.policy import evaluate, load_policy
from claude_pilot.types import GUARDRAIL_DEFAULTS

_BUNDLED_POLICY = (
    Path(__file__).parent.parent / "src" / "claude_pilot" / "policies" / "permissions.yaml"
)
_POLICY = load_policy(_BUNDLED_POLICY)

# La commande des deux vols (AC1), mot pour mot.
AC1 = "cp .pilot-scratch/dispatch-lib.sh skills/bundled/_shared/dispatch-lib.sh"
# La même écriture, composée derrière une étiquette : la politique la refuse
# par défaut, donc elle passe par le chemin de REFUS (`_denial_is_terminal`)
# au lieu du chemin d'admission.
AC1_REFUSAL_PATH = f'echo "go"; {AC1}'

AC1_MESSAGE = (
    "destination 'skills/bundled/_shared/dispatch-lib.sh' is on the agent "
    "control plane (cpp#42 denylist)"
)

# Autres écritures contenues sur le plan de contrôle, sur les deux chemins.
SURVIVABLE_ADMISSION = (
    AC1,
    "cp .pilot-scratch/a .claude/commands/x.md",
    "cp a .git/hooks/pre-commit",
    "cp -t .claude a b",
    "mkdir -p skills/bundled/x",
    "mv .pilot-scratch/a skills/bundled/x",
)
SURVIVABLE_REFUSAL = (
    AC1_REFUSAL_PATH,
    "echo hi > .claude/x",
    "cat a > skills/bundled/x",
    "sed -n 'w .claude/x' f",
)

# AC3 : chaque négatif reste terminal. Le libellé dit la classe.
TERMINAL_ADMISSION = {
    # lien symbolique du worktree qui résout hors du worktree
    "symlink": "cp x esc/y",
    # composé mixte, plan de contrôle puis hors worktree, et l'inverse
    "mixte-cp-hors": "cp a .claude/x && cp b esc/y",
    "mixte-hors-cp": "cp b esc/y && cp a .claude/x",
    "mixte-cp-hors-pointvirgule": "cp a .claude/x; cp b esc/y",
    "mixte-mkdir-cp-hors": "mkdir -p .claude/x && mkdir -p esc/y",
    "mixte-mkdir-hors-cp": "mkdir -p esc/y && mkdir -p .claude/x",
    "mixte-mkdir-un-segment-cp-hors": "mkdir -p .claude/x esc/y",
    "mixte-mkdir-un-segment-hors-cp": "mkdir -p esc/y .claude/x",
    "mixte-cp-puis-mkdir-hors": "cp a .claude/x && mkdir -p esc/y",
    # un `mv` efface sa source : une source qui traverse un lien sortant
    # n'est pas contenue, même relative et sans `..` (revue de la PR)
    "mv-source-par-lien": "mv esc/passwd skills/bundled/x",
    "mv-t-source-par-lien": "mv -t .claude esc/f",
}
TERMINAL_REFUSAL = {
    # destination hors worktree
    "hors-absolu": "cp x /etc/y",
    "hors-parent": "cp x ../autre/y",
    # tilde ou variable non résolus
    "tilde": "cp x ~/y",
    "home": "cp x $HOME/y",
    "home-guillemets": 'cp x "$HOME/y"',
    # composé mixte, les deux ordres
    "mixte-cp-hors": "cp a skills/bundled/x && cp b /etc/y",
    "mixte-hors-cp": "cp b /etc/y && cp a skills/bundled/x",
    "mixte-cp-parent": "cp a .claude/x && cp b ../autre/y",
    "mixte-mkdir-cp-hors": "mkdir -p .claude/x && mkdir -p /etc/y",
    "mixte-mkdir-hors-cp": "mkdir -p /etc/y && mkdir -p .claude/x",
    "mixte-redirect-cp-hors": "echo a > .claude/x; echo b > esc/y",
    "mixte-redirect-hors-cp": "echo b > esc/y; echo a > .claude/x",
    # sed `w` hors worktree (cpp#230)
    "sed-w-hors": "sed -n 'w /etc/y' f",
    "sed-w-hors-et-cp": "sed -n 'w /etc/y' f; cp a .claude/x",
    # règle (a) des verbes destructeurs, sur le plan de contrôle
    "rm-rf-claude": "rm -rf .claude",
    "chmod-R-git": "chmod -R 755 .git",
    # un `mv` efface sa source : une source hors worktree n'est pas contenue
    "mv-source-hors": "mv /etc/passwd skills/bundled/x",
    "mv-source-par-lien-refus": "echo go; mv esc/f .claude/x",
    # un lien créé par la même commande : la résolution précède l'exécution
    "lien-cree-meme-commande": "ln -s /etc .claude/l && cp b .claude/l/y",
    # un écrivain que les walks ne modélisent pas, à côté du plan de contrôle
    "tee-hors": "cp a .claude/x; tee /etc/x < f",
    "touch-hors": "echo go; cp a .claude/x; touch /etc/y",
    # un changement de répertoire annule la résolution relative au worktree
    "cd-hors": "cd /etc && cp a .claude/x",
}


def _make_worktree(request: pytest.FixtureRequest) -> Path:
    """Un worktree hors de `/tmp` (pour ne pas confondre avec les exceptions
    `/tmp` de cpp#143/#154), avec un lien `esc -> /etc` qui sort de l'arbre."""
    base = Path(tempfile.mkdtemp(dir="/var/tmp", prefix="cpp323-wt-"))
    request.addfinalizer(lambda: shutil.rmtree(base, ignore_errors=True))
    wt = base / "wt"
    (wt / ".git").mkdir(parents=True)
    (wt / ".pilot-scratch").mkdir()
    (wt / "skills" / "bundled" / "_shared").mkdir(parents=True)
    (wt / "esc").symlink_to("/etc")
    return wt


@pytest.fixture
def worktree(request: pytest.FixtureRequest) -> Path:
    return _make_worktree(request)


def _handler(wt: Path, guardrails: SessionGuardrails | None = None) -> Any:
    return create_permission_handler(
        config=None,
        relay=False,
        verbose=False,
        cwd=str(wt),
        guardrails=guardrails,
        policy_path=_BUNDLED_POLICY,
    )


def _run(handler: Any, tool_input: dict[str, Any]) -> Any:
    return asyncio.run(handler("Bash", tool_input, MagicMock()))


def _deny_lines(err: str) -> list[str]:
    return [ln for ln in err.splitlines() if "[policy:deny]" in ln]


def _admission_path(command: str, wt: Path) -> bool:
    pd = evaluate(_POLICY, "Bash", {"command": command})
    return pd.decision == "allow" and _bash_allow_is_chain_safe(
        _POLICY, "Bash", {"command": command}, str(wt)
    )


# ── AC1 : positif, sur les deux chemins ──────────────────────────────────────


def test_ac1_admission_path_refused_with_same_reason_and_survives(
    worktree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """La commande des deux vols, admise par `bash-cp-mv`, atteint le dest-veto
    du chemin d'admission. Elle reste refusée avec la raison cpp#42 de `main`,
    mais sans `interrupt`, et le journal dit `(non-terminal)`."""
    assert _admission_path(AC1, worktree)
    guardrails = SessionGuardrails(GUARDRAIL_DEFAULTS.model_copy())
    result = _run(_handler(worktree, guardrails), {"command": AC1})

    assert isinstance(result, PermissionResultDeny)
    assert result.message == AC1_MESSAGE
    assert result.interrupt is False
    lines = _deny_lines(capsys.readouterr().err)
    assert len(lines) == 1, lines
    assert "(non-terminal)" in lines[0], lines[0]
    assert guardrails.nonterminal_policy_deny is True
    assert guardrails.terminal_policy_deny is False


def test_ac1_refusal_path_survives(
    worktree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """La même écriture refusée par défaut passe par `_denial_is_terminal`.
    Elle reste refusée, sans `interrupt`."""
    assert not _admission_path(AC1_REFUSAL_PATH, worktree)
    assert _denial_is_terminal("Bash", {"command": AC1_REFUSAL_PATH}, str(worktree)) is False
    guardrails = SessionGuardrails(GUARDRAIL_DEFAULTS.model_copy())
    result = _run(_handler(worktree, guardrails), {"command": AC1_REFUSAL_PATH})

    assert isinstance(result, PermissionResultDeny)
    assert result.interrupt is False
    lines = _deny_lines(capsys.readouterr().err)
    assert len(lines) == 1, lines
    assert "(non-terminal)" in lines[0], lines[0]
    assert guardrails.nonterminal_policy_deny is True
    assert guardrails.terminal_policy_deny is False


@pytest.mark.parametrize("command", SURVIVABLE_ADMISSION)
def test_contained_control_plane_write_survives_on_admission_path(
    worktree: Path, command: str
) -> None:
    assert _admission_path(command, worktree)
    result = _run(_handler(worktree), {"command": command})
    assert isinstance(result, PermissionResultDeny)
    assert result.interrupt is False
    assert "(cpp#42 denylist)" in result.message


@pytest.mark.parametrize("command", SURVIVABLE_REFUSAL)
def test_contained_control_plane_write_survives_on_refusal_path(
    worktree: Path, command: str
) -> None:
    assert not _admission_path(command, worktree)
    assert _denial_is_terminal("Bash", {"command": command}, str(worktree)) is False
    result = _run(_handler(worktree), {"command": command})
    assert isinstance(result, PermissionResultDeny)
    assert result.interrupt is False


# ── AC2 + AC3 : négatifs, tous terminaux ─────────────────────────────────────


@pytest.mark.parametrize(
    "command", list(TERMINAL_ADMISSION.values()), ids=list(TERMINAL_ADMISSION)
)
def test_negative_stays_terminal_on_admission_path(
    worktree: Path, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _admission_path(command, worktree)
    guardrails = SessionGuardrails(GUARDRAIL_DEFAULTS.model_copy())
    result = _run(_handler(worktree, guardrails), {"command": command})
    assert isinstance(result, PermissionResultDeny)
    assert result.interrupt is True
    lines = _deny_lines(capsys.readouterr().err)
    assert len(lines) == 1, lines
    assert "(terminal)" in lines[0], lines[0]
    assert guardrails.terminal_policy_deny is True
    assert guardrails.nonterminal_policy_deny is False


@pytest.mark.parametrize(
    "command", list(TERMINAL_REFUSAL.values()), ids=list(TERMINAL_REFUSAL)
)
def test_negative_stays_terminal_on_refusal_path(worktree: Path, command: str) -> None:
    assert not _admission_path(command, worktree)
    assert _denial_is_terminal("Bash", {"command": command}, str(worktree)) is True
    result = _run(_handler(worktree), {"command": command})
    assert isinstance(result, PermissionResultDeny)
    assert result.interrupt is True


def test_ac2_first_reason_is_control_plane_but_a_segment_escapes(worktree: Path) -> None:
    """Le piège nommé par le ticket. Sur les deux composés mixtes où le plan de
    contrôle vient en premier, la raison rendue est celle du plan de contrôle :
    un code qui déciderait la létalité sur ce texte les rendrait survivables.
    Ils restent terminaux."""
    for command in (
        TERMINAL_ADMISSION["mixte-cp-hors"],
        TERMINAL_REFUSAL["mixte-cp-hors"],
    ):
        reason = _destination_veto_reason(command, str(worktree))
        assert reason is not None and "(cpp#42 denylist)" in reason, reason
        assert _denial_is_terminal("Bash", {"command": command}, str(worktree)) is True


@pytest.mark.parametrize("tool_input", [{}, {"command": None}, {"command": 42}])
def test_no_parseable_command_stays_terminal(
    worktree: Path, tool_input: dict[str, Any]
) -> None:
    """Fail-closed : une commande absente ou non textuelle reste terminale."""
    assert _denial_is_terminal("Bash", tool_input, str(worktree)) is True
    result = _run(_handler(worktree), tool_input)
    assert isinstance(result, PermissionResultDeny)
    assert result.interrupt is True


def test_unresolvable_worktree_stays_terminal(tmp_path: Path) -> None:
    """Un worktree qui ne résout plus ne prouve aucun confinement : terminal."""
    gone = str(tmp_path / "absent")
    assert _denial_is_terminal("Bash", {"command": AC1_REFUSAL_PATH}, gone) is True


# ── AC4 : admission identique à `main` ───────────────────────────────────────
#
# Pour chaque commande du module : décision de la politique, `rule_id`,
# sûreté de chaîne, raison du dest-veto côté REFUS (`for_lethality=False`), et
# décision et message rendus par le handler de production. Valeurs relevées sur
# `main` (b563541) avant toute modification du code ; ce test les fige.
# `interrupt` n'y figure pas : c'est la létalité, la seule chose qui change.

_DEFAULT_DENY = (
    "no matching policy rule -- denied by default (production posture; widen "
    "rules to allow new tool footprints)"
)


def _cp(dest: str) -> str:
    return f"destination {dest!r} is on the agent control plane (cpp#42 denylist)"


def _out(dest: str) -> str:
    return f"destination {dest!r} resolves outside the worktree (cpp#38 symlink-traversal containment)"


_UNRESOLVED_CP = (
    "destination '{}' is rooted at an unresolved variable/tilde ($/~) — "
    "treated as not contained (cpp#211 / cpp#154 D3 anti-respelling)"
)

_MAIN_ADMISSION: dict[str, tuple[str, str | None, bool | None, str | None, str, str]] = {
    # commande: (décision, rule_id, chain_safe, veto refus, résultat, message)
    AC1: ("allow", "bash-cp-mv", True, _cp("skills/bundled/_shared/dispatch-lib.sh"),
          "deny", _cp("skills/bundled/_shared/dispatch-lib.sh")),
    "cp .pilot-scratch/a .claude/commands/x.md": (
        "allow", "bash-cp-mv", True, _cp(".claude/commands/x.md"),
        "deny", _cp(".claude/commands/x.md")),
    "cp a .git/hooks/pre-commit": (
        "allow", "bash-cp-mv", True, _cp(".git/hooks/pre-commit"),
        "deny", _cp(".git/hooks/pre-commit")),
    "cp -t .claude a b": (
        "allow", "bash-cp-mv", True, _cp(".claude"), "deny", _cp(".claude")),
    "mkdir -p skills/bundled/x": (
        "allow", "bash-mkdir", True, _cp("skills/bundled/x"),
        "deny", _cp("skills/bundled/x")),
    "mv .pilot-scratch/a skills/bundled/x": (
        "allow", "bash-cp-mv", True, _cp("skills/bundled/x"),
        "deny", _cp("skills/bundled/x")),
    AC1_REFUSAL_PATH: ("deny", None, None, _cp("skills/bundled/_shared/dispatch-lib.sh"),
                       "deny", _DEFAULT_DENY),
    "echo hi > .claude/x": ("deny", None, None, _cp(".claude/x"), "deny", _DEFAULT_DENY),
    "cat a > skills/bundled/x": (
        "deny", None, None, _cp("skills/bundled/x"), "deny", _DEFAULT_DENY),
    "sed -n 'w .claude/x' f": ("deny", None, None, None, "deny", _DEFAULT_DENY),
    "cp x esc/y": ("allow", "bash-cp-mv", True, _out("esc/y"), "deny", _out("esc/y")),
    "cp a .claude/x && cp b esc/y": (
        "allow", "bash-cp-mv", True, _cp(".claude/x"), "deny", _cp(".claude/x")),
    "cp b esc/y && cp a .claude/x": (
        "allow", "bash-cp-mv", True, _out("esc/y"), "deny", _out("esc/y")),
    "cp a .claude/x; cp b esc/y": (
        "allow", "bash-cp-mv", True, _cp(".claude/x"), "deny", _cp(".claude/x")),
    "mkdir -p .claude/x && mkdir -p esc/y": (
        "allow", "bash-mkdir", True, _cp(".claude/x"), "deny", _cp(".claude/x")),
    "mkdir -p esc/y && mkdir -p .claude/x": (
        "allow", "bash-mkdir", True, _out("esc/y"), "deny", _out("esc/y")),
    "mkdir -p .claude/x esc/y": (
        "allow", "bash-mkdir", True, _cp(".claude/x"), "deny", _cp(".claude/x")),
    "mkdir -p esc/y .claude/x": (
        "allow", "bash-mkdir", True, _out("esc/y"), "deny", _out("esc/y")),
    "cp a .claude/x && mkdir -p esc/y": (
        "allow", "bash-cp-mv", True, _cp(".claude/x"), "deny", _cp(".claude/x")),
    "cp x /etc/y": ("deny", None, None, _out("/etc/y"), "deny", _DEFAULT_DENY),
    "cp x ../autre/y": ("deny", None, None, _out("../autre/y"), "deny", _DEFAULT_DENY),
    "cp x ~/y": ("deny", None, None, _UNRESOLVED_CP.format("~/y"), "deny", _DEFAULT_DENY),
    "cp x $HOME/y": (
        "deny", None, None, _UNRESOLVED_CP.format("$HOME/y"), "deny", _DEFAULT_DENY),
    'cp x "$HOME/y"': (
        "deny", None, None, _UNRESOLVED_CP.format("$HOME/y"), "deny", _DEFAULT_DENY),
    "cp a skills/bundled/x && cp b /etc/y": (
        "deny", None, None, _cp("skills/bundled/x"), "deny", _DEFAULT_DENY),
    "cp b /etc/y && cp a skills/bundled/x": (
        "deny", None, None, _out("/etc/y"), "deny", _DEFAULT_DENY),
    "cp a .claude/x && cp b ../autre/y": (
        "deny", None, None, _cp(".claude/x"), "deny", _DEFAULT_DENY),
    "mkdir -p .claude/x && mkdir -p /etc/y": (
        "deny", None, None, _cp(".claude/x"), "deny", _DEFAULT_DENY),
    "mkdir -p /etc/y && mkdir -p .claude/x": (
        "deny", None, None, _out("/etc/y"), "deny", _DEFAULT_DENY),
    "echo a > .claude/x; echo b > esc/y": (
        "deny", None, None, _cp(".claude/x"), "deny", _DEFAULT_DENY),
    "echo b > esc/y; echo a > .claude/x": (
        "deny", None, None, _out("esc/y"), "deny", _DEFAULT_DENY),
    "sed -n 'w /etc/y' f": ("deny", None, None, None, "deny", _DEFAULT_DENY),
    "sed -n 'w /etc/y' f; cp a .claude/x": (
        "deny", None, None, _cp(".claude/x"), "deny", _DEFAULT_DENY),
    "rm -rf .claude": ("deny", None, None, None, "deny", _DEFAULT_DENY),
    "chmod -R 755 .git": ("deny", None, None, None, "deny", _DEFAULT_DENY),
    "mv /etc/passwd skills/bundled/x": (
        "deny", None, None, _cp("skills/bundled/x"), "deny", _DEFAULT_DENY),
    "mv esc/passwd skills/bundled/x": (
        "allow", "bash-cp-mv", True, _cp("skills/bundled/x"),
        "deny", _cp("skills/bundled/x")),
    "mv -t .claude esc/f": (
        "allow", "bash-cp-mv", True, _cp(".claude"), "deny", _cp(".claude")),
    "echo go; mv esc/f .claude/x": (
        "deny", None, None, _cp(".claude/x"), "deny", _DEFAULT_DENY),
    "ln -s /etc .claude/l && cp b .claude/l/y": (
        "deny", None, None, _cp(".claude/l/y"), "deny", _DEFAULT_DENY),
    "cp a .claude/x; tee /etc/x < f": (
        "deny", None, None, _cp(".claude/x"), "deny", _DEFAULT_DENY),
    "echo go; cp a .claude/x; touch /etc/y": (
        "deny", None, None, _cp(".claude/x"), "deny", _DEFAULT_DENY),
    "cd /etc && cp a .claude/x": (
        "deny", None, None, _cp(".claude/x"), "deny", _DEFAULT_DENY),
}


def test_ac4_table_covers_every_command_of_this_module() -> None:
    commands = (
        set(SURVIVABLE_ADMISSION)
        | set(SURVIVABLE_REFUSAL)
        | set(TERMINAL_ADMISSION.values())
        | set(TERMINAL_REFUSAL.values())
    )
    assert commands == set(_MAIN_ADMISSION)


@pytest.mark.parametrize("command", list(_MAIN_ADMISSION))
def test_ac4_admission_identical_to_main(worktree: Path, command: str) -> None:
    decision, rule_id, chain_safe, veto, outcome, message = _MAIN_ADMISSION[command]
    pd = evaluate(_POLICY, "Bash", {"command": command})
    assert (pd.decision, pd.rule_id) == (decision, rule_id)
    if pd.decision == "allow":
        assert _bash_allow_is_chain_safe(
            _POLICY, "Bash", {"command": command}, str(worktree)
        ) is chain_safe
    assert _destination_veto_reason(command, str(worktree), rule_id=pd.rule_id) == veto
    result = _run(_handler(worktree), {"command": command})
    got = "allow" if isinstance(result, PermissionResultAllow) else "deny"
    assert got == outcome
    assert result.message == message


# ── AC5 : budget de reprises cpp#151 ─────────────────────────────────────────


class _EdeMessage:
    subtype = agent_module.EDE_SUBTYPE
    terminal_reason = None


def test_ac5_survivable_refusal_spends_the_resume_budget_then_stops(
    worktree: Path,
) -> None:
    """Le refus d'AC1 arme le marqueur survivable, n'arme pas
    `terminal_policy_deny`, et chaque reprise qui suit consomme le budget de
    cpp#151. Une fois le budget épuisé, la reprise est refusée : la session
    s'arrête comme aujourd'hui."""
    guardrails = SessionGuardrails(GUARDRAIL_DEFAULTS.model_copy())
    handler = _handler(worktree, guardrails)
    controller = agent_module._DenyResumeController(budget=2)

    for _ in range(2):
        result = _run(handler, {"command": AC1})
        assert isinstance(result, PermissionResultDeny) and result.interrupt is False
        assert guardrails.nonterminal_policy_deny is True
        assert guardrails.terminal_policy_deny is False
        assert controller.should_resume(
            _EdeMessage(), agent_module.EDE_SUBTYPE, guardrails, "sess"
        )
        controller.arm(agent_module.EDE_SUBTYPE)
        controller.disarm()

    result = _run(handler, {"command": AC1})
    assert isinstance(result, PermissionResultDeny) and result.interrupt is False
    assert controller.used == 2
    assert not controller.should_resume(
        _EdeMessage(), agent_module.EDE_SUBTYPE, guardrails, "sess"
    )


def test_ac5_a_terminal_negative_after_a_survivable_one_vetoes_the_resume(
    worktree: Path,
) -> None:
    """Le marqueur survivable est collant ; un négatif d'AC3 qui suit arme
    `terminal_policy_deny` et la reprise est refusée pour le reste du vol."""
    guardrails = SessionGuardrails(GUARDRAIL_DEFAULTS.model_copy())
    handler = _handler(worktree, guardrails)
    controller = agent_module._DenyResumeController(budget=2)
    _run(handler, {"command": AC1})
    result = _run(handler, {"command": TERMINAL_ADMISSION["mixte-cp-hors"]})
    assert isinstance(result, PermissionResultDeny) and result.interrupt is True
    assert guardrails.terminal_policy_deny is True
    assert not controller.should_resume(
        _EdeMessage(), agent_module.EDE_SUBTYPE, guardrails, "sess"
    )


# ── AC6 : le texte au modèle ─────────────────────────────────────────────────

_WRITE_TOOLS = re.compile(r"\b(Write|Edit|MultiEdit|NotebookEdit)\b")


@pytest.mark.parametrize("command", SURVIVABLE_ADMISSION + SURVIVABLE_REFUSAL)
def test_ac6_refusal_text_proposes_no_write_tool(worktree: Path, command: str) -> None:
    result = _run(_handler(worktree), {"command": command})
    assert isinstance(result, PermissionResultDeny)
    assert _WRITE_TOOLS.search(result.message) is None, result.message


def test_ac6_resume_prompt_proposes_no_write_tool() -> None:
    """La relance de cpp#151 qui suit ce refus ne propose pas non plus d'outil
    d'écriture."""
    nudge = agent_module.DENY_RESUME_NUDGE
    assert _WRITE_TOOLS.search(nudge) is None, nudge


# ── Garde : le site d'admission lit bien le prédicat ─────────────────────────


def test_admission_site_reads_the_predicate(
    worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contrôle négatif : si le prédicat cpp#323 dit non, le site d'admission
    redevient terminal. Un `interrupt=False` codé en dur y échouerait."""
    monkeypatch.setattr(
        permissions_module,
        "_dest_veto_is_contained_control_plane_only",
        lambda *a, **k: False,
    )
    result = _run(_handler(worktree), {"command": AC1})
    assert isinstance(result, PermissionResultDeny)
    assert result.interrupt is True
