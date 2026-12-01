const SHELL_CACHE = 'grand-tour-shell-v14';
<<<<<<< Updated upstream
const MEDIA_CACHE = 'grand-tour-media-v6';
=======
const IMMUTABLE_CACHE = 'grand-tour-immutable-v1';
const MEDIA_CACHE = 'grand-tour-media-v5';
>>>>>>> Stashed changes
const SHELL_URLS = [
  './',
  './index.html',
  './manifest.json',
  './icon-192.png',
  './icon-512.png',
  './data/tour_data.json'
];

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(SHELL_CACHE)
      .then((c) => Promise.all(
        SHELL_URLS.map((u) => fetch(u, { cache: 'no-store' }).then((r) => (r && r.ok ? c.put(u, r) : null)).catch(() => {}))
      ))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (e) => {
  const keep = new Set([SHELL_CACHE, IMMUTABLE_CACHE, MEDIA_CACHE]);
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => !keep.has(k)).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('message', (e) => {
  if (e.data === 'SKIP_WAITING') self.skipWaiting();
});

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);

  // Permanent Cache-First for Google Fonts (survives every shell update -> 0ms offline typography!)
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

  if (/\.(mp3|mp4|vtt|jpg|jpeg|png|webp)$/i.test(url.pathname)) {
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
    const isStaticAsset = /\.(jpg|jpeg|png|webp|vtt)$/i.test(url.pathname);
    e.respondWith(
      caches.match(req).then((hit) => hit || fetch(req).then((res) => {
        if (res && res.ok && isStaticAsset) {
          caches.open(IMMUTABLE_CACHE).then((c) => c.put(req, res.clone())).catch(() => {});
        }
        return res;
      }))
    );
    return;
  }

  // 0ms Instant Launch Stale-While-Revalidate for HTML shell & tour_data.json + background ETag refresh
  const isDocNav = req.mode === 'navigate' || url.pathname.endsWith('/') || url.pathname.endsWith('/index.html');
  const isTourData = url.pathname.endsWith('/data/tour_data.json');
  e.respondWith(
    caches.open(SHELL_CACHE).then(async (cache) => {
      const matchKey = isDocNav ? './index.html' : (isTourData ? './data/tour_data.json' : req);
      const cached = await cache.match(matchKey, { ignoreSearch: isDocNav || isTourData });
      const netFetch = fetch(isDocNav ? './index.html' : req, { cache: 'no-cache' })
        .then((res) => {
          if (res && res.status === 200) {
            cache.put(matchKey, res.clone()).catch(() => {});
          }
          return res;
        })
        .catch(() => null);
      if (cached) {
        e.waitUntil(netFetch);
        return cached;
      }
      const fresh = await netFetch;
      if (fresh) return fresh;
      return cache.match('./index.html');
    })
  );
});
