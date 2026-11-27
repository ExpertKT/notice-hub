/* Installation uses the browser's own prompt; iOS exposes its Share menu instead. */
(function () {
  'use strict';
  var networkFetch = window.fetch;
  window.fetch = function (input, options) {
    var url = new URL(input instanceof Request ? input.url : input, location.href);
    var method = options && options.method || (input instanceof Request ? input.method : 'GET');
    if (url.origin === location.origin && (url.pathname === '/api' || url.pathname.indexOf('/api/') === 0) &&
        !/^(GET|HEAD)$/i.test(method) && (navigator.onLine === false || document.body.classList.contains('net-down'))) {
      return Promise.reject(new Error('当前只读：服务没连上，这次修改没有发送。连上后点「重试」。'));
    }
    return networkFetch.call(window, input, options);
  };
  var manifestURL = '';

  // The server exchanges token for an HttpOnly cookie. Keep only the query still
  // present after that exchange; never put a token back after the page removed it.
  if (location.search && window.isSecureContext) {
    fetch('/manifest.webmanifest', { cache: 'no-store' }).then(function (response) {
      if (!response.ok) throw new Error('manifest');
      return response.json();
    }).then(function (manifest) {
      manifest.id = location.origin + '/';
      manifest.scope = location.origin + '/';
      manifest.start_url = location.origin + '/' + location.search;
      manifest.icons.forEach(function (icon) { icon.src = new URL(icon.src, location.origin).href; });
      manifestURL = URL.createObjectURL(new Blob([JSON.stringify(manifest)], { type: 'application/manifest+json' }));
      document.querySelector('link[rel="manifest"]').href = manifestURL;
    }).catch(function () { /* The bundled manifest remains available. */ });
  }
  window.addEventListener('pagehide', function () { if (manifestURL) URL.revokeObjectURL(manifestURL); });
})();
