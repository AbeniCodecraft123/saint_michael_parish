self.addEventListener('push', function (event) {
  var data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (e) {
    data = { title: 'Team Chat', body: event.data ? event.data.text() : 'New message' };
  }

  event.waitUntil((async function () {
    var windows = await clients.matchAll({ type: 'window', includeUncontrolled: true });
    var focused = windows.some(function (w) {
      return w.visibilityState === 'visible' && w.focused;
    });
    if (focused) return;

    await self.registration.showNotification(data.title || 'Team Chat', {
      body: data.body || 'New message',
      tag: 'team-chat',
      renotify: true,
      data: { url: data.url || '/chat/' }
    });
  })());
});

self.addEventListener('notificationclick', function (event) {
  event.notification.close();
  var target = (event.notification.data && event.notification.data.url) || '/chat/';

  event.waitUntil((async function () {
    var windows = await clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (var i = 0; i < windows.length; i++) {
      if (windows[i].url.indexOf('/chat') !== -1) {
        return windows[i].focus();
      }
    }
    return clients.openWindow(target);
  })());
});