// Forge Link service worker. Never cache authenticated API responses.
// Push only works after explicit user consent and a registered subscription.
self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));

function safeDestination(value) {
  // Never let an external actor turn a push click into an off-origin navigation.
  if (typeof value !== 'string' || !value.startsWith('/') || value.startsWith('//') ||
      value.includes('\\') || /[\x00-\x1f\x7f]/.test(value)) return '/';
  try {
    return new URL(value, self.location.origin).origin === self.location.origin ? value : '/';
  } catch (_) {
    return '/';
  }
}

self.addEventListener('push', event => {
  let message = {title:'Forge Link',body:'Tienes actividad nueva.',tag:'forge-link-activity',url:'/'};
  try {
    const data = event.data ? event.data.json() : {};
    if (data && typeof data.title === 'string' && typeof data.body === 'string') {
      message.title = data.title.slice(0, 80);
      message.body = data.body.slice(0, 200);
      if (typeof data.tag === 'string' && /^[a-zA-Z0-9._:-]{1,100}$/.test(data.tag)) {
        message.tag = data.tag;
      }
      message.url = safeDestination(data.url);
    }
  } catch (_) { /* Malformed payloads are never allowed to break the listener. */ }
  event.waitUntil(self.registration.showNotification(message.title, {
    body:message.body,icon:'/icon.svg',tag:message.tag,data:{url:message.url}
  }));
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const destination = safeDestination(event.notification.data && event.notification.data.url);
  event.waitUntil(self.clients.openWindow(destination));
});
