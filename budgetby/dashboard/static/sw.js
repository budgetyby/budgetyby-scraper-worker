/* BudgetBy Instant Reload & Navigation Service Worker (v1) */
const STATIC_CACHE = 'budgetby-static-v1';
const PAGE_CACHE = 'budgetby-pages-v1';
const API_CACHE = 'budgetby-api-v1';
const MAX_PAGE_ENTRIES = 60;
const MAX_API_ENTRIES = 80;
const MAX_FRESH_SEC = 1800;

const CORE_ASSETS = [
    '/static/tailwind.min.css',
    '/static/app.js?v=9',
    '/static/lucide-icons.min.js?v=2',
    '/static/logo-192.png',
    '/static/favicon-32x32.png',
    '/static/placeholder.svg'
];

self.addEventListener('install', (event) => {
    event.waitUntil(
        caches.open(STATIC_CACHE)
            .then((cache) => cache.addAll(CORE_ASSETS).catch(() => {}))
            .then(() => self.skipWaiting())
    );
});

self.addEventListener('activate', (event) => {
    const keep = new Set([STATIC_CACHE, PAGE_CACHE, API_CACHE]);
    event.waitUntil(
        caches.keys()
            .then((keys) => Promise.all(
                keys.filter((k) => !keep.has(k)).map((k) => caches.delete(k))
            ))
            .then(() => self.clients.claim())
    );
});

async function trimCache(cacheName, maxItems) {
    try {
        const cache = await caches.open(cacheName);
        const keys = await cache.keys();
        if (keys.length > maxItems) {
            const removeCount = keys.length - maxItems;
            await Promise.all(keys.slice(0, removeCount).map((k) => cache.delete(k)));
        }
    } catch (e) {}
}

function getLocalCacheAgeSec(res) {
    if (!res) return Infinity;
    const swTs = Number(res.headers.get('X-SW-Cached-At') || 0);
    if (!swTs) return 0;
    return Math.max(0, (Date.now() - swTs) / 1000);
}

function stampResponse(bodyTextOrBuf, origRes) {
    const headers = new Headers(origRes.headers);
    headers.set('X-SW-Cached-At', String(Date.now()));
    return new Response(bodyTextOrBuf, {
        status: origRes.status,
        statusText: origRes.statusText,
        headers
    });
}

async function cacheFirstStatic(request) {
    const cache = await caches.open(STATIC_CACHE);
    const cached = await cache.match(request);
    if (cached) return cached;
    const netRes = await fetch(request);
    if (netRes && netRes.ok) {
        cache.put(request, netRes.clone()).catch(() => {});
    }
    return netRes;
}

async function staleWhileRevalidateApi(event, request) {
    const cache = await caches.open(API_CACHE);
    const cached = await cache.match(request.url);
    const revalidate = fetch(request.url, { credentials: 'same-origin' })
        .then(async (netRes) => {
            if (netRes && netRes.ok) {
                try {
                    const txt = await netRes.clone().text();
                    let shouldCache = true;
                    if (request.url.includes('/history-live')) {
                        const parsed = JSON.parse(txt);
                        shouldCache = Boolean(parsed && ((parsed.points && parsed.points.length >= 2) || parsed.keepa_graph_url));
                    } else if (request.url.includes('/related')) {
                        const parsed = JSON.parse(txt);
                        shouldCache = Boolean(parsed && Array.isArray(parsed.deals) && parsed.deals.length > 0);
                    }
                    if (shouldCache) {
                        await cache.put(request.url, stampResponse(txt, netRes));
                        trimCache(API_CACHE, MAX_API_ENTRIES);
                    }
                } catch (e) {}
            }
            return netRes;
        })
        .catch(() => null);

    if (cached && getLocalCacheAgeSec(cached) < MAX_FRESH_SEC) {
        event.waitUntil(revalidate);
        return cached;
    }
    const fresh = await revalidate;
    return fresh || cached || new Response('{"error":"offline"}', { status: 503, headers: { 'Content-Type': 'application/json' } });
}

async function instantPageShell(event, request, urlKey) {
    const cache = await caches.open(PAGE_CACHE);
    const cached = await cache.match(urlKey);

    const netPromise = fetch(request.url, {
        credentials: 'same-origin',
        headers: { 'Accept': 'text/html,application/xhtml+xml' }
    })
        .then(async (netRes) => {
            if (netRes && netRes.ok && (netRes.headers.get('content-type') || '').includes('text/html')) {
                try {
                    const htmlText = await netRes.clone().text();
                    // Never overwrite complete cached HTML with a progressive skeleton placeholder
                    if (htmlText && !htmlText.includes('shrink-0 skeleton-card')) {
                        await cache.put(urlKey, stampResponse(htmlText, netRes));
                        trimCache(PAGE_CACHE, MAX_PAGE_ENTRIES);
                    }
                } catch (e) {}
            }
            return netRes;
        })
        .catch(() => null);

    if (cached && getLocalCacheAgeSec(cached) < MAX_FRESH_SEC) {
        event.waitUntil(netPromise);
        return cached;
    }

    if (cached) {
        const raced = await Promise.race([
            netPromise,
            new Promise((resolve) => setTimeout(() => resolve(null), 450))
        ]);
        if (raced) return raced;
        event.waitUntil(netPromise);
        return cached;
    }

    const firstNet = await netPromise;
    if (firstNet) return firstNet;
    return caches.match('/') || new Response('<h1>Offline</h1><p>Please check your connection and retry.</p>', {
        status: 503,
        headers: { 'Content-Type': 'text/html; charset=utf-8' }
    });
}

self.addEventListener('fetch', (event) => {
    const req = event.request;
    if (req.method !== 'GET') return;
    if (req.headers.get('Authorization')) return;

    const url = new URL(req.url);
    if (url.origin !== self.location.origin) return;

    const p = url.pathname;
    if (p === '/sw.js' || p.startsWith('/admin') || p.startsWith('/pnther') || p.startsWith('/api/admin') || p.startsWith('/api/deal/redirect') || p.startsWith('/health')) {
        return;
    }

    if (p.startsWith('/static/') || p === '/favicon.ico' || p === '/apple-touch-icon.png') {
        event.respondWith(cacheFirstStatic(req));
        return;
    }

    if (
        p === '/api/public/stats' ||
        p === '/api/public/categories' ||
        (p.startsWith('/api/public/deal/') && (p.endsWith('/related') || p.endsWith('/history-live')))
    ) {
        event.respondWith(staleWhileRevalidateApi(event, req));
        return;
    }

    if (p.startsWith('/api/')) return;

    const accept = req.headers.get('Accept') || '';
    if (req.mode === 'navigate' || accept.includes('text/html')) {
        const urlKey = url.pathname + url.search;
        event.respondWith(instantPageShell(event, req, urlKey));
    }
});
