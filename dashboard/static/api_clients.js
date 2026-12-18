/* HyperCore Manager — Settings → Access → API clients (plans/PLAN-public-api.md 4.2).
 *
 * The public API's on/off switch (root), the list of API clients in the reader's reach, a new client (its token
 * is shown once), and per client: details, usage, a new token, revoke, delete, approve heavy use. Uses the
 * dialog and tree helpers of access.js (hcmModal, _esc, _ac, _acNodePath, _acRoleName, canNode, _acCall).
 */
'use strict';

let _api = { data: null };

function _apiDate(iso) { return iso ? new Date(iso).toLocaleString() : '—'; }
function _apiDay(iso) { return iso ? new Date(iso).toLocaleDateString() : '—'; }

function _apiStateBadge(c) {
  const cls = c.state === 'active' ? 'um-badge-admin' : 'um-badge-user';
  let out = `<span class="um-badge ${cls}">${_esc(t('api.state_' + c.state))}</span>`;
  if (!c.contact_confirmed) out += ` <span class="um-badge um-badge-user" title="${_esc(t('api.unconfirmed_hint'))}">${_esc(t('api.unconfirmed'))}</span>`;
  if (c.rate_flagged) out += ` <span class="um-badge um-badge-user" title="${_esc(t('api.flagged_hint'))}">${_esc(t('api.flagged'))}</span>`;
  return out;
}

async function acRenderApi() {
  const body = document.getElementById('acBody');
  if (!body) return;
  body.innerHTML = `<div class="loading"><div class="spinner"></div></div>`;
  try { _api.data = await _acCall('GET', '/api/api-clients'); }
  catch (e) { body.innerHTML = `<div class="empty-state">${_esc(e.message)}</div>`; return; }
  const d = _api.data;
  const sw = d.can_switch
    ? `<label class="hcm-toggle" style="display:flex;gap:8px;align-items:center"><input type="checkbox" id="apiSwitch" ${d.enabled ? 'checked' : ''} onchange="acApiSwitch(this.checked)">
         <span>${_esc(t('api.switch'))}</span></label>`
    : `<span class="um-hint">${_esc(d.enabled ? t('api.is_on') : t('api.is_off'))}</span>`;
  body.innerHTML = `
    <div class="um-toolbar" style="flex-wrap:wrap;gap:10px">
      <span class="um-hint" style="flex:1;min-width:260px">${_esc(t('api.intro'))}</span>
      ${sw}
      <a class="um-action-btn" href="/api-docs" target="_blank" rel="noopener">${_esc(t('api.docs'))}</a>
      <button class="um-primary-btn" onclick="acApiNew()">+ ${_esc(t('api.new'))}</button>
    </div>
    ${!d.enabled ? `<div class="hcm-banner">${_esc(t('api.off_banner'))}</div>` : ''}
    ${d.clients.length ? `<table class="um-table"><thead><tr>
        <th>${_esc(t('acc.col_name'))}</th><th>${_esc(t('api.col_place'))}</th><th>${_esc(t('api.col_role'))}</th>
        <th>${_esc(t('api.col_state'))}</th><th>${_esc(t('api.col_expires'))}</th><th>${_esc(t('api.col_last_used'))}</th><th></th></tr></thead><tbody>
      ${d.clients.map(c => `<tr>
        <td class="um-username">${_esc(c.name)}${c.description ? `<div class="um-hint">${_esc(c.description)}</div>` : ''}
            <div class="um-hint" style="font-family:var(--font-mono,monospace)">${_esc(c.token_hint)}</div></td>
        <td class="um-hint">${_esc(c.place)}</td>
        <td>${_esc(c.builtin_key ? t('acc.role_' + c.builtin_key) : c.role_name)}</td>
        <td>${_apiStateBadge(c)}</td>
        <td class="um-hint">${_esc(_apiDay(c.expires_at))}</td>
        <td class="um-hint">${c.last_used_at ? `${_esc(_apiDate(c.last_used_at))}<div>${_esc(c.last_used_ip || '')}</div>` : _esc(t('api.never'))}</td>
        <td><button class="um-action-btn" onclick="acApiOpen('${c.client_id}')">${_esc(t('acc.view'))}</button></td></tr>`).join('')}
      </tbody></table>`
      : `<div class="um-hint" style="padding:10px 0">${_esc(t('api.none'))}</div>`}
    <div id="pushSection"></div>`;
  acRenderPush();
}

