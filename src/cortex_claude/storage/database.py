from __future__ import annotations

import gc
import sqlite3
import threading
import weakref
from collections import OrderedDict
from pathlib import Path

import sqlite_vec

from cortex_claude.storage.migrations import initialize_schema


class _Connection(sqlite3.Connection):
    """Weak-referenceable SQLite handle."""


class StorageManager:
    def __init__(self, base_path: Path | None = None, embedding_dim: int = 384):
        self._base_path = base_path or Path.home() / ".cortex-claude"
        self._embedding_dim = embedding_dim
        self._connections = weakref.WeakValueDictionary[str, _Connection]()
        self._recent: OrderedDict[str, _Connection] = OrderedDict()
        self._lock = threading.RLock()
        self._evictions = 0
        self._base_path.mkdir(parents=True, exist_ok=True)
        (self._base_path / "scopes").mkdir(exist_ok=True)

    @property
    def base_path(self) -> Path:
        return self._base_path

    def _scope_to_path(self, scope: str) -> Path:
        if scope == "global":
            return self._base_path / "global.db"
        safe_name = scope.replace(":", "__")
        return self._base_path / "scopes" / f"{safe_name}.db"

    def get_database(self, scope: str) -> sqlite3.Connection:
        with self._lock:
            conn = self._connections.get(scope)
            if conn is None:
                conn = self._open_database(scope)
                self._connections[scope] = conn
            self._recent[scope] = conn
            self._recent.move_to_end(scope)
            if len(self._recent) > 6:
                self._recent.popitem(last=False)
                # sqlite3's statement cache can keep unreachable handles in a cycle.
                # Never close a handle still held by another caller or by its cursor.
                self._evictions += 1
                if self._evictions % 4 == 0:
                    gc.collect()
            return conn

    def _open_database(self, scope: str) -> _Connection:
        conn = sqlite3.connect(self._scope_to_path(scope), check_same_thread=False, factory=_Connection)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.enable_load_extension(True)
            try:
                sqlite_vec.load(conn)
            finally:
                conn.enable_load_extension(False)
            initialize_schema(conn, embedding_dim=self._embedding_dim)
            return conn
        except BaseException:
            conn.close()
            raise

    def list_scopes(self) -> list[str]:
        scopes: list[str] = []

        global_db = self._base_path / "global.db"
        if global_db.exists():
            scopes.append("global")

        scopes_dir = self._base_path / "scopes"
        if scopes_dir.exists():
            for db_file in scopes_dir.glob("*.db"):
                scope_name = db_file.stem.replace("__", ":")
                scopes.append(scope_name)

        return sorted(scopes)

    def get_database_path(self, scope: str) -> Path:
        return self._scope_to_path(scope)

    def delete_scope(self, scope: str) -> None:
        with self._lock:
            self._recent.pop(scope, None)
            conn = self._connections.pop(scope, None)
            if conn is not None:
                conn.close()

        db_path = self._scope_to_path(scope)
        if db_path.exists():
            db_path.unlink()

    def vacuum(self, scope: str) -> None:
        conn = self.get_database(scope)
        conn.execute("VACUUM")

    def close_all(self) -> None:
        with self._lock:
            for conn in list(self._connections.values()):
                conn.close()
            self._recent.clear()
            self._connections.clear()
