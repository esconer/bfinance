"""
Persistent SQLite caching layer with TTL support for bfinance.
"""

import json
import logging
import math
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional

logger = logging.getLogger("bfinance")

_LOCK_REGISTRY_GUARD = threading.Lock()
_PATH_LOCKS: Dict[str, threading.Lock] = {}


def _lock_for_path(db_path: str) -> threading.Lock:
    """Return a per-DB-path lock so independent SQLite databases never serialize each other."""
    if db_path == ":memory:":
        return threading.Lock()
    key = str(Path(db_path).expanduser().resolve())
    with _LOCK_REGISTRY_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


class CacheLookup(NamedTuple):
    """What a cache lookup actually found, for the cases ``get``'s ``None`` cannot express.

    ``status`` is one of:

    ``"hit"``
        An unexpired row whose payload is a value. ``value`` is it.
    ``"null"``
        An unexpired row whose payload *is* JSON ``null``. This is a row that exists and was
        served, holding nothing -- and it is why :meth:`SQLiteCache.get` alone is not enough: it
        returns ``None`` for this, for a missing key and for an expired key alike, so a caller
        debugging cache behaviour ("is this thing ever cached?") has no way to tell them apart.
    ``"miss"``
        No row at all.
    ``"expired"``
        A row that was past ``expires_at``; it has been deleted as a side effect of the read.
    ``"corrupt"``
        The row could not be read -- malformed JSON, or the read itself failed. The entry is not
        trusted and not returned; the ERROR log with the traceback is the record. (The name covers
        I/O-level failures too, because they have the same consequence for a caller: do not use
        what is behind that key.)
    """

    status: str
    value: Any = None

    @property
    def found(self) -> bool:
        """True when a row was present and unexpired -- including one that holds ``null``."""
        return self.status in ("hit", "null")


def _connect(db_path: str) -> sqlite3.Connection:
    """Open a connection with WAL mode + busy_timeout for lock resilience.

    Opens with ``check_same_thread=False`` (guarded externally by ``SQLiteCache._lock``)
    so :meth:`SQLiteCache.close` can cleanly close connections opened on worker threads
    without raising ``sqlite3.ProgrammingError`` or leaking file handles. Falls back to
    the 2-arg call signature if a test monkeypatches ``sqlite3.connect`` without kwargs.
    """
    try:
        conn = sqlite3.connect(db_path, timeout=5.0, check_same_thread=False)
    except TypeError:
        conn = sqlite3.connect(db_path, timeout=5.0)
    if db_path != ":memory:":
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
        except Exception:
            logger.warning("Failed to enable WAL mode for cache db", exc_info=True)
    try:
        conn.execute("PRAGMA busy_timeout=5000;")
    except Exception:
        logger.warning("Failed to set busy_timeout for cache db", exc_info=True)
    return conn