// ── push targets (P4): webhooks and syslog servers that get the event stream ─────────────────────────────
const _PUSH_GROUPS = ['cluster.*', 'backup.*', 'vuln.*', 'replication.*', 'capacity.*', 'access.*'];

function _pushState(p) {
  const cls = p.state === 'ok' ? 'um-badge-admin' : 'um-badge-user';
  return `<span class="um-badge ${cls}">${_esc(t('push.state_' + p.state))}</span>`;
}

function _pushWhere(p) {
  return p.kind === 'webhook' ? p.url : `${p.host}:${p.port} · ${p.tls ? 'TLS' : 'TCP'} · ${p.format.toUpperCase()}`;
}

async function acRenderPush() {
  const el = document.getElementById('pushSection');
  if (!el) return;
  let d;
  try { d = await _acCall('GET', '/api/push-targets'); } catch (e) { el.innerHTML = `<div class="um-error">${_esc(e.message)}</div>`; return; }
  el.innerHTML = `
    <div class="um-section-title" style="margin-top:24px">${_esc(t('push.title'))}</div>
    <div class="um-toolbar" style="flex-wrap:wrap;gap:10px">
      <span class="um-hint" style="flex:1;min-width:260px">${_esc(t('push.intro'))}</span>
      <button class="um-primary-btn" onclick="acPushNew()">+ ${_esc(t('push.new'))}</button>
    </div>
    ${d.targets.length ? `<table class="um-table"><thead><tr>
        <th>${_esc(t('acc.col_name'))}</th><th>${_esc(t('push.col_kind'))}</th><th>${_esc(t('api.col_place'))}</th>
        <th>${_esc(t('api.col_state'))}</th><th>${_esc(t('push.col_last_ok'))}</th><th></th></tr></thead><tbody>
      ${d.targets.map(p => `<tr>
        <td class="um-username">${_esc(p.name)}<div class="um-hint" style="word-break:break-all">${_esc(_pushWhere(p))}</div></td>
        <td>${_esc(t('push.kind_' + p.kind))}</td>
        <td class="um-hint">${_esc(p.place)}</td>
        <td>${_pushState(p)}${p.last_error && p.state === 'retrying' ? `<div class="um-hint">${_esc(p.last_error)}</div>` : ''}</td>
        <td class="um-hint">${_esc(p.last_ok_at ? _apiDate(p.last_ok_at) : t('api.never'))}</td>
        <td><button class="um-action-btn" onclick="acPushOpen('${p.target_id}')">${_esc(t('acc.view'))}</button></td></tr>`).join('')}
      </tbody></table>`
      : `<div class="um-hint" style="padding:10px 0">${_esc(t('push.none'))}</div>`}`;
}

