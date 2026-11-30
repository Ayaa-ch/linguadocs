# Résultats — E4_hybrid

- Requêtes évaluées : **96** (sur 4866 disponibles, échantillon stratifié seed=42)
- Corpus : **317 chunks** (`chunk_size=200` mots, `chunk_overlap=40` — la fonction de chunking de l'app)
- Embeddings : `BAAI/bge-m3` · Reranker : `BAAI/bge-reranker-v2-m3` (reel)
- Pipeline : retrieve_k=10 → rerank → top_n ∈ [3, 5] (l'app utilise top_n=3)
- Modes mesurés en pipeline (reranker réel) : hybrid — les autres modes sont mesurés au sweep `recall@k` seul
- Collection Qdrant : `chunks_eval` (l'app utilise `chunks`)
- Seuil de refus : `0.3` (dense k=3, comme `routes_ask.py`)

## 1. Sweep retrieval (avant rerank)

recall@k = le chunk pertinent est-il dans les k premiers ?

| mode | k | n (même langue) | recall | n (cross-langue) | recall |
|---|---:|---:|---:|---:|---:|
| dense | 1 | 0 | n/a | 96 | 0.156 |
| dense | 3 | 0 | n/a | 96 | 0.417 |
| dense | 5 | 0 | n/a | 96 | 0.562 |
| dense | 10 | 0 | n/a | 96 | 0.729 |
| sparse | 1 | 0 | n/a | 96 | 0.0 |
| sparse | 3 | 0 | n/a | 96 | 0.021 |
| sparse | 5 | 0 | n/a | 96 | 0.042 |
| sparse | 10 | 0 | n/a | 96 | 0.094 |
| hybrid | 1 | 0 | n/a | 96 | 0.0 |
| hybrid | 3 | 0 | n/a | 96 | 0.271 |
| hybrid | 5 | 0 | n/a | 96 | 0.385 |
| hybrid | 10 | 0 | n/a | 96 | 0.573 |

### Détail par paire de langues (mode de production : hybrid)

| query → target | type | n | recall@1 | recall@3 | recall@5 | recall@10 |
|---|---|---:|---:|---:|---:|---:|
| ar → en | cross | 8 | 0.0 | 0.0 | 0.0 | 0.0 |
| ar → es | cross | 8 | 0.0 | 0.5 | 0.5 | 0.625 |
| ar → fr | cross | 8 | 0.0 | 0.375 | 0.375 | 0.5 |
| en → ar | cross | 8 | 0.0 | 0.125 | 0.5 | 0.625 |
| en → es | cross | 8 | 0.0 | 0.375 | 0.5 | 0.625 |
| en → fr | cross | 8 | 0.0 | 0.5 | 0.5 | 0.875 |
| es → ar | cross | 8 | 0.0 | 0.0 | 0.125 | 0.5 |
| es → en | cross | 8 | 0.0 | 0.5 | 0.75 | 0.875 |
| es → fr | cross | 8 | 0.0 | 0.0 | 0.25 | 0.5 |
| fr → ar | cross | 8 | 0.0 | 0.0 | 0.0 | 0.125 |
| fr → en | cross | 8 | 0.0 | 0.625 | 0.75 | 0.75 |
| fr → es | cross | 8 | 0.0 | 0.25 | 0.375 | 0.875 |

## 2. Pipeline fidèle à l'app (retrieve_k → rerank → top_n)

`pre10` = plafond (gold dans les 10 candidats ?) · `avant` = recall@top_n sans rerank · `après` = recall@top_n avec rerank · `Δ` = après − avant

| mode | top_n | même/cross | n | pre10 | avant | après | Δ | rerank (ms) |
|---|---:|---|---:|---:|---:|---:|---:|---:|
| hybrid | 3 | cross | 8 | 0.0 | 0.0 | 0.0 | 0.0 | 18993.2 |
| hybrid | 3 | cross | 8 | 0.625 | 0.5 | 0.5 | 0.0 | 19158.1 |
| hybrid | 3 | cross | 8 | 0.5 | 0.375 | 0.5 | 0.125 | 19833.9 |
| hybrid | 3 | cross | 8 | 0.625 | 0.125 | 0.625 | 0.5 | 18129.6 |
| hybrid | 3 | cross | 8 | 0.625 | 0.375 | 0.5 | 0.125 | 16988.1 |
| hybrid | 3 | cross | 8 | 0.875 | 0.5 | 0.625 | 0.125 | 17635.1 |
| hybrid | 3 | cross | 8 | 0.5 | 0.0 | 0.25 | 0.25 | 19287.9 |
| hybrid | 3 | cross | 8 | 0.875 | 0.5 | 0.75 | 0.25 | 18420.5 |
| hybrid | 3 | cross | 8 | 0.5 | 0.0 | 0.25 | 0.25 | 18018.6 |
| hybrid | 3 | cross | 8 | 0.125 | 0.0 | 0.0 | 0.0 | 19152.1 |
| hybrid | 3 | cross | 8 | 0.75 | 0.625 | 0.375 | -0.25 | 18725.5 |
| hybrid | 3 | cross | 8 | 0.875 | 0.25 | 0.625 | 0.375 | 21194.9 |
| hybrid | 5 | cross | 8 | 0.0 | 0.0 | 0.0 | 0.0 | 18993.2 |
| hybrid | 5 | cross | 8 | 0.625 | 0.5 | 0.5 | 0.0 | 19158.1 |
| hybrid | 5 | cross | 8 | 0.5 | 0.375 | 0.5 | 0.125 | 19833.9 |
| hybrid | 5 | cross | 8 | 0.625 | 0.5 | 0.625 | 0.125 | 18129.6 |
| hybrid | 5 | cross | 8 | 0.625 | 0.5 | 0.5 | 0.0 | 16988.1 |
| hybrid | 5 | cross | 8 | 0.875 | 0.5 | 0.75 | 0.25 | 17635.1 |
| hybrid | 5 | cross | 8 | 0.5 | 0.125 | 0.5 | 0.375 | 19287.9 |
| hybrid | 5 | cross | 8 | 0.875 | 0.75 | 0.875 | 0.125 | 18420.5 |
| hybrid | 5 | cross | 8 | 0.5 | 0.25 | 0.375 | 0.125 | 18018.6 |
| hybrid | 5 | cross | 8 | 0.125 | 0.0 | 0.125 | 0.125 | 19152.1 |
| hybrid | 5 | cross | 8 | 0.75 | 0.75 | 0.75 | 0.0 | 18725.5 |
| hybrid | 5 | cross | 8 | 0.875 | 0.375 | 0.75 | 0.375 | 21194.9 |

## 3. Choix de top_n : 3 vs 5

La **qualité** se mesure ici (recall) ; la **latence côté utilisateur** (taille du prompt envoyé au LLM) se mesure avec `scripts/bench_ttft.py`.

| top_n | pre10 | avant rerank | après rerank | Δ | rerank (ms) |
|---:|---:|---:|---:|---:|---:|
| 3 | 0.573 | 0.271 | 0.417 | 0.146 | 18794.8 |
| 5 | 0.573 | 0.385 | 0.521 | 0.136 | 18794.8 |

> La latence du reranker est **identique** pour top_n=3 et top_n=5 : le cross-encoder note les 10 candidats dans les deux cas, seule la troncature change. La différence visible par l'utilisateur vient de la taille du prompt (voir `scripts/bench_ttft.py`).

## 4. Refus hors-domaine

Check dense k=3 sur 20 requêtes hors-domaine, seuil `0.3` (identique à `routes_ask.py`).

| métrique | valeur |
|---|---:|
| refus corrects | 0/20 |
| faux refus | 0 |
| score dense moyen (hors-domaine) | 0.394 |
| score dense max (hors-domaine) | 0.456 |
| score dense min (in-domain) | 0.47 |
| score dense moyen (in-domain) | 0.618 |
| score dense max (in-domain) | 0.824 |

> **Le seuil `0.3` est mal calibré pour des chunks de 200 mots** : le score dense hors-domaine monte à 0.456, au-dessus du seuil, donc l'app répond au lieu de refuser. Un seuil > 0.456 rejetterait tout le hors-domaine (à vérifier sur les documents réels de l'utilisateur).

## 5. Limites

- Le corpus ONU aligné est une **concaténation de plusieurs documents ONU** sans séparateur : des chunks peuvent franchir une frontière de document. L'app ne le fait jamais (chaque upload = 1 document).
- Le corpus est du **texte brut** : pas de PDF paginés, Markdown, DOCX, tableaux ni mise en page. Le parsing PDF et le chunking multi-colonnes ne sont pas couverts.
- La requête est une **phrase du corpus** (bitext), pas une question libre : la difficulté réelle d'une question utilisateur reformulée n'est pas représentée.
- Aucun **bout-en-bout LLM** : ni faithfulness, ni exactitude des citations (fichier/page), ni calibration fine du seuil de refus sur les documents réels.
- Le nombre de chunks est petit (~317) : l'écart avec le corpus réel de l'utilisateur (des centaines de chunks, plusieurs documents) reste un facteur d'échelle non mesuré.

## 7. Refus hors-domaine — pourquoi 0.30 ne tient plus

Mesures faites sur les **vrais documents** de l'utilisateur (collection `chunks`,
lecture seule) avec la logique exacte de `routes_ask.py` (check dense k=3 sur la
requête normalisée) : 15 questions réelles (in-domain) et 20 requêtes
hors-domaine × 8 utilisateurs (160 mesures).

### 7.1 Distributions de scores denses

| configuration | in-domain (15) | hors-domaine (160) | refus à 0.30 |
|---|---|---|---|
| **actuelle** : bge-m3 + chunks 200 mots | min 0.372 · médiane **0.571** · max 0.760 | min 0.231 · médiane **0.356** · max 0.519 | 22/160 refusés, **0/15 faux refus** |
| e5-small + mêmes chunks | min 0.737 · médiane 0.828 · max 0.879 | min 0.693 · médiane 0.773 · max 0.844 | **0/160** refusés |
| e5-small + corpus ONU 1 phrase/chunk (protocole historique) | médiane 0.886 | médiane 0.778 | 0/20 |
| bge-m3 + corpus ONU 1 phrase/chunk (protocole historique) | médiane 0.804 | médiane 0.384 | 0/20 |

### 7.2 Pourquoi « ça marchait avant »

1. **Le seuil 0.30 vient bien de e5-small** : il a été introduit par le commit
   `ec4ae1c` (« hybrid », 27/09) — le même commit qui créait le mécanisme de
   refus, le jeu hors-domaine et le retrieval hybride. À ce moment-là
   `retrieval.py` chargeait `SentenceTransformer("intfloat/multilingual-e5-small")`
   (384 dims, préfixes `query:` / `passage:`).
2. **Mais avec e5-small, 0.30 ne refusait rien du tout** : l'échelle de cosinus
   d'e5-small est décalée vers le haut (hors-domaine : 0.693 → 0.844). Un seuil
   à 0.30 ne peut donc pas les atteindre. Mesuré : **0/160 refusés**.
3. **Ce qui faisait « marcher » le refus était un bug d'échelle** : jusqu'au
   commit `9f15340`, le contrôle comparait le score du retrieval *selon le
   mode*, et le mode par défaut était `hybrid` — dont le score est un score
   **RRF** (≈ 0.02), toujours inférieur à 0.30. L'app refusait donc
   **systématiquement tout** en mode hybrid. C'est ce comportement
   « tout ou rien » qui donnait l'impression que le refus était fiable.
4. **Le correctif `9f15340`** (1er/10) bascule le contrôle sur un check
   dense k=3 : l'échelle redevient 0-1, et 0.30 se révèle beaucoup trop bas.
   Depuis, le refus ne se déclenche plus que sur 14 % des cas hors-domaine.

Le passage à bge-m3 n'est donc **pas** la cause du déclin : c'est le correctif
du check dense (ligne `routes_ask.py:111`) qui a changé la sémantique du seuil.

### 7.3 Seuil proposé (proposition, rien n'est modifié dans l'app)

| seuil | faux refus (15 questions réelles) | hors-domaine non refusé (160) |
|---:|---:|---:|
| 0.30 (actuel) | 0/15 | 138/160 (86 %) |
| 0.37 | 0/15 | 57/160 (36 %) |
| 0.45 | 1/15 | 4/160 (2,5 %) |
| **0.47** | **1/15 (6,7 %)** | **3/160 (1,9 %)** |
| 0.52 | 5/15 (33 %) | 0/160 |

**Proposition : `REFUSAL_THRESHOLD = 0.45`–`0.47`** (0.47 = seuil qui minimise
le coût pondéré, 0.45 = point d'équilibre). Le seul faux refus à 0.45+ est la
question « Quel jeu de données doit être téléchargé au premier lancement ? »
(score 0.372) : la réponse est dans le README mais formulée en anglais
(« The first run downloads Stanford SST-2 ») — c'est un cas de reformulation
cross-lingue, pas un mauvais document.

> **Limite** : 15 questions réelles et 20 questions hors-domaine, c'est un
> échantillon petit. Les distributions se chevauchent (hors-domaine max 0.519 >
> in-domain min 0.372) : aucun seuil ne sépare parfaitement les deux
> populations. À revalider sur un échantillon de questions réelles plus large
> avant de toucher à `settings.REFUSAL_THRESHOLD`.
