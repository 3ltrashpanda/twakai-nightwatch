"""sqlite3-compatible adapter over psycopg2 for the market_structure store.

Lets the existing sqlite-flavoured code run against Postgres with NO call-site
changes: `open_db()` returns one of these connections when `MARKET_DB_URL` is set
(default stays sqlite, so unsetting the env var is an instant revert).

It emulates the slice of the sqlite3 API the codebase actually uses
(`conn.execute`, `executemany`, `executescript`, `cursor`, `commit`, `rollback`,
`close`, `row_factory`, context-manager) and translates the SQL dialect:

  * ``?``                  → ``%s``                (psycopg2 placeholder)
  * literal ``%``          → ``%%``               (so LIKE / format chars survive)
  * ``INSERT OR IGNORE``   → ``... ON CONFLICT DO NOTHING``
  * ``INSERT OR REPLACE``  → ``... ON CONFLICT (pk) DO UPDATE SET ...``
  * ``ALTER TABLE .. ADD COLUMN x`` → ``ADD COLUMN IF NOT EXISTS x``
  * ``PRAGMA ...``         → no-op (returns an empty/dummy result)
  * CREATE TABLE types     ``INTEGER``→``BIGINT``, ``REAL``→``DOUBLE PRECISION``

Rows support both positional (``row[0]``) and key (``row["col"]``) access, like
``sqlite3.Row``.
"""
from __future__ import annotations

import re

# Primary keys per table — needed to translate INSERT OR REPLACE into the right
# ON CONFLICT target. Tables not listed fall back to ON CONFLICT DO NOTHING.
PK_MAP: dict[str, list[str]] = {
    "candles": ["pair", "timeframe", "ts"],
    "level_touches": ["touch_id"],
    "level_reactions": ["touch_id"],
    "level_fingerprints": ["pair", "timeframe", "level_type"],
    "level_fingerprints_regime": ["pair", "timeframe", "level_type", "regime"],
    "market_watch_config": ["pair", "timeframe"],
    "pending_signals": ["signal_id"],
    "touch_summary_monthly": ["pair", "timeframe", "level_type", "year_month"],
    "reaction_summary_monthly": ["pair", "timeframe", "level_type", "year_month"],
    "db_maintenance_log": ["run_id"],
    "liquidity_zones": ["pair", "zone_id"],
}

_TYPE_DDL = [
    (re.compile(r"\bINTEGER\b", re.I), "BIGINT"),
    (re.compile(r"\bREAL\b", re.I), "DOUBLE PRECISION"),
]
_INSERT_REPLACE_RE = re.compile(
    r"INSERT\s+OR\s+REPLACE\s+INTO\s+([A-Za-z_][\w]*)\s*\(([^)]*)\)", re.I | re.S)
_ALTER_ADD_RE = re.compile(
    r"(ALTER\s+TABLE\s+[A-Za-z_]\w*\s+ADD\s+COLUMN\s+)(?!IF\s+NOT\s+EXISTS)", re.I)


def _translate(sql: str) -> str:
    s = sql
    # PRAGMA -> harmless SELECT (no-op); caller usually ignores the result.
    if s.lstrip().upper().startswith("PRAGMA"):
        return "SELECT 1 WHERE false"

    is_ddl = bool(re.match(r"\s*CREATE\s+TABLE", s, re.I))

    # INSERT OR REPLACE -> ON CONFLICT (pk) DO UPDATE SET ...
    m = _INSERT_REPLACE_RE.search(s)
    if m:
        table = m.group(1)
        cols = [c.strip().strip('"') for c in m.group(2).split(",")]
        pk = PK_MAP.get(table.lower(), [])
        s = _INSERT_REPLACE_RE.sub(
            lambda mm: f'INSERT INTO {mm.group(1)} ({mm.group(2)})', s, count=1)
        if pk:
            setcols = [c for c in cols if c not in pk]
            set_clause = ", ".join(f'"{c}"=EXCLUDED."{c}"' for c in setcols) or \
                f'"{pk[0]}"=EXCLUDED."{pk[0]}"'
            conflict = f' ON CONFLICT ({", ".join(pk)}) DO UPDATE SET {set_clause}'
        else:
            conflict = " ON CONFLICT DO NOTHING"
        s = s.rstrip().rstrip(";") + conflict
    # INSERT OR IGNORE -> ON CONFLICT DO NOTHING
    elif re.search(r"INSERT\s+OR\s+IGNORE\s+INTO", s, re.I):
        s = re.sub(r"INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", s, flags=re.I)
        if "ON CONFLICT" not in s.upper():
            s = s.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"

    # ALTER TABLE ... ADD COLUMN -> ADD COLUMN IF NOT EXISTS
    s = _ALTER_ADD_RE.sub(lambda mm: mm.group(1) + "IF NOT EXISTS ", s)

    if is_ddl:
        for pat, repl in _TYPE_DDL:
            s = pat.sub(repl, s)

    # Placeholder + literal-% handling: escape % first, then ? -> %s.
    s = s.replace("%", "%%").replace("?", "%s")
    return s


