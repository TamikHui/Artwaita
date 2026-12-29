"""The vectors of all works in memory, and the ranking of works for a query.

A vector is stored as 4 bytes (a float32 scale) and `dim` int8 numbers: 260 bytes for 256 numbers, which is about
34 MB for 130,000 works, on disk and in memory. The vectors have length 1, so the dot product is the cosine
similarity; the int8 rounding changes it by less than a hundredth.

Needs numpy (imported here, so import this module only after `embedding.missing_dependencies()` is empty).
No GTK. The index is written on one thread (the main one) and may be read on another through a `Snapshot`,
which is a view of what was there at the time and is never changed afterwards: a row is only ever appended, and a
row that is replaced is written into a copy of the arrays (once, until the next snapshot is taken).
"""

from __future__ import annotations

import struct
from collections.abc import Sequence
from typing import NamedTuple

import numpy as np

SEMANTIC_TOP = 150  # how many works that the words of the query do not find are added from the meaning alone
HIT_LIMIT = 2000  # at most this many works that the words find are listed
KEYWORD_BONUS = 0.25  # added to the cosine of a work that has every word of the query: an exact word beats a hunch
# A work that the words do not find is listed only if its cosine is at least RELEVANCE_CUT of the way from the average
# of all works to the MIN_BY_MEANING-th best one. So at least that many are listed, one outstanding match does not push
# the others out, and nothing depends on the scale of the model. First estimates: not yet tuned on the real model.
RELEVANCE_CUT = 0.85
MIN_BY_MEANING = 10
CHUNK_ROWS = 16384  # rows turned into float32 at a time (16 MB), so that a search does not need 130 MB of scratch
_SCALE = struct.Struct("<f")


def pack(vectors) -> list[bytes]:
    """Turn an array of vectors of length 1, shape (n, dim), into the bytes that are stored."""
    out = []
    for v in np.asarray(vectors, dtype=np.float32):
        scale = max(float(np.abs(v).max()) / 127.0, 1e-12)
        out.append(_SCALE.pack(scale) + np.clip(np.rint(v / scale), -127, 127).astype(np.int8).tobytes())
    return out


class Snapshot(NamedTuple):
    ids: np.ndarray  # int64, (n,)
    scales: np.ndarray  # float32, (n,)
    codes: np.ndarray  # int8, (n, dim)

    @property
    def n(self) -> int:
        return len(self.ids)

    def cosines(self, query) -> np.ndarray:
        """The cosine similarity of the query (length 1, float32, shape (dim,)) with every work."""
        out = np.empty(self.n, dtype=np.float32)
        query = np.asarray(query, dtype=np.float32)
        for start in range(0, self.n, CHUNK_ROWS):
            out[start : start + CHUNK_ROWS] = self.codes[start : start + CHUNK_ROWS].astype(np.float32) @ query
        out *= self.scales
        return out


