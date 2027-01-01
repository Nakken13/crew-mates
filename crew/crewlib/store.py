# -*- coding: utf-8 -*-
"""Local store shared by every session and worktree (docs/v2/V2_TARGET_ARCHITECTURE.md, D2).

One disposable SQLite file, `<main checkout>/crew/.local/crew.db`. A module declares its own
tables with a function and passes it to `open()`:

    def tables():
        return store.Tables("usage", [["CREATE TABLE usage(at REAL, tokens INTEGER)"]], {"usage": "at"})

    with store.open(tables) as st:
        done = st.write(lambda db: db.execute("INSERT INTO usage VALUES (?, ?)", (now, 12)))
        rows = st.read("SELECT sum(tokens) FROM usage")

What the machine does wrong (locked, full, read-only, corrupt...) never raises: `write()` gives
False, `read()` None, and `reason` says why. A bug of the caller (bad SQL, constraint) raises.
A corrupt database is set aside and recreated, ready for the next call. One upgraded by a newer engine (another worktree)
is left untouched: the store is then unavailable to this engine.
Command: `store info | prune | purge --yes`.
"""
import argparse
import collections
import contextlib
import datetime
import json
import os
import pathlib
import re
import shutil
import sqlite3
import stat
import time
import urllib.parse

import crewlib

# `migrations`: list of migrations, each a list of SQL statements; append, never edit a released one.
# `retention`: {table: column holding epoch seconds}, the rows `prune` may delete; a change needs a migration.
Tables = collections.namedtuple("Tables", "module migrations retention", defaults=({},))

# Tables of the store itself; PRAGMA user_version = number of these applied.
MIGRATIONS = [
    ["CREATE TABLE store_module(name TEXT PRIMARY KEY, version INTEGER NOT NULL, retention TEXT NOT NULL)"],
]
DAY_SEC = 86400
ROWS_DAYS = 180
LOGS_DAYS = 14
MAX_BYTES = 200 * 1024 * 1024
KEPT_ASIDE = 2
LIVE_FILES = ("crew.db", "crew.db-wal", "crew.db-shm")
ASIDE_RE = re.compile(r"crew\.db\.bad-[\d-]+")
WAIT_SEC = 10.0
IN_USE_WAIT_SEC = 1.0

