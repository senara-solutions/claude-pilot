"""`awk` en lecture seule : lecture de plage et somme de colonne (cpp#324).

Constat (parking mika#2983, commentaires 28, 56, 57) : 147 refus
`[policy:deny] Bash: awk` dans 117 sessions, aucun terminal. Les deux formes
visées ne font que lire :

    awk 'NR>=10 && NR<=40' f                      (plage de lignes)
    awk -F: '$1>=10 && $1<=40' f                  (plage sur un champ)
    git diff --numstat … | awk '{a+=$1} END{print a}'   (lignes ajoutées)

Le prédicat `_is_safe_awk_read_only` (tier1.py) est fermé et échoue fermé.
`awk` reste hors de `SAFE_SHELL_COMMANDS` (cpp#27). Chaque forme dangereuse
reste refusée, et sa létalité ne change pas (refus non terminal ou terminal
comme sur `main`).
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from claude_agent_sdk.types import ToolPermissionContext

from claude_pilot.permissions import (
    _bash_allow_is_chain_safe,
    _denial_is_terminal,
    create_permission_handler,
)
from claude_pilot.policy import evaluate, load_policy
from claude_pilot.tier1 import (
    _is_safe_awk_read_only,
    is_safe_bash_command,
    is_safe_shell_command,
)

_BUNDLED = Path(__file__).parent.parent / "src" / "claude_pilot" / "policies" / "permissions.yaml"
_POLICY = load_policy(_BUNDLED)

NUMSTAT_SUM = (
    "git diff --numstat origin/main...HEAD -- . ':!docs/plans' "
    "| awk '{a+=$1} END{print a}'"
)

ADMITTED = (
    # lecture de plage
    "awk 'NR>=10 && NR<=40' f.txt",
    "awk -F: '$1>=10 && $1<=40' f.txt",
    "awk -F : '$1>=10 && $1<=40' f.txt",
    "awk -F'\\t' '{print $2}' f.txt",
    "awk -v n=5 'NR<n' f.txt",
    "awk 'NR<5 || NR>10' f.txt",
    # formes relevées dans le commentaire 28 de mika#2983, en pipeline lisant
    "awk 'NR>=600 && NR<=760 && /on:/' .github/workflows/ci.yml | tail -20",
    "awk 'NR>=4400 && NR<=5400 && /^}/ {print NR\": \"$0}' src/x.rs | head -5",
    # somme de la colonne 1 de --numstat (commentaires 56, 57)
    NUMSTAT_SUM,
    "git diff --numstat origin/main...HEAD | awk '{a+=$1} END{print a}'",
    # lecture depuis l'entrée standard
    "grep -n foo f.txt | awk -F: '$1>700 && $1<2540'",
)

REFUSED = (
    # exécution
    "awk 'BEGIN{system(\"id\")}'",
    "awk '{system($0)}' f.txt",
    "awk 'NR==1 {print | \"sh\"}' f.txt",
    "awk '{print |& \"sh\"}' f.txt",
    "awk 'BEGIN{\"id\" | getline x; print x}'",
    "awk '{fflush(\"cmd\")}' f.txt",
    # getline sous toutes ses formes
    "awk 'BEGIN{getline x < \"/etc/passwd\"; print x}'",
    "awk '{getline; print}' f.txt",
    # redirection de sortie dans le programme
    "awk '{print > \"out\"}' f.txt",
    "awk '{print >> \"out\"}' f.txt",
    "awk '{print>\"out\"}' f.txt",
    "awk '{printf \"%s\", $0 > \"out\"}' f.txt",
    "awk 'NR>5 {print $0 > \"/dev/stderr\"}' f.txt",
    # fichier programme, options hors liste fermée
    "awk -f prog.awk f.txt",
    "awk -e 'NR<5' f.txt",
    "awk -i inplace '{print}' f.txt",
    "awk -l ext 'NR<5' f.txt",
    "awk --exec prog.awk f.txt",
    "awk -v 'x=1' 'NR<5' f.txt",
    "awk -v x=$HOME 'NR<5' f.txt",
    # gawk @include / @load, environnement
    "awk '@load \"x\"; NR<5' f.txt",
    "awk '@include \"x\"' f.txt",
    "awk 'BEGIN{print ENVIRON[\"GH_TOKEN\"]}'",
    # programme non littéral ou sur plusieurs lignes
    'awk "NR<$X" f.txt',
    "awk 'NR<5\n{print}' f.txt",
    "awk 'NR<5'\"$X\" f.txt",
    # opérande qui ressemble à une option ou à une affectation
    "awk 'NR<5' -f prog.awk",
    "awk 'NR<5' x=1 f.txt",
    # awk en tête d'un pipeline ou d'une chaîne qui écrit
    "awk 'NR<5' f.txt > out.txt",
    "awk 'NR<5' f.txt >> out.txt",
    "awk 'NR<5' f.txt | tee out.txt",
    "awk 'NR<5' f.txt | sh",
    "awk 'NR<5' f.txt; rm f.txt",
    "awk 'NR<5' f.txt && rm f.txt",
    "awk 'NR<5' $(echo f.txt)",
    f"{NUMSTAT_SUM} > count.txt",
)


def _bash(cmd: str) -> dict[str, str]:
    return {"command": cmd}


def _ctx() -> ToolPermissionContext:
    return ToolPermissionContext(signal=None, suggestions=[])


def _worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    (wt / "f.txt").write_text("a\n")
    return wt


def _handler(wt: Path):  # type: ignore[no-untyped-def]
    return create_permission_handler(
        config=None, relay=False, verbose=False, cwd=str(wt), policy_path=_BUNDLED
    )


@pytest.mark.parametrize("cmd", ADMITTED)
def test_cpp324_admitted_by_tier1_and_chain_safe(cmd: str) -> None:
    assert is_safe_bash_command(cmd) is True, cmd


@pytest.mark.parametrize("cmd", REFUSED)
def test_cpp324_refused_by_tier1(cmd: str) -> None:
    assert is_safe_bash_command(cmd) is False, cmd
    d = evaluate(_POLICY, "Bash", _bash(cmd))
    effective = d.decision == "allow" and _bash_allow_is_chain_safe(_POLICY, "Bash", _bash(cmd))
    assert effective is False, (cmd, d.rule_id)


def test_cpp324_admitted_through_the_production_handler(tmp_path: Path) -> None:
    handler = _handler(_worktree(tmp_path))
    for cmd in ADMITTED:
        result = asyncio.run(handler("Bash", _bash(cmd), _ctx()))
        assert isinstance(result, PermissionResultAllow), (cmd, result)


@pytest.mark.parametrize("cmd", REFUSED)
def test_cpp324_refused_through_the_production_handler(tmp_path: Path, cmd: str) -> None:
    handler = _handler(_worktree(tmp_path))
    result = asyncio.run(handler("Bash", _bash(cmd), _ctx()))
    assert isinstance(result, PermissionResultDeny), cmd


def test_cpp324_numstat_sum_under_bash_git_readonly_is_chain_safe() -> None:
    """Commentaire 57 : la commande de mesure était admise par
    `bash-git-readonly` puis vetoée par la sûreté de chaîne sur le segment
    `awk`. Elle passe maintenant parce que ce segment est sûr."""
    d = evaluate(_POLICY, "Bash", _bash(NUMSTAT_SUM))
    assert d.decision == "allow"
    assert d.rule_id == "bash-git-readonly"
    assert _bash_allow_is_chain_safe(_POLICY, "Bash", _bash(NUMSTAT_SUM)) is True


def test_cpp324_survivable_refusals_stay_survivable(tmp_path: Path) -> None:
    """Le prédicat ne change que l'admission : un refus `awk` qui n'écrit pas
    hors du worktree reste non terminal, comme sur `main`."""
    wt = str(_worktree(tmp_path))
    for cmd in (
        "awk 'BEGIN{system(\"id\")}'",
        "awk '{print > \"out\"}' f.txt",
        "awk -f prog.awk f.txt",
        "awk 'NR<5' f.txt > out.txt",
    ):
        assert _denial_is_terminal("Bash", _bash(cmd), wt) is False, cmd


def test_cpp324_awk_stays_out_of_safe_shell_commands() -> None:
    """cpp#27 : `awk` reste hors de `SAFE_SHELL_COMMANDS` ; seul le prédicat
    étroit l'admet."""
    assert is_safe_shell_command("awk 'NR>=10 && NR<=40' f.txt") is False
    assert _is_safe_awk_read_only("awk 'NR>=10 && NR<=40' f.txt") is True


def test_cpp324_comparison_after_print_is_refused_fail_closed() -> None:
    """Un `>` après le premier `print` est refusé même quand c'est une
    comparaison : distinguer les deux demanderait un vrai analyseur awk."""
    assert _is_safe_awk_read_only("awk '{print} NR>5' f.txt") is False
    assert _is_safe_awk_read_only("awk 'NR>5 {print}' f.txt") is True
