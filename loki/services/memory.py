"""LOKI memory engine.

Memory is stored in SQLite with FTS5 full text search and optional embeddings
from the active AI provider.  Recall combines lexical relevance, semantic
similarity (when embeddings are available), importance and recency — the same
ranking style LOKI's assistant uses to build context.
"""

from __future__ import annotations

import json
import math
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional

from ..errors import DatabaseError
from ..logging_setup import get_logger
from ..utils import utc_now_iso
from .database import Database, new_id

log = get_logger("services.memory")

_VALID_KINDS = {"fact", "preference", "event", "task", "note", "summary", "identity"}
_TOKEN_RE = re.compile(r"[A-Za-z0-9_.+-]+")


@dataclass
class MemoryRecord:
    id: str
    content: str
    kind: str = "fact"
    key: Optional[str] = None
    importance: float = 0.5
    tags: str = ""
    source: str = "user"
    created_at: str = ""
    last_accessed: Optional[str] = None
    use_count: int = 0
    score: float = 0.0
    similarity: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "content": self.content,
            "kind": self.kind,
            "key": self.key,
            "importance": round(self.importance, 3),
            "tags": [tag for tag in self.tags.split(",") if tag],
            "source": self.source,
            "created_at": self.created_at,
            "last_accessed": self.last_accessed,
            "use_count": self.use_count,
            "score": round(self.score, 4),
            "similarity": round(self.similarity, 4) if self.similarity is not None else None,
        }


