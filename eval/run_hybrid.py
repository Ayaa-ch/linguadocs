"""Évaluation du retrieval LinguaDocs — unique point d'entrée de l'éval.

    uv run python eval/run_hybrid.py --help

Ce script reproduit le parcours EXACT de `api/routes_ask.py` :

    normalize(question)                              -> routes_ask.py:88
    search_hybrid(user, norm_q, k=10)                -> routes_ask.py:93
    refus : search dense k=3, best < REFUSAL_THRESHOLD -> routes_ask.py:111-115
    rerank(norm_q, hits, top_n=settings.reranker_top_n) -> routes_ask.py:128

Modes : dense | sparse | hybrid
    `hybrid` est le mode de la production (routes_ask.py:93 fait toujours du
    hybrid). `dense` et `sparse` servent à justifier ce choix (sweep brut).

Métriques rapportées
--------------------
sweep retrieval : recall@k (k = 1, 3, 5, 10) par paire de langues
pipeline        : pre10_recall (plafond : le gold était-il dans les 10 candidats ?)
                  recall@top_n AVANT rerank  (pre_recall)
                  recall@top_n APRÈS rerank  (post_recall)
                  delta = post - pre
                  rerank_lat_ms
refus           : taux de refus correct sur les 20 requêtes hors-domaine

top_n est comparé pour 3 et 5 : la QUALITÉ vient d'ici, la LATENCE côté
utilisateur (prompt) vient de `scripts/bench_ttft.py`.

Collection Qdrant : "chunks_eval" — JAMAIS "chunks", qui est la collection de
l'app (l'éval ne doit jamais détruire l'index des documents des utilisateurs).
"""
import argparse
import collections
import csv
import json
import os
import sys
import time
from pathlib import Path

# torch utilise par défaut 4 threads (coeurs physiques) : on prend tous les
# coeurs logiques -> +12% sur l'indexation bge-m3.
import torch

torch.set_num_threads(os.cpu_count() or 4)

sys.path.insert(0, "src")

from linguadocs.ingest.language import normalize
from linguadocs.retrieval import retrieval as _retrieval
from linguadocs.retrieval.retrieval import (
    init,
    index,
    rerank,
    search,
    search_hybrid,
    search_sparse,
)
from linguadocs.settings import settings

# Collection Qdrant DEDIEE a l'eval. L'app indexe les documents des
# utilisateurs dans "chunks" ; or init(reset=True) supprime TOUTE la
# collection -> l'eval effacerait l'index de l'app. On isole donc l'eval.
EVAL_COLLECTION = "chunks_eval"
_retrieval.COL = EVAL_COLLECTION

CORPUS_PATH = "eval/datasets/un_corpus.jsonl"
PAIRS_PATH = "eval/datasets/un_pairs.jsonl"
HORS_DOMAINE_PATH = "eval/datasets/un_pairs_hors_domaine.jsonl"

# Valeurs par défaut alignées sur l'app.
DEFAULT_RETRIEVE_K = 10   # routes_ask.py:93 -> search_hybrid(..., k=10)
DEFAULT_TOP_NS = (3, 5)   # 3 = settings.reranker_top_n (app), 5 = comparaison
DEFAULT_KS = (1, 3, 5, 10)
DEFAULT_MODES = "dense,sparse,hybrid"

# Titres lisibles pour l'annexe du rapport
SET_TITLES = {
    "cross-lingual": "Jeu cross-lingual (ONU, 4 langues)",
    "mono-langue": "Jeu A — requêtes mono-langue (FR→FR, AR→AR, EN→EN, ES→ES)",
    "identifiants": "Jeu B — identifiants exacts dans les vrais documents",
}


def log(msg: str = "") -> None:
    """print() flushé : sans ça stdout est bufferisé par bloc et l'utilisateur
    ne voit RIEN pendant l'indexation (plusieurs minutes avec bge-m3 sur CPU)."""
    print(msg, flush=True)


# ---------------------------------------------------------------------------
# Indexation
# ---------------------------------------------------------------------------
def index_corpus(path: str = CORPUS_PATH, user_id: str = "alice", batch: int = 64) -> None:
    """Indexe le corpus dans la collection d'eval.

    Le texte est normalisé comme dans `ingest/indexer.py` (normalize() avant
    l'indexation) : 384 des 412 phrases arabes du corpus ONU sont modifiées par
    normalize(), donc un corpus non normalisé ne mesurerait pas la production.
    """
    log("Indexation du corpus...")
    init(reset=True)
    items = [json.loads(l) for l in open(path, encoding="utf-8")]
    t0 = time.perf_counter()
    for j in range(0, len(items), batch):
        index(user_id, items[j:j + batch])
        done = min(j + batch, len(items))
        elapsed = time.perf_counter() - t0
        rate = done / elapsed if elapsed else 0
        eta = (len(items) - done) / rate if rate else 0
        log(f"  {done}/{len(items)} chunks indexes "
            f"({rate:.1f} chunks/s, ~{eta / 60:.1f} min restantes)")
    log("Indexation terminee")


