import json

from .tagging import normalized_tag


DIGITAL_ART = "digital_art"
REAL_LIFE = "real_life"
UNCLASSIFIED = "unclassified"
TYPE_LABELS = {DIGITAL_ART: "Arte digital", REAL_LIFE: "Vida real", UNCLASSIFIED: "Sin clasificar"}
PROFILE_TYPES = {
    "art": (DIGITAL_ART,),
    "real": (REAL_LIFE,),
    "both": (DIGITAL_ART, REAL_LIFE),
}
ANIME_TYPES = (DIGITAL_ART, UNCLASSIFIED)
TYPE_TAG_KEYS = frozenset(TYPE_LABELS) | {normalized_tag(title) for title in TYPE_LABELS.values()}


def image_label_names(image_type, label_names, *, confirmed_people=()):
    content = tuple(name for name in label_names if normalized_tag(name) not in TYPE_TAG_KEYS)
    return (TYPE_LABELS[image_type], *confirmed_people, *content)


def type_filter(image_types):
    if not image_types:
        return "1", ()
    return f"i.image_type IN ({','.join('?' for _ in image_types)})", tuple(image_types)


def set_image_type(conn, image_ids, image_type):
    from .locations import ACTIVE_IMAGES

    if image_type not in TYPE_LABELS:
        raise ValueError("Selecciona un tipo de imagen válido.")
    ids = tuple(dict.fromkeys(image_ids))
    if not ids:
        return 0
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        count = conn.execute(
            f"""UPDATE images AS i SET image_type=?, image_type_source='manual'
                WHERE {ACTIVE_IMAGES} AND i.id IN (SELECT value FROM json_each(?))""",
            (image_type, json.dumps(ids)),
        ).rowcount
        if count != len(ids):
            raise ValueError("Cambió la disponibilidad de la selección. Vuelve a elegir las imágenes.")
    return count
