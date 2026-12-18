"""
api_clients_api.py — Settings → Access → API clients: the dashboard's routes to switch the public API on
and to create, change, reissue, revoke and delete API clients (plans/PLAN-public-api.md 4.2).

Registered by app.py with its route decorator and the access helpers, so the rules of assignments apply:
a client is placed where the manager holds api.manage, and its role may carry nothing the manager does not
hold there (rbac.may_grant). In v1 a client's role must be read-only (rbac.API_READABLE).
"""
from __future__ import annotations

from flask import jsonify, render_template, request, session

import access_db
import api_clients_db as db
import api_tokens
import mailer
import rbac
from access_db import AccessError


def _uuid(v):
    import re
    v = (v or '').strip() if isinstance(v, str) else ''
    if not re.fullmatch(r'[0-9a-fA-F-]{36}', v):
        raise AccessError('not found', 404)
    return v


def serialise(c: dict, tree: rbac.Tree, visible) -> dict:
    """A client as the management screen shows it (never the token or its hash)."""
    scope = {'scope_kind': c['scope_kind'], 'node_id': c['node_id'], 'cluster_id': c['cluster_id'],
             'cluster_name': None}
    if c['cluster_id']:
        scope['cluster_name'] = tree.name.get(c['cluster_id'])
    state = 'active' if c['enabled'] else (c['disabled_reason'] or 'revoked')
    return {
        'client_id': c['client_id'], 'name': c['name'], 'description': c['description'], 'key_id': c['key_id'],
        'token_hint': f"hcm_{c['key_id']}_…",
        'scope_kind': c['scope_kind'], 'node_id': c['node_id'], 'cluster_id': c['cluster_id'],
        'place': access_db.scope_label(scope, tree, visible),
        'role_id': c['role_id'], 'role_name': c['role_name'], 'builtin_key': c['builtin_key'],
        'state': state, 'enabled': c['enabled'], 'disabled_at': db.iso(c['disabled_at']),
        'expires_at': db.iso(c['expires_at']), 'token_issued_at': db.iso(c['token_issued_at']),
        'contact_email': c['contact_email'], 'contact_confirmed': c['contact_verified_at'] is not None,
        'ip_allowlist': c['ip_allowlist'] or [], 'log_calls': c['log_calls'], 'vuln_events_from': c['vuln_events_from'],
        'last_used_at': db.iso(c['last_used_at']), 'last_used_ip': c['last_used_ip'],
        'rate_flagged': c['rate_flagged_at'] is not None, 'rate_flagged_at': db.iso(c['rate_flagged_at']),
        'rate_approved_peak': c['rate_approved_peak'], 'rate_approved_reason': c['rate_approved_reason'],
        'rate_approved_at': db.iso(c['rate_approved_at']), 'rate_approved_by': c['rate_approved_by'],
        'created_by': c['created_by'], 'created_at': db.iso(c['created_at']),
    }


