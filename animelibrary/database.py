import json
import os
import sqlite3
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from contextlib import closing
from pathlib import Path

from .files import path_key, signature
from .models import CollectionStats, ImageRecord, ScanError, ScanMetrics, ScanProgress
from .tag_store import CATALOG_START, ensure_tag
from .tagging import normalized_tag


SCHEMA_VERSION = 25
RESUMABLE = ("running", "cancelled", "interrupted", "incomplete")
IDENTITY_FIELDS = ("size", "modified_ns", "created_ns", "changed_ns", "device", "inode")

UPSERT_IMAGE = """
INSERT INTO images (
    path_key, path, name, directory, extension, size, modified_ns, created_ns,
    changed_ns, device, inode, format, width, height, sha256, header_error, seen_run
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(path_key) DO UPDATE SET
    path = excluded.path, name = excluded.name, directory = excluded.directory,
    extension = excluded.extension, size = excluded.size,
    modified_ns = excluded.modified_ns, created_ns = excluded.created_ns,
    changed_ns = excluded.changed_ns, device = excluded.device, inode = excluded.inode,
    format = excluded.format, width = excluded.width, height = excluded.height,
    sha256 = excluded.sha256, header_error = excluded.header_error,
    seen_run = excluded.seen_run, present = 1
"""


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.create_function("normalized_tag", 1, normalized_tag, deterministic=True)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute("PRAGMA temp_store = MEMORY")
    return conn


def initialize(path: Path) -> None:
    with closing(connect(path)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if not 0 <= version <= SCHEMA_VERSION:
            raise ValueError(f"La versión {version} del catálogo no es compatible.")
        if version == SCHEMA_VERSION:
            return

        scripts = ["schema_v25.sql"]
        if version < 24:
            scripts.insert(0, "schema_v24.sql")
        if version < 23:
            scripts.insert(0, "schema_v23.sql")
        if version < 22:
            scripts.insert(0, "schema_v22.sql")
        if version < 21:
            scripts.insert(0, "schema_v21.sql")
        if version < 20:
            scripts.insert(0, "schema_v20.sql")
        if version < 19:
            scripts.insert(0, "schema_v19.sql")
        if version < 18:
            scripts.insert(0, "schema_v18.sql")
        if version < 17:
            scripts.insert(0, "schema_v17.sql")
        if version < 16:
            scripts.insert(0, "schema_v16.sql")
        if version < 15 or not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='manual_type_changes'"
        ).fetchone():
            scripts.insert(0, "schema_v15_people.sql")
        if version < 15:
            scripts.insert(0, "schema_v15.sql")
        if version < 14:
            scripts.insert(0, "schema_v14.sql")
        if version < 13:
            scripts.insert(0, "schema_v13.sql")
        if version < 12:
            scripts.insert(0, "schema_v12.sql")
        if version < 11:
            scripts.insert(0, "schema_v11.sql")
        if version < 10:
            scripts.insert(0, "schema_v10.sql")
        if version < 9:
            scripts.insert(0, "schema_v9.sql")
        if version < 8:
            scripts.insert(0, "schema_v8.sql")
        if version < 7:
            scripts.insert(0, "schema_v7.sql")
        if version < 6:
            scripts.insert(0, "schema_v6.sql")
        if version < 5:
            scripts.insert(0, "schema_v5.sql")
        if version < 4:
            scripts.insert(0, "schema_v4.sql")
        if version < 3:
            scripts.insert(0, "schema_v3.sql")
        if version < 2:
            scripts.insert(0, "schema_v2.sql")
        if version == 0:
            conn.execute("PRAGMA journal_mode = WAL")
            scripts.insert(0, "schema.sql")
        with conn:
            conn.executescript("BEGIN IMMEDIATE;\n" + "\n".join(
                Path(__file__).with_name(script).read_text(encoding="utf-8")
                for script in scripts
            ))
            if version < 7:
                for kind, name, aliases in CATALOG_START:
                    tag_id = ensure_tag(conn, kind, name)
                    conn.executemany(
                        "INSERT OR IGNORE INTO tag_names VALUES (?,?)",
                        ((normalized_tag(alias), tag_id) for alias in aliases),
                    )
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


