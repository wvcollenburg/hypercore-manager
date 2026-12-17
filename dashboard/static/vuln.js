/* HyperCore Manager — vulnerabilities tab (plans/PLAN-vuln-scan.md).
 *
 * Folder overview (per VM: open findings by severity, known exploited, muted, end of life, outdated apps, and the
 * VMs that could not be scanned with the reason), a VM's findings grouped by what fixes them, a finding's notes
 * (visible upwards and to peers: the server sends only what this user may read), acknowledge and mute.
 * Data sources and the folder's scan settings. The browser hides what would be refused; the server checks.
 */
'use strict';

const _vu = { data: null, vm: null, vmData: null, filter: '', showMuted: false, open: {}, settings: null };
const _vuEsc = v => _clEsc(v);
const _VU_SEV = ['critical', 'high', 'medium', 'low', 'negligible', 'unknown'];
const _VU_REASONS = ['vendor', 'mitigated', 'accepted', 'false_positive'];
// endoflife.date product ids as people write them
const _VU_PRODUCTS = { 'windows-server': 'Windows Server', windows: 'Windows', ubuntu: 'Ubuntu', debian: 'Debian', rhel: 'Red Hat Enterprise Linux',
  'rocky-linux': 'Rocky Linux', almalinux: 'AlmaLinux', 'alpine-linux': 'Alpine Linux', centos: 'CentOS', 'oracle-linux': 'Oracle Linux',
  sles: 'SUSE Linux Enterprise Server', opensuse: 'openSUSE Leap', 'amazon-linux': 'Amazon Linux' };

function _vuSevBadge(sev) {
  const cls = { critical: 'err', high: 'warn', medium: 'notice' }[sev] || 'off';
  return `<span class="ex-badge ${cls}">${_vuEsc(t('vu.sev_' + (sev || 'unknown')))}</span>`;
}
function _vuEolBadge(st, eol) {
  if (!st || st === 'supported') return '';
  const cls = st === 'eol' ? 'err' : st === 'eol-soon' ? 'warn' : 'notice';
  return ` <span class="ex-badge ${cls}" title="${_vuEsc(eol ? t('vu.eol_date', {date: eol}) : '')}">${_vuEsc(t('vu.eol_' + st.replace('-', '_')))}</span>`;
}
function _vuDate(s) { return s ? _exFmt(s) : '—'; }
function _vuOs(systems) {
  const s = (systems || [])[0];
  if (!s) return '—';
  const os = s.os || {};
  return s.kind === 'windows' ? `${os.ProductName || 'Windows'} ${os.CurrentBuild || ''}.${os.UBR ?? ''}` : (os.PRETTY_NAME || os.ID || 'Linux');
}
function _vuCveLink(f) {
  const url = /^msrc/.test(f.source || '') ? `https://msrc.microsoft.com/update-guide/vulnerability/${encodeURIComponent(f.cve)}`
                                  : `https://www.cve.org/CVERecord?id=${encodeURIComponent(f.cve)}`;
  return `<a href="${url}" target="_blank" rel="noopener noreferrer">${_vuEsc(f.cve)}</a>${_vuNameBadge(f.cve)}`;
}

// names CVEs are widely known by (NemesIIS, Log4Shell): static/vuln_names.json, read once
let _VU_NAMES = null;
async function _vuLoadNames() {
  if (_VU_NAMES) return;
  try {
    const r = await fetch('/static/vuln_names.json', {credentials: 'same-origin'});
    _VU_NAMES = r.ok ? ((await r.json()).names || {}) : {};
  } catch (e) { _VU_NAMES = {}; }
}
function _vuName(cve) { return ((_VU_NAMES || {})[cve] || {}).name || ''; }
function _vuNameBadge(cve) {
  const n = (_VU_NAMES || {})[cve];
  return n ? ` <span class="ex-badge notice" title="${_vuEsc(n.by ? t('vu.name_by', {by: n.by}) : t('vu.name_hint'))}">${_vuEsc(n.name)}</span>` : '';
}

// known exploited, not checkable by this scan (scanner/unchecked.py): per VM where its product looks installed,
// and the rest of the recent ones collapsed on the overview
function _vuWhy(w) {
  if (!w) return '';
  if (w.via === 'dotnet') return t('vu.why_dotnet', {v: w.version || '4.x'}) + (w.iis ? ' · ' + t('vu.why_iis') : '');
  return t('vu.why_program', {p: w.program || '', v: w.version || ''}).trim() + (w.status === 'outdated' ? ' · ' + t('vu.app_outdated') : '');
}

function _vuUncheckedRow(u, extra) {
  return `<tr><td style="white-space:nowrap;">${_vuCveLink({cve: u.cve, source: /^microsoft$/i.test(u.vendor || '') ? 'msrc' : ''})}</td>
    <td>${_vuEsc(u.title || [u.vendor, u.product].filter(Boolean).join(' '))}${u.ransomware ? ` <span class="ex-badge err">${t('vu.ransomware')}</span>` : ''}</td>
    <td style="font-size:12px;">${extra}</td>
    <td style="font-size:12px;color:var(--text-muted);white-space:nowrap;">${_vuEsc(u.added || '')}</td></tr>`;
}

function _vuUncheckedVm(list) {
  if (!list.length) return '';
  return `<div class="pol-card" style="margin:0 0 14px;border-left:3px solid var(--accent-red);">
    <div style="font-weight:600;">${t('vu.unchecked_vm_title', {n: list.length})}</div>
    <div class="um-hint">${t('vu.unchecked_hint')}</div>
    <table class="um-table" style="margin-top:8px;"><thead><tr><th>CVE</th><th>${t('vu.col_what')}</th><th>${t('vu.col_why')}</th><th>${t('vu.col_kev_added')}</th></tr></thead><tbody>
      ${list.map(u => _vuUncheckedRow(u, _vuEsc(_vuWhy(u.why)))).join('')}</tbody></table></div>`;
}

function _vuUncheckedOverview(vms, recent) {
  const by = {};
  for (const v of vms) for (const u of v.unchecked || []) {
    (by[u.cve] = by[u.cve] || {u, vms: []}).vms.push(v.vm_name || v.vm_uuid);
  }
  const mine = Object.values(by).sort((a, b) => String(b.u.added).localeCompare(String(a.u.added)));
  const rest = ((recent || {}).entries || []).filter(u => !by[u.cve]);
  const open = _vu.open['__unchecked'];
  return `${mine.length ? `<div class="pol-card" style="margin:0 0 14px;border-left:3px solid var(--accent-red);">
      <div style="font-weight:600;">${t('vu.unchecked_title', {n: mine.length})}</div>
      <div class="um-hint">${t('vu.unchecked_hint')}</div>
      <table class="um-table" style="margin-top:8px;"><thead><tr><th>CVE</th><th>${t('vu.col_what')}</th><th>${t('vu.col_vms')}</th><th>${t('vu.col_kev_added')}</th></tr></thead><tbody>
        ${mine.map(x => _vuUncheckedRow(x.u, _vuEsc(x.vms.sort().join(', ')))).join('')}</tbody></table></div>` : ''}
    ${rest.length ? `<div class="pol-card" style="margin:0 0 14px;"><div style="display:flex;gap:8px;align-items:center;">
      <span style="flex:1;">${t('vu.unchecked_rest', {n: rest.length, days: (recent || {}).days || 90})}</span>
      <button class="um-action-btn" onclick="_vu.open.__unchecked = !_vu.open.__unchecked; vuLoadOverview()">${open ? '▴' : '▾'}</button></div>
      <div class="um-hint">${t('vu.unchecked_rest_hint')}</div>
      ${open ? `<table class="um-table" style="margin-top:8px;"><thead><tr><th>CVE</th><th>${t('vu.col_what')}</th><th>${t('vu.col_vendor')}</th><th>${t('vu.col_kev_added')}</th></tr></thead><tbody>
        ${rest.map(u => _vuUncheckedRow(u, _vuEsc([u.vendor, u.product].filter(Boolean).join(' · ')))).join('')}</tbody></table>` : ''}</div>` : ''}`;
}

// ─────────────────────────────────────────────────────────────── tab ──
function vuUpdateTab() {
  const tab = document.getElementById('navTabVuln');
  if (!tab) return;
  const service = (typeof _exAvailable !== 'undefined' && _exAvailable) || !!window._vuAvailable;
  const show = !!window.HCM_ACCESS && canSome('vuln.view', currentCluster) && service;
  tab.hidden = !show;
  if (!show && document.getElementById('tab-vuln')?.classList.contains('active')) switchTab('infraviewer');
}

async function loadVuln() {
  vuUpdateTab();
  if (_vu.vm && _vu.vm.cluster_id) return vuOpenVm(_vu.vm.cluster_id, _vu.vm.vm_uuid, _vu.vm.vm_name);
  return vuLoadOverview();
}