def register(app, requires, public, helpers):
    """helpers: access_api's shared checks (grant_check, parse_scope, scope_node, seen, actor, me_id, access)."""
    access = helpers.access
    actor = helpers.actor

    def _tree_with_clusters(acc):
        """The tree, with cluster names under their ids (for the place label)."""
        tree = acc.tree
        try:
            import cluster_registry
            for c in cluster_registry.list_enabled():
                tree.name.setdefault(c.cluster_id, c.name)
        except Exception:  # noqa: BLE001 — the label falls back to the id
            pass
        return tree

    def managed(client_id: str) -> dict:
        c = db.client(_uuid(client_id))
        if not c or not db.manages(access(), c):
            raise AccessError('not found', 404)
        return c

    def _named(acc: rbac.Access, rows: list) -> list:
        """Names of people above the reader (an MSP's staff, the installation's admins) are not shown to them."""
        return access_db.hide_names(rows, ('created_by', 'rate_approved_by'), access_db.nameable_usernames(acc, actor()))

    def out(c: dict) -> dict:
        acc = access()
        return _named(acc, [serialise(c, _tree_with_clusters(acc), helpers.seen(acc))])[0]

    def mail_contact(c: dict, confirm: str, lang: str | None) -> dict:
        """The confirmation link to the contact address. {'sent': bool, 'error': ...}."""
        base = mailer.link_base()
        if not base:
            return {'sent': False, 'error': mailer.LINK_ADDRESS_MISSING}
        if not mailer.configured():
            return {'sent': False, 'error': 'mail is not set up'}
        return mailer.deliver(c['contact_email'], 'api_contact_confirm', lang, by=actor(),
                              name=c['name'], link=f'{base}/api-contact/{confirm}')

    @app.route('/api/api-clients', methods=['GET'])
    @requires('api.manage', 'any')
    def api_clients_list():
        acc = access()
        tree = _tree_with_clusters(acc)
        vis = helpers.seen(acc)
        rows = _named(acc, [serialise(c, tree, vis) for c in db.clients() if db.manages(acc, c)])
        # only roles this person may see (not another customer's own roles), as on the Roles tab
        roles = [{'role_id': r['role_id'], 'name': r['name'], 'builtin_key': r['builtin_key'], 'node_id': r['node_id'],
                  'permissions': r['permissions']}
                 for r in access_db.visible_roles(acc, vis) if db.role_is_readonly(r)]
        s = db.settings()
        return jsonify({'enabled': bool(s['enabled']), 'can_switch': acc.can('install.manage'),
                        'clients': rows, 'roles': roles,
                        'limits': {'rate_per_minute': api_tokens.RATE_LIMIT, 'flag_per_minute': api_tokens.RATE_FLAG,
                                   'default_expiry_days': api_tokens.DEFAULT_EXPIRY_DAYS,
                                   'best_practice_max_days': api_tokens.BEST_PRACTICE_MAX_DAYS,
                                   'unused_warn_days': api_tokens.UNUSED_WARN_DAYS,
                                   'unused_disable_days': api_tokens.UNUSED_DISABLE_DAYS},
                        'readable': sorted(rbac.API_READABLE)})

    @app.route('/api/api-clients/settings', methods=['PUT'])
    @requires('install.manage', 'root')
    def api_clients_settings():
        b = request.get_json(silent=True) or {}
        if not isinstance(b.get('enabled'), bool):
            raise AccessError('enabled must be true or false')
        db.set_enabled(b['enabled'], actor())
        return jsonify({'ok': True, 'enabled': b['enabled']})

    @app.route('/api/api-clients', methods=['POST'])
    @requires('api.manage', 'any')
    def api_clients_create():
        b = request.get_json(silent=True) or {}
        acc = access()
        tree = acc.tree
        scope = helpers.parse_scope(b, tree)
        if scope['kind'] not in rbac.API_SCOPE_KINDS:
            raise AccessError('an API client is placed on the whole installation, a tree node or a cluster')
        role_id = (b.get('role_id') or '').strip() or access_db.builtin_role_id('api_reader')
        r = access_db.role(role_id or '')
        if not r:
            raise AccessError('unknown role', 404)
        if not db.role_is_readonly(r):
            raise AccessError('an API client can only have a read-only role (' + ', '.join(sorted(rbac.API_READABLE)) + ')', 403)
        helpers.grant_check(acc, r, scope, perm='api.manage')
        try:
            c, token, confirm = db.create(b, scope, r, actor(), helpers.me_id(), tree)
        except ValueError as e:
            raise AccessError(str(e))
        mail = mail_contact(c, confirm, b.get('lang'))
        days = api_tokens.expiry_days(b.get('expiry_days'))
        return jsonify({'ok': True, 'client': out(c), 'token': token, 'contact_mail': mail,
                        'outside_best_practice': api_tokens.outside_best_practice(days)}), 201

    @app.route('/api/api-clients/<client_id>', methods=['GET'])
    @requires('api.manage', 'any')
    def api_clients_get(client_id):
        c = managed(client_id)
        u = db.usage(c['client_id'], days=_days())
        return jsonify({'client': out(c),
                        'usage': [{'hour': db.iso(h['hour']), 'calls': h['calls'], 'errors': h['errors'],
                                   'limited': h['limited'], 'peak_minute': h['peak_minute'], 'ips': h['ips']}
                                  for h in u['hours']],
                        'calls': [{'at': db.iso(x['at']), 'method': x['method'], 'path': x['path'], 'status': x['status'],
                                   'ip': x['ip'], 'duration_ms': x['duration_ms']} for x in u['calls']]})

    def _days() -> int:
        try:
            return max(1, min(int(request.args.get('days', 7)), 90))
        except ValueError:
            raise AccessError('days must be a whole number')

    @app.route('/api/api-clients/<client_id>', methods=['PUT'])
    @requires('api.manage', 'any')
    def api_clients_update(client_id):
        c = managed(client_id)
        b = request.get_json(silent=True) or {}
        for k in ('role_id', 'scope', 'expiry_days'):
            if k in b:
                raise AccessError('place, role and lifetime belong to the token: create a new client, or issue a new token')
        try:
            r = db.update(c, b, actor(), access().tree)
        except ValueError as e:
            raise AccessError(str(e))
        mail = mail_contact(r['client'], r['confirm'], b.get('lang')) if r['confirm'] else None
        return jsonify({'ok': True, 'client': out(r['client']), 'contact_mail': mail})

    @app.route('/api/api-clients/<client_id>/reissue', methods=['POST'])
    @requires('api.manage', 'any')
    def api_clients_reissue(client_id):
        c = managed(client_id)
        b = request.get_json(silent=True) or {}
        # the role must still be read-only and still the manager's to give (it may have changed since)
        r = access_db.role(c['role_id'])
        if not r or not db.role_is_readonly(r):
            raise AccessError('the client\'s role is no longer read-only: create a new client with a read-only role', 409)
        helpers.grant_check(access(), r, {'kind': c['scope_kind'], 'node_id': c['node_id'], 'cluster_id': c['cluster_id']},
                            perm='api.manage')
        try:
            c, token = db.reissue(c, b, actor(), access().tree)
        except ValueError as e:
            raise AccessError(str(e))
        days = api_tokens.expiry_days(b.get('expiry_days'))
        return jsonify({'ok': True, 'client': out(c), 'token': token,
                        'outside_best_practice': api_tokens.outside_best_practice(days)})

    @app.route('/api/api-clients/<client_id>/revoke', methods=['POST'])
    @requires('api.manage', 'any')
    def api_clients_revoke(client_id):
        c = managed(client_id)
        db.revoke(c, actor(), access().tree)
        return jsonify({'ok': True, 'client': out(db.client(c['client_id']))})

    @app.route('/api/api-clients/<client_id>', methods=['DELETE'])
    @requires('api.manage', 'any')
    def api_clients_delete(client_id):
        c = managed(client_id)
        db.delete(c, actor(), access().tree)
        return jsonify({'ok': True})

    @app.route('/api/api-clients/<client_id>/approve-rate', methods=['POST'])
    @requires('api.manage', 'any')
    def api_clients_approve_rate(client_id):
        c = managed(client_id)
        b = request.get_json(silent=True) or {}
        try:
            peak = int(b.get('peak_per_minute'))
        except (TypeError, ValueError):
            raise AccessError('peak_per_minute must be a whole number')
        db.approve_rate(c, peak, b.get('reason'), actor(), access().tree)
        return jsonify({'ok': True, 'client': out(db.client(c['client_id']))})

    @app.route('/api/api-clients/<client_id>/confirm-mail', methods=['POST'])
    @requires('api.manage', 'any')
    def api_clients_resend(client_id):
        c = managed(client_id)
        if c['contact_verified_at'] is not None:
            raise AccessError('the contact address is confirmed already', 409)
        b = request.get_json(silent=True) or {}
        mail = mail_contact(c, db.new_confirmation(c), b.get('lang'))
        return jsonify({'ok': True, 'contact_mail': mail})

    # -- the documentation page (Swagger UI) -------------------------------------------------------------
    _DOCS_TEXT = {'en': ('Back to HyperCore Manager', 'The public API is switched off. An administrator of the whole installation switches it on under Settings → Access → API clients.'),
                  'nl': ('Terug naar HyperCore Manager', 'De publieke API staat uit. Een beheerder van de hele installatie zet hem aan onder Instellingen → Toegang → API-clients.'),
                  'de': ('Zurück zu HyperCore Manager', 'Die öffentliche API ist ausgeschaltet. Ein Administrator der ganzen Installation schaltet sie unter Einstellungen → Zugriff → API-Clients ein.'),
                  'fr': ('Retour à HyperCore Manager', "L'API publique est désactivée. Un administrateur de toute l'installation l'active sous Paramètres → Accès → Clients API.")}

    # ── push targets (P4) ──────────────────────────────────────────────────────────────────────────────
    import push

    def push_out(t: dict) -> dict:
        acc = access()
        tree = _tree_with_clusters(acc)
        scope = {'scope_kind': t['scope_kind'], 'node_id': t['node_id'], 'cluster_id': t['cluster_id'],
                 'cluster_name': tree.name.get(t['cluster_id']) if t['cluster_id'] else None}
        state = 'off' if not t['enabled'] else ('retrying' if t['retry_event'] is not None else 'ok')
        return _named(acc, [{
            'target_id': t['target_id'], 'name': t['name'], 'kind': t['kind'], 'enabled': t['enabled'], 'state': state,
            'url': t['url'], 'host': t['host'], 'port': t['port'], 'tls': t['tls'], 'tls_verify': t['tls_verify'],
            'format': t['format'], 'has_secret': t['has_secret'],
            'scope_kind': t['scope_kind'], 'node_id': t['node_id'], 'cluster_id': t['cluster_id'],
            'place': access_db.scope_label(scope, tree, helpers.seen(acc)),
            'types': t['types'] or [], 'min_severity': t['min_severity'], 'vuln_events_from': t['vuln_events_from'],
            'retry_event': t['retry_event'], 'retry_count': t['retry_count'], 'retry_at': db.iso(t['retry_at']),
            'retry_since': db.iso(t['retry_first_at']),
            'last_ok_at': db.iso(t['last_ok_at']), 'last_error': t['last_error'], 'last_error_at': db.iso(t['last_error_at']),
            'created_by': t['created_by'], 'created_at': db.iso(t['created_at']),
        }])[0]

    def push_managed(target_id: str) -> dict:
        t = push.target(_uuid(target_id))
        if not t or not push.manages(access(), t):
            raise AccessError('not found', 404)
        return t

    @app.route('/api/push-targets', methods=['GET'])
    @requires('api.manage', 'any')
    def push_targets_list():
        acc = access()
        return jsonify({'targets': [push_out(t) for t in push.targets() if push.manages(acc, t)]})

    @app.route('/api/push-targets', methods=['POST'])
    @requires('api.manage', 'any')
    def push_targets_create():
        b = request.get_json(silent=True) or {}
        acc = access()
        scope = helpers.parse_scope(b, acc.tree)
        if scope['kind'] not in rbac.API_SCOPE_KINDS:
            raise AccessError('a push target is placed on the whole installation, a tree node or a cluster')
        # the same rule as an API client with the API reader role at that place: what it sends, you may read there
        helpers.grant_check(acc, access_db.role(access_db.builtin_role_id('api_reader')), scope, perm='api.manage')
        t, secret = push.create(b, scope, actor(), acc.tree)
        return jsonify({'target': push_out(t), 'secret': secret}), 201

    @app.route('/api/push-targets/<target_id>', methods=['PUT'])
    @requires('api.manage', 'any')
    def push_targets_update(target_id):
        t = push_managed(target_id)
        return jsonify({'target': push_out(push.update(t, request.get_json(silent=True) or {}, actor(), access().tree))})

    @app.route('/api/push-targets/<target_id>', methods=['DELETE'])
    @requires('api.manage', 'any')
    def push_targets_delete(target_id):
        t = push_managed(target_id)
        push.delete(t, actor(), access().tree)
        return jsonify({'ok': True})

    @app.route('/api/push-targets/<target_id>/secret', methods=['POST'])
    @requires('api.manage', 'any')
    def push_targets_secret(target_id):
        t = push_managed(target_id)
        return jsonify({'secret': push.new_secret(t, actor())})

    @app.route('/api/push-targets/<target_id>/test', methods=['POST'])
    @requires('api.manage', 'any')
    def push_targets_test(target_id):
        t = push_managed(target_id)
        return jsonify(push.send_test(t))

    @app.route('/api/push-targets/<target_id>/skip', methods=['POST'])
    @requires('api.manage', 'any')
    def push_targets_skip(target_id):
        return jsonify({'target': push_out(push.skip(push_managed(target_id), actor()))})

    @app.route('/api/push-targets/<target_id>/deliveries', methods=['GET'])
    @requires('api.manage', 'any')
    def push_targets_deliveries(target_id):
        t = push_managed(target_id)
        return jsonify({'deliveries': [dict(d, at=db.iso(d['at'])) for d in push.deliveries(t['target_id'])]})

    @app.route('/api-docs')
    @requires('api.manage', 'any')
    def api_docs_page():
        import account_api as _aa
        back, off = _DOCS_TEXT.get(_aa._lang(), _DOCS_TEXT['en'])
        return render_template('api_docs.html', enabled=db.api_enabled(), back=back, off_text=off)

    # -- the confirmation link (public: the link's secret is the credential) ------------------------------
    import account_api

    def page(state, status=200, **vals):
        lang = account_api._lang()
        t = {k: v.format(**{'minutes': 0, 'hours': 0, 'email': '', 'new': '', 'old': '', 'name': '', **vals})
             for k, v in account_api.PAGE[lang].items()}
        return render_template('account.html', state=state, t=t, lang=lang, **vals), status

    @app.route('/api-contact/<token>', methods=['GET', 'POST'])
    @public('an API client contact confirmation link: the token is the credential')
    def api_contact_confirm(token):
        # GET only shows a button: a mail scanner that opens links must not confirm on its own
        if request.method == 'GET':
            row = db.contact_pending(token)
            if not row:
                return page('invalid', 404)
            return page('api_contact', token=token, name=row['name'], email=row['contact_email'])
        row = db.confirm_contact(token)
        if not row:
            return page('invalid', 404)
        return page('api_contact_done', name=row['name'], email=row['contact_email'])

    return None