class Catalog:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.has_performance = any(row["name"] == "performance" for row in conn.execute("PRAGMA table_info(scans)"))

    def recover_interrupted(self) -> None:
        with self.conn:
            self.conn.execute("UPDATE scans SET status = 'interrupted' WHERE status = 'running'")

    def latest(self) -> ScanProgress | None:
        row = self.conn.execute("SELECT id FROM scans ORDER BY id DESC LIMIT 1").fetchone()
        return self.progress(row["id"]) if row is not None else None

    def progress(self, scan_id: int, directory: Path | None = None) -> ScanProgress:
        row = self.conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
        return ScanProgress(
            id=row["id"], roots=tuple(Path(root) for root in json.loads(row["roots"])),
            status=row["status"], found=row["found"], indexed=row["indexed"],
            duplicates=row["duplicates"], errors=row["errors"], queued=row["queued"],
            visited=row["visited"], missing=row["missing"], current_directory=directory,
            metrics=ScanMetrics(**json.loads(row["performance"])) if self.has_performance else ScanMetrics(),
        )

    def save_performance(self, scan_id, metrics):
        if self.has_performance:
            with self.conn:
                self.conn.execute("UPDATE scans SET performance=? WHERE id=?", (json.dumps(asdict(metrics)), scan_id))

    def start(self, roots: tuple[Path, ...]) -> int:
        with self.conn:
            latest = self.latest()
            if latest is not None and latest.status in RESUMABLE:
                self.conn.execute(
                    """UPDATE scans SET status = 'abandoned', finished_at = CURRENT_TIMESTAMP
                       WHERE id = ?""",
                    (latest.id,),
                )
                self.conn.execute("DELETE FROM scan_directories WHERE scan_id = ?", (latest.id,))
            cursor = self.conn.execute(
                "INSERT INTO scans(roots, status, queued) VALUES (?, 'running', ?)",
                (json.dumps([str(root) for root in roots]), len(roots)),
            )
            scan_id = cursor.lastrowid
            self.conn.executemany(
                "INSERT INTO scan_directories(scan_id, path_key, path) VALUES (?, ?, ?)",
                ((scan_id, path_key(root), str(root)) for root in roots),
            )
        return scan_id

    def resume(self, scan_id: int) -> ScanProgress:
        latest = self.latest()
        if latest is None or latest.id != scan_id or latest.status not in RESUMABLE:
            raise ValueError("El escaneo solicitado ya no se puede reanudar.")
        with self.conn:
            self.conn.execute(
                """UPDATE scan_directories SET status = 'pending'
                   WHERE scan_id = ? AND status = 'failed'""", (scan_id,),
            )
            self.conn.execute(
                """UPDATE scans SET status = 'running', failed = 0, finished_at = NULL
                   WHERE id = ?""", (scan_id,),
            )
        return self.progress(scan_id)

    def set_status(self, scan_id: int, status: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE scans SET status = ?, finished_at = CURRENT_TIMESTAMP WHERE id = ?",
                (status, scan_id),
            )

    def next_directory(self, scan_id: int) -> tuple[int, Path] | None:
        row = self.conn.execute(
            """SELECT id, path FROM scan_directories WHERE scan_id = ? AND status = 'pending'
               ORDER BY id LIMIT 1""",
            (scan_id,),
        ).fetchone()
        return (row["id"], Path(row["path"])) if row else None

    def finish_directory(self, scan_id: int, dir_id: int, failed: bool) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE scan_directories SET status = ? WHERE id = ?",
                ("failed" if failed else "done", dir_id),
            )
            self.conn.execute(
                "UPDATE scans SET visited = visited + ?, failed = failed + ? WHERE id = ?",
                (int(not failed), int(failed), scan_id),
            )

    def invalidate_root(self, scan_id: int, root: Path) -> bool:
        with self.conn:
            changed = self.conn.execute(
                """UPDATE scan_directories SET status = 'failed'
                   WHERE scan_id = ? AND path_key = ? AND status = 'done'""",
                (scan_id, path_key(root)),
            ).rowcount
            if changed:
                self.conn.execute(
                    "UPDATE scans SET visited = visited - 1, failed = failed + 1 WHERE id = ?",
                    (scan_id,),
                )
        return bool(changed)

    def previous_many(self, paths: list[Path]) -> dict[str, sqlite3.Row]:
        return {row["path_key"]: row for row in self.conn.execute(
            """SELECT i.path_key, seen_run, size, modified_ns, created_ns, changed_ns, device, inode,
                      format, width, height, sha256, header_error
               FROM json_each(?) keys JOIN images i ON i.path_key=keys.value""",
            (json.dumps([path_key(path) for path in paths]),),
        )}

    @staticmethod
    def unchanged(record: ImageRecord, previous: sqlite3.Row | None) -> bool:
        return (
            previous is not None and previous["sha256"] is not None and
            signature(record) == tuple(previous[field] for field in IDENTITY_FIELDS)
        )

    def save_batch(
        self,
        scan_id: int,
        directories: list[Path],
        images: list[tuple[ImageRecord, sqlite3.Row | None]],
        errors: list[ScanError],
        *,
        metrics: ScanMetrics | None = None,
    ) -> None:
        found = indexed = duplicates = 0
        with self.conn:
            queued = self.conn.executemany(
                "INSERT OR IGNORE INTO scan_directories(scan_id, path_key, path) VALUES (?, ?, ?)",
                ((scan_id, path_key(path), str(path)) for path in directories),
            ).rowcount
            hashes = {
                digest for record, previous in images
                for digest in (record.digest, previous["sha256"] if previous is not None else None)
                if digest is not None
            }
            peers = Counter()
            if hashes:
                placeholders = ",".join("?" for _ in hashes)
                peers.update(dict(self.conn.execute(
                    f"""SELECT sha256,count(*) FROM images WHERE seen_run=? AND sha256 IN ({placeholders})
                        GROUP BY sha256""", (scan_id, *hashes),
                )))
            same = []
            changed = []
            for record, previous in images:
                seen = previous is not None and previous["seen_run"] == scan_id
                old_hash = previous["sha256"] if seen else None
                key = path_key(record.path)
                if not seen:
                    found += 1
                if previous is not None and previous["sha256"] is not None and record.digest is None:
                    # An unreadable entry still occupies its last registered path.
                    self.conn.execute("UPDATE images SET seen_run=? WHERE path_key=?", (scan_id, key))
                    if not seen:
                        indexed += 1
                        digest = previous["sha256"]
                        duplicates += peers[digest] > 0
                        peers[digest] += 1
                    continue
                if old_hash != record.digest:
                    indexed += int(record.digest is not None) - int(old_hash is not None)
                    if record.digest is not None:
                        duplicates += peers[record.digest] > 0
                        peers[record.digest] += 1
                    if old_hash is not None:
                        duplicates -= peers[old_hash] > 1
                        peers[old_hash] -= 1
                names = (str(record.path), record.path.name, str(record.path.parent), record.path.suffix.lower())
                if self.unchanged(record, previous) and record.digest == previous["sha256"]:
                    same.append((*names, scan_id, key))
                else:
                    changed.append((
                        key, *names, *signature(record), record.format, record.width, record.height,
                        record.digest, record.header_error, scan_id,
                    ))
            self.conn.executemany(
                """UPDATE images SET path=?,name=?,directory=?,extension=?,seen_run=?,present=1,
                   location_detached=0 WHERE path_key=?""", same,
            )
            self.conn.executemany(UPSERT_IMAGE + ", location_detached=0", changed)

            error_count = self.conn.executemany(
                """INSERT OR IGNORE INTO scan_errors(scan_id, path_key, path, kind, message)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    (scan_id, path_key(error.path), str(error.path), error.kind, error.message)
                    for error in errors
                ),
            ).rowcount
            self.conn.execute(
                """UPDATE scans SET found = found + ?, indexed = indexed + ?,
                   duplicates = duplicates + ?, errors = errors + ?, queued = queued + ?
                   WHERE id = ?""",
                (found, indexed, duplicates, error_count, queued, scan_id),
            )
            if self.has_performance and metrics is not None:
                self.conn.execute("UPDATE scans SET performance=? WHERE id=?", (json.dumps(asdict(metrics)), scan_id))

    def complete(self, scan_id: int, check_cancel: Callable[[], None], *, source_only=False) -> None:
        row = self.conn.execute("SELECT failed FROM scans WHERE id = ?", (scan_id,)).fetchone()
        if row["failed"] or self.next_directory(scan_id) is not None:
            self.set_status(scan_id, "incomplete")
            return
        with self.conn:
            missing = 0
            for root in self.progress(scan_id).roots:
                prefix = path_key(root).rstrip(os.sep)
                lower = prefix + os.sep
                upper = prefix + chr(ord(os.sep) + 1)
                missing += self.conn.execute(
                    """UPDATE images SET present = 0
                       WHERE path_key >= ? AND path_key < ? AND present = 1 AND seen_run != ?
                         AND location_detached=0
                         AND (NOT ? OR location_id IN (SELECT id FROM locations WHERE role='source'))
                         AND NOT EXISTS (SELECT 1 FROM locations l WHERE l.id=images.location_id
                                         AND (l.status!='available' OR l.role='retired'))""",
                    (lower, upper, scan_id, source_only),
                ).rowcount
                check_cancel()

            self.conn.execute(
                """UPDATE scans SET status = 'complete', missing = ?,
                   finished_at = CURRENT_TIMESTAMP WHERE id = ?""",
                (missing, scan_id),
            )
            self.conn.execute("DELETE FROM scan_directories WHERE scan_id = ?", (scan_id,))
            check_cancel()

    def recent_errors(self, scan_id: int, after: int, limit: int = 24) -> list[sqlite3.Row]:
        rows = self.conn.execute(
            """SELECT id, path, kind, message FROM scan_errors WHERE scan_id = ? AND id > ?
               ORDER BY id DESC LIMIT ?""",
            (scan_id, after, limit),
        ).fetchall()
        rows.reverse()
        return rows


def error_text(row: sqlite3.Row) -> str:
    return f'{row["kind"]} · {row["path"]} — {row["message"]}'


def collection_stats(conn: sqlite3.Connection) -> CollectionStats:
    conn.execute("BEGIN")
    try:
        totals = conn.execute(
            """SELECT COUNT(*) FILTER(WHERE present = 1 AND sha256 IS NOT NULL) AS available,
                      COUNT(*) FILTER(WHERE present = 1 AND sha256 IS NULL) AS pending,
                      COUNT(*) FILTER(WHERE present = 0) AS missing,
                      COALESCE(SUM(size) FILTER(WHERE present = 1), 0) AS total_bytes
               FROM images"""
        ).fetchone()
        duplicates = conn.execute(
            """SELECT COUNT(*) AS groups, COALESCE(SUM(copies - 1), 0) AS extras,
                      COALESCE(SUM(total - original), 0) AS extra_bytes
               FROM (
                   SELECT COUNT(*) AS copies, SUM(size) AS total, MIN(size) AS original
                   FROM images WHERE present = 1 AND sha256 IS NOT NULL
                   GROUP BY sha256 HAVING COUNT(*) > 1
               )"""
        ).fetchone()
        formats = conn.execute(
            """SELECT COALESCE(format, extension, 'DESCONOCIDO') AS label, COUNT(*) AS count
               FROM images WHERE present = 1 AND sha256 IS NOT NULL GROUP BY label
               ORDER BY count DESC, label"""
        ).fetchall()
    finally:
        conn.rollback()

    return CollectionStats(
        available=totals["available"], pending=totals["pending"], missing=totals["missing"],
        duplicates=duplicates["extras"], duplicate_groups=duplicates["groups"],
        total_bytes=totals["total_bytes"], duplicate_bytes=duplicates["extra_bytes"],
        formats=tuple((row["label"].upper(), row["count"]) for row in formats),
    )
