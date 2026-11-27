"""Versioned visual vocabulary for real-life images scored by SigLIP 2."""

from math import isfinite


SOURCE = "siglip2-general"
METHOD = "myboru-siglip2-general-v1"
# Spanish catalog labels, independent English descriptions, and mutually exclusive groups.
VOCABULARY = {
    "personas": ("one or more people", "a photograph clearly showing human figures", "people"),
    "grupo de personas": ("a group of people together", "a photograph showing several people gathered together", "people"),
    "retrato": ("a portrait of a person", "a portrait photograph focused on a human subject", "people"),
    "perro": ("a dog", "a photograph clearly showing a dog", "animal"),
    "gato": ("a cat", "a photograph clearly showing a cat", "animal"),
    "ave": ("a bird", "a photograph clearly showing a bird", "animal"),
    "caballo": ("a horse", "a photograph clearly showing a horse", "animal"),
    "ganado": ("livestock such as cows, sheep or goats", "a photograph of farm animals in a barn or field", "animal"),
    "animal silvestre": ("a wild animal", "a nature photograph focused on wildlife", "animal"),
    "pez": ("a fish", "a photograph of a fish or an underwater scene with fish", "animal"),
    "automóvil": ("a car", "a photograph clearly showing an automobile", "vehicle"),
    "bicicleta": ("a bicycle", "a photograph showing a pedal bicycle", "vehicle"),
    "motocicleta": ("a motorcycle", "a photograph showing a motorbike", "vehicle"),
    "transporte público": ("a bus, tram or train", "a photograph focused on a public transport vehicle", "vehicle"),
    "muebles": ("furniture such as a sofa, bed, table or chair", "a photograph featuring pieces of furniture", None),
    "objetos domésticos": ("everyday household items", "a photograph focused on domestic objects such as utensils or lamps", None),
    "comida": ("food or a prepared meal", "a food photograph showing something to eat", None),
    "bebida": ("a drink in a glass, bottle or cup", "a photograph focused on a beverage", None),
    "paisaje": ("a scenic outdoor landscape", "a wide photograph of natural scenery", None),
    "bosque": ("a forest or woodland", "a photograph showing many trees in a natural wooded area", None),
    "montaña": ("mountains or hills", "a photograph featuring a mountain landscape", None),
    "agua": ("a body of water such as a lake, sea or river", "a photograph showing water in the landscape", None),
    "plantas": ("plants or flowers", "a photograph showing flowers or other vegetation", None),
    "edificio": ("a building or its facade", "an architectural photograph with a prominent building", None),
    "calle": ("a street or road in a town", "a photograph taken along a city street", None),
    "documento": ("a printed paper document", "a photograph or scan of a physical paper document", None),
    "texto visible": ("clearly visible printed text", "a photograph or scan with prominent visible lettering", None),
    "equipos electrónicos": ("electronic equipment such as a computer, phone or television", "a photograph focused on consumer electronics", None),
    "interior": ("an indoor scene", "a photograph taken inside a room or building", "place"),
    "exterior": ("an outdoor scene", "a photograph taken outside in the open air", "place"),
}
PROMPTS = {label: (first, second) for label, (first, second, _) in VOCABULARY.items()}
MAX_LABELS = 5
MIN_LOGIT = -7.5
MIN_PAIR_LOGIT = -9.0
MAX_GAP = 4.0


def accepted_labels(scores):
    if set(scores) != set(PROMPTS) or any(
        len(pair) != 2 or any(not isfinite(value) for value in pair) for pair in scores.values()
    ):
        raise ValueError("SigLIP 2 devolvió puntuaciones inválidas para las etiquetas generales.")
    means = {label: sum(pair) / 2 for label, pair in scores.items()}
    cutoff = max(MIN_LOGIT, max(means.values()) - MAX_GAP)
    groups, accepted = set(), []
    for label in sorted(means, key=means.get, reverse=True):
        group = VOCABULARY[label][2]
        if means[label] < cutoff or min(scores[label]) < MIN_PAIR_LOGIT or group in groups:
            continue
        accepted.append(label)
        if group is not None:
            groups.add(group)
        if len(accepted) == MAX_LABELS:
            break
    return tuple(accepted)
