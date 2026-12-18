# Migration & Déploiement de la Passerelle WhatsApp ANEM Rabat (Dell → VPS Oracle Cloud ARM64)

Architecture 100 % portable, sans Chromium/Puppeteer, sans IP ni chemin codé en dur :
- **FastAPI ANEM Rabat** (`--workers 1`, SQLite WAL) met les confirmations de recensement en file dans `whatsapp_outbox`.
- **Passerelle Baileys (`whatsapp-gateway/`)** tourne en local uniquement (`127.0.0.1:3015`), protégée par `X-API-Key`.

---

## 1. Sauvegarde et transfert vers le VPS Oracle Cloud ARM64

Depuis le serveur source (ou votre poste), transférez le projet **sans** `node_modules/` ni `.venv/` :

```bash
# Sauvegarde propre de la base SQLite avant transfert
python3 -c "import sqlite3; s=sqlite3.connect('/opt/anemrabat/data/anemrabat.db'); d=sqlite3.connect('/tmp/anemrabat.db.bak'); s.backup(d); d.close(); s.close()"

# Synchronisation vers le VPS Oracle ARM64
rsync -avz --exclude '.venv' --exclude 'whatsapp-gateway/node_modules' --exclude '__pycache__' \
  /opt/anemrabat/ ubuntu@<IP_VPS_ORACLE>:/opt/anemrabat/
```

> **Session WhatsApp (`auth_info/`)** : vous pouvez soit copier `whatsapp-gateway/auth_info/` pour garder le lien existant (en arrêtant d'abord l'ancienne passerelle pour éviter un conflit de session), soit repartir proprement et scanner un nouveau QR code.

---

## 2. Configuration `.env` sur le VPS cible

### a) Passerelle `whatsapp-gateway/.env`
Générez une clé API aléatoire partagée et créez le fichier sans éditeur interactif :

```bash
cd /opt/anemrabat/whatsapp-gateway
WA_KEY="$(node -e "console.log(require('crypto').randomBytes(32).toString('hex'))")"
cat > .env <<EOF
WA_HOST=127.0.0.1
WA_PORT=3015
WA_API_KEY=${WA_KEY}
WA_AUTH_DIR=./auth_info
WA_LOG_LEVEL=info
EOF
chmod 600 .env
```

### b) Application FastAPI `/opt/anemrabat/.env`
Ajoutez (ou mettez à jour) les variables WhatsApp avec **la même `WA_API_KEY`**, en commençant avec `WA_ENABLED=false` :

```bash
cat >> /opt/anemrabat/.env <<EOF
WA_ENABLED=false
WA_GATEWAY_URL=http://127.0.0.1:3015
WA_API_KEY=${WA_KEY}
WA_TIMEOUT_SEC=10
WA_MIN_DELAY_SEC=5
WA_MAX_DELAY_SEC=15
WA_RATE_PER_MIN=6
WA_MAX_RETRIES=5
WA_TEST_ALLOWLIST=
EOF
```

---

## 3. Installation Node.js (ARM64) et dépendances Baileys

Sur Ubuntu ARM64 (Node 22 LTS recommandé) :

```bash
cd /opt/anemrabat/whatsapp-gateway
# Si package-lock.json est present :
npm ci --omit=dev
# Sinon :
npm install --omit=dev
```

---

## 4. Liaison initiale de la SIM dédiée (QR code)

1. Lancez la passerelle une première fois (ou via systemd, étape 5) :
   ```bash
   cd /opt/anemrabat/whatsapp-gateway && npm start
   ```
2. Vérifiez l'état et récupérez le QR code en local uniquement :
   ```bash
   curl -s http://127.0.0.1:3015/health
   curl -s -H "X-API-Key: ${WA_KEY}" http://127.0.0.1:3015/status
   # Sauvegarder la page HTML du QR pour l'ouvrir localement (ou tunnel SSH -L 3015:127.0.0.1:3015) :
   curl -s -H "X-API-Key: ${WA_KEY}" "http://127.0.0.1:3015/qr?format=html" -o /tmp/wa-qr.html
   ```
3. Sur le téléphone de la SIM dédiée ANEM Rabat : **WhatsApp → Appareils connectés → Connecter un appareil** → scannez le QR.
4. Confirmez que `GET /status` renvoie `"connected": true`.

---

## 5. Activation systemd et bascule en production

1. Installez le service à partir du modèle fourni (en vérifiant `User=` et les chemins) :
   ```bash
   sudo cp /opt/anemrabat/whatsapp-gateway/anemrabat-wa.service.example /etc/systemd/system/anemrabat-wa.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now anemrabat-wa.service
   sudo systemctl status anemrabat-wa.service --no-pager
   ```
2. Testez d'abord sur votre propre numéro en renseignant `WA_TEST_ALLOWLIST=+2126XXXXXXXX` dans `/opt/anemrabat/.env`, passez `WA_ENABLED=true`, puis redémarrez le service FastAPI (`--workers 1`).
3. Vérifiez l'état depuis `/admin/settings` (onglet **Sécurité & Sauvegarde → Confirmations WhatsApp**) ou en CLI :
   ```bash
   cd /opt/anemrabat && .venv/bin/python -m whatsapp_outbox status
   ```
4. Une fois le test validé, videz `WA_TEST_ALLOWLIST=` et redémarrez FastAPI.