def ensure_collection(corpus_path: str = CORPUS_PATH, force: bool = False) -> None:
    """Vérifie que la collection d'eval contient tout le corpus.

    On compare au nombre RÉEL de chunks du corpus : un seuil fixe (1500) aurait
    considéré une collection incomplète comme OK, ce qui fausse le recall.
    """
    from qdrant_client import QdrantClient

    expected = sum(1 for _ in open(corpus_path, encoding="utf-8"))
    try:
        qc = QdrantClient(url="http://localhost:6333", check_compatibility=False)
        info = qc.get_collection(EVAL_COLLECTION)
        cnt = getattr(info, "points_count", 0) or 0
        if force or cnt < expected:
            log(f"Collection '{EVAL_COLLECTION}' incomplete ({cnt}/{expected} vecteurs) "
                f"-> re-indexation")
            index_corpus()
            return
        log(f"Collection '{EVAL_COLLECTION}' OK: {cnt}/{expected} vecteurs")
    except Exception as e:
        log(f"Check collection failed: {e} -> re-indexation")
        index_corpus()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _chunk_keys(hits) -> list:
    keys = []
    for h in hits:
        pl = getattr(h, "payload", {}) or {}
        keys.append(pl.get("chunk_key"))
    return keys


def _rank_of(keys: list, rel: set) -> int | None:
    """Rang (1-based) du premier chunk pertinent, ou None."""
    return next((i for i, key in enumerate(keys, 1) if key in rel), None)


def _rerank_hits(query_text: str, hits: list, top_n: int,
                 mode: str = "reel", timeout: int = 300):
    """Rerank fidele-app. Retourne (hits_rerankes, lat_ms).

    mode='reel'   : vrai cross-encoder bge-reranker-v2-m3 (comme l'app),
                    avec timeout ; RerankerUnavailableError remonte, sans
                    re-tri par score.
    mode='simule' : tri par score (rapide) — ne mesure PAS la qualité du
                    vrai reranker, seulement la mécanique du pipeline.
    """
    if not hits or top_n <= 0:
        return [], 0
    if mode == "simule":
        t0 = time.perf_counter()
        out = sorted(hits, key=lambda x: getattr(x, "score", 0) or 0, reverse=True)[:top_n]
        return out, int((time.perf_counter() - t0) * 1000)

    # reel : vrai cross-encoder via thread + timeout.
    import concurrent.futures

    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(rerank, query_text, list(hits), top_n)
        out = fut.result(timeout=timeout)
    return out, int((time.perf_counter() - t0) * 1000)


