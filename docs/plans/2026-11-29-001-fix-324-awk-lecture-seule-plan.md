---
title: "fix(permissions): awk en lecture seule, lecture de plage et somme de git diff --numstat (cpp#324)"
type: fix
status: active
date: 2026-11-29
issue: senara-solutions/claude-pilot#324
---

# awk en lecture seule (cpp#324)

## Pourquoi

Sources : commentaires 28, 56 et 57 du ticket parking senara-solutions/mika#2983.

- Du 2026-09-17 au 2026-11-05, les journaux des pilotes comptent 147 refus
  `[policy:deny] Bash: awk` dans 117 sessions, aucun terminal. Aucune règle ni
  aucun prédicat n'admettait `awk`.
- Les formes relevées lisent une plage d'un fichier suivi, sans écriture ni
  réseau : `awk 'NR>=600 && NR<=760 && /…/' … | tail -20`,
  `awk 'NR>=4400 && NR<=5400 && /^}/ {print NR": "$0}' … | head -5`.
- La commande de mesure des lignes ajoutées, prescrite dans les têtes de vol,
  `git diff --numstat origin/main...HEAD -- . ':!docs/plans' | awk '{a+=$1} END{print a}'`,
  est admise par `bash-git-readonly` puis refusée par la sûreté de chaîne sur
  le segment `awk`.

## Périmètre

Un prédicat fermé, `_is_safe_awk_read_only`, dans `src/claude_pilot/tier1.py`,
appelé dans `_is_safe_sub_command` juste après `_is_safe_sed_print_only`
(cpp#189/#190). Aucune règle YAML. `awk` reste hors de `SAFE_SHELL_COMMANDS`
(cpp#27). La létalité des refus ne change pas. Hors champ : la règle
`bash-sed-range-extract-3178` (son retrait est #326) et le plan de contrôle
(cpp#42).

## Ce qui est admis

Forme shell : `awk [-F SEP] [-v NOM=VALEUR]… '<programme>' [FICHIER…]`.

- options : `-F` et `-v` seulement, à valeur littérale (jeu de caractères
  fermé, ou littéral entre apostrophes pour `-F`) ;
- programme : un seul mot entre apostrophes, sur une seule ligne ;
- opérandes : jeu de caractères de `sed -n`, sans `-` en tête, sans `=`.

Exemples : `awk 'NR>=10 && NR<=40' f`, `awk -F: '$1>=10 && $1<=40' f`, en
pipeline vers `head`, `tail` ou `grep` ; `git diff --numstat … | awk '{a+=$1} END{print a}'`.

## Ce qui reste refusé

- Dans le programme : `system`, `getline` (toutes formes), `fflush`,
  `ENVIRON`, `@` (`@include`, `@load`) ; tout `|` hors de `||` ; tout `>`
  après le premier `print` ou `printf`.
- Options : `-f`, `-e`, `-i`, `-l`, toute option longue ou autre, `-v` à
  valeur non littérale.
- Programme entre guillemets doubles, collé à un autre mot, ou sur plusieurs
  lignes.
- Toute redirection de sortie et tout pipeline ou chaîne qui écrit (`> f`,
  `>> f`, `| tee f`, `| sh`, `; rm f`, substitution de commande), par les
  gardes existants.

## Choix de design (ratifiés par l'opérateur le 2026-11-29)

1. L'admission vit dans tier1, sur le modèle de `_is_safe_sed_print_only`,
   et non dans une règle YAML à `rule_id` comme cpp#325 et cpp#328. Une
   lecture pure se contrôle segment par segment et se compose seule avec les
   pipelines, sans exception dans `_bash_allow_is_chain_safe`.
2. Sur-blocage voulu : un `>` après le premier `print` est refusé même s'il
   est une comparaison, et `getline < fichier` est refusé bien qu'il ne fasse
   que lire. Distinguer ces cas demanderait un vrai analyseur awk.
3. `||` est admis : le lexer awk le lit toujours comme le OU logique.

## Tests

`tests/test_cpp324_awk_read_only.py` :

- formes admises par tier1 et par le handler de production ;
- chaque forme dangereuse refusée par tier1, par la politique avec la sûreté
  de chaîne, et par le handler de production ;
- la commande du commentaire 57 admise sous `bash-git-readonly`, chaîne sûre ;
- refus non terminaux comme sur `main` ;
- `is_safe_shell_command("awk …")` reste faux (cpp#27).

## Critères

- AC1 : les formes de lecture de plage et de somme `--numstat` passent le
  handler de production.
- AC2 : `system(`, `getline`, redirection de sortie dans le programme,
  `| "cmd"`, `fflush`, `-f fichier`, et `awk` en tête d'un pipeline qui écrit
  sont refusés.
- AC3 : la létalité des refus est inchangée par rapport à `main`.
- AC4 : aucune autre admission n'est élargie ; cpp#27, cpp#42 et
  `bash-sed-range-extract-3178` sont intacts.
- AC5 : `uv run pytest`, `uv run ruff check` et `uv run mypy src` passent.
