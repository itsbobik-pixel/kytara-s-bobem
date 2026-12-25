// Veřejné běhové nastavení aplikace.
// Na localhostu volá stejnosměrné API (Node server nebo Vite proxy).
// Produkční frontend na GitHub Pages volá Cloudflare Worker.
(function () {
  var local = location.hostname === 'localhost' || location.hostname === '127.0.0.1';
  window.ZPEVNIK_CONFIG = {
    apiBase: local ? '' : 'https://zpevnik-api.itsbobik.workers.dev',
  };
})();
