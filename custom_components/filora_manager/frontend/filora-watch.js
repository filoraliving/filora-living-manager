/* Filora Living Manager: after an update, look once whether the new Filora Home really shows on this screen.
   It is not part of Filora Home, so it still works when a new version does not. It does nothing when no update is open. */
(() => {
  if (window.__filoraWatch) return; window.__filoraWatch = 1;
  const TAG = 'filora-home-panel', FILE = 'filora-home-panel.js', LIMIT = window.FILORA_WATCH_MS || 45000;
  try { performance.setResourceTimingBufferSize(3000); } catch (e) { /* the hub's page loads many files */ }
  const wait = ms => new Promise(r => setTimeout(r, ms));
  const here = () => location.pathname.split('/')[1] === 'filora-home';
  const hass = () => { const e = document.querySelector('home-assistant'); return e && e.hass; };
  const find = n => { for (const c of [...(n.shadowRoot ? n.shadowRoot.children : []), ...n.children]) { if (c.localName === TAG) return c; const r = find(c); if (r) return r; } return null; };
  const shown = () => { const p = customElements.get(TAG) && find(document.documentElement), h = p && p.querySelector('filora-home'); return !!(h && h.shadowRoot && h.shadowRoot.querySelector('.wrap')); };
  /* the versions of the panel file this page has loaded; the first one is the one that runs */
  const loaded = () => performance.getEntriesByType('resource').map(e => e.name).filter(n => n.includes(FILE)).map(n => new URL(n).searchParams.get('v'));
  const say = () => { const d = document.createElement('div'); d.dataset.filoraWatch = '1'; d.style.cssText = 'position:fixed;inset:auto 16px 24px;z-index:99999;padding:16px;border-radius:16px;background:#3a3229;color:#f3ebde;font:15px/1.5 sans-serif;text-align:center'; d.innerHTML = '<div>The update did not start. The previous version is being put back.</div><div dir="rtl">لم يعمل التحديث. تتم إعادة الإصدار السابق.</div>'; document.body.appendChild(d); };
  let busy = false;
  async function look() {
    if (busy || !here()) return; busy = true;
    try {
      let h; for (let i = 0; i < 40 && !((h = hass()) && h.callWS); i++) await wait(500);
      if (!h) return;
      const s = await h.callWS({ type: 'filora_manager/status' });
      if (!s.ok || s.state !== 'pending' || s.restart) return;
      const end = Date.now() + LIMIT; let seen = 0;
      while (Date.now() < end) {
        if (!here()) return;
        const first = loaded()[0]; /* the panel file may arrive later than this script, so look every time */
        if (first && first !== s.to) { /* this page still runs the version from before: load it again, once */
          const k = 'filora_watch_' + s.to; if (!sessionStorage.getItem(k)) { sessionStorage.setItem(k, '1'); location.reload(); } return;
        }
        if (shown()) { if (first === s.to) await h.callWS({ type: 'filora_manager/panel_report', version: s.to, ok: true }); return; }
        await wait(500); if (document.hidden || !(hass().connection || {}).connected) seen = 0; else seen += 500;
      }
      if (seen < LIMIT / 2) return; /* the screen was off or the connection was bad: no judgement */
      const url = (((((h.panels || {})['filora-home'] || {}).config || {})._panel_custom) || {}).module_url;
      const r = url && await fetch(url, { cache: 'no-store' }); if (!r || !r.ok || (await r.text()).length < 1000) return; /* could not be loaded here: the connection, not the version */
      if (shown()) return;
      say(); await h.callWS({ type: 'filora_manager/panel_report', version: s.to, ok: false });
    } catch (e) { /* an older Manager or no connection: nothing to do */ } finally { busy = false; }
  }
  window.addEventListener('location-changed', look); window.addEventListener('popstate', look); look();
})();