_BUSY = {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
_CORRUPT = {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}
_MACHINE = _BUSY | _CORRUPT | {sqlite3.SQLITE_CORRUPT_VTAB, sqlite3.SQLITE_PERM, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL,
                               sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_PROTOCOL, sqlite3.SQLITE_NOLFS}


def local_dir():
    return pathlib.Path(crewlib.main_root()) / "crew" / ".local"


def _code(exc):
    """Primary SQLite result code of an exception, None if it has none. CORRUPT_VTAB stays apart:
    a search index out of step with its table, in a healthy database."""
    code = getattr(exc, "sqlite_errorcode", None)
    return code if code in (None, sqlite3.SQLITE_CORRUPT_VTAB) else code & 0xFF


def _inode(path):
    """Identity of the file now at `path`, None if there is none or it cannot be reached."""
    try:
        return path.stat().st_ino
    except OSError:
        return None


def _retry(action, seconds):
    """`action()`, repeated while another process is in the way (SQLite does not apply its busy
    timeout to a journal mode change; Windows refuses to rename an open file)."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            return action()
        except (sqlite3.OperationalError, PermissionError) as exc:
            if (isinstance(exc, sqlite3.Error) and _code(exc) not in _BUSY) or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def _connect(path, timeout):
    return sqlite3.connect(path, timeout=timeout, isolation_level=None)  # transactions are explicit


@contextlib.contextmanager
def _transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:  # some errors (disk full) already rolled back
            db.execute("ROLLBACK")
        raise


@contextlib.contextmanager
def _setup_lock(folder, timeout, shared=False):
    """One process at a time creates, migrates or replaces the database. An SQLite lock on a side
    file: released by the system when its holder dies, so there is no stale lock to guess.
    `shared`: to open or close the database, several at a time, never while it is being replaced. SQLite finds
    `-wal` and `-shm` by name, and its last close deletes them by name: they could be those of the new database."""
    if shared and os.name == "nt":  # an open file is never renamed there, and waiting would block the replacement
        yield
        return
    with contextlib.closing(_connect(folder / "setup.lock", timeout)) as db:
        db.execute("BEGIN" if shared else "BEGIN EXCLUSIVE")
        if shared:
            db.execute("SELECT count(*) FROM sqlite_master").fetchone()  # `BEGIN` alone locks nothing
        yield


def _use_wal(db):
    try:
        _retry(lambda: db.execute("PRAGMA journal_mode=WAL").fetchall(), IN_USE_WAIT_SEC)
    except sqlite3.OperationalError:
        pass  # refused (network drive...): the default journal is slower but as safe


def _aside_files(folder):
    """Replaced databases, oldest first."""
    return sorted(p for p in folder.glob("crew.db.bad-*") if ASIDE_RE.fullmatch(p.name))


def _wal_of(path):
    return path.with_name(path.name + "-wal")


def _set_aside(path):
    """Rename a corrupt database, keep the last ones, return the new name. Windows refuses while
    another session has it open; elsewhere that session notices and follows (`_attempt`)."""
    target = path.with_name(f"{path.name}.bad-{datetime.datetime.now():%Y%m%d-%H%M%S-%f}")
    # The database first: SQLite drops a WAL found without its database, instead of replaying it.
    _retry(lambda: os.replace(path, target), IN_USE_WAIT_SEC)
    with contextlib.suppress(FileNotFoundError):
        _retry(lambda: os.replace(_wal_of(path), _wal_of(target)), IN_USE_WAIT_SEC)
    path.with_name(path.name + "-shm").unlink(missing_ok=True)
    for old in _aside_files(path.parent)[:-KEPT_ASIDE]:
        old.unlink(missing_ok=True)
        _wal_of(old).unlink(missing_ok=True)
    return target.name


def prepare_local_dir():
    """`crew/.local`, created if needed. OSError without a crew project: a repository may have a `crew/` of its own."""
    if not crewlib.has_project():
        raise OSError(f"no crew project in {crewlib.main_root()}")
    folder = local_dir()
    folder.mkdir(exist_ok=True)
    ignore = folder / ".gitignore"
    if not ignore.exists() or not ignore.stat().st_size:  # empty: the disk was full
        ignore.write_text("*\n", encoding="utf-8")
    return folder


class _Newer(OSError):
    """The database was upgraded by a newer engine."""

    def __init__(self, what, version, known):
        super().__init__(f"newer {what} schema ({version}, this engine knows {known}): update crew-mates here")


def _versions(db):
    """(version of the store's own tables, {module: version})."""
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > len(MIGRATIONS):  # before any query: its tables may have another shape
        raise _Newer("store", version, len(MIGRATIONS))
    return version, dict(db.execute("SELECT name, version FROM store_module")) if version else {}


class Store:
    """Use `open()`. `ok`: usable. `reason`: why the last operation (or the opening) failed.
    `replaced`: name given to a corrupt database that this object set aside."""

    def __init__(self, tables, timeout):
        self.path = local_dir() / "crew.db"
        self.ok, self.reason, self.replaced = False, None, None
        self._tables, self._timeout, self._db, self._opened = tables, timeout, None, None
        self._start()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    def close(self):
        # No lock once the file was renamed or deleted: SQLite sees it and deletes no side file.
        if self._db is not None and _inode(self.path) == self._opened:
            wait = min(self._timeout, IN_USE_WAIT_SEC)
            with contextlib.suppress(sqlite3.Error), _setup_lock(self.path.parent, wait, shared=True):
                self._disconnect()
        self._disconnect()

    def _disconnect(self):
        """`close()` without the setup lock, or for a caller that holds it."""
        self.ok = False
        if self._db is not None:
            self._db.close()
            self._db = None

    def write(self, work):
        """Run `work(connection)` in one transaction. True once committed, else False."""
        def attempt(db):
            with _transaction(db):
                work(db)
            return True
        return self._attempt(attempt) or False

    def read(self, sql, params=()):
        """All the rows, None when unavailable."""
        return self._attempt(lambda db: db.execute(sql, params).fetchall())

    def _attempt(self, action):
        if self.ok and _inode(self.path) != self._opened:  # replaced or purged by another session
            self._start()
        if not self.ok:
            return None
        try:
            result = action(self._db)
        except sqlite3.Error as exc:
            if _code(exc) not in _MACHINE:
                raise
            self.reason = str(exc)
            if _code(exc) in _CORRUPT:
                self.close()
                self._start(corrupt=self._opened)
                if self.ok:  # not replayed: an empty database is no answer
                    self.reason = f"{exc}: database replaced by an empty one, call again"
            return None
        self.reason = None
        return result

    def _start(self, corrupt=None):
        """Open, and if needed create, migrate or replace. `corrupt`: inode of a file known to be so."""
        try:
            folder = prepare_local_dir()
            with _setup_lock(folder, self._timeout, shared=True):
                state = self._load(corrupt)
            if state != "ready":
                with _setup_lock(folder, self._timeout):
                    state = self._load(corrupt)  # again: another process may have done the work
                    if state == "corrupt":
                        self.replaced = _set_aside(self.path)
                        state = self._load()
                    if state == "outdated":
                        self._migrate()
            if self._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                self._db.execute("PRAGMA synchronous=NORMAL")  # a power cut may lose the last commits, never the file
            self.ok, self.reason = True, None
        except (sqlite3.Error, OSError) as exc:
            self.close()
            if isinstance(exc, sqlite3.Error) and _code(exc) not in _MACHINE:
                raise
            self.reason = f"local store unavailable: {exc}"

    def _load(self, corrupt=None):
        """Connect and return `ready`, `outdated` or `corrupt` (then closed). The caller holds the setup lock."""
        deadline = time.monotonic() + self._timeout
        while True:
            self._disconnect()
            before = _inode(self.path)
            if corrupt is not None and before == corrupt:
                return "corrupt"
            self._db = _connect(self.path, self._timeout)
            self._opened = before or _inode(self.path)
            try:
                state = self._schema_state()
            except sqlite3.DatabaseError as exc:
                if _code(exc) in _CORRUPT:
                    self._disconnect()
                    return "corrupt"
                # Deleted since the connection by `purge`, which takes no lock: SQLite no longer finds the file by
                # its name when it creates the `-wal`, and reports an I/O error. Open what is there now.
                if _inode(self.path) == self._opened or time.monotonic() >= deadline:
                    raise
                continue
            if _inode(self.path) == self._opened:  # else replaced (Windows) or purged while it was being opened
                return state

    def _schema_state(self):
        version, modules = _versions(self._db)
        outdated = version < len(MIGRATIONS)
        for t in self._tables:
            have, known = modules.get(t.module, 0), len(t.migrations)
            if have > known:
                raise _Newer(f"`{t.module}`", have, known)
            outdated = outdated or have < known
        return "outdated" if outdated else "ready"

    def _migrate(self):
        db = self._db
        _use_wal(db)
        with _transaction(db):
            version, modules = _versions(self._db)
            for statement in (s for migration in MIGRATIONS[version:] for s in migration):
                db.execute(statement)
            db.execute(f"PRAGMA user_version = {len(MIGRATIONS)}")
            for t in self._tables:
                for statement in (s for migration in t.migrations[modules.get(t.module, 0):] for s in migration):
                    db.execute(statement)
                db.execute("INSERT OR REPLACE INTO store_module VALUES (?, ?, ?)",
                           (t.module, len(t.migrations), json.dumps(t.retention)))


def open(*tables, timeout=None):  # noqa: A001 - read as `store.open`
    """Store with the tables of the given functions, up to date. Check `ok`, or just use it.
    `timeout`: seconds to wait for another session's transaction or setup (default WAIT_SEC)."""
    return Store([declare() for declare in tables], WAIT_SEC if timeout is None else timeout)


# --- command ----------------------------------------------------------------

def _files(folder):
    """[(path, stat)] of the regular files directly in `folder`; [] if it is a link or missing."""
    found = []
    if folder.is_dir() and _is_own(folder):
        for path in folder.iterdir():
            with contextlib.suppress(OSError):  # deleted meanwhile
                info = path.lstat()
                if stat.S_ISREG(info.st_mode):
                    found.append((path, info))
    return found


def _is_own(path):
    """`path` is really inside the project's crew/.local (or is it): no link or junction on the way."""
    base = os.path.join(os.path.realpath(local_dir().parent), ".local")
    expected = os.path.normpath(os.path.join(base, os.path.relpath(path, local_dir())))
    return os.path.normcase(os.path.realpath(path)) == os.path.normcase(expected)


def _size(local):
    """Bytes of the regular files under crew/.local, links not followed."""
    folders = [local, *(p for p in local.iterdir() if p.is_dir())] if local.is_dir() else []
    return sum(info.st_size for folder in folders for _, info in _files(folder))


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _read_only(path):
    """Connection that creates no file: SQLite writes a `-shm` even to read a WAL database, unless
    told that nobody else is using it, which holds when there is no WAL."""
    wal = _wal_of(path)
    alone = not wal.exists() or wal.stat().st_size == 0
    name = path.as_posix()
    uri = "file://" + ("" if name.startswith("/") else "/") + urllib.parse.quote(name)
    return sqlite3.connect(uri + ("?immutable=1" if alone else "?mode=ro"), uri=True, timeout=IN_USE_WAIT_SEC)


def info():
    """State of the store, without creating, repairing or writing anything (SQLite may refresh its
    `-shm` side file when a session is using the store or was killed)."""
    local = local_dir()
    path = local / "crew.db"
    out = {"ok": True, "path": str(path), "state": "missing", "size_bytes": _size(local), "schema": {}, "tables": {},
           "set_aside": [p.name for p in _aside_files(local)]}
    if not path.exists():
        return out
    try:
        with contextlib.closing(_read_only(path)) as db:
            version, modules = _versions(db)
            out["schema"] = {"store": version, **modules}
            names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'"
                                              " AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name")]
            out["tables"] = {n: db.execute(f"SELECT count(*) FROM {_quote(n)}").fetchone()[0] for n in names}
        out["state"] = "ok"
    except _Newer as exc:
        out.update(state="newer", reason=str(exc))
    except (sqlite3.Error, OSError) as exc:
        out.update(state="corrupt" if _code(exc) in _CORRUPT else "unavailable", reason=str(exc))
    return out


