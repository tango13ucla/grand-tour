const SHELL_CACHE = 'grand-tour-shell-v29';
const IMMUTABLE_CACHE = 'grand-tour-immutable-v1';
const MEDIA_CACHE = 'grand-tour-media-v6';
const SHELL_URLS = [
  './',
  './index.html',
  './manifest.json',
  './icon-192.png',
  './icon-512.png',
  './icon-monochrome-192.png',
  './icon-monochrome-512.png',
  './data/tour_data.json'
];

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(SHELL_CACHE).then((c) =>
      Promise.all(
        SHELL_URLS.map((u) =>
          fetch(u, { cache: 'no-store' })
            .then((res) => (res && res.ok ? c.put(u, res) : null))
            .catch(() => {})
        )
      )
    ).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((k) => k !== SHELL_CACHE && k !== IMMUTABLE_CACHE && k !== MEDIA_CACHE)
          .map((k) => caches.delete(k))
      )
    ).then(() => self.clients.claim())
  );
});

self.addEventListener('message', (e) => {
  if (e.data === 'SKIP_WAITING') self.skipWaiting();
});

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);

  // Permanent Cache-First for Google Fonts (survives app updates -> 0ms offline typography)
  if (url.hostname === 'fonts.googleapis.com' || url.hostname === 'fonts.gstatic.com') {
    e.respondWith(
      caches.open(IMMUTABLE_CACHE).then((c) =>
        c.match(req).then((hit) => hit || fetch(req).then((res) => {
          if (res && (res.status === 200 || res.type === 'opaque')) c.put(req, res.clone()).catch(() => {});
          return res;
        }).catch(() => hit))
      )
    );
    return;
  }

  if (url.origin !== self.location.origin) return;

  if (/\.(mp3|mp4|vtt|jpg|png|webp)$/i.test(url.pathname)) {
    if (req.headers.has('range')) {
      e.respondWith(
        caches.open(MEDIA_CACHE).then((c) => c.match(url.pathname)).then((hit) => {
          if (!hit) return fetch(req);
          return hit.arrayBuffer().then((buf) => {
            const m = /bytes=(\d+)-(\d*)/.exec(req.headers.get('range') || '');
            const total = buf.byteLength;
            const start = m ? parseInt(m[1], 10) : 0;
            const end = m && m[2] ? Math.min(total - 1, parseInt(m[2], 10)) : total - 1;
            return new Response(buf.slice(start, end + 1), {
              status: 206,
              statusText: 'Partial Content',
              headers: {
                'Content-Type': hit.headers.get('Content-Type') || 'application/octet-stream',
                'Content-Range': `bytes ${start}-${end}/${total}`,
                'Accept-Ranges': 'bytes',
                'Content-Length': String(end - start + 1)
              }
            });
          });
        })
      );
      return;
    }
    const isStaticAsset = /\.(jpg|png|webp|vtt)$/i.test(url.pathname);
    const cacheName = isStaticAsset ? IMMUTABLE_CACHE : MEDIA_CACHE;
    e.respondWith(
      caches.open(cacheName).then((c) =>
        c.match(req).then((hit) => {
          if (hit) return hit;
          return caches.open(MEDIA_CACHE).then((mc) =>
            mc.match(req).then((mHit) => mHit || fetch(req).then((res) => {
              if (res.ok && isStaticAsset) c.put(req, res.clone()).catch(() => {});
              return res;
            }))
          );
        })
      )
    );
    return;
  }

  // Fast Network-First (2.2s timeout -> offline cache fallback) for HTML shell & tour_data.json so daily lessons appear on first paint
  const isDocNav = req.mode === 'navigate' || url.pathname.endsWith('/') || url.pathname.endsWith('/index.html');
  const isFreshTarget = isDocNav || url.pathname.endsWith('/data/tour_data.json');
  e.respondWith(
    caches.open(SHELL_CACHE).then(async (c) => {
      const matchKey = isDocNav ? './index.html' : req;
      const netFetch = fetch(isDocNav ? './index.html' : req, { cache: 'no-cache' })
        .then((res) => {
          if (res && res.status === 200) {
            c.put(matchKey, res.clone()).catch(() => {});
            if (isDocNav) c.put('./', res.clone()).catch(() => {});
            return res;
          }
          return null;
        })
        .catch(() => null);
      const cached = await c.match(matchKey, { ignoreSearch: isDocNav });
      if (isFreshTarget) {
        if (!cached) {
          const fresh = await netFetch;
          if (fresh) return fresh;
          return fetch(req);
        }
        const timer = new Promise((resolve) => setTimeout(() => resolve(null), 2200));
        const winner = await Promise.race([netFetch, timer]);
        if (winner) return winner;
        e.waitUntil(netFetch);
        return cached;
      }
      if (cached) {
        e.waitUntil(netFetch);
        return cached;
      }
      const fresh = await netFetch;
      if (fresh) return fresh;
      return c.match('./index.html');
    })
  );
});
