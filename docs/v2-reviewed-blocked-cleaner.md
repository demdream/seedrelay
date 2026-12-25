# SeedRelay V2 — revue contrôlée des jobs PIM `BLOCKED`

Version : `2.0.0-beta.1`.

## Pourquoi cette adaptation est nécessaire

Le Cleaner hôte `2.0.0-rc1.10` sait examiner un job Sonarr
historiquement bloqué sans le marquer `DONE`, à condition que ses
événements et hashes soient explicitement protégés. SeedRelay V2 possède
son **propre** contrôleur de nettoyage (`production/v2/cleaning.py`) :
l'existence du module hôte `production/cleaner/cleaner.py` dans l'image
ne suffisait donc pas à garantir la même fonctionnalité.

Depuis preview.8, la vérification de la queue du Cleaner V2 délègue à
`production/v2/blocked_review.py` avant chaque étape susceptible de
supprimer un torrent ou un fichier. Le nouveau module est inclus dans
l'image réellement construite, et pas uniquement dans le paquet source.

## Politique de sécurité

Un job `BLOCKED` est autorisé **uniquement à être ignoré par la
barrière globale**, jamais à être nettoyé ni marqué `DONE`. Il faut :

- un job Sonarr dont la raison est explicitement connue :
  `ARR_HTTP_404`, `CURRENT_EVENT_NOT_UNIQUE` ou
  `MULTIPLE_SOURCE_DIRECTORIES` ;
- une revue indépendante du contenu effectivement présent dans
  Sonarr et qBittorrent ; aucun job n'est accepté automatiquement ;
- le SHA-256 des **octets exacts** du JSON de job tel qu'enregistré
  dans la queue ; `completed=[]`, `attempts>0`, `events=batch` ;
- le SHA-256 de chaque fichier `.import` correspondant au nom
  `sonarr-<sha256>.import`, et un seul `sonarr_download_id` valide
  dans chaque événement ;
- les hashes de torrents extraits des événements, égaux exactement
  à ceux inscrits dans le registre de revue, et **tous** présents dans
  `cleaner.keep_hashes` de la configuration V2 ;
- aucune transaction portant le `txId` du job sous
  `/state/pim/sonarr/state/{transactions,transactions-v2,batches,pin-migrations}` ;
- aucun autre job en état non terminal, aucun événement sans
  propriétaire, aucun journal de migration non terminal ou contenant
  des erreurs de rollback.

La présence d'un fichier de revue **ne protège pas automatiquement
un torrent** : `keep_hashes` reste une exigence indépendante.
Le registre est relu à chaque revalidation du Cleaner. Une mutation
du job ou des événements déclenche un blocage, sans reprise automatique
des POST incertains ni suppression forcée.

## Registre d'administration

Chemin interne au conteneur :
`/state/cleaner/reviewed-blocked-jobs.json`.

Exemple de **structure**, pas d'autorisation à copier telle quelle :

```json
{
  "schema": 1,
  "jobs": {
    "dddd...<64 caractères hexadécimaux au total>": {
      "sha256": "<SHA-256 exact du fichier du job>",
      "hashes": ["<infohash du torrent confirmé>"]
    }
  }
}
```

Les valeurs réelles doivent être calculées sur les événements de
**cette instance**, après examen opérateur. Écrire le fichier
atomiquement sur le volume persistant, avec droits restreints
(`0600`) et sauvegarde du précédent fichier. Ne pas copier une
revue d'une autre instance vers une nouvelle instance sans réconcilier les
identifiants, les événements et les volumes.

En cas de doute sur un job, **ne pas l'inscrire** ; Cleaner laisse la
queue bloquer les suppressions. Si un job ancien est résolu,
archiver la preuve de revue et retirer ses exclusions uniquement
après contrôle des torrents et des transactions.

## Tests exécutés

- Tests unitaires de refus : absence de registre, raison ou job
  modifiés, événement altéré, lot incomplet, tx existante, hash
  non protégé, nouvel import, nouveau job ou ledger corrompu ;
- intégration HTTP synthétique : un torrent avec job `BLOCKED`
  revu reste intact, tandis qu'un **autre torrent admissible**
  est supprimé normalement par la vraie logique Cleaner V2 ;
- intégration PIM V2 : transaction Radarr terminée, symlink vers
  pin isolé, puis changement de catégorie qBittorrent et
  `auto_tmm=false` sans déplacer les fichiers ;
- batterie Linux / image Docker QA et CI GitHub avant chaque
  publication de candidate.

## Limites structurelles du mode conteneur

SeedRelay V2 tourne comme un **conteneur unique non privilégié** :
il ne peut ni arrêter Radarr/Sonarr/cross-seed ni attester leurs
namespaces réels. Son Cleaner exécute une revalidation juste avant
les mutations, mais **il ne possède pas la fenêtre d'exclusion des
producteurs d'un orchestrateur hôte**. Une course externe entre la dernière
preuve et un unlink reste possible. Cette différence est
**structurelle** : les tests synthétiques et une CI verte ne
prouvent pas l'absence de course concurrente en production.

En conséquence, preview.8 est une **candidate QA**, pas une autorisation
de désinstaller PIM / Cleaner hôte ni d'activer le Cleaner V2 en
mode destructif sur les bibliothèques réelles. Un mécanisme
d'exclusion/co-ordination externe ou une acceptation explicite
de ce risque devra précéder toute bascule de production.
