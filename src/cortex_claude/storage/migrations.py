from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 10

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    summary TEXT,
    tags TEXT DEFAULT '[]',
    scope TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    accessed_at INTEGER NOT NULL,
    access_count INTEGER DEFAULT 0,
    decay_score REAL DEFAULT 1.0,
    cluster_id INTEGER
);

CREATE INDEX IF NOT EXISTS idx_memories_scope ON memories(scope);
CREATE INDEX IF NOT EXISTS idx_memories_accessed ON memories(accessed_at);
CREATE INDEX IF NOT EXISTS idx_memories_decay ON memories(decay_score);
CREATE INDEX IF NOT EXISTS idx_memories_cluster ON memories(scope, cluster_id);

CREATE TABLE IF NOT EXISTS clusters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    label TEXT,
    centroid BLOB,
    member_count INTEGER DEFAULT 0,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_clusters_scope ON clusters(scope);

CREATE TABLE IF NOT EXISTS facts (
    id TEXT PRIMARY KEY,
    subject TEXT NOT NULL,
    relation TEXT NOT NULL,
    object TEXT NOT NULL,
    confidence REAL DEFAULT 1.0,
    source_memory_id TEXT,
    scope TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    temporal TEXT,
    access_count INTEGER DEFAULT 0,
    FOREIGN KEY (source_memory_id) REFERENCES memories(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_facts_subject ON facts(subject);
CREATE INDEX IF NOT EXISTS idx_facts_object ON facts(object);
CREATE INDEX IF NOT EXISTS idx_facts_relation ON facts(relation);
CREATE INDEX IF NOT EXISTS idx_facts_subject_relation ON facts(subject, relation);
CREATE INDEX IF NOT EXISTS idx_facts_source ON facts(source_memory_id);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content,
    summary,
    tags,
    content='memories',
    content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, summary, tags)
    VALUES (new.rowid, new.content, new.summary, new.tags);
END;

CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, summary, tags)
    VALUES ('delete', old.rowid, old.content, old.summary, old.tags);
END;

CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, summary, tags)
    VALUES ('delete', old.rowid, old.content, old.summary, old.tags);
    INSERT INTO memories_fts(rowid, content, summary, tags)
    VALUES (new.rowid, new.content, new.summary, new.tags);
END;
"""


def _vector_table_sql(dim: int) -> str:
    return f"""
