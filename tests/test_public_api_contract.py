"""The public API keeps its contract (dashboard/openapi/public-v1.yaml): every route is in the spec and every path
in the spec is a route, the served JSON is built from the YAML, every example fits its schema, and what the
shaping code really produces fits the schemas too. The validator below covers the part of JSON Schema the spec
uses (type, const, enum, required, properties, items, additionalProperties, allOf, $ref), so the test image
needs no jsonschema package."""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta, timezone

import pytest
import yaml

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
C1 = '11111111-1111-1111-1111-111111111111'


@pytest.fixture(scope='module')
def spec(repo):
    return yaml.safe_load((repo / 'dashboard' / 'openapi' / 'public-v1.yaml').read_text())


def _resolve(spec, node):
    while isinstance(node, dict) and '$ref' in node:
        ref = node['$ref']
        assert ref.startswith('#/'), ref
        node = spec
        for part in ref[2:].split('/'):
            node = node[part]
    return node


_TYPES = {'string': str, 'integer': int, 'number': (int, float), 'boolean': bool, 'object': dict, 'array': list,
          'null': type(None)}


def _type_ok(value, t) -> bool:
    if t in ('integer', 'number') and isinstance(value, bool):
        return False
    return isinstance(value, _TYPES[t])


def validate(spec, schema, value, where='$') -> list[str]:
    """Problems with `value` against `schema`; empty when it fits."""
    schema = _resolve(spec, schema)
    errs: list[str] = []
    for part in schema.get('allOf', []):
        errs += validate(spec, part, value, where)
    types = schema.get('type')
    if types is not None:
        types = types if isinstance(types, list) else [types]
        if not any(_type_ok(value, t) for t in types):
            return errs + [f'{where}: {value!r} is not {types}']
    if value is None:
        return errs
    if 'const' in schema and value != schema['const']:
        errs.append(f'{where}: {value!r} is not {schema["const"]!r}')
    if 'enum' in schema and value not in schema['enum']:
        errs.append(f'{where}: {value!r} not in {schema["enum"]}')
    if isinstance(value, dict):
        for k in schema.get('required', []):
            if k not in value:
                errs.append(f'{where}: {k} is missing')
        props = schema.get('properties', {})
        for k, v in value.items():
            if k in props:
                errs += validate(spec, props[k], v, f'{where}.{k}')
            elif isinstance(schema.get('additionalProperties'), dict):
                errs += validate(spec, schema['additionalProperties'], v, f'{where}.{k}')
    if isinstance(value, list) and 'items' in schema:
        for i, v in enumerate(value):
            errs += validate(spec, schema['items'], v, f'{where}[{i}]')
    return errs


def test_the_validator_catches_what_it_should(spec):
    s = {'type': 'object', 'required': ['a'], 'properties': {'a': {'type': ['integer', 'null']}, 'b': {'enum': ['x']}}}
    assert validate(spec, s, {'a': None}) == []
    assert validate(spec, s, {'a': True}), 'a boolean is not an integer'
    assert validate(spec, s, {})
    assert validate(spec, s, {'a': 1, 'b': 'y'})


def test_the_served_json_is_built_from_the_yaml(repo):
    sys.path.insert(0, str(repo / 'tools'))
    try:
        import build_openapi
    finally:
        sys.path.remove(str(repo / 'tools'))
    built = build_openapi.build(repo / 'dashboard' / 'openapi' / 'public-v1.yaml')
    assert (repo / 'dashboard' / 'openapi' / 'public-v1.json').read_text() == built, \
        'public-v1.json is out of date: run python3 tools/build_openapi.py'


def test_routes_and_spec_paths_are_the_same(dash, spec):
    import public_api
    routes = set()
    for rule in dash.app.url_map.iter_rules():
        if rule.rule.startswith(public_api.BASE + '/') and '<path:' not in rule.rule:
            routes.add(re.sub(r'<(?:[a-z]+:)?([a-z_]+)>', r'{\1}', rule.rule[len(public_api.BASE):]))
    assert routes == set(spec['paths']), (sorted(routes - set(spec['paths'])), sorted(set(spec['paths']) - routes))
    for path, ops in spec['paths'].items():
        assert set(ops) == {'get'}, f'{path}: v1 only reads'


def test_every_example_fits_its_schema(spec):
    checked = 0
    for name, schema in spec['components']['schemas'].items():
        if 'example' in schema:
            assert validate(spec, schema, schema['example']) == [], name
            checked += 1
    assert checked >= 14


def test_every_operation_is_described(spec):
    ids = set()
    for path, ops in spec['paths'].items():
        op = ops['get']
        assert op.get('summary') and op.get('operationId') and op.get('tags'), path
        assert op['operationId'] not in ids
        ids.add(op['operationId'])
        assert '200' in op['responses'] and 'default' in op['responses'], path
    assert spec['info']['version'] == __import__('public_api').API_VERSION


def _schema(spec, name):
    return spec['components']['schemas'][name]