class MemoryEngine:
    """Durable, searchable memory with optional semantic recall."""

    def __init__(
        self,
        database: Database,
        config: Any,
        embedder: Optional[Callable[[List[str]], List[List[float]]]] = None,
    ) -> None:
        self.db = database
        self.config = config
        self.embedder = embedder
        self._lock = threading.RLock()
        self._writes = 0
        self._reads = 0
        self._embedding_failures = 0

    # ------------------------------------------------------------------ #
    # writes
    # ------------------------------------------------------------------ #
    def remember(
        self,
        content: str,
        kind: str = "fact",
        key: Optional[str] = None,
        importance: float = 0.5,
        tags: str | Iterable[str] = "",
        source: str = "user",
    ) -> MemoryRecord:
        content = (content or "").strip()
        if not content:
            raise ValueError("Cannot store an empty memory")
        kind = kind if kind in _VALID_KINDS else "note"
        if isinstance(tags, (list, tuple, set)):
            tags = ",".join(str(tag).strip() for tag in tags if str(tag).strip())
        importance = max(0.0, min(1.0, float(importance)))
        now = utc_now_iso()
        record_id = new_id("mem-")
        embedding = self._embed_one(content)
        created_at = now
        with self._lock:
            existing = None
            if key:
                # A key is a named slot ("theme", "city"): re-stating it updates
                # the slot instead of piling up contradictory duplicates.
                existing = self.db.query_one(
                    "SELECT id, created_at FROM memory_items WHERE key=? ORDER BY updated_at DESC LIMIT 1",
                    (key,),
                )
            if existing is not None:
                record_id = str(existing["id"])
                created_at = str(existing["created_at"])
                self.db.execute(
                    "UPDATE memory_items SET kind=?, content=?, importance=?, tags=?, source=?, "
                    "embedding=?, updated_at=? WHERE id=?",
                    (
                        kind,
                        content,
                        importance,
                        tags,
                        source,
                        json.dumps(embedding) if embedding else None,
                        now,
                        record_id,
                    ),
                )
            else:
                self.db.execute(
                    "INSERT INTO memory_items(id, kind, key, content, importance, tags, source, embedding, created_at, updated_at, use_count) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                    (
                        record_id,
                        kind,
                        key,
                        content,
                        importance,
                        tags,
                        source,
                        json.dumps(embedding) if embedding else None,
                        now,
                        now,
                    ),
                )
            self._writes += 1
        return MemoryRecord(
            id=record_id,
            content=content,
            kind=kind,
            key=key,
            importance=importance,
            tags=tags,
            source=source,
            created_at=created_at,
        )

    def forget(self, record_id: str) -> bool:
        with self._lock:
            cursor = self.db.execute("DELETE FROM memory_items WHERE id=?", (record_id,))
            return cursor.rowcount > 0

    def forget_key(self, key: str) -> int:
        with self._lock:
            cursor = self.db.execute("DELETE FROM memory_items WHERE key=?", (key,))
            return cursor.rowcount

    # ------------------------------------------------------------------ #
    # reads
    # ------------------------------------------------------------------ #
    def recall(self, query: str, limit: int = 5, kind: Optional[str] = None) -> List[MemoryRecord]:
        query = (query or "").strip()
        if not query:
            return self.recent(limit)
        rows: List[Any] = []
        lexical: Dict[str, float] = {}
        if self.db.fts_available:
            fts_query = _fts_query(query)
            if fts_query:
                try:
                    sql = (
                        "SELECT m.*, bm25(memory_fts) AS rank FROM memory_fts "
                        "JOIN memory_items m ON m.rowid = memory_fts.rowid "
                        "WHERE memory_fts MATCH ?"
                    )
                    params: List[Any] = [fts_query]
                    if kind:
                        sql += " AND m.kind=?"
                        params.append(kind)
                    sql += " ORDER BY rank LIMIT 200"
                    rows = self.db.query(sql, params)
                    for row in rows:
                        rank = float(row["rank"] or 0.0)
                        lexical[row["id"]] = 1.0 / (1.0 + abs(rank))
                except DatabaseError as exc:
                    log.debug("FTS query failed (%s); falling back to LIKE", exc)
        if not rows:
            sql = "SELECT * FROM memory_items WHERE content LIKE ?"
            params = [f"%{query}%"]
            if kind:
                sql += " AND kind=?"
                params.append(kind)
            sql += " ORDER BY importance DESC, created_at DESC LIMIT 200"
            rows = self.db.query(sql, params)
            for row in rows:
                lexical[row["id"]] = 0.6

        query_vec = self._embed_one(query) if self.should_embed() else None
        records: List[MemoryRecord] = []
        now = datetime.now(timezone.utc)
        for row in rows:
            similarity = None
            if query_vec:
                stored = _decode_embedding(row["embedding"])
                if stored:
                    similarity = _cosine(query_vec, stored)
            score = _score(
                lexical.get(row["id"], 0.0),
                float(row["importance"] or 0.5),
                row["created_at"],
                similarity,
                now,
            )
            records.append(
                MemoryRecord(
                    id=row["id"],
                    content=row["content"],
                    kind=row["kind"],
                    key=row["key"],
                    importance=float(row["importance"] or 0.5),
                    tags=row["tags"] or "",
                    source=row["source"] or "user",
                    created_at=row["created_at"],
                    last_accessed=row["last_accessed"],
                    use_count=int(row["use_count"] or 0),
                    score=score,
                    similarity=similarity,
                )
            )
        records.sort(key=lambda record: record.score, reverse=True)
        selected = records[: max(1, limit)]
        self._touch([record.id for record in selected])
        self._reads += 1
        return selected

    def recent(self, limit: int = 10, kind: Optional[str] = None) -> List[MemoryRecord]:
        sql = "SELECT * FROM memory_items"
        params: List[Any] = []
        if kind:
            sql += " WHERE kind=?"
            params.append(kind)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        rows = self.db.query(sql, params)
        return [self._record_from_row(row) for row in rows]

    def get(self, record_id: str) -> Optional[MemoryRecord]:
        row = self.db.query_one("SELECT * FROM memory_items WHERE id=?", (record_id,))
        return self._record_from_row(row) if row else None

    def _record_from_row(self, row: Any) -> MemoryRecord:
        return MemoryRecord(
            id=row["id"],
            content=row["content"],
            kind=row["kind"],
            key=row["key"],
            importance=float(row["importance"] or 0.5),
            tags=row["tags"] or "",
            source=row["source"] or "user",
            created_at=row["created_at"],
            last_accessed=row["last_accessed"],
            use_count=int(row["use_count"] or 0) if "use_count" in row.keys() else 0,
        )

    def _touch(self, ids: List[str]) -> None:
        if not ids:
            return
        now = utc_now_iso()
        try:
            self.db.executemany(
                "UPDATE memory_items SET last_accessed=?, use_count=COALESCE(use_count,0)+1 WHERE id=?",
                [(now, record_id) for record_id in ids],
            )
        except DatabaseError:  # pragma: no cover
            pass

    # ------------------------------------------------------------------ #
    # context building
    # ------------------------------------------------------------------ #
    def context_for(self, query: str, limit: int = 5) -> str:
        records = self.recall(query, limit=limit) if query.strip() else self.recent(limit)
        if not records:
            return ""
        lines = ["Relevant memories (from previous sessions):"]
        for record in records:
            lines.append(f"- [{record.kind}] {record.content}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    # embeddings
    # ------------------------------------------------------------------ #
    def should_embed(self) -> bool:
        return bool(self.embedder) and bool(self.config.get("memory.embedding_enabled", True))

    def _embed_one(self, text: str) -> Optional[List[float]]:
        if not self.should_embed():
            return None
        try:
            vectors = self.embedder([text])  # type: ignore[misc]
        except Exception as exc:  # noqa: BLE001 - embeddings are optional
            self._embedding_failures += 1
            if self._embedding_failures <= 3:
                log.info("Embedding unavailable (%s); using lexical memory recall", exc)
            return None
        if vectors and isinstance(vectors[0], list) and vectors[0]:
            return [float(value) for value in vectors[0]]
        return None

    def backfill_embeddings(self, limit: int = 50) -> int:
        if not self.should_embed():
            return 0
        rows = self.db.query(
            "SELECT id, content FROM memory_items WHERE embedding IS NULL ORDER BY created_at DESC LIMIT ?",
            (limit,),
        )
        count = 0
        for row in rows:
            vector = self._embed_one(row["content"])
            if vector:
                self.db.execute(
                    "UPDATE memory_items SET embedding=? WHERE id=?",
                    (json.dumps(vector), row["id"]),
                )
                count += 1
        return count

    # ------------------------------------------------------------------ #
    # maintenance
    # ------------------------------------------------------------------ #
    def prune(self, max_items: Optional[int] = None) -> int:
        limit = int(max_items or self.config.get("memory.max_memory_items", 5000))
        total = int(self.db.scalar("SELECT COUNT(*) FROM memory_items", default=0) or 0)
        if total <= limit:
            return 0
        excess = total - limit
        rows = self.db.query(
            "SELECT id FROM memory_items ORDER BY importance ASC, COALESCE(use_count,0) ASC, created_at ASC LIMIT ?",
            (excess,),
        )
        ids = [row["id"] for row in rows]
        with self._lock:
            self.db.executemany("DELETE FROM memory_items WHERE id=?", [(record_id,) for record_id in ids])
        log.info("Pruned %d low value memories", len(ids))
        return len(ids)

    def maintenance(self) -> Dict[str, Any]:
        pruned = self.prune()
        embedded = self.backfill_embeddings(limit=20)
        return {"pruned": pruned, "embedded": embedded, "stats": self.stats()}

    def stats(self) -> Dict[str, Any]:
        total = int(self.db.scalar("SELECT COUNT(*) FROM memory_items", default=0) or 0)
        by_kind = {
            row["kind"]: row["count"]
            for row in self.db.query(
                "SELECT kind, COUNT(*) AS count FROM memory_items GROUP BY kind"
            )
        }
        embedded = int(
            self.db.scalar(
                "SELECT COUNT(*) FROM memory_items WHERE embedding IS NOT NULL", default=0
            )
            or 0
        )
        return {
            "items": total,
            "by_kind": by_kind,
            "embedded": embedded,
            "embeddings_available": self.should_embed(),
            "embedding_failures": self._embedding_failures,
            "writes": self._writes,
            "reads": self._reads,
            "fts5": self.db.fts_available,
        }

    # ------------------------------------------------------------------ #
    def export(self, limit: int = 1000) -> List[Dict[str, Any]]:
        return [record.to_dict() for record in self.recent(limit)]


# --------------------------------------------------------------------------- #
def _fts_query(query: str) -> str:
    tokens = _TOKEN_RE.findall(query)
    tokens = [token for token in tokens if len(token) > 1][:8]
    if not tokens:
        return ""
    return " OR ".join(f'"{token}"' for token in tokens)


def _decode_embedding(raw: Any) -> Optional[List[float]]:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):  # pragma: no cover
        return None
    if isinstance(data, list) and data:
        try:
            return [float(value) for value in data]
        except (TypeError, ValueError):  # pragma: no cover
            return None
    return None


def _cosine(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if not norm_a or not norm_b:
        return 0.0
    return dot / (norm_a * norm_b)


def _score(
    lexical: float,
    importance: float,
    created_at: str,
    similarity: Optional[float],
    now: datetime,
) -> float:
    recency = 0.5
    try:
        created = datetime.fromisoformat(created_at)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (now - created).total_seconds() / 86400.0)
        recency = math.exp(-age_days / 120.0)
    except (TypeError, ValueError):  # pragma: no cover
        pass
    semantic = max(0.0, similarity) if similarity is not None else 0.0
    if similarity is not None:
        return 0.42 * lexical + 0.28 * semantic + 0.18 * importance + 0.12 * recency
    return 0.62 * lexical + 0.23 * importance + 0.15 * recency


__all__ = ["MemoryEngine", "MemoryRecord"]
