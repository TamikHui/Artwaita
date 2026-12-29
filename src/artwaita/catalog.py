"""The local catalog: every artwork the app knows about, kept in a SQLite file.

Nothing here depends on GTK. All calls are made from the main thread, so a single
connection is enough. The file is the offline copy of the museum's collection.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
from collections.abc import Callable, Iterable, Iterator

from . import data, sources
from .data import Artwork

log = logging.getLogger("artwaita.catalog")

SEED_VERSION = "1"  # bump when data/artworks.json changes and should be merged in again
BUSY_TIMEOUT_S = 5.0  # how long to wait for another process that holds the database
# SQLite result codes that mean the file itself is bad (the low byte of the extended code).
_DAMAGED_CODES = (getattr(sqlite3, "SQLITE_CORRUPT", 11), getattr(sqlite3, "SQLITE_NOTADB", 26))

_COLUMNS = (
    "id, title, artist, year, medium, style, origin, image_id, alt, ratio, public_domain, updated_at, "
    "source, image_path"
)
# ---- the layout of the file ---------------------------------------------------------------------------
#
# The file carries its own version (PRAGMA user_version). To change a table:
#   1. write a function `(db) -> None` that turns version N into N+1 and add it to the end of _MIGRATIONS;
#   2. bump SCHEMA_VERSION (a test fails until the two agree).
# Never edit a function that was released: files in the wild have already gone through it.
# A file of version 0 is either new or older than this scheme; the first step makes both the same.
_SCHEMA_V1 = (
    """CREATE TABLE IF NOT EXISTS artworks (
        seq INTEGER PRIMARY KEY,            -- insertion order: the order of the gallery
        id INTEGER NOT NULL UNIQUE,
        title TEXT NOT NULL,
        artist TEXT NOT NULL,
        year TEXT NOT NULL,
        medium TEXT NOT NULL,
        style TEXT NOT NULL,
        origin TEXT NOT NULL,
        image_id TEXT NOT NULL,
        alt TEXT NOT NULL,
        ratio REAL NOT NULL,
        public_domain INTEGER NOT NULL,
        updated_at TEXT NOT NULL,
        search_text TEXT NOT NULL           -- folded: lower case, no accents
    )""",
    "CREATE INDEX IF NOT EXISTS artworks_style ON artworks (style)",
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    # works met by the full pass that is running
    "CREATE TABLE IF NOT EXISTS pass_seen (id INTEGER PRIMARY KEY)",
)


def _migrate_0_to_1(db: sqlite3.Connection) -> None:
    for statement in _SCHEMA_V1:  # IF NOT EXISTS: whatever an older file already has stays as it is
        db.execute(statement)


def _migrate_1_to_2(db: sqlite3.Connection) -> None:
    """The vectors of search by description (embedding.py): one per work, made on this device."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS embeddings (
            id INTEGER PRIMARY KEY,             -- the id of the work
            updated_at TEXT NOT NULL,           -- the updated_at that the work had when its vector was made
            vec BLOB NOT NULL                   -- see vectorindex.pack()
        )"""
    )
    # A work that the museum withdraws takes its vector with it.
    db.execute(
        "CREATE TRIGGER IF NOT EXISTS artworks_forget_vector AFTER DELETE ON artworks "
        "BEGIN DELETE FROM embeddings WHERE id = OLD.id; END"
    )


FTS_TABLE = "artworks_fts"
FTS_MIN_LENGTH = 3  # the trigram index can only look for three characters or more; shorter words read every row


def _fts_supported(db: sqlite3.Connection) -> bool:
    """True if this SQLite was built with FTS5 and its trigram tokenizer (SQLite 3.34 and newer)."""
    try:
        db.execute("CREATE VIRTUAL TABLE temp._fts_probe USING fts5(x, tokenize='trigram')")
        db.execute("DROP TABLE temp._fts_probe")
        return True
    except sqlite3.OperationalError:
        return False


def _migrate_2_to_3(db: sqlite3.Connection) -> None:
    """A trigram index over search_text, so that a word of three letters or more is found without reading every row.

    The index holds no text of its own (the content stays in `artworks`); three triggers keep it in step. Without
    FTS5 nothing is made and search keeps reading every row, as before."""
    if not _fts_supported(db):
        log.info("catalog: this SQLite has no FTS5 trigram index; search reads every row")
        return
    db.execute(
        f"CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE} USING fts5("
        "search_text, content='artworks', content_rowid='seq', tokenize='trigram')"
    )
    db.execute(
        "CREATE TRIGGER IF NOT EXISTS artworks_fts_insert AFTER INSERT ON artworks BEGIN "
        f"INSERT INTO {FTS_TABLE} (rowid, search_text) VALUES (new.seq, new.search_text); END"
    )
    db.execute(
        "CREATE TRIGGER IF NOT EXISTS artworks_fts_delete AFTER DELETE ON artworks BEGIN "
        f"INSERT INTO {FTS_TABLE} ({FTS_TABLE}, rowid, search_text) VALUES ('delete', old.seq, old.search_text); END"
    )
    db.execute(  # only when the text changed: a refresh that finds the same work again writes nothing to the index
        "CREATE TRIGGER IF NOT EXISTS artworks_fts_update AFTER UPDATE OF search_text ON artworks "
        "WHEN old.search_text IS NOT new.search_text BEGIN "
        f"INSERT INTO {FTS_TABLE} ({FTS_TABLE}, rowid, search_text) VALUES ('delete', old.seq, old.search_text); "
        f"INSERT INTO {FTS_TABLE} (rowid, search_text) VALUES (new.seq, new.search_text); END"
    )
    db.execute(f"INSERT INTO {FTS_TABLE} ({FTS_TABLE}) VALUES ('rebuild')")


def _migrate_3_to_4(db: sqlite3.Connection) -> None:
    """Several museums: which one a work is from, and the path of its picture there.

    Columns are added in place (ALTER TABLE ADD COLUMN, one statement per column as SQLite has it): no row is
    rewritten and no table copied. Every work that is already there is from the Art Institute of Chicago."""
    present = {row[1] for row in db.execute("PRAGMA table_info(artworks)")}  # like IF NOT EXISTS above
    if "source" not in present:
        db.execute("ALTER TABLE artworks ADD COLUMN source TEXT NOT NULL DEFAULT 'aic'")
    if "image_path" not in present:
        db.execute("ALTER TABLE artworks ADD COLUMN image_path TEXT NOT NULL DEFAULT ''")
    db.execute("CREATE INDEX IF NOT EXISTS artworks_source ON artworks (source)")
    # For the list of styles of some museums: without it every row would be looked up, not only the index read.
    db.execute("CREATE INDEX IF NOT EXISTS artworks_style_source ON artworks (style, source, public_domain)")


_MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [
    _migrate_0_to_1,
    _migrate_1_to_2,
    _migrate_2_to_3,
    _migrate_3_to_4,
]
SCHEMA_VERSION = 4

# What search_text is made of is decided in data.py (the fold() function and the fields it joins). The catalog
# keeps a fingerprint of that work in `meta`; when the code gives another one, the column is made again from the
# other columns. Nothing has to be remembered when fold() changes.
_FINGERPRINT_KEY = "search_text_fingerprint"
_PROBE = Artwork(
    id=0, title="Ångström Œuvre ﬁne ß", artist="Rémy İstanbul Ёлка", year="ca. １８９０", medium="Ñandú",
    style="Ǆ Æsop", origin="Zürich", image_id="x", alt="", ratio=1.0,
)  # fmt: skip
SEARCH_BATCH = 2000


def search_fingerprint() -> str:
    return hashlib.sha256(_PROBE.search_text.encode("utf-8")).hexdigest()[:16]


class SchemaTooNewError(sqlite3.OperationalError):
    """The file was written by a newer Artwaita. It is healthy, so it is left exactly as it is."""


class MigrationError(sqlite3.OperationalError):
    """A step of the migration failed and was rolled back; the file is as it was before."""


_UPSERT = f"""
INSERT INTO artworks ({_COLUMNS}, search_text)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET
    title = excluded.title, artist = excluded.artist, year = excluded.year,
    medium = excluded.medium, style = excluded.style, origin = excluded.origin,
    image_id = excluded.image_id, alt = excluded.alt, ratio = excluded.ratio,
    public_domain = excluded.public_domain, updated_at = excluded.updated_at, image_path = excluded.image_path,
    search_text = excluded.search_text
