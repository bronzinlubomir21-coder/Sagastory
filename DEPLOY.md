# Mettre SagaStory en ligne

SagaStory tourne dans Docker : le site (`sagastory-web`), le HTTPS (`caddy`), le fabricant de vidéos (`worker`),
celui des vidéos longues Élite, Prestige et Diamant (`worker-long`, sa propre file pour ne pas bloquer les autres),
les tâches automatiques (`scheduler`), PostgreSQL et Redis. Le site ne répond que
sous le nom de domaine de `BASE_URL` (sagastory.fr) : il refuse tout autre nom.

## 1. Nom de domaine

Chez Hostinger, dans la zone DNS de sagastory.fr, faire pointer `@` et `www`
(enregistrements A) vers l'adresse IP du serveur.

## 2. Démarrer

Le projet s'installe avec le gestionnaire Docker de Hostinger, depuis ce dépôt GitHub
(branche `master`, gardée identique à `main`). Variables à donner au projet, jamais
dans Git : `SECRET_KEY`, `POSTGRES_PASSWORD`, `SETUP_TOKEN` (valeurs au hasard).

## 3. HTTPS

Le service `caddy` du projet tient les ports 80 et 443 et obtient tout seul le
certificat HTTPS de sagastory.fr (Let's Encrypt). Sa configuration est dans
`Caddyfile` ; www.sagastory.fr renvoie vers sagastory.fr. Aucun autre projet du
serveur ne doit utiliser les ports 80 et 443.

## 4. Site fermé au départ

Tant que l'admin n'a pas cliqué sur « Ouvrir le site au public » (tableau de bord),
les visiteurs voient « Bientôt disponible ». L'admin connecté voit tout le site.

## 5. Compte admin

1. Ouvrir `https://sagastory.fr/setup/<SETUP_TOKEN>` et choisir le mot de passe.
   Ce lien ne marche qu'une fois.
2. Scanner le QR code avec une application d'authentification (double vérification,
   obligatoire pour l'admin).
3. Dans Réglages : saisir les clés (Anthropic, OpenAI ou fal.ai, Stripe, mot de
   passe de contact@sagastory.fr), puis cliquer sur « Initialiser Stripe ».
4. Compléter les informations légales (Réglages ▸ Mentions légales). Tant qu'elles
   manquent, les pages légales affichent des cases entre crochets.
5. Le tableau de bord montre la liste « Avant d'ouvrir le site ». Quand tout est
   vert, activer l'indexation par les moteurs de recherche.

## Téléphone de double vérification perdu

```bash
docker compose exec db psql -U saga -d saga -c "update users set totp_enabled=false, totp_secret_enc=null, totp_last_step=null where role='admin';"
```

À la connexion suivante, un nouveau QR code s'affiche.

## Sauvegarde de la base

```bash
docker compose exec db pg_dump -U saga saga | gzip > sagastory-$(date +%F).sql.gz
```

Les vidéos sont dans le volume Docker `sagastory_media`.
