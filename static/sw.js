/* Service Worker PWA — ANEM Rabat (Zéro écran blanc, gestion réseau 4G/hors-ligne, SWR rapide) */
const CACHE_NAME = 'anem-rabat-pwa-v50';
const CORE_ASSETS = [
  '/offline',
  '/static/css/main.css?v=45',
  '/static/js/app.js?v=42',
  '/static/js/checklist.js?v=11',
  '/static/uploads/brand/logo-anem.webp',
  '/static/uploads/brand/icon-192.png',
];
const WARM_PAGES = [
  '/',
  '/carte-sejour',
  '/guide',
  '/logement',
  '/colis',
  '/services',
  '/evenements',
  '/bureau',
  '/contact',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then(async (cache) => {
        await cache.addAll(CORE_ASSETS).catch(() => {});
        await Promise.allSettled(
          WARM_PAGES.map((u) =>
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
  // Ne jamais mettre en cache l'administration, l'API recherche, les liens privés ni les vidéos lourdes
  if (url.pathname.startsWith('/admin')) return;
  if (url.pathname.startsWith('/api/')) return;
  if (url.pathname.startsWith('/annonce/')) return;
  if (url.pathname.startsWith('/static/uploads/videos/') && /\.(mp4|webm)$/i.test(url.pathname)) return;
  if (url.pathname.endsWith('.ics') || url.pathname.endsWith('.csv')) return;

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
        const cleanReq = url.searchParams.has('_r') ? new Request(url.origin + url.pathname) : req;
        if (!url.searchParams.has('_r')) {
          const cached = await cache.match(cleanReq);
          if (cached && isValidImageResponse(url.pathname, cached)) {
            return cached;
          }
        }
        try {
          const res = await fetch(req, { cache: 'reload' });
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

  // Pages HTML publiques : Course réseau rapide (650 ms max si en cache) + revalidation en arrière-plan (0 écran blanc)
  event.respondWith(
    caches.open(CACHE_NAME).then(async (cache) => {
      const cached = await cache.match(req);
      const networkPromise = fetch(req)
        .then((res) => {
          if (res && res.ok && (res.headers.get('content-type') || '').includes('text/html')) {
            cache.put(req, res.clone());
          }
          return res;
        })
        .catch(() => null);

      // Si déjà en cache : on attend au maximum 650 ms le réseau frais, sinon on sert le cache instantanément
      if (cached) {
        const fastNetwork = await Promise.race([
          networkPromise,
          new Promise((resolve) => setTimeout(() => resolve(null), 650)),
        ]);
        if (fastNetwork) return fastNetwork;
        event.waitUntil(networkPromise);
        return cached;
      }

      // Page jamais mise en cache : attente réseau bornée (4 s) puis secours hors-ligne propre
      const fresh = await fetchWithTimeout(req, 4000)
        .then((res) => {
          if (res && res.ok && (res.headers.get('content-type') || '').includes('text/html')) {
            event.waitUntil(cache.put(req, res.clone()));
          }
          return res;
        })
        .catch(() => null);

      if (fresh) return fresh;
      return (await cache.match('/offline')) || Response.error();
    }),
  );
});
