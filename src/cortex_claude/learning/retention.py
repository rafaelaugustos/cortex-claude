"""Disuse reduces ranking, then retires a memory before bounded, physical removal."""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from pathlib import Path

DAY = 86400
SOURCES = {'lesson': 'lessons', 'note': 'project_notes', 'task': 'work_items'}


@dataclass
class RetentionPolicy:
    enabled: bool = True
    idle_days: int = 90
    grace_days: int = 30
    half_life_days: int = 30

    @classmethod
    def load(cls, home: Path):
        path = home / 'config.json'
        raw = json.loads(path.read_text()).get('retention', {}) if path.exists() else {}
        if not isinstance(raw, dict):
            raise ValueError('retention must be an object')
        policy = cls()
        for key in ('enabled', 'idle_days', 'grace_days', 'half_life_days'):
            if key not in raw:
                continue
            value = raw[key]
            if (key == 'enabled' and type(value) is not bool) or (
                key != 'enabled' and (type(value) is not int or not 1 <= value <= 3650)
            ):
                raise ValueError(f'Invalid retention.{key}')
            setattr(policy, key, value)
        return policy


def strength(last_use: float, uses: int, now: float, half_life_days: int) -> float:
    days = max(0., now - last_use) / DAY
    return .25 + .75 * 2 ** (-days / (half_life_days * (1 + math.log1p(min(uses, 30)))))


def touch(conn, kind: str, ident: str, now: float | None = None) -> None:
    """Use changes retention, never confirmations. One strength increment per day."""
    now = time.time() if now is None else now
    conn.execute("""INSERT INTO memory_use(kind,id,last_used,uses) VALUES(?,?,?,1)
        ON CONFLICT(kind,id) DO UPDATE SET last_used=MAX(last_used,excluded.last_used),
        uses=uses+(CAST(last_used/86400 AS INTEGER)<CAST(excluded.last_used/86400 AS INTEGER)),
        dormant_at=NULL""", (kind, ident, now))


