"""Durable event inbox. Commit the effect before recording its receipt."""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from pathlib import Path
from typing import Callable

from cortex_claude.reliability.files import lock, state
from cortex_claude.reliability.queue_db import connect, import_files, insert_job, legacy_paths, legacy_receipt


def enqueue(home: Path, kind: str, payload: dict, identity: str | None = None) -> str:
    ident = hashlib.sha256((identity or uuid.uuid4().hex).encode()).hexdigest()
    root = home / 'recovery'
    with connect(home) as conn, lock(root / 'inbox.lock'), conn:
        conn.execute('BEGIN IMMEDIATE')
        if (conn.execute('SELECT 1 FROM receipts WHERE id=?', (bytes.fromhex(ident),)).fetchone()
                or legacy_receipt(home, ident)
                or (root / 'pending' / (ident + '.json')).is_file()):
            return ident
        insert_job(conn, {'id': ident, 'kind': kind, 'payload': payload, 'created_at': time.time(),
                          'attempts': 0, 'next_attempt': 0, 'error': None})
    state(home, last_queued_at=time.time())
    return ident


def _coalesce(conn) -> int:
    """Keep the last identical source refresh within each ordered reconciliation batch.

    First-time project scans and user writes are barriers. Every original job remains
    durable until the selected handler succeeds, including across crashes and retries.
    """
    latest = {}
    group = None
    merged = 0
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        rows = conn.execute("""SELECT id,group_key,payload,attempts FROM jobs
            WHERE kind='daemon' AND covered_by IS NULL ORDER BY group_key,created_at DESC,id DESC""").fetchall()
        for row in rows:
            if group != row['group_key']:
                group = row['group_key']
                latest.clear()
            if row['attempts'] or json.loads(row['payload']).get('action') not in {'index_code', 'refresh_project'}:
                latest.clear()
                continue
            canonical = latest.setdefault(row['payload'], row['id'])
            if canonical != row['id']:
                conn.execute('UPDATE jobs SET covered_by=? WHERE id=? OR covered_by=?', (canonical,row['id'],row['id']))
                merged += 1
    return merged


def migrate(home: Path) -> dict:
    with connect(home) as conn, lock(home / 'recovery' / 'worker.lock'):
        imported = {source: import_files(home, conn, source) for source in ('receipts','pending')}
        return {**imported, 'coalesced': _coalesce(conn)}


def acknowledged(home: Path, ident: str) -> bool:
    with connect(home) as conn:
        return bool(conn.execute('SELECT 1 FROM receipts WHERE id=?', (bytes.fromhex(ident),)).fetchone()
                    or legacy_receipt(home, ident))


def _job(row) -> dict:
    return {'id': row['id'], 'kind': row['kind'], 'payload': json.loads(row['payload']),
            'created_at': row['created_at'], 'attempts': row['attempts'],
            'next_attempt': row['next_attempt'], 'error': row['error']}


def pending(home: Path) -> list[dict]:
    if next(legacy_paths(home / 'recovery' / 'pending'), None) is not None:
        migrate(home)
    with connect(home) as conn:
        return [_job(r) for r in conn.execute('SELECT * FROM jobs ORDER BY created_at,id')]


def stats(home: Path) -> dict:
    with connect(home) as conn:
        counts = conn.execute('SELECT COUNT(*),COUNT(error),MIN(created_at),COUNT(covered_by) FROM jobs').fetchone()
        items = conn.execute('SELECT id,kind,attempts,error,created_at,next_attempt FROM jobs ORDER BY created_at,id LIMIT 25')
        return {'pending': counts[0], 'failures': counts[1], 'oldest_at': counts[2], 'coalesced': counts[3],
                'items': [dict(row) for row in items],
                'receipts': conn.execute('SELECT COUNT(*) FROM receipts').fetchone()[0],
                'import_pending': next(legacy_paths(home / 'recovery' / 'pending'), None) is not None,
                'quarantined': conn.execute('SELECT COUNT(*) FROM invalid_files').fetchone()[0]}


def drain(home: Path, handler: Callable[[dict], None], *, limit: int = 20,
          seconds: float = 2, kinds: set[str] | None = None) -> dict:
    count, errors, started = 0, 0, time.monotonic()
    try:
        with lock(home / 'recovery' / 'worker.lock', blocking=False), connect(home) as conn:
            # Import old pending work in bounded batches before allowing newer jobs to overtake it.
            if import_files(home, conn, 'pending', 128) == 128:
                return {'processed': 0, 'errors': 0, 'importing': True}
            kind_filter = ''
            params = []
            if kinds is not None:
                kind_filter = ' AND j.kind IN (' + ','.join('?' for _ in kinds) + ')'
                params = sorted(kinds)
            query = """SELECT j.* FROM jobs j WHERE j.kind!='invalid' AND j.covered_by IS NULL AND j.next_attempt<=?""" + kind_filter + """
                AND NOT EXISTS (SELECT 1 FROM jobs older WHERE older.covered_by IS NULL AND older.kind=j.kind AND older.group_key=j.group_key
                    AND (older.created_at,older.id)<(j.created_at,j.id))
                ORDER BY j.created_at,j.id LIMIT 1"""
            while count + errors < limit and time.monotonic() - started < seconds:
                row = conn.execute(query, [time.time(), *params]).fetchone()
                if row is None:
                    break
                job = _job(row)
                ident = job['id']
                try:
                    if not legacy_receipt(home, ident):
                        handler(job)
                except Exception as error:
                    attempts = job['attempts'] + 1
                    with conn:
                        conn.execute('UPDATE jobs SET attempts=?,next_attempt=?,error=? WHERE id=?',
                                     (attempts, time.time()+min(300, 2**min(attempts, 9)), type(error).__name__, ident))
                    state(home, last_error={'kind': job['kind'], 'type': type(error).__name__, 'at': time.time()})
                    errors += 1
                else:
                    with conn:
                        completed = time.time()
                        ids = [ident, *(r[0] for r in conn.execute('SELECT id FROM jobs WHERE covered_by=?',(ident,)))]
                        conn.executemany('INSERT OR IGNORE INTO receipts VALUES (?,?)', [(bytes.fromhex(i),completed) for i in ids])
                        conn.execute('DELETE FROM jobs WHERE id=? OR covered_by=?', (ident,ident))
                    count += 1
            if count:
                state(home, last_applied_at=time.time())
            if kinds is None and conn.execute("SELECT 1 FROM jobs WHERE kind='invalid' LIMIT 1").fetchone():
                errors += 1
    except BlockingIOError:
        return {'processed': 0, 'errors': 0, 'busy': True}
    return {'processed': count, 'errors': errors}


def retry(home: Path) -> dict:
    migrate(home)
    with connect(home) as conn, conn:
        count = conn.execute("UPDATE jobs SET next_attempt=0 WHERE kind!='invalid' AND next_attempt>0").rowcount
    return {'scheduled': count}


def prune_receipts(home: Path) -> None:
    migrate(home)
    with connect(home) as conn, conn:
        conn.execute('DELETE FROM receipts WHERE completed_at<?', (time.time()-30*86400,))