CREATE VIRTUAL TABLE IF NOT EXISTS memory_vectors USING vec0(
    id TEXT PRIMARY KEY,
    embedding float[{dim}]
);
"""


def initialize_schema(conn: sqlite3.Connection, embedding_dim: int = 384) -> None:
    cursor = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
    )
    row = cursor.fetchone()

    if row is not None:
        version = conn.execute("SELECT version FROM schema_version").fetchone()
        current = version[0] if version else 0
        if current < 2:
            _migrate_to_v2(conn)
        if current < 3:
            _migrate_to_v3(conn, embedding_dim)
        if current < 4:
            _migrate_to_v4(conn)
        if current < 5:
            _migrate_to_v5(conn)
        if current < 6:
            _migrate_to_v6(conn)
        if current < 7:
            _migrate_to_v7(conn)
        if current < 8:
            _migrate_to_v8(conn)
        if current < 9:
            _migrate_to_v9(conn)
        if current < 10:
            _migrate_to_v10(conn)
        return

    conn.executescript(SCHEMA_SQL)
    conn.execute(_vector_table_sql(embedding_dim))
    conn.executescript(FTS_SQL)
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('embedding_dim', ?)",
        (str(embedding_dim),),
    )
    conn.execute("INSERT INTO schema_version (version) VALUES (8)")
    conn.commit()
    _migrate_to_v9(conn)
    _migrate_to_v10(conn)


def _migrate_to_v2(conn: sqlite3.Connection) -> None:
    fts_exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='memories_fts'"
    ).fetchone()

    if not fts_exists:
        conn.executescript(FTS_SQL)
        conn.execute(
            """
            INSERT INTO memories_fts(rowid, content, summary, tags)
            SELECT rowid, content, summary, tags FROM memories
            """
        )

    conn.execute("UPDATE schema_version SET version = 2")
    conn.commit()


def _migrate_to_v3(conn: sqlite3.Connection, embedding_dim: int) -> None:
    meta_exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'"
    ).fetchone()

    if not meta_exists:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")

    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('embedding_dim', ?)",
        (str(embedding_dim),),
    )
    conn.execute("UPDATE schema_version SET version = 3")
    conn.commit()


def _migrate_to_v4(conn: sqlite3.Connection) -> None:
    columns = [row[1] for row in conn.execute("PRAGMA table_info(facts)").fetchall()]
    if "temporal" not in columns:
        conn.execute("ALTER TABLE facts ADD COLUMN temporal TEXT")

    conn.execute("UPDATE schema_version SET version = 4")
    conn.commit()


def _migrate_to_v5(conn: sqlite3.Connection) -> None:
    columns = [row[1] for row in conn.execute("PRAGMA table_info(facts)").fetchall()]
    if "access_count" not in columns:
        conn.execute("ALTER TABLE facts ADD COLUMN access_count INTEGER DEFAULT 0")

    conn.execute("UPDATE schema_version SET version = 5")
    conn.commit()


def _migrate_to_v7(conn: sqlite3.Connection) -> None:
    """Allow facts.source_memory_id to be NULL (for code-graph facts that
    aren't extracted from a memory). SQLite can't drop NOT NULL in place, so
    we rebuild the table preserving data."""
    columns = conn.execute("PRAGMA table_info(facts)").fetchall()
    source_col = next((c for c in columns if c[1] == "source_memory_id"), None)
    if source_col is None or source_col[3] == 0:
        # column already nullable (notnull=0)
        conn.execute("UPDATE schema_version SET version = 7")
        conn.commit()
        return

    conn.execute("PRAGMA foreign_keys=OFF")
    conn.executescript(
        """
        CREATE TABLE facts_new (
            id TEXT PRIMARY KEY,
            subject TEXT NOT NULL,
            relation TEXT NOT NULL,
            object TEXT NOT NULL,
            confidence REAL DEFAULT 1.0,
            source_memory_id TEXT,
            scope TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            temporal TEXT,
            access_count INTEGER DEFAULT 0,
            FOREIGN KEY (source_memory_id) REFERENCES memories(id) ON DELETE CASCADE
        );

        INSERT INTO facts_new (id, subject, relation, object, confidence,
                               source_memory_id, scope, created_at, temporal, access_count)
        SELECT id, subject, relation, object, confidence,
               source_memory_id, scope, created_at, temporal, access_count
        FROM facts;

        DROP TABLE facts;
        ALTER TABLE facts_new RENAME TO facts;

        CREATE INDEX IF NOT EXISTS idx_facts_subject ON facts(subject);
        CREATE INDEX IF NOT EXISTS idx_facts_object ON facts(object);
        CREATE INDEX IF NOT EXISTS idx_facts_relation ON facts(relation);
        CREATE INDEX IF NOT EXISTS idx_facts_subject_relation ON facts(subject, relation);
        """
    )
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("UPDATE schema_version SET version = 7")
    conn.commit()


def _migrate_to_v6(conn: sqlite3.Connection) -> None:
    columns = [row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()]
    if "cluster_id" not in columns:
        conn.execute("ALTER TABLE memories ADD COLUMN cluster_id INTEGER")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_cluster ON memories(scope, cluster_id)"
    )

    clusters_exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='clusters'"
    ).fetchone()

    if not clusters_exists:
        conn.execute(
            """
            CREATE TABLE clusters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                label TEXT,
                centroid BLOB,
                member_count INTEGER DEFAULT 0,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX idx_clusters_scope ON clusters(scope)")

    conn.execute("UPDATE schema_version SET version = 6")
    conn.commit()


def _migrate_to_v8(conn: sqlite3.Connection) -> None:
    """Index facts by source memory. The cluster sub-graph query and
    FactRepository.search_by_memories both join on this column."""
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_facts_source ON facts(source_memory_id)"
    )
    conn.execute("UPDATE schema_version SET version = 8")
    conn.commit()