def maintain_learning(store, policy: RetentionPolicy, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    totals = {'retired': 0, 'purged': 0}
    if not policy.enabled:
        return totals
    conn = store.conn
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        for kind, table in SOURCES.items():
            # Explicit user rules and unresolved conflicts require a human decision.
            protected = (" AND x.explicit=0 AND NOT EXISTS (SELECT 1 FROM conflicts c WHERE "
                         "c.state='open' AND (c.left_id=x.id OR c.right_id=x.id))") if kind == 'lesson' else ''
            expiry = ("MAX(x.expires_at,COALESCE(u.last_used+14*86400,0))" if kind == 'task' else
                      "MAX(x.updated_at,COALESCE(u.last_used,0)) + (? + MIN(COALESCE(u.uses,0),10)*3)*86400")
            args = [] if kind == 'task' else [policy.idle_days]
            rows = conn.execute(f"""SELECT x.id,u.dormant_at FROM {table} x LEFT JOIN memory_use u
                ON u.kind=? AND u.id=x.id WHERE COALESCE(u.pinned,0)=0 {protected}
                AND {expiry}<=? AND (u.dormant_at IS NULL OR u.dormant_at<=?)
                ORDER BY x.updated_at,x.id LIMIT 500""", (kind, *args, now, now-policy.grace_days*DAY)).fetchall()
            for ident, dormant in rows:
                if dormant is None:
                    conn.execute("""INSERT INTO memory_use(kind,id,dormant_at) VALUES(?,?,?)
                        ON CONFLICT(kind,id) DO UPDATE SET dormant_at=excluded.dormant_at""", (kind, ident, now))
                    totals['retired'] += 1
                    continue
                if kind == 'lesson':
                    conn.execute('DELETE FROM lessons_fts WHERE lesson_id=?', (ident,))
                elif kind == 'task':
                    conn.execute('DELETE FROM automatic_checkpoints WHERE task_id=?', (ident,))
                    conn.execute('DELETE FROM task_deliveries WHERE task_id=?', (ident,))
                elif kind == 'note':
                    conn.execute('UPDATE project_profiles SET revision=revision+1 WHERE origin=(SELECT origin FROM project_notes WHERE id=?)', (ident,))
                conn.execute(f'DELETE FROM {table} WHERE id=?', (ident,))
                totals['purged'] += 1
    return totals


def maintain_archive(conn, policy: RetentionPolicy, now: float | None = None) -> dict:
    """Only delivered accesses refresh the clock. A first sweep starts a full grace period."""
    from cortex_claude.storage.memory_repo import MemoryRepository
    now = time.time() if now is None else now
    result = {'retired': 0, 'purged': 0}
    if not policy.enabled:
        return result
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        rows = conn.execute("""SELECT m.id,r.dormant_at FROM memories m LEFT JOIN archive_retention r ON r.memory_id=m.id
            WHERE COALESCE(r.pinned,0)=0 AND MAX(m.accessed_at,m.updated_at)/1000.0+(?+MIN(m.access_count,10)*3)*86400<=?
            AND (r.dormant_at IS NULL OR r.dormant_at<=?) ORDER BY m.accessed_at,m.id LIMIT 500""",
                            (policy.idle_days, now, now-policy.grace_days*DAY)).fetchall()
        clusters = set()
        repo = MemoryRepository()
        for ident, dormant in rows:
            if dormant is None:
                conn.execute("""INSERT INTO archive_retention(memory_id,dormant_at) VALUES(?,?)
                    ON CONFLICT(memory_id) DO UPDATE SET dormant_at=excluded.dormant_at""", (ident, now))
                result['retired'] += 1
            else:
                conn.execute('DELETE FROM facts WHERE source_memory_id=?', (ident,))
                cluster = repo.delete(conn, ident, commit=False)
                if cluster is not None:
                    clusters.add(cluster)
                result['purged'] += 1
        for cluster in clusters:
            vectors = repo.get_embeddings_for_cluster(conn, cluster)
            if vectors:
                import numpy as np
                centroid = np.mean(vectors, axis=0).astype(np.float32).tobytes()
                conn.execute('UPDATE clusters SET centroid=?,member_count=?,updated_at=? WHERE id=?',
                             (centroid, len(vectors), int(now*1000), cluster))
            else:
                conn.execute('DELETE FROM clusters WHERE id=?', (cluster,))
    return result


def status(conn) -> dict:
    return {row[0]: {'dormant': row[1], 'pinned': row[2]} for row in conn.execute(
        'SELECT kind,SUM(dormant_at IS NOT NULL),SUM(pinned) FROM memory_use GROUP BY kind')}


def maintain(home: Path) -> dict:
    from cortex_claude.learning.store import LearningStore
    from cortex_claude.storage.database import StorageManager

    policy = RetentionPolicy.load(home)
    if not policy.enabled:
        return {'retired': 0, 'purged': 0}
    with LearningStore(home) as store:
        counts = maintain_learning(store, policy)
    from cortex_claude.core.decay import recalculate_decay_scores
    from cortex_claude.server.config import CortexConfig
    config = CortexConfig.load(home)
    storage = StorageManager(home)
    try:
        for scope in storage.list_scopes():
            conn = storage.get_database(scope)
            result = maintain_archive(conn, policy)
            recalculate_decay_scores(conn, config.decay_lambda, config.decay_min_score)
            for key, value in result.items():
                counts[key] += value
            storage.close_all()
    finally:
        storage.close_all()
    return counts


def manage(home: Path, action: str, kind: str | None = None, ident: str | None = None,
           scope: str | None = None) -> dict:
    from dataclasses import asdict
    from cortex_claude.learning.store import LearningStore
    from cortex_claude.storage.database import StorageManager

    if action in {'status', 'list'}:
        counts, dormant = {}, []
        with LearningStore(home) as store:
            counts.update(status(store.conn))
            if action == 'list':
                dormant.extend(dict(row) for row in store.conn.execute(
                    'SELECT kind,id,dormant_at FROM memory_use WHERE dormant_at IS NOT NULL ORDER BY dormant_at,id'))
        storage = StorageManager(home)
        try:
            archive = {'dormant': 0, 'pinned': 0}
            for name in storage.list_scopes():
                conn = storage.get_database(name)
                numbers = conn.execute('SELECT COUNT(dormant_at),COALESCE(SUM(pinned),0) FROM archive_retention').fetchone()
                archive['dormant'] += numbers[0]
                archive['pinned'] += numbers[1]
                if action == 'list':
                    dormant.extend({'kind': 'archive', 'scope': name, 'id': row[0], 'dormant_at': row[1]}
                                   for row in conn.execute('SELECT memory_id,dormant_at FROM archive_retention WHERE dormant_at IS NOT NULL'))
                storage.close_all()
            counts['archive'] = archive
        finally:
            storage.close_all()
        return {'policy': asdict(RetentionPolicy.load(home)), 'counts': counts,
                **({'items': dormant} if action == 'list' else {})}
    if action not in {'pin','unpin','revive'} or not ident:
        raise ValueError('Choose a memory ID and kind')
    if kind in SOURCES:
        with LearningStore(home) as store, store.conn:
            store.conn.execute('BEGIN IMMEDIATE')
            if not store.conn.execute(f'SELECT 1 FROM {SOURCES[kind]} WHERE id=?', (ident,)).fetchone():
                raise ValueError('Memory not found')
            touch(store.conn, kind, ident)
            if action != 'revive':
                store.conn.execute('UPDATE memory_use SET pinned=? WHERE kind=? AND id=?', (action == 'pin',kind,ident))
    elif kind == 'archive':
        storage = StorageManager(home)
        try:
            if scope not in storage.list_scopes():
                raise ValueError('Choose an existing archive scope')
            conn = storage.get_database(scope)
            with conn:
                if not conn.execute('UPDATE memories SET accessed_at=? WHERE id=?', (int(time.time()*1000),ident)).rowcount:
                    raise ValueError('Memory not found')
                conn.execute('INSERT OR IGNORE INTO archive_retention(memory_id) VALUES(?)', (ident,))
                conn.execute('UPDATE archive_retention SET dormant_at=NULL WHERE memory_id=?', (ident,))
                if action != 'revive':
                    conn.execute('UPDATE archive_retention SET pinned=? WHERE memory_id=?', (action=='pin',ident))
        finally:
            storage.close_all()
    else:
        raise ValueError('Choose archive, lesson, note or task')
    return {'action': action, 'kind': kind, 'id': ident}


def cli(args: list[str]) -> None:
    import argparse
    import os
    parser = argparse.ArgumentParser(prog='cortex-claude retention')
    subs = parser.add_subparsers(dest='action', required=True)
    for name in ('status','list','pin','unpin','revive'):
        cmd = subs.add_parser(name)
        if name not in ('status','list'):
            cmd.add_argument('kind', choices=['lesson','note','task','archive'])
            cmd.add_argument('id')
            cmd.add_argument('--scope', default='global', help='archive scope')
    opts = vars(parser.parse_args(args))
    home = Path(os.environ.get('CORTEX_HOME', '~/.cortex-claude')).expanduser()
    try:
        print(json.dumps(manage(home, opts['action'], opts.get('kind'), opts.get('id'), opts.get('scope')), indent=2))
    except ValueError as error:
        parser.error(str(error))