async function vuLoadOverview() {
  _vu.vm = null;
  await _vuLoadNames();
  const el = document.getElementById('vuContent');
  const cid = currentCluster;
  el.innerHTML = `<div class="empty-state">${t('vu.loading')}</div>`;
  let ov, st, src;
  try {
    [ov, st, src] = await Promise.all([_exCall('GET', '/api/backup/vulnscan/overview'),
                                       _exCall('GET', '/api/backup/vulnscan').catch(() => null),
                                       _exCall('GET', '/api/backup/vulnscan/sources').catch(() => null)]);
  } catch (e) { el.innerHTML = `<div class="empty-state">${_vuEsc(e.message)}</div>`; return; }
  if (cid !== currentCluster) return;           // switched clusters meanwhile
  _vu.data = ov; _vu.settings = st;
  const vms = (ov.vms || []).slice().sort((a, b) => (b.kev - a.kev) || (b.critical - a.critical) || (b.high - a.high)
                                                    || String(a.vm_name).localeCompare(String(b.vm_name)));
  const matched = new Set(vms.map(v => v.cluster_id + '/' + v.vm_uuid));
  const failed = (ov.scans || []).filter(s => !['ok', 'partial', 'unchanged', 'running'].includes(s.status));
  const sum = k => vms.reduce((n, v) => n + (Number(v[k]) || 0), 0);
  const eol = vms.filter(v => v.eol_status === 'eol' || v.eol_status === 'eol-soon').length;
  const apps = vms.reduce((n, v) => n + ((v.counts || {}).apps_outdated || 0), 0);
  const tile = (n, label, cls) => `<div class="pol-card" style="flex:1;min-width:130px;text-align:center;margin:0;">
      <div style="font-size:24px;font-weight:600;${cls ? `color:var(${cls});` : ''}">${n}</div><div style="font-size:12px;color:var(--text-muted);">${label}</div></div>`;
  el.innerHTML = `
    ${_vuHeader(st, src, ov.scanner)}
    <div style="display:flex;gap:10px;flex-wrap:wrap;margin:10px 0 14px;">
      ${tile(vms.length, t('vu.t_vms'))}
      ${tile(sum('kev'), t('vu.t_kev'), sum('kev') ? '--accent-red' : '')}
      ${tile(sum('critical'), t('vu.t_critical'), sum('critical') ? '--accent-red' : '')}
      ${tile(sum('high'), t('vu.t_high'), sum('high') ? '--accent-amber' : '')}
      ${tile(eol, t('vu.t_eol'), eol ? '--accent-amber' : '')}
      ${tile(apps, t('vu.t_apps'))}
      ${tile(sum('muted'), t('vu.t_muted'))}
    </div>
    ${_vuUncheckedOverview(vms, ov.unchecked)}
    ${vms.length ? `<div class="settings-group"><table class="um-table"><thead><tr>
        <th>${t('vu.col_vm')}</th><th>${t('vu.col_os')}</th><th title="${_vuEsc(t('vu.kev_hint'))}">${t('vu.col_kev')}</th>
        <th>${t('vu.sev_critical')}</th><th>${t('vu.sev_high')}</th><th>${t('vu.sev_medium')}</th><th>${t('vu.sev_low')}</th>
        <th>${t('vu.col_muted')}</th><th>${t('vu.col_apps')}</th><th>${t('vu.col_matched')}</th></tr></thead><tbody>
      ${vms.map(v => `<tr style="cursor:pointer" tabindex="0" onclick="vuOpenVm('${_vuEsc(v.cluster_id)}', '${_vuEsc(v.vm_uuid)}', this.dataset.name)"
            onkeydown="if (event.key === 'Enter') this.click()" data-name="${_vuEsc(v.vm_name || v.vm_uuid)}">
          <td class="um-username">${_vuEsc(v.vm_name || v.vm_uuid)}${(v.unchecked || []).length ? ` <span class="ex-badge err" title="${_vuEsc(t('vu.unchecked_hint'))}">${t('vu.check_by_hand')}</span>` : ''}${v.error ? ` <span class="ex-badge warn" title="${_vuEsc(v.error)}">${t('vu.incomplete')}</span>` : ''}</td>
          <td style="font-size:12px;">${_vuEsc(_vuOs(v.systems))}${_vuEolBadge(v.eol_status, ((v.systems || [])[0] || {}).eol?.eol)}</td>
          <td>${v.kev ? `<span class="ex-badge err">${v.kev}</span>` : '0'}</td>
          <td>${v.critical || 0}</td><td>${v.high || 0}</td><td>${v.medium || 0}</td><td>${v.low || 0}</td>
          <td>${v.muted || 0}</td>
          <td>${(v.counts || {}).apps_outdated ? `${v.counts.apps_outdated} / ${v.counts.apps}` : (v.counts || {}).apps ? '0' : '—'}</td>
          <td style="font-size:12px;color:var(--text-muted);">${_vuDate(v.matched_at)}</td></tr>`).join('')}
      </tbody></table></div>` : `<div class="empty-state">${t(st && !st.enabled ? 'vu.none_off' : 'vu.none')}</div>`}
    ${failed.length ? `<h3 style="margin:18px 0 6px;font-size:14px;">${t('vu.not_scanned')}</h3>
      <div class="um-hint" style="margin-bottom:6px;">${t('vu.not_scanned_hint')}</div>
      <div class="settings-group"><table class="um-table"><thead><tr><th>${t('vu.col_vm')}</th><th>${t('vu.col_reason')}</th><th>${t('vu.col_when')}</th><th></th></tr></thead><tbody>
      ${failed.map(s => `<tr><td class="um-username"><a href="#" onclick="event.preventDefault(); vuOpenVm(this.dataset.c, this.dataset.v, this.dataset.n)" data-c="${_vuEsc(s.cluster_id)}" data-v="${_vuEsc(s.vm_uuid)}" data-n="${_vuEsc(s.vm_name || s.vm_uuid)}">${_vuEsc(s.vm_name || s.vm_uuid)}</a>${matched.has(s.cluster_id + '/' + s.vm_uuid) ? ` <span class="ex-badge off">${t('vu.older_results')}</span>` : ''}</td>
          <td style="font-size:12px;">${_vuEsc(t('vu.status_' + s.status))}${s.detail ? ': ' + _vuEsc(s.detail) : ''}${/encrypted/i.test(s.detail || '') && can('vuln.keys.manage', s.cluster_id) ? ` <button class="um-action-btn" onclick="vuKeyAdd(this.dataset.k, this.dataset.vm)" data-k="${_vuEsc(((s.detail || '').match(/[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}/i) || [''])[0])}" data-vm="${_vuEsc(/LUKS/.test(s.detail || '') ? s.vm_uuid : '')}">${t('vu.keys_add')}</button>` : ''}</td>
          <td style="font-size:12px;color:var(--text-muted);">${_vuDate(s.finished_at || s.started_at)}</td>
          <td>${_vuMayScan(s.cluster_id, s.vm_uuid) ? `<button class="um-action-btn" onclick="vuScanVm(this.dataset.c, this.dataset.v, this.dataset.n)" data-c="${_vuEsc(s.cluster_id)}" data-v="${_vuEsc(s.vm_uuid)}" data-n="${_vuEsc(s.vm_name || s.vm_uuid)}">${t('vu.scan_now')}</button>` : ''}</td></tr>`).join('')}
      </tbody></table></div>` : ''}
    <div class="um-hint" style="margin-top:14px;">${t('vu.coverage')}</div>`;
}

function _vuHeader(st, src, scanner) {
  const folder = st ? (st.folder_name || t('vu.unfiled')) : '';
  const state = st ? (st.enabled ? `<span class="ex-badge ok">${t('vu.on')}</span>` : `<span class="ex-badge off">${t('vu.off')}</span>`) : '';
  const s = (src && src.sources) || {};
  const names = ['grype', 'msrc', 'kev', 'epss', 'eol', 'winget'];
  const srcLine = src && src.running === false || (scanner && !scanner.running)
    ? `<span class="ex-badge warn">${t('vu.scanner_down')}</span>`
    : names.map(n => {
        const x = s[n] || {};
        const bad = !x.refreshed;
        return `<span class="ex-badge ${x.error ? 'warn' : bad ? 'off' : 'ok'}" title="${_vuEsc([x.detail, x.error].filter(Boolean).join(' · '))}">${_vuEsc(t('vu.src_' + n))}${x.built ? ' ' + _vuEsc(String(x.built).slice(0, 10)) : bad ? ' …' : ''}</span>`;
      }).join(' ');
  return `<div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
      ${st ? `<div><strong>${_vuEsc(folder)}</strong> ${state}</div>` : ''}
      <div style="flex:1;font-size:12px;">${t('vu.data')} ${srcLine}</div>
      ${st && can('vuln.manage', currentCluster) ? `<button class="um-action-btn" onclick="vuSettings()">${t('vu.settings')}</button>` : ''}
      ${canSome('vuln.manage', currentCluster) ? `<button class="um-action-btn" onclick="vuPickVm()">${t('vu.scan_vm')}</button>` : ''}
      ${can('vuln.keys.manage', currentCluster) ? `<button class="um-action-btn" onclick="vuKeys()">${t('vu.keys')}</button>` : ''}
      ${can('install.manage') ? `<button class="um-action-btn" onclick="vuRefreshSources()">${t('vu.refresh_data')}</button>` : ''}
      <button class="refresh-btn" onclick="vuLoadOverview()">${t('vu.reload')}</button>
    </div>`;
}