def test_what_the_code_produces_fits_the_schemas(spec):
    import public_api as pa
    import public_data
    t = NOW - timedelta(minutes=1)
    inv = [(t, {'cluster_id': C1, 'vm_uuid': 'v1', 'vm_name': 'app01', 'vm_state': 'RUNNING', 'node_uuid': 'n1',
                '_field': f, '_value': v}) for f, v in (('num_vcpu', 4), ('mem_bytes', 1 << 30))]
    inv += [(t, {'cluster_id': C1, 'vm_uuid': 'v2', 'vm_name': 'db01', 'vm_state': 'SHUTOFF', 'node_uuid': 'unknown',
                 '_field': 'num_vcpu', '_value': 2})]
    vms = public_data.vms(inv, [], [], [], {C1: [{'uuid': 'v1', 'name': 'app01', 'tags': [], 'description': None,
                                                   'machine': 'bios', 'nics': [{'mac': 'aa', 'vlan': None, 'ipv4': []}]}]})
    for v in vms:
        v.update(protected=None, is_backup_proxy=False, vulnerabilities=None, as_of=pa.iso(v['as_of']))
        assert validate(spec, _schema(spec, 'Vm'), v) == [], v
    nodes = public_data.nodes([], [{'cluster_id': C1, 'node_uuid': 'n1', 'peer_id': 1, 'network_status': 'ONLINE',
                                    'disposition': 'IN', 'allow_running_vms': True, 'virtualization_online': True,
                                    'supports_virtualization': True}])[C1]
    for n in nodes:
        n.pop('_time', None)
        assert validate(spec, _schema(spec, 'Node'), n) == []
    alert = pa.public_alert(C1, {'key': 'condition:x:n1', 'kind': 'condition', 'name': 'x', 'severity': 'warning',
                                 'since': '2026-12-17T22:41:00Z', 'muted_until': None})
    assert validate(spec, _schema(spec, 'Alert'), alert) == []
    for row in ({'cluster_id': C1, 'vm_uuid': 'v1', 'vm_name': 'a', 'protected': False, 'reason': 'no_plan', 'policy': None,
                 'late': False},
                {'cluster_id': C1, 'vm_uuid': 'v1', 'vm_name': 'a', 'protected': True, 'reason': None,
                 'policy': {'policy_id': None, 'name': None, 'kind': 'daily'}, 'last_success': '2026-12-18T02:00:00+00:00',
                 'last_status': 'COMPLETE', 'expected_by': '2026-12-19T08:00:00+00:00', 'late': False, 'restore_points': 4,
                 'last_test_restore': {'at': '2026-12-01T05:30:00+00:00', 'result': 'passed'}}):
        out = pa.backup_row(row)
        assert validate(spec, _schema(spec, 'BackupStatus'), out) == [], out
        assert out['last_success'] is None or out['last_success'].endswith('Z')
    ev = pa.public_event({'id': 7, 'at': NOW, 'type': 'access.changed', 'state': 'none', 'severity': 'info',
                          'title': 'Role changed', 'data': {'action': 'role.update'}}, None)
    assert validate(spec, _schema(spec, 'Event'), ev) == []


def test_findings_and_summary_from_the_backup_service_fit(spec, repo):
    """backup/public_feed.py shapes these; the dashboard passes them on unchanged."""
    import importlib
    sys.path.insert(0, str(repo / 'backup'))
    saved = sys.modules.pop('db', None)
    try:
        sys.modules['db'] = type(sys)('db')
        sys.modules['db']._MUTED = sys.modules['db']._ACKED = 'FALSE'
        feed = importlib.import_module('public_feed')
    finally:
        sys.path.remove(str(repo / 'backup'))
    try:
        sys.modules['db']._all = lambda *a, **k: [{
            'cluster_id': C1, 'vm_uuid': 'v1', 'vm_name': 'app01', 'cve': 'CVE-2026-1', 'product': 'openssl',
            'installed': '3.0.1', 'fixed_in': '3.0.9', 'severity': 'critical', 'cvss': 9.8, 'epss': None, 'kev': True,
            'exploited': False, 'title': None, 'kb': None, 'state': 'reopened', 'reopened_at': NOW, 'first_seen': NOW,
            'last_seen': NOW, 'fixed_at': None, 'change_seq': 12, 'd_kind': 'ack', 'd_reason': 'vendor', 'd_due': None,
            'd_expires': None}]
        rows, last = feed.findings([C1])
        assert last == 12 and rows[0]['state'] == 'open' and rows[0]['fix']['text'] == 'Update openssl to 3.0.9'
        for r in rows:
            assert validate(spec, _schema(spec, 'Finding'), r) == [], r
        sys.modules['db']._all = lambda *a, **k: []
        sys.modules['db'].last_scans = lambda cids: {}
        assert feed.summary([C1]) == []
    finally:
        sys.modules.pop('public_feed', None)
        if saved is not None:
            sys.modules['db'] = saved
        else:
            sys.modules.pop('db', None)
    sysrows = feed.systems([{'os': {'PRETTY_NAME': 'Ubuntu 20.04'}, 'eol': {'eol': '2025-05-31', 'status': 'eol'}}])
    item = {'cluster_id': C1, 'vm_uuid': 'v1', 'vm_name': None, 'last_scan': None, 'scan_status': 'never', 'open': None,
            'muted': 0, 'acknowledged': 0, 'systems': sysrows, 'apps_outdated': None}
    assert sysrows[0]['out_of_support'] is True
    assert validate(spec, _schema(spec, 'VulnSummary'), item) == []
