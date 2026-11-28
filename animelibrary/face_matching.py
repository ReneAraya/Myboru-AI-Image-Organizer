"""Catalog-local matching policy. Only manual confirmations are references."""
from dataclasses import dataclass
from functools import lru_cache
from heapq import nlargest
from itertools import groupby
from random import Random

from .face_engine import decode_embedding, similarity


POLICY = "sface-known-1"
MIN_DETECTION = 0.90
MIN_PIXELS = 64
STRONG = 0.86
SUPPORT = 0.82
SEPARATION = 0.10
REVIEW = 0.66
REFERENCES_PER_PERSON = 8
PERSON_BLOCK = 128
BANDS = 12
BITS = 8


@dataclass(frozen=True)
class Match:
    person_id: int
    state: str
    score: float
    support: float | None
    rival: float | None


@dataclass
class KnownPeople:
    people: tuple[tuple[int, bool, tuple[tuple[int, bytes], ...]], ...]
    vectors: object

    @classmethod
    def load(cls, conn, model, check_cancel):
        rows = conn.execute(
            """WITH references_by_digest AS (
                   SELECT f.person_id,p.auto_enabled,f.embedding,r.digest,f.confidence,f.pixels,f.id,
                   row_number() OVER(PARTITION BY f.person_id,r.digest
                                     ORDER BY f.pixels DESC,f.confidence DESC,f.id DESC) AS same_photo
                   FROM current_faces f JOIN face_runs r ON r.id=f.run_id
                   JOIN face_people p ON p.id=f.person_id
                   WHERE f.model=? AND f.model_version=?
                     AND f.confidence>=? AND f.pixels>=?
                     AND NOT EXISTS (SELECT 1 FROM face_association_only a WHERE a.face_id=f.id)
               ), samples AS (
                   SELECT *,row_number() OVER(PARTITION BY person_id
                         ORDER BY pixels DESC,confidence DESC,id DESC) AS sample
                   FROM references_by_digest WHERE same_photo=1
               )
               SELECT person_id,auto_enabled,embedding,digest FROM samples WHERE sample<=? ORDER BY person_id,sample""",
            (model.name, model.version, MIN_DETECTION, MIN_PIXELS, REFERENCES_PER_PERSON),
        )
        people = []
        packed = bytearray()
        stride = 0
        count = 0
        for person_id, members in groupby(rows, key=lambda row: row["person_id"]):
            check_cancel()
            references = []
            for row in members:
                embedding = row["embedding"]
                if stride and len(embedding) != stride:
                    raise ValueError("El catálogo contiene dimensiones distintas para el mismo modelo facial.")
                stride = len(embedding)
                references.append((count, row["digest"]))
                packed.extend(embedding)
                count += 1
            people.append((person_id, bool(row["auto_enabled"]), tuple(references)))
        if not count:
            return cls((), None)
        try:
            import numpy as np
        except ImportError:
            matrix = [decode_embedding(packed[start:start + stride]) for start in range(0, len(packed), stride)]
        else:
            matrix = np.frombuffer(packed, dtype="<f4").reshape(count, -1)
        return cls(tuple(people), matrix)

    def _scores(self, vector, digest, check_cancel):
        # Compare every known person, in blocks. Approximate retrieval is used only for tentative groups.
        use_numpy = not isinstance(self.vectors, list)
        if use_numpy:
            import numpy as np
            vector = np.asarray(vector, dtype=np.float32)
        for offset in range(0, len(self.people), PERSON_BLOCK):
            check_cancel()
            people = self.people[offset:offset + PERSON_BLOCK]
            start = people[0][2][0][0]
            stop = people[-1][2][-1][0] + 1
            references = self.vectors[start:stop]
            scores = (references @ vector if use_numpy else
                      [similarity(vector, sample) for sample in references])
            for person_id, enabled, samples in people:
                best = nlargest(2, (float(scores[index - start]) for index, other in samples if other != digest))
                if best:
                    yield best[0], person_id, best[1] if len(best) > 1 else None, enabled

    def match(self, face, digest, used_people, check_cancel):
        if not self.people:
            return None
        best = nlargest(2, self._scores(decode_embedding(face.embedding), digest, check_cancel))
        if not best:
            return None
        score, person, support, enabled = best[0]
        if score < REVIEW:
            return None
        rival = best[1][0] if len(best) > 1 else None
        automatic = (
            enabled and face.confidence >= MIN_DETECTION and (face.pixels or 0) >= MIN_PIXELS
            and score >= STRONG and support is not None and support >= SUPPORT
            and (rival is None or support - rival >= SEPARATION)
            and person not in used_people
        )
        return Match(person, "auto" if automatic else "review", _clip(score), _clip(support), _clip(rival))


def _clip(value):
    return None if value is None else max(-1.0, min(1.0, value))


@lru_cache(maxsize=4)
def _planes(dimensions):
    random = Random(102379)
    return tuple(tuple(random.gauss(0, 1) for _ in range(dimensions)) for _ in range(BANDS * BITS))


def search_buckets(vector):
    planes = _planes(len(vector))
    for band in range(BANDS):
        value = 0
        for plane in planes[band * BITS:(band + 1) * BITS]:
            value = (value << 1) | (sum(a * b for a, b in zip(vector, plane, strict=True)) >= 0)
        yield band, value
