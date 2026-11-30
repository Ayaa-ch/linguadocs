"""Prépare le corpus ONU pour l'évaluation — découpage identique à l'app.

Entrée  : eval/datasets/un/UNv1.0.{split}.{lang}
          (une phrase par ligne ; la ligne i est la MÊME phrase dans les 4 langues)
Sortie  : eval/datasets/un_corpus.jsonl        (chunks à indexer)
          eval/datasets/un_pairs.jsonl         (requêtes cross-lingues + gold)

Découpage
---------
On regroupe les phrases d'une langue DANS LEUR ORDRE D'ORIGINE, puis on
appelle la fonction de chunking DE L'APP (`ingest.chunker.chunk_pages`) avec
les mêmes réglages que la production (`settings.chunk_size` / `settings.chunk_overlap`).
Le texte est normalisé comme dans `ingest/indexer.py` avant d'être découpé.

Le "gold" d'une requête est l'ensemble des chunks qui contiennent la phrase
gold : avec un chevauchement de 40 mots, une phrase à cheval sur une
frontière appartient à 2 chunks, les deux sont gold.

Note : le corpus ONU aligné est une CONCATÉNATION de plusieurs documents ONU
(agendas, rapports) sans séparateur de document. Les chunks peuvent donc
franchir une frontière de document — l'app ne le fait jamais, car chaque
upload est un document. C'est une limite connue du jeu de données, pas du
découpage (voir docs/results/E4_hybrid.md, section « Limites »).
"""
import json
import sys
from itertools import permutations
from pathlib import Path

sys.path.insert(0, "src")

from linguadocs.ingest.chunker import chunk_pages
from linguadocs.ingest.language import normalize
from linguadocs.ingest.parsers import Page
from linguadocs.settings import settings

LANGS = ("ar", "en", "fr", "es")
DATA_DIR = Path("eval/datasets/un")
OUT_DIR = Path("eval/datasets")

# Une "page" de ~20 phrases. Le chunker de l'app ne force PAS de flush entre
# les pages (le chevauchement est conservé), donc le découpage final est le
# même qu'avec un document unique — seule la métadonnée "page" change.
SENTENCES_PER_PAGE = 20

# Phrases de moins de N mots : ignorées (titres, Isolated words -> bruit).
MIN_WORDS = 8


def log(msg: str = "") -> None:
    print(msg, flush=True)


def load_aligned(split: str = "devset", n: int = 500) -> list[dict]:
    """Charge les phrases alignées du corpus ONU (index i = même phrase partout)."""
    files: dict[str, list[str]] = {}
    for lang in LANGS:
        path = DATA_DIR / f"UNv1.0.{split}.{lang}"
        if not path.exists():
            log(f"Fichier manquant : {path}")
            continue
        files[lang] = path.read_text(encoding="utf-8").splitlines()

    if not files:
        raise SystemExit(f"Aucun fichier aligné dans {DATA_DIR}")

    available = list(files.keys())
    min_len = min(len(files[l]) for l in available)
    total = min(n, min_len)
    log(f"{split} : {min_len} lignes alignées par langue, {total} phrases lues")

    return [
        {"i": i, **{l: files[l][i].strip() for l in available}}
        for i in range(total)
    ]


def filter_sentences(pairs: list[dict], langs=LANGS, min_words: int = MIN_WORDS):
    """Garde les phrases présentes dans TOUTES les langues, assez longues et sans doublon.

    Toutes les langues doivent être présentes : sinon les index de phrase
    divergent entre les langues et le gold cross-lingual devient faux.
    """
    seen: set[str] = set()
    kept: list[tuple[int, dict]] = []
    dropped_short = dropped_dup = dropped_missing = 0

    for p in pairs:
        if not all(p.get(l) for l in langs):
            dropped_missing += 1
            continue
        texts = [p[l] for l in langs]
        if min(len(t.split()) for t in texts) < min_words:
            dropped_short += 1
            continue
        if texts[0] in seen:
            dropped_dup += 1
            continue
        seen.add(texts[0])
        kept.append((p["i"], p))

    log(
        f"Phrases retenues : {len(kept)} / {len(pairs)} "
        f"(écartées : {dropped_short} trop courtes, {dropped_dup} doublons, "
        f"{dropped_missing} incomplètes)"
    )
    return kept


