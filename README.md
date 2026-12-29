# MAL Notify

Notifications Discord des nouvelles fiches anime et manga acceptées sur MyAnimeList.

- Suivis anime et manga indépendants, avec webhooks et états distincts.
- Vérification planifiée toutes les cinq minutes via GitHub Actions (délai réel variable).
- Initialisation silencieuse, file d'attente jusqu'à validation et dix notifications maximum par type et par exécution.

## Installation

Python 3.12 : `pip install -r requirements.txt`.

Dans GitHub, **Settings > Secrets and variables > Actions**, créer `WEBHOOK_URL` (anime) et, en option, `WEBHOOK_MANGA_URL` (manga ; sinon le webhook anime). Activer le workflow. Ne jamais placer ces URL dans le code.

Les fichiers `state.json` et `state_manga.json` conservent les entrées suivies ; ne pas les supprimer ni les réinitialiser. Les entrées non validées expirent après 120 jours. Une indisponibilité ou un changement de la source peut retarder la détection.

Dans Actions, une fiche est réservée sur la branche Git avant son envoi. Un conflit Git bloque le POST. Si le runner s’arrête après la réservation, la fiche reste en `delivery_uncertain`. Vérifier le salon avant de retirer ce marqueur ou de déplacer l’identifiant vers `notified`. L’état des alertes techniques est sauvegardé en fin de passage. Une interruption avant cette sauvegarde peut faire répéter une alerte technique.

Tests hors réseau : `python -m unittest discover -s tests -v`.
