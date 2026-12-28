# Conservation des journaux

La purge du journal d’activités et du journal d’audit s’exécute dans la tâche Celery `accounts.tasks.purge_old_logs`. Le bouton « Purger les anciens journaux » sur `/accounts/activityLog/` lance cette même tâche à la demande. Seuls les événements plus anciens que la durée configurée sont supprimés. La suppression se fait par lots de 500 lignes et une seule purge peut tourner à la fois.

Configurer les variables d’environnement sur l’application, le worker Celery et Celery Beat :

| Variable | Valeur par défaut | Plage ou valeurs |
| --- | --- | --- |
| `AUDIT_LOG_RETENTION_DAYS` | `30` | De 1 à 3650 jours |
| `AUDIT_LOG_PURGE_ENABLED` | `1` | `1`/`true`/`yes` ou `0`/`false`/`no` |
| `AUDIT_LOG_PURGE_HOUR` | `2` | De 0 à 23 |
| `AUDIT_LOG_PURGE_MINUTE` | `0` | De 0 à 59 |

L’heure est dans le fuseau `Africa/Lubumbashi`. Après modification, redémarrer l’application, le worker et Celery Beat. Un seul processus Beat doit être actif par environnement. En Docker local, démarrer la planification avec `docker compose up -d celery-beat` et vérifier son état avec `docker compose ps celery-beat`. Le déploiement Kubernetes dispose déjà d’un déploiement Beat à une réplique.

La purge planifiée et la purge manuelle utilisent le même verrou de base de données ; si une purge tourne déjà, la seconde est ignorée. Désactiver la planification n’empêche pas une purge manuelle autorisée.