def _migrate_to_v9(conn: sqlite3.Connection) -> None:
    """Move old tool dumps to a recoverable history outside retrieval indexes.

    Preserve the complete memory, extracted facts and vector. Only explicitly
    tagged auto-capture transcripts qualify; curated commands are untouched.
    """
    from cortex_claude.capture.quality import execution_dump
    conn.create_function("cortex_execution_dump", 2, execution_dump, deterministic=True)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS execution_history AS SELECT * FROM memories WHERE 0")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_execution_history_id ON execution_history(id)")
        conn.execute("CREATE TABLE IF NOT EXISTS execution_facts AS SELECT * FROM facts WHERE 0")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_execution_facts_id ON execution_facts(id)")
        conn.execute("CREATE TABLE IF NOT EXISTS execution_vectors (id TEXT PRIMARY KEY, embedding BLOB NOT NULL)")
        conn.execute("CREATE TEMP TABLE cortex_noise_ids AS SELECT id,cluster_id FROM memories WHERE cortex_execution_dump(content,tags)=1")
        conn.execute("INSERT INTO execution_history SELECT * FROM memories WHERE id IN (SELECT id FROM cortex_noise_ids)")
        conn.execute("INSERT INTO execution_facts SELECT * FROM facts WHERE source_memory_id IN (SELECT id FROM cortex_noise_ids)")
        conn.execute("INSERT INTO execution_vectors SELECT id,embedding FROM memory_vectors WHERE id IN (SELECT id FROM cortex_noise_ids)")
        conn.execute("DELETE FROM memory_vectors WHERE id IN (SELECT id FROM cortex_noise_ids)")
        conn.execute("DELETE FROM facts WHERE source_memory_id IN (SELECT id FROM cortex_noise_ids)")
        conn.execute("DELETE FROM memories WHERE id IN (SELECT id FROM cortex_noise_ids)")
        # Mixed clusters must be rebuilt using only meaningful memories.
        conn.execute("UPDATE memories SET cluster_id=NULL WHERE cluster_id IN (SELECT cluster_id FROM cortex_noise_ids)")
        conn.execute("DELETE FROM clusters WHERE id IN (SELECT cluster_id FROM cortex_noise_ids)")
        conn.execute("DROP TABLE cortex_noise_ids")
        conn.execute("UPDATE schema_version SET version=9")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _migrate_to_v10(conn: sqlite3.Connection) -> None:
    """Index substring queries without copying the facts' text into another table."""
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute('SELECT version FROM schema_version').fetchone()[0] >= 10:
            return
        conn.execute('CREATE INDEX IF NOT EXISTS facts_identity ON facts(scope,lower(subject),lower(relation),lower(object))')
        conn.execute('CREATE TABLE IF NOT EXISTS archive_retention(memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE, dormant_at REAL, pinned INTEGER NOT NULL DEFAULT 0)')
        try:
            conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(subject,object,
                            content='facts',content_rowid='rowid',tokenize='trigram',detail=none)""")
        except sqlite3.OperationalError as error:
            if 'no such tokenizer' not in str(error).lower():
                raise
        else:
            conn.execute("""CREATE TRIGGER IF NOT EXISTS facts_fts_insert AFTER INSERT ON facts BEGIN
                INSERT INTO facts_fts(rowid,subject,object) VALUES(new.rowid,new.subject,new.object); END""")
            conn.execute("""CREATE TRIGGER IF NOT EXISTS facts_fts_delete AFTER DELETE ON facts BEGIN
                INSERT INTO facts_fts(facts_fts,rowid,subject,object) VALUES('delete',old.rowid,old.subject,old.object); END""")
            conn.execute("""CREATE TRIGGER IF NOT EXISTS facts_fts_update AFTER UPDATE OF subject,object ON facts BEGIN
                INSERT INTO facts_fts(facts_fts,rowid,subject,object) VALUES('delete',old.rowid,old.subject,old.object);
                INSERT INTO facts_fts(rowid,subject,object) VALUES(new.rowid,new.subject,new.object); END""")
            conn.execute("INSERT INTO facts_fts(facts_fts) VALUES('rebuild')")
        conn.execute('UPDATE schema_version SET version=10')
