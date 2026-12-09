"""SQLite storage and restartable import of the original file-backed inbox."""
from __future__ import annotations

import itertools
import json
import math
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from cortex_claude.reliability.files import lock


@contextmanager
def connect(home: Path):
    root = home / 'recovery'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(root / 'queue.db', timeout=5)
    try:
        conn.row_factory = sqlite3.Row
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        if version not in (0, 1):
            raise ValueError('Unsupported recovery queue version')
        if not version:
            with lock(root / 'queue-init.lock'):
                conn.execute('PRAGMA journal_mode=WAL')
                conn.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE IF NOT EXISTS jobs(
                        id TEXT PRIMARY KEY, kind TEXT NOT NULL, group_key TEXT NOT NULL,
                        payload TEXT NOT NULL, created_at REAL NOT NULL, attempts INTEGER NOT NULL,
                        next_attempt REAL NOT NULL, error TEXT, covered_by TEXT);
                    CREATE INDEX IF NOT EXISTS jobs_covered ON jobs(covered_by);
                    CREATE INDEX IF NOT EXISTS jobs_order ON jobs(created_at,id);
                    CREATE INDEX IF NOT EXISTS jobs_kind_order ON jobs(kind,created_at,id);
                    CREATE INDEX IF NOT EXISTS jobs_group_order ON jobs(kind,group_key,created_at,id);
                    CREATE TABLE IF NOT EXISTS receipts(
                        id BLOB PRIMARY KEY, completed_at REAL NOT NULL) WITHOUT ROWID;
                    CREATE INDEX IF NOT EXISTS receipts_expiry ON receipts(completed_at);
                    CREATE TABLE IF NOT EXISTS invalid_files(
                        source TEXT NOT NULL, name TEXT NOT NULL, raw BLOB NOT NULL,
                        PRIMARY KEY(source,name)) WITHOUT ROWID;
                    PRAGMA user_version=1;
                    COMMIT;
                """)
        conn.execute('PRAGMA synchronous=FULL')
        yield conn
    finally:
        conn.close()


def insert_job(conn, job: dict) -> None:
    payload = job['payload']
    data = payload.get('data', payload)
    group = data.get('session_id', data.get('cwd', ''))
    if not isinstance(group, str) or not isinstance(job['kind'], str):
        raise ValueError('Invalid job group or kind')
    conn.execute('INSERT OR IGNORE INTO jobs(id,kind,group_key,payload,created_at,attempts,next_attempt,error) VALUES (?,?,?,?,?,?,?,?)',
                 (job['id'], job['kind'], group, json.dumps(payload, ensure_ascii=False, sort_keys=True),
                  job['created_at'], job['attempts'], job['next_attempt'], job['error']))


def _import_one(conn, source: str, path: Path, raw: bytes) -> None:
    ident = path.stem
    try:
        key = bytes.fromhex(ident)
        if len(key) != 32 or key.hex() != ident:
            raise ValueError('Invalid ID')
        value = json.loads(raw)
        if not isinstance(value, dict) or value.get('id') != ident:
            raise ValueError('Invalid record')
        if source == 'receipts':
            when = value['completed_at']
            if type(when) not in (int, float) or not math.isfinite(when) or when < 0:
                raise ValueError('Invalid receipt timestamp')
            conn.execute('INSERT OR IGNORE INTO receipts VALUES (?,?)', (key, when))
            conn.execute('DELETE FROM jobs WHERE id=?', (ident,))
        else:
            if not all(type(value[k]) in (int, float) and math.isfinite(value[k]) and value[k] >= 0
                       for k in ('created_at', 'attempts', 'next_attempt')):
                raise ValueError('Invalid job timestamp')
            if type(value['attempts']) is not int or not isinstance(value['payload'], dict):
                raise ValueError('Invalid job')
            if value['error'] is not None and not isinstance(value['error'], str):
                raise ValueError('Invalid job error')
            if not conn.execute('SELECT 1 FROM receipts WHERE id=?', (key,)).fetchone():
                insert_job(conn, value)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        # Keep original bytes available for inspection and in verified backups.
        conn.execute('INSERT OR IGNORE INTO invalid_files VALUES (?,?,?)', (source, path.name, raw))
        if source == 'pending':
            insert_job(conn, {'id': ident, 'kind': 'invalid', 'payload': {}, 'created_at': path.stat().st_mtime,
                              'attempts': 0, 'next_attempt': 0, 'error': 'InvalidJob'})


def legacy_receipt(home: Path, ident: str) -> bool:
    path = home / 'recovery' / 'receipts' / (ident + '.json')
    try:
        record = json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError):
        return False
    if not isinstance(record, dict) or record.get('id') != ident:
        return False
    stamp = record.get('completed_at')
    return type(stamp) in (int, float) and math.isfinite(stamp) and stamp >= 0


def legacy_paths(directory: Path):
    if directory.is_dir():
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.endswith('.json') and entry.is_file(follow_symlinks=False):
                    yield Path(entry.path)


def import_files(home: Path, conn, source: str, limit: int | None = None) -> int:
    """Caller holds worker.lock. Only unlink a batch after its FULL-synchronous commit."""
    paths = itertools.islice(legacy_paths(home / 'recovery' / source), limit)
    imported = 0
    while batch := list(itertools.islice(paths, 512)):
        with lock(home / 'recovery' / 'inbox.lock'):
            with conn:
                for path in batch:
                    _import_one(conn, source, path, path.read_bytes())
            for path in batch:
                path.unlink(missing_ok=True)
        imported += len(batch)
    return imported
