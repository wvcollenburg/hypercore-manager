"""
api_tokens.py — the rules of API clients for the public API (plans/PLAN-public-api.md 4.2), pure.

No Flask and no database: token format and hashing, expiry choices, the inactivity and expiry lifecycle,
the heavy-use flag and the source-address allowlist. api_clients_db.py stores, public_api.py enforces.

Token: hcm_<key_id>_<secret>. key_id (12 hex) finds the row; the whole token's SHA-256 is compared. The
secret carries 256 random bits, so a plain SHA-256 is enough: nothing to brute-force, unlike a password.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import secrets
from datetime import datetime, timedelta

PREFIX = 'hcm'
_TOKEN = re.compile(r'^hcm_([0-9a-f]{12})_([A-Za-z0-9_-]{43})$')

DEFAULT_EXPIRY_DAYS = 365
BEST_PRACTICE_MAX_DAYS = 730          # beyond: allowed, with a clear "outside best practice" warning
MAX_EXPIRY_DAYS = 3650                # no policy maximum; this only keeps dates sane
UNUSED_WARN_DAYS = 14                 # a warning mail after two weeks without a call
UNUSED_DISABLE_DAYS = 90              # disabled after 90 days without a call
EXPIRY_WARN_DAYS = 14                 # a warning mail two weeks before the token expires

RATE_LIMIT = 600                      # calls a minute; above it 429
RATE_FLAG = 450                       # above it in a minute counts towards "regular heavy use"
FLAG_HOURS = 3                        # ... in at least this many different hours
FLAG_WINDOW_DAYS = 7                  # ... within this many days
APPROVED_MARGIN = 1.25                # an approved level stops the warnings until 25 % above it


def new_token() -> tuple[str, str, str]:
    """(key_id, token, token_hash) for a new client or a reissue. The token is shown once."""
    key_id = secrets.token_hex(6)
    token = f'{PREFIX}_{key_id}_{secrets.token_urlsafe(32)}'
    return key_id, token, hash_token(token)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def parse_bearer(header: str | None) -> tuple[str, str] | None:
    """(key_id, token) from an Authorization header, or None when it is not a well-formed HCM token."""
    if not header:
        return None
    scheme, _, value = header.strip().partition(' ')
    if scheme.lower() != 'bearer':
        return None
    value = value.strip()
    m = _TOKEN.match(value)
    return (m.group(1), value) if m else None


def token_matches(token: str, stored_hash: str | None) -> bool:
    return bool(stored_hash) and hmac.compare_digest(hash_token(token), stored_hash)


def secret_hash(value: str) -> str:
    """The hash kept for a one-time link secret (the contact confirmation)."""
    return hashlib.sha256(value.encode()).hexdigest()


# ── expiry ───────────────────────────────────────────────────────────────────────────────────────────
def expiry_days(raw) -> int:
    """The chosen lifetime in days (default one year). ValueError for anything else."""
    if raw in (None, ''):
        return DEFAULT_EXPIRY_DAYS
    try:
        days = int(raw)
    except (TypeError, ValueError):
        raise ValueError('expiry must be a whole number of days')
    if not 1 <= days <= MAX_EXPIRY_DAYS:
        raise ValueError(f'expiry must be between 1 and {MAX_EXPIRY_DAYS} days')
    return days


def outside_best_practice(days: int) -> bool:
    return days > BEST_PRACTICE_MAX_DAYS


# ── lifecycle ────────────────────────────────────────────────────────────────────────────────────────
def lifecycle_actions(c: dict, now: datetime, api_on_since: datetime | None = None) -> list[str]:
    """What the periodic pass does for one client row, in order:
      'expire'        — past expires_at: disabled (reason expired)
      'disable'       — 90 days without a call: disabled (reason inactive)
      'warn_unused'   — 14 days without a call, not warned since the last call
      'warn_expiry'   — expires within 14 days, not warned for this token yet
    Days without a call count from the last call, or from when the token was issued if never used, and never from
    before the API was last switched on (api_on_since): time with the API off is no time a client could call."""
    if not c.get('enabled'):
        return []
    if c['expires_at'] <= now:
        return ['expire']
    out = []
    quiet_since = max(x for x in (c.get('last_used_at'), c.get('token_issued_at'), api_on_since) if x is not None)
    idle = now - quiet_since
    if idle >= timedelta(days=UNUSED_DISABLE_DAYS):
        return ['disable']
    if idle >= timedelta(days=UNUSED_WARN_DAYS):
        warned = c.get('warned_unused_at')
        if warned is None or warned < quiet_since:
            out.append('warn_unused')
    if c['expires_at'] - now <= timedelta(days=EXPIRY_WARN_DAYS):
        warned = c.get('warned_expiry_at')
        if warned is None or warned < c['token_issued_at']:
            out.append('warn_expiry')
    return out


def flag_level(approved_peak: int | None) -> int:
    """Calls a minute above which a minute counts as heavy for this client."""
    if approved_peak:
        return max(RATE_FLAG, int(approved_peak * APPROVED_MARGIN))
    return RATE_FLAG


def heavy_use(hours: list[tuple[datetime, int]], approved_peak: int | None, now: datetime) -> bool:
    """Regular heavy use: in at least FLAG_HOURS different hours of the last FLAG_WINDOW_DAYS days the busiest
    minute went over the flag level. hours: (hour, peak calls in one minute of that hour)."""
    level = flag_level(approved_peak)
    since = now - timedelta(days=FLAG_WINDOW_DAYS)
    return len({h for h, peak in hours if h >= since and peak > level}) >= FLAG_HOURS


# ── source addresses ─────────────────────────────────────────────────────────────────────────────────
def parse_allowlist(raw) -> list[str]:
    """CIDRs or single addresses, one per line or comma-separated, normalised. ValueError on a bad entry."""
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else re.split(r'[\s,]+', str(raw))
    out = []
    for item in items:
        item = str(item).strip()
        if not item:
            continue
        try:
            out.append(str(ipaddress.ip_network(item, strict=False)))
        except ValueError:
            raise ValueError(f'not an address or network: {item[:60]}')
    if len(out) > 50:
        raise ValueError('at most 50 addresses or networks')
    return sorted(set(out))


def ip_allowed(ip: str | None, allowlist) -> bool:
    if not allowlist:
        return True
    try:
        addr = ipaddress.ip_address((ip or '').strip())
    except ValueError:
        return False
    for net in allowlist:
        try:
            if addr in ipaddress.ip_network(net, strict=False):
                return True
        except ValueError:
            continue
    return False