class _Row(tuple):
    """Positional + key access like sqlite3.Row."""
    def __new__(cls, cols, vals):
        obj = super().__new__(cls, vals)
        obj._cols = cols
        return obj

    def __getitem__(self, key):
        if isinstance(key, str):
            return super().__getitem__(self._cols.index(key))
        return super().__getitem__(key)

    def keys(self):
        return list(self._cols)


class _Cursor:
    def __init__(self, pgcur):
        self._c = pgcur

    def _cols(self):
        return [d[0] for d in self._c.description] if self._c.description else []

    def execute(self, sql, params=()):
        self._c.execute(_translate(sql), tuple(params) if params else None)
        return self

    def executemany(self, sql, seq):
        self._c.executemany(_translate(sql), [tuple(p) for p in seq])
        return self

    def fetchone(self):
        r = self._c.fetchone()
        return _Row(self._cols(), r) if r is not None else None

    def fetchall(self):
        cols = self._cols()
        return [_Row(cols, r) for r in self._c.fetchall()]

    def fetchmany(self, size):
        cols = self._cols()
        return [_Row(cols, r) for r in self._c.fetchmany(size)]

    @property
    def rowcount(self):
        return self._c.rowcount

    @property
    def lastrowid(self):
        return None

    def close(self):
        self._c.close()

    def __iter__(self):
        cols = self._cols()
        for r in self._c:
            yield _Row(cols, r)


_POOL = None
_POOL_DSN = None


def _get_pool(dsn: str):
    """Lazy module-level connection pool. Reusing connections avoids the
    connect-per-query storm that otherwise exhausts postgres under the
    dashboard's concurrent endpoint load."""
    global _POOL, _POOL_DSN
    if _POOL is None or _POOL_DSN != dsn:
        import os
        from psycopg2.pool import ThreadedConnectionPool
        maxconn = int(os.environ.get("MARKET_DB_POOL_MAX", "24"))
        _POOL = ThreadedConnectionPool(1, maxconn, dsn)
        _POOL_DSN = dsn
    return _POOL


class PgConnection:
    """Thin sqlite3.Connection look-alike backed by a pooled psycopg2 conn.

    autocommit=True so a SELECT never leaves the connection 'idle in
    transaction' holding a snapshot/locks; the INSERT OR IGNORE/REPLACE writes
    are idempotent so per-statement commit is safe. close() RETURNS the
    connection to the pool instead of closing it.
    """
    def __init__(self, dsn: str):
        self._pool = _get_pool(dsn)
        self._conn = self._pool.getconn()
        self._conn.autocommit = True
        self.row_factory = None  # accepted + ignored; rows are always dual-access

    # sqlite3.Connection.execute is a shortcut that makes a cursor.
    def execute(self, sql, params=()):
        cur = _Cursor(self._conn.cursor())
        return cur.execute(sql, params)

    def executemany(self, sql, seq):
        cur = _Cursor(self._conn.cursor())
        return cur.executemany(sql, seq)

    def executescript(self, script: str):
        cur = self._conn.cursor()
        # Strip ALL `--` line comments from the whole script first, so a `;`
        # inside a comment can't cause a bad split into a bare-text fragment.
        clean = re.sub(r"--[^\n]*", "", script)
        for stmt in clean.split(";"):
            if stmt.strip():
                cur.execute(_translate(stmt))
        self._conn.commit()
        return _Cursor(cur)

    def cursor(self):
        return _Cursor(self._conn.cursor())

    def commit(self):
        pass  # autocommit — each statement is already durable

    def rollback(self):
        try:
            self._conn.rollback()
        except Exception:
            pass

    def close(self):
        # Return the connection to the pool instead of closing it. Reset any
        # aborted-transaction state first so the next borrower gets it clean.
        if self._conn is None:
            return
        try:
            if getattr(self._conn, "closed", 0) == 0:
                self._conn.rollback()
        except Exception:
            pass
        try:
            self._pool.putconn(self._conn)
        except Exception:
            try:
                self._conn.close()
            except Exception:
                pass
        self._conn = None

    # `with conn:` — under autocommit, statements are already durable; on error
    # reset the connection so it returns to the pool clean.
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.rollback()
        return False


def connect(dsn: str) -> PgConnection:
    return PgConnection(dsn)
