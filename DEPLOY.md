# Mettre SagaStory en ligne

SagaStory tourne dans Docker : le site (`web`), le fabricant de vidéos (`worker`),
les tâches automatiques (`scheduler`), PostgreSQL et Redis. Le site ne répond que
sous le nom de domaine de `BASE_URL` (sagastory.fr) : il refuse tout autre nom.

## 1. Nom de domaine

Chez Hostinger, dans la zone DNS de sagastory.fr, faire pointer `@` et `www`
(enregistrements A) vers l'adresse IP du serveur.

## 2. Réglages

Sur le serveur, dans le dossier du projet :

```bash
cp .env.example .env
```

Remplir `.env` : `SECRET_KEY`, `POSTGRES_PASSWORD` et `SETUP_TOKEN` avec des valeurs
au hasard. Ce fichier reste sur le serveur, jamais dans Git.

## 3. Démarrer

```bash
docker compose up -d --build
```

Le site écoute seulement sur le serveur lui-même (port 8100), pas sur Internet.

## 4. HTTPS avec le Caddy déjà présent

Le serveur a déjà un Caddy (celui de GangScan) qui tient les ports 80 et 443.
On lui ajoute un bloc à part pour sagastory.fr, sans toucher au bloc de
gangnairobi.tech :

```bash
docker network connect <réseau-du-caddy> sagastory-web-1
```

```caddyfile
sagastory.fr {
    encode gzip
    request_body {
        max_size 2MB
    }
    reverse_proxy sagastory-web-1:8000
}

www.sagastory.fr {
    redir https://sagastory.fr{uri} permanent
}
```

Puis recharger Caddy. Caddy obtient tout seul le certificat HTTPS.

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
