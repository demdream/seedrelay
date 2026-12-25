# SeedRelay V2 — Réconciliation des cross-seeds tardifs

## Objectif et limites

Intégrer la réconciliation des cross-seeds tardifs dans l'ordonnanceur V2,
sans réintroduire un daemon PIM séparé ou un cron concurrent.

Le composant réutilise `production/pim/release/shared/late-crossseed.js`.
L'archive V2 écarte `PIM/worker/main.js` ; le point d'entrée est
`production/v2/late-crossseed.js`, lancé par le superviseur Python.

## Protections

- Désactivé par défaut, y compris pour les anciennes configurations V2.
- Exige `pim_enabled=true` et la politique post-import explicite
  `PIM_POST_IMPORT_CATEGORIES_FILE`, dans le dossier administrateur
  contenant `config.json`.
- Lancé uniquement après un tick PIM `IDLE` : aucune transaction PIM
  ni Cleaner en cours, sous le verrou exclusif du superviseur hérité par Node.
- 5–1440 minutes entre les tentatives, 1–5 changements par cycle,
  âge minimal 300–86400 secondes. Défauts : 30 min, 1 changement, 3600 s.
- Un unique guard READY v2, le pin natif, un torrent original dans la
  catégorie de seeding, le même chemin source, des fichiers mono-fichier
  complets et une preuve réévaluée avant/après mutation sont exigés.
  Les racines viennent exclusivement de `pins.json`.
- Mutations autorisées : `auto_tmm=false` puis reclassement dans
  la catégorie post-import. Jamais de suppression, déplacement,
  recheck ou arrêt de torrent.
- Tentative enregistrée avant accès qBit dans
  `/state/late-crossseed/schedule.json` ; résultat dans
  `/state/late-crossseed/last-result.json`.
- En cas d'incertitude, création de
  `/state/late-crossseed/REVIEW_REQUIRED.json` et interdiction
  des passages suivants jusqu'à revue. PIM et Cleaner restent indépendants.

## Configuration

Ajouter dans `config.json` (optionnel, valeurs sûres par défaut) :

```json
"late_crossseed": {
  "enabled": false,
  "dry_run": true,
  "interval_minutes": 30,
  "max_changes_per_run": 1,
  "min_age_seconds": 3600
}
```

Variables GUI/Compose facultatives :
`SEEDRELAY_LATE_CROSSSEED_ENABLED` et
`SEEDRELAY_LATE_CROSSSEED_DRY_RUN`.

Le fichier `PIM_POST_IMPORT_CATEGORIES_FILE=/config/post-import-categories.json`
doit définir les catégories source `series`/`movies`, leurs destinations
et les chemins qBittorrent. Il est réutilisé par PIM et le réconciliateur,
pas dupliqué en dur.

## Validation / rollback

Valider la configuration et les montages, activer uniquement en dry-run,
examiner les logs et les exclusions, puis envisager l'exécution réelle.
En `2.0.0-beta.1`, ce module reste **opt-in** (`late_crossseed.enabled=false` par défaut) : valider d'abord avec `late_crossseed.dry_run=true` avant toute exécution réelle. Les résultats ci-dessous proviennent de la qualification synthétique.

Rollback : arrêter V2 à une frontière de transaction et utiliser l'image
précédente sans modifier `/state` ou `/config`. Les catégories
qBittorrent déjà changées doivent être réexaminées individuellement.
Pour désactiver le module seul : `late_crossseed.enabled=false`
et redémarrage du container.

## Résultats de la revue du 21 novembre 2026

- Suite Python V2 dans l'image finale, utilisateur 99:100, sans réseau,
  filesystem en lecture seule : 95 tests réussis.
## Durcissement des contrôles

Avant chaque mutation API, revalider la catégorie cible, les fichiers des deux
torrents, l'unicité du guard et les identités logique/native. Un guard illisible
bloque désormais la réconciliation (pas de mutation). Après désactivation de
l'auto-management, une preuve devenue invalide bloque la catégorie ; l'état
intermédiaire manuel est conservé sans rejeu automatique.

Le contrôle complet dev/inode/size/mtimeNs est conservé sur les deux pins.
Un changement isolé de st_dev (dont FUSE/shfs après remontage) entraîne un refus
de reclassification : ne jamais réécrire les guards ou ignorer le device
automatiquement. Qualification native après remount/reboot et diagnostic des
guards illisibles nécessaires avant toute activation de cette candidate. Les
acteurs externes restent hors verrou ; ce contrôle n'élimine pas la course.