async function vuRefreshSources() {
  try { await _exCall('POST', '/api/backup/vulnscan/sources/refresh'); showToast(t('vu.refresh_started'), 'ok'); }
  catch (e) { showToast(e.status === 409 ? t('vu.refresh_busy') : e.message, 'err'); }
}

// ───────────────────────────────────────────────────────── settings ──
function vuSettings() {
  const s = _vu.settings || {};
  const m = hcmModal({
    title: _vuEsc(t('vu.settings_title', {folder: s.folder_name || t('vu.unfiled')})), width: 'min(560px, 96vw)',
    body: `<label class="hcm-field" style="flex-direction:row;align-items:center;gap:8px;"><input type="checkbox" id="vuSetOn" ${s.enabled ? 'checked' : ''}><span>${t('vu.set_enabled')}</span></label>
      <div class="um-hint">${t('vu.set_enabled_hint')}</div>
      <label class="hcm-field"><span>${t('vu.set_max_age')}</span><input class="um-input" id="vuSetAge" type="number" min="0" max="90" value="${s.max_age_days ?? 7}"></label>
      <div class="um-hint">${t('vu.set_max_age_hint')}</div>
      <div style="display:flex;gap:10px;">
        <label class="hcm-field" style="flex:1"><span>${t('vu.set_from')}</span><input class="um-input" id="vuSetFrom" type="time" value="${_vuEsc(s.hours_from || '01:00')}"></label>
        <label class="hcm-field" style="flex:1"><span>${t('vu.set_until')}</span><input class="um-input" id="vuSetUntil" type="time" value="${_vuEsc(s.hours_until || '06:00')}"></label>
      </div>
      <label class="hcm-field"><span>${t('vu.set_limit')}</span><input class="um-input" id="vuSetLimit" type="number" min="60" max="900" value="${s.time_limit_seconds ?? 300}"></label>`,
    buttons: [
      { label: t('console.cancel'), onClick: h => h.close() },
      { label: t('vu.save'), kind: 'primary', onClick: async h => {
        const body = { enabled: document.getElementById('vuSetOn').checked, max_age_days: Number(document.getElementById('vuSetAge').value),
                       hours_from: document.getElementById('vuSetFrom').value, hours_until: document.getElementById('vuSetUntil').value,
                       time_limit_seconds: Number(document.getElementById('vuSetLimit').value) };
        try { _vu.settings = await _exCall('PUT', '/api/backup/vulnscan', body); h.close(); showToast(t('vu.saved'), 'ok'); vuLoadOverview(); }
        catch (e) { h.setMsg(e.message); }
      } },
    ],
  });
  return m;
}

// ─────────────────────────────────────────────────── unlock keys ──
// Keys live write-only on the cluster's proxy VMs (plans/PLAN-vuln-scan.md, Key store): this dialog lists what is
// there (key ID or VM, a hint), adds, deletes and imports. No answer ever carries a key, and none is kept here.
function _vuTime(x) { return x ? _exFmt(new Date(x * 1000).toISOString()) : '—'; }

function _vuProxyLine(p) {
  if (p.keystore) return p.error ? `<span class="ex-badge warn" title="${_vuEsc(p.error)}">${_vuEsc(p.name)}</span>` : `<span class="ex-badge ok">${_vuEsc(p.name)}</span>`;
  return `<span class="ex-badge off" title="${_vuEsc(p.reason === 'builtin' ? t('vu.keys_proxy_builtin') : t('vu.keys_proxy_version', {v: p.version || '?'}))}">${_vuEsc(p.name)}</span>`;
}

async function vuKeys() {
  for (const m of _hcmModals.slice()) if (m.el.querySelector('#vuKeysList')) m.close(null);     // reopened: replace it
  const h = hcmModal({ title: _vuEsc(t('vu.keys_title')), width: 'min(900px, 96vw)', body: `<div class="loading"><div class="spinner"></div></div>`,
                       buttons: [{ label: t('acc.close'), onClick: x => x.close() }] });
  let d;
  try { d = await _exCall('GET', '/api/backup/vulnscan/keys'); } catch (e) { h.setBody(''); h.setMsg(e.message); return; }
  _vu.keys = d;
  const holders = (d.proxies || []).filter(p => p.keystore);
  h.setBody(`<div id="vuKeysList"></div><div class="um-hint">${t('vu.keys_intro')}</div>
    <div style="margin:8px 0;font-size:13px;">${t('vu.keys_proxies')} ${(d.proxies || []).map(_vuProxyLine).join(' ') || '—'}</div>
    ${holders.length ? '' : `<div class="um-error">${t('vu.keys_no_proxy')}</div>`}
    ${(d.keys || []).length ? `<div class="settings-group"><table class="um-table"><thead><tr>
        <th>${t('vu.keys_col_kind')}</th><th>${t('vu.keys_col_ref')}</th><th>${t('vu.keys_col_hint')}</th><th>${t('vu.keys_col_comment')}</th>
        <th>${t('vu.keys_col_added')}</th><th>${t('vu.keys_col_used')}</th><th></th></tr></thead><tbody>
      ${d.keys.map((k, i) => `<tr>
        <td>${k.kind === 'bitlocker' ? 'BitLocker' : 'LUKS'}</td>
        <td style="font-family:var(--font-mono, monospace);font-size:12px;">${_vuEsc(k.kind === 'bitlocker' ? k.key_id : (k.vm_name || k.vm))}</td>
        <td style="white-space:nowrap;">${_vuEsc(k.hint || '')}</td><td style="font-size:12px;">${_vuEsc(k.comment || '')}</td>
        <td style="font-size:12px;">${_vuTime(k.added)}</td><td style="font-size:12px;">${_vuTime(k.last_used)}</td>
        <td style="white-space:nowrap;">${(k.missing_on || []).length ? `<span class="ex-badge warn">${_vuEsc(t('vu.keys_missing', {names: k.missing_on.join(', ')}))}</span> ` : ''}
          <button class="um-action-btn danger" onclick="vuKeyDelete(${i})">${t('vu.keys_delete')}</button></td></tr>`).join('')}
      </tbody></table></div>` : `<div class="empty-state">${t('vu.keys_empty')}</div>`}`);
  h.setButtons([
    ...(holders.length ? [{ label: t('vu.keys_import'), onClick: () => vuKeyImport() }, { label: t('vu.keys_add'), kind: 'primary', onClick: () => vuKeyAdd() }] : []),
    { label: t('acc.close'), onClick: x => x.close() }]);
}

function _vuKeyKind() {
  const bl = document.getElementById('vuKeyKind').value === 'bitlocker';
  document.getElementById('vuKeyBl').style.display = bl ? '' : 'none';
  document.getElementById('vuKeyLuks').style.display = bl ? 'none' : '';
}