def chunk_language(sentences: list[str], lang: str) -> tuple[list[dict], dict[int, list[str]]]:
    """Découpe une langue comme l'app découperait UN document.

    Retourne (chunks, gold) où gold[i] = liste des chunk_keys contenant la
    phrase i (1 chunk, ou 2 quand la phrase est à cheval sur le chevauchement).
    """
    pages: list[Page] = []
    for start in range(0, len(sentences), SENTENCES_PER_PAGE):
        raw = "\n".join(sentences[start:start + SENTENCES_PER_PAGE])
        pages.append(Page(text=normalize(raw), page_number=len(pages) + 1))

    chunks = chunk_pages(
        pages,
        chunk_size=settings.chunk_size,
        overlap=settings.chunk_overlap,
        doc_title=f"un_{lang}",
    )
    for c in chunks:
        c["lang"] = lang
        c["filename"] = f"un_{lang}.txt"

    # Gold : le texte d'un chunk est " ".join(tokens) ; la phrase y apparaît donc
    # mot pour mot. Recherche par sous-chaîne (exacte, pas d'approximation).
    gold: dict[int, list[str]] = {i: [] for i in range(len(sentences))}
    for i, sent in enumerate(sentences):
        needle = " ".join(normalize(sent).split())
        if not needle:
            continue
        for c in chunks:
            if needle in c["text"]:
                gold[i].append(c["chunk_key"])

    missing = [i for i, g in gold.items() if not g]
    if missing:
        # Le chunker de l'app peut couper une phrase en deux quand le chunk est
        # plein (et que la phrase est plus longue que l'overlap de 40 mots) :
        # la phrase n'est alors contiguë dans AUCUN chunk -> pas de gold possible.
        # Ces phrases sont exclues de l'éval (et signalées).
        lens = [len(normalize(sentences[i]).split()) for i in missing]
        log(f"  {lang}: {len(missing)} phrase(s) coupées en 2 par le chunker "
            f"({min(lens)}-{max(lens)} mots) -> exclues de l'éval")
    return chunks, gold


def build(pairs: list[dict], langs=LANGS, user_id: str = "alice") -> None:
    """Construit corpus.jsonl (chunks) et pairs.jsonl (requêtes + gold)."""
    kept = filter_sentences(pairs, langs)

    chunks_by_lang: dict[str, list[dict]] = {}
    gold_by_lang: dict[str, dict[int, list[str]]] = {}
    for lang in langs:
        sentences = [p[lang] for _, p in kept]
        chunks, gold = chunk_language(sentences, lang)
        chunks_by_lang[lang] = chunks
        gold_by_lang[lang] = gold
        sizes = [len(c["text"].split()) for c in chunks]
        log(
            f"  {lang} : {len(sentences)} phrases -> {len(chunks)} chunks "
            f"({settings.chunk_size} mots, overlap {settings.chunk_overlap}) "
            f"| mots/chunk min={min(sizes) if sizes else 0} "
            f"max={max(sizes) if sizes else 0} "
            f"moy={sum(sizes) // max(1, len(sizes))}"
        )

    corpus_path = OUT_DIR / "un_corpus.jsonl"
    pairs_path = OUT_DIR / "un_pairs.jsonl"
    n_pairs = 0

    with open(corpus_path, "w", encoding="utf-8", newline="\n") as fc, \
         open(pairs_path, "w", encoding="utf-8", newline="\n") as fq:

        for lang in langs:
            for c in chunks_by_lang[lang]:
                fc.write(json.dumps({
                    "chunk_key": c["chunk_key"],
                    "text": c["text"],
                    "lang": c["lang"],
                    "page": c["page"],
                    "filename": c["filename"],
                }, ensure_ascii=False) + "\n")

        for idx, (_, p) in enumerate(kept):
            for qlang, tlang in permutations(langs, 2):
                relevant = gold_by_lang[tlang][idx]
                if not relevant:
                    continue
                fq.write(json.dumps({
                    "user_id": user_id,
                    "lang": qlang,
                    "target_lang": tlang,
                    "query": normalize(p[qlang]),
                    "target_text": normalize(p[tlang]),
                    "relevant": relevant,
                }, ensure_ascii=False) + "\n")
                n_pairs += 1

    log(f" Corpus  : {corpus_path} "
        f"({sum(len(c) for c in chunks_by_lang.values())} chunks)")
    log(f" Requêtes: {pairs_path} ({n_pairs} requêtes cross-lingues)")
    n_sent = len(kept) * len(list(permutations(langs, 2)))
    if n_pairs < n_sent:
        log(f" (exclues : {n_sent - n_pairs} paires dont la phrase gold est "
            f"coupée en 2 par le chunker)")

    n_mono = build_mono(kept, gold_by_lang, langs, user_id)
    log(f" Mono-langue: {OUT_DIR / 'un_pairs_mono.jsonl'} ({n_mono} requêtes)")


