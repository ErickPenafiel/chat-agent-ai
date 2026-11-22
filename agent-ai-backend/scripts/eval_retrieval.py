"""Mide SOLO la recuperación de la KB (sin LLM, determinista): ¿trae el bloque correcto y en qué posición?
Uso: uv run python -m scripts.eval_retrieval [--label base] [--opt fold=false ...] [--out eval_reports]
Carga la KB del ejemplo en una base en memoria y corre `examples/coffee-shop/retrieval_cases.yaml`
más los casos dorados que traen `expect_blocks`. No hace llamadas externas."""

import argparse
import json
import statistics
import time
from datetime import datetime
from pathlib import Path

import yaml

from src.core.config import load_tenant_config
from src.db.kb_loader import load_kb_file, sync_blocks
from src.db.knowledge import KBRules
from src.db.session import make_engine, make_session_factory
from src.eval.golden import load_golden
from src.nodes.kb_retriever import make_kb_retriever

EX = Path("examples/coffee-shop")
# Intención con la que el grafo consultaría la KB para cada caso dorado (se fija a mano: aquí no hay clasificador).
GOLDEN_INTENT = {"precio_1kg": "sales", "precio_250g": "sales", "perfiles": "info", "suscripcion_funciona": "info",
                 "suscripcion_limite_cambio": "support", "pagos_medios": "info", "devolucion_danado": "support"}


def _parse(v: str):
    return {"true": True, "false": False}.get(v.lower()) if v.lower() in ("true", "false") else float(v)


def load_cases(ex: Path = EX) -> list[dict]:
    """Casos del banco. Si la KB trae `meta.code`, `expect` puede usar esos códigos en vez de los títulos."""
    cases = yaml.safe_load((ex / "retrieval_cases.yaml").read_text(encoding="utf-8"))["cases"]
    by_code = {b.meta["code"]: b.title for b in load_kb_file(ex / "kb.yaml") if b.meta.get("code")}
    for c in cases:
        c["expect"] = [by_code.get(e, e) for e in c["expect"]]
    if (ex / "golden.yaml").exists():
        for g in load_golden(ex / "golden.yaml"):
            if g.expect_blocks and g.id in GOLDEN_INTENT:
                cases.append({"id": f"golden_{g.id}", "group": "golden", "intent": GOLDEN_INTENT[g.id],
                              "q": g.turns[-1], "expect": g.expect_blocks})
    return cases


def build_session_factory(ex: Path = EX):
    config = load_tenant_config(EX / "tenant.yaml")  # las reglas (intenciones) vienen del tenant del ejemplo base
    sf = make_session_factory(make_engine("sqlite:///:memory:"), create_tables=True)
    with sf() as db:
        sync_blocks(db, KBRules.from_config(config), load_kb_file(ex / "kb.yaml"))
    return sf, config