/** The form fields of a target (new or existing). */
function _pushForm(p, isNew) {
  const groups = new Set(p.types || []);
  const kind = p.kind || 'webhook';
  return `<div class="hcm-form">
    <label class="hcm-field"><span>${_esc(t('acc.col_name'))}</span><input class="um-input" id="ptName" maxlength="80" value="${_esc(p.name || '')}" placeholder="${_esc(t('push.name_ph'))}"></label>
    ${isNew ? `<label class="hcm-field"><span>${_esc(t('push.col_kind'))}</span><select class="um-select" id="ptKind">
        <option value="webhook" ${kind === 'webhook' ? 'selected' : ''}>${_esc(t('push.kind_webhook'))}</option>
        <option value="syslog" ${kind === 'syslog' ? 'selected' : ''}>${_esc(t('push.kind_syslog'))}</option></select></label>
      <label class="hcm-field"><span>${_esc(t('api.col_place'))}</span><select class="um-select" id="ptPlace">
        ${_apiPlaces().map((x, i) => `<option value="${i}">${_esc(x.label)}</option>`).join('')}</select></label>
      <div class="um-hint">${_esc(t('push.place_hint'))}</div>` : ''}
    <div id="ptWebhook" ${kind === 'webhook' ? '' : 'hidden'}>
      <label class="hcm-field"><span>${_esc(t('push.url'))}</span><input class="um-input" id="ptUrl" value="${_esc(p.url || '')}" placeholder="https://itsm.example.com/hcm"></label>
      <div class="um-hint">${_esc(t('push.url_hint'))}</div>
    </div>
    <div id="ptSyslog" ${kind === 'syslog' ? '' : 'hidden'}>
      <div style="display:flex;gap:10px;flex-wrap:wrap">
        <label class="hcm-field" style="flex:1;min-width:200px"><span>${_esc(t('push.host'))}</span><input class="um-input" id="ptHost" value="${_esc(p.host || '')}" placeholder="siem.example.com"></label>
        <label class="hcm-field" style="width:110px"><span>${_esc(t('push.port'))}</span><input class="um-input" id="ptPort" type="number" min="1" max="65535" value="${p.port || 6514}"></label>
      </div>
      <label style="display:flex;gap:8px;align-items:center"><input type="checkbox" id="ptTls" ${p.tls === false ? '' : 'checked'}> <span>${_esc(t('push.tls'))}</span></label>
      <label class="hcm-field"><span>${_esc(t('push.format'))}</span><select class="um-select" id="ptFormat">
        <option value="json" ${p.format !== 'cef' ? 'selected' : ''}>${_esc(t('push.format_json'))}</option>
        <option value="cef" ${p.format === 'cef' ? 'selected' : ''}>${_esc(t('push.format_cef'))}</option></select></label>
    </div>
    <label style="display:flex;gap:8px;align-items:center"><input type="checkbox" id="ptVerify" ${p.tls_verify === false ? '' : 'checked'}> <span>${_esc(t('push.tls_verify'))}</span></label>
    <div class="um-section-title">${_esc(t('push.events'))}</div>
    <div style="display:flex;gap:14px;flex-wrap:wrap">
      ${_PUSH_GROUPS.map(g => `<label style="display:flex;gap:6px;align-items:center"><input type="checkbox" class="ptGroup" value="${g}" ${groups.has(g) ? 'checked' : ''}>
        <span>${_esc(t('push.group_' + g.split('.')[0]))}</span></label>`).join('')}
    </div>
    <div class="um-hint">${_esc(t('push.events_hint'))}</div>
    <label class="hcm-field"><span>${_esc(t('push.min_severity'))}</span><select class="um-select" id="ptSev">
      ${['info', 'notice', 'warning', 'critical'].map(s => `<option value="${s}" ${(p.min_severity || 'info') === s ? 'selected' : ''}>${_esc(t('push.sev_' + s))}</option>`).join('')}</select></label>
    <label class="hcm-field"><span>${_esc(t('api.vuln_events'))}</span><select class="um-select" id="ptVuln">
      <option value="critical" ${p.vuln_events_from !== 'high' ? 'selected' : ''}>${_esc(t('api.vuln_critical'))}</option>
      <option value="high" ${p.vuln_events_from === 'high' ? 'selected' : ''}>${_esc(t('api.vuln_high'))}</option></select></label>
  </div>`;
}

function _pushValues() {
  const v = id => document.getElementById(id);
  const out = {
    name: v('ptName').value, url: v('ptUrl').value, host: v('ptHost').value, port: v('ptPort').value,
    tls: v('ptTls').checked, tls_verify: v('ptVerify').checked, format: v('ptFormat').value,
    types: [...document.querySelectorAll('.ptGroup:checked')].map(x => x.value),
    min_severity: v('ptSev').value, vuln_events_from: v('ptVuln').value,
  };
  return out;
}

function _pushKindToggle() {
  const k = document.getElementById('ptKind');
  if (k) k.onchange = () => {
    document.getElementById('ptWebhook').hidden = k.value !== 'webhook';
    document.getElementById('ptSyslog').hidden = k.value !== 'syslog';
  };
  const tls = document.getElementById('ptTls');
  tls.onchange = () => {
    const port = document.getElementById('ptPort');
    if (port.value === '6514' || port.value === '514') port.value = tls.checked ? '6514' : '514';
  };
}

function acPushNew() {
  const places = _apiPlaces();
  hcmModal({
    title: _esc(t('push.new')), width: 'min(720px, 96vw)', body: _pushForm({}, true),
    buttons: [
      { label: t('console.cancel'), onClick: h => h.close() },
      { label: t('acc.create'), kind: 'primary', onClick: async h => {
        const p = places[+document.getElementById('ptPlace').value];
        if (!p) { h.setMsg(t('api.no_place')); return; }
        const b = Object.assign(_pushValues(), { kind: document.getElementById('ptKind').value,
          scope: { kind: p.kind, node_id: p.node_id, cluster_id: p.cluster_id } });
        try {
          const r = await _acCall('POST', '/api/push-targets', b);
          h.close();
          if (r.secret) _pushShowSecret(r.target, r.secret);
          acRenderPush();
        } catch (e) { h.setMsg(e.message); }
      } },
    ],
  });
  _pushKindToggle();
}

