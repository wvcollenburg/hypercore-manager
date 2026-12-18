#!/usr/bin/env python3
"""Build dashboard/openapi/public-v1.json from public-v1.yaml (the source, edited by hand).

The dashboard serves the JSON, so its image needs no YAML parser. tests/test_public_api_contract.py fails when
the JSON is out of date: run this after every change to the YAML.

    python3 tools/build_openapi.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

DIR = Path(__file__).resolve().parent.parent / 'dashboard' / 'openapi'


def build(src: Path = DIR / 'public-v1.yaml') -> str:
    spec = yaml.safe_load(src.read_text(encoding='utf-8'))
    return json.dumps(spec, indent=1, ensure_ascii=False, sort_keys=False) + '\n'


def main() -> int:
    out = DIR / 'public-v1.json'
    text = build()
    if out.exists() and out.read_text(encoding='utf-8') == text:
        print(f'{out.name} is up to date')
        return 0
    out.write_text(text, encoding='utf-8')
    print(f'wrote {out.name}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
