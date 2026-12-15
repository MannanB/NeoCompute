"""Embed 120,000 news articles on GPUs in parallel, then search them from your laptop.

    python examples/semantic_search.py                        # embed AG News, then search
    python examples/semantic_search.py --docs ~/notes         # your own .txt / .md files instead
    python examples/semantic_search.py --query "chip export rules"

Shows:

* a Hugging Face dataset as a source volume, and a folder on this machine as another
  (uploaded once, by content; changed files mean a new upload);
* one dataset split into shards with ``map``, each job writing its part to a shared writable
  volume (``/index``) with ``commit()``; jobs writing the same volume at once never undo each other;
* skipping work that's already done, so running it again only embeds what's missing;
* looking at results from this machine with ``Volume.ls`` and ``Volume.info``;
* ``env`` for the job's environment.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import neocompute as nc

MODEL = "sentence-transformers/all-MiniLM-L6-v2"
SHARDS = 8

image = nc.Image.python().pip_install("sentence-transformers>=3", "pandas", "pyarrow", "numpy")
app = nc.App("search", image=image)

news = nc.Volume("ag-news", source="hf://datasets/fancyzhx/ag_news")
index = nc.Volume("search-index")


def load_texts(root: Path) -> list[str]:
    """The documents, in a stable order, from AG News's parquet files or a folder of text files."""
    parquet = sorted(root.glob("data/train-*.parquet"))
    if parquet:
        import pandas as pd

        return pd.concat(pd.read_parquet(p) for p in parquet)["text"].tolist()
    return [p.read_text(encoding="utf-8", errors="replace") for p in sorted(root.rglob("*")) if p.suffix in (".txt", ".md")]


@app.function(gpu=1, timeout=1800, env={"TOKENIZERS_PARALLELISM": "false"}, volumes={"/docs": news, "/index": index})
def embed_shard(corpus: str, shard: int, shards: int) -> str:
    import numpy as np
    from sentence_transformers import SentenceTransformer

    out = nc.resolve_path(f"/index/{corpus}/shard-{shard:03d}-of-{shards:03d}.npy")
    if out.exists():  # done on an earlier run, or by an earlier attempt of this one
        return f"shard {shard}: already there"
    texts = load_texts(nc.resolve_path("/docs"))[shard::shards]
    model = SentenceTransformer(MODEL, device="cuda" if _cuda() else "cpu")
    vectors = model.encode(texts, batch_size=256, normalize_embeddings=True, show_progress_bar=False)
    out.parent.mkdir(parents=True, exist_ok=True)
    np.save(out, vectors.astype(np.float16))
    index.commit()  # visible to other jobs and to your machine now, not only when the job ends
    return f"shard {shard}: {len(texts)} documents"


def _cuda() -> bool:
    import torch

    return torch.cuda.is_available()


@app.function(cpu=2, memory=8, timeout=600, volumes={"/docs": news, "/index": index})
def search(corpus: str, queries: list[str], shards: int, k: int = 5) -> list[list[tuple[float, str]]]:
    """Exact nearest neighbours, on CPU: 120k vectors of 384 numbers is a 92 MB matrix."""
    import numpy as np
    from sentence_transformers import SentenceTransformer

    index.reload()  # take in shards other jobs committed after this one started
    texts = load_texts(nc.resolve_path("/docs"))
    root = nc.resolve_path(f"/index/{corpus}")
    vectors = np.zeros((len(texts), 384), dtype=np.float32)
    for shard in range(shards):
        vectors[shard::shards] = np.load(root / f"shard-{shard:03d}-of-{shards:03d}.npy")
    asked = SentenceTransformer(MODEL, device="cpu").encode(queries, normalize_embeddings=True)
    found = []
    for scores in asked @ vectors.T:
        best = np.argsort(-scores)[:k]
        found.append([(float(scores[i]), " ".join(texts[i].split())[:160]) for i in best])
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--docs", help="a folder of .txt/.md files to search instead of AG News")
    parser.add_argument("--query", action="append", help="repeatable")
    parser.add_argument("--shards", type=int, default=SHARDS)
    args = parser.parse_args()

    corpus = "ag-news"
    if args.docs:  # a source volume from this machine, named after the folder
        folder = Path(args.docs).expanduser()
        docs = nc.Volume(f"docs-{folder.name}", source=folder)
        embed_shard.volumes["/docs"] = search.volumes["/docs"] = docs
        corpus = docs.name

    for line in embed_shard.map([corpus] * args.shards, range(args.shards), [args.shards] * args.shards):
        print(line)
    print("index files:", len(index.ls(corpus)))

    queries = args.query or ["central bank raises interest rates", "a new smartphone with a better camera", "world cup final"]
    for query, hits in zip(queries, search.remote(corpus, queries, args.shards)):
        print(f"\n> {query}")
        for score, text in hits:
            print(f"  {score:.3f}  {text}")

    info = index.info()
    print(f"\nThe index is {info.bytes / 1e6:.0f} MB in your home ({info.url}).")
    print(f"Copy it here with: ncpt volumes download {index.name} ./index {corpus}")


if __name__ == "__main__":
    main()