/** A webhook's signing secret, once (it is kept encrypted and never shown again). */
function _pushShowSecret(p, secret) {
  hcmModal({
    title: _esc(t('push.secret_title', { name: p.name })), width: 'min(720px, 96vw)', closable: false,
    body: `<div class="hcm-form">
      <div class="um-error">${_esc(t('push.secret_once'))}</div>
      <div style="display:flex;gap:8px;align-items:center">
        <input class="um-input" id="ptSecret" readonly value="${_esc(secret)}" style="flex:1;font-family:var(--font-mono,monospace)">
        <button class="um-action-btn" id="ptCopy">${_esc(t('api.copy'))}</button></div>
      <div class="um-hint">${_esc(t('push.secret_use'))}</div>
    </div>`,
    buttons: [{ label: t('api.token_done'), kind: 'primary', onClick: h => h.close() }],
  });
  document.getElementById('ptCopy').onclick = async () => {
    const el = document.getElementById('ptSecret');
    el.select();
    try { await navigator.clipboard.writeText(el.value); } catch (_) { document.execCommand('copy'); }
    document.getElementById('ptCopy').textContent = t('api.copied');
  };
}

async function acPushOpen(id) {
  let all, log;
  try {
    all = await _acCall('GET', '/api/push-targets');
    log = await _acCall('GET', `/api/push-targets/${id}/deliveries`);
  } catch (e) { hcmAlert(e.message); return; }
  const p = all.targets.find(x => x.target_id === id);
  if (!p) return;
  const rows = (log.deliveries || []).slice(0, 50).map(x => `<tr><td class="um-hint">${_esc(_apiDate(x.at))}</td>
    <td>${_esc(t('push.outcome_' + x.outcome))}</td><td class="um-hint">${x.event_id ? 'evt_' + Number(x.event_id).toString(16).padStart(16, '0') : '—'}</td>
    <td>${x.attempt}</td><td>${x.status ?? ''}</td><td class="um-hint">${_esc(x.error || '')}</td></tr>`).join('');
  const retry = p.state === 'retrying'
    ? `<div class="um-error">${_esc(t('push.retrying', { count: p.retry_count, since: _apiDate(p.retry_since), next: _apiDate(p.retry_at) }))}</div>` : '';
  const m = hcmModal({
    title: _esc(p.name), width: 'min(900px, 96vw)',
    body: `<div>${_pushState(p)} <span class="um-hint">${_esc(t('push.kind_' + p.kind))} · ${_esc(p.place)}</span></div>
      ${retry}${_pushForm(p, false)}
      <label style="display:flex;gap:8px;align-items:center;margin-top:8px"><input type="checkbox" id="ptEnabled" ${p.enabled ? 'checked' : ''}> <span>${_esc(t('push.enabled'))}</span></label>
      <div class="um-section-title">${_esc(t('push.log'))}</div>
      ${rows ? `<div style="max-height:260px;overflow:auto"><table class="um-table"><thead><tr><th>${_esc(t('push.col_at'))}</th><th>${_esc(t('push.col_outcome'))}</th>
        <th>${_esc(t('push.col_event'))}</th><th>${_esc(t('push.col_attempt'))}</th><th>HTTP</th><th>${_esc(t('push.col_error'))}</th></tr></thead><tbody>${rows}</tbody></table></div>`
        : `<div class="um-hint">${_esc(t('push.no_log'))}</div>`}`,
    buttons: [
      { label: t('api.delete'), kind: 'danger', onClick: async h => {
        if (!await hcmConfirm(t('push.delete_confirm', { name: p.name }), { danger: true, typeToConfirm: p.name })) return;
        try { await _acCall('DELETE', `/api/push-targets/${id}`); h.close(); acRenderPush(); } catch (e) { h.setMsg(e.message); }
      } },
      ...(p.kind === 'webhook' ? [{ label: t('push.new_secret'), onClick: async h => {
        if (!await hcmConfirm(t('push.new_secret_confirm', { name: p.name }), { danger: true })) return;
        try { const r = await _acCall('POST', `/api/push-targets/${id}/secret`); h.close(); _pushShowSecret(p, r.secret); }
        catch (e) { h.setMsg(e.message); }
      } }] : []),
      ...(p.state === 'retrying' ? [{ label: t('push.skip'), onClick: async h => {
        if (!await hcmConfirm(t('push.skip_confirm'), { danger: true })) return;
        try { await _acCall('POST', `/api/push-targets/${id}/skip`); h.close(); acPushOpen(id); acRenderPush(); }
        catch (e) { h.setMsg(e.message); }
      } }] : []),
      { label: t('push.test'), onClick: async h => {
        h.setMsg(t('push.testing'));
        try {
          const r = await _acCall('POST', `/api/push-targets/${id}/test`);
          h.setMsg(r.ok ? t('push.test_ok') : t('push.test_failed', { error: r.error || '' }), r.ok ? 'ok' : 'err');
        } catch (e) { h.setMsg(e.message); }
      } },
      { label: t('acc.save'), kind: 'primary', onClick: async h => {
        const b = Object.assign(_pushValues(), { enabled: document.getElementById('ptEnabled').checked });
        if (p.kind === 'webhook') { delete b.host; delete b.port; delete b.tls; delete b.format; } else { delete b.url; }
        try { await _acCall('PUT', `/api/push-targets/${id}`, b); h.setMsg(t('acc.saved'), 'ok'); acRenderPush(); }
        catch (e) { h.setMsg(e.message); }
      } },
    ],
  });
  _pushKindToggle();
  return m;
}

