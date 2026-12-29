#!/usr/bin/env python3
"""Try the real model: does it load, does it rank sensibly, in two languages, and how fast is it on this machine?

    tools/semantic_check.py                 use the model of the application (downloaded first if it is not there)
    tools/semantic_check.py --directory D   use the files in D
    tools/semantic_check.py --no-assert     only measure (for a model that is not the real one)

What it asks is small on purpose: six made-up descriptions of works, queries in English and in Russian, and the
expected best match for each. It is not a measure of quality, only a check that nothing is broken (a wrong prefix, a
wrong output, a tokenizer that does not match the graph all show up as a wrong order). The speed it prints is what the
indexing of the whole collection will cost: the time per work, and the time for 130,000 works at the duty cycle that
the application uses (semantic.DUTY).
"""

from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from artwaita import data, embedding, modelstore, semantic  # noqa: E402

DOCS = [
    ("Flowers", "Red and white flowers on a branch, a Japanese print.", "Color woodblock print"),
    ("Calm Bay", "A calm blue sea with a small boat.", "Oil on canvas"),
    ("Lady", "Portrait of a woman in a green dress.", "Oil on canvas"),
    ("Evening", "Sunset over green hills.", "Oil on canvas"),
    ("Storm", "A stormy sea with two ships in high waves.", "Oil on canvas"),
    ("Garden", "A winding garden path between trees.", "Oil on canvas"),
]
QUERIES = [  # (query, index of the work that must come first)
    ("red flowers", 0),
    ("красные цветы на ветке", 0),
    ("a boat on a calm sea", 1),
    ("спокойное море и лодка", 1),
    ("портрет женщины в зелёном платье", 2),
    ("sunset over hills", 3),
    ("a storm at sea", 4),
]


def work(i: int, title: str, alt: str, medium: str) -> data.Artwork:
    return data.Artwork(
        id=i, title=title, artist="", year="", medium=medium, style="", origin="", image_id="x", alt=alt, ratio=1.0
    )


def default_directory() -> str:
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "artwaita", "models", embedding.MODEL.id)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--directory", help="where the files of the model are")
    parser.add_argument("--no-assert", action="store_true", help="only measure, do not judge the order")
    parser.add_argument("--threads", type=int, default=semantic.EMBED_THREADS)
    args = parser.parse_args(argv)

    directory = args.directory or default_directory()
    if not args.directory:
        store = modelstore.ModelStore(directory)
        if not store.is_complete():
            print(f"downloading the model ({store.remaining_bytes() / 1e6:.0f} MB) to {directory}…", file=sys.stderr)
            store.download(lambda done, total: print(f"\r{done * 100 // total}%", end="", file=sys.stderr, flush=True))
            print(file=sys.stderr)

    started = time.perf_counter()
    embedder = embedding.OnnxEmbedder(directory, threads=args.threads)
    print(f"loaded in {time.perf_counter() - started:.1f} s")

    import numpy as np

    texts = [embedding.document_text(work(i, *d)) for i, d in enumerate(DOCS)]
    docs = embedder.embed_documents(texts)
    alone = embedder.embed_documents(texts[:1])[0]
    together = float(alone @ docs[0])
    print(f"a text alone and in a batch of {len(texts)}: cosine {together:.5f}")

    failures = 0
    if together < 0.999:
        print("  PADDING CHANGES THE VECTOR")
        failures += 1
    for query, expected in QUERIES:
        scores = docs @ embedder.embed_queries([query])[0]
        order = [int(i) for i in np.argsort(-scores)]
        ok = order[0] == expected
        print(f"{'ok ' if ok else 'BAD'} {query!r}: best {DOCS[order[0]][0]!r} ({scores[order[0]]:.2f}), "
              f"expected {DOCS[expected][0]!r} ({scores[expected]:.2f})")
        failures += not ok

    batch = [embedding.document_text(work(i, *DOCS[i % len(DOCS)])) for i in range(semantic.BATCH)]
    embedder.embed_documents(batch)  # the first run is slower: it is not what is measured
    started = time.perf_counter()
    rounds = 5
    for _ in range(rounds):
        embedder.embed_documents(batch)
    per_work = (time.perf_counter() - started) / (rounds * len(batch))
    total = per_work * 130_000 * (1 + semantic.DUTY)
    print(f"{per_work * 1000:.0f} ms per work with {args.threads} thread(s); "
          f"130,000 works would take about {total / 3600:.1f} h at the duty cycle of the application")
    started = time.perf_counter()
    embedder.embed_queries(["a calm sea at sunset"])
    print(f"a query: {(time.perf_counter() - started) * 1000:.0f} ms")

    if failures and not args.no_assert:
        print(f"{failures} check(s) failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