class _StillOver(Exception):
    """Rolls back deletions that would not be enough."""


def _pages(db):
    """(bytes the database needs once compacted, bytes to give back), pending deletions included."""
    pages, free, size = (db.execute(f"PRAGMA {p}").fetchone()[0] for p in ("page_count", "freelist_count", "page_size"))
    return (pages - free) * size, free * size


def _prune_rows(st, room):
    """Delete the rows past their retention, then the oldest ones until the database fits in
    `room()` bytes; when even that is not enough, those are kept. {table: rows deleted}."""

    def columns(db):  # read in each transaction: another session may have purged the store
        return {table: column for (retention,) in db.execute("SELECT retention FROM store_module")
                for table, column in json.loads(retention).items()}

    def delete(db, until, count):
        for table, column in columns(db).items():
            count[table] += db.execute(f"DELETE FROM {_quote(table)} WHERE {_quote(column)} <= ?", (until,)).rowcount

    def fit(db, limit, count):
        dates = " UNION ALL ".join(f"SELECT {_quote(c)} AS at FROM {_quote(t)} WHERE {_quote(c)} IS NOT NULL"
                                   for t, c in columns(db).items())
        while (used := _pages(db)[0]) > limit:
            total, newest = db.execute(f"SELECT count(*), max(at) FROM ({dates})").fetchone() if dates else (0, None)
            # A share of the rows, never of the time span: rows are not spread evenly over time.
            # Several rounds, each closer, but few: each one reads the whole tables under the write lock.
            share = int(total * max(0.01, 0.8 * (used - limit) / used))
            until = total and db.execute(f"SELECT at FROM ({dates}) ORDER BY at LIMIT 1 OFFSET ?", (share,)).fetchone()[0]
            if not total or until >= newest:
                raise _StillOver
            delete(db, until, count)

    expired, extra = collections.Counter(), collections.Counter()
    if not st.write(lambda db: delete(db, time.time() - ROWS_DAYS * DAY_SEC, expired)):
        return {}
    limit = room()
    with contextlib.suppress(_StillOver):
        if st.write(lambda db: fit(db, limit, extra)):
            expired += extra
    return dict(+expired)  # `+` drops the zero counts