async function acApiSwitch(on) {
  try { await _acCall('PUT', '/api/api-clients/settings', { enabled: on }); }
  catch (e) { hcmAlert(e.message); }
  acRenderApi();
}

/** Where a new client can be placed: the install (api.manage at root), tree nodes and clusters below them. */
function _apiPlaces() {
  const out = [];
  if (canNode('api.manage')) out.push({ kind: 'root', label: t('acc.whole_install') });
  for (const n of _acNodesFor('api.manage')) out.push({ kind: 'node', node_id: n.id, label: `${_acLevelLabel(n.level)}: ${_acNodePath(n.id)}` });
  const clusters = ((_ac.data && _ac.data.clusters) || []).filter(c => c.enabled !== false && (canNode('api.manage', c.folder_id) || canNode('api.manage')))
    .sort((a, b) => a.name.localeCompare(b.name));
  for (const c of clusters) out.push({ kind: 'cluster', cluster_id: c.cluster_id, label: `${t('acc.scope_cluster')}: ${c.name}` });
  return out;
}

function acApiNew() {
  const d = _api.data || { roles: [], limits: {} };
  const places = _apiPlaces();
  const reader = (d.roles || []).find(r => r.builtin_key === 'api_reader');
  hcmModal({
    title: _esc(t('api.new')), width: 'min(720px, 96vw)',
    body: `<div class="hcm-form">
      <label class="hcm-field"><span>${_esc(t('acc.col_name'))}</span><input class="um-input" id="apName" maxlength="80" placeholder="${_esc(t('api.name_ph'))}"></label>
      <label class="hcm-field"><span>${_esc(t('api.description'))}</span><input class="um-input" id="apDesc" maxlength="300"></label>
      <label class="hcm-field"><span>${_esc(t('api.col_place'))}</span><select class="um-select" id="apPlace">
        ${places.map((p, i) => `<option value="${i}">${_esc(p.label)}</option>`).join('')}</select></label>
      <div class="um-hint">${_esc(t('api.place_hint'))}</div>
      <label class="hcm-field"><span>${_esc(t('api.col_role'))}</span><select class="um-select" id="apRole">
        ${(d.roles || []).map(r => `<option value="${r.role_id}" ${reader && r.role_id === reader.role_id ? 'selected' : ''}>${_esc(_acRoleName(r))}</option>`).join('')}</select></label>
      <div class="um-hint">${_esc(t('api.role_hint'))}</div>
      <label class="hcm-field"><span>${_esc(t('api.contact'))}</span><input class="um-input" id="apContact" type="email" placeholder="soc@example.com"></label>
      <div class="um-hint">${_esc(t('api.contact_hint'))}</div>
      <label class="hcm-field"><span>${_esc(t('api.expiry'))}</span><input class="um-input" id="apExpiry" type="number" min="1" max="3650" value="${d.limits.default_expiry_days || 365}" style="max-width:120px"></label>
      <div class="um-hint" id="apExpiryHint"></div>
      <label class="hcm-field"><span>${_esc(t('api.allowlist'))}</span><textarea class="um-input" id="apAllow" rows="2" placeholder="10.20.0.0/24, 192.0.2.10"></textarea></label>
      <div class="um-hint">${_esc(t('api.allowlist_hint'))}</div>
      <label class="hcm-field"><span>${_esc(t('api.vuln_events'))}</span><select class="um-select" id="apVuln">
        <option value="critical">${_esc(t('api.vuln_critical'))}</option><option value="high">${_esc(t('api.vuln_high'))}</option></select></label>
      <label style="display:flex;gap:8px;align-items:center"><input type="checkbox" id="apLog"> <span>${_esc(t('api.log_calls'))}</span></label>
      <div class="um-hint">${_esc(t('api.log_calls_hint'))}</div>
    </div>`,
    buttons: [
      { label: t('console.cancel'), onClick: h => h.close() },
      { label: t('acc.create'), kind: 'primary', onClick: async h => {
        const p = places[+document.getElementById('apPlace').value];
        if (!p) { h.setMsg(t('api.no_place')); return; }
        const days = +document.getElementById('apExpiry').value;
        if (days > (d.limits.best_practice_max_days || 730)
            && !await hcmConfirm(t('api.expiry_bp_confirm', { days }), { danger: true })) return;
        try {
          const r = await _acCall('POST', '/api/api-clients', {
            name: document.getElementById('apName').value, description: document.getElementById('apDesc').value,
            scope: { kind: p.kind, node_id: p.node_id, cluster_id: p.cluster_id }, role_id: document.getElementById('apRole').value,
            contact_email: document.getElementById('apContact').value, expiry_days: days,
            ip_allowlist: document.getElementById('apAllow').value, vuln_events_from: document.getElementById('apVuln').value,
            log_calls: document.getElementById('apLog').checked, lang: (window._hcmLang || 'en') });
          h.close();
          _apiShowToken(r.client, r.token, r.contact_mail);
          acRenderApi();
        } catch (e) { h.setMsg(e.message); }
      } },
    ],
  });
  const hint = () => {
    const days = +document.getElementById('apExpiry').value;
    const el = document.getElementById('apExpiryHint');
    el.textContent = days > (d.limits.best_practice_max_days || 730) ? t('api.expiry_bp', { days }) : t('api.expiry_hint');
    el.className = days > (d.limits.best_practice_max_days || 730) ? 'um-error' : 'um-hint';
  };
  document.getElementById('apExpiry').oninput = hint;
  hint();
}

