/**
 * Passerelle WhatsApp Baileys dediee a ANEM Rabat.
 * - Ecoute uniquement sur WA_HOST (defaut 127.0.0.1) et WA_PORT (defaut 3015).
 * - Aucun Chromium / Puppeteer, compatible Node 22 sur x86_64 et ARM64 (Oracle Cloud).
 * - Authentification stricte par header X-API-Key sur /status, /qr et /send.
 */

import 'dotenv/config';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import express from 'express';
import pino from 'pino';
import QRCode from 'qrcode';
import { Boom } from '@hapi/boom';
import makeWASocket, {
  DisconnectReason,
  fetchLatestBaileysVersion,
  useMultiFileAuthState,
} from '@whiskeysockets/baileys';

const WA_HOST = (process.env.WA_HOST || '127.0.0.1').trim();
const WA_PORT = Number.parseInt(process.env.WA_PORT || '3015', 10) || 3015;
const WA_API_KEY = (process.env.WA_API_KEY || '').trim();
const WA_AUTH_DIR = path.resolve(process.env.WA_AUTH_DIR || './auth_info');
const WA_LOG_LEVEL = (process.env.WA_LOG_LEVEL || 'info').trim();

const logger = pino({ level: WA_LOG_LEVEL });
const baileysLogger = pino({ level: WA_LOG_LEVEL === 'debug' ? 'debug' : 'warn' });

// Etat interne de la connexion WhatsApp
let sock = null;
let waState = 'connecting'; // connecting | qr_ready | connected | logged_out
let currentQr = null;
let stateUpdatedAt = new Date().toISOString();
let reconnectAttempts = 0;
let reconnectTimer = null;
let shuttingDown = false;

// Cache d'idempotence en memoire (24 h, borne a 5000 entrees)
const IDEMPOTENCY_TTL_MS = 24 * 60 * 60 * 1000;
const IDEMPOTENCY_MAX_SIZE = 5000;
const idempotencyCache = new Map();

function setWaState(nextState, qrValue = null) {
  waState = nextState;
  currentQr = qrValue;
  stateUpdatedAt = new Date().toISOString();
}

function pruneIdempotencyCache() {
  const now = Date.now();
  for (const [key, entry] of idempotencyCache.entries()) {
    if (now - entry.ts > IDEMPOTENCY_TTL_MS) {
      idempotencyCache.delete(key);
    }
  }
  while (idempotencyCache.size > IDEMPOTENCY_MAX_SIZE) {
    const oldestKey = idempotencyCache.keys().next().value;
    if (!oldestKey) break;
    idempotencyCache.delete(oldestKey);
  }
}

function constantTimeKeyMatch(expected, provided) {
  if (!expected || !provided) return false;
  const a = Buffer.from(expected, 'utf8');
  const b = Buffer.from(provided, 'utf8');
  if (a.length !== b.length) return false;
  return crypto.timingSafeEqual(a, b);
}

function requireApiKey(req, res, next) {
  if (!WA_API_KEY) {
    return res.status(503).json({
      ok: false,
      error: 'gateway_not_configured',
      message: 'WA_API_KEY non configuree sur la passerelle.',
    });
  }
  const provided = String(req.get('X-API-Key') || '').trim();
  if (!constantTimeKeyMatch(WA_API_KEY, provided)) {
    return res.status(401).json({
      ok: false,
      error: 'unauthorized',
      message: 'Cle API invalide ou absente.',
    });
  }
  return next();
}

function normalizeDigits(raw) {
  const cleaned = String(raw || '').trim().replace(/^00/, '');
  return cleaned.replace(/\D+/g, '');
}

