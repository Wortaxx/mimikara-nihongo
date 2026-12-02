// オフラインでも使えるように、アプリをキャッシュに保存する。
const CACHE = 'animejp-v27';
const FILES = ['./', 'index.html', 'app.css', 'app.js', 'audio.js', 'anki.js', 'grammar_ja.js', 'fflate.min.js', 'sql-wasm.js', 'sql-wasm.wasm', 'manifest.webmanifest', 'icon.svg', 'icon-192.png', 'icon-512.png', 'icon-maskable.png'];
// 新しい版を入れるときは、ブラウザに残っている古いファイル（GitHub Pages は10分残る）を使わずにネットから取る
self.addEventListener('install', e => { e.waitUntil(caches.open(CACHE).then(c => c.addAll(FILES.map(f => new Request(f, { cache: 'reload' })))).then(() => self.skipWaiting())); });
self.addEventListener('activate', e => { e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim())); });
self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== location.origin) return;
  // 「最新版に更新」の確認（?nc=）は、キャッシュではなく必ずネットに聞く
  if (url.searchParams.has('nc')) { e.respondWith(fetch(e.request, { cache: 'no-store' })); return; }
  // キャッシュがあればすぐにそれを使い（電波が弱くても一瞬で開く）、裏でネットから新しい版を取ってくる（次に開いたときに反映）
  const net = fetch(e.request, { cache: 'no-cache' }).then(r => { if (r.ok) { const copy = r.clone(); caches.open(CACHE).then(c => c.put(e.request, copy)); } return r; });
  e.waitUntil(net.catch(() => { }));
  e.respondWith(caches.match(e.request, { ignoreSearch: true }).then(hit => hit || net));
});