async function vuKeyAdd(keyId, vmUuid) {
  let vms = [];
  try { vms = await _exCall('GET', '/api/backup/vms'); } catch (e) { /* the VM list is only needed for LUKS */ }
  const luks = !!vmUuid;
  hcmModal({
    title: _vuEsc(t('vu.keys_add')), width: 'min(560px, 96vw)',
    body: `<div class="um-hint">${t('vu.keys_write_only')}</div>
      <label class="hcm-field"><span>${t('vu.keys_col_kind')}</span><select class="um-input" id="vuKeyKind" onchange="_vuKeyKind()">
        <option value="bitlocker" ${luks ? '' : 'selected'}>${t('vu.keys_kind_bitlocker')}</option><option value="luks" ${luks ? 'selected' : ''}>${t('vu.keys_kind_luks')}</option></select></label>
      <div id="vuKeyBl" style="${luks ? 'display:none' : ''}">
        <label class="hcm-field"><span>${t('vu.keys_key_id')}</span><input class="um-input" id="vuKeyId" value="${_vuEsc(keyId || '')}" placeholder="4A3B9C1D-2E5F-4071-8899-AABBCCDDEEFF" autocomplete="off" spellcheck="false"></label>
        <div class="um-hint">${t('vu.keys_key_id_hint')}</div>
        <label class="hcm-field"><span>${t('vu.keys_secret_bl')}</span><input class="um-input" id="vuKeyRp" type="password" autocomplete="new-password" spellcheck="false" placeholder="000000-000000-000000-000000-000000-000000-000000-000000"></label>
      </div>
      <div id="vuKeyLuks" style="${luks ? '' : 'display:none'}">
        <label class="hcm-field"><span>${t('vu.keys_vm')}</span><select class="um-input" id="vuKeyVm">
          ${vms.filter(v => !v.is_proxy).map(v => `<option value="${_vuEsc(v.uuid)}" ${v.uuid === vmUuid ? 'selected' : ''}>${_vuEsc(v.name)}</option>`).join('')}</select></label>
        <label class="hcm-field"><span>${t('vu.keys_secret_luks')}</span><input class="um-input" id="vuKeyPp" type="password" autocomplete="new-password" spellcheck="false"></label>
      </div>
      <label class="hcm-field"><span>${t('vu.keys_comment')}</span><input class="um-input" id="vuKeyCm" maxlength="200"></label>`,
    buttons: [
      { label: t('console.cancel'), onClick: h => h.close() },
      { label: t('vu.save'), kind: 'primary', onClick: async h => {
        const kind = document.getElementById('vuKeyKind').value;
        const body = kind === 'bitlocker'
          ? { kind, key_id: document.getElementById('vuKeyId').value.trim(), secret: document.getElementById('vuKeyRp').value.trim() }
          : { kind, vm_uuid: document.getElementById('vuKeyVm').value, secret: document.getElementById('vuKeyPp').value };
        body.comment = document.getElementById('vuKeyCm').value.trim();
        try {
          const r = await _exCall('POST', '/api/backup/vulnscan/keys', body);
          const failed = (r.results || []).filter(x => x.error).map(x => x.proxy);
          h.close();
          showToast(failed.length ? t('vu.keys_partial', {names: failed.join(', ')}) : t('vu.keys_saved'), failed.length ? 'err' : 'ok');
          if (document.getElementById('vuKeysList')) vuKeys();
        } catch (e) { h.setMsg(e.message); }
      } },
    ],
  });
}

async function vuKeyDelete(i) {
  const k = ((_vu.keys || {}).keys || [])[i];
  if (!k || !await hcmConfirm(t('vu.keys_delete_confirm', {ref: k.kind === 'bitlocker' ? k.key_id : (k.vm_name || k.vm)}), {danger: true, confirmLabel: t('vu.keys_delete')})) return;
  try {
    await _exCall('POST', '/api/backup/vulnscan/keys/delete', { entries: k.held_by, key_id: k.key_id, vm: k.vm });
    showToast(t('vu.keys_deleted'), 'ok');
  } catch (e) { showToast(e.message, 'err'); }
  vuKeys();
}

function _vuReport(r) {
  const c = (r && r.counts) || {};
  const lines = ((r && r.lines) || []).filter(l => l.result !== 'imported' && l.result !== 'unchanged');
  return `<div style="margin:8px 0;">${t('vu.keys_report', {imported: c.imported || 0, replaced: c.replaced || 0, unchanged: c.unchanged || 0, invalid: c.invalid || 0, duplicate: c.duplicate || 0})}</div>
    ${lines.length ? `<div class="settings-group" style="max-height:260px;overflow:auto;"><table class="um-table"><tbody>
      ${lines.map(l => `<tr><td style="white-space:nowrap;">${t('vu.keys_line', {line: l.line})}</td><td style="font-family:var(--font-mono, monospace);font-size:12px;">${_vuEsc(l.ref)}</td>
        <td>${_vuEsc(t('vu.keys_result_' + l.result))}${l.reason ? ': ' + _vuEsc(l.reason) : ''}</td></tr>`).join('')}</tbody></table></div>` : ''}`;
}

function vuKeyImport() {
  let text = null;
  hcmModal({
    title: _vuEsc(t('vu.keys_import')), width: 'min(720px, 96vw)',
    body: `<div class="um-hint">${t('vu.keys_import_hint')}</div>
      <label class="hcm-field"><span>${t('vu.keys_file')}</span><input class="um-input" id="vuKeyFile" type="file" accept=".csv,.txt,text/csv"></label>
      <div id="vuKeyReport"></div>`,
    buttons: [
      { label: t('console.cancel'), onClick: h => h.close() },
      { label: t('vu.keys_dry_run'), onClick: async h => {
        const f = document.getElementById('vuKeyFile').files[0];
        if (!f) { h.setMsg(t('vu.keys_pick_file')); return; }
        text = await f.text();
        try {
          const r = await _exCall('POST', '/api/backup/vulnscan/keys/import', { csv: text, dry_run: true });
          h.setMsg('');
          document.getElementById('vuKeyReport').innerHTML = _vuReport(r.report);
          const n = ((r.report || {}).counts || {}).imported + (((r.report || {}).counts || {}).replaced || 0) || 0;
          h.setButtons([{ label: t('console.cancel'), onClick: x => x.close() },
            ...(n ? [{ label: t('vu.keys_do_import', {n}), kind: 'primary', onClick: async x => {
              try {
                const res = await _exCall('POST', '/api/backup/vulnscan/keys/import', { csv: text, dry_run: false });
                text = null;
                const failed = (res.proxies || []).filter(p => p.error).map(p => p.proxy);
                document.getElementById('vuKeyReport').innerHTML = _vuReport(res.report);
                x.setButtons([{ label: t('acc.close'), onClick: y => { y.close(); vuKeys(); } }]);
                x.setMsg(failed.length ? t('vu.keys_partial', {names: failed.join(', ')}) : t('vu.keys_imported'), failed.length ? 'err' : 'ok');
              } catch (e) { x.setMsg(e.message); }
            } }] : [])]);
        } catch (e) { h.setMsg(e.message); }
      } },
    ],
    onClose: () => { text = null; },
  });
}

// ─────────────────────────────────────────────────────────────── VM ──
async function vuOpenVm(cid, vm, name) {
  _vu.vm = { cluster_id: cid, vm_uuid: vm, vm_name: name };
  await _vuLoadNames();
  const el = document.getElementById('vuContent');
  el.innerHTML = `<div class="empty-state">${t('vu.loading')}</div>`;
  let d;
  try { d = await _exCall('GET', `/api/backup/vulnscan/vm?vm=${encodeURIComponent(vm)}&cluster=${encodeURIComponent(cid)}`); }
  catch (e) { el.innerHTML = `<button class="refresh-btn" onclick="vuLoadOverview()">← ${t('vu.back')}</button><div class="empty-state">${_vuEsc(e.message)}</div>`; return; }
  if (!_vu.vm || _vu.vm.vm_uuid !== vm) return;
  _vu.vmData = d;
  vuRenderVm();
}

function _vuDecisionFor(f, kind) {
  return ((_vu.vmData || {}).decisions || []).find(d => d.kind === kind && d.cve === f.cve && d.product === f.product);
}

function _vuRemText(g) {
  switch (g.kind) {
    case 'windows-update': return t('vu.rem_cu', {kb: _vuEsc(g.kb || ''), build: _vuEsc(g.target || '')});
    case 'dotnet-update': return t('vu.rem_dotnet', {kb: _vuEsc(g.kb || ''), build: _vuEsc(g.target || '')})
                                 + (g.with_windows ? '. ' + t('vu.rem_dotnet_with_windows') : '');
    case 'dotnet-eol': return t('vu.rem_dotnet_eol', {v: _vuEsc(g.version || '4.x')});
    case 'package': return t('vu.rem_pkg', {pkg: _vuEsc(g.package), from: _vuEsc(g.installed), to: _vuEsc(g.target)});
    case 'app': return t('vu.rem_app', {app: _vuEsc(g.app), from: _vuEsc(g.installed), to: _vuEsc(g.target)});
    case 'old-kernels': return t('vu.rem_kernels', {n: (g.kernels || []).length, list: _vuEsc((g.kernels || []).join(', '))});
    case 'eol': return t(g.status === 'eol' ? 'vu.rem_eol' : 'vu.rem_eol_soon', {cycle: _vuEsc(`${_VU_PRODUCTS[g.product] || g.product} ${g.cycle}`), date: _vuEsc(g.eol || '')})
                       + (g.extended ? ' ' + t('vu.rem_extended', {date: _vuEsc(g.extended)}) : '');
    default: return _vuEsc(g.key);
  }
}

