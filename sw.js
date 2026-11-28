const SHELL_CACHE = 'grand-tour-shell-v2';
const MEDIA_CACHE = 'grand-tour-media-v1';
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
    caches.open(SHELL_CACHE).then((c) => c.addAll(SHELL_URLS).catch(() => {})).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== SHELL_CACHE && k !== MEDIA_CACHE).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);

  // Fonts: cache-first for offline Kyoto Zen typography
  if (url.hostname === 'fonts.googleapis.com' || url.hostname === 'fonts.gstatic.com') {
    e.respondWith(
      caches.open(SHELL_CACHE).then((c) =>
        c.match(req).then((hit) => hit || fetch(req).then((res) => {
          if (res.ok) c.put(req, res.clone());
          return res;
        }).catch(() => hit))
      )
    );
    return;
  }

  // Only intercept same-origin
  if (url.origin !== self.location.origin) return;

  // Audio / Video / Images: serve offline cache if pinned, else stream seamlessly (respect Range headers!)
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
    e.respondWith(
      caches.open(MEDIA_CACHE).then((c) =>
        c.match(req).then((hit) => hit || fetch(req).then((res) => {
          if (res.ok && /\.(jpg|png|vtt)$/i.test(url.pathname)) c.put(req, res.clone());
          return res;
        }))
      )
    );
    return;
  }

  // App shell & data: network-first with instant offline fallback
  e.respondWith(
    fetch(req, { cache: 'no-cache' }).then((res) => {
      if (res.ok) {
        const copy = res.clone();
        caches.open(SHELL_CACHE).then((c) => c.put(req, copy));
      }
      return res;
    }).catch(() => caches.match(req).then((hit) => hit || caches.match('./index.html')))
  );
});
