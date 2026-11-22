"""Retriever léxico sobre la KB. Un embedding/vector store lo puede reemplazar sin tocar el grafo.

Tubería: tokenizar (sin tildes, sin palabras vacías, con raíz) → ponderar cada palabra por su rareza en la KB
(IDF) → puntuar → descartar lo poco relevante → quedarse con los mejores. Cada paso se puede apagar con
`RetrievalOptions` (útil para medir qué aporta cada uno: `scripts/eval_retrieval.py`).
"""

import math
import re
import unicodedata
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from src.core.intents import normalize_intent
from src.db.knowledge import list_blocks
from src.nodes.retrieval import Retriever

# Palabras sin contenido propio. No incluye las interrogativas con significado (cuánto, cuándo, dónde):
# «¿cuánto cuesta?» las necesita, y el IDF ya las pesa poco si aparecen en casi todos los bloques.
STOPWORDS = frozenset("""
a al algo algun alguna algunas alguno algunos ante aqui asi aun aunque bien cada como con contra cual cuales cuando
de del desde donde dos el ella ellas ello ellos en entre era eran eres es esa esas ese eso esos esta estaba estan
estar estas este esto estos estoy fue fueron ha habia han hasta hay hola la las le les lo los mas me mi mis mucho
muchas muchos muy nada ni no nos nuestra nuestro o os otra otras otro otros para pero poco por porque que quien
quienes se sea ser si sin sobre son soy su sus tambien tan tanto te tengo tiene tienen todo todos tu tus un una unas
uno unos usted ustedes va vamos van vez voy vuestro y ya yo
""".split())


@dataclass(frozen=True)
class RetrievalOptions:
    fold: bool = True            # quitar tildes y ñ → «envío» = «envio»
    stem: bool = True            # reducir plurales y género → «suscripciones» = «suscripcion»
    stopwords: bool = True       # ignorar «de», «una», «que»…
    keep_numbers: bool = True    # conservar cifras cortas («25», «7»): suelen ser el dato clave
    idf: bool = True             # una palabra rara en la KB pesa más que una común
    min_coverage: float = 0.3    # fracción mínima del peso de la consulta que debe quedar cubierta por el bloque
    min_relative: float = 0.3    # no traer bloques con menos de esta fracción del puntaje del mejor


def _fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")


def _stem(t: str) -> str:
    """Raíz ligera para español, por reglas: no es un lematizador, solo junta singular/plural y género."""
    if t.isdigit() or len(t) <= 4:
        return t
    for suffix, repl in (("iones", "ion"), ("es", ""), ("s", "")):
        if t.endswith(suffix) and len(t) - len(suffix) >= 4:
            t = t[: -len(suffix)] + repl
            break
    if len(t) > 4 and t[-1] in "aoe":  # género: molido/molida, bolsa/bolso
        t = t[:-1]
    return t


def tokens(text: str, o: RetrievalOptions | None = None) -> set[str]:
    o = o or RetrievalOptions()
    text = text.lower()
    if o.fold:
        text = _fold(text)
    out = set()
    for t in re.findall(r"\w+", text):
        if o.stopwords and t in STOPWORDS:
            continue
        if len(t) <= 2 and not (o.keep_numbers and t.isdigit()):
            continue
        out.add(_stem(t) if o.stem else t)
    return out


def make_kb_retriever(
    session_factory: sessionmaker[Session], top_k: int = 3, language: str | None = None, **options
) -> Retriever:
    o = RetrievalOptions(**options)

    def retrieve(query: str, intent: str) -> list[dict]:
        intent = normalize_intent(intent)
        q = tokens(query, o)
        if not q:
            return []
        with session_factory() as db:
            # Solo contenido publicado: borradores y archivados nunca llegan al cliente.
            published = list_blocks(db, status="published", language=language)
        docs = []
        for b in published:
            body = tokens(f"{b.title} {b.content}", o)
            # Keywords y preguntas de ejemplo pesan más que el cuerpo.
            hints = tokens(" ".join(b.keywords + b.example_questions), o)
            docs.append((b, body, hints))

        # IDF sobre toda la KB publicada (no solo la de la intención): la rareza es de la palabra, no del filtro.
        df: dict[str, int] = {}
        for _, body, hints in docs:
            for t in body | hints:
                df[t] = df.get(t, 0) + 1
        n = len(docs)

        def weight(t: str) -> float:
            return math.log(1 + n / df[t]) if o.idf else 1.0

        # Las palabras que la KB no conoce son relleno («quería», «saber»), no evidencia en contra: no cuentan.
        total = sum(weight(t) for t in q if t in df)
        if not total:
            return []
        scored = []
        for b, body, hints in docs:
            if intent not in b.intents:
                continue
            body_w = sum(weight(t) for t in q & body)
            hint_w = sum(weight(t) for t in q & hints)
            score = body_w + 2 * hint_w
            matched = sum(weight(t) for t in q & (body | hints))
            if score and matched / total >= o.min_coverage:
                scored.append((score, b))
        scored.sort(key=lambda x: -x[0])  # estable: a igual puntaje gana el bloque más antiguo
        if scored:
            best = scored[0][0]
            scored = [s for s in scored if s[0] >= o.min_relative * best]
        return [
            {"id": b.id, "title": b.title, "content": b.content,
             "attachments": b.attachments, "steps": b.steps}
            for _, b in scored[:top_k]
        ]

    return retrieve
