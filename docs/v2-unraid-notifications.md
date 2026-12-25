# SeedRelay V2 — Notifications Unraid facultatives

## Configuration

Dans `/config/config.json` (V2), l'option est **désactivée par défaut** :

```json
"notifications": {
  "enabled": false,
  "provider": "unraid"
}
```

- `enabled: false` : aucun message, aucune demande écrite dans le spool.
  Pas de relais hôte nécessaire.
- `enabled: true` : un rapport à la fin du Cleaner planifié (y compris
  zéro suppression), `warning` en cas d'anomalie ou de passage différé,
  `alert` en cas de désarmement critique (PIM ou Cleaner).
- Le fournisseur est **Unraid uniquement** pour cette version. Pas de bot,
  identifiants Telegram, webhook ni serveur SMTP dans SeedRelay.
- Le rapport agrège **tous les groupes du passage** : nombres de torrents
  et de symlinks supprimés, jusqu'à 6 noms de torrents, anomalies et
  différences d'espace libre observées sur les racines natives. Ce dernier
  chiffre peut inclure des écritures concurrentes et n'est pas une économie
  causalement prouvée.
- Les opérations historiques d'archivage des anciens guards Radarr du Cleaner
  hôte `rc1.8/rc1.9` ne sont **pas encore intégrées** dans le moteur de
  nettoyage V2. Ne pas présenter une telle métrique comme active en V2.

## Pourquoi un petit relais sur l'hôte ?

Le conteneur unique SeedRelay garde ses droits minimaux :
UID 99:100, `read_only`, `cap_drop=ALL`, sans socket Docker, sans
`/boot`, sans commande `notify` ni token Telegram.
La commande native `/usr/local/emhttp/webGui/scripts/notify` n'existe que
sur l'hôte Unraid. Le relais est donc **une petite tâche cron native à
l'hôte**, pas un second conteneur ni un daemon. Il réutilise la même zone
persistante `/state` déjà montée pour SeedRelay.

Le Cleaner écrit les demandes JSON dans
`/state/notifications/pending/`. Le script hôte
`production/v2/host/unraid-notify-relay.py` les récupère depuis le
chemin **physique** correspondant du share appdata et appelle le service
de notification Unraid avec `normal 4`, `warning 4` ou `alert 4`,
c'est-à-dire l'agent configuré (Telegram dans l'installation actuelle),
sans modifier les préférences de notifications générales d'Unraid.

Chaque demande est revendiquée par déplacement atomique vers
`processing/` avant appel de `notify`, puis déplacée vers `sent/`
ou `failed/`. Pas de deuxième envoi automatique. Si l'hôte tombe
pendant l'appel, elle reste en `processing/` (livraison incertaine,
inspection manuelle requise). Un retour 0 confirme seulement la
**soumission à Unraid**, pas la réception Telegram.

## Mise en place lors du déploiement V2

**Ne pas exécuter cette installation sur un hôte en production tant que V2 n'a pas été
validé et qu'un Cleaner hôte séparé est encore actif.**

1. Activer `notifications.enabled=true` dans la configuration V2,
   vérifier qu'un seul conteneur SeedRelay partage le répertoire d'état,
   puis démarrer l'instance. Elle crée le répertoire
   `/state/notifications/pending`.
2. Sur Unraid, copier uniquement le script du paquet V2
   `production/v2/host/unraid-notify-relay.py` vers
   `/boot/config/plugins/seedrelay/unraid-notify-relay.py`
   et le conserver en `0600`, appartenant à root.