def evaluate(opts: dict, top_k: int = 3, ex: Path = EX, factory=make_kb_retriever) -> dict:
    sf, config = build_session_factory(ex)
    cases = load_cases(ex)
    prod = factory(sf, top_k=top_k, language=config.tone.language, **opts)
    full = factory(sf, top_k=50, language=config.tone.language, **opts)
    rows = []
    for c in cases:
        got = [b["title"] for b in prod(c["q"], c["intent"])]
        ranked = [b["title"] for b in full(c["q"], c["intent"])]
        exp = set(c["expect"])
        row = {"id": c["id"], "group": c["group"], "q": c["q"], "expect": c["expect"], "got": got, "ranked": ranked}
        if exp:
            pos = next((i for i, t in enumerate(ranked, 1) if t in exp), None)
            row |= {"hit1": bool(got[:1] and got[0] in exp), "hit3": any(t in exp for t in got),
                    "rr": 1 / pos if pos else 0.0, "noise": sum(t not in exp for t in got)}
        else:
            row |= {"false_positive": bool(got), "noise": len(got)}
        rows.append(row)

    ans = [r for r in rows if r["expect"]]
    oos = [r for r in rows if not r["expect"]]
    groups = {}
    for g in sorted({r["group"] for r in rows}):
        rs = [r for r in rows if r["group"] == g]
        if rs[0]["expect"]:
            groups[g] = {"n": len(rs), "hit1": sum(r["hit1"] for r in rs), "hit3": sum(r["hit3"] for r in rs)}
        else:
            groups[g] = {"n": len(rs), "false_positive": sum(r["false_positive"] for r in rs)}
    # Latencia: 200 consultas seguidas con la KB del ejemplo (8 bloques) incluyen la consulta a SQLite.
    qs = [c["q"] for c in cases] * 4
    t0 = time.perf_counter()
    lat = []
    for i, q in enumerate(qs):
        s = time.perf_counter()
        prod(q, cases[i % len(cases)]["intent"])
        lat.append((time.perf_counter() - s) * 1000)
    lat.sort()
    return {
        "answerable": len(ans), "out_of_scope": len(oos),
        "hit1": sum(r["hit1"] for r in ans) / len(ans), "hit3": sum(r["hit3"] for r in ans) / len(ans),
        "mrr": statistics.mean(r["rr"] for r in ans),
        "noise_per_answerable": statistics.mean(r["noise"] for r in ans),
        "false_positive_rate": sum(r["false_positive"] for r in oos) / len(oos),
        "blocks_per_out_of_scope": statistics.mean(r["noise"] for r in oos),
        "latency_ms_p50": round(lat[len(lat) // 2], 3), "latency_ms_p95": round(lat[int(len(lat) * 0.95)], 3),
        "total_seconds": round(time.perf_counter() - t0, 2),
        "groups": groups, "rows": rows,
    }


def render(label: str, m: dict) -> str:
    pct = lambda v: f"{v:.0%}"  # noqa: E731
    out = [f"## {label}", "",
           f"- Consultas con respuesta en la KB: {m['answerable']} · fuera de alcance/saludos: {m['out_of_scope']}",
           f"- **hit@1** {pct(m['hit1'])} · **hit@3** {pct(m['hit3'])} · **MRR** {m['mrr']:.3f}",
           f"- Ruido: {m['noise_per_answerable']:.2f} bloques irrelevantes por consulta con respuesta",
           f"- **Falsos positivos** (trajo algo cuando no debía): {pct(m['false_positive_rate'])} "
           f"({m['blocks_per_out_of_scope']:.2f} bloques de media)",
           f"- Latencia p50 {m['latency_ms_p50']} ms · p95 {m['latency_ms_p95']} ms", "",
           "| Grupo | n | hit@1 | hit@3 / falsos positivos |", "|---|---|---|---|"]
    for g, v in m["groups"].items():
        if "hit1" in v:
            out.append(f"| {g} | {v['n']} | {v['hit1']}/{v['n']} | {v['hit3']}/{v['n']} |")
        else:
            out.append(f"| {g} | {v['n']} | – | {v['false_positive']}/{v['n']} falsos positivos |")
    return "\n".join(out) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="run")
    ap.add_argument("--opt", action="append", default=[], help="opción del retriever, p. ej. stem=false")
    ap.add_argument("--out", default="eval_reports")
    ap.add_argument("--example", default=str(EX), help="carpeta con kb.yaml y retrieval_cases.yaml")
    ap.add_argument("--retriever-file", help="módulo .py con otro make_kb_retriever (p. ej. el original de git)")
    ap.add_argument("--failures", action="store_true", help="lista los casos que fallan")
    a = ap.parse_args()
    opts = {k: _parse(v) for k, v in (o.split("=", 1) for o in a.opt)}
    factory = make_kb_retriever
    if a.retriever_file:
        import importlib.util
        spec = importlib.util.spec_from_file_location("alt_retriever", a.retriever_file)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        factory = mod.make_kb_retriever
    m = evaluate(opts, ex=Path(a.example), factory=factory)
    print(render(a.label, m))
    if a.failures:
        for r in m["rows"]:
            bad = (not r["hit3"]) if r["expect"] else r["false_positive"]
            if bad:
                print(f"- [{r['group']}] {r['q']!r} esperaba {r['expect']} → {r['got']}")
    Path(a.out).mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    Path(a.out, f"retrieval-{a.label}-{stamp}.json").write_text(
        json.dumps({"label": a.label, "opts": opts, **m}, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
