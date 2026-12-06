# SagaStory · système de design

Direction : **« salle de cinéma la nuit »**. Fond encre profond, une seule couleur d'action
(ambre, la lumière du projecteur), de grands titres en serif éditorial, des affiches
d'épisodes verticales comme produit vedette. Un mélange de modèles éprouvés :
titres immenses et beaucoup d'air (style Apple), interface sombre précise aux bordures fines
(style Linear / Vercel), tarifs nets et lisibles (style Stripe), rangées d'affiches
d'épisodes (style plateformes de streaming), formats verticaux natifs (style TikTok).
On reprend des principes, jamais le logo, les textes ou les images d'un autre site.

Les valeurs vivent dans `saga/static/css/site.css` (variables `:root`). Les pages utilisent
les noms, jamais les valeurs brutes.

## Couleurs (thème sombre unique)

| Jeton | Valeur | Rôle |
|---|---|---|
| `--bg` | `#0b0d12` | fond de page |
| `--bg-2` | `#10131a` | bandes alternées, pied de page, champs |
| `--card` | `#151922` | cartes, tuiles |
| `--card-2` | `#1c212c` | survol, éléments imbriqués |
| `--line` | `#252b37` | bordures fines |
| `--line-2` | `#343c4b` | bordures appuyées (survol, focus doux) |
| `--text` | `#f4f1ea` | texte principal (blanc chaud) |
| `--muted` | `#a2a9b6` | texte secondaire (contraste 7:1 sur `--bg`) |
| `--accent` | `#f5b43a` | **action** : boutons principaux, liens, focus |
| `--accent-2` | `#ffd27a` | survol de l'ambre, liens sur fond sombre |
| `--accent-ink` | `#1a1305` | texte posé sur l'ambre |
| `--ember` | `#ff6b4a` | accent rare : pastille « Nouvel épisode », « À suivre » |
| `--ok` / `--warn` / `--danger` | `#4fd18b` / `#f5b43a` / `#ff6b6b` | états |

Pas de dégradé violet-bleu, pas de texte en dégradé. L'ambre ne sert qu'aux actions et aux
accents ponctuels ; un halo ambre très léger peut éclairer le haut d'une section.

## Typographie

- **Titres** : Fraunces (variable, auto-hébergée), graisse 600, `opsz` max, léger `SOFT`.
  L'italique sert à souligner une moitié de titre.
- **Texte** : Inter (variable, auto-hébergée), 16 px minimum, interligne 1.6.
- Échelle : 12 · 14 · 16 · 18 · 22 · 28 · 40 · 56–80 (titre d'accueil, `clamp`).
- Lignes de 60 à 75 caractères (`max-width: 36rem` pour les paragraphes d'intro).
- Sur-titres (`.eyebrow`, `.pill`) : 13 px, graisse 600, sans majuscules forcées.

## Espacement et mise en page

- Échelle en base 4 : 4 · 8 · 12 · 16 · 24 · 32 · 48 · 64 · 96 · 128.
- Sections : `--section` = `clamp(4.5rem, 10vw, 8rem)` en haut et en bas.
- Largeur : 1200 px (`.wrap`), 720 px (`.narrow`), marges 20 px sur téléphone.
- On alterne texte à gauche / visuel à droite ; pas de pages entièrement centrées.

## Formes et profondeur

- Rayons : 8 (`--radius-sm`), 14 (`--radius`), 24 (`--radius-lg`), plein pour les pilules.
- Ombres : `--shadow` (cartes flottantes) et `--glow` (halo ambre des éléments vedettes).
- Bordures de 1 px `--line` partout ; pas d'effet verre sauf la barre du haut.

## Composants

- **Bouton principal** `.btn` : ambre plein, texte encre, pilule ; survol plus clair et
  léger relief ; focus anneau ambre ; désactivé à 45 %.
- **Bouton secondaire** `.btn-ghost` : transparent, bordure `--line-2`, texte clair.
- **Lien discret** `.more` : texte ambre clair + flèche.
- **Cartes** `.card`, **tuiles** `.tile` (grille « bento » de tailles différentes).
- **Affiche d'épisode** `.poster` : format 9:16, coins 22 px, puce « Généré par IA »,
  numéro d'épisode, sous-titre centré façon TikTok, « À suivre… ».
- **Champs** : fond `--bg-2`, bordure `--line`, focus ambre.
- **Barre du haut** : collante, fond encre translucide flouté, bouton principal à droite.
- **Pied de page** : colonnes Produit / Aide / Légal, langues.

## Images et icônes

- Icônes : un seul jeu, **Lucide** (traits 1,75 px, licence ISC), via `{{ icon("nom") }}`.
  Jamais d'emoji à la place d'une icône.
- Illustrations : affiches d'épisodes en aplats (`static/img/posters/*.svg`), même grain
  léger, une lumière chaude par scène. Elles montrent le produit (une série verticale) et
  ne représentent aucune personne réelle.
- Mouvement : discret (apparition au défilement, curseur qui clignote), désactivé si
  l'appareil demande moins d'animations.