function vuRenderVm() {
  const d = _vu.vmData || {}, st = d.status || {}, vm = _vu.vm;
  const el = document.getElementById('vuContent');
  const sys = (st.systems || [])[0] || {};
  const findings = d.findings || [];
  const q = _vu.filter.trim().toLowerCase();
  const visible = findings.filter(f => (_vu.showMuted || !f.muted) && (!q || f.cve.toLowerCase().includes(q) || String(f.product).toLowerCase().includes(q) || _vuName(f.cve).toLowerCase().includes(q)));
  const byRem = {};
  for (const f of visible) (byRem[f.remediation || ''] = byRem[f.remediation || ''] || []).push(f);
  const rems = (st.remediations || []).filter(g => !['package', 'windows-update', 'dotnet-update'].includes(g.kind) || (byRem[g.key] || []).length || _vu.showMuted);
  const notesBy = {};
  for (const n of d.notes || []) notesBy[n.cve + '/' + n.product] = (notesBy[n.cve + '/' + n.product] || 0) + 1;
  const scan = (d.scans || [])[0];
  const mayScan = _vuMayScan(vm.cluster_id, vm.vm_uuid);
  const scanning = _vu.scanning === vm.vm_uuid;
  const scanBtn = mayScan ? `<button class="um-action-btn" onclick="vuScanNow()" ${scanning ? 'disabled' : ''}>${t(scanning ? 'vu.scanning' : 'vu.scan_now')}</button>` : '';
  if (!st.matched_at && !(st.systems || []).length) {
    const why = scan && scan.status !== 'running' ? t('vu.last_attempt', {when: _vuDate(scan.finished_at || scan.started_at), status: t('vu.status_' + scan.status)}) + (scan.detail ? ': ' + scan.detail : '') : '';
    const kid = ((scan && scan.detail || '').match(/[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}/i) || [''])[0];
    const keyBtn = scan && /encrypted/i.test(scan.detail || '') && can('vuln.keys.manage', vm.cluster_id)
      ? ` <button class="um-action-btn" onclick="vuKeyAdd(this.dataset.k, this.dataset.vm)" data-k="${_vuEsc(kid)}" data-vm="${_vuEsc(/LUKS/.test(scan.detail || '') ? vm.vm_uuid : '')}">${t('vu.keys_add')}</button>` : '';
    el.innerHTML = `
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:10px;">
      <button class="refresh-btn" onclick="vuLoadOverview()">← ${t('vu.back')}</button>
      <strong style="font-size:16px;">${_vuEsc(vm.vm_name || vm.vm_uuid)}</strong>
      <span style="flex:1"></span>${scanBtn}
    </div>
    <div class="empty-state">${t(scanning ? 'vu.scanning_hint' : 'vu.not_scanned_yet')}
      ${why ? `<div style="margin-top:8px;font-size:13px;">${_vuEsc(why)}${keyBtn}</div>` : ''}</div>`;
    return;
  }
  el.innerHTML = `
    <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:10px;">
      <button class="refresh-btn" onclick="vuLoadOverview()">← ${t('vu.back')}</button>
      <strong style="font-size:16px;">${_vuEsc(vm.vm_name || vm.vm_uuid)}</strong>
      <span style="font-size:13px;">${_vuEsc(_vuOs(st.systems))}${sys.kernel ? ' · ' + _vuEsc(t('vu.kernel', {k: sys.kernel})) : ''}</span>
      ${_vuEolBadge(st.eol_status, (sys.eol || {}).eol)}
      ${sys.pending_reboot ? `<span class="ex-badge warn">${t('vu.reboot_pending')}</span>` : ''}
      <span style="flex:1"></span>
      ${scanBtn}
    </div>
    <div class="um-hint" style="margin-bottom:10px;">${t('vu.matched', {when: _vuDate(st.matched_at)})}${scan ? ' · ' + t('vu.last_scan', {when: _vuDate(scan.finished_at || scan.started_at), status: _vuEsc(t('vu.status_' + scan.status))}) : ''}
      ${st.error ? `<div class="um-error" style="margin-top:6px;">${_vuEsc(st.error)}</div>` : ''}
      ${(st.notes || []).length && !st.error ? `<div style="margin-top:4px;">${(st.notes || []).map(_vuEsc).join('<br>')}</div>` : ''}</div>
    <div style="display:flex;gap:10px;align-items:center;margin-bottom:8px;flex-wrap:wrap;">
      <input class="um-input" style="max-width:280px;" placeholder="${_vuEsc(t('vu.filter'))}" value="${_vuEsc(_vu.filter)}"
             oninput="_vu.filter = this.value; clearTimeout(window._vuFt); window._vuFt = setTimeout(vuRenderVm, 250)">
      <label style="font-size:13px;display:flex;gap:6px;align-items:center;"><input type="checkbox" ${_vu.showMuted ? 'checked' : ''} onchange="_vu.showMuted = this.checked; vuRenderVm()">${t('vu.show_muted')}</label>
      <span style="font-size:12px;color:var(--text-muted);">${t('vu.n_findings', {n: visible.length, total: findings.length})}</span>
    </div>
    ${_vuUncheckedVm(st.unchecked || [])}
    <h3 style="margin:10px 0 6px;font-size:14px;">${t('vu.what_to_do')}</h3>
    ${rems.length ? rems.map(g => _vuRemCard(g, byRem[g.key] || [], notesBy)).join('') : `<div class="empty-state">${t('vu.nothing_to_do')}</div>`}
    ${_vuNofix(st.nofix || [])}
    ${_vuApps(st.apps || [])}`;
}

function _vuRemCard(g, fs, notesBy) {
  const open = _vu.open[g.key] || (!!_vu.filter && fs.length);
  const kev = fs.filter(f => f.kev || f.exploited).length;
  const head = `<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
      ${g.cves ? _vuSevBadge(g.severity) : ['eol', 'dotnet-eol'].includes(g.kind) ? _vuSevBadge(g.severity) : `<span class="ex-badge off">${t('vu.kind_' + g.kind.replace('-', '_'))}</span>`}
      <span style="flex:1;min-width:240px;">${_vuRemText(g)}</span>
      ${kev ? `<span class="ex-badge err" title="${_vuEsc(t('vu.kev_hint'))}">${t('vu.n_kev', {n: kev})}</span>` : ''}
      ${fs.length ? `<button class="um-action-btn" onclick="_vu.open['${_vuEsc(g.key)}'] = !_vu.open['${_vuEsc(g.key)}']; vuRenderVm()">${t('vu.n_cves', {n: fs.length})} ${open ? '▴' : '▾'}</button>` : ''}
    </div>`;
  if (!open || !fs.length) return `<div class="pol-card">${head}</div>`;
  const shown = fs.slice(0, _vu.open[g.key + ':all'] ? fs.length : 100);
  return `<div class="pol-card">${head}
    <table class="um-table" style="margin-top:8px;"><thead><tr><th>CVE</th><th>${t('vu.col_sev')}</th><th title="${_vuEsc(t('vu.epss_hint'))}">EPSS</th>
      <th>${t('vu.col_product')}</th><th>${t('vu.col_fixed')}</th><th>${t('vu.col_state')}</th><th></th></tr></thead><tbody>
    ${shown.map(f => {
      const mute = _vuDecisionFor(f, 'mute'), ack = _vuDecisionFor(f, 'ack');
      const nn = notesBy[f.cve + '/' + f.product] || 0;
      return `<tr>
        <td style="white-space:nowrap;">${_vuCveLink(f)}${f.kev || f.exploited ? ` <span class="ex-badge err">${t(f.kev ? 'vu.kev' : 'vu.exploited')}</span>` : ''}</td>
        <td>${_vuSevBadge(f.severity)}${f.cvss ? ` <span style="font-size:12px;color:var(--text-muted);">${Number(f.cvss).toFixed(1)}</span>` : ''}</td>
        <td style="font-size:12px;">${f.epss != null ? (f.epss * 100).toFixed(f.epss < 0.01 ? 2 : 1) + '%' : '—'}</td>
        <td style="font-size:12px;">${_vuEsc(f.product)} <span style="color:var(--text-muted);">${_vuEsc(f.installed || '')}</span></td>
        <td style="font-size:12px;">${_vuEsc(f.fixed_in || '')}${f.kb ? ' · ' + _vuEsc(f.kb) : ''}</td>
        <td style="font-size:12px;">${f.state === 'reopened' ? `<span class="ex-badge warn">${t('vu.reopened')}</span> ` : ''}${mute && f.muted ? `<span class="ex-badge off" title="${_vuEsc(t('vu.muted_by', {who: mute.created_by, until: _vuDate(mute.expires_at)}))}">${t('vu.muted')}</span> ` : ''}${mute && f.muted && mute.checks && mute.verify_state === 'holds' ? `<span class="ex-badge ok" title="${_vuEsc((mute.verify_detail || []).join(' · '))}">${t('vu.verified_short')}</span> ` : ''}${ack ? `<span class="ex-badge run" title="${_vuEsc(t('vu.acked_by', {who: ack.created_by}))}">${t('vu.acked')}</span>` : ''}</td>
        <td style="white-space:nowrap;"><button class="um-action-btn" onclick="vuFinding('${_vuEsc(f.cve)}', this.dataset.p)" data-p="${_vuEsc(f.product)}">${t('vu.details')}${nn ? ` (${nn})` : ''}</button></td></tr>`;
    }).join('')}</tbody></table>
    ${fs.length > shown.length ? `<button class="um-action-btn" style="margin-top:6px;" onclick="_vu.open['${_vuEsc(g.key)}:all'] = true; vuRenderVm()">${t('vu.show_all', {n: fs.length})}</button>` : ''}
  </div>`;
}