/** The token, once: there is no way to show it again (only its hash is kept). */
function _apiShowToken(c, token, mail) {
  const mailLine = mail ? (mail.sent ? t('api.contact_sent', { email: c.contact_email }) : t('api.contact_not_sent', { error: mail.error || '' })) : '';
  hcmModal({
    title: _esc(t('api.token_title', { name: c.name })), width: 'min(720px, 96vw)', closable: false,
    body: `<div class="hcm-form">
      <div class="um-error">${_esc(t('api.token_once'))}</div>
      <div style="display:flex;gap:8px;align-items:center">
        <input class="um-input" id="apToken" readonly value="${_esc(token)}" style="flex:1;font-family:var(--font-mono,monospace)">
        <button class="um-action-btn" id="apCopy">${_esc(t('api.copy'))}</button></div>
      <div class="um-hint">${_esc(t('api.token_use'))}</div>
      <pre class="um-hint" style="white-space:pre-wrap;user-select:all">curl -H "Authorization: Bearer ${_esc(token)}" ${_esc(location.origin)}/public-api/v1/status</pre>
      ${mailLine ? `<div class="${mail.sent ? 'um-success' : 'um-error'}">${_esc(mailLine)}</div>` : ''}
    </div>`,
    buttons: [{ label: t('api.token_done'), kind: 'primary', onClick: h => h.close() }],
  });
  document.getElementById('apCopy').onclick = async () => {
    const el = document.getElementById('apToken');
    el.select();
    try { await navigator.clipboard.writeText(el.value); } catch (_) { document.execCommand('copy'); }
    document.getElementById('apCopy').textContent = t('api.copied');
  };
}

