// Browser Back/Forward inside HyperCore Manager.
// HCM is one page: without this the browser's Back left HCM for the previous site. Every change of tab, sub-tab,
// cluster or VM vulnerability page the user makes becomes a history entry (same URL, the view in history.state);
// Back and Forward bring that view back. Changes HCM makes by itself (startup, a tab that disappears) replace the
// current entry instead of adding one, so Back never stops on a view the user did not choose.
(function () {
  const SUBS = {   // tab → [sub-tab selector, its data attribute, its switch function]
    infraviewer:     ['.iv-sub-tab.active', 'ivpanel', 'switchIvPanel'],
    clusterbalancer: ['.cb-sub-tab.active', 'cbpanel', 'switchCbPanel'],
    sentinel:        ['.sentinel-sub-tab.active', 'spanel', 'switchSentinelPanel'],
    settings:        ['.settings-sub-tab.active', 'setpanel', 'switchSettingsPanel'],
    exports:         ['.exports-sub-tab.active', 'expanel', 'switchExportsPanel'],
  };
  let restoring = false, queued = false, lastInput = 0;

  function current() {
    const tab = (document.querySelector('.tab-content.active')?.id || '').replace(/^tab-/, '') || null;
    const sub = SUBS[tab] ? (document.querySelector(SUBS[tab][0])?.dataset[SUBS[tab][1]] || null) : null;
    const vm = tab === 'vuln' && typeof _vu !== 'undefined' && _vu.vm ? { ..._vu.vm } : null;
    // the overview shows every cluster: its entry names none, so Back to it does not switch (and reload) one
    const cluster = tab !== 'home' && typeof currentCluster !== 'undefined' ? currentCluster : null;
    return { hcm: 1, tab, sub, cluster, vm };
  }
  const same = (a, b) => !!a && !!b && a.tab === b.tab && a.sub === b.sub && a.cluster === b.cluster
    && (a.vm?.vm_uuid || null) === (b.vm?.vm_uuid || null);

  function record() {
    queued = false;
    if (restoring) return;
    const s = current();
    if (!s.tab || same(s, history.state)) return;
    // only a click or key press of the last moment adds an entry; anything else HCM did by itself
    if (Date.now() - lastInput < 1500 && history.state && history.state.hcm) history.pushState(s, '');
    else history.replaceState(s, '');
  }
  function queue() { if (!queued) { queued = true; setTimeout(record, 0); } }

  // the navigation functions are globals called from onclick attributes: wrap them, the page keeps calling them by name
  function wrap(name) {
    const f = window[name];
    if (typeof f !== 'function' || f._hcmNav) return;
    const w = function (...a) { const r = f.apply(this, a); queue(); return r; };
    w._hcmNav = true;
    window[name] = w;
  }

  async function restore(s) {
    restoring = true;
    try {
      const known = typeof CLUSTERS === 'undefined' || CLUSTERS.some(c => c.cluster_id === s.cluster);
      if (s.cluster && s.cluster !== currentCluster && known) selectCluster(s.cluster);
      if (s.tab && document.getElementById(`tab-${s.tab}`)) {
        const navTab = document.querySelector(`.nav-tab[data-tab="${s.tab}"]`);
        if (!navTab || !navTab.hidden) {
          if (s.tab === 'vuln' && typeof _vu !== 'undefined') _vu.vm = s.vm ? { ...s.vm } : null;
          switchTab(s.tab);
          const sw = SUBS[s.tab] && window[SUBS[s.tab][2]];
          if (s.sub && sw && document.querySelector(`[data-${SUBS[s.tab][1]}="${s.sub}"]`)) sw(s.sub);
        }
      }
    } finally {
      // the view as it really is now (a tab may no longer be allowed) becomes this entry
      setTimeout(() => { restoring = false; history.replaceState(current(), ''); }, 0);
    }
  }

  window.addEventListener('popstate', e => {
    const s = e.state;
    if (!s || !s.hcm) return;
    // a dialog is open: Back must not change the page underneath it (or drop what is typed in it)
    if (document.querySelector('.vm-modal-backdrop.visible')) { history.pushState(current(), ''); return; }
    restore(s);
  });
  for (const ev of ['pointerdown', 'keydown']) window.addEventListener(ev, () => { lastInput = Date.now(); }, true);

  document.addEventListener('DOMContentLoaded', () => {
    ['switchTab', 'switchIvPanel', 'switchCbPanel', 'switchSentinelPanel', 'switchSettingsPanel', 'switchExportsPanel',
     'selectCluster', 'vuOpenVm', 'vuLoadOverview'].forEach(wrap);
    history.replaceState(current(), '');
  });
})();
