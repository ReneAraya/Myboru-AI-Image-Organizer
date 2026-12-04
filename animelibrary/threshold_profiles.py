"""Persist threshold presets independently of device, precision and content profile."""

import json
import sqlite3
from dataclasses import replace

from .ai_model import AiOptions, PIXAI_THRESHOLDS
from .tagging import normalized_tag


DEFAULT_ID = 1
DEFAULT_TITLE = "Predeterminado"
AI_FIELDS = ("general", "character", *(f"pixai_{key}" for key in PIXAI_THRESHOLDS))
DEFAULTS = {key: getattr(AiOptions(), key) for key in AI_FIELDS} | {"confidence": .80, "candidate": .45}


def validate(values):
    if set(values) != set(DEFAULTS):
        raise ValueError("El perfil de umbrales está incompleto.")
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in values.values()):
        raise ValueError("Todos los umbrales deben ser numéricos.")
    replace(AiOptions(), **{key: values[key] for key in AI_FIELDS})
    if not 0 <= values["candidate"] <= values["confidence"] <= 1:
        raise ValueError("El umbral de candidatos debe ser menor o igual al de identificación.")
    return dict(values)


def _row(conn, identifier):
    row = conn.execute("SELECT * FROM threshold_profiles WHERE id=?", (identifier,)).fetchone()
    if row is None:
        raise ValueError("El perfil ya no está disponible.")
    return row


def values_for(conn, identifier):
    row = _row(conn, identifier)
    return dict(DEFAULTS) if identifier == DEFAULT_ID else validate(json.loads(row["rules"]))


def active(conn):
    if not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='active_threshold_profile'").fetchone():
        return None
    return conn.execute(
        """SELECT p.id,p.name FROM active_threshold_profile a
           JOIN threshold_profiles p ON p.id=a.profile_id WHERE a.singleton=1"""
    ).fetchone()


def _insert(conn, name, values):
    title, key = name.strip(), normalized_tag(name)
    if not key or len(title) > 60 or any(ord(char) < 32 for char in title):
        raise ValueError("Escribe un nombre de perfil de hasta 60 caracteres.")
    try:
        return conn.execute("INSERT INTO threshold_profiles(name,name_key,rules) VALUES (?,?,?)",
                            (title, key, json.dumps(validate(values), allow_nan=False))).lastrowid
    except sqlite3.IntegrityError as error:
        raise ValueError("Ya existe un perfil con ese nombre.") from error


def _activate(conn, identifier):
    values = values_for(conn, identifier)
    conn.execute("""INSERT INTO active_threshold_profile VALUES (1,?)
                    ON CONFLICT(singleton) DO UPDATE SET profile_id=excluded.profile_id""", (identifier,))
    conn.execute("UPDATE organization_settings SET confidence=?,candidate=? WHERE singleton=1",
                 (values["confidence"], values["candidate"]))


def initialize(conn, options):
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        if active(conn) is not None:
            return
        conn.execute("INSERT INTO threshold_profiles VALUES (?,?,?,?)",
                     (DEFAULT_ID, DEFAULT_TITLE, normalized_tag(DEFAULT_TITLE), json.dumps(DEFAULTS)))
        organization = conn.execute("SELECT confidence,candidate FROM organization_settings WHERE singleton=1").fetchone()
        legacy = {key: getattr(options, key) for key in AI_FIELDS} | dict(organization)
        _activate(conn, DEFAULT_ID if legacy == DEFAULTS else _insert(conn, "Configuración anterior", legacy))


def select(conn, identifier):
    with conn:
        _activate(conn, identifier)


def duplicate(conn, identifier, name):
    with conn:
        result = _insert(conn, name, values_for(conn, identifier))
        _activate(conn, result)
    return result


def _editable(conn, identifier):
    if identifier == DEFAULT_ID:
        raise ValueError("Predeterminado está protegido. Duplica el perfil para editarlo.")
    _row(conn, identifier)


def save(conn, identifier, values):
    with conn:
        _editable(conn, identifier)
        conn.execute("UPDATE threshold_profiles SET rules=? WHERE id=?", (json.dumps(validate(values), allow_nan=False), identifier))
        if active(conn)["id"] == identifier:
            _activate(conn, identifier)


def rename(conn, identifier, name):
    title, key = name.strip(), normalized_tag(name)
    if not key or len(title) > 60 or any(ord(char) < 32 for char in title):
        raise ValueError("Escribe un nombre de perfil de hasta 60 caracteres.")
    with conn:
        _editable(conn, identifier)
        try:
            conn.execute("UPDATE threshold_profiles SET name=?,name_key=? WHERE id=?", (title, key, identifier))
        except sqlite3.IntegrityError as error:
            raise ValueError("Ya existe un perfil con ese nombre.") from error


def delete(conn, identifier):
    with conn:
        _editable(conn, identifier)
        if active(conn)["id"] == identifier:
            _activate(conn, DEFAULT_ID)
        conn.execute("DELETE FROM threshold_profiles WHERE id=?", (identifier,))
