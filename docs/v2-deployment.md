# SeedRelay V2 — installation isolée, mise à jour et rollback

Version candidate `2.0.0-beta.1`. **Cleaner V2 est en `dry_run=true` par défaut.**
La rotation Docker `json-file` (`10m` × `3`) est déclarée dans `production/v2/compose.yml` et `production/v2/seedrelay.xml` sans modification globale du démon Docker.
La rétention `/state` (30j journaux PIM / JSONL bornés, 90j rapports Cleaner quotidiens `/state/cleaner/reports/`, 90j `notifications/sent/` avec `receipts.json` anti-rejeu) ignore les fichiers inconnus, vérifie symlinks/ownership et ne purge aucun historique existant au premier déploiement.
Lorsque `cleaner.enabled=true` et `cleaner.dry_run=false` avec seuils non nuls,
Cleaner V2 est opérationnel sous contrôles validés (voir `v2-cleaner-contract-20261203.md`).

Les chemins et disques d'exemple ne sont pas des valeurs imposées.
Le template Unraid, les variables Compose et la topologie modifiable sont décrits
[dans la configuration générique](v2-portable-configuration.md).
L'activation de PIM, Cleaner, les seuils ratio/jours et les
notifications Unraid sont décrits dans [les paramètres des modules](v2-module-settings.md).
Tous sont désactivés par défaut à l'exception du mode
simulation du Cleaner.
Un conteneur, UID/GID 99:100, Node 24 LTS + Python standard, une queue persistante,
un verrou exclusif hérité par le moteur PIM, Cleaner quotidien dans le même processus.
Pas de broker, Docker socket ou privilèges supplémentaires dans le conteneur.
**Option notifications Unraid** : `notifications.enabled=false` par défaut. Si elle est
activée, un petit relais cron hôte facultatif transmet les demandes au mécanisme
natif Unraid. Voir [UNRAID-NOTIFICATIONS](v2-unraid-notifications.md) pour ses
conditions de sécurité, tests et installation.
Les moteurs de migration et la politique de groupes Cleaner sont réutilisés.

Révision locale du 9 novembre 2026 : `cleaner.max_groups_per_run: null` signifie
sans plafond de groupes, conformément à Cleaner RC1.6. Un entier strictement positif
reste accepté pour une limitation explicite ; zéro, booléens et chaînes sont refusés.
Le JSON exemple reste désactivé/dry-run. Chaque groupe conserve son journal et une
observation complète fraîche ; arrêt en absence de candidat, sur erreur ou SIGTERM.
Les limites de scan, seuils de rétention et exigences de références restent inchangés.
Le passage illimité peut prolonger l'attente des jobs PIM (verrou séquentiel inchangé) ;
aucune performance de ce passage V2 n'est revendiquée sur un serveur réel.

**Réconciliation preview.8 :** le Cleaner **réellement exécuté** par
V2 inclut désormais la revue stricte des jobs Sonarr `BLOCKED`.
Une intégration PIM → qBittorrent vérifie aussi le reclassement après
commit. Voir [revue des BLOCKED](v2-reviewed-blocked-cleaner.md).
Ce travail ne modifie pas le contrat de déploiement : **la fenêtre
d'exclusion externe des producteurs du Cleaner hôte n'existe pas en V2**.
Ne pas activer le nettoyage destructif sans accepter les limites TOCTOU
documentées.

**Décision validée : conserver les stores isolés.**
L'[architecture du worker](v2-worker-architecture.md)
détaille les mécanismes et conditions de reprise des états existants.
Les exemples restent génériques : ne pas les appliquer sans adapter les chemins réels.

## Contrat d'installation accepté

L'administrateur garantit, dans `mount_contract` du JSON :

- les répertoires de pins sont inaccessibles à Arr par **tous** ses montages,
  y compris les aliases larges ; un share dédié `PimPins` hors des shares Arr est recommandé ;
- les pins existent sous les mêmes chemins `/pim-pins/...` dans SeedRelay et
  qBittorrent, en **lecture seule** dans qBittorrent ; Downloads utilise le même
  chemin absolu dans ces deux conteneurs ;
- les racines déclarées couvrent toutes les références concernées. Tous les disques
  susceptibles de contenir les fichiers des shares concernés doivent être déclarés.

Ce sont des assertions administratives, **pas une preuve dynamique** des namespaces
qBittorrent ou Arr. Le test `experiments/v2/namespace-boundary.py` démontre pourquoi
un conteneur sans accès Docker ne peut pas fournir cette preuve.
Un JSON valide ne démontre ni l'accès distant aux pins ni l'absence d'un alias Arr.
Une écriture en place sur l'alias média modifie toujours l'inode partagé : le hardlink
protège contre unlink/remplacement, pas contre cette écriture.

## Installation propre (d'abord QA uniquement)