async function acApiOpen(id) {
  let d;
  try { d = await _acCall('GET', `/api/api-clients/${id}?days=7`); } catch (e) { hcmAlert(e.message); return; }
  const c = d.client;
  const days = {};
  for (const h of d.usage) {
    const k = h.hour.slice(0, 10);
    const x = days[k] || (days[k] = { calls: 0, errors: 0, limited: 0, peak: 0, ips: new Set() });
    x.calls += h.calls; x.errors += h.errors; x.limited += h.limited; x.peak = Math.max(x.peak, h.peak_minute);
    (h.ips || []).forEach(ip => x.ips.add(ip));
  }
  const usage = Object.keys(days).sort().reverse().map(k => `<tr><td>${_esc(k)}</td><td>${days[k].calls}</td><td>${days[k].errors}</td>
    <td>${days[k].limited}</td><td>${days[k].peak}</td><td class="um-hint">${_esc([...days[k].ips].join(', '))}</td></tr>`).join('');
  const calls = (d.calls || []).map(x => `<tr><td class="um-hint">${_esc(_apiDate(x.at))}</td><td>${_esc(x.method)} ${_esc(x.path)}</td>
    <td>${x.status}</td><td class="um-hint">${_esc(x.ip || '')}</td><td>${x.duration_ms ?? ''}</td></tr>`).join('');
  const lim = (_api.data && _api.data.limits) || {};
  const m = hcmModal({
    title: _esc(c.name), width: 'min(900px, 96vw)',
    body: `<div class="hcm-form">
      <div>${_apiStateBadge(c)} <span class="um-hint" style="font-family:var(--font-mono,monospace)">${_esc(c.token_hint)}</span></div>
      <table class="um-table"><tbody>
        <tr><td class="um-hint">${_esc(t('api.col_place'))}</td><td>${_esc(c.place)}</td></tr>
        <tr><td class="um-hint">${_esc(t('api.col_role'))}</td><td>${_esc(c.builtin_key ? t('acc.role_' + c.builtin_key) : c.role_name)}</td></tr>
        <tr><td class="um-hint">${_esc(t('api.issued'))}</td><td>${_esc(_apiDate(c.token_issued_at))}</td></tr>
        <tr><td class="um-hint">${_esc(t('api.col_expires'))}</td><td>${_esc(_apiDate(c.expires_at))}</td></tr>
        <tr><td class="um-hint">${_esc(t('api.col_last_used'))}</td><td>${c.last_used_at ? _esc(_apiDate(c.last_used_at) + ' · ' + (c.last_used_ip || '')) : _esc(t('api.never'))}</td></tr>
        <tr><td class="um-hint">${_esc(t('api.created'))}</td><td>${_esc(_apiDate(c.created_at))} · ${_esc(c.created_by || '')}</td></tr>
        ${c.rate_approved_peak ? `<tr><td class="um-hint">${_esc(t('api.approved'))}</td><td>${_esc(t('api.approved_line', { peak: c.rate_approved_peak, reason: c.rate_approved_reason || '', by: c.rate_approved_by || '' }))}</td></tr>` : ''}
      </tbody></table>
      <label class="hcm-field"><span>${_esc(t('acc.col_name'))}</span><input class="um-input" id="aoName" maxlength="80" value="${_esc(c.name)}"></label>
      <label class="hcm-field"><span>${_esc(t('api.description'))}</span><input class="um-input" id="aoDesc" maxlength="300" value="${_esc(c.description || '')}"></label>
      <label class="hcm-field"><span>${_esc(t('api.contact'))}</span><input class="um-input" id="aoContact" type="email" value="${_esc(c.contact_email)}"></label>
      <div class="um-hint">${_esc(c.contact_confirmed ? t('api.contact_ok') : t('api.unconfirmed_hint'))}
        ${!c.contact_confirmed ? `<button class="um-action-btn" id="aoResend">${_esc(t('api.resend'))}</button>` : ''}</div>
      <label class="hcm-field"><span>${_esc(t('api.allowlist'))}</span><textarea class="um-input" id="aoAllow" rows="2">${_esc((c.ip_allowlist || []).join(', '))}</textarea></label>
      <label class="hcm-field"><span>${_esc(t('api.vuln_events'))}</span><select class="um-select" id="aoVuln">
        <option value="critical" ${c.vuln_events_from === 'critical' ? 'selected' : ''}>${_esc(t('api.vuln_critical'))}</option>
        <option value="high" ${c.vuln_events_from === 'high' ? 'selected' : ''}>${_esc(t('api.vuln_high'))}</option></select></label>
      <label style="display:flex;gap:8px;align-items:center"><input type="checkbox" id="aoLog" ${c.log_calls ? 'checked' : ''}> <span>${_esc(t('api.log_calls'))}</span></label>
      <div class="um-section-title">${_esc(t('api.usage'))}</div>
      ${usage ? `<table class="um-table"><thead><tr><th>${_esc(t('api.day'))}</th><th>${_esc(t('api.calls'))}</th><th>${_esc(t('api.errors'))}</th>
        <th>${_esc(t('api.limited'))}</th><th>${_esc(t('api.peak'))}</th><th>${_esc(t('api.addresses'))}</th></tr></thead><tbody>${usage}</tbody></table>`
        : `<div class="um-hint">${_esc(t('api.no_usage'))}</div>`}
      <div class="um-hint">${_esc(t('api.limits_line', { limit: lim.rate_per_minute || 600, flag: lim.flag_per_minute || 450 }))}</div>
      ${c.log_calls ? `<div class="um-section-title">${_esc(t('api.call_log'))}</div>
        ${calls ? `<div style="max-height:260px;overflow:auto"><table class="um-table"><tbody>${calls}</tbody></table></div>` : `<div class="um-hint">${_esc(t('api.no_usage'))}</div>`}` : ''}
    </div>`,
    buttons: [
      { label: t('api.delete'), kind: 'danger', onClick: async h => {
        if (!await hcmConfirm(t('api.delete_confirm', { name: c.name }), { danger: true, typeToConfirm: c.name })) return;
        try { await _acCall('DELETE', `/api/api-clients/${id}`); h.close(); acRenderApi(); } catch (e) { h.setMsg(e.message); }
      } },
      ...(c.enabled ? [{ label: t('api.revoke'), kind: 'danger', onClick: async h => {
        if (!await hcmConfirm(t('api.revoke_confirm', { name: c.name }), { danger: true })) return;
        try { await _acCall('POST', `/api/api-clients/${id}/revoke`); h.close(); acRenderApi(); } catch (e) { h.setMsg(e.message); }
      } }] : []),
      ...(c.rate_flagged ? [{ label: t('api.approve'), onClick: async h => {
        const peak = await hcmPrompt(t('api.approve_peak'), { title: t('api.approve'), type: 'number', value: String(lim.flag_per_minute || 450) });
        if (peak == null) return;
        const reason = await hcmPrompt(t('api.approve_reason'), { title: t('api.approve') });
        if (reason == null) return;
        try { await _acCall('POST', `/api/api-clients/${id}/approve-rate`, { peak_per_minute: +peak, reason }); h.close(); acApiOpen(id); }
        catch (e) { h.setMsg(e.message); }
      } }] : []),
      { label: c.enabled ? t('api.reissue') : t('api.reenable'), onClick: async h => {
        const val = await hcmPrompt(t('api.reissue_days'), { title: c.enabled ? t('api.reissue') : t('api.reenable'),
          type: 'number', value: String(lim.default_expiry_days || 365), hint: c.enabled ? t('api.reissue_hint') : t('api.reenable_hint') });
        if (val == null) return;
        if (+val > (lim.best_practice_max_days || 730) && !await hcmConfirm(t('api.expiry_bp_confirm', { days: +val }), { danger: true })) return;
        try { const r = await _acCall('POST', `/api/api-clients/${id}/reissue`, { expiry_days: +val }); h.close(); _apiShowToken(r.client, r.token, null); acRenderApi(); }
        catch (e) { h.setMsg(e.message); }
      } },
      { label: t('acc.save'), kind: 'primary', onClick: async h => {
        try {
          const r = await _acCall('PUT', `/api/api-clients/${id}`, {
            name: document.getElementById('aoName').value, description: document.getElementById('aoDesc').value,
            contact_email: document.getElementById('aoContact').value, ip_allowlist: document.getElementById('aoAllow').value,
            vuln_events_from: document.getElementById('aoVuln').value, log_calls: document.getElementById('aoLog').checked,
            lang: (window._hcmLang || 'en') });
          h.setMsg(r.contact_mail ? (r.contact_mail.sent ? t('api.contact_sent', { email: r.client.contact_email }) : t('api.contact_not_sent', { error: r.contact_mail.error || '' })) : t('acc.saved'),
                   r.contact_mail && !r.contact_mail.sent ? 'err' : 'ok');
          acRenderApi();
        } catch (e) { h.setMsg(e.message); }
      } },
    ],
  });
  const rs = document.getElementById('aoResend');
  if (rs) rs.onclick = async () => {
    try { const r = await _acCall('POST', `/api/api-clients/${id}/confirm-mail`, { lang: (window._hcmLang || 'en') });
      m.setMsg(r.contact_mail.sent ? t('api.contact_sent', { email: c.contact_email }) : t('api.contact_not_sent', { error: r.contact_mail.error || '' }), r.contact_mail.sent ? 'ok' : 'err'); }
    catch (e) { m.setMsg(e.message); }
  };
}

window.acRenderApi = acRenderApi;
window.acRenderPush = acRenderPush;
