from __future__ import annotations

import json
import sqlite3
import time

import numpy as np

from cortex_claude.models.memory import Memory


class MemoryRepository:
    def save(
        self,
        conn: sqlite3.Connection,
        memory: Memory,
        embedding: np.ndarray,
        commit: bool = True,
    ) -> str:
        conn.execute(
            """
            INSERT INTO memories (id, content, summary, tags, scope, created_at, updated_at, accessed_at, access_count, decay_score)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                memory.id,
                memory.content,
                memory.summary,
                json.dumps(memory.tags),
                memory.scope,
                memory.created_at,
                memory.updated_at,
                memory.accessed_at,
                memory.access_count,
                memory.decay_score,
            ),
        )

        embedding_blob = embedding.astype(np.float32).tobytes()
        conn.execute(
            "INSERT INTO memory_vectors (id, embedding) VALUES (?, ?)",
            (memory.id, embedding_blob),
        )

        if commit:
            conn.commit()
        return memory.id

    def get(self, conn: sqlite3.Connection, memory_id: str) -> Memory | None:
        row = conn.execute(
            "SELECT * FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()

        if row is None:
            return None

        return Memory(
            id=row["id"],
            content=row["content"],
            summary=row["summary"],
            tags=json.loads(row["tags"]),
            scope=row["scope"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            accessed_at=row["accessed_at"],
            access_count=row["access_count"],
            decay_score=row["decay_score"],
        )

    def search_by_vector(
        self,
        conn: sqlite3.Connection,
        embedding: np.ndarray,
        limit: int = 10, *, active_only: bool = False,
    ) -> list[tuple[str, float]]:
        embedding_blob = embedding.astype(np.float32).tobytes()
        active_ids = (" AND id IN (SELECT m.id FROM memories m LEFT JOIN archive_retention r "
                      "ON r.memory_id=m.id WHERE r.dormant_at IS NULL)") if active_only else ""
        rows = conn.execute(
            f"""
            SELECT id, distance
            FROM memory_vectors
            WHERE embedding MATCH ? {active_ids}
            ORDER BY distance
            LIMIT ?
            """,
            (embedding_blob, limit),
        ).fetchall()

        return [(row[0], 1.0 - (row[1] ** 2) / 2.0) for row in rows]

    def update_accessed(self, conn: sqlite3.Connection, memory_id: str) -> None:
        self.touch_delivered(conn, [memory_id])

    def touch_delivered(self, conn: sqlite3.Connection, memory_ids) -> None:
        now = int(time.time() * 1000)
        ids = [(ident,) for ident in set(memory_ids) if ident]
        with conn:
            conn.executemany("UPDATE memories SET accessed_at=?, access_count=access_count+1 WHERE id=?",
                             [(now, ident) for (ident,) in ids])
            conn.executemany("UPDATE archive_retention SET dormant_at=NULL WHERE memory_id=?", ids)

    def delete(self, conn: sqlite3.Connection, memory_id: str, commit: bool = True) -> int | None:
        """Delete a memory and its vector. Returns the cluster_id it belonged
        to (if any) so callers can update cluster bookkeeping (member_count)."""
        row = conn.execute(
            "SELECT cluster_id FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()
        cluster_id = row[0] if row else None

        conn.execute("DELETE FROM memory_vectors WHERE id = ?", (memory_id,))
        conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
        if commit:
            conn.commit()
        return cluster_id

    def search_fts(
        self,
        conn: sqlite3.Connection,
        query: str,
        limit: int = 10, *, active_only: bool = False,
    ) -> list[str]:
        eligible = (" AND NOT EXISTS (SELECT 1 FROM archive_retention r WHERE r.memory_id=m.id "
                    "AND r.dormant_at IS NOT NULL)") if active_only else ""
        try:
            rows = conn.execute(
                f"""
                SELECT m.id
                FROM memories_fts f
                JOIN memories m ON m.rowid = f.rowid
                WHERE memories_fts MATCH ? {eligible}
                ORDER BY rank
                LIMIT ?
                """,
                (query, limit),
            ).fetchall()
            return [row[0] for row in rows]
        except Exception:
            return []

    def search_by_query(
        self,
        conn: sqlite3.Connection,
        query: str,
        limit: int = 10,
    ) -> list[Memory]:
        ids = self.search_fts(conn, query, limit)
        memories = []
        for mid in ids:
            m = self.get(conn, mid)
            if m:
                memories.append(m)
        return memories

    def count(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT COUNT(*) FROM memories").fetchone()
        return row[0]

    def get_all_ids(self, conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute("SELECT id FROM memories").fetchall()
        return [row[0] for row in rows]

    def iter_with_embeddings(
        self,
        conn: sqlite3.Connection,
        unclustered_only: bool = False,
    ) -> list[tuple[str, np.ndarray]]:
        if unclustered_only:
            sql = """
                SELECT m.id, v.embedding
                FROM memories m
                JOIN memory_vectors v ON v.id = m.id
                WHERE m.cluster_id IS NULL
                ORDER BY m.created_at ASC
            """
        else:
            sql = """
                SELECT m.id, v.embedding
                FROM memories m
                JOIN memory_vectors v ON v.id = m.id
                ORDER BY m.created_at ASC
            """
        out: list[tuple[str, np.ndarray]] = []
        for row in conn.execute(sql).fetchall():
            arr = np.frombuffer(row[1], dtype=np.float32)
            out.append((row[0], arr))
        return out

    def set_cluster(
        self,
        conn: sqlite3.Connection,
        memory_id: str,
        cluster_id: int | None,
    ) -> None:
        conn.execute(
            "UPDATE memories SET cluster_id = ? WHERE id = ?",
            (cluster_id, memory_id),
        )

    def set_cluster_batch(
        self,
        conn: sqlite3.Connection,
        assignments: list[tuple[str, int | None]],
    ) -> None:
        if not assignments:
            return
        conn.executemany(
            "UPDATE memories SET cluster_id = ? WHERE id = ?",
            [(cid, mid) for mid, cid in assignments],
        )
        conn.commit()

    def iter_clustered_with_embeddings(
        self, conn: sqlite3.Connection, scope: str
    ) -> list[tuple[str, np.ndarray, int]]:
        """Yield (memory_id, embedding, cluster_id) for every already-clustered
        memory in scope — used by reassignment to evaluate current fit
        against other clusters."""
        rows = conn.execute(
            """
            SELECT m.id, v.embedding, m.cluster_id
            FROM memories m
            JOIN memory_vectors v ON v.id = m.id
            WHERE m.scope = ? AND m.cluster_id IS NOT NULL
            ORDER BY m.created_at ASC
            """,
            (scope,),
        ).fetchall()
        return [
            (row[0], np.frombuffer(row[1], dtype=np.float32), row[2]) for row in rows
        ]

    def get_embeddings_for_cluster(
        self, conn: sqlite3.Connection, cluster_id: int
    ) -> list[np.ndarray]:
        rows = conn.execute(
            """
            SELECT v.embedding
            FROM memories m
            JOIN memory_vectors v ON v.id = m.id
            WHERE m.cluster_id = ?
            """,
            (cluster_id,),
        ).fetchall()
        return [np.frombuffer(row[0], dtype=np.float32) for row in rows]

    def get_cluster_id(self, conn: sqlite3.Connection, memory_id: str) -> int | None:
        row = conn.execute(
            "SELECT cluster_id FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()
        if row is None:
            return None
        return row[0]