// Ubuntu/Debian/SUSE call the kernel source package linux (or linux-hwe-6.8, linux-aws, ...), Red Hat kernel;
// linux-firmware and linux-libc-dev are not the kernel
const _VU_KERNEL = /^(kernel(-rt)?|linux(-(signed|meta|hwe|lts|aws|azure|gcp|gke|gkeop|oracle|kvm|lowlatency|oem|raspi|ibm|nvidia|realtime|intel|iot|riscv|xilinx|bluefield)[-a-z0-9.]*)?)$/;
const _VU_SEVS = ['critical', 'high', 'medium', 'low', 'negligible', 'unknown'];

function _vuBySeverity(by) {
  return _VU_SEVS.filter(s => (by || {})[s]).map(s => `${by[s]} ${t('vu.sev_' + s)}`).join(' · ');
}

function _vuNofix(nofix) {
  if (!nofix.length) return '';
  const kernel = nofix.filter(x => _VU_KERNEL.test(x.package || ''));
  const other = nofix.filter(x => !_VU_KERNEL.test(x.package || ''));
  const sum = xs => xs.reduce((n, x) => n + (x.count || 0), 0);
  const merge = xs => xs.reduce((m, x) => { for (const [s, n] of Object.entries(x.by_severity || {})) m[s] = (m[s] || 0) + n; return m; }, {});
  const open = _vu.open['__nofix'];
  const row = n => `<tr><td>${_vuEsc(n.package)} <span style="color:var(--text-muted);font-size:12px;">${_vuEsc(n.installed || '')}</span></td>
        <td>${n.count}</td><td style="font-size:12px;">${_vuEsc(_vuBySeverity(n.by_severity)) || _vuSevBadge(n.severity)}</td>
        <td style="font-size:12px;">${_vuEsc(t('vu.fixstate_' + String(n.state || 'unknown').replace('-', '_')))}</td></tr>`;
  const head = `<thead><tr><th>${t('vu.col_product')}</th><th>${t('vu.col_count')}</th><th>${t('vu.col_by_sev')}</th><th>${t('vu.col_state')}</th></tr></thead>`;
  return `<div class="pol-card" style="margin-top:14px;"><div style="display:flex;gap:8px;align-items:center;">
      <span style="flex:1;">${t('vu.nofix', {p: nofix.length})}</span>
      <button class="um-action-btn" onclick="_vu.open.__nofix = !_vu.open.__nofix; vuRenderVm()">${open ? '▴' : '▾'}</button></div>
    <div class="um-hint">${t('vu.nofix_hint')}</div>
    ${open ? `
      ${kernel.length ? `<div style="margin-top:10px;font-weight:600;">${t('vu.nofix_kernel', {n: sum(kernel)})}</div>
        <div class="um-hint">${t('vu.nofix_kernel_hint')}</div>
        <div style="font-size:12px;margin-top:4px;">${_vuEsc(_vuBySeverity(merge(kernel)))}</div>` : ''}
      ${other.length ? `<div style="margin-top:10px;font-weight:600;">${t('vu.nofix_other', {n: sum(other), p: other.length})}</div>
        <div style="font-size:12px;margin-top:4px;">${_vuEsc(_vuBySeverity(merge(other)))}</div>` : ''}
      <table class="um-table" style="margin-top:8px;">${head}<tbody>${kernel.map(row).join('')}${other.map(row).join('')}</tbody></table>` : ''}</div>`;
}

function _vuApps(apps) {
  if (!apps.length) return '';
  const open = _vu.open['__apps'];
  const out = apps.filter(a => a.status === 'outdated').length;
  const order = { outdated: 0, unknown: 1, current: 2 };
  return `<div class="pol-card" style="margin-top:10px;"><div style="display:flex;gap:8px;align-items:center;">
      <span style="flex:1;">${t('vu.apps', {n: apps.length, out})}</span>
      <button class="um-action-btn" onclick="_vu.open.__apps = !_vu.open.__apps; vuRenderVm()">${open ? '▴' : '▾'}</button></div>
    <div class="um-hint">${t('vu.apps_hint')}</div>
    ${open ? `<table class="um-table" style="margin-top:8px;"><thead><tr><th>${t('vu.col_app')}</th><th>${t('vu.col_installed')}</th><th>${t('vu.col_latest')}</th><th>${t('vu.col_state')}</th></tr></thead><tbody>
      ${apps.slice().sort((a, b) => (order[a.status] - order[b.status]) || String(a.name).localeCompare(String(b.name))).map(a => `<tr>
        <td>${_vuEsc(a.name)}${a.profile ? ` <span style="font-size:12px;color:var(--text-muted);">(${_vuEsc(a.profile)})</span>` : ''}<div style="font-size:12px;color:var(--text-muted);">${_vuEsc(a.publisher || '')}</div></td>
        <td style="font-size:12px;">${_vuEsc(a.version || '')}</td>
        <td style="font-size:12px;">${_vuEsc(a.latest || '')}${a.winget_id ? ` <span style="color:var(--text-muted);">${_vuEsc(a.winget_id)}</span>` : ''}</td>
        <td>${a.status === 'outdated' ? `<span class="ex-badge warn">${t('vu.app_outdated')}</span>` : a.status === 'current' ? `<span class="ex-badge ok">${t('vu.app_current')}</span>` : `<span class="ex-badge off">${t('vu.app_unknown')}</span>`}</td></tr>`).join('')}
    </tbody></table>` : ''}</div>`;
}

function _vuMayScan(cid, vm) { return _exCan('vuln.manage', {cluster_id: cid, vm_uuid: vm}); }

async function vuScanNow() {
  const vm = _vu.vm;
  if (!vm || _vu.scanning) return;
  const t0 = Date.now();
  try { await _exCall('POST', '/api/backup/vulnscan/scan', {cluster_id: vm.cluster_id, vm_uuid: vm.vm_uuid}); }
  catch (e) { showToast(e.message, 'err'); return; }
  showToast(t('vu.scan_started'), 'ok');
  _vu.scanning = vm.vm_uuid;
  vuRenderVm();
  // the read takes seconds to minutes, then the matching runs: reload the page when both are done (or after 10 minutes)
  let read = null;
  while (Date.now() - t0 < 600000) {
    await new Promise(r => setTimeout(r, 5000));
    if (!_vu.vm || _vu.vm.vm_uuid !== vm.vm_uuid) break;             // the user went elsewhere
    let d;
    try { d = await _exCall('GET', `/api/backup/vulnscan/vm?vm=${encodeURIComponent(vm.vm_uuid)}&cluster=${encodeURIComponent(vm.cluster_id)}`); }
    catch (e) { continue; }
    const s = (d.scans || [])[0];
    if (!read && s && s.status !== 'running' && new Date(s.started_at).getTime() >= t0 - 60000) read = s;
    // done when the VM's results stand on what this read found: matched anew, or the same inventory as before
    // (the matcher only runs again for a changed one)
    const current = read && d.status && read.inventory_id && d.status.inventory_id === read.inventory_id;
    if (read && (current || !['ok', 'partial', 'unchanged'].includes(read.status) || Date.now() - t0 > 300000)) break;
  }
  if (_vu.scanning === vm.vm_uuid) _vu.scanning = null;
  if (_vu.vm && _vu.vm.vm_uuid === vm.vm_uuid) vuOpenVm(vm.cluster_id, vm.vm_uuid, vm.vm_name);
}

// open a VM's page and scan it at once (the not-scanned list, the VM picker)
async function vuScanVm(cid, vm, name) {
  await vuOpenVm(cid, vm, name);
  vuScanNow();
}

// Infraviewer's VM list: straight to the VM's page here
function vuOpenFromVm(vm, name) {
  _vu.vm = { cluster_id: currentCluster, vm_uuid: vm, vm_name: name };
  _vu.filter = '';
  switchTab('vuln');
}

