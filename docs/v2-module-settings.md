# SeedRelay V2 — PIM, Cleaner et notifications configurables

**Version candidate : `2.0.0-beta.1`.** Module universel, sans
chemins spécifiques au serveur de développement. Les variables Unraid du
template XML et les variables Docker Compose prennent le pas sur
`/config/config.json` **uniquement si elles ne sont pas vides**.
Après fusion, la configuration entière est validée et utilisée par les
moteurs PIM et Cleaner. Un changement exige un redémarrage maîtrisé.

## PIM

**Sortie du suivi Sonarr/Radarr après migration :** facultative,
configurable par le fichier `PIM_POST_IMPORT_CATEGORIES_FILE` (exemple
`production/v2/examples/post-import-categories.example.json`).
Le moteur ne change de catégorie qu'après `phase=done`, en contrôlant
les liens de pin et le chemin, avec `auto_tmm=false` avant l'opération.
Une catégorie qBittorrent cible avec **le même save path** est
indispensable. Fonction désactivée par défaut. Voir
[docs/v2-post-import-seeding-category.md](v2-post-import-seeding-category.md) pour les limites.


- `SEEDRELAY_PIM_ENABLED=false` par défaut : **aucune migration/import
  PIM exécutée**. Le superviseur conserve le chemin `ingest-only`
  (réconciliation et ingestion d'événements dans sa queue), sans
  exécution des transactions de migration. Pour supprimer également la
  capture des événements, il faut **désactiver le hook d'import Arr**
  dans son propre paramétrage ; c'est une action séparée à analyser.
- `true` : PIM peut traiter les événements dans les limites de
  sa queue, de ses états et de ses protections.
- `SEEDRELAY_QBIT_URL`, `SEEDRELAY_QBIT_USERNAME`,
  `SEEDRELAY_RADARR_URL`, `SEEDRELAY_SONARR_URL` permettent
  d'adapter les connexions API. Les chemins d'API sont configurés sans
  mots de passe ni tokens dans les variables.
- Les identifiants sensibles restent dans les fichiers déclarés par
  `qbit.secretFile`, `arr.radarr.secretFile`,
  `arr.sonarr.secretFile` dans le JSON ; jamais dans les variables
  environnement du template.
- Les mappings qBit/Arr, stores, chemin d'import, limites du scanner,
  chemins de secrets et backends restent entièrement configurables dans
  `config.json` ou `topology.json`. Les dossiers physiques
  correspondants doivent être montés dans Docker.
- Par défaut, `pim_enabled=false` ; ce choix n'active pas Cleaner.

### Cross-seeds tardifs (preview.10)

Le superviseur V2 déclenche le module PIM de réconciliation uniquement
après un tick PIM **IDLE**, sous le verrou partagé et après la maintenance
Cleaner. Aucune deuxième boucle PIM ni aucun cron séparé.

- `late_crossseed.enabled=false` par défaut : aucune connexion qBittorrent
  dédiée à ce module.
- `late_crossseed.dry_run=true` : vérification sans changement de catégorie.
- `interval_minutes=30`, `max_changes_per_run=1`, `min_age_seconds=3600`
  sont configurables dans le JSON validé.
- Variables GUI : `SEEDRELAY_LATE_CROSSSEED_ENABLED` et
  `SEEDRELAY_LATE_CROSSSEED_DRY_RUN` (vides : JSON).
- Pour activer, PIM doit être activé et
  `PIM_POST_IMPORT_CATEGORIES_FILE` doit pointer vers la même politique
  valide que celle utilisée lors des imports PIM.
- En cas de résultat incertain, le module écrit
  `/state/late-crossseed/REVIEW_REQUIRED.json` : il ne relance pas
  automatiquement ses mutations. PIM et Cleaner continuent indépendamment.

Voir `docs/v2-late-crossseed.md` pour les preuves et le rollback.

## Cleaner

Variables disponibles :
- `SEEDRELAY_CLEANER_ENABLED` : `true` / `false`
- `SEEDRELAY_CLEANER_DRY_RUN` : `true` / `false`
- `SEEDRELAY_CLEANER_MIN_RATIO` : nombre décimal `>= 0`
- `SEEDRELAY_CLEANER_MIN_SEED_DAYS` : nombre décimal `>= 0`
- `SEEDRELAY_CLEANER_RATIO_OPERATOR` : `>` ou `>=`
- `SEEDRELAY_CLEANER_DAYS_OPERATOR` : `>` ou `>=`
- `SEEDRELAY_CLEANER_SCHEDULE` : heure locale `HH:MM`
- `SEEDRELAY_CLEANER_MAX_GROUPS_PER_RUN` : entier positif ou `unlimited` ;
  `0` est refusé. Variable vide = valeur du JSON. `unlimited`
  signifie aucune limite de groupes par passage, **pas** aucune
  condition de suppression.

Si Cleaner est **désactivé**, le planificateur ne lance pas son
scan nocturne, n'ouvre aucune transaction de suppression et n'envoie
pas de bilan Cleaner. PIM continue indépendamment. Les alertes
critiques PIM restent possibles lorsque les notifications sont activées.

**Jobs PIM `BLOCKED` :** depuis preview.8, le moteur V2 sait
conserver des jobs Sonarr bloqués après revue explicite, sans les
transformer en `DONE`. Tous leurs torrents doivent être inscrits
dans `cleaner.keep_hashes`, et chaque événement/transaction vérifié.
Sans registre valide, **la suppression reste bloquée**. Le registre
d'administration est conservé sous
`/state/cleaner/reviewed-blocked-jobs.json`.
Voir [la procédure de revue et ses protections](v2-reviewed-blocked-cleaner.md).

Si Cleaner est **activé en simulation**, il analyse et peut indiquer
combien de groupes seraient éligibles mais ne supprime rien.
Les messages de bilan portent la mention explicite **SIMULATION** et
le nombre de groupes éligibles.

Si Cleaner est **activé hors simulation** (`enabled=true` et `dry_run=false`),
**les seuils `min_ratio` et `min_seed_days` ne doivent pas être tous deux nuls**
(`ZERO_RETENTION_LIVE_FORBIDDEN`). Sous contrôles validés, Cleaner V2 exécute
la désinscription qBittorrent (`deleteFiles=false` avec export `.torrent`
durable) puis la revalidation disque/pin/guard (`media_proof`, `Revalidator`,
`st_nlink`, inode `sig`, `O_NOFOLLOW`, `remaining_references`).
Les producteurs externes (qBittorrent, Radarr, Sonarr, cross-seed) n'étant pas
arrêtés à l'exécution, une course résiduelle TOCTOU reste possible et doit être
acceptée explicitement (voir [contrat Cleaner](v2-cleaner-contract-20261203.md)).

### Signification de zéro

| Min. ratio | Min. jours | Conséquence sur la rétention |
|---:|---:|---|
| `1` | `30` | Ratio 1 et durée de seed supérieure à 30 jours avec les opérateurs par défaut (`>=`, `>`) |
| `0` | `30` | Aucun volume d'upload nécessaire, mais durée de seed exigée |
| `1` | `0` | Ratio 1 exigé ; avec `>`, il faut au moins un peu de seeding |
| `0` | `0` | Avec `>=` les deux seuils deviennent immédiatement satisfaits ; les autres protections du Cleaner restent obligatoires |

**Sécurité ajoutée :** `min_ratio=0` ET `min_seed_days=0`
simultanément sont **refusés en exécution réelle** lorsque
`cleaner.enabled=true` et `cleaner.dry_run=false`, y compris
si cette combinaison provient des surcharges avancées
`cleaner.current` ou `cleaner.superseded`. L'erreur
`ZERO_RETENTION_LIVE_FORBIDDEN:CURRENT/SUPERSEDED` bloque la
configuration avant toute opération. En simulation ou Cleaner
désactivé, les deux zéros peuvent être utilisés pour l'analyse.

Les seuils et opérateurs généraux s'appliquent par défaut à
tous les groupes. Si le JSON avancé contient des réglages
`cleaner.current` ou `cleaner.superseded`, **ces valeurs propres
à chaque type restent prioritaires** sur les seuils généraux
du template : les examiner avant d'activer les suppressions.

Les autres paramètres du Cleaner (catégories exclues, hashes
conservés, cap `max_groups_per_run`, nettoyage des orphelins,
limites de scan) restent disponibles dans le JSON complet.

## Notifications — fournisseur Unraid

- `SEEDRELAY_NOTIFICATIONS_ENABLED=false` par défaut :
  aucune demande de notification écrite dans le spool.
- `true` : les rapports du Cleaner activé et les alertes
  critiques sont écrits dans le spool persistant sous
  `/state/notifications/pending`.
- Le seul fournisseur supporté actuellement est
  `notifications.provider="unraid"`. Un **petit relais cron
  installé sur l'hôte Unraid** transmet les demandes à son
  système de notifications natif. Le bot Telegram éventuellement
  configuré dans Unraid est donc réutilisé ; aucun bot ni token
  Telegram dans SeedRelay. Le relais doit être installé
  explicitement lors du futur déploiement, il n'est pas déclenché
  automatiquement par le conteneur.
- Si le Cleaner est désactivé, les alertes PIM peuvent être envoyées,
  **mais aucun bilan Cleaner artificiel n'est généré**.
- L'échec d'envoi n'empêche pas les migrations ou la maintenance ;
  l'accusé de réception Unraid n'est pas un accusé de lecture Telegram.

Un backend Telegram propre à SeedRelay pourrait être ajouté
ultérieurement comme autre `notifications.provider`. Il n'est
**ni implémenté ni annoncé comme disponible** dans cette version.

## Exemples de variables

Installation prudente, sans nettoyage destructif :

```env
SEEDRELAY_PIM_ENABLED=false
SEEDRELAY_CLEANER_ENABLED=true
SEEDRELAY_CLEANER_DRY_RUN=true
SEEDRELAY_CLEANER_MIN_RATIO=1
SEEDRELAY_CLEANER_MIN_SEED_DAYS=30
SEEDRELAY_CLEANER_RATIO_OPERATOR=>=
SEEDRELAY_CLEANER_DAYS_OPERATOR=>
SEEDRELAY_NOTIFICATIONS_ENABLED=false
```

En SeedRelay V2 (`2.0.0-beta.1`), `cleaner.dry_run=true` reste le défaut sûr
pour l'audit planifié. Le passage à `SEEDRELAY_CLEANER_DRY_RUN=false` avec
`SEEDRELAY_CLEANER_ENABLED=true` est opérationnel avec des seuils non nuls
(`min_ratio > 0` ou `min_seed_days > 0`) et acceptation explicite du contrat
TOCTOU (`docs/v2-cleaner-contract-20261203.md`).

Les modules de notifications peuvent être activés séparément ;
les messages seront envoyés via Unraid s'il est configuré
et si le relais hôte est installé.
