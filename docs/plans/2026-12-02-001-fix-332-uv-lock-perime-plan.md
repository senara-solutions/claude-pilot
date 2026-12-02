---
title: "fix(deps): uv.lock à jour, Dependabot sur l'écosystème uv, uv lock --check en CI (#332)"
type: fix
status: done
date: 2026-12-02
origin: senara-solutions/claude-pilot#332
---

# uv.lock périmé sur main (#332)

## Contexte

Quatre PR Dependabot (#305, #306, #307, #308) ont modifié `pyproject.toml` sans
toucher `uv.lock`. Dependabot est configuré avec `package-ecosystem: "pip"`, qui
ne connaît pas le lock de uv. La CI n'a pas de vérification du lock, donc les
quatre PR étaient vertes.

Sur main, `uv lock --check` échoue :

```
error: The lockfile at `uv.lock` needs to be updated, but `--check` was provided.
```

Toute installation en `--locked` (par exemple `uv export --locked`) échoue de la
même façon.

## Décisions

### D1. Régénérer le lock, sans montée annexe

`uv lock`, sans `--upgrade`. Seuls les quatre paquets dont la contrainte a
changé bougent, et le nombre de paquets reste 64 :

| Paquet | Avant | Après | Contrainte |
|---|---|---|---|
| claude-agent-sdk | 0.2.152 | 0.2.173 | `==0.2.173` |
| pyjwt | 2.15.0 | 2.15.1 | `>=2.15.1` |
| python-dotenv | 1.2.3 | 1.2.4 | `>=1.2.4` |
| ruff | 0.16.6 | 0.17.6 | `>=0.17.2` |

ruff est résolu en 0.17.6, au-dessus du plancher 0.17.2, parce que uv prend la
dernière version admise pour un paquet dont la contrainte a changé. Aucun autre
paquet ne bouge.

### D2. Dependabot sur l'écosystème `uv`

`package-ecosystem: "uv"` met à jour `pyproject.toml` et `uv.lock` dans la même
PR. Le reste du bloc (planning, labels, préfixe) est inchangé.

### D3. Le lock est vérifié en CI

Une étape `uv lock --check` précède l'installation, et `uv sync` passe en
`--locked`. Une PR qui modifie `pyproject.toml` sans le lock devient rouge.

Rouge-avant : sur main (d9d323a), `uv lock --check` sort en 1 avec l'erreur
ci-dessus. Sur la branche, il sort en 0.

## Hors périmètre

- Le redéploiement de claude-pilot côté mika-platform, et le redémarrage du
  moteur.
- Les permissions et le classifieur.

## Acceptance criteria

- AC1 : `uv lock --check` passe sur la branche, et le lock ne change que les
  quatre paquets ci-dessus.
- AC2 : `.github/dependabot.yml` déclare `package-ecosystem: "uv"`.
- AC3 : la CI exécute `uv lock --check`, et l'installation est `--locked`.
- AC4 : ruff, mypy et pytest passent avec le lock régénéré.
