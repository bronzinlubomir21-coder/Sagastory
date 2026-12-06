FROM caddy:2-alpine
# Le Caddyfile est intégré à l'image : le gestionnaire Docker de Hostinger ne garde
# pas les autres fichiers du dépôt à côté de docker-compose.yml (un montage échouerait).
COPY Caddyfile /etc/caddy/Caddyfile
