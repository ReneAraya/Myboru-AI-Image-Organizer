"""Catalog maintenance affects SQLite and local backups only."""

import os
import sqlite3
import stat
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import mkstemp

from .database import SCHEMA_VERSION, connect, initialize
from .files import is_link, require_plain_directory
from .organization import rebuild_reviews
from .tag_store import AI_SOURCE, PIXAI_SOURCE


CLEANUPS = {
    "wd": "Limpiar etiquetas WD SwinV2",
    "automatic": "Reiniciar etiquetas automáticas",
    "all": "Reiniciar todas las etiquetas",
}
MODEL_TABLES = {
    AI_SOURCE: ("tag_inference", (AI_SOURCE,)),
    PIXAI_SOURCE: ("pixai_inference", (PIXAI_SOURCE, f"{PIXAI_SOURCE}:rating", f"{PIXAI_SOURCE}:selection")),
}
MANUAL_TABLES = (
    "hidden_tags", "tag_reviews", "organization_assignments",
    "classification_action_items", "classification_actions",
)


def _sources(mode):
    if mode not in CLEANUPS:
        raise ValueError("Selecciona una operación de etiquetas válida.")
    return (AI_SOURCE,) if mode == "wd" else tuple(MODEL_TABLES)


def _count(conn, table, where="", args=()):
    return conn.execute(f"SELECT count(*) FROM {table} {where}", args).fetchone()[0]


def _source_filter(sources, field):
    return f"{field} IN ({','.join('?' for _ in sources)})"


def _session_sources(sources):
    return tuple(session for source in sources for session in MODEL_TABLES[source][1])


def cleanup_counts(conn, mode):
    sources = _sources(mode)
    labels = _count(conn, "image_tags", *(
        ("", ()) if mode == "all" else ("WHERE " + _source_filter(sources, "source"), sources)
    ))
    sessions = _session_sources(sources)
    return {
        "Etiquetas de imágenes": labels,
        "Resultados de inferencia": sum(_count(conn, MODEL_TABLES[source][0]) for source in sources),
        "Sesiones de etiquetado": _count(
            conn, "tag_sessions", "WHERE " + _source_filter(sessions, "model_source"), sessions,
        ),
        "Errores de esas sesiones": _count(
            conn, "tag_errors",
            f"WHERE session_id IN (SELECT id FROM tag_sessions WHERE {_source_filter(sessions, 'model_source')})",
            sessions,
        ),
        "Decisiones y registros manuales": (
            sum(_count(conn, table) for table in MANUAL_TABLES) if mode == "all" else 0
        ),
        "Propuestas registradas": _count(conn, "organization_review") if mode == "all" else 0,
    }


def _guard_operations(conn, *, replacing=False):
    if conn.execute(
        """SELECT 1 FROM scans WHERE status='running'
           UNION ALL SELECT 1 FROM tag_sessions WHERE status IN ('running','paused')
           UNION ALL SELECT 1 FROM file_operations WHERE state='running' LIMIT 1"""
    ).fetchone():
        raise ValueError("Espera a que termine el escaneo, etiquetado o movimiento activo.")
    if replacing:
        check_reset(conn)


def cleanup(paths, mode, expected, *, make_backup):
    sources = _sources(mode)
    sessions = _session_sources(sources)
    paths.prepare()
    with closing(connect(paths.database)) as conn:
        conn.execute("PRAGMA temp_store=FILE")
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            _guard_operations(conn)
            counts = cleanup_counts(conn, mode)
            if counts != expected:
                raise ValueError("El catálogo cambió. Revisa los nuevos recuentos antes de confirmar.")
            snapshot = backup_catalog(paths) if make_backup else None
            affected = []
            if mode != "all":
                evidence = [
                    "EXISTS (SELECT 1 FROM image_tags t WHERE t.image_id=r.image_id AND "
                    + _source_filter(sources, "source") + ")"
                ]
                evidence.extend(
                    f"EXISTS (SELECT 1 FROM {MODEL_TABLES[source][0]} f WHERE f.image_id=r.image_id)"
                    for source in sources
                )
                affected = [row[0] for row in conn.execute(
                    "SELECT r.image_id FROM organization_review r WHERE " + " OR ".join(evidence), sources,
                )]
            if mode == "all":
                conn.execute("DELETE FROM image_tags")
                for table in MANUAL_TABLES:
                    conn.execute(f"DELETE FROM {table}")
                conn.execute("DELETE FROM organization_review")
            else:
                conn.execute(f"DELETE FROM image_tags WHERE {_source_filter(sources, 'source')}", sources)
            for source in sources:
                conn.execute(f"DELETE FROM {MODEL_TABLES[source][0]}")
            session_filter = _source_filter(sessions, "model_source")
            conn.execute(
                f"DELETE FROM tag_errors WHERE session_id IN (SELECT id FROM tag_sessions WHERE {session_filter})",
                sessions,
            )
            conn.execute(f"DELETE FROM tag_sessions WHERE {session_filter}", sessions)
            if affected:
                rebuild_reviews(conn, affected)
    return snapshot