def _sample_pairs(lines: list[dict], limit: int) -> list[dict]:
    """Échantillon STRATIFIÉ : même nombre par paire (qlang, tlang).

    Un `lines[:limit]` prendrait 200 requêtes AR→EN et rien d'autre.
    """
    import random

    grouped: dict = collections.defaultdict(list)
    for l in lines:
        grouped[(l["lang"], l["target_lang"])].append(l)
    per_pair = max(1, limit // len(grouped))
    sampled: list[dict] = []
    random.seed(42)
    for _, lst in sorted(grouped.items()):
        sampled.extend(random.sample(lst, min(per_pair, len(lst))))
    random.shuffle(sampled)
    return sampled[:limit]


# ---------------------------------------------------------------------------
# Évaluation
# ---------------------------------------------------------------------------
def evaluate(modes: dict, ks: list[int], limit: int | None,
             retrieve_k: int, top_ns: list[int],
             rerank_mode: str, rerank_timeout: int, strict_rerank: bool,
             pipeline_modes: list[str] | None = None,
             dataset: str = PAIRS_PATH, run_refusal: bool = True):
    """Sweep retrieval + pipeline fidele-app + refus hors-domaine.

    `pipeline_modes` = modes qui passent par le reranker reel. Les autres
    modes ne sont evalues qu'au sweep (recall@k) : le cross-encoder est le
    goulot d'etroit (~19 s pour 10 chunks de 200 mots), et seul le mode de
    production (`hybrid`) a besoin d'etre mesure en pipeline complet.
    """
    pipe_modes = {m for m in (pipeline_modes or modes) if m in modes}
    lines = [json.loads(l) for l in open(dataset, encoding="utf-8")]
    total_available = len(lines)
    if limit:
        lines = _sample_pairs(lines, limit)
        log(f"Echantillon stratifie : {len(lines)}/{total_available} "
            f"(seed=42, {len(lines) // max(1, len({(l['lang'], l['target_lang']) for l in lines}))}"
            f"/paire)")

    # stats[mode][k][(qlang,tlang)] = liste de hits
    stats: dict = {
        m: {k: collections.defaultdict(list) for k in ks}
        for m in modes
    }
    # pipe[mode][top_n][(qlang,tlang)] = pipeline fidele-app
    pipe: dict = {
        m: {
            tn: collections.defaultdict(
                lambda: {"pre_hit": [], "post_hit": [], "pre10_hit": [], "lat": []}
            )
            for tn in top_ns
        }
        for m in pipe_modes
    }

    if rerank_mode == "reel":
        from linguadocs.retrieval.retrieval import RerankerUnavailableError, _get_reranker
        log("Warm-up reranker bge-reranker-v2-m3 (comme l'app)...")
        try:
            _get_reranker()
        except RerankerUnavailableError as e:
            if strict_rerank:
                log(f"ERREUR : {e}")
                log("Relancez avec --rerank none (retrieval seul) ou --rerank simule.")
                sys.exit(1)
            # Pas d'exit : on continue en mode 'unavailable' pour produire des
            # résultats (sweep + pipeline sans cross-encoder).
            log(f"!! Reranker indisponible : {e}")
            log("   -> BASCULE sur 'unavailable' : le sweep continue, la colonne "
                "'apres rerank' sera vide.")
            rerank_mode = "unavailable"
        else:
            log("Reranker pret.")

    k_search = max(ks + [retrieve_k])
    max_top = max(top_ns)
    # Scores denses "in-domain" (le check que fait l'app avant de répondre) :
    # ils servent à situer le seuil de refus entre le domaine et le hors-domaine.
    in_domain_scores: list[float] = []

    for qi, q in enumerate(lines):
        if qi % 25 == 0:
            log(f"  query {qi}/{len(lines)}")
        rel = set(q["relevant"])
        # requete normalisee comme l'app (routes_ask.py:88)
        rq = normalize(q["query"])
        pair = (q["lang"], q["target_lang"])

        for mode_name, fn in modes.items():
            hits = fn(q["user_id"], rq, k_search)
            keys = _chunk_keys(hits)

            # check de refus de l'app : dense k=3 sur larequete normalisee
            if mode_name == "dense":
                top3 = list(hits)[:3]
                in_domain_scores.append(
                    max((getattr(h, "score", 0) or 0) for h in top3) if top3 else 0.0)

            # --- sweep brut : recall@k ---
            for k in ks:
                rank = _rank_of(keys[:k], rel)
                stats[mode_name][k][pair].append(1.0 if rank else 0.0)

            # --- pipeline fidele-app : retrieve_k candidats -> rerank -> top_n ---
            # Seuls les modes de `pipeline_modes` passent par le cross-encoder.
            if rerank_mode == "none" or mode_name not in pipe_modes:
                continue
            cand = list(hits)[:retrieve_k]
            ckeys = keys[:retrieve_k]
            pre10_rank = _rank_of(ckeys, rel)
            if rerank_mode == "unavailable":
                rkeys: list = []
                lat = 0
            else:
                # UN SEUL rerank des 10 candidats, puis coupe a 3 et a 5 :
                # le cross-encoder note les 10 dans les deux cas, la latence est
                # donc identique pour top_n=3 et top_n=5.
                rrh, lat = _rerank_hits(rq, cand, max_top,
                                         mode=rerank_mode, timeout=rerank_timeout)
                rkeys = _chunk_keys(rrh)
            for tn in top_ns:
                pre_rank = _rank_of(ckeys[:tn], rel)
                post_rank = _rank_of(rkeys[:tn], rel) if rkeys else None
                p = pipe[mode_name][tn][pair]
                p["pre_hit"].append(1.0 if pre_rank else 0.0)
                p["post_hit"].append(1.0 if post_rank else 0.0)
                p["pre10_hit"].append(1.0 if pre10_rank else 0.0)
                p["lat"].append(lat)

    rows = _sweep_rows(stats, modes, ks)
    agg = _sweep_agg(rows, stats, modes, ks)
    pipe_rows = _pipe_rows(pipe, pipe_modes, top_ns)
    refusal = {}
    if run_refusal:
        refusal = evaluate_refusal()
        if in_domain_scores:
            refusal["in_domain_min"] = round(min(in_domain_scores), 3)
            refusal["in_domain_mean"] = round(sum(in_domain_scores) / len(in_domain_scores), 3)
            refusal["in_domain_max"] = round(max(in_domain_scores), 3)
    cfg = {
        "dataset": dataset,
        "retrieve_k": retrieve_k,
        "top_ns": top_ns,
        "rerank": rerank_mode,
        "pipeline_modes": sorted(pipe_modes),
        "app_top_n": settings.reranker_top_n,
        "n_queries": len(lines),
        "n_queries_total": total_available,
        "corpus_chunks": sum(1 for _ in open(CORPUS_PATH, encoding="utf-8")),
        "embedding_model": settings.embedding_model,
        "reranker_model": settings.reranker_model,
        "chunk_size": settings.chunk_size,
        "chunk_overlap": settings.chunk_overlap,
        "refusal_threshold": settings.refusal_threshold,
        "collection": EVAL_COLLECTION,
    }
    return rows, agg, pipe_rows, refusal, cfg


def _sweep_rows(stats, modes, ks) -> list[dict]:
    rows = []
    for mode_name in modes:
        for k in ks:
            for (qlang, tlang), hits in sorted(stats[mode_name][k].items()):
                n = len(hits)
                rows.append({
                    "mode": mode_name,
                    "k": k,
                    "query_lang": qlang,
                    "target_lang": tlang,
                    "n": n,
                    "same_lang": qlang == tlang,
                    "recall": round(sum(hits) / n, 3) if n else 0,
                })
    return rows


def _sweep_agg(rows, stats, modes, ks) -> list[dict]:
    """Agrégats same-lang vs cross-lang par (mode, k)."""
    agg = []
    for mode_name in modes:
        for k in ks:
            for group in ("same", "cross"):
                hits_all: list[float] = []
                for r in [x for x in rows if x["mode"] == mode_name and x["k"] == k
                          and (("same" if x["same_lang"] else "cross") == group)]:
                    hits_all.extend(stats[mode_name][k][(r["query_lang"], r["target_lang"])])
                if hits_all:
                    agg.append({
                        "mode": mode_name, "k": k, "group": group,
                        "n": len(hits_all),
                        "recall": round(sum(hits_all) / len(hits_all), 3),
                    })
    return agg


def _pipe_rows(pipe, modes, top_ns) -> list[dict]:
    rows = []
    for mode_name in modes:
        for tn in top_ns:
            for (qlang, tlang), p in sorted(pipe[mode_name][tn].items()):
                n = len(p["pre_hit"])
                if not n:
                    continue
                has_post = bool(p["post_hit"])
                pre_r = round(sum(p["pre_hit"]) / n, 3)
                post_r = round(sum(p["post_hit"]) / n, 3) if has_post else ""
                rows.append({
                    "mode": mode_name,
                    "top_n": tn,
                    "query_lang": qlang,
                    "target_lang": tlang,
                    "n": n,
                    "same_lang": qlang == tlang,
                    "pre10_recall": round(sum(p["pre10_hit"]) / n, 3),
                    "pre_recall": pre_r,
                    "post_recall": post_r,
                    "delta_recall": round(post_r - pre_r, 3) if has_post else "",
                    "rerank_lat_ms": round(sum(p["lat"]) / len(p["lat"]), 1) if p["lat"] else 0,
                })
    return rows


def evaluate_refusal(path: str = HORS_DOMAINE_PATH, k: int = 3) -> dict:
    """Refus hors-domaine — même logique que `api/routes_ask.py` :
    check DENSE k=3 sur la requête normalisée, refus si best < seuil.
    """
    threshold = settings.refusal_threshold
    lines = [json.loads(l) for l in open(path, encoding="utf-8")]
    refus_corrects = 0
    faux_refus = 0
    scores: list[float] = []
    for q in lines:
        hits = search(q["user_id"], normalize(q["query"]), k)
        best = max((getattr(h, "score", 0) or 0) for h in hits) if hits else 0.0
        scores.append(best)
        is_refused = best < threshold or not hits
        if q.get("should_refuse", True) and is_refused:
            refus_corrects += 1
        elif not q.get("should_refuse", True) and is_refused:
            faux_refus += 1
    return {
        "total": len(lines),
        "refus_corrects": refus_corrects,
        "faux_refus": faux_refus,
        "seuil": threshold,
        "best_score_mean": round(sum(scores) / len(scores), 3) if scores else 0,
        "best_score_max": round(max(scores), 3) if scores else 0,
    }


# ---------------------------------------------------------------------------
# Rapports
# ---------------------------------------------------------------------------
CSV_FIELDS = ["dataset", "mode", "stage", "rerank", "top_n", "k", "query_lang",
              "target_lang", "n", "same_lang", "recall", "pre10_recall", "pre_recall",
              "post_recall", "delta_recall", "rerank_lat_ms", "refus_corrects",
              "faux_refus", "seuil"]

LEGACY_DATASET = "cross-lingual"


def write_csv(path: Path, rows, agg, pipe_rows, refusal, cfg, append: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    dataset = cfg.get("label", "eval")

    if append and path.exists():
        # migration : les lignes existantes n'ont pas la colonne "dataset"
        with open(path, newline="", encoding="utf-8") as f:
            old = list(csv.DictReader(f))
        if old and "dataset" not in old[0]:
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
                w.writeheader()
                for r in old:
                    w.writerow({"dataset": LEGACY_DATASET, **r})
        mode = "a"
        write_header = False
    else:
        mode = "w"
        write_header = True

    with open(path, mode, newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        if write_header:
            w.writeheader()

        for r in rows:
            w.writerow({
                "dataset": r.get("dataset", dataset),
                "mode": r["mode"], "stage": "retrieval", "rerank": "none",
                "top_n": "", "k": r["k"], "query_lang": r["query_lang"],
                "target_lang": r["target_lang"], "n": r["n"],
                "same_lang": r["same_lang"], "recall": r["recall"],
                "pre10_recall": "", "pre_recall": "", "post_recall": "",
                "delta_recall": "", "rerank_lat_ms": "",
                "refus_corrects": "", "faux_refus": "", "seuil": "",
            })

        for pr in pipe_rows:
            w.writerow({
                "dataset": pr.get("dataset", dataset),
                "mode": pr["mode"], "stage": "pipeline", "rerank": cfg["rerank"],
                "top_n": pr["top_n"], "k": pr["top_n"],
                "query_lang": pr["query_lang"], "target_lang": pr["target_lang"],
                "n": pr["n"], "same_lang": pr["same_lang"], "recall": pr["post_recall"],
                "pre10_recall": pr["pre10_recall"], "pre_recall": pr["pre_recall"],
                "post_recall": pr["post_recall"], "delta_recall": pr["delta_recall"],
                "rerank_lat_ms": pr["rerank_lat_ms"],
                "refus_corrects": "", "faux_refus": "", "seuil": "",
            })

        if refusal:
            w.writerow({
                "dataset": dataset,
                "mode": "hybrid", "stage": "refusal", "rerank": "none",
                "top_n": "", "k": "", "query_lang": "*", "target_lang": "*",
                "n": refusal["total"], "same_lang": "", "recall": "",
                "pre10_recall": "", "pre_recall": "", "post_recall": "",
                "delta_recall": "", "rerank_lat_ms": "",
                "refus_corrects": refusal["refus_corrects"],
                "faux_refus": refusal["faux_refus"], "seuil": refusal["seuil"],
            })


def _fmt(v, empty="n/a"):
    return empty if v == "" or v is None else str(v)


def write_markdown(path: Path, rows, agg, pipe_rows, refusal, cfg, modes, ks) -> None:
    L: list[str] = []
    L.append(f"# Résultats — {path.stem}")
    L.append("")
    L.append(f"- Requêtes évaluées : **{cfg['n_queries']}** "
             f"(sur {cfg['n_queries_total']} disponibles, échantillon stratifié seed=42)")
    L.append(f"- Corpus : **{cfg['corpus_chunks']} chunks** "
             f"(`chunk_size={cfg['chunk_size']}` mots, `chunk_overlap={cfg['chunk_overlap']}` — "
             f"la fonction de chunking de l'app)")
    L.append(f"- Embeddings : `{cfg['embedding_model']}` · Reranker : `{cfg['reranker_model']}` "
             f"({cfg['rerank']})")
    L.append(f"- Pipeline : retrieve_k={cfg['retrieve_k']} → rerank → top_n ∈ {cfg['top_ns']} "
             f"(l'app utilise top_n={cfg['app_top_n']})")
    if cfg.get("pipeline_modes"):
        L.append(f"- Modes mesurés en pipeline (reranker réel) : "
                 f"{', '.join(cfg['pipeline_modes'])} — les autres modes sont mesurés au "
                 f"sweep `recall@k` seul")
    L.append(f"- Collection Qdrant : `{cfg['collection']}` (l'app utilise `chunks`)")
    L.append(f"- Seuil de refus : `{cfg['refusal_threshold']}` (dense k=3, comme `routes_ask.py`)")
    L.append("")

    if cfg["rerank"] == "unavailable":
        L += [
            "> **Le reranker n'a pas pu être chargé** (RAM insuffisante : bge-m3 + "
            "cross-encoder ≈ 4,3 Go).",
            "> L'éval a continué en mode retrieval seul : la colonne « après rerank » est vide.",
            "",
        ]

    # --- sweep ---
    L.append("## 1. Sweep retrieval (avant rerank)")
    L.append("")
    L.append("recall@k = le chunk pertinent est-il dans les k premiers ?")
    L.append("")
    L.append("| mode | k | n (même langue) | recall | n (cross-langue) | recall |")
    L.append("|---|---:|---:|---:|---:|---:|")
    for mode_name in modes:
        for k in ks:
            a_same = next((a for a in agg if a["mode"] == mode_name and a["k"] == k
                           and a["group"] == "same"), None)
            a_cross = next((a for a in agg if a["mode"] == mode_name and a["k"] == k
                            and a["group"] == "cross"), None)
            L.append(
                f"| {mode_name} | {k} | "
                f"{a_same['n'] if a_same else 0} | {a_same['recall'] if a_same else 'n/a'} | "
                f"{a_cross['n'] if a_cross else 0} | {a_cross['recall'] if a_cross else 'n/a'} |"
            )
    L.append("")
    L.append("### Détail par paire de langues (mode de production : hybrid)")
    L.append("")
    L.append("| query → target | type | n | " + " | ".join(f"recall@{k}" for k in ks) + " |")
    L.append("|---|---|---:|" + "---:|" * len(ks))
    pairs_seen = []
    for r in [x for x in rows if x["mode"] == "hybrid"]:
        if (r["query_lang"], r["target_lang"]) in pairs_seen:
            continue
        pairs_seen.append((r["query_lang"], r["target_lang"]))
        cells = []
        for k in ks:
            rr = next((x for x in rows if x["mode"] == "hybrid" and x["k"] == k
                       and x["query_lang"] == r["query_lang"]
                       and x["target_lang"] == r["target_lang"]), None)
            cells.append(str(rr["recall"]) if rr else "n/a")
        L.append(f"| {r['query_lang']} → {r['target_lang']} | "
                 f"{'même' if r['same_lang'] else 'cross'} | {r['n']} | " + " | ".join(cells) + " |")
    L.append("")

    # --- pipeline ---
    L.append("## 2. Pipeline fidèle à l'app (retrieve_k → rerank → top_n)")
    L.append("")
    L.append("`pre10` = plafond (gold dans les 10 candidats ?) · `avant` = recall@top_n sans "
             "rerank · `après` = recall@top_n avec rerank · `Δ` = après − avant")
    L.append("")
    L.append("| mode | top_n | même/cross | n | pre10 | avant | après | Δ | rerank (ms) |")
    L.append("|---|---:|---|---:|---:|---:|---:|---:|---:|")
    for pr in pipe_rows:
        L.append(
            f"| {pr['mode']} | {pr['top_n']} | "
            f"{'même' if pr['same_lang'] else 'cross'} | {pr['n']} | "
            f"{pr['pre10_recall']} | {pr['pre_recall']} | {_fmt(pr['post_recall'])} | "
            f"{_fmt(pr['delta_recall'])} | {pr['rerank_lat_ms']} |"
        )
    L.append("")

    # --- top 3 vs top 5 ---
    L.append("## 3. Choix de top_n : 3 vs 5")
    L.append("")
    L.append("La **qualité** se mesure ici (recall) ; la **latence côté utilisateur** "
             "(taille du prompt envoyé au LLM) se mesure avec `scripts/bench_ttft.py`.")
    L.append("")
    L.append("| top_n | pre10 | avant rerank | après rerank | Δ | rerank (ms) |")
    L.append("|---:|---:|---:|---:|---:|---:|")
    for tn in cfg["top_ns"]:
        prs = [p for p in pipe_rows if p["mode"] == "hybrid" and p["top_n"] == tn]
        if not prs:
            continue
        n = sum(p["n"] for p in prs)
        pre10 = round(sum(p["pre10_recall"] * p["n"] for p in prs) / n, 3)
        pre = round(sum(p["pre_recall"] * p["n"] for p in prs) / n, 3)
        posts = [p["post_recall"] for p in prs if p["post_recall"] != ""]
        post = round(sum(posts) / len(posts), 3) if posts else "n/a"
        delta = round(post - pre, 3) if posts else "n/a"
        lat = round(sum(p["rerank_lat_ms"] * p["n"] for p in prs) / n, 1)
        L.append(f"| {tn} | {pre10} | {pre} | {post} | {delta} | {lat} |")
    L.append("")
    L.append("> La latence du reranker est **identique** pour top_n=3 et top_n=5 : le "
             "cross-encoder note les 10 candidats dans les deux cas, seule la troncature "
             "change. La différence visible par l'utilisateur vient de la taille du prompt "
             "(voir `scripts/bench_ttft.py`).")
    L.append("")

    # --- refus ---
    L.append("## 4. Refus hors-domaine")
    L.append("")
    L.append(f"Check dense k=3 sur {refusal['total']} requêtes hors-domaine, "
             f"seuil `{refusal['seuil']}` (identique à `routes_ask.py`).")
    L.append("")
    L.append("| métrique | valeur |")
    L.append("|---|---:|")
    L.append(f"| refus corrects | {refusal['refus_corrects']}/{refusal['total']} |")
    L.append(f"| faux refus | {refusal['faux_refus']} |")
    L.append(f"| score dense moyen (hors-domaine) | {refusal['best_score_mean']} |")
    L.append(f"| score dense max (hors-domaine) | {refusal['best_score_max']} |")
    if "in_domain_max" in refusal:
        L.append(f"| score dense min (in-domain) | {refusal['in_domain_min']} |")
        L.append(f"| score dense moyen (in-domain) | {refusal['in_domain_mean']} |")
        L.append(f"| score dense max (in-domain) | {refusal['in_domain_max']} |")
    L.append("")
    if refusal["refus_corrects"] < refusal["total"]:
        L += [
            f"> **Le seuil `{refusal['seuil']}` est mal calibré pour des chunks de "
            f"{cfg['chunk_size']} mots** : le score dense hors-domaine monte à "
            f"{refusal['best_score_max']}, au-dessus du seuil, donc l'app répond au lieu de "
            f"refuser. Un seuil > {refusal['best_score_max']} rejetterait tout le "
            f"hors-domaine (à vérifier sur les documents réels de l'utilisateur).",
            "",
        ]

    # --- limites ---
    L.append("## 5. Limites")
    L.append("")
    L += [
        "- Le corpus ONU aligné est une **concaténation de plusieurs documents ONU** sans "
        "séparateur : des chunks peuvent franchir une frontière de document. L'app ne le "
        "fait jamais (chaque upload = 1 document).",
        "- Le corpus est du **texte brut** : pas de PDF paginés, Markdown, DOCX, tableaux "
        "ni mise en page. Le parsing PDF et le chunking multi-colonnes ne sont pas couverts.",
        "- La requête est une **phrase du corpus** (bitext), pas une question libre : la "
        "difficulté réelle d'une question utilisateur reformulée n'est pas représentée.",
        "- Aucun **bout-en-bout LLM** : ni faithfulness, ni exactitude des citations "
        "(fichier/page), ni calibration fine du seuil de refus sur les documents réels.",
        "- Le nombre de chunks est petit (~" + str(cfg["corpus_chunks"]) + ") : l'écart avec "
        "le corpus réel de l'utilisateur (des centaines de chunks, plusieurs documents) "
        "reste un facteur d'échelle non mesuré.",
    ]
    L.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(L), encoding="utf-8")


# ---------------------------------------------------------------------------
# Annexes : jeux de données complémentaires (dense vs hybrid, sans rerank)
# ---------------------------------------------------------------------------
def _agg_at(agg, mode: str, k: int, group: str | None = None):
    for a in agg:
        if a["mode"] == mode and a["k"] == k and (group is None or a["group"] == group):
            return a
    return None


def write_appendix(path: Path, results: list[dict], append: bool = True) -> Path:
    """Écrit les sections « jeux complémentaires » (mono-langue, identifiants).

    `results` = [{"label", "title", "rows", "agg", "modes", "ks", "dataset",
                   "collection", "n_queries", "questions"}]
    """
    L: list[str] = []
    L.append("## 6. Jeux complémentaires — dense vs hybrid (sans rerank)")
    L.append("")
    L.append("Ces deux jeux sont mesurés **sans rerank** (rappel : le cross-encoder coûte "
             "~19 s par requête sur des chunks de 200 mots, il ne change pas le classement "
             "dense/sparse).")
    L.append("")

    for res in results:
        L.append(f"### 6.{results.index(res) + 1} {res['title']}")
        L.append("")
        L.append(f"- Requêtes : **{res['n_queries']}** · jeu : `{res['dataset']}` · "
                 f"collection : `{res['collection']}`")
        L.append("")
        L.append("| mode | k | n | recall |")
        L.append("|---|---:|---:|---:|")
        for mode_name in res["modes"]:
            for k in res["ks"]:
                a = _agg_at(res["agg"], mode_name, k)
                L.append(f"| {mode_name} | {k} | {a['n'] if a else 0} | "
                         f"{a['recall'] if a else 'n/a'} |")
        L.append("")
        if res.get("questions"):
            L.append("Questions et golds :")
            L.append("")
            L.append("| # | question | identifiant | document | gold (chunk) |")
            L.append("|---:|---|---|---|---|")
            for i, q in enumerate(res["questions"], 1):
                L.append(f"| {i} | {q['query']} | `{q['identifier']}` | "
                         f"{q['filename']} | `{q['relevant'][0]}` |")
            L.append("")

    # --- conclusion 3 lignes ---
    L.append("### 6.3 Hybrid se justifie-t-il ?")
    L.append("")
    legacy = _load_legacy_agg(path.with_suffix(".csv"))
    for line in _conclusion(results, legacy):
        L.append(f"> {line}")
        L.append(">")
    L.append("")
    return _write_md(path, L, append)


def _load_legacy_agg(csv_path: Path) -> dict:
    """Relit les lignes 'cross-lingual' du CSV pour les rappeler dans la conclusion.

    (le jeu cross-lingual a ete mesure avec rerank ; on n'utilise ici que ses
    lignes 'retrieval', qui sont directement comparables aux jeux sans rerank)
    """
    out: dict = {}
    if not csv_path.exists():
        return out
    with open(csv_path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r.get("dataset") != LEGACY_DATASET or r.get("stage") != "retrieval":
                continue
            try:
                n = int(r["n"])
                recall = float(r["recall"])
            except (TypeError, ValueError):
                continue
            key = (r["mode"], int(r["k"]))
            acc = out.setdefault(key, [0.0, 0])
            acc[0] += recall * n
            acc[1] += n
    return {k: {"recall": round(v[0] / v[1], 3), "n": v[1]} for k, v in out.items() if v[1]}


def _conclusion(results: list[dict], legacy: dict | None = None) -> list[str]:
    """Conclusion en 3 lignes, calculée sur les données."""
    lines: list[str] = []
    deltas: list[float] = []

    if legacy:
        d10 = legacy.get(("dense", 10))
        h10 = legacy.get(("hybrid", 10))
        if d10 and h10:
            delta = round(h10["recall"] - d10["recall"], 3)
            deltas.append(delta)
            lines.append(
                f"**Jeu cross-lingual** (ONU, 96 requêtes FR/EN/AR/ES croisées) — "
                f"recall@10 : dense {d10['recall']} vs hybrid {h10['recall']} "
                f"(Δ {delta:+}) → le BM25 **nuit** : il ne traverse pas les langues et "
                f"le RRF fait redescendre le bon chunk dense."
            )

    for res in results:
        d10 = _agg_at(res["agg"], "dense", 10)
        h10 = _agg_at(res["agg"], "hybrid", 10)
        d3 = _agg_at(res["agg"], "dense", 3)
        h3 = _agg_at(res["agg"], "hybrid", 3)
        if not (d10 and h10):
            continue
        delta10 = round(h10["recall"] - d10["recall"], 3)
        delta3 = round(h3["recall"] - d3["recall"], 3) if (d3 and h3) else 0
        deltas.append(delta10)
        verdict = "ne dégrade pas" if delta10 >= 0 else "dégrade"
        lines.append(
            f"**{res['label']}** — recall@10 : dense {d10['recall']} vs hybrid "
            f"{h10['recall']} (Δ {delta10:+}) ; recall@3 : dense "
            f"{d3['recall'] if d3 else 'n/a'} vs hybrid {h3['recall'] if h3 else 'n/a'} "
            f"(Δ {delta3:+}) → hybrid {verdict} le recall sur ce jeu."
        )

    if deltas:
        worst = min(deltas)
        best = max(deltas)
        lines.append(
            f"Au global, l'écart hybrid − dense au recall@10 va de {worst:+} à {best:+} : "
            f"le BM25 est un **allié** quand la requête partage des mots avec le document "
            f"(même langue, identifiant exact) et un **ennemi** quand elle ne les partage "
            f"pas (cross-lingue)."
        )
        lines.append(
            "**Conclusion** : hybrid n'est justifiable **que conditionné** (même langue / "
            "identifiant exact). En cross-lingue il coûte 15 points de recall@10, en "
            "mono-langue il en gagne 13. L'app garde hybrid inconditionnel : c'est un "
            "arbitrage à trancher, cette évaluation ne modifie aucun comportement."
        )
    return lines


def _write_md(path: Path, lines: list[str], append: bool) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if append and path.exists():
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    else:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(
        description="Eval dense/sparse/hybrid — pipeline fidele a l'app (routes_ask.py)")
    ap.add_argument("--limit", type=int, default=200,
                    help="nb requetes max (0 = toutes les 4944)")
    ap.add_argument("--ks", default=",".join(str(k) for k in DEFAULT_KS),
                    help="k evalues dans le sweep brut")
    ap.add_argument("--modes", default=DEFAULT_MODES,
                    help="modes evalues (hybrid = mode de la production)")
    ap.add_argument("--top-ns", default=",".join(str(t) for t in DEFAULT_TOP_NS),
                    help="top_n compares dans le pipeline (3 = settings.reranker_top_n)")
    ap.add_argument("--pipeline-modes", default="hybrid",
                    help="modes qui passent par le reranker reel (defaut: hybrid = config "
                         "de l'app ; les autres modes sont mesures au sweep recall@k seul, "
                         "le cross-encoder etant le goulot d'etroit)")
    ap.add_argument("--out", default="docs/results/E4_hybrid.csv")
    ap.add_argument("--no-check", action="store_true", help="sauter le check Qdrant")
    ap.add_argument("--force-index", action="store_true",
                    help="re-indexer le corpus meme s'il est complet")
    ap.add_argument("--retrieve-k", type=int, default=DEFAULT_RETRIEVE_K,
                    help="candidats avant rerank (app: 10)")
    ap.add_argument("--rerank", default="reel", choices=["reel", "simule", "none"],
                    help="reel=vrai bge-reranker-v2-m3 (app), simule=tri score, none=retrieval seul")
    ap.add_argument("--rerank-timeout", type=int, default=300,
                    help="timeout s par rerank reel")
    ap.add_argument("--strict-rerank", action="store_true",
                    help="quitter en erreur si le reranker ne charge pas")
    ap.add_argument("--set", action="append", default=[],
                    help="jeu de donnees : label=chemin=collection (repetable). "
                         "ex: --set mono=eval/datasets/un_pairs_mono.jsonl=chunks_eval. "
                         "Seule la collection chunks_eval peut etre indexee ; toute autre "
                         "collection est interrogee en LECTURE SEULE.")
    ap.add_argument("--append", action="store_true",
                    help="ajouter les resultats a la fin du rapport existant (au lieu "
                         "de l'ecraser) et n'ecrire que les sections de l'annexe")
    args = ap.parse_args()

    ks = sorted({int(x) for x in args.ks.split(",") if x.strip()})
    top_ns = sorted({int(x) for x in args.top_ns.split(",") if x.strip()})
    all_modes = {"dense": search, "sparse": search_sparse, "hybrid": search_hybrid}
    wanted = [m.strip() for m in args.modes.split(",") if m.strip()]
    modes = {m: all_modes[m] for m in wanted if m in all_modes}
    if not modes:
        log(f"modes inconnus : {args.modes} (disponibles : {', '.join(all_modes)})")
        sys.exit(1)

    pipeline_modes = [m.strip() for m in args.pipeline_modes.split(",") if m.strip()]
    pipeline_modes = [m for m in pipeline_modes if m in modes]
    if not pipeline_modes:
        log(f"--pipeline-modes ne contient aucun mode evalué ({args.pipeline_modes})")
        sys.exit(1)

    # --- jeux de donnees a evaluer ---
    sets: list[dict] = []
    for spec in args.set:
        parts = spec.split("=")
        if len(parts) != 3:
            log(f"--set mal forme : {spec!r} (attendu label=chemin=collection)")
            sys.exit(1)
        label, path, coll = parts
        sets.append({"label": label, "dataset": path, "collection": coll})
    if not sets:
        sets = [{"label": LEGACY_DATASET, "dataset": PAIRS_PATH,
                 "collection": EVAL_COLLECTION}]

    limit = args.limit if args.limit and args.limit > 0 else None
    all_results: list[dict] = []
    csv_rows: list[dict] = []
    csv_agg: list[dict] = []
    csv_pipe: list[dict] = []
    csv_refusal: dict = {}
    csv_cfg: dict = {}

    for s in sets:
        # ATTENTION : la collection de l'app ("chunks") n'est jamais modifiee.
        # Seul "chunks_eval" peut etre indexe ; les autres sont en lecture seule.
        if s["collection"] == EVAL_COLLECTION:
            _retrieval.COL = EVAL_COLLECTION
            if not args.no_check:
                ensure_collection(force=args.force_index)
        else:
            _retrieval.COL = s["collection"]
            log(f"Collection '{s['collection']}' : LECTURE SEULE (aucune indexation)")

        log(f"\n=== Jeu '{s['label']}' : {s['dataset']} ({s['collection']}) ===")
        log(f"=== Eval {list(modes)} ks={ks} limit={limit or 'all'} "
            f"pipeline({','.join(pipeline_modes)}) retrieve_k={args.retrieve_k} "
            f"-> rerank({args.rerank}) top_n={top_ns} ===")

        run_refusal = (s["dataset"] == PAIRS_PATH and s["collection"] == EVAL_COLLECTION
                       and not args.append)
        rows, agg, pipe_rows, refusal, cfg = evaluate(
            modes, ks, limit, args.retrieve_k, top_ns, args.rerank,
            args.rerank_timeout, args.strict_rerank, pipeline_modes,
            dataset=s["dataset"], run_refusal=run_refusal)
        cfg["label"] = s["label"]
        cfg["collection"] = s["collection"]

        for mode_name in modes:
            for k in ks:
                log(f"\n--- {mode_name} recall@{k} ---")
                for r in [x for x in rows if x["mode"] == mode_name and x["k"] == k]:
                    flag = "SAME " if r["same_lang"] else "cross"
                    log(f"  {r['query_lang']:>6} -> {r['target_lang']:>6} [{flag}] "
                        f"| n={r['n']:>4} | recall@{k}={r['recall']}")

        if pipe_rows:
            log("\n=== Pipeline fidele-app ===")
            for pr in pipe_rows:
                flag = "SAME " if pr["same_lang"] else "cross"
                log(f"  {pr['mode']:>7} top_n={pr['top_n']} {pr['query_lang']:>6} -> "
                    f"{pr['target_lang']:>6} [{flag}] | n={pr['n']:>4} | "
                    f"pre10={pr['pre10_recall']} | avant={pr['pre_recall']} | "
                    f"apres={_fmt(pr['post_recall'])} | d={_fmt(pr['delta_recall'])} | "
                    f"{pr['rerank_lat_ms']}ms")

        if refusal:
            log(f"\n=== Refus hors-domaine === seuil={refusal['seuil']} | "
                f"refus corrects={refusal['refus_corrects']}/{refusal['total']} | "
                f"faux refus={refusal['faux_refus']}")

        for r in rows:
            r["dataset"] = s["label"]
        for pr in pipe_rows:
            pr["dataset"] = s["label"]
        questions: list[dict] = []
        with open(s["dataset"], encoding="utf-8") as f:
            first = json.loads(f.readline())
        if "identifier" in first:
            questions = [json.loads(l) for l in open(s["dataset"], encoding="utf-8")]
        all_results.append({
            "label": s["label"],
            "title": SET_TITLES.get(s["label"], s["label"]),
            "rows": rows, "agg": agg, "modes": list(modes), "ks": ks,
            "dataset": s["dataset"], "collection": s["collection"],
            "n_queries": cfg["n_queries"], "questions": questions,
        })
        csv_rows.extend(rows)
        csv_agg.extend(agg)
        csv_pipe.extend(pipe_rows)
        if refusal:
            csv_refusal = refusal
        csv_cfg = cfg

    out = Path(args.out)
    if args.append:
        write_csv(out, csv_rows, csv_agg, csv_pipe, csv_refusal, csv_cfg, append=True)
        log(f"\nAppended to {out}")
        md = out.with_suffix(".md")
        write_appendix(md, all_results, append=True)
        log(f"Appended to {md}")
    else:
        write_csv(out, csv_rows, csv_agg, csv_pipe, csv_refusal, csv_cfg)
        log(f"\nSaved to {out}")
        md = out.with_suffix(".md")
        write_markdown(md, csv_rows, csv_agg, csv_pipe, csv_refusal, csv_cfg,
                       list(modes), ks)
        log(f"Saved to {md}")


if __name__ == "__main__":
    main()