def build_mono(kept, gold_by_lang, langs, user_id: str = "alice",
               per_lang: int = 25, seed: int = 42) -> int:
    """Jeu de test mono-langue : 25 requêtes par langue (FR→FR, AR→AR, EN→EN, ES→ES).

    La requête est la phrase source ; le gold est le chunk qui la contient.
    Sert à mesurer le retrieval EN LANGUE (le cas d'usage dominant), là où le
    jeu cross-lingual mesure le passage d'une langue à l'autre.
    """
    import random

    out = OUT_DIR / "un_pairs_mono.jsonl"
    n = 0
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        for lang in langs:
            idxs = [i for i in range(len(kept)) if gold_by_lang[lang][i]]
            rng = random.Random(seed)
            picked = rng.sample(idxs, min(per_lang, len(idxs)))
            for i in sorted(picked):
                _, p = kept[i]
                f.write(json.dumps({
                    "user_id": user_id,
                    "lang": lang,
                    "target_lang": lang,
                    "query": normalize(p[lang]),
                    "target_text": normalize(p[lang]),
                    "relevant": gold_by_lang[lang][i],
                }, ensure_ascii=False) + "\n")
                n += 1
    return n


# --------------------------------------------------------------------------
# Requêtes hors-domaine
# --------------------------------------------------------------------------
# Le retrieval ne doit AUCUNE de ces requêtes retrouver dans le corpus ONU :
# c'est ce que mesure run_hybrid.py (section « refus », seuil settings).
# Produites ici pour être reproductibles — aucun autre script du dépôt ne
# générait ce fichier.
HORS_DOMAINE_USER = "alice"
HORS_DOMAINE_QUERIES = [
    "Comment préparer une paella valencienne traditionnelle ?",
    "Quelle est la recette du couscous marocain ?",
    "Weather forecast for Paris tomorrow",
    "Who won the last football World Cup final ?",
    "Comment faire un gâteau au chocolat moelleux ?",
    "What is the best strategy to win at chess ?",
    "ما هي وصفة الكبسة السعودية ؟",
    "كيف أتعلم العزف على العود ؟",
    "Recette de crêpes bretonnes faciles",
    "Quel est le programme TV de ce soir sur TF1 ?",
    "How to train for a marathon in 3 months ?",
    "Où acheter les moins chères chaussures de sport à Lyon ?",
    "Comment planter des tomates dans son jardin ?",
    "What are the latest iPhone 15 features ?",
    "Quelle est la météo à Dakar cette semaine ?",
    "How to make homemade pizza dough ?",
    "ما هي نتائج مباراة ريال مدريد أمس ؟",
    "Comment réparer une fuite d'eau dans la cuisine ?",
    "What is the score of yesterday's basketball game ?",
    "Comment apprendre à danser la salsa ?",
]


def build_hors_domaine(path: Path | None = None) -> Path:
    """Écrit les 20 requêtes hors-domaine (format {user_id, query, should_refuse}).

    newline="\\n" : le fichier d'origine est en LF pur (pas de CRLF Windows).
    """
    out = path if path is not None else (OUT_DIR / "un_pairs_hors_domaine.jsonl")
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        for q in HORS_DOMAINE_QUERIES:
            f.write(json.dumps(
                {"user_id": HORS_DOMAINE_USER, "query": q, "should_refuse": True},
                ensure_ascii=False,
            ) + "\n")
    log(f"Hors-domaine : {out} ({len(HORS_DOMAINE_QUERIES)} lignes)")
    return out


if __name__ == "__main__":
    pairs = load_aligned(split="devset", n=500)
    build(pairs, langs=LANGS)
    build_hors_domaine()