1. Construire `docker build --platform linux/amd64 -t seedrelay:v2-local .`
   depuis le dépôt ou le paquet `python3 production/v2/package.py`. Aucune image
   publiée n'est nécessaire. L'image de base Node est fixée par digest ; les paquets
   Debian suivent les mises à jour de sécurité au build (image non bit-identique
   si le miroir évolue). L'archive source est déterministe et munie de checksums.
2. Créer des répertoires **nouveaux et isolés** `config` et `state`, appartenant à
   l'UID/GID choisi, permissions 0750/0770. Copier `production/v2/config.example.json`
   vers `config/config.json`. PIM désactivé, Cleaner audit par défaut. Les trois
   fichiers secrets `config/secrets/{qbit-password,radarr-key,sonarr-key}` doivent
   être lisibles par cet UID, mode 0400/0440. Authentification qBit cookie par
   utilisateur/mot de passe ; ne pas réutiliser une clé Bearer comme mot de passe.
3. Adapter **tous** les chemins, endpoints, native_roots et backends au serveur.
   Utiliser la configuration générique du template Unraid ou de Compose avec
   un `topology.json` optionnel et des variables contrôlées. Il n’existe pas
   de détection automatique des disques à partir d’une variable d’environnement.
   Sur chaque Unraid, exécuter `host/unraid-share-audit.py` en lecture seule
   sur la topologie personnalisée pour valider le mode audit.
   Les disques exclus des nouvelles allocations peuvent encore contenir
   des médias et Downloads peut déborder sur d'autres pools/disques.
   Aucun chemin historique d'appdata PIM n'est requis. Créer les répertoires de pins
   sur chaque disque retenu ; SeedRelay ne provisionne pas automatiquement les stores.
   Un backend absent, un doublon physique ou une permission insuffisante bloque.
4. Adapter le template `production/v2/seedrelay.xml` (image locale, pas encore une
   fiche Community Applications publiée) ou le compose adjacent. Chaque disque
   physique doit être monté **une seule fois** à `/storage/<nom>` pour le hardlink.
   Source et destination du hardlink sont sous ce même montage natif. Les chemins
   logiques `/media` et `/pim-pins` servent à l'observation et aux symlinks ; ils ne
   servent pas aux deux extrémités du `link()` physique. Aucun mélange shfs/natif.
5. Vérifier `validate --config /config/config.json`, puis `audit`. `validate`
   contrôle uniquement le schéma et l'intégrité du code. `audit` collecte réellement
   les API et références sans POST de suppression ni unlink. Les résultats détaillés
   restent locaux dans `/state/cleaner/latest-audit.json` (chemins et hashes privés).
6. Pour l'ingestion, monter **seulement** `state/queue` dans Arr sous `/pim-queue`
   en RW, et le hook fourni dans ces conteneurs en RO. Configurer un script Arr
   sur import/upgrade ; garder les autres hooks. Le hook écrit durablement pendant
   que PIM est arrêté. Le chemin source des événements Arr est `/downloads` ;
   leurs mappings de bibliothèque sont dans le JSON. Les namespaces Arr qui ont
   un même préfixe vers des bibliothèques différentes sont refusés par cette version.
7. Vérifier sur fichiers QA la lecture réelle depuis qBit et l'isolation Arr avant
   `pim_enabled=true`. En SeedRelay V2, le Cleaner fonctionne par défaut en mode
   audit/simulation (`dry_run=true`). L'activation destructive (`enabled=true,dry_run=false`)
   requiert des seuils non nuls et l'acceptation des limites TOCTOU documentées.

L'image n'expose aucun port. Les services doivent être joignables sur leur réseau
Docker/LAN : noms DNS d'un réseau Docker personnalisé ou endpoints LAN explicites.
Ne pas monter les secrets, états, pins ou médias réels dans une seconde instance QA.

## Fonctionnement et interruptions

Le superviseur exécute un job PIM à la fois via la queue V3.4 conservée. Il démarre
un processus Node par job/tick ; repos d'une seconde si la queue est vide. Cette
première version privilégie le petit adaptateur à une seconde orchestration.
Les bornes et états de retry PIM restent inchangés. Les BLOCKED ne sont pas effacés.
Cleaner ne stoppe aucun service. Il attend une queue drainée et ne concurrence jamais
une transaction PIM. Exception strictement contrôlée : certains jobs Sonarr
`BLOCKED` ayant été revus par un opérateur peuvent rester dans la queue, **sans être
marqués DONE**, uniquement si leur SHA-256, leurs événements, l'absence de transaction
et l'exclusion de tous leurs hashes sont prouvés à chaque vérification. Voir
[REVUE DES JOBS BLOCKED](v2-reviewed-blocked-cleaner.md) pour le registre
d'administration et les cas de refus. Les hooks restent disponibles pendant
son exécution.