3. Enregistrer une seule tâche native persistante, par exemple dans
   `/boot/config/plugins/dynamix/seedrelay-notify.cron` :

   ```cron
   */1 * * * * /usr/bin/python3 /boot/config/plugins/seedrelay/unraid-notify-relay.py --spool /mnt/user/appdata/seedrelay/state/notifications >> /var/log/seedrelay-notify.log 2>&1
   ```

   Adapter le chemin hôte du state **au chemin réel**, jamais un chemin
   exemple. Sur Unraid, la commande `update_cron` reconstruit les crons
   à partir des fichiers persistants de plugins. Le fichier dans
   `dynamix/` est chargé par cette commande. Ne pas créer un
   second cron dans `crontab -e`.
   Pour une rotation native persistante de `/var/log/seedrelay-notify.log`,
   copier `production/deploy/unraid/seedrelay-notify.logrotate` vers
   `/boot/config/plugins/seedrelay/seedrelay-notify.logrotate` et l'installer
   dans `/etc/logrotate.d/seedrelay-notify` au démarrage de l'array
   (le relais émet des lignes JSON structurées `component: "host-relay"`
   uniquement lors d'une livraison, d'un échec ou d'un état `uncertain`, sans bruit idle).
4. Tester le relais avec des fichiers QA générés par SeedRelay,
   sans pointer vers le vrai spool et sans envoyer au bot de production.
   Puis contrôler une seule notification de test via le canal natif
   et comparer `pending/`, `sent/`, `failed/`, `processing/`.
5. Pendant la **bascule de Cleaner vers V2**, désactiver le cron du
   Cleaner séparé pour éviter deux nettoyages et deux rapports.
   Ne pas arrêter/modifier le Cleaner actuel durant la QA.

## Rétablissement et limites

- Pour désactiver les notifications : passer à `enabled=false`,
  redémarrer V2 à une frontière transactionnelle. Ne pas supprimer les
  demandes déjà en attente : leur traitement reste géré par l'hôte.
- Pour désinstaller le relais : supprimer seulement le fichier cron
  `seedrelay-notify.cron` et relancer `update_cron`, après vérification
  des dossiers `pending/processing`. Conserver le spool pour audit.
- Une indisponibilité de notification n'interrompt pas les migrations
  ou le Cleaner ; les rapports persistent jusqu'à leur lecture par le
  relais. Si le spool ne peut pas être écrit, SeedRelay signale un
  diagnostic sans désarmer les transactions.
- Les événements de désarmement sont conservés dans `DISARMED.json`
  indépendamment du canal.
- Une panne sévère (crash brutal, stockage plein) peut aussi empêcher la
  création du rapport. La notification est une aide au diagnostic,
  **pas un dispositif de supervision garanti**.

## Comportement et périmètre

- Les tests unitaires et d'entrypoint (non-root, réseau `none`, racine en
  lecture seule) vérifient `enabled=false`, `enabled=true`, la validation
  stricte du JSON, le bilan multi-groupes, l'avertissement sans suppression,
  l'alerte critique, le refus de fichiers invalides ou symlinks, l'archivage
  `sent/failed` et l'absence d'envoi automatique en doublon.
- Le relais hôte `unraid-notify-relay.py` est inclus dans le paquet ; il
  n'est **pas exécuté dans l'image Docker**.
- Aucune tâche cron Unraid, notification supplémentaire, configuration
  Telegram, média, ou queue PIM de production n'a été modifiée.
- **Blocage distinct du projet V2** : la suite complète des tests
  d'intégration V2 échoue avec le code Cleaner actuellement présent
  dans le dépôt (`SCAN_ROOT_NOT_USER_SHARE`) : la classe de scan
  historique suppose le namespace hôte `/mnt/user`, alors que V2
  utilise les montages Docker `/data`, `/media` et `/storage`.
  **La même erreur a été reproduite sur l'archive Git HEAD antérieure
  à la modification (19 tests : 12 erreurs, 2 échecs).** Ce n'est donc pas
  une régression introduite par les notifications. Il faut réconcilier
  le scanner sans relâcher ses garanties **avant de déclarer V2 GO**.
  Les tests notification isolés et les tests de démarrage de l'image
  ne prouvent pas le fonctionnement complet du Cleaner V2.