"""
_INSERT_ONLY = _UPSERT.split("ON CONFLICT")[0] + "ON CONFLICT(id) DO NOTHING"


def is_damage(exc: sqlite3.DatabaseError) -> bool:
    """True only if the file is really damaged. A locked, read-only or unreachable database is a healthy
    file in trouble (sqlite3.OperationalError), and must never be moved aside."""
    code = getattr(exc, "sqlite_errorcode", None)  # Python 3.11+
    if code is not None:
        return (code & 0xFF) in _DAMAGED_CODES
    message = str(exc).lower()  # older Pythons: no error code
    return not isinstance(exc, sqlite3.OperationalError) or "malformed" in message or "not a database" in message


def default_path() -> str:
    from gi.repository import GLib

    return os.path.join(GLib.get_user_data_dir(), "artwaita", "catalog.sqlite3")


def _row(art: Artwork) -> tuple:
    return (
        art.id, art.title, art.artist, art.year, art.medium, art.style, art.origin,
        art.image_id, art.alt, art.ratio, int(art.public_domain), art.updated_at,
        art.source, art.image_path, art.search_text,
    )  # fmt: skip


def _artwork(row: tuple) -> Artwork:
    return Artwork(
        id=row[0], title=row[1], artist=row[2], year=row[3], medium=row[4], style=row[5],
        origin=row[6], image_id=row[7], alt=row[8], ratio=row[9],
        public_domain=bool(row[10]), updated_at=row[11], source=row[12], image_path=row[13],
    )  # fmt: skip


def _like(word: str) -> str:
    escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class Catalog:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self._db = self._open(path)
        # False on a SQLite without FTS5: then every word is looked for with LIKE, which is slower but finds the same.
        self._fts = self._db.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (FTS_TABLE,)).fetchone() is not None

    # ---- opening --------------------------------------------------------------

    def _open(self, path: str) -> sqlite3.Connection:
        if path != ":memory:":
            os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            return self._connect(path)
        except sqlite3.DatabaseError as exc:
            if not is_damage(exc):
                raise  # locked, read-only, disk trouble: the file is fine, so it is left exactly where it is
            # A damaged file must not keep the app from starting: keep it aside, start again.
            log.warning("catalog %s is damaged (%s), starting a new one", path, exc)
            try:
                os.replace(path, path + ".corrupt")
            except OSError:
                pass
            for suffix in ("-wal", "-shm"):  # they belong to the damaged file, not to the new one
                try:
                    os.remove(path + suffix)
                except OSError:
                    pass
            return self._connect(path)

    @staticmethod
    def _connect(path: str) -> sqlite3.Connection:
        db = sqlite3.connect(path, timeout=BUSY_TIMEOUT_S)
        try:
            db.execute("PRAGMA synchronous = NORMAL")
            if path != ":memory:":
                db.execute("PRAGMA journal_mode = WAL")
            Catalog._prepare(db)
            db.execute("SELECT COUNT(*) FROM artworks LIMIT 1").fetchone()  # fails on a damaged file
        except BaseException:
            db.close()
            raise
        return db

    # ---- the layout of the file -------------------------------------------------

    @staticmethod
    def _is_current(db: sqlite3.Connection) -> bool:
        if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            return False
        return Catalog._fingerprint_of(db) == search_fingerprint()

    @staticmethod
    def _prepare(db: sqlite3.Connection) -> None:
        """Bring the file to the layout of this version. The usual start finds nothing to do and only reads."""
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise SchemaTooNewError(f"the catalog is of version {version}, this app knows up to {SCHEMA_VERSION}")
        if version == SCHEMA_VERSION:
            try:
                if Catalog._is_current(db):
                    return
            except sqlite3.OperationalError as exc:
                if is_damage(exc):
                    raise
        # From here on it is one transaction that holds the write lock: a second process that starts at the same
        # moment waits, then finds the work done. Whatever fails leaves the file as it was.
        db.isolation_level = None  # the transaction is written out below, not guessed by the module
        try:
            db.execute("BEGIN IMMEDIATE")
            try:
                version = db.execute("PRAGMA user_version").fetchone()[0]  # read again: someone may have been first
                if version > SCHEMA_VERSION:
                    raise SchemaTooNewError(f"the catalog is of version {version}, this app knows up to {SCHEMA_VERSION}")
                for step in range(version, SCHEMA_VERSION):
                    log.info("catalog: migrating from version %d to %d", step, step + 1)
                    _MIGRATIONS[step](db)
                db.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
                if Catalog._fingerprint_of(db) != search_fingerprint():
                    Catalog._rebuild_search_text(db)
                db.execute("COMMIT")
            except BaseException as exc:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                if isinstance(exc, sqlite3.Error) and not isinstance(exc, SchemaTooNewError) and not is_damage(exc):
                    raise MigrationError(f"the catalog could not be brought to version {SCHEMA_VERSION}: {exc}") from exc
                raise
        finally:
            db.isolation_level = ""  # back to the default: `with db:` commits, as everywhere else

    @staticmethod
    def _fingerprint_of(db: sqlite3.Connection) -> str | None:
        row = db.execute("SELECT value FROM meta WHERE key = ?", (_FINGERPRINT_KEY,)).fetchone()
        return row[0] if row else None

    @staticmethod
    def _rebuild_search_text(db: sqlite3.Connection) -> None:
        """Make search_text again from the other columns (inside the caller's transaction)."""
        log.info("catalog: search_text is made again (fold() or the fields it joins have changed)")
        after = 0
        while True:
            rows = db.execute(
                f"SELECT seq, {_COLUMNS} FROM artworks WHERE seq > ? ORDER BY seq LIMIT ?", (after, SEARCH_BATCH)
            ).fetchall()
            if not rows:
                break
            db.executemany(
                "UPDATE artworks SET search_text = ? WHERE seq = ?", [(_artwork(r[1:]).search_text, r[0]) for r in rows]
            )
            after = rows[-1][0]
        db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_FINGERPRINT_KEY, search_fingerprint()),
        )

    def close(self) -> None:
        try:
            self._db.close()
        except sqlite3.Error:
            pass

    # ---- writing --------------------------------------------------------------

    def seed(self, path: str) -> None:
        """Add the works that ship with the app, once, so the first launch works offline."""
        if self.meta_get("seed_version") == SEED_VERSION:
            return
        self.upsert(data.load_catalog(path), replace=False, meta={"seed_version": SEED_VERSION})

    def upsert(
        self,
        artworks: Iterable[Artwork],
        replace: bool = True,
        meta: dict[str, str | None] | None = None,
        seen: bool = False,
    ) -> int:
        """Store the works (and `meta`, in the same transaction). Returns how many are new.

        With `seen`, the works also count as met by the full pass that is running (see unseen())."""
        artworks = list(artworks)
        before = self.max_seq()
        with self._db:
            self._db.executemany(_UPSERT if replace else _INSERT_ONLY, [_row(a) for a in artworks])
            if seen:
                self._db.executemany("INSERT OR IGNORE INTO pass_seen (id) VALUES (?)", [(a.id,) for a in artworks])
            for key, value in (meta or {}).items():
                self._set_meta(key, value)
        return self._db.execute("SELECT COUNT(*) FROM artworks WHERE seq > ?", (before,)).fetchone()[0]

    def _set_meta(self, key: str, value: str | None) -> None:
        if value is None:
            self._db.execute("DELETE FROM meta WHERE key = ?", (key,))
        else:
            self._db.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def meta_set(self, **values: str | None) -> None:
        with self._db:
            for key, value in values.items():
                self._set_meta(key, value)

    def meta_get(self, key: str, default: str | None = None) -> str | None:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    # ---- the vectors of search by description ------------------------------------------
    #
    # Everything here runs on the main thread, like the rest of the catalog: the worker that makes the vectors is
    # handed texts and hands back bytes (see semantic.py).

    def embedding_pending(
        self, after_seq: int, limit: int, museums: Iterable[str] | None = None
    ) -> list[tuple[int, Artwork]]:
        """Works after `after_seq` (in the order of the catalog) that have no vector, or whose vector was made from
        an older version of the work. Returns (seq, work) pairs."""
        only, params = self._museum_clause(museums, "a.source")
        seqs = [
            r[0]
            for r in self._db.execute(
                "SELECT a.seq FROM artworks a LEFT JOIN embeddings e ON e.id = a.id "
                f"WHERE a.seq > ? AND (e.id IS NULL OR e.updated_at != a.updated_at){only} ORDER BY a.seq LIMIT ?",
                (after_seq, *params, limit),
            )
        ]
        if not seqs:
            return []
        marks = ",".join("?" * len(seqs))
        rows = self._db.execute(f"SELECT seq, {_COLUMNS} FROM artworks WHERE seq IN ({marks}) ORDER BY seq", seqs)
        return [(r[0], _artwork(r[1:])) for r in rows]

    def embedding_put(self, rows: Iterable[tuple[int, str, bytes]]) -> None:
        """Store (id, updated_at of the work, vector) triples; a vector that was there is replaced."""
        with self._db:
            self._db.executemany("INSERT OR REPLACE INTO embeddings (id, updated_at, vec) VALUES (?, ?, ?)", list(rows))

    def embedding_count(self, museums: Iterable[str] | None = None) -> int:
        if museums is None:
            return self._db.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
        only, params = self._museum_clause(museums, "a.source")
        return self._db.execute(
            f"SELECT COUNT(*) FROM embeddings e JOIN artworks a ON a.id = e.id WHERE 1{only}", params
        ).fetchone()[0]

    def embedding_batches(self, size: int = 5000) -> Iterator[list[tuple[int, bytes]]]:
        """All vectors as (id, bytes), in blocks, in the order of the ids."""
        after = -1
        while True:
            rows = self._db.execute(
                "SELECT id, vec FROM embeddings WHERE id > ? ORDER BY id LIMIT ?", (after, size)
            ).fetchall()
            if not rows:
                return
            yield [(r[0], bytes(r[1])) for r in rows]
            after = rows[-1][0]

    def embedding_clear(self) -> None:
        with self._db:
            self._db.execute("DELETE FROM embeddings")

    def ids_matching(
        self, query: str = "", style: str | None = None, public_only: bool = False, museums: Iterable[str] | None = None
    ) -> list[int]:
        """The ids of the works that `page()` would list for this filter (what the words of the query find, in the
        style, in the public domain)."""
        where, params = self._where(query, style, public_only, 0, museums)
        return [r[0] for r in self._db.execute(f"SELECT id FROM artworks{where}", params)]

    # ---- works that are gone from the museum ------------------------------------
    #
    # A full pass over the museum's list notes every work it meets (`seen`). What it did not
    # meet is a candidate for removal: the work may be gone, may have lost its image, or may
    # only have slipped between two pages while the list moved. The caller asks the museum
    # about each candidate before it calls remove().

    def pass_reset(self) -> None:
        with self._db:
            self._db.execute("DELETE FROM pass_seen")

    def pass_mark(self, ids: Iterable[int]) -> None:
        """Count these works as met (the favorites, or works the museum confirmed)."""
        with self._db:
            self._db.executemany("INSERT OR IGNORE INTO pass_seen (id) VALUES (?)", [(i,) for i in ids])

    def unseen(self, limit: int, source: str = sources.AIC) -> list[int]:
        """Ids of up to `limit` works of one museum that the running full pass has not met, in gallery order.

        A pass reads one museum's list. The others' works are not in it, and must not look withdrawn."""
        rows = self._db.execute(
            "SELECT id FROM artworks WHERE source = ? AND id NOT IN (SELECT id FROM pass_seen) ORDER BY seq LIMIT ?",
            (source, limit),
        ).fetchall()
        return [r[0] for r in rows]

    def remove(self, ids: Iterable[int]) -> int:
        """Delete works from the catalog. Returns how many were there."""
        wanted = list(dict.fromkeys(ids))
        removed = 0
        with self._db:
            for i in range(0, len(wanted), 500):
                chunk = wanted[i : i + 500]
                marks = ",".join("?" * len(chunk))
                removed += self._db.execute(f"DELETE FROM artworks WHERE id IN ({marks})", chunk).rowcount
        return removed

    # ---- reading --------------------------------------------------------------

    def max_seq(self) -> int:
        return self._db.execute("SELECT COALESCE(MAX(seq), 0) FROM artworks").fetchone()[0]

    # `museums` is None for no restriction, or the keys of the museums whose works are wanted.

    @staticmethod
    def _museum_clause(museums: Iterable[str] | None, column: str = "source") -> tuple[str, list]:
        """An " AND …" to add to a WHERE. The "+" keeps SQLite from walking the index on source: the gallery reads
        in the order of seq, and an index of a few values would make it sort, or give up the word index."""
        if museums is None:
            return "", []
        wanted = list(museums)
        return f" AND +{column} IN ({','.join('?' * len(wanted))})", wanted

    def narrows(self, museums: Iterable[str]) -> bool:
        """Is there a work of a museum that is not among `museums`?"""
        return any(
            self._db.execute("SELECT EXISTS(SELECT 1 FROM artworks WHERE source = ?)", (key,)).fetchone()[0]
            for key in sources.NUMBERS
            if key not in set(museums)
        )

    def ids_of(self, source: str) -> list[int]:
        return [r[0] for r in self._db.execute("SELECT id FROM artworks WHERE source = ?", (source,))]

    def _where(
        self, query: str, style: str | None, public_only: bool, after_seq: int, museums: Iterable[str] | None = None
    ) -> tuple[str, list]:
        clauses: list[str] = []
        params: list = []
        indexed: list[str] = []  # the words that the trigram index can look for, as one FTS5 expression
        for word in data.search_words(query):
            variants = data.search_variants(word)  # the word, and what it means in English
            if self._fts and all(len(v) >= FTS_MIN_LENGTH for v in variants):
                quoted = ['"' + v.replace('"', '""') + '"' for v in variants]  # a phrase: found as a substring
                indexed.append("(" + " OR ".join(quoted) + ")")
                continue
            like = "search_text LIKE ? ESCAPE '\\'"
            clauses.append(like if len(variants) == 1 else "(" + " OR ".join([like] * len(variants)) + ")")
            params.extend(_like(v) for v in variants)
        if indexed:
            clauses.insert(0, f"seq IN (SELECT rowid FROM {FTS_TABLE} WHERE {FTS_TABLE} MATCH ?)")
            params.insert(0, " AND ".join(indexed))
        if style:
            clauses.append("style = ?")
            params.append(style)
        if public_only:
            clauses.append("public_domain = 1")
        if after_seq:
            clauses.append("seq > ?")
            params.append(after_seq)
        only, wanted = self._museum_clause(museums)
        if only:
            clauses.append(only.removeprefix(" AND "))
            params.extend(wanted)
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", params

    def count(
        self,
        query: str = "",
        style: str | None = None,
        public_only: bool = False,
        after_seq: int = 0,
        museums: Iterable[str] | None = None,
    ) -> int:
        where, params = self._where(query, style, public_only, after_seq, museums)
        return self._db.execute(f"SELECT COUNT(*) FROM artworks{where}", params).fetchone()[0]

    def page(
        self,
        query: str = "",
        style: str | None = None,
        public_only: bool = False,
        offset: int = 0,
        limit: int = 100,
        museums: Iterable[str] | None = None,
    ) -> list[Artwork]:
        where, params = self._where(query, style, public_only, 0, museums)
        rows = self._db.execute(
            f"SELECT {_COLUMNS} FROM artworks{where} ORDER BY seq LIMIT ? OFFSET ?", [*params, limit, offset]
        ).fetchall()
        return [_artwork(r) for r in rows]

    def styles(self, public_only: bool = False, museums: Iterable[str] | None = None) -> list[str]:
        """Styles ordered by popularity, then alphabetically."""
        extra = " AND public_domain = 1" if public_only else ""
        only, params = self._museum_clause(museums)
        rows = self._db.execute(
            f"SELECT style FROM artworks WHERE style != ''{extra}{only} GROUP BY style ORDER BY COUNT(*) DESC, style",
            params,
        ).fetchall()
        return [r[0] for r in rows]

    def get_many(self, ids: Iterable[int]) -> dict[int, Artwork]:
        wanted = list(dict.fromkeys(ids))
        found: dict[int, Artwork] = {}
        for i in range(0, len(wanted), 500):  # SQLite limits the number of parameters
            chunk = wanted[i : i + 500]
            marks = ",".join("?" * len(chunk))
            for row in self._db.execute(f"SELECT {_COLUMNS} FROM artworks WHERE id IN ({marks})", chunk):
                found[row[0]] = _artwork(row)
        return found

    def get_ordered(self, ids: Iterable[int]) -> list[Artwork]:
        """The works with these ids, in the order of `ids`. An id that is not in the catalog (anymore) is skipped."""
        wanted = list(ids)
        found = self.get_many(wanted)
        return [found[i] for i in wanted if i in found]

    def get(self, art_id: int) -> Artwork | None:
        return self.get_many([art_id]).get(art_id)

    def updated_at_of(self, ids: Iterable[int]) -> dict[int, str]:
        wanted = list(ids)
        found: dict[int, str] = {}
        for i in range(0, len(wanted), 500):
            chunk = wanted[i : i + 500]
            marks = ",".join("?" * len(chunk))
            for art_id, updated in self._db.execute(f"SELECT id, updated_at FROM artworks WHERE id IN ({marks})", chunk):
                found[art_id] = updated
        return found