// any VM of the cluster, also one never scanned (a folder with scanning off, a VM no backup covers)
async function vuPickVm() {
  const cid = currentCluster;
  let vms = [];
  try { vms = ((await apiFetch('/api/vm-index')) || {}).vms || []; } catch (e) { showToast(e.message, 'err'); return; }
  // proxies are not scanned
  vms = vms.filter(v => !(v.tags || []).includes('hcm-proxy') && canVm('vuln.manage', cid, v.uuid, v.tags || [])).sort((a, b) => String(a.name).localeCompare(String(b.name)));
  const list = q => vms.filter(v => !q || String(v.name).toLowerCase().includes(q.toLowerCase()))
    .map(v => `<option value="${_vuEsc(v.uuid)}">${_vuEsc(v.name)}</option>`).join('');
  const pick = () => { const sel = document.getElementById('vuPickSel'); const o = sel && sel.selectedOptions[0]; return o ? [o.value, o.textContent] : null; };
  hcmModal({
    title: _vuEsc(t('vu.scan_vm_title')), width: 'min(520px, 96vw)',
    body: `<div class="um-hint">${t('vu.scan_vm_hint')}</div>
      <input class="um-input" id="vuPickQ" placeholder="${_vuEsc(t('vu.pick_filter'))}" style="margin:8px 0;"
             oninput="const sel = document.getElementById('vuPickSel'); sel.innerHTML = this._list(this.value); sel.selectedIndex = sel.options.length ? 0 : -1"
             onkeydown="if (event.key === 'Enter') { event.preventDefault(); document.getElementById('vuPickSel')._open(); }">
      <select class="um-input" id="vuPickSel" size="12" style="width:100%;" ondblclick="this._open()">${list('')}</select>`,
    buttons: [
      { label: t('console.cancel'), onClick: h => h.close() },
      { label: t('vu.open'), onClick: h => { const p = pick(); if (!p) return h.setMsg(t('vu.pick_one')); h.close(); vuOpenVm(cid, p[0], p[1]); } },
      { label: t('vu.scan_now'), kind: 'primary', onClick: h => { const p = pick(); if (!p) return h.setMsg(t('vu.pick_one')); h.close(); vuScanVm(cid, p[0], p[1]); } },
    ],
  });
  const q = document.getElementById('vuPickQ');
  if (q) { q._list = list; q.focus(); }
  const sel = document.getElementById('vuPickSel');
  if (sel) sel._open = () => { const p = pick(); if (!p) return; for (const h of _hcmModals.slice()) h.close(null); vuOpenVm(cid, p[0], p[1]); };
}

// ─────────────────────────────────────────────────────────── finding ──
function vuFinding(cve, product) {
  const vm = _vu.vm, d = _vu.vmData || {};
  const f = (d.findings || []).find(x => x.cve === cve && x.product === product);
  if (!f) return;
  const notes = (d.notes || []).filter(n => n.cve === cve && n.product === product);
  const mute = _vuDecisionFor(f, 'mute'), ack = _vuDecisionFor(f, 'ack');
  const tags = typeof _vmTags === 'function' && _vmIndexFor === vm.cluster_id ? _vmTags(vm.vm_uuid) : [];
  const may = p => canVm(p, vm.cluster_id, vm.vm_uuid, tags);
  const dec = (x, kind) => x ? `<div class="pol-card" style="margin:6px 0;">
      ${kind === 'mute' ? t('vu.muted_line', {who: _vuEsc(x.created_by), reason: _vuEsc(t('vu.reason_' + x.reason)), until: _vuDate(x.expires_at),
                                               scope: _vuEsc(_vuScopeText(x))}) + _vuVerifyText(x)
                        : t('vu.acked_line', {who: _vuEsc(x.created_by), when: _vuDate(x.created_at)}) + (x.due_date ? ' ' + t('vu.due', {date: _vuEsc(x.due_date)}) + (x.due_date < new Date().toISOString().slice(0, 10) ? ' ' + t('vu.overdue') : '') : '')}
      ${may(kind === 'mute' ? 'vuln.mute' : 'vuln.ack') ? ` <button class="um-action-btn" onclick="vuEndDecision(${x.id})">${t(kind === 'mute' ? 'vu.unmute' : 'vu.unack')}</button>` : ''}</div>` : '';
  const m = hcmModal({
    title: `${_vuEsc(f.cve)} · ${_vuEsc(f.product)}`, width: 'min(720px, 96vw)',
    body: `<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">${_vuSevBadge(f.severity)}
        ${f.kev ? `<span class="ex-badge err">${t('vu.kev')}</span>` : ''}${f.exploited ? `<span class="ex-badge err">${t('vu.exploited')}</span>` : ''}
        ${f.epss != null ? `<span class="ex-badge off" title="${_vuEsc(t('vu.epss_hint'))}">EPSS ${(f.epss * 100).toFixed(2)}%</span>` : ''}
        ${_vuCveLink(f)}</div>
      ${f.title ? `<div style="margin-top:8px;">${_vuEsc(f.title)}</div>` : ''}
      <div style="margin-top:8px;font-size:13px;">${t('vu.installed_fixed', {inst: _vuEsc(f.installed || '?'), fixed: _vuEsc(f.fixed_in || '?')})}${f.kb ? ' · ' + _vuEsc(f.kb) : ''}</div>
      <div style="font-size:12px;color:var(--text-muted);">${t('vu.seen', {first: _vuDate(f.first_seen), last: _vuDate(f.last_seen)})}</div>
      ${dec(mute, 'mute')}${dec(ack, 'ack')}
      <h4 style="margin:14px 0 6px;">${t('vu.notes')}</h4>
      <div class="um-hint">${t('vu.notes_hint')}</div>
      ${notes.length ? notes.map(n => `<div class="pol-card" style="margin:6px 0;"><div style="font-size:12px;color:var(--text-muted);">${_vuEsc(n.author)} · ${_vuDate(n.updated_at || n.created_at)}
          ${n.mine ? ` <button class="um-action-btn" onclick="vuEditNote(${n.id})">${t('vu.edit')}</button><button class="um-action-btn danger" onclick="vuDeleteNote(${n.id})">${t('vu.delete')}</button>` : ''}</div>
          <div style="white-space:pre-wrap;">${_vuEsc(n.text)}</div></div>`).join('') : `<div style="font-size:13px;color:var(--text-muted);">${t('vu.no_notes')}</div>`}
      ${may('vuln.note') ? `<textarea class="um-input" id="vuNoteText" rows="3" maxlength="4000" style="width:100%;margin-top:6px;" placeholder="${_vuEsc(t('vu.note_ph'))}"></textarea>` : ''}`,
    buttons: [
      ...(may('vuln.note') ? [{ label: t('vu.add_note'), onClick: async h => {
        const text = document.getElementById('vuNoteText').value.trim();
        if (!text) return;
        try { await _exCall('POST', '/api/backup/vulnscan/notes', {cluster_id: vm.cluster_id, vm_uuid: vm.vm_uuid, cve, product, text});
              h.close(); await vuOpenVm(vm.cluster_id, vm.vm_uuid, vm.vm_name); vuFinding(cve, product); }
        catch (e) { h.setMsg(e.message); }
      } }] : []),
      ...(may('vuln.ack') && !ack ? [{ label: t('vu.ack'), onClick: h => { h.close(); vuAck(f); } }] : []),
      ...(may('vuln.mute') ? [{ label: mute ? t('vu.mute_again') : t('vu.mute'), kind: 'primary', onClick: h => { h.close(); vuMute(f); } }] : []),
      { label: t('acc.close'), onClick: h => h.close() },
    ],
  });
  return m;
}

async function _vuReloadVm(cve, product) {
  const vm = _vu.vm;
  await vuOpenVm(vm.cluster_id, vm.vm_uuid, vm.vm_name);
  if (cve) vuFinding(cve, product);
}

function vuAck(f) {
  const vm = _vu.vm;
  hcmModal({
    title: _vuEsc(t('vu.ack_title', {cve: f.cve})), width: 'min(480px, 96vw)',
    body: `<div class="hcm-text">${t('vu.ack_hint')}</div>
      <label class="hcm-field"><span>${t('vu.due_date')}</span><input class="um-input" type="date" id="vuAckDue"></label>`,
    buttons: [
      { label: t('console.cancel'), onClick: h => h.close() },
      { label: t('vu.ack'), kind: 'primary', onClick: async h => {
        try { await _exCall('POST', '/api/backup/vulnscan/decisions', {kind: 'ack', cluster_id: vm.cluster_id, vm_uuid: vm.vm_uuid, cve: f.cve,
                                                                         product: f.product, due_date: document.getElementById('vuAckDue').value || null});
              h.close(); _vuReloadVm(f.cve, f.product); }
        catch (e) { h.setMsg(e.message); }
      } },
    ],
  });
}

