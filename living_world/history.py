"""Canonical append-only history commitments, independent of flush cadence."""
import hashlib

from .engine import canonical

EMPTY = '0' * 64
BATCH = {'events': 128, 'samples': 64}
KEEP = {'events': 30, 'samples': 60}


def extend(summary, records):
    result = dict(summary)
    for record in records:
        result['sha256'] = hashlib.sha256(bytes.fromhex(result['sha256']) + canonical(record)).hexdigest()
        result['count'] += 1
    return result


def empty():
    return {kind: {'count': 0, 'sha256': EMPTY} for kind in BATCH}