def check_reset(conn):
    if conn.execute(
        """SELECT 1 FROM file_operation_items
           WHERE state IN ('planned','working','attention') LIMIT 1"""
    ).fetchone():
        raise ValueError("Resuelve los movimientos pendientes o que requieren atención en el historial.")


def reset_counts(conn):
    _guard_operations(conn, replacing=True)
    return {
        label: _count(conn, table) for label, table in (
            ("Imágenes indexadas", "images"), ("Etiquetas de imágenes", "image_tags"),
            ("Ubicaciones", "locations"), ("Escaneos", "scans"), ("Movimientos en el historial", "file_operations"),
        )
    }


def _standalone(path):
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(f"{path}{suffix}"):
            raise OSError("SQLite todavía tiene archivos auxiliares activos. Cierra las conexiones y vuelve a intentar.")


def _verify(path):
    _standalone(path)
    info = path.lstat()
    if is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("El respaldo debe ser un archivo SQLite regular y privado.")
    with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if not 8 <= version <= SCHEMA_VERSION:
            raise ValueError("La versión del respaldo no es compatible.")
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite detectó daños al verificar el respaldo.")
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("El respaldo contiene referencias inconsistentes.")
        conn.execute("SELECT id FROM images LIMIT 1")
        conn.execute("SELECT id FROM location_configuration LIMIT 1")


def _temporary(directory, prefix):
    fd, name = mkstemp(dir=directory, prefix=prefix, suffix=".sqlite3")
    os.close(fd)
    return Path(name)


def _copy(source, target):
    def progress(status, _remaining, _total):
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise OSError("Otra conexión SQLite impide crear un respaldo consistente.")

    with closing(sqlite3.connect(target)) as destination:
        source.backup(destination, pages=256, progress=progress)
    _verify(target)


def backup_catalog(paths):
    paths.prepare()
    if not paths.database.is_file():
        raise ValueError("Todavía no hay un catálogo que respaldar.")
    paths.backups.mkdir(exist_ok=True)
    require_plain_directory(paths.backups)
    snapshot = _temporary(paths.backups, f"catalogo-{datetime.now():%Y%m%d-%H%M%S}-")
    try:
        with closing(connect(paths.database)) as source:
            _copy(source, snapshot)
        return snapshot
    except BaseException:
        snapshot.unlink(missing_ok=True)
        raise


def _checkpoint(path):
    with closing(connect(path)) as conn:
        if conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise OSError("Hay otra conexión SQLite usando el catálogo.")
    _standalone(path)


def reset_catalog(paths, expected):
    """Replace the live file atomically after making a verified snapshot.

    The caller owns the application's data lock and excludes concurrent work.
    """
    paths.prepare()
    with closing(connect(paths.database)) as conn:
        if reset_counts(conn) != expected:
            raise ValueError("El catálogo cambió. Revisa los nuevos recuentos antes de confirmar.")
    replacement = _temporary(paths.data, ".catalogo-nuevo-")
    try:
        initialize(replacement)
        with closing(connect(replacement)) as conn, conn:
            # Legacy paths belong to the catalog being backed up.
            conn.execute("UPDATE location_configuration SET imported=1 WHERE id=1")
        _checkpoint(replacement)
        _verify(replacement)
        snapshot = backup_catalog(paths)
        _checkpoint(paths.database)
        os.replace(replacement, paths.database)
        return snapshot
    finally:
        replacement.unlink(missing_ok=True)


def restore_catalog(paths, snapshot):
    """Restore a verified snapshot while Myboru is closed and the data lock is held."""
    paths.prepare()
    require_plain_directory(paths.backups)
    snapshot = Path(snapshot).absolute()
    if snapshot.parent.resolve() != paths.backups.resolve() or snapshot.suffix.lower() != ".sqlite3":
        raise ValueError("Elige un respaldo SQLite de la carpeta data/backups.")
    _verify(snapshot)
    replacement = _temporary(paths.data, ".catalogo-restaurado-")
    try:
        with closing(sqlite3.connect(f"{snapshot.as_uri()}?mode=ro&immutable=1", uri=True)) as source:
            _copy(source, replacement)
        initialize(replacement)
        _checkpoint(replacement)
        _verify(replacement)
        previous = None
        if paths.database.exists():
            with closing(connect(paths.database)) as conn:
                _guard_operations(conn, replacing=True)
            previous = backup_catalog(paths)
            _checkpoint(paths.database)
        os.replace(replacement, paths.database)
        return previous
    finally:
        replacement.unlink(missing_ok=True)