def prune():
    """Apply the retention, then the size ceiling: logs and replaced databases first, then usage
    rows, which cannot be rebuilt. Rows without a declared retention are never deleted."""
    local = local_dir()
    out = {"ok": True, "rows": {}, "files": [], "replaced": None, "size_before": _size(local)}

    def drop(path):
        with contextlib.suppress(OSError):  # still open on Windows: next time
            path.unlink()
            out["files"].append(path.relative_to(local).as_posix())
            return True

    def room(needed=0):
        """Bytes left to the database, once enough old files are gone for it to have `needed`."""
        top, logs = _files(local), _files(local / "logs")
        others = _size(local) - sum(i.st_size for p, i in top if p.name in LIVE_FILES)
        aside = {p.name for p in _aside_files(local)}
        spare = logs + [f for f in top if f[0].name.removesuffix("-wal") in aside]
        for path, entry in sorted(spare, key=lambda f: f[1].st_mtime):
            if others + needed <= MAX_BYTES:
                break
            if drop(path):
                others -= entry.st_size
        return MAX_BYTES - others

    for path, entry in _files(local / "logs"):
        if entry.st_mtime < time.time() - LOGS_DAYS * DAY_SEC:
            drop(path)
    if not (local / "crew.db").exists():
        room()
    else:
        with open() as st:
            out["rows"] = _prune_rows(st, lambda: room((st._attempt(_pages) or (0, 0))[0]))
            out["replaced"] = st.replaced
            if st.reason and not st.replaced:
                out.update(ok=False, error=st.reason)
            used, free = st._attempt(_pages) or (0, 0)
            if free * 10 > used or (free and _size(local) > MAX_BYTES):  # refused while another session reads
                st._attempt(lambda db: db.execute("VACUUM"))
                st.read("PRAGMA wal_checkpoint(TRUNCATE)")
    out["size_after"] = _size(local)
    out["over_limit"] = out["size_after"] > MAX_BYTES
    return out