Le scheduler utilise le calendrier `Europe/Paris` : une seule exécution par date,
l'heure répétée d'automne ne double pas le run, une heure inexistante de printemps
est rattrapée au premier tick suivant. Le marqueur est durable avant le run ; pas de
rejeu automatique après crash. Une queue non drainée reporte Cleaner (conservateur).

Avant chaque POST de suppression et chaque unlink, les API Arr, la structure qBit,
les références filesystem et les guards sont relus. Une nouvelle référence ou un
changement bloque ; `deleteFiles=false` est obligatoire. Les POST incertains ne sont
jamais rejoués. **Il reste une course possible entre la dernière observation et la
mutation d'un producteur externe** ; ce mode n'offre pas l'exclusion de l'ancienne
fenêtre de maintenance. Les scans répétés peuvent être coûteux sur de grandes
bibliothèques ; bornes d'entrées/durée, pas de promesse de performance sans mesure.

Un échec de collecte avant toute transaction reporte seulement Cleaner au lendemain ;
PIM continue. Sur erreur critique après ouverture d'un journal : arrêt, `/state/DISARMED.json`, journal conservé. Docker peut
redémarrer le conteneur, mais le verrou de désarmement interdit les mutations. Après
inspection, arrêter le conteneur désarmé, puis lancer une unique instance avec
la commande `resume` et les mêmes volumes : elle réconcilie explicitement le journal Cleaner ; si un DELETE
incertain est encore présent, il reste bloqué. Aucun export torrent n'est réimporté
aveuglément. Le latch ne se retire pas automatiquement. Les torrents éventuellement
pausés restent visibles dans `original_states` pour une reprise contrôlée.

SIGTERM demande l'arrêt à la frontière du job courant. Timeout Docker recommandé :
2 heures. Un SIGKILL peut interrompre une transaction ; les journaux persistent et
une transaction Cleaner incomplète bloque PIM au prochain démarrage. Ne pas lancer
une seconde instance pour « débloquer » une transaction.

## Filesystems et permissions

Avant tout nouveau pin, une sonde crée un fichier **temporaire identifié** dans le
parent physique du média, tente le hardlink vers le store, vérifie inode/device,
nlink et survie après unlink du premier nom, puis retire uniquement ses fichiers QA.
Même mount ID exigé sous Linux ; les erreurs EXDEV/permissions ne provoquent aucune
copie de secours. Un dataset ZFS ou sous-volume Btrfs peut bloquer même sur le même
périphérique. SeedRelay ne déclare pas un filesystem compatible à partir de son nom.
Les parents média et pins doivent donc autoriser cette sonde au compte non-root.

XFS est la référence des moteurs de production précédents. Cette V2 n'a pas encore
été validée nativement sur Btrfs ou ZFS. Les tests Linux synthétiques prouvent
la mécanique, pas la compatibilité de ces environnements.

## Mise à jour et rollback

Arrêter l'unique conteneur à la frontière transactionnelle, vérifier journaux/queue,
sauvegarder la configuration et les états cohérents ; conserver l'ancienne image.
Remplacer uniquement l'image, conserver les mêmes volumes et UID/GID, contrôler
l'intégrité embarquée puis redémarrer une seule instance. Ne jamais restaurer un état
média obsolète après une mutation. Retour arrière logiciel seulement si tous les
journaux sont terminaux et leur schéma compatible ; sinon garder l'arrêt et les preuves.

La migration de la production V1 (paths de guards/pins et queues existants) n'est pas
exécutée ni automatisée ici. Préserver les chemins logiques existants est indispensable
pour une future bascule ; l'installation QA doit avoir des états indépendants.

## Code réutilisé et retiré du chemin actif

- Conservés : queue/événements V3.4, moteurs Radarr/Sonarr, checksums, transactions,
  rechecks PIM, protections d'identité, graphe/politique Cleaner, unlink avec dirfd,
  export torrent et journaux d'intention.
- Adaptés : contrôle local sous contrat, sonde hardlink, secrets API explicites,
  collecte Arr HTTP, topologie native déclarée, callbacks de revalidation Cleaner.
- Exclus de l'image : broker/client/probe hôte, lanceurs hôte, ancien worker autonome,
  installateur hôte et cron. L'ancienne classe de maintenance reste dans le fichier
  historique Cleaner importé pour réutilisation ; elle n'est jamais appelée par V2,
  et l'adaptateur V2 refuse toute opération Docker.
- Historique conservé dans Git : ancien packaging dans `production/tools`,
  `docker/Dockerfile.worker-legacy`, ancien audit Python facultatif.

Références API : [Sonarr OpenAPI](https://github.com/Sonarr/Sonarr/blob/v5-develop/src/Sonarr.Api.V3/openapi.json)
et [qBittorrent WebUI](https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API-%28qBittorrent-4.1%29).
