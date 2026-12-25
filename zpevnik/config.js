// Veřejné běhové nastavení aplikace.
// Na localhostu volá stejnosměrné API (Node server nebo Vite proxy);
// účty a jejich sync ale vždy míří na produkční Worker.
(function () {
  var local = location.hostname === 'localhost' || location.hostname === '127.0.0.1';
  var cloud = 'https://zpevnik-api.itsbobik.workers.dev';
  window.ZPEVNIK_CONFIG = {
    apiBase: local ? '' : cloud,
    // Vždy Worker – účty, přihlášení a cloudový zpěvník nejsou v lokálním Node API.
    accountApiBase: cloud,
    // Stejný Supabase projekt a veřejný publishable klíč jako na playalong.cz.
    supabaseUrl: "https://sgzgfxvjenimimopcoio.supabase.co",
    supabaseKey: "sb_publishable_5aQHFv8a_2tlhSHx6dgCRQ_JltGgPSZ",
  };
})();
