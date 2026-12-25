# SeedRelay V2 — Contrat opérationnel Cleaner V2 (3 décembre 2026)

## 1. Portée réelle (apply qBit + disque/pins effectif, dry-run par défaut)

Par défaut (`cleaner.enabled=false`, `cleaner.dry_run=true`), aucun nettoyage n'est exécuté.
Lorsque `cleaner.enabled=true` et `cleaner.dry_run=false` (avec seuils non nuls `min_ratio > 0` ou `min_seed_days > 0`), SeedRelay V2 exécute un apply complet sans `ExternalExclusionContract` :

1. **Retrait d'inscription qBittorrent (`api_stage`)** :
   - Préconditions vérifiées avant chaque exécution : queue PIM drainée (`check_queue`), verrou interne `flock` (`/state/operation.lock`), sélection et revalidation (`Revalidator`) des groupes éligibles, seuils et exclusions (`keep_hashes`, `protect_categories`, `orphans`), guards/pins (`preflight_guards`), preuve média (`media_proof`), absence de références inconnues (`HARDLINK_ALIAS_UNKNOWN`, `PROTECTED_SYMLINK_REFERENCE`, `REFERENCE_GRAPH_INCOMPLETE`).
   - Export durable du fichier `.torrent` (`torrents/export`, mode `0600` + `fsync`) avant toute mutation qBit.
   - `torrents/stop`, revalidation complète (`Revalidator` + `preflight_guards` + `media_proof`), persistance durable de `delete_intent`, puis `torrents/delete` avec `deleteFiles=false` exclusivement (`API_DELETE_FILES` bloque toute autre valeur).
2. **Nettoyage disque et pins (`engine.filesystem_stage(..., revalidate=verify, external_exclusion=False)`)** :
   - Vérification des références restantes (`remaining_references`) avant toute suppression disque.
   - Avant chaque `unlink_safe` : `media_proof(g)`, `Revalidator` complet, vérification `HARDLINK_COUNT_CHANGED` (`st_nlink`), persistance de `unlink_intent`, vérification de l'identité inode (`sig`) et traversée `O_NOFOLLOW` sur les parents.
   - Seuls les liens symboliques `Downloads` prouvés (`SYMLINK_NOT_PROVEN_CLEANABLE`), les alias non-média et les pins `.pim-seed-*.keep` éligibles sont supprimés ; les chemins médias (`/Movies`, `/TV`) ne sont jamais ciblés ni mutés.
   - Retrait des guards (`retire_guard`) après revalidation.
   - Journal transactionnel durable (`/state/cleaner/transaction.json`) maintenu reprenable (`torrents_removed`) jusqu'au `Revalidator` final et à l'écriture durable de l'archive (`transactions/<id>.json`), puis terminalisé (`done`) ; reprise explicite (`service.py resume`) sur états ambigus (`MUTATION_UNRECONCILED`, `DELETE_OUTCOME_REQUIRES_REVIEW`, interruption pendant `unlink`, `PIM_IMPORT_PENDING`, ou frontière archive/commit).
3. **Gestion d'anomalie et notifications** :
   - Sur anomalie détectée : arrêt du groupe, conservation du journal/intent, aucune réussite déclarée, aucun retry aveugle.
   - Spool Unraid (`/state/notifications/pending`) et Telegram si configuré côté Unraid : résumé quotidien et alerte critique dédupliquée (`critical-<16hex>.json`) sans secrets incluant code, transaction/groupe, action bloquée et besoin de revue manuelle ; en cas d'échec temporaire de spool après `DISARMED.json`, persistance de `/state/CRITICAL_ALERT_PENDING.json` et reprise dédupliquée (y compris au redémarrage) sans réarmer PIM/Cleaner.

## 2. Risques résiduels acceptés et limites de détection

L'apply normal fonctionne sans `ExternalExclusionContract` (aucun arrêt de service, aucun socket Docker, aucun privilège supplémentaire). Les contrôles métier réduisent la fenêtre d'exposition mais **n'offrent pas de risque nul**. Les courses POSIX/API suivantes ne sont **pas détectables atomiquement** entre la dernière vérification et l'appel système final et sont **explicitement acceptées** par décision propriétaire (03/12/2026) :

1. **Course `stat` / `unlink` (`unlink_safe`) et remplacement d'inode (`os.replace`)** :
   - POSIX ne fournit pas d'`unlink` conditionné à l'inode. Un producteur externe peut remplacer un fichier entre `lstat` et `unlinkat`.
2. **Disparition simultanée d'un média après `media_proof`** :
   - Si Radarr/Sonarr supprime la copie bibliothèque entre `media_proof(g)`/`Revalidator` et `unlink_safe(pin)`, le pin est supprimé alors que la dernière copie vient de disparaître.
3. **Ajout de hardlink entre le contrôle `st_nlink` et `unlink_safe`** :
   - Un lien créé juste après `st_nlink == len(survivors)` et avant `unlink_safe` est détecté seulement au `Revalidator` suivant (`FILESYSTEM_CHANGED`).
4. **Cross-seed tardif** :
   - Enregistré dans qBittorrent après le dernier `Revalidator` et avant `torrents/delete` : détecté par `remaining_references` (`NEW_TORRENT_REFERENCE`) avant le disque ; enregistré après le dernier `Revalidator` et avant `unlink_safe` : l'entrée disque peut être supprimée avant que le `Revalidator` suivant ne bloque (`REFERENCE_GRAPH_INCOMPLETE` / `NEW_TORRENT_REFERENCE`).

## 3. Preuves de tests (fixtures synthétiques uniquement)

- `production/v2/tests/test_cleaner_v2_operational.py` : apply nominal (retrait qBit `deleteFiles=false`, export `.torrent`, suppression pins/alias éligibles, retraite guard, préservation média), seuils/exclusions, orphelins éligibles sans torrent, races cross-seed, swap d'inode, disparition média, références inconnues, erreurs API + reprise, crash/reprise après `api_stage` et pendant `unlink`, protections queue/guards, notifications critiques dédupliquées sans secrets.
- `production/v2/tests/test_cleaner_interleavings.py` : preuves des courses TOCTOU non détectables (documentées comme risque accepté), reprise après crash `unlink` sans `ExternalExclusionContract`, invariants queue/lock.
- `production/v2/tests/test_safety_and_audit.py` : validation contrat, rejet d'un `ExternalExclusionContract` invalide, audit/dry-run sans mutation, cohérence template/config.