async function startWhatsAppSocket() {
  if (shuttingDown) return;
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }

  fs.mkdirSync(WA_AUTH_DIR, { recursive: true, mode: 0o700 });
  const { state, saveCreds } = await useMultiFileAuthState(WA_AUTH_DIR);

  let version;
  try {
    const latest = await fetchLatestBaileysVersion();
    version = latest?.version;
  } catch (err) {
    logger.warn({ err: err?.message }, 'Impossible de recuperer la derniere version WA Web, utilisation de la version par defaut.');
  }

  setWaState('connecting', null);

  sock = makeWASocket({
    ...(version ? { version } : {}),
    auth: state,
    logger: baileysLogger,
    printQRInTerminal: false,
    browser: ['ANEM Rabat', 'Chrome', '1.0.0'],
    markOnlineOnConnect: false,
    syncFullHistory: false,
    connectTimeoutMs: 30_000,
    defaultQueryTimeoutMs: 20_000,
  });

  sock.ev.on('creds.update', saveCreds);

  sock.ev.on('connection.update', (update) => {
    const { connection, lastDisconnect, qr } = update;

    if (qr) {
      reconnectAttempts = 0;
      setWaState('qr_ready', qr);
      logger.info('Nouveau QR code pret : recuperez-le via GET /qr avec X-API-Key.');
    }

    if (connection === 'open') {
      reconnectAttempts = 0;
      setWaState('connected', null);
      logger.info('Passerelle WhatsApp ANEM Rabat connectee.');
    } else if (connection === 'close') {
      const statusCode =
        lastDisconnect?.error instanceof Boom
          ? lastDisconnect.error.output?.statusCode
          : lastDisconnect?.error?.output?.statusCode;

      if (statusCode === DisconnectReason.loggedOut) {
        setWaState('logged_out', null);
        logger.error(
          'Session WhatsApp deconnectee (logged_out). Supprimez WA_AUTH_DIR et redemarrez pour scanner un nouveau QR.'
        );
        return;
      }

      setWaState('connecting', null);
      if (shuttingDown) return;

      reconnectAttempts += 1;
      const delayMs = Math.min(30_000, 2000 * Math.pow(2, Math.min(reconnectAttempts - 1, 4)));
      logger.warn(
        { statusCode, reconnectAttempts, delayMs },
        'Connexion WhatsApp interrompue, reconnexion planifiee.'
      );
      reconnectTimer = setTimeout(() => {
        startWhatsAppSocket().catch((err) => {
          logger.error({ err: err?.message }, 'Echec lors de la reconnexion Baileys.');
        });
      }, delayMs);
    }
  });
}

// Serveur HTTP local minimal
const app = express();
app.disable('x-powered-by');
app.use(express.json({ limit: '64kb' }));

// Route de sante minimale (aucune donnee ni secret expose)
app.get('/health', (_req, res) => {
  res.status(200).json({ ok: true });
});

// Etat de la connexion WhatsApp (protege par X-API-Key)
app.get('/status', requireApiKey, (_req, res) => {
  res.status(200).json({
    ok: true,
    status: waState,
    connected: waState === 'connected',
    qr_ready: waState === 'qr_ready' && Boolean(currentQr),
    uptime_sec: Math.floor(process.uptime()),
    updated_at: stateUpdatedAt,
  });
});

// Recuperation du QR code actuel pour lier la SIM dediee (protege par X-API-Key)
app.get('/qr', requireApiKey, async (req, res) => {
  const wantsHtml =
    req.query.format === 'html' ||
    String(req.get('Accept') || '').includes('text/html');

  if (waState === 'connected') {
    if (wantsHtml) {
      return res
        .status(200)
        .type('html')
        .send('<!doctype html><html lang="fr"><body style="font-family:sans-serif;padding:2rem"><h2>WhatsApp deja connecte</h2><p>Aucun QR code requis.</p></body></html>');
    }
    return res.status(200).json({
      ok: true,
      status: 'connected',
      qr: null,
      message: 'WhatsApp est deja connecte.',
    });
  }

  if (waState !== 'qr_ready' || !currentQr) {
    return res.status(409).json({
      ok: false,
      status: waState,
      qr: null,
      message: 'QR code non disponible pour le moment.',
    });
  }

  try {
    const qrDataUrl = await QRCode.toDataURL(currentQr, { width: 320, margin: 2 });
    if (wantsHtml) {
      return res
        .status(200)
        .type('html')
        .send(
          `<!doctype html><html lang="fr"><head><meta charset="utf-8"><title>QR WhatsApp ANEM Rabat</title></head><body style="font-family:sans-serif;display:grid;place-items:center;min-height:90vh;margin:0;background:#f5f8f6"><div style="background:#fff;padding:2rem;border-radius:16px;text-align:center;box-shadow:0 8px 24px rgba(0,0,0,.08)"><h2>Lier le numero WhatsApp ANEM Rabat</h2><img src="${qrDataUrl}" alt="QR Code WhatsApp" width="320" height="320"><p style="color:#445">Ouvrez WhatsApp &gt; Appareils connectes &gt; Connecter un appareil</p></div></body></html>`
        );
    }
    return res.status(200).json({
      ok: true,
      status: 'qr_ready',
      qr: currentQr,
      qr_data_url: qrDataUrl,
    });
  } catch (err) {
    logger.error({ err: err?.message }, 'Erreur generation QR code.');
    return res.status(500).json({ ok: false, error: 'qr_generation_failed' });
  }
});