def purge(path, yes=False):
    """Delete the whole crew/.local folder, and nothing else: `path` must be that folder."""
    local = local_dir()
    if os.path.abspath(path) != os.path.abspath(local) or (os.path.lexists(local) and not _is_own(local)):
        return {"ok": False, "error": f"refused: {path} is not the real folder {local} (link or other path)"}
    if not yes:
        return {"ok": False, "error": f"this deletes {local} (usage history, checkpoints, logs): add --yes"}
    if not local.exists():
        return {"ok": True, "deleted": None}
    try:
        try:
            (local / "crew.db").unlink(missing_ok=True)  # first: Windows refuses it when a session uses it
        except PermissionError as exc:
            return {"ok": False, "error": f"the store is in use, nothing deleted: {exc}"}
        shutil.rmtree(local)
    except OSError as exc:
        return {"ok": False, "error": f"partly deleted: {exc}"}
    return {"ok": True, "deleted": str(local)}


def cli(argv):
    parser = argparse.ArgumentParser(prog="crew_tools.py store")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("info", help="size, schema, rows per table (writes nothing)")
    actions.add_parser("prune", help=f"delete rows older than {ROWS_DAYS} days, logs older than {LOGS_DAYS} days")
    actions.add_parser("purge", help="delete crew/.local").add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)
    return {"info": info, "prune": prune, "purge": lambda: purge(local_dir(), args.yes)}[args.action]()
