/* Service Worker PWA — ANEM Rabat (Zéro écran blanc, gestion réseau 4G/hors-ligne, SWR rapide) */
const CACHE_NAME = 'anem-rabat-pwa-v103';
const CORE_ASSETS = [
  '/offline',
  '/static/css/main.css?v=83',
  '/static/js/app.js?v=66',
  '/static/js/checklist.js?v=12',
  '/static/uploads/brand/logo-anem.webp',
  '/static/uploads/brand/icon-192.png?v=2',
];
const WARM_PAGES = [];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then(async (cache) => {
        await Promise.allSettled(
          [...CORE_ASSETS, ...WARM_PAGES].map((u) =>
            fetch(u, { credentials: 'same-origin' })
              .then((res) => (res && res.ok ? cache.put(u, res) : null))
              .catch(() => null),
          ),
        );
      })
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))),
      )
      .then(() => self.clients.claim()),
  );
});

const fetchWithTimeout = (req, timeoutMs) =>
  new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('timeout')), timeoutMs);
    fetch(req)
      .then((res) => {
        clearTimeout(timer);
        resolve(res);
      })
      .catch((err) => {
        clearTimeout(timer);
        reject(err);
      });
  });

const isValidImageResponse = (pathname, res) => {
  if (!res || !res.ok || res.status !== 200) return false;
  if (/\.(webp|png|jpe?g|gif|avif|ico|svg)$/i.test(pathname)) {
    const ct = (res.headers.get('content-type') || '').toLowerCase();
    return ct.startsWith('image/');
  }
  return true;
};

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;

  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Routes sensibles (/admin, /tresorerie, /annonce/) et pages de confirmation (?ok=, ?sent=, ?registered=) :
  // jamais mises en cache (évite toute fuite de données ou réaffichage d'une ancienne carte / confirmation)
  const hasTransientQuery =
    url.searchParams.has('ok') ||
    url.searchParams.has('sent') ||
    url.searchParams.has('registered');
  if (
    url.pathname.startsWith('/admin') ||
    url.pathname.startsWith('/tresorerie') ||
    url.pathname.startsWith('/annonce/') ||
    hasTransientQuery
  ) {
    if (req.mode === 'navigate' && !url.pathname.startsWith('/tresorerie/justificatifs/')) {
      event.respondWith(
        fetch(req).catch(() => caches.match('/offline').then((r) => r || Response.error())),
      );
    }
    return;
  }

  // API, vidéos lourdes, exports : jamais mis en cache
  if (url.pathname.startsWith('/api/')) return;
  if (url.pathname.startsWith('/static/uploads/videos/') && /\.(mp4|m4v|mov|webm|ogv)$/i.test(url.pathname)) return;
  if (url.pathname.endsWith('.ics') || url.pathname.endsWith('.csv') || url.pathname.endsWith('.xlsx')) return;

  // CSS & JS versionnés (?v=...) : Cache-First immédiat (0 ms, invalidé au changement de version)
  if (
    (url.pathname.startsWith('/static/css/') || url.pathname.startsWith('/static/js/')) &&
    url.searchParams.has('v')
  ) {
    event.respondWith(
      caches.open(CACHE_NAME).then(async (cache) => {
        const cached = await cache.match(req);
        if (cached) return cached;
        try {
          const res = await fetch(req);
          if (res && res.ok && res.status === 200) {
            event.waitUntil(cache.put(req, res.clone()));
          }
          return res;
        } catch {
          return Response.error();
        }
      }),
    );
    return;
  }

  // Photos & assets statiques : Cache-First vérifié
  if (url.pathname.startsWith('/static/')) {
    event.respondWith(
      caches.open(CACHE_NAME).then(async (cache) => {
        const retryVal = url.searchParams.get('_r');
        const cleanUrl = new URL(url.href);
        cleanUrl.searchParams.delete('_r');
        const cleanReq = retryVal ? new Request(cleanUrl.href) : req;
        if (!retryVal) {
          const cached = await cache.match(cleanReq);
          if (cached && isValidImageResponse(url.pathname, cached)) {
            return cached;
          }
        }
        try {
          const isForceReload = Boolean(retryVal && Number(retryVal) >= 2);
          const targetReq = retryVal === '1' ? cleanReq : req;
          const res = await fetch(targetReq, isForceReload ? { cache: 'reload' } : undefined);
          if (isValidImageResponse(url.pathname, res)) {
            event.waitUntil(cache.put(cleanReq, res.clone()));
          }
          return res;
        } catch {
          const fallback = await cache.match(cleanReq);
          return fallback || Response.error();
        }
      }),
    );
    return;
  }

  // Pages HTML publiques : Course réseau rapide (650 ms max si en cache) + secours /offline avec pages visitées (0 écran blanc)
  event.respondWith(
    caches.open(CACHE_NAME).then(async (cache) => {
      const exactCached = await cache.match(req);
      const pathCached = exactCached || (url.search ? await cache.match(url.pathname) : null);

      const networkPromise = fetch(req)
        .then((res) => {
          if (res && res.ok && (res.headers.get('content-type') || '').includes('text/html')) {
            cache.put(req, res.clone());
            // Garde aussi la version propre du chemin principal à jour pour un repli hors-ligne fiable
            if (!url.search) {
              cache.put(url.pathname, res.clone());
            }
          }
          return res;
        })
        .catch(() => null);

      // Si déjà en cache : attend au max 180 ms le réseau frais, sinon sert instantanément le cache + rafraîchit en fond
      if (exactCached) {
        const fastNetwork = await Promise.race([
          networkPromise,
          new Promise((resolve) => setTimeout(() => resolve(null), 180)),
        ]);
        if (fastNetwork) return fastNetwork;
        event.waitUntil(networkPromise);
        return exactCached;
      }

      // Page jamais en cache exact : réutilise directement networkPromise (8 s max), puis version chemin sans filtre, puis /offline
      event.waitUntil(networkPromise);
      const fresh = await Promise.race([
        networkPromise,
        new Promise((resolve) => setTimeout(() => resolve(null), 8000)),
      ]);

      if (fresh) return fresh;
      if (pathCached) return pathCached;
      return (await cache.match('/offline')) || Response.error();
    }),
  );
});
