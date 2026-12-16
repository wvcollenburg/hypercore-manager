"""dashboard/static/vuln_names.json: the names CVEs are widely known by (NemesIIS, Log4Shell)."""
import json
import os
import re

PATH = os.path.join(os.path.dirname(__file__), '..', 'dashboard', 'static', 'vuln_names.json')


def _pairs(pairs):
    keys = [k for k, _ in pairs]
    assert len(keys) == len(set(keys)), f'a CVE listed twice: {sorted(k for k in keys if keys.count(k) > 1)}'
    return dict(pairs)


def test_names_file_is_well_formed():
    with open(PATH, encoding='utf-8') as fh:
        data = json.load(fh, object_pairs_hook=_pairs)
    names = data['names']
    assert names['CVE-2026-142748']['name'] == 'NemesIIS'
    for cve, n in names.items():
        assert re.fullmatch(r'CVE-\d{4}-\d{4,}', cve), cve
        assert set(n) <= {'name', 'by'} and n['name'].strip() == n['name'] and 0 < len(n['name']) <= 40, cve
        assert '<' not in n['name'] + n.get('by', ''), 'shown in the page (escaped, but no markup belongs here)'
