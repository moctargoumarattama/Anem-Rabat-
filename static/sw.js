/* Service Worker PWA — ANEM Rabat (CacheFirst vérifié sur assets & photos, repli rapide 4G/hors-ligne) */
const CACHE_NAME = 'anem-rabat-pwa-v48';
const PRECACHE_URLS = [
  '/',
  '/offline',
  '/carte-sejour',
  '/guide',
  '/static/css/main.css?v=43',
  '/static/js/app.js?v=40',
  '/static/js/checklist.js?v=11',
  '/static/uploads/brand/logo-anem.webp',
  '/static/uploads/brand/icon-192.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) => cache.addAll(PRECACHE_URLS))
      .then(() => self.skipWaiting())
      .catch(() => self.skipWaiting()),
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

  // Photos & assets statiques : Cache-First vérifié (contourne tout ancien cache HTTP text/plain via reload au 1er miss)
  if (url.pathname.startsWith('/static/')) {
    event.respondWith(
      caches.open(CACHE_NAME).then(async (cache) => {
        // Ignore les paramètres de retry (?_r=1) pour un lookup propre en cache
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

  // Pages HTML : Network-First avec délai court (2,5 s) pour rester fluide même sur 4G congestionnée
  event.respondWith(
    fetchWithTimeout(req, 2500)
      .then((res) => {
        if (res && res.ok && (res.headers.get('content-type') || '').includes('text/html')) {
          const clone = res.clone();
          event.waitUntil(caches.open(CACHE_NAME).then((cache) => cache.put(req, clone)));
        }
        return res;
      })
      .catch(() =>
        caches.match(req).then((cached) => cached || caches.match('/offline')),
      ),
  );
});