const _VU_CHECKS = ['service_disabled', 'firewall_rule', 'absent', 'registry_value', 'config_line'];
// the fields of one check, per kind (registry values and configuration lines are answered by the proxy, 0.8.0+)
function _vuCheckFields(kind) {
  const inp = (f, ph, max, w) => `<input class="um-input" data-f="${f}" maxlength="${max}" style="${w || 'flex:1'};min-width:0;" placeholder="${_vuEsc(ph)}">`;
  const op = (opts) => `<select class="um-input" data-f="op" style="max-width:150px;" onchange="_vuCheckOp(this)">${opts.map(o => `<option value="${o}">${_vuEsc(t('vu.check_op_' + o))}</option>`).join('')}</select>`;
  if (kind === 'registry_value') return `<div style="display:flex;gap:6px;flex-wrap:wrap;width:100%;">
      ${inp('key', 'HKLM\\SYSTEM\\CurrentControlSet\\Services\\Spooler', 400, 'flex:1 1 100%')}
      ${inp('value', t('vu.check_reg_value'), 255)}${op(['equals', 'absent'])}${inp('expect', t('vu.check_reg_expect'), 200, 'width:110px')}</div>`;
  if (kind === 'config_line') return `<div style="display:flex;gap:6px;flex-wrap:wrap;width:100%;">
      ${inp('path', '/etc/ssh/sshd_config', 300, 'flex:1 1 100%')}
      ${inp('text', t('vu.check_cfg_text'), 300)}${op(['present', 'missing'])}</div>`;
  return inp('name', t('vu.check_name'), 200);
}
function _vuCheckRow() {
  return `<div class="vu-check" style="display:flex;gap:6px;margin-top:6px;align-items:flex-start;">
    <select class="um-input" data-f="kind" style="max-width:230px;" onchange="_vuCheckKind(this)">${_VU_CHECKS.map(k => `<option value="${k}">${_vuEsc(t('vu.check_' + k))}</option>`).join('')}</select>
    <div class="vu-check-f" style="display:flex;flex:1;min-width:0;">${_vuCheckFields(_VU_CHECKS[0])}</div></div>`;
}
function _vuCheckKind(sel) { sel.parentElement.querySelector('.vu-check-f').innerHTML = _vuCheckFields(sel.value); }
function _vuCheckOp(sel) {
  const exp = sel.parentElement.querySelector('[data-f="expect"]');
  if (exp) exp.style.display = sel.value === 'absent' ? 'none' : '';
}
// one row as the API takes it; null when left empty
function _vuCheckOf(row) {
  const v = f => ((row.querySelector(`[data-f="${f}"]`) || {}).value || '').trim();
  const kind = v('kind');
  if (kind === 'registry_value') return v('key') ? {kind, key: v('key'), value: v('value'), op: v('op'), expect: v('op') === 'equals' ? v('expect') : ''} : null;
  if (kind === 'config_line') return v('path') ? {kind, path: v('path'), text: v('text'), op: v('op') === 'missing' ? 'absent' : 'present'} : null;
  return v('name') ? {kind, name: v('name')} : null;
}
function _vuMuteForm() {
  const reason = document.getElementById('vuMuteReason').value, scope = document.getElementById('vuMuteScope').value;
  document.getElementById('vuChecks').style.display = reason === 'mitigated' && scope === 'vm' ? '' : 'none';
}
function vuAddCheck() {
  const box = document.getElementById('vuCheckRows');
  if (box.children.length < 5) box.insertAdjacentHTML('beforeend', _vuCheckRow());
}

function vuMute(f) {
  const vm = _vu.vm;
  const wide = can('vuln.mute', vm.cluster_id);
  const tags = (((_vu.vmData || {}).status || {}).tags || [])
    .filter(tg => wide || (typeof canVm === 'function' && canVm('vuln.mute', vm.cluster_id, '\0', [tg])));
  hcmModal({
    title: _vuEsc(t('vu.mute_title', {cve: f.cve, product: f.product})), width: 'min(600px, 96vw)',
    body: `<div class="hcm-text">${t('vu.mute_hint')}</div>
      <label class="hcm-field"><span>${t('vu.reason')}</span><select class="um-input" id="vuMuteReason" onchange="_vuMuteForm()">
        ${_VU_REASONS.map(r => `<option value="${r}">${_vuEsc(t('vu.reason_' + r))}</option>`).join('')}</select></label>
      <label class="hcm-field"><span>${t('vu.mute_days')}</span><input class="um-input" type="number" id="vuMuteDays" min="1" max="365" value="90"></label>
      <label class="hcm-field"><span>${t('vu.scope')}</span><select class="um-input" id="vuMuteScope" onchange="_vuMuteForm()">
        <option value="vm">${_vuEsc(t('vu.scope_vm'))}</option>
        ${tags.map(tg => `<option value="tag:${_vuEsc(tg)}">${_vuEsc(t('vu.scope_tag', {tag: tg}))}</option>`).join('')}
        ${wide ? `<option value="cluster">${_vuEsc(t('vu.scope_cluster'))}</option><option value="folder">${_vuEsc(t('vu.scope_folder'))}</option>` : ''}
      </select></label>
      <div id="vuChecks" style="display:none;margin:8px 0;">
        <div style="font-weight:600;font-size:13px;">${t('vu.checks')}</div>
        <div class="um-hint">${t('vu.checks_hint')}</div>
        <div id="vuCheckRows">${_vuCheckRow()}</div>
        <button class="um-action-btn" style="margin-top:6px;" onclick="vuAddCheck()">${t('vu.check_add')}</button>
      </div>
      <div class="um-hint">${t('vu.mute_auto')}</div>`,
    buttons: [
      { label: t('console.cancel'), onClick: h => h.close() },
      { label: t('vu.mute'), kind: 'primary', onClick: async h => {
        const reason = document.getElementById('vuMuteReason').value;
        let scope = document.getElementById('vuMuteScope').value, tag;
        if (scope.startsWith('tag:')) { tag = scope.slice(4); scope = 'tag'; }
        const body = {kind: 'mute', cluster_id: vm.cluster_id, vm_uuid: vm.vm_uuid, cve: f.cve, product: f.product, reason, scope,
                      tag, expires_days: Number(document.getElementById('vuMuteDays').value)};
        if (reason === 'mitigated' && scope === 'vm') {
          const checks = [...document.querySelectorAll('#vuCheckRows .vu-check')]
            .map(_vuCheckOf).filter(Boolean);
          if (checks.length) body.checks = checks;
        }
        try { await _exCall('POST', '/api/backup/vulnscan/decisions', body); h.close(); _vuReloadVm(f.cve, f.product); }
        catch (e) { h.setMsg(e.message); }
      } },
    ],
  });
}

function _vuScopeText(x) { return x.scope === 'tag' ? t('vu.scope_tag', {tag: x.tag || ''}) : t('vu.scope_' + x.scope); }

function _vuVerifyText(x) {
  if (!x || !x.checks) return '';
  const when = x.verified_at ? _vuDate(x.verified_at) : '';
  const state = x.verify_state === 'holds' ? 'holds' : x.verify_state === 'unknown' ? 'unknown' : when ? 'pending' : 'none';
  const cls = state === 'holds' ? 'ok' : state === 'unknown' ? 'warn' : 'off';
  return `<div style="margin-top:6px;font-size:12px;"><span class="ex-badge ${cls}">${_vuEsc(t('vu.verify_' + state, {when}))}</span>
    ${(x.verify_detail || []).length ? `<ul style="margin:4px 0 0 18px;padding:0;">${x.verify_detail.map(d => `<li>${_vuEsc(d)}</li>`).join('')}</ul>` : ''}</div>`;
}

async function vuEndDecision(id) {
  try { await _exCall('POST', `/api/backup/vulnscan/decisions/${id}/end?cluster=${encodeURIComponent(_vu.vm.cluster_id)}`, {}); }
  catch (e) { showToast(e.message, 'err'); return; }
  for (const h of _hcmModals.slice()) h.close(null);
  _vuReloadVm();
}

async function vuEditNote(id) {
  const n = ((_vu.vmData || {}).notes || []).find(x => x.id === id);
  if (!n) return;
  const text = await hcmPrompt(t('vu.edit_note'), { value: n.text });
  if (text === null || !text.trim()) return;
  try { await _exCall('PUT', `/api/backup/vulnscan/notes/${id}?cluster=${encodeURIComponent(_vu.vm.cluster_id)}`, {text: text.trim()}); }
  catch (e) { showToast(e.message, 'err'); return; }
  for (const h of _hcmModals.slice()) h.close(null);
  _vuReloadVm(n.cve, n.product);
}

async function vuDeleteNote(id) {
  const n = ((_vu.vmData || {}).notes || []).find(x => x.id === id);
  if (!n || !await hcmConfirm(t('vu.delete_note_q'), {danger: true})) return;
  try { await _exCall('DELETE', `/api/backup/vulnscan/notes/${id}?cluster=${encodeURIComponent(_vu.vm.cluster_id)}`); }
  catch (e) { showToast(e.message, 'err'); return; }
  for (const h of _hcmModals.slice()) h.close(null);
  _vuReloadVm(n.cve, n.product);
}
