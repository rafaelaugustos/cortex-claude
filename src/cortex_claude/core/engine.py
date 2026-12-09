from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np

from cortex_claude.core.decay import recalculate_decay_scores
from cortex_claude.core.privacy import is_fully_private, strip_private
from cortex_claude.core.scope_manager import ScopeManager
from cortex_claude.core.token_budget import TokenBudget
from cortex_claude.embeddings import EmbeddingEngine, count_tokens
from cortex_claude.facts import extract_facts
from cortex_claude.models.fact import Fact
from cortex_claude.models.memory import Memory, RecallItem, RecallResult, SaveResult
from cortex_claude.server.config import CortexConfig
from cortex_claude.storage import (
    ClusterRepository,
    FactRepository,
    MemoryRepository,
    StorageManager,
)
from cortex_claude.summarizer import summarize


@dataclass
class ForgetResult:
    deleted: list[str]
    deleted_by_scope: dict[str, list[str]]
    dry_run: bool


@dataclass
class StatusResult:
    scopes: list[dict]
    total_memories: int
    total_facts: int
    total_size_bytes: int


class CortexEngine:
    def __init__(self, base_path: Path | None = None, config: CortexConfig | None = None):
        self._config = config or CortexConfig.load(base_path)
        self._base_path = self._config.base_path
        self._embeddings = EmbeddingEngine(model_name=self._config.embedding_model)
        self._storage = StorageManager(self._base_path, embedding_dim=self._embeddings.dim)
        self._scope_manager = ScopeManager(self._base_path)
        from cortex_claude.learning.retention import RetentionPolicy
        self._retention = RetentionPolicy.load(self._base_path)
        self._memory_repo = MemoryRepository()
        self._fact_repo = FactRepository()
        self._cluster_repo = ClusterRepository()

    def get_scope_connection(self, scope: str):
        return self._storage.get_database(scope)

    def initialize(self) -> None:
        for scope in self._storage.list_scopes():
            conn = self._storage.get_database(scope)
            recalculate_decay_scores(
                conn,
                decay_lambda=self._config.decay_lambda,
                min_score=self._config.decay_min_score,
            )
            self._fact_repo.consolidate(conn)
            self._fact_repo.recalibrate(conn)

    async def save(
        self,
        content: str,
        tags: list[str] | None = None,
        scope: str | None = None,
        cwd: str = ".",
    ) -> SaveResult:
        if is_fully_private(content):
            return SaveResult(memory_id="", scope="", tokens_stored=0)

        content = strip_private(content)

        write_scope = scope or self._scope_manager.get_write_scope(cwd)
        conn = self._storage.get_database(write_scope)

        embedding = self._embeddings.embed(content)
        tokens = count_tokens(content)

        # Check top-3 nearest neighbors, not just the closest one: KNN
        # tie-breaking means a near-duplicate isn't always returned first.
        candidates = self._memory_repo.search_by_vector(conn, embedding, limit=3)
        dup_candidate = next(
            (c for c in candidates if c[1] >= self._config.dedup_similarity_threshold),
            None,
        )

        # Everything below is one logical unit of work (dedup merge, insert,
        # fact extraction/contradiction handling) — run it as a single
        # transaction so a crash or exception midway can't leave a memory
        # persisted without its facts, or facts penalized without the new
        # memory actually saved. Every repo call below passes commit=False;
        # we commit once at the end (or roll back on any exception).
        try:
            existing_memory = None
            pinned = False
            if dup_candidate:
                existing_memory = self._memory_repo.get(conn, dup_candidate[0])
                if existing_memory:
                    protection = conn.execute("SELECT pinned FROM archive_retention WHERE memory_id=?", (existing_memory.id,)).fetchone()
                    pinned = bool(protection and protection[0])
                    merged = f"{existing_memory.content}\n\n{content}"
                    self._fact_repo.delete_by_memory(conn, existing_memory.id, commit=False)
                    self._memory_repo.delete(conn, existing_memory.id, commit=False)
                    content = merged
                    embedding = self._embeddings.embed(content)
                    tokens = count_tokens(content)

            summary = summarize(content) if tokens > 50 else None

            memory = Memory(
                content=content,
                summary=summary,
                tags=tags or [],
                scope=write_scope,
            )

            if existing_memory:
                memory.access_count = existing_memory.access_count
            self._memory_repo.save(conn, memory, embedding, commit=False)
            if pinned:
                conn.execute("INSERT INTO archive_retention(memory_id,pinned) VALUES (?,1)", (memory.id,))

            facts = extract_facts(
                content,
                min_confidence=self._config.fact_min_confidence,
                claude_fallback=self._config.fact_claude_fallback,
                claude_confidence_threshold=self._config.fact_claude_confidence_threshold,
            )
            for fact in facts:
                fact.source_memory_id = memory.id
                fact.scope = write_scope
            if facts:
                for fact in facts:
                    contradictions = self._fact_repo.detect_contradictions(conn, fact, write_scope)
                    if contradictions:
                        self._fact_repo.penalize(conn, [c.id for c in contradictions], commit=False)
                self._fact_repo.save_batch(conn, facts, commit=False)

            conn.commit()
        except Exception:
            conn.rollback()
            raise

        return SaveResult(
            memory_id=memory.id,
            scope=write_scope,
            tokens_stored=tokens,
        )

    def update_memory(self, memory_id: str, content: str, scope: str,
                      tags: list[str] | None = None) -> bool:
        """Replace archive content and every derived representation atomically."""
        import time
        content = strip_private(content)
        if not content:
            raise ValueError("Updated memory is empty or entirely private")
        conn = self.get_scope_connection(scope)
        if not self._memory_repo.get(conn, memory_id):
            return False
        embedding = self._embeddings.embed(content)
        summary = summarize(content) if count_tokens(content) > 50 else None
        facts = extract_facts(content, min_confidence=self._config.fact_min_confidence,
                              claude_fallback=self._config.fact_claude_fallback,
                              claude_confidence_threshold=self._config.fact_claude_confidence_threshold)
        for fact in facts:
            fact.source_memory_id, fact.scope = memory_id, scope
        with conn:
            cluster_id = self._memory_repo.get_cluster_id(conn, memory_id)
            conn.execute("UPDATE memories SET content=?, summary=?, updated_at=?, cluster_id=NULL WHERE id=?",
                         (content, summary, int(time.time() * 1000), memory_id))
            conn.execute("UPDATE archive_retention SET dormant_at=NULL WHERE memory_id=?", (memory_id,))
            if tags is not None:
                conn.execute("UPDATE memories SET tags=? WHERE id=?", (json.dumps(tags), memory_id))
            conn.execute("DELETE FROM memory_vectors WHERE id=?", (memory_id,))
            conn.execute("INSERT INTO memory_vectors(id,embedding) VALUES (?,?)",
                         (memory_id, embedding.astype(np.float32).tobytes()))
            self._fact_repo.delete_by_memory(conn, memory_id, commit=False)
            self._fact_repo.save_batch(conn, facts, commit=False)
            if cluster_id is not None:
                remaining = self._memory_repo.get_embeddings_for_cluster(conn, cluster_id)
                if remaining:
                    centroid = np.mean(remaining, axis=0).astype(np.float32).tobytes()
                    conn.execute("UPDATE clusters SET centroid=?, member_count=?, updated_at=? WHERE id=?",
                                 (centroid, len(remaining), int(time.time() * 1000), cluster_id))
                else:
                    conn.execute("DELETE FROM clusters WHERE id=?", (cluster_id,))
        return True

    async def recall(
        self,
        query: str,
        max_tokens: int = 200,
        scope: str | None = None,
        depth: Literal["auto", "facts", "summaries", "full"] = "auto",
        cwd: str = ".",
    ) -> RecallResult:
        scopes = [scope] if scope else self._scope_manager.resolve(cwd)
        budget = TokenBudget(max_tokens=max_tokens)
        items: list[RecallItem] = []

        hide_dormant = set()
        if depth == "auto" and self._retention.enabled:
            for name in scopes:
                conn = self._storage.get_database(name)
                if conn.execute("SELECT 1 FROM archive_retention WHERE dormant_at IS NOT NULL LIMIT 1").fetchone():
                    hide_dormant.add(name)

        # Layer 1: Facts
        if depth in ("auto", "facts"):
            fact_items = self._recall_facts(scopes, query, budget, hide_dormant)
            items.extend(fact_items)

            if depth == "facts" or (depth == "auto" and self._is_sufficient(items, budget)):
                return self._build_result(items, budget, query)

        # Layer 2: Summaries
        if depth in ("auto", "summaries"):
            summary_items = self._recall_summaries(scopes, query, budget, hide_dormant)
            items.extend(summary_items)

            if depth == "summaries" or (depth == "auto" and self._is_sufficient(items, budget)):
                return self._build_result(items, budget, query)

        # Layer 3: Full chunks
        full_items = self._recall_chunks(scopes, query, budget, hide_dormant)
        items.extend(full_items)

        return self._build_result(items, budget, query)

    async def get_facts(
        self,
        topic: str,
        relation: str | None = None,
        scope: str | None = None,
        limit: int = 20,
        cwd: str = ".",
    ) -> list[Fact]:
        scopes = [scope] if scope else self._scope_manager.resolve(cwd)
        all_facts: list[Fact] = []

        for s in scopes:
            conn = self._storage.get_database(s)
            facts = self._fact_repo.search(conn, topic, relation, limit, scope=s)
            all_facts.extend(facts)
        all_facts.sort(key=lambda f: f.confidence, reverse=True)
        delivered = all_facts[:limit]
        for name in {fact.scope for fact in delivered}:
            conn = self._storage.get_database(name)
            matches = [fact for fact in delivered if fact.scope == name]
            self._fact_repo.boost_accessed(conn, [fact.id for fact in matches])
            self._memory_repo.touch_delivered(conn, [fact.source_memory_id for fact in matches])
        return delivered

    async def traverse_graph(
        self,
        start: str,
        max_hops: int = 2,
        scope: str | None = None,
        cwd: str = ".",
    ) -> list[Fact]:
        scopes = [scope] if scope else self._scope_manager.resolve(cwd)

        if start.startswith("cluster:"):
            seed_entities = self._cluster_seed_entities(start, scopes, top_n=5)
            if not seed_entities:
                return []
            frontier: list[str] = list(seed_entities)
        else:
            frontier = [start.lower()]

        visited: set[str] = set()
        result: list[Fact] = []

        for _ in range(max_hops):
            next_frontier: list[str] = []
            for entity in frontier:
                if entity in visited:
                    continue
                visited.add(entity)

                for s in scopes:
                    conn = self._storage.get_database(s)
                    facts = self._fact_repo.search(conn, entity, limit=20, scope=s)
                    for fact in facts:
                        result.append(fact)
                        if fact.subject.lower() not in visited:
                            next_frontier.append(fact.subject.lower())
                        if fact.object.lower() not in visited:
                            next_frontier.append(fact.object.lower())

            frontier = next_frontier
            if not frontier:
                break

        seen: set[str] = set()
        unique: list[Fact] = []
        for f in result:
            key = f"{f.subject}|{f.relation}|{f.object}"
            if key not in seen:
                seen.add(key)
                unique.append(f)

        return unique

    def _cluster_seed_entities(
        self,
        start: str,
        scopes: list[str],
        top_n: int = 5,
    ) -> list[str]:
        try:
            cluster_id = int(start.split(":", 1)[1])
        except (IndexError, ValueError):
            return []

        for s in scopes:
            try:
                conn = self._storage.get_database(s)
            except Exception:
                continue

            cluster = self._cluster_repo.get(conn, cluster_id)
            if cluster is None or cluster.scope != s:
                continue

            centroid = cluster.centroid
            if centroid is None:
                continue

            members = conn.execute(
                """
                SELECT m.id, v.embedding
                FROM memories m
                JOIN memory_vectors v ON v.id = m.id
                WHERE m.cluster_id = ?
                """,
                (cluster_id,),
            ).fetchall()
            if not members:
                continue

            scored = []
            for mid, emb_blob in members:
                emb = np.frombuffer(emb_blob, dtype=np.float32)
                na = float(np.linalg.norm(emb))
                nb = float(np.linalg.norm(centroid))
                sim = float(np.dot(emb, centroid) / (na * nb)) if na and nb else 0.0
                scored.append((mid, sim))
            scored.sort(key=lambda x: x[1], reverse=True)
            central_ids = [mid for mid, _ in scored[:top_n]]

            seen: set[str] = set()
            entities: list[str] = []
            for mid in central_ids:
                for fact in self._fact_repo.search_by_memory(conn, mid):
                    for token in (fact.subject, fact.object):
                        key = token.strip().lower()
                        if key and key not in seen and len(key) >= 3:
                            seen.add(key)
                            entities.append(key)
            return entities

        return []

    def _recall_facts(
        self,
        scopes: list[str],
        query: str,
        budget: TokenBudget,
        hide_dormant: set[str] | None = None,
    ) -> list[RecallItem]:
        items: list[RecallItem] = []
        query_embedding = self._embeddings.embed(query)
        seen_facts: set[str] = set()

        for s in scopes:
            conn = self._storage.get_database(s)
            active_only = bool(hide_dormant and s in hide_dormant)

            # Vector search → find relevant memories → get their facts
            vector_results = self._memory_repo.search_by_vector(conn, query_embedding, limit=5, active_only=active_only)
            for memory_id, vec_score in vector_results:
                memory = self._memory_repo.get(conn, memory_id)
                decay = memory.decay_score if memory else 1.0

                memory_facts = self._fact_repo.search_by_memory(conn, memory_id)
                for fact in memory_facts:
                    fact_key = f"{fact.subject}|{fact.relation}|{fact.object}"
                    if fact_key in seen_facts:
                        continue
                    seen_facts.add(fact_key)

                    text = f"{fact.subject} → {fact.relation} → {fact.object}"
                    tokens = count_tokens(text)
                    if not budget.consume(tokens):
                        return items
                    items.append(RecallItem(
                        memory_id=fact.source_memory_id,
                        content=text,
                        score=(vec_score * 0.5 + fact.confidence * 0.5) * decay,
                        scope=fact.scope,
                        created_at=fact.created_at,
                    ))

            # FTS keyword search → find additional facts
            fts_ids = self._memory_repo.search_fts(conn, query, limit=5, active_only=active_only)
            for memory_id in fts_ids:
                memory = self._memory_repo.get(conn, memory_id)
                decay = memory.decay_score if memory else 1.0

                memory_facts = self._fact_repo.search_by_memory(conn, memory_id)
                for fact in memory_facts:
                    fact_key = f"{fact.subject}|{fact.relation}|{fact.object}"
                    if fact_key in seen_facts:
                        continue
                    seen_facts.add(fact_key)

                    text = f"{fact.subject} → {fact.relation} → {fact.object}"
                    tokens = count_tokens(text)
                    if not budget.consume(tokens):
                        return items
                    items.append(RecallItem(
                        memory_id=fact.source_memory_id,
                        content=text,
                        score=fact.confidence * decay,
                        scope=fact.scope,
                        created_at=fact.created_at,
                    ))

            # Indexed substring fallback when source-memory searches have no active hit.
            if not vector_results and not fts_ids:
                for word in query.lower().split():
                    if len(word) < 3:
                        continue
                    keyword_facts = self._fact_repo.search(conn, word, limit=5, scope=s, active_only=active_only)
                    for fact in keyword_facts:
                        fact_key = f"{fact.subject}|{fact.relation}|{fact.object}"
                        if fact_key in seen_facts:
                            continue
                        seen_facts.add(fact_key)

                        text = f"{fact.subject} → {fact.relation} → {fact.object}"
                        tokens = count_tokens(text)
                        if not budget.consume(tokens):
                            return items
                        items.append(RecallItem(
                            memory_id=fact.source_memory_id,
                            content=text,
                            score=fact.confidence,
                            scope=fact.scope,
                            created_at=fact.created_at,
                        ))

        return items

    def _recall_summaries(
        self,
        scopes: list[str],
        query: str,
        budget: TokenBudget,
        hide_dormant: set[str] | None = None,
    ) -> list[RecallItem]:
        items: list[RecallItem] = []
        query_embedding = self._embeddings.embed(query)

        seen_ids: set[str] = set()
        for s in scopes:
            conn = self._storage.get_database(s)
            active_only = bool(hide_dormant and s in hide_dormant)

            candidates = self._memory_repo.search_by_vector(conn, query_embedding, limit=10, active_only=active_only)

            # Merge with FTS results
            fts_ids = self._memory_repo.search_fts(conn, query, limit=5, active_only=active_only)
            fts_set = set(fts_ids)
            for fts_id in fts_ids:
                if not any(fts_id == c[0] for c in candidates):
                    candidates.append((fts_id, 0.5))

            for memory_id, score in candidates:
                if memory_id in seen_ids:
                    continue
                seen_ids.add(memory_id)

                memory = self._memory_repo.get(conn, memory_id)
                if not memory or not memory.summary:
                    continue

                adjusted_score = score * memory.decay_score
                if memory_id in fts_set:
                    adjusted_score += 0.2

                tokens = count_tokens(memory.summary)
                if not budget.consume(tokens):
                    return items

                items.append(RecallItem(
                    memory_id=memory.id,
                    content=memory.summary,
                    score=adjusted_score,
                    scope=memory.scope,
                    tags=memory.tags,
                    created_at=memory.created_at,
                ))

        return items

    def _recall_chunks(
        self,
        scopes: list[str],
        query: str,
        budget: TokenBudget,
        hide_dormant: set[str] | None = None,
    ) -> list[RecallItem]:
        items: list[RecallItem] = []
        query_embedding = self._embeddings.embed(query)

        seen_ids: set[str] = set()
        for s in scopes:
            conn = self._storage.get_database(s)
            active_only = bool(hide_dormant and s in hide_dormant)

            candidates = self._memory_repo.search_by_vector(conn, query_embedding, limit=10, active_only=active_only)

            # Merge with FTS results
            fts_ids = self._memory_repo.search_fts(conn, query, limit=5, active_only=active_only)
            fts_set = set(fts_ids)
            for fts_id in fts_ids:
                if not any(fts_id == c[0] for c in candidates):
                    candidates.append((fts_id, 0.5))

            for memory_id, score in candidates:
                if memory_id in seen_ids:
                    continue
                seen_ids.add(memory_id)

                memory = self._memory_repo.get(conn, memory_id)
                if not memory:
                    continue

                adjusted_score = score * memory.decay_score
                if memory_id in fts_set:
                    adjusted_score += 0.2

                tokens = count_tokens(memory.content)
                if not budget.consume(tokens):
                    return items

                items.append(RecallItem(
                    memory_id=memory.id,
                    content=memory.content,
                    score=adjusted_score,
                    scope=memory.scope,
                    tags=memory.tags,
                    created_at=memory.created_at,
                ))

        return items

    def _is_sufficient(self, items: list[RecallItem], budget: TokenBudget) -> bool:
        if not items:
            return False
        if budget.used_tokens >= budget.max_tokens * 0.6:
            return True
        avg_score = sum(i.score for i in items) / len(items)
        return (
            len(items) >= 3
            and avg_score > self._config.sufficiency_confidence_threshold
        )

    def _build_result(
        self,
        items: list[RecallItem],
        budget: TokenBudget,
        query: str,
    ) -> RecallResult:
        seen: dict[str, RecallItem] = {}
        for item in items:
            key = item.content
            if key not in seen or item.score > seen[key].score:
                seen[key] = item

        unique = sorted(seen.values(), key=lambda x: x.score, reverse=True)
        self._enrich_with_clusters(unique)
        for name in {item.scope for item in unique}:
            self._memory_repo.touch_delivered(self._storage.get_database(name),
                                              [item.memory_id for item in unique if item.scope == name])
        return RecallResult(
            memories=unique,
            total_tokens=budget.used_tokens,
            query=query,
        )

    def _enrich_with_clusters(self, items: list[RecallItem]) -> None:
        by_scope: dict[str, list[RecallItem]] = {}
        for item in items:
            by_scope.setdefault(item.scope, []).append(item)

        for scope, scope_items in by_scope.items():
            ids = [i.memory_id for i in scope_items if i.memory_id]
            if not ids:
                continue
            try:
                conn = self._storage.get_database(scope)
            except Exception:
                continue
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"""
                SELECT m.id, m.cluster_id, c.label
                FROM memories m
                LEFT JOIN clusters c ON c.id = m.cluster_id
                WHERE m.id IN ({placeholders})
                """,
                ids,
            ).fetchall()
            cluster_map = {r[0]: (r[1], r[2]) for r in rows}
            for item in scope_items:
                info = cluster_map.get(item.memory_id)
                if info:
                    item.cluster_id = info[0]
                    item.cluster_label = info[1]

    def reset_clusters(self, scope: str) -> None:
        conn = self._storage.get_database(scope)
        conn.execute("UPDATE memories SET cluster_id = NULL WHERE scope = ?", (scope,))
        conn.execute("DELETE FROM clusters WHERE scope = ?", (scope,))
        conn.commit()

    async def list_clusters(
        self,
        scope: str | None = None,
        cwd: str = ".",
    ) -> list[dict]:
        scopes = [scope] if scope else self._scope_manager.resolve(cwd)
        out: list[dict] = []
        for s in scopes:
            try:
                conn = self._storage.get_database(s)
            except Exception:
                continue
            for c in self._cluster_repo.list_for_scope(conn, s):
                out.append({
                    "id": c.id,
                    "scope": c.scope,
                    "label": c.label,
                    "member_count": c.member_count,
                    "updated_at": c.updated_at,
                })
        return out

    async def forget(
        self,
        query: str | None = None,
        memory_id: str | None = None,
        scope: str | None = None,
        dry_run: bool = True,
        cwd: str = ".",
    ) -> ForgetResult:
        """Delete memories by id or semantic query.

        Deleting a clustered memory recomputes the owning cluster's
        centroid and member_count from its remaining members. Clusters left
        with zero members are deleted outright rather than lingering with a
        stale centroid.
        """
        scopes = [scope] if scope else self._scope_manager.resolve(cwd)
        # candidate_scope tracks, per to-be-deleted memory id, which scope it
        # was found in — so the final report is accurate per scope instead of
        # collapsing to whichever scope happened to be iterated last.
        candidate_scope: dict[str, str] = {}
        to_delete: list[str] = []

        if memory_id:
            to_delete = [memory_id]
            for s in scopes:
                conn = self._storage.get_database(s)
                if self._memory_repo.get(conn, memory_id):
                    candidate_scope[memory_id] = s
                    break
        elif query:
            query_embedding = self._embeddings.embed(query)
            for s in scopes:
                conn = self._storage.get_database(s)
                results = self._memory_repo.search_by_vector(conn, query_embedding, limit=5)
                for mid, score in results:
                    if score > 0.3 and mid not in candidate_scope:
                        to_delete.append(mid)
                        candidate_scope[mid] = s

        deleted_by_scope: dict[str, list[str]] = {}
        if not dry_run:
            touched_clusters: set[tuple[str, int]] = set()
            for mid in to_delete:
                s = candidate_scope.get(mid)
                if s is None:
                    continue
                conn = self._storage.get_database(s)
                memory = self._memory_repo.get(conn, mid)
                if memory:
                    self._fact_repo.delete_by_memory(conn, mid)
                    cluster_id = self._memory_repo.delete(conn, mid)
                    deleted_by_scope.setdefault(s, []).append(mid)
                    if cluster_id is not None:
                        touched_clusters.add((s, cluster_id))

            for s, cluster_id in touched_clusters:
                conn = self._storage.get_database(s)
                remaining = self._memory_repo.get_embeddings_for_cluster(conn, cluster_id)
                if not remaining:
                    self._cluster_repo.delete(conn, cluster_id)
                    conn.commit()
                    continue
                new_centroid = np.mean(remaining, axis=0)
                self._cluster_repo.update_centroid(
                    conn, cluster_id, new_centroid, member_count=len(remaining)
                )
        else:
            for mid in to_delete:
                s = candidate_scope.get(mid)
                if s is not None:
                    deleted_by_scope.setdefault(s, []).append(mid)

        return ForgetResult(deleted=to_delete, deleted_by_scope=deleted_by_scope, dry_run=dry_run)

    async def manage_scopes(
        self,
        action: str,
        name: str | None = None,
        path: str | None = None,
        cwd: str = ".",
    ) -> dict:
        if action == "list":
            scope_names = self._storage.list_scopes()
            infos = []
            for s in scope_names:
                conn = self._storage.get_database(s)
                mem_count = self._memory_repo.count(conn)
                fact_count = self._fact_repo.count(conn)
                db_path = self._storage.get_database_path(s)
                size = db_path.stat().st_size if db_path.exists() else 0
                infos.append({
                    "name": s,
                    "memories": mem_count,
                    "facts": fact_count,
                    "size_bytes": size,
                })
            return {"action": "list", "scopes": infos}

        elif action == "create" and name:
            self._storage.get_database(name)
            return {"action": "create", "scope": name, "status": "created"}

        elif action == "delete" and name:
            if name == "global":
                return {"action": "delete", "scope": name, "status": "cannot delete global scope"}
            self._storage.delete_scope(name)
            return {"action": "delete", "scope": name, "status": "deleted"}

        elif action == "link" and name and path:
            config_path = self._base_path / "config.json"
            config = {}
            if config_path.exists():
                with open(config_path) as f:
                    config = json.load(f)
            config.setdefault("scopes", {}).setdefault("mappings", {})[path] = name
            with open(config_path, "w") as f:
                json.dump(config, f, indent=2)
            self._scope_manager.reload()
            return {"action": "link", "path": path, "scope": name, "status": "linked"}

        elif action == "unlink" and path:
            config_path = self._base_path / "config.json"
            config = {}
            if config_path.exists():
                with open(config_path) as f:
                    config = json.load(f)
            mappings = config.get("scopes", {}).get("mappings", {})
            mappings.pop(path, None)
            with open(config_path, "w") as f:
                json.dump(config, f, indent=2)
            self._scope_manager.reload()
            return {"action": "unlink", "path": path, "status": "unlinked"}

        elif action == "info" and name:
            conn = self._storage.get_database(name)
            db_path = self._storage.get_database_path(name)
            return {
                "action": "info",
                "scope": name,
                "memories": self._memory_repo.count(conn),
                "facts": self._fact_repo.count(conn),
                "size_bytes": db_path.stat().st_size if db_path.exists() else 0,
            }

        return {"action": action, "status": "invalid action or missing parameters"}

    async def status(self, scope: str | None = None, cwd: str = ".") -> StatusResult:
        scopes = [scope] if scope else self._storage.list_scopes()
        if not scopes:
            scopes = ["global"]

        scope_infos = []
        total_mem = 0
        total_facts = 0
        total_size = 0

        for s in scopes:
            conn = self._storage.get_database(s)
            mem_count = self._memory_repo.count(conn)
            fact_count = self._fact_repo.count(conn)
            db_path = self._storage.get_database_path(s)
            size = db_path.stat().st_size if db_path.exists() else 0

            scope_infos.append({
                "name": s,
                "memories": mem_count,
                "facts": fact_count,
                "size_bytes": size,
            })
            total_mem += mem_count
            total_facts += fact_count
            total_size += size

        return StatusResult(
            scopes=scope_infos,
            total_memories=total_mem,
            total_facts=total_facts,
            total_size_bytes=total_size,
        )

    async def run_decay(self, scope: str | None = None, cwd: str = ".") -> int:
        scopes = [scope] if scope else self._storage.list_scopes()
        total = 0
        for s in scopes:
            conn = self._storage.get_database(s)
            total += recalculate_decay_scores(
                conn,
                decay_lambda=self._config.decay_lambda,
                min_score=self._config.decay_min_score,
            )
        return total

    def close(self) -> None:
        self._storage.close_all()