class SQLiteCache:
    """
    Lightweight, embedded SQLite cache for bfinance upstream queries.
    Stores serialized JSON payloads with expiration timestamps.

    Reuses a persistent per-thread SQLite connection (or a single shared lock-guarded
    connection for ``":memory:"`` databases) opened with ``check_same_thread=False`` so
    repeated ``get``/``set`` calls avoid per-operation ``sqlite3.connect``/``PRAGMA``
    overhead and :meth:`close` cleanly closes every connection from any thread.
    """

    def __init__(self, db_path: Optional[str] = None, default_ttl_hours: float = 24.0):
        if db_path is None:
            env_home = os.environ.get("BFINANCE_HOME")
            home_dir = Path(env_home).expanduser() if env_home else (Path.home() / ".bfinance")
            home_dir.mkdir(parents=True, exist_ok=True)
            self.db_path = str(home_dir / "cache.db")
        else:
            self.db_path = db_path

        self.default_ttl_hours = default_ttl_hours
        self._is_memory = self.db_path == ":memory:"
        self._lock = _lock_for_path(self.db_path)
        self._local = threading.local()
        self._memory_conn: Optional[sqlite3.Connection] = None
        self._conns: List[sqlite3.Connection] = []
        self._init_db()

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        """Create cache table and indexes on ``conn`` if not already present."""
        cursor = conn.cursor()
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS bfinance_cache (
                cache_key TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_cache_category ON bfinance_cache(category)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_cache_expires ON bfinance_cache(expires_at)"
        )
        conn.commit()

    def _get_conn(self) -> sqlite3.Connection:
        """Return the persistent connection for the current thread (or shared ``:memory:`` conn)."""
        if self._is_memory:
            if self._memory_conn is None:
                conn = _connect(self.db_path)
                self._ensure_schema(conn)
                self._memory_conn = conn
            return self._memory_conn
        conn: Optional[sqlite3.Connection] = getattr(self._local, "conn", None)
        if conn is None:
            conn = _connect(self.db_path)
            self._local.conn = conn
            self._conns.append(conn)
        return conn

    def close(self) -> None:
        """Close all persistent SQLite connections held by this cache instance."""
        with self._lock:
            if self._memory_conn is not None:
                try:
                    self._memory_conn.close()
                except Exception:
                    pass
                self._memory_conn = None
            for conn in self._conns:
                try:
                    conn.close()
                except Exception:
                    pass
            self._conns.clear()
            self._local = threading.local()

    def __enter__(self) -> "SQLiteCache":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _init_db(self) -> None:
        """Create cache table and indexes if not exists."""
        with self._lock:
            conn = self._get_conn()
            if not self._is_memory:
                self._ensure_schema(conn)

    def get(self, cache_key: str) -> Optional[Any]:
        """Retrieve unexpired cached payload, or ``None``.

        ``None`` stands for three different outcomes -- no row, an expired row, and a row whose
        payload *is* JSON ``null`` -- and this signature cannot separate them. When the difference
        matters, use :meth:`get_result`.
        """
        return self.get_result(cache_key).value

    def get_result(self, cache_key: str) -> CacheLookup:
        """Retrieve an unexpired cached payload and say what kind of outcome it was.

        See :class:`CacheLookup` for the five statuses.
        """
        now = time.time()
        try:
            with self._lock:
                conn = self._get_conn()
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT payload, expires_at FROM bfinance_cache WHERE cache_key = ?",
                    (cache_key,),
                )
                row = cursor.fetchone()
                if row:
                    payload_str, expires_at = row
                    if expires_at > now:
                        try:
                            value = json.loads(payload_str)
                        except (json.JSONDecodeError, TypeError, ValueError):
                            logger.exception(
                                "Cache get failed (corrupt payload) for key %s; deleting row",
                                cache_key,
                            )
                            try:
                                cursor.execute(
                                    "DELETE FROM bfinance_cache WHERE cache_key = ?",
                                    (cache_key,),
                                )
                                conn.commit()
                            except Exception:
                                logger.warning(
                                    "Failed to delete corrupt cache row for key %s",
                                    cache_key,
                                    exc_info=True,
                                )
                            return CacheLookup("corrupt")
                        return (
                            CacheLookup("hit", value)
                            if value is not None
                            else CacheLookup("null", None)
                        )
                    # Expired, clean it up
                    cursor.execute("DELETE FROM bfinance_cache WHERE cache_key = ?", (cache_key,))
                    conn.commit()
                    return CacheLookup("expired")
                return CacheLookup("miss")
        except Exception:
            logger.exception("Cache get failed for key %s", cache_key)
            return CacheLookup("corrupt")

    def set(
        self,
        cache_key: str,
        payload: Any,
        category: str = "general",
        ttl_hours: Optional[float] = None,
    ) -> None:
        """Store serialized payload with TTL."""
        if ttl_hours is None:
            ttl_hours = self.default_ttl_hours
        if isinstance(ttl_hours, bool):
            raise ValueError(f"ttl_hours must be a finite non-zero number, got {ttl_hours!r}")
        try:
            ttl_val = float(ttl_hours)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"ttl_hours must be a finite non-zero number, got {ttl_hours!r}"
            ) from exc
        if not math.isfinite(ttl_val) or ttl_val == 0.0:
            raise ValueError(f"ttl_hours must be finite and non-zero, got {ttl_hours!r}")
        ttl_hours = ttl_val

        now = time.time()
        expires_at = now + (ttl_hours * 3600.0)
        try:
            payload_str = json.dumps(payload, allow_nan=False)
        except ValueError as exc:
            logger.error(
                "Skipping cache set for key %s: payload is not representable in strict JSON "
                "(NaN/Infinity or a circular reference): %s",
                cache_key,
                exc,
            )
            return
        except TypeError:
            logger.warning("Skipping cache set: unserializable payload for key %s", cache_key)
            return

        try:
            with self._lock:
                conn = self._get_conn()
                cursor = conn.cursor()
                cursor.execute(
                    """
                    INSERT INTO bfinance_cache (cache_key, category, payload, created_at, expires_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        category = excluded.category,
                        payload = excluded.payload,
                        created_at = excluded.created_at,
                        expires_at = excluded.expires_at
                    """,
                    (cache_key, category, payload_str, now, expires_at),
                )
                conn.commit()
        except Exception:
            logger.exception("Cache set failed for key %s", cache_key)

    def delete(self, cache_key: str) -> bool:
        """Delete a single cache entry by key. Returns True if a row was removed."""
        try:
            with self._lock:
                conn = self._get_conn()
                cursor = conn.cursor()
                cursor.execute("DELETE FROM bfinance_cache WHERE cache_key = ?", (cache_key,))
                deleted = cursor.rowcount > 0
                conn.commit()
                return deleted
        except Exception:
            logger.exception("Cache delete failed for key %s", cache_key)
            return False

    def purge_expired(self) -> int:
        """Delete all expired rows from the cache. Returns the number of rows removed."""
        now = time.time()
        try:
            with self._lock:
                conn = self._get_conn()
                cursor = conn.cursor()
                cursor.execute("DELETE FROM bfinance_cache WHERE expires_at <= ?", (now,))
                removed = int(cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0)
                conn.commit()
                return removed
        except Exception:
            logger.exception("Cache purge_expired failed")
            return 0

    def clear(self, category: Optional[str] = None) -> None:
        """Clear all or category-specific cache entries."""
        try:
            with self._lock:
                conn = self._get_conn()
                cursor = conn.cursor()
                if category:
                    cursor.execute("DELETE FROM bfinance_cache WHERE category = ?", (category,))
                else:
                    cursor.execute("DELETE FROM bfinance_cache")
                conn.commit()
        except Exception:
            logger.exception("Cache clear failed (category=%s)", category)
