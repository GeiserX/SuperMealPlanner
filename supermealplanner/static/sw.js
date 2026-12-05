// Network first; fall back to the last copy so "Hoy" opens without signal.
const CACHE = 'supermealplanner-v2';

self.addEventListener('install', (event) => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    for (const name of await caches.keys()) {
      if (name.startsWith('supermealplanner-') && name !== CACHE) await caches.delete(name);
    }
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  const url = new URL(request.url);
  if (request.method !== 'GET' || request.headers.has('Authorization') || url.origin !== self.location.origin ||
      url.pathname.startsWith('/api/') || url.pathname.startsWith('/push/')) return;

  event.respondWith((async () => {
    const cache = caches.open(CACHE).catch(() => null);
    const sessionPage = ['/login', '/logout'].includes(url.pathname) || url.pathname.startsWith('/who/');
    try {
      const response = await fetch(request);
      if (url.pathname === '/logout' || (response.redirected && new URL(response.url).pathname === '/login')) {
        await caches.delete(CACHE).catch(() => {});
      } else if (response.ok && !response.redirected && !sessionPage &&
          !response.headers.get('Cache-Control')?.includes('no-store')) {
        await (await cache)?.put(request, response.clone()).catch(() => {});
      }
      return response;
    } catch (error) {
      if (sessionPage) throw error;
      return (await (await cache)?.match(request)) || Response.error();
    }
  })());
});

self.addEventListener('push', (event) => {
  if (!event.data) return;
  const { title, body } = event.data.json();
  event.waitUntil(self.registration.showNotification(title, {
    body,
    icon: '/static/icon-192.png',
  }));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  event.waitUntil((async () => {
    const url = new URL('/tasks', self.location.origin).href;
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const tasks = windows.find((client) => client.url === url);
    if (tasks) await tasks.focus();
    else await self.clients.openWindow(url);
  })());
});
