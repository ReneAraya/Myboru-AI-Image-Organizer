"""Discover PixAI names locally and resolve only verified identifiers and aliases."""

import re
import unicodedata
from bisect import bisect_left
from functools import lru_cache

from .pixai_assets import official_assets
from .tagging import normalized_tag


# Written display forms of these vocabulary entries. They do not map between works.
DISPLAY_NAMES = {
    "pokemon": "Pokémon",
    "pokemon_black_and_white": "Pokémon Black and White",
}
DISPLAY_KEYS = {normalized_tag(text): key for key, text in DISPLAY_NAMES.items()}
CATEGORIES = {"copyright": "anime", "character": "character"}
AROUND_DELIMITER = re.compile(r"[ _]*([/\-])[ _]*")
WORDS = re.compile(r"[^\W_]+")


def display_name(name):
    return DISPLAY_NAMES.get(name, name.replace("_", " ").title())


@lru_cache(maxsize=1)
def pixai_names():
    config, _ = official_assets()
    names = {}
    offset = 0
    for category, count in config["tags_split"]:
        if category in CATEGORIES:
            names[CATEGORIES[category]] = frozenset(map(normalized_tag, config["tags"][offset:offset + count]))
        offset += count
    return names


def resolve_name(conn, kind, text):
    """Keep exact names, then accept only catalog aliases or known display forms."""
    key = normalized_tag(text)
    if kind not in CATEGORIES.values() or not key or "\0" in key or len(key) > 240:
        raise ValueError("Introduce una etiqueta y categoría válidas (máximo 240 caracteres).")
    normalized_delimiters = AROUND_DELIMITER.sub(r"\1", key)
    known = pixai_names()[kind]
    for spelling in dict.fromkeys((key, normalized_delimiters)):
        if conn.execute("SELECT 1 FROM tags WHERE kind=? AND name=?", (kind, spelling)).fetchone() or spelling in known:
            return spelling
        if kind == "anime":
            alias = conn.execute(
                "SELECT t.name FROM anime_aliases a JOIN tags t ON t.id=a.tag_id WHERE a.name_key=?", (spelling,),
            ).fetchone()
            if alias is not None:
                return alias[0]
        aliases = conn.execute(
            """SELECT t.name FROM tag_names n JOIN tags t ON t.id=n.tag_id
               WHERE n.name_key=? AND t.kind=? LIMIT 2""", (spelling, kind),
        ).fetchall()
        if len(aliases) == 1:
            return aliases[0][0]
        if aliases:
            raise ValueError("El alias corresponde a varias etiquetas. Selecciona el identificador exacto.")
        display = DISPLAY_KEYS.get(spelling) if kind == "anime" else None
        if display in known:
            return display
    return key


# These exact pairs ship in schema_v19.sql. A later recorded addition takes precedence.
PREDEFINED = {
    ("anime", "naruto"): frozenset(("naruto_(series)", "naruto_(classic)", "naruto_shippuden",
                                   "naruto_shippuuden", "boruto", "boruto_(series)",
                                   "boruto:_naruto_next_generations", "boruto:_two_blue_vortex")),
    ("anime", "dragon_ball"): frozenset(("dragon_ball_(classic)", "dragon_ball_z", "dragon_ball_super")),
    ("character", "naruto"): frozenset(("uzumaki_naruto", "naruto_uzumaki", "uzumaki_boruto",
                                       "uchiha_sasuke", "haruno_sakura")),
    ("character", "dragon_ball"): frozenset(("son_goku", "vegeta")),
    ("character", "one_piece"): frozenset(("monkey_d._luffy",)),
}


def _search_words(text):
    folded = unicodedata.normalize("NFKD", text.casefold())
    return WORDS.findall("".join(char for char in folded if not unicodedata.combining(char)))


def search_text(text):
    return " ".join(_search_words(text))


class FranchiseSuggestions:
    def __init__(self, conn):
        # Query tag metadata once. No image or thumbnail access per keystroke.
        keys = {kind: set(names) for kind, names in pixai_names().items()}
        aliases = {kind: set() for kind in keys}
        for row in conn.execute(
            """SELECT kind,name,name AS alias FROM tags WHERE kind IN ('anime','character')
               UNION
               SELECT t.kind,t.name,n.name_key FROM tags t JOIN tag_names n ON t.id=n.tag_id
               WHERE t.kind IN ('anime','character') AND t.name!=n.name_key
               UNION
               SELECT 'anime',t.name,a.name_key FROM anime_aliases a JOIN tags t ON t.id=a.tag_id"""
        ):
            keys[row["kind"]].add(row["name"])
            if row["alias"] != row["name"]:
                aliases[row["kind"]].add((row["alias"], row["name"]))

        self.keys = keys
        self.index = {}
        self.aliases = {}
        for kind, pairs in aliases.items():
            for alias, name in pairs:
                self.aliases.setdefault((kind, name), []).append(alias)
        for kind, names in keys.items():
            entries = {entry for name in names for entry in self._entries(name, name)}
            entries.update(entry for alias, name in aliases[kind] for entry in self._entries(alias, name))
            self.index[kind] = sorted(entries)

    @staticmethod
    def _entries(spelling, name):
        words = _search_words(spelling)
        return {(" ".join(words[i:]), int(i != 0), name) for i in range(len(words))}

    def search_terms(self, kind, name):
        return tuple(filter(None, map(search_text, (name, display_name(name), *self.aliases.get((kind, name), ())))))

    def add(self, kind, name):
        if name in self.keys[kind]:
            return
        self.keys[kind].add(name)
        entries = self.index[kind]
        for entry in self._entries(name, name):
            entries.insert(bisect_left(entries, entry), entry)

    def find(self, kind, text, limit=15):
        query = search_text(text)
        if not query:
            return ()
        entries = self.index[kind]
        index = bisect_left(entries, (query,))
        matches = {}
        while index < len(entries) and len(matches) < limit:
            spelling, _, name = entries[index]
            if not spelling.startswith(query):
                break
            matches[name] = None
            index += 1
        return tuple(matches)