class VectorIndex:
    def __init__(self, dim: int):
        self.dim = dim
        self._n = 0
        self._ids = np.empty(1024, dtype=np.int64)
        self._scales = np.empty(1024, dtype=np.float32)
        self._codes = np.empty((1024, dim), dtype=np.int8)
        self._row: dict[int, int] = {}  # id of a work → its row
        self._shared = False  # a Snapshot looks at the arrays: rows below _n must not be written into

    def __len__(self) -> int:
        return self._n

    def __contains__(self, art_id: int) -> bool:
        return art_id in self._row

    def clear(self) -> None:
        self.__init__(self.dim)  # new arrays: a snapshot that is being read keeps the old ones

    def add(self, ids: Sequence[int], blobs: Sequence[bytes]) -> None:
        """Append vectors; one for a work that is already there replaces the old one.

        A block is written with a few array operations, not one vector at a time: the index of 130,000 works is
        loaded in blocks on the main thread, and each block must take a millisecond, not a hundred."""
        width = 4 + self.dim
        pairs = [(i, b) for i, b in zip(ids, blobs) if len(b) == width]  # another size (an older format): made again
        if not pairs:
            return
        before = self._n
        need = before + len(pairs)
        if need > len(self._ids):  # grow by doubling: an append costs the same however large the index is
            size = max(need, 2 * len(self._ids))
            self._ids = np.resize(self._ids, size)
            self._scales = np.resize(self._scales, size)
            codes = np.empty((size, self.dim), dtype=np.int8)
            codes[:before] = self._codes[:before]
            self._codes = codes
            self._shared = False  # all three are new arrays: no snapshot looks at them yet
        rows, replaced = [], False
        for art_id, _blob in pairs:
            row = self._row.get(art_id)
            if row is None:
                row = self._n
                self._n += 1
                self._row[art_id] = row
            elif row < before:
                replaced = True
            rows.append(row)
        if replaced and self._shared:  # a snapshot may be reading these rows on the worker: write into a copy
            self._scales = self._scales.copy()
            self._codes = self._codes.copy()
            self._shared = False
        raw = np.frombuffer(b"".join(b for _i, b in pairs), dtype=np.uint8).reshape(len(pairs), width)
        at = np.asarray(rows, dtype=np.intp)
        self._ids[at] = np.asarray([i for i, _b in pairs], dtype=np.int64)
        self._scales[at] = np.ascontiguousarray(raw[:, :4]).view("<f4").reshape(-1)
        self._codes[at] = raw[:, 4:].view(np.int8)

    def snapshot(self) -> Snapshot:
        n = self._n
        self._shared = True
        return Snapshot(self._ids[:n], self._scales[:n], self._codes[:n])


def rank(
    snapshot: Snapshot,
    query,
    hits: Sequence[int],
    allowed: Sequence[int] | None = None,
    *,
    top: int = SEMANTIC_TOP,
    hit_limit: int = HIT_LIMIT,
    bonus: float = KEYWORD_BONUS,
    cut: float | None = RELEVANCE_CUT,
) -> list[int]:
    """Ids of the works to list for a query, best first.

    `hits`: the works that have every word of the query (what the search by words finds). They are all listed (up
    to `hit_limit`), ordered by meaning, and the ones whose meaning fits the query best come first. After them, and
    mixed in by score, come up to `top` works that stand out by meaning (see `cut`) although they lack a word.
    `allowed`: the ids that the other filters (style, public domain) let through; None means all.
    A work that has no vector yet (the index is still being made) is listed after the others if the words find it."""
    ids = snapshot.ids
    score = snapshot.cosines(query) if snapshot.n else np.empty(0, dtype=np.float32)
    hit_ids = np.fromiter(hits, dtype=np.int64, count=len(hits))
    is_hit = np.isin(ids, hit_ids)
    permitted = np.ones(len(ids), dtype=bool)
    if allowed is not None:
        permitted = np.isin(ids, np.fromiter(allowed, dtype=np.int64, count=len(allowed)))
    relevant = np.ones(len(ids), dtype=bool)
    if cut is not None and permitted.sum() > MIN_BY_MEANING:
        cosines = score[permitted]
        mean = float(cosines.mean())
        reference = float(np.partition(cosines, -MIN_BY_MEANING)[-MIN_BY_MEANING])
        relevant = score >= np.float32(min(reference, mean + cut * (reference - mean)))
    score = score + np.where(is_hit, np.float32(bonus), np.float32(0.0))
    score[~permitted] = -np.inf
    order = np.argsort(-score, kind="stable")
    usable = np.isfinite(score[order])  # a work that the other filters keep out has the score -inf
    chosen_hits = [int(i) for i in order[is_hit[order] & usable][:hit_limit]]
    chosen_other = [int(i) for i in order[~is_hit[order] & relevant[order] & usable][:top]]
    ranked = sorted(chosen_hits + chosen_other, key=lambda i: -score[i])
    out = [int(ids[i]) for i in ranked]
    unindexed = np.setdiff1d(hit_ids, ids, assume_unique=False)  # words found them, no vector yet
    if len(unindexed):
        extra = [int(i) for i in unindexed.tolist()]
        if allowed is not None:
            keep = set(int(i) for i in allowed)
            extra = [i for i in extra if i in keep]
        out.extend(extra[: max(0, hit_limit - len(chosen_hits))])
    return out
