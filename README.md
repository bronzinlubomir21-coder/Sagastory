# SagaStory

Une idée en une phrase devient une série de vidéos TikTok en épisodes : l'IA écrit
l'histoire, crée les images, enregistre la voix et monte une vidéo verticale avec
sous-titres. À la fin de chaque épisode, le client choisit la suite parmi 3 idées.

Site : https://sagastory.fr (pas encore en ligne).

## Ce qu'il y a dedans

| Partie | Où |
|---|---|
| Pages publiques : accueil, exemples, tarifs, partenaires, aide, contact | `saga/routes/public.py`, `saga/templates/public/` |
| Comptes : inscription, connexion, mot de passe oublié, suppression de compte | `saga/routes/auth.py` |
| Espace client : histoires, fabrication, suites, téléchargement, compte | `saga/routes/app_client.py` |
| Abonnements, packs, codes promo (Stripe) | `saga/routes/billing.py`, `saga/services/billing.py`, `saga/services/promo.py` |
| Espace admin : clients, partenaires, codes, vidéos sans limite, modération, journal, réglages | `saga/routes/admin.py` |
| Fabrication des vidéos : script (Claude), images, voix, montage ffmpeg | `saga/pipeline/` |
| Tâches automatiques toutes les 10 minutes | `saga/scheduler.py` |
| Pages légales (brouillons à compléter) | `saga/templates/legal/` |
| Traduction anglaise | `saga/i18n/en.json` |

Les clés (Anthropic, OpenAI ou fal.ai, Stripe, mot de passe e-mail) ne sont jamais
dans le code : elles se saisissent dans l'espace admin, onglet Réglages, où elles
sont chiffrées. Sans clé, la fabrication marche en mode démonstration (réservé à
l'admin).

## Essayer sur un ordinateur

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
SETUP_TOKEN=un-lien-de-test-assez-long-123 .venv/bin/uvicorn saga.main:app --reload
```

Puis ouvrir http://localhost:8000/setup/un-lien-de-test-assez-long-123 pour créer
le compte admin. Il faut `ffmpeg` installé pour fabriquer les vidéos.

## Tests

```bash
.venv/bin/python -m pytest -q tests
```

## Mise en ligne

Voir [DEPLOY.md](DEPLOY.md).
