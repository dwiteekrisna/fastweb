/* ═══════════════════════════════════════════════
   LaceBit AI — Service Worker (V9 Mode-Switch Fix)
═══════════════════════════════════════════════ */
const CACHE_NAME = 'lacebit-v9'; // Version bump forces clean slate

const PRECACHE = [
  '/static/bot.png',
  '/manifest.json'
];

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE_NAME).then(cache => cache.addAll(PRECACHE))
    .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys => Promise.all(
      keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k))
    )).then(() => self.clients.claim())
  );
});

/* ── NATIVE PUSH EVENT ── */
self.addEventListener('push', function(event) {
    let data = { title: 'Class Alert', body: 'Time for your next lecture!' };
    try { if (event.data) { data = event.data.json(); } } catch (e) {}
    const options = {
        body: data.body,
        icon: '/static/bot.png',
        badge: '/static/bot.png',
        vibrate: [200, 100, 200],
        data: { url: '/home' }
    };
    event.waitUntil(self.registration.showNotification(data.title, options));
});

/* ── FETCH LOGIC ── */
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);

  // 1. CRITICAL MODE-SWITCH BYPASS
  // If the user is navigating to a page (HTML navigation), we return immediately.
  // This lets the server handle the session via cookies.
  // This is the specific fix for Desktop/Mobile mode logout issues.
  if (event.request.mode === 'navigate') {
    return; 
  }

  // 2. AUTH & DYNAMIC BYPASS
  // Never cache these routes. They must always talk to the server.
  const bypassRoutes = [
    '/login', '/logout', '/register', '/chat', 
    '/attendance', '/waiting', '/check-summary', '/ai-summary'
  ];
  
  if (bypassRoutes.some(path => url.pathname.startsWith(path))) {
    return; 
  }

  // 3. Static Assets: Cache First
  if (url.pathname.startsWith('/static')) {
    event.respondWith(
      caches.match(event.request).then(cached => {
        return cached || fetch(event.request).then(res => {
          const clone = res.clone();
          caches.open(CACHE_NAME).then(cache => cache.put(event.request, clone));
          return res;
        });
      })
    );
    return;
  }

  // 4. Default: Network First
  event.respondWith(
    fetch(event.request).catch(() => caches.match(event.request))
  );
});