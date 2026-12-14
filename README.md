# ANEM Rabat — Application Web Associative (FastAPI + SQLite WAL)

Portail communautaire rapide sur 4G et administrable depuis un smartphone pour l'**Association des Nigériens Élèves, Étudiants et Stagiaires au Maroc — Sous-section Rabat (ANEM Rabat)**.

## Architecture & Stack Technique

- **Backend :** Python 3.11+, FastAPI, Uvicorn (ASGI), SQLite en mode **WAL** (`PRAGMA journal_mode=WAL`, clés étrangères actives).
- **Templates & Frontend :** Jinja2, CSS moderne responsive mobile-first (contrastes WCAG AA/AAA, zéro framework lourd), JavaScript vanilla léger.
- **Médias :** Conversion et compression automatique en **WebP** via Pillow lors de la migration et des uploads admin, `loading="lazy"`, vidéos à la demande sans `autoplay`.
- **SEO & Partage WhatsApp :** Favicon, icônes PWA + image Open Graph `1200×630` + balises `og:*` dans `static/uploads/brand/`.
- **Administration (`/admin`) :** Protégée par `SessionMiddleware` (`itsdangerous`), mot de passe hashé PBKDF2-SHA256 en variable d'environnement, jetons CSRF sur toutes les actions mutantes.

## Structure du projet

```text
anemrabat/
├── main.py                  # Application FastAPI, SessionMiddleware, StaticFiles, gestion 404
├── config.py                # Variables d'environnement, PBKDF2-SHA256, CSRF, helpers WhatsApp
├── database.py              # Connexion SQLite (WAL) & création du schéma
├── models.py                # Requêtes métier, archivage auto, expiration 30j, stats SQL, .ics
├── media.py                 # Compression WebP Pillow & optimisation vidéo FFmpeg
├── posters.py               # Générateur de QR codes PNG pour le Studio Affiches
├── ai_search.py             # Assistant de recherche interne (Gemini + repli SQLite)
├── seed.py                  # Initialisation SQLite et données de démarrage
├── routers/
│   ├── __init__.py          # Contexte global Jinja2, flash messages
│   ├── public.py            # Pages publiques (/, /guide, /carte-sejour, /logement, /evenements, /galerie, /bureau, /contact)
│   └── admin.py             # Back-office /admin (dashboard SQL, export CSV, CRUD complet, settings)
├── templates/               # Templates publics + templates/admin/
├── static/
│   ├── css/                 # main.css & admin.css
│   ├── js/                  # app.js & checklist.js (localStorage + partage WhatsApp)
│   └── uploads/             # Médias WebP, favicon, OG image, vidéos
├── deploy/
│   ├── anemrabat.service    # Unit systemd prête pour Linux / ARM
│   └── nginx-anemrabat.conf # Reverse proxy Nginx + cache statique
└── requirements.txt
```

## Lancement en local

```bash
# 1. Créer et activer l'environnement virtuel
python -m venv .venv
# Windows PowerShell :
.\.venv\Scripts\Activate.ps1
# Linux / macOS :
source .venv/bin/activate

# 2. Installer les dépendances
pip install -r requirements.txt

# 3. Initialiser SQLite + migrer & compresser les médias existants en WebP
python seed.py

# 4. Lancer le serveur de développement
uvicorn main:app --reload
```

Ouvrir :
- Site public : `http://127.0.0.1:8000`
- Back-office admin : `http://127.0.0.1:8000/admin`
  - Identifiants de développement par défaut (si `.env` non configuré) : **`admin`** / **`anemrabat2026`**

## Déploiement en production (`anemrabat.site` — Linux / ARM + Uvicorn + systemd + Nginx)

1. Copier le dossier de l'application sur le serveur (`/var/www/anemrabat`) sans `.venv` ni `__pycache__`.

2. Copier `.env.example` vers `.env` et générer des secrets forts :
   ```bash
   cp .env.example .env
   python -c "import secrets; print('SECRET_KEY=' + secrets.token_urlsafe(32))"
   python -c "from config import hash_password; print('ADMIN_PASSWORD_HASH=' + hash_password('VotreMotDePasseSolide'))"
   ```
   Vérifier dans `.env` sur le serveur : `SITE_URL=https://anemrabat.site`, `HTTPS_ONLY=true` et `GEMINI_API_KEY=...` (optionnel).
   Installer `ffmpeg` (`sudo apt install -y ffmpeg`) pour l'optimisation des vidéos et miniatures.

3. Installer le service systemd (`deploy/anemrabat.service`, configuré en `--workers 1` pour SQLite + cache mémoire cohérent) :
   ```bash
   sudo cp deploy/anemrabat.service /etc/systemd/system/anemrabat.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now anemrabat
   ```

4. Configurer Nginx (`deploy/nginx-anemrabat.conf`) puis activer HTTPS avec Certbot (obligatoire pour la PWA et `HTTPS_ONLY=true`) :
   ```bash
   sudo cp deploy/nginx-anemrabat.conf /etc/nginx/sites-available/anemrabat
   sudo ln -s /etc/nginx/sites-available/anemrabat /etc/nginx/sites-enabled/
   sudo nginx -t && sudo systemctl reload nginx
   sudo certbot --nginx -d anemrabat.site -d www.anemrabat.site --redirect
   ```

## Règles métier automatisées

- **Passation zéro code :** Tous les numéros WhatsApp (SG, SGA, Logement, Académique, Communication), l'email officiel, l'Ambassade, les horaires d'homologation et les réseaux sociaux vivent dans la table SQLite `settings`, éditables depuis `/admin/settings`.
- **Événements auto-archivés :** Séparation automatique entre « À venir » (`event_date >= today`) et « Archives » (`event_date < today`).
- **Logement auto-nettoyé :** Les annonces validées de plus de 30 jours disparaissent automatiquement côté public (prolongeables en 1 clic côté `/admin/housing`).
- **Recensement sans doublon :** Chaque inscription à un événement enregistre ou met à jour l'étudiant dans `members` (clé unique sur le numéro WhatsApp normalisé) et alimente immédiatement le tableau de bord SQL + l'export CSV Excel.