// Envoi d'un message texte avec idempotence en memoire (protege par X-API-Key)
app.post('/send', requireApiKey, async (req, res) => {
  const { to, message, idempotency_key: idempotencyKey } = req.body || {};

  const digits = normalizeDigits(to);
  if (digits.length < 8 || digits.length > 15) {
    return res.status(400).json({
      ok: false,
      error: 'invalid_phone',
      message: 'Numero destinataire invalide (8 a 15 chiffres internationaux attendus).',
    });
  }

  const text = String(message || '').trim();
  if (!text || text.length > 4000) {
    return res.status(400).json({
      ok: false,
      error: 'invalid_message',
      message: 'Message vide ou trop long (max 4000 caracteres).',
    });
  }

  const cleanKey = String(idempotencyKey || '').trim().slice(0, 128);
  if (cleanKey) {
    pruneIdempotencyCache();
    const cached = idempotencyCache.get(cleanKey);
    if (cached) {
      return res.status(200).json({
        ok: true,
        deduplicated: true,
        message_id: cached.messageId,
        to: digits,
      });
    }
  }

  if (waState !== 'connected' || !sock) {
    return res.status(503).json({
      ok: false,
      error: 'gateway_not_connected',
      status: waState,
      message: 'La passerelle WhatsApp n est pas connectee.',
    });
  }

  try {
    const jid = `${digits}@s.whatsapp.net`;
    const sent = await sock.sendMessage(jid, { text });
    const messageId = sent?.key?.id || '';

    if (cleanKey) {
      idempotencyCache.set(cleanKey, { messageId, ts: Date.now() });
      pruneIdempotencyCache();
    }

    return res.status(200).json({
      ok: true,
      deduplicated: false,
      message_id: messageId,
      to: digits,
    });
  } catch (err) {
    logger.error({ err: err?.message, code: err?.output?.statusCode, output: err?.output, data: err?.data, stack: err?.stack, to: digits }, 'Erreur lors de l envoi WhatsApp.');
    return res.status(502).json({
      ok: false,
      error: 'send_failed',
      message: err?.message || 'Echec envoi message WhatsApp.',
    });
  }
});

// Deconnexion propre de la session WhatsApp pour lier un autre numero (protege par X-API-Key)
app.post('/logout', requireApiKey, async (_req, res) => {
  try {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (sock) {
      try {
        await sock.logout();
      } catch {
        try {
          sock.end(undefined);
        } catch {}
      }
      sock = null;
    }
    try {
      fs.rmSync(WA_AUTH_DIR, { recursive: true, force: true });
    } catch (err) {
      logger.warn({ err: err?.message }, 'Nettoyage partiel de WA_AUTH_DIR.');
    }
    idempotencyCache.clear();
    reconnectAttempts = 0;
    setWaState('connecting', null);

    setTimeout(() => {
      startWhatsAppSocket().catch((err) => {
        logger.error({ err: err?.message }, 'Echec redemarrage Baileys apres logout.');
      });
    }, 800);

    return res.status(200).json({
      ok: true,
      status: 'connecting',
      message: 'Session deconnectee. Un nouveau QR code va apparaitre dans quelques secondes.',
    });
  } catch (err) {
    logger.error({ err: err?.message }, 'Erreur lors de la deconnexion WhatsApp.');
    return res.status(500).json({ ok: false, error: 'logout_failed' });
  }
});

// Gestion d'erreur JSON malforme
app.use((err, _req, res, _next) => {
  if (err?.type === 'entity.parse.failed') {
    return res.status(400).json({ ok: false, error: 'invalid_json' });
  }
  logger.error({ err: err?.message }, 'Erreur interne HTTP.');
  return res.status(500).json({ ok: false, error: 'internal_error' });
});

const server = app.listen(WA_PORT, WA_HOST, () => {
  logger.info({ host: WA_HOST, port: WA_PORT, authDir: WA_AUTH_DIR }, 'Passerelle WhatsApp ANEM Rabat demarree.');
  startWhatsAppSocket().catch((err) => {
    logger.error({ err: err?.message }, 'Erreur initiale Baileys.');
  });
});

function gracefulShutdown(signal) {
  if (shuttingDown) return;
  shuttingDown = true;
  logger.info({ signal }, 'Arret propre de la passerelle WhatsApp...');
  if (reconnectTimer) clearTimeout(reconnectTimer);
  server.close(() => {
    try {
      sock?.end(undefined);
    } catch {}
    process.exit(0);
  });
  setTimeout(() => process.exit(0), 5000).unref();
}

process.on('SIGINT', () => gracefulShutdown('SIGINT'));
process.on('SIGTERM', () => gracefulShutdown('SIGTERM'));
