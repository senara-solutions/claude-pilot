---
title: "fix(permissions): un dest-veto contenu sur le plan de contrôle devient survivable (cpp#323)"
type: fix
status: active
date: 2026-12-01
issue: senara-solutions/claude-pilot#323
---

# Dest-veto contenu sur le plan de contrôle : survivable (cpp#323)

Ce plan a été écrit en même temps que l'implémentation, à partir du corps du
ticket, qui en est la spécification (forme A, décision de l'opérateur du
2026-12-01). Il ne s'est pas écrit avant le code.

## Pourquoi

Source : commentaire 35 du ticket parking senara-solutions/mika#2983.

- 2026-11-07, tour 54 : un pilote met sa version de
  `skills/bundled/_shared/dispatch-lib.sh` de côté dans `.pilot-scratch/`,
  mesure une base, puis la recopie. La copie est refusée par le dest-veto
  (liste cpp#42) avec `(terminal)`, la session s'arrête, et la PR de secours
  perd les 20 lignes de la modification.
- 2026-10-15 : même commande, même refus terminal, après 107 tours.

Le refus est voulu. La mort de session ne l'est pas : une écriture refusée vers
un chemin du worktree ne quitte pas le bac à sable, elle reste refusée.

## La règle

- Un dest-veto dont **toutes** les destinations refusées sont dans le worktree
  et sur le plan de contrôle devient un refus survivable : même message,
  `interrupt=False`, marqueur survivable armé, budget de reprises de cpp#151
  consommé.
- Une destination hors du worktree, ou non prouvée contenue, garde tout le
  refus terminal, sans changement.
- Rien de neuf n'est admis : la décision d'admission et son message sont
  identiques à `main`.

## Design

- **Décider sur tous les segments.** `_destination_veto_reason` rend la
  première raison trouvée : sur `cp a .claude/x && cp b esc/y` (où `esc` sort
  du worktree) c'est la raison du plan de contrôle. Les trois walks de veto
  (`_destination_veto_reason`, `_redirect_destination_veto_reason`,
  `_sed_write_veto_reason`) prennent un drapeau `skip_control_plane` qui ne
  coupe que le contrôle du plan de contrôle. Rejoués avec ce drapeau, ils
  passent chaque destination du plan de contrôle et ne rendent une raison que
  pour une autre cause, dans n'importe quel segment et n'importe quel ordre.
  `None` partout veut dire que le plan de contrôle était la seule cause.
- **`mv` efface sa source.** `mv /etc/passwd skills/bundled/x` a une
  destination contenue mais écrit hors du worktree. Le prédicat garde le refus
  terminal dès qu'un segment `mv` a une source qui sort
  (`_mv_has_escaping_source`, cpp#280).
- **Chaque segment doit être cautionné** (ajouté après la revue de code). Les
  walks ne voient que les écritures qu'ils modélisent. Le bénéfice est refusé
  dès que la commande crée un lien (`ln`, `cp -s`), change de répertoire
  (`cd`, `pushd`, `popd`), déplace par `mv` une source dont le répertoire
  parent ne résout pas dans le worktree (`mv esc/passwd …`, `esc` lien
  sortant), ou contient un segment qui n'est ni une écriture modélisée ni un
  segment que tier1 lit comme sûr (`tee /etc/x`, `touch /etc/y`).
- **Fail-closed partout.** Destination non analysable, racine `$` ou `~` non
  résolue, `cwd` qui ne résout plus, commande absente ou non textuelle : les
  walks rendent une raison, le refus reste terminal.
- **Les deux chemins.** Site d'admission (bloc cpp#128) : terminal sauf si le
  prédicat épargne le veto ET `_denial_is_terminal` ne trouve aucune autre
  cause létale. Chemin de refus : `_denial_is_terminal` finit sur le même
  prédicat.
- **Texte au modèle inchangé.** Sur le chemin de refus, la surcharge de
  message de cpp#201 ne s'applique qu'à un veto survivable ; avant cpp#323 un
  veto du plan de contrôle était terminal et portait `pd.reason`. Une garde
  (`_is_cpp323_survivable_veto`) lui garde `pd.reason`.

## Hors périmètre

La liste cpp#42 et ses exceptions (cpp#325, cpp#328), l'écart entre
`Write`/`Edit` et les écritures Bash sur le plan de contrôle, cpp#212, la
règle (a) des verbes destructeurs (cpp#205), et la PR de secours qui ne
signale pas un fichier perdu (côté mika).

## Critères d'acceptation et tests

Tous dans `tests/test_cpp323_control_plane_dest_veto_survivable.py`.

- AC1 : positif sur les deux chemins, rouge-avant sur `main` (commit de tests
  seuls).
- AC2 et AC3 : chaque négatif a son test, dont le composé mixte dans les deux
  ordres et sur les deux chemins, le lien symbolique, le tilde et `$HOME`,
  `sed w` hors worktree, `rm -rf .claude`, `chmod -R … .git`, la commande non
  analysable, le worktree qui ne résout plus, et `mv` à source hors worktree.
- AC4 : table figée de la décision d'admission sur `main` pour chaque commande
  du module ; rejeu hors ligne du corpus des transcripts réels.
- AC5 : budget de reprises consommé puis épuisé, et veto de reprise après un
  négatif terminal.
- AC6 : aucun outil d'écriture proposé, ni dans le refus ni dans la relance.
- AC7 : bloc cpp#128 et docstring de `_denial_is_terminal` réécrits.

Huit tests existants figeaient la létalité terminale d'une écriture contenue
sur le plan de contrôle. Ils sont amendés vers la nouvelle frontière, avec un
jumeau hors worktree terminal là où il manquait.

## Risques résiduels connus

- Le classifieur ne modélise pas `cd` : une destination relative est jugée par
  rapport au worktree. C'était déjà vrai sur `main` pour toute destination
  ordinaire. cpp#323 ne l'étend pas : un `cd` retire le bénéfice.
- Une écriture du plan de contrôle refusée peut désormais être retentée sous
  une autre graphie, tour après tour, dans la limite du budget de reprises et
  de `maxTurns`. Rien n'est admis ; c'est le coût accepté de la forme A.
- La preuve de confinement résout les chemins pour ACCORDER la survie, le sens
  contre lequel cpp#143 met en garde. Elle est admissible ici parce que
  l'écriture reste refusée : un lien échangé après la décision ne la change
  pas en écriture.
