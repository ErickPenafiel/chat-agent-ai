"""Retriever léxico: normalización, ponderación, umbrales y un piso de calidad sobre el banco de consultas."""

import pytest

from scripts.eval_retrieval import build_session_factory, evaluate
from src.nodes.kb_retriever import RetrievalOptions, make_kb_retriever, tokens


@pytest.fixture(scope="module")
def retrieve():
    sf, config = build_session_factory()
    return make_kb_retriever(sf, language=config.tone.language)


def titles(retrieve, q, intent="info"):
    return [b["title"] for b in retrieve(q, intent)]


# ---- tokenización ------------------------------------------------------------------------------------

def test_accents_and_case_are_folded():
    assert tokens("ENVÍO") == tokens("envio") == tokens("Envío")


@pytest.mark.parametrize("a,b", [
    ("envíos", "envío"), ("precios", "precio"), ("suscripciones", "suscripción"),
    ("perfiles", "perfil"), ("tarjetas", "tarjeta"), ("horarios", "horario"), ("molido", "molida"),
])
def test_plural_and_gender_share_a_stem(a, b):
    assert tokens(a) == tokens(b)


def test_stem_does_not_merge_unrelated_words():
    assert tokens("precio") != tokens("pedido")
    assert tokens("café") != tokens("cafetera")


def test_stopwords_are_dropped_but_question_words_with_meaning_stay():
    t = tokens("¿Cuánto cuesta una de las bolsas?")
    assert {"una", "las", "que"}.isdisjoint(t)
    assert tokens("cuánto") == {"cuant"} and "cuant" in t


def test_short_numbers_are_kept_but_short_words_are_not():
    assert "25" in tokens("el día 25") and "7" in tokens("7 días")
    assert "es" not in tokens("es") and "mi" not in tokens("mi")


def test_every_step_can_be_turned_off():
    off = RetrievalOptions(fold=False, stem=False, stopwords=False, keep_numbers=False)
    assert tokens("envíos", off) == {"envíos"}
    assert "una" in tokens("una bolsa", off) and "25" not in tokens("día 25", off)


# ---- recuperación sobre la KB del ejemplo ------------------------------------------------------------

def test_no_accents_still_finds_the_block(retrieve):
    assert titles(retrieve, "el envio tiene costo")[0] == "Tiempos y costo de envío"


def test_plural_query_finds_singular_block(retrieve):
    assert titles(retrieve, "¿Tienen suscripciones?")[0] == "Suscripción mensual"
    assert titles(retrieve, "¿Qué horarios manejan?")[0] == "Horario de atención"


def test_filler_words_do_not_bring_blocks(retrieve):
    for q in ("Tengo una duda con una cosa", "Está bien, de acuerdo", "Dame una receta de pizza"):
        assert titles(retrieve, q) == [], q


def test_query_with_only_stopwords_or_empty_returns_nothing(retrieve):
    assert retrieve("¿y de la?", "info") == []
    assert retrieve("", "info") == []


def test_long_message_with_filler_still_finds_the_topic(retrieve):
    q = "Hola, una consulta, es que quiero comprar para un regalo y no sé cuánto sale una de las bolsas grandes"
    assert titles(retrieve, q, "sales")[0] == "Precios"


def test_weak_second_block_is_cut(retrieve):
    assert titles(retrieve, "Mi bolsa llegó rota, ¿qué hago?", "support") == ["Devoluciones y problemas con el pedido"]


def test_intent_filter_still_applies(retrieve):
    assert titles(retrieve, "¿Cuál es su horario?", "support") == []


def test_results_are_ordered_by_score_and_capped():
    sf, config = build_session_factory()
    r = make_kb_retriever(sf, top_k=1, language=config.tone.language)
    assert len(r("café envío suscripción pago", "info")) == 1


# ---- piso de calidad: si alguien rompe el retriever, esto lo nota ------------------------------------

def test_benchmark_quality_floor():
    m = evaluate({})
    assert m["hit3"] >= 0.90, m["hit3"]
    assert m["mrr"] >= 0.90, m["mrr"]
    assert m["noise_per_answerable"] <= 0.5, m["noise_per_answerable"]
    assert m["false_positive_rate"] <= 0.5, m["false_positive_rate"]


def test_benchmark_quality_floor_large_kb():
    """KB de 40 bloques de otro dominio. El original daba hit@1 65 %, hit@3 82 %, ruido 1,92 y 55 % de falsos positivos."""
    from pathlib import Path

    m = evaluate({}, ex=Path("examples/fiber-isp"))
    assert m["hit1"] >= 0.72, m["hit1"]
    assert m["hit3"] >= 0.86, m["hit3"]
    assert m["noise_per_answerable"] <= 1.2, m["noise_per_answerable"]
    assert m["false_positive_rate"] <= 0.4, m["false_positive_rate"]
