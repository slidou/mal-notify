# MAL Notify

Notifications Discord lorsque de nouvelles fiches anime ou manga sont acceptées sur MyAnimeList. Les deux suivis sont indépendants et s'exécutent toutes les cinq minutes via GitHub Actions (selon sa disponibilité).

## Configuration

Python 3.12 : `pip install -r requirements.txt`.

Dans **Settings > Secrets and variables > Actions**, configurer `WEBHOOK_URL` et, si nécessaire, `WEBHOOK_MANGA_URL`. Activer le workflow. Les URL restent dans les secrets.

Le premier passage est silencieux. Les états `state.json` et `state_manga.json` doivent être conservés. En cas de `delivery_uncertain`, vérifier le salon Discord avant toute réconciliation : ne pas réinitialiser l'état.

Les tests hors réseau sont exécutés automatiquement par le workflow.

Projet complémentaire : [AnimeCompletionTracker](https://github.com/slidou/animecompletiontracker).
