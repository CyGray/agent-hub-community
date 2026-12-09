const CACHE = 'agent-hub-chat-v52';
const SHELL = ['/', '/app.js', '/app.css', '/activity-ui.css', '/activity-ui.js', '/usage-ui.css', '/usage-ui.js', '/inbox-ui.css', '/polish.css', '/file-viewer.css', '/file-viewer.js', '/shell-ui.js', '/inbox-ui.js', '/vendor/xterm/xterm.js', '/vendor/xterm/xterm.css', '/vendor/xterm/addon-fit.js', '/manifest.webmanifest', '/icon.svg', '/icon-192.png', '/icon-512.png', '/badge-96.png', '/icons/codex.svg', '/icons/agy.svg', '/icons/cmd.svg', '/icons/claude.svg'];
// addAll() rejects as a unit, so one missing asset used to abort the install and leave the
// hub with no offline shell (and no service-worker-backed notifications) at all.
self.addEventListener('install', event => event.waitUntil(caches.open(CACHE).then(cache => Promise.all(SHELL.map(url => cache.add(url).catch(() => {})))).then(() => self.skipWaiting())));
self.addEventListener('activate', event => event.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(key => key.startsWith('agent-hub-') && key !== CACHE).map(key => caches.delete(key)))).then(() => self.clients.claim())));
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== self.location.origin || !SHELL.includes(url.pathname)) return;
  event.respondWith((async () => {
    try {
      const response = await fetch(event.request);
      if (response.ok) {
        try {await (await caches.open(CACHE)).put(event.request, response.clone());} catch {}
      }
      return response;
    } catch {
      const cached = await caches.match(event.request);
      if (cached?.ok) return cached;
      // Only the shell document gets the human-readable offline page. Returning this text
      // for a script or stylesheet made the browser parse plain text as JavaScript, so a
      // single cache miss killed the app instead of degrading to an offline notice.
      if (event.request.mode === 'navigate' || url.pathname === '/') {
        return new Response('Hub is offline. Connect to your private network and reopen it.', {status:503, headers:{'Content-Type':'text/plain; charset=utf-8'}});
      }
      return Response.error();
    }
  })());
});

self.addEventListener('push', event => {
  if (!event.data) return;
  let payload;
  try {payload = event.data.json();} catch {return;}
  const data = payload?.data || {};
  const kinds = ['question', 'approval', 'failure', 'disk_warning', 'disk_critical'];
  if (!kinds.includes(data.kind) || !payload.title || !payload.body) return;
  const isDisk = data.kind === 'disk_warning' || data.kind === 'disk_critical';
  if (!isDisk && !data.taskId) return;
  const fallback = isDisk ? '/' : `/#task=${encodeURIComponent(data.taskId)}`;
  const url = typeof data.url === 'string' && data.url.startsWith('/') && !data.url.startsWith('//') ? data.url : fallback;
  event.waitUntil(self.registration.showNotification(String(payload.title), {
    body:String(payload.body), icon:'/icon-192.png', badge:'/badge-96.png',
    tag:isDisk ? `hub-disk-${data.kind}` : `hub-attention-${data.taskId}`, renotify:false,
    data:{...data,url},
  }));
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const urlToOpen = event.notification.data?.url || '/';
  event.waitUntil((async () => {
    const list = await self.clients.matchAll({type: 'window', includeUncontrolled: true});
    for (const client of list) {
      if ('navigate' in client && 'focus' in client) {
        await client.navigate(urlToOpen);
        return client.focus();
      }
    }
    if (self.clients.openWindow) {
      return self.clients.openWindow(urlToOpen);
    }
  })());
});

self.addEventListener('message', event => {
  if (event.data?.type === 'SHOW_NOTIFICATION') {
    const {title, options} = event.data;
    event.waitUntil(self.registration.showNotification(title, options));
  }
});
