// Service Worker for Semail Trading PWA
const CACHE_NAME = 'semail-trading-v7';
const STATIC_ASSETS = [
  '/static/js/common.js',
  '/static/css/style.css',
  '/static/css/daisyui.full.min.css',
  '/static/css/font-awesome.all.min.css',
  '/static/manifest.json',
  '/static/icons/icon-192x192.png',
  '/static/icons/icon-512x512.png',
];

// 安装事件：预缓存静态资源
self.addEventListener('install', event => {
  self.skipWaiting();
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then(cache => {
        console.log('[Service Worker] Caching static assets');
        return cache.addAll(STATIC_ASSETS);
      })
  );
});

// 激活事件：清理旧缓存
self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(cacheNames => {
      return Promise.all(
        cacheNames.map(cacheName => {
          if (cacheName !== CACHE_NAME) {
            console.log('[Service Worker] Clearing old cache');
            return caches.delete(cacheName);
          }
        })
      );
    })
  );
  return self.clients.claim();
});

// Fetch 事件：对于静态资源，始终从网络加载，不缓存
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);

  // 对于 API 请求：网络优先
  if (url.pathname.startsWith('/api/')) {
    return;
  }

  // 对于静态资源：不缓存，直接从网络加载
  if (url.pathname.startsWith('/static/')) {
    return; // 让请求直接到网络，不拦截
  }
});