"""
KNN-10 similarity between posts and the liked posts.

A post's similarity is the mean of its 10 highest per-family cosines to the
liked posts, padded with zeros when fewer than 10 liked families exist:

1. cosine to every liked post (tag embeddings are L2-normalized sparse vectors);
2. keep the best liked post of each liked family; liked posts in the
   candidate's own family do not count, so a liked post and its siblings are
   not ranked first by their similarity to themselves;
3. average the 10 largest family scores.

Deduplicate by family before taking the top 10, never after.

A historical replay showed that, browsing the first 20 of every 100 families,
this finds about twice as many liked families as the cosine to the mean of
the liked embeddings that it replaces.

Liked embeddings are cached in process and reloaded when likes_version
changes (bumped by triggers, see worker/migrations/014_likes_version.sql).
On a Raspberry Pi 5 with a few thousand likes, scoring a 100-post page takes
~11 ms and a reload ~160 ms.
"""
import threading
from typing import List, Optional, Tuple

import numpy as np
from scipy import sparse

K = 10
DIM = 32001  # sparsevec(32000) is 1-indexed in its text form

Vector = List[Tuple[int, float]]


def parse_sparsevec(text: Optional[str]) -> Optional[Vector]:
    """Parse pgvector's '{i:v,...}/dim' text. NULL stays None; an empty
    vector (no embeddable tags) parses to []."""
    if text is None:
        return None
    body = text[1:text.index("}")]
    if not body:
        return []
    out = []
    for pair in body.split(","):
        i, v = pair.split(":")
        out.append((int(i), float(v)))
    return out


def _matrix(vectors: List[Vector]) -> sparse.csr_matrix:
    """Rows are the vectors, L2-normalized (stored embeddings already are;
    normalizing again makes the dot product an exact cosine)."""
    indices, data, indptr = [], [], [0]
    for vec in vectors:
        norm = sum(v * v for _, v in vec) ** 0.5
        for i, v in vec:
            indices.append(i)
            data.append(v / norm)
        indptr.append(len(indices))
    return sparse.csr_matrix(
        (np.array(data, dtype=np.float32), np.array(indices, dtype=np.int32),
         np.array(indptr, dtype=np.int64)),
        shape=(len(vectors), DIM),
    )


class LikedIndex:
    """Liked embeddings grouped by family, ready for one matrix product."""

    def __init__(self, liked: List[Tuple[int, Vector]]):
        # Only non-empty vectors can match anything.
        liked = sorted(((fam, vec) for fam, vec in liked if vec), key=lambda r: r[0])
        families = np.array([fam for fam, _ in liked], dtype=np.int64)
        # Columns are sorted by family: each family is one reduceat segment.
        if len(families):
            self.starts = np.flatnonzero(np.r_[True, families[1:] != families[:-1]])
        else:
            self.starts = np.zeros(0, dtype=np.int64)
        self.family_column = {int(f): j for j, f in enumerate(families[self.starts])}
        self.matrix = _matrix([vec for _, vec in liked]).T.tocsr()  # dims x liked

    @property
    def family_count(self) -> int:
        return len(self.starts)

    def score(self, candidates: List[Tuple[int, Optional[Vector]]]) -> List[Optional[float]]:
        """Similarity of each (family, vector) candidate. None when the
        candidate has no or an empty embedding, or nothing is liked."""
        out: List[Optional[float]] = [None] * len(candidates)
        rows = [r for r, (_, vec) in enumerate(candidates) if vec]
        if not rows or not self.family_count:
            return out
        cos = (_matrix([candidates[r][1] for r in rows]) @ self.matrix).toarray()
        best = np.maximum.reduceat(cos, self.starts, axis=1)  # candidates x families
        for i, r in enumerate(rows):
            own = self.family_column.get(candidates[r][0])
            if own is not None:
                best[i, own] = 0.0
        k = min(K, best.shape[1])
        top = np.partition(best, best.shape[1] - k, axis=1)[:, -k:]
        for i, s in zip(rows, top.sum(axis=1) / K):
            out[i] = float(s)
        return out


_lock = threading.Lock()
_cached: Optional[Tuple[int, LikedIndex]] = None


def _liked_index(cur) -> LikedIndex:
    """The cached index, reloaded when likes_version moved."""
    global _cached
    cur.execute("SELECT version FROM likes_version WHERE id = 1")
    version = cur.fetchone()["version"]
    cached = _cached
    if cached is not None and cached[0] == version:
        return cached[1]
    with _lock:
        if _cached is not None and _cached[0] == version:
            return _cached[1]
        # Read the version again inside the load: a bump between the two
        # reads then only costs one extra reload, never a stale cache.
        cur.execute("""
            SELECT (SELECT version FROM likes_version WHERE id = 1) AS version,
                   COALESCE(d.family_id, d.post_id) AS family,
                   d.tag_embedding::text AS embedding
            FROM post_likes l
            JOIN post_derived d ON d.post_id = l.post_id
            WHERE d.tag_embedding IS NOT NULL""")
        rows = cur.fetchall()
        index = LikedIndex([(r["family"], parse_sparsevec(r["embedding"])) for r in rows])
        loaded = rows[0]["version"] if rows else version
        _cached = (loaded, index)
        return index


def attach_similarity(cur, rows: List[dict]) -> List[dict]:
    """Replace each row's tag_embedding text with its similarity.
    Rows need post id, family_id and tag_embedding (see families.post_columns)."""
    if not rows:
        return rows
    index = _liked_index(cur)
    candidates = [
        (row["family_id"] if row.get("family_id") is not None else row["id"],
         parse_sparsevec(row.pop("tag_embedding")))
        for row in rows
    ]
    for row, score in zip(rows, index.score(candidates)):
        row["similarity"] = score
    return rows
