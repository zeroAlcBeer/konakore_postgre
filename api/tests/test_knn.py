"""
KNN-10 similarity (api/knn.py): the scoring definition, the likes_version
cache invalidation, and what /v1/posts returns.
"""
import json
import math
import random

import pytest

import knn
from knn import K, LikedIndex, parse_sparsevec


def vec(*pairs):
    return list(pairs)


def reference(candidate_family, candidate, liked):
    """The definition, written out naively."""
    if not candidate or not any(v for _, v in liked):
        return None

    def cos(a, b):
        da, db = dict(a), dict(b)
        dot = sum(x * db.get(i, 0.0) for i, x in da.items())
        return dot / math.sqrt(sum(x * x for x in da.values())) / math.sqrt(sum(x * x for x in db.values()))

    best = {}
    for family, v in liked:
        if v and family != candidate_family:
            best[family] = max(best.get(family, 0.0), cos(candidate, v))
    top = sorted(best.values(), reverse=True)[:K]
    return sum(top) / K


def test_dedupes_families_before_taking_the_top_10():
    # Eleven identical liked posts in one family count once.
    liked = [(1, vec((5, 1.0)))] * 11 + [(2, vec((5, 1.0), (6, 1.0)))]
    [score] = LikedIndex(liked).score([(99, vec((5, 1.0)))])
    assert score == pytest.approx((1.0 + math.sqrt(0.5)) / K)


def test_pads_missing_families_with_zero():
    [score] = LikedIndex([(1, vec((5, 1.0)))]).score([(99, vec((5, 1.0)))])
    assert score == pytest.approx(1.0 / K)


def test_ignores_liked_posts_in_the_candidates_own_family():
    liked = [(1, vec((5, 1.0))), (2, vec((5, 1.0), (6, 1.0)))]
    [own, other] = LikedIndex(liked).score([(1, vec((5, 1.0))), (3, vec((5, 1.0)))])
    assert own == pytest.approx(math.sqrt(0.5) / K)
    assert other == pytest.approx((1.0 + math.sqrt(0.5)) / K)


def test_no_signal_is_null():
    index = LikedIndex([(1, vec((5, 1.0)))])
    assert index.score([(2, None), (3, [])]) == [None, None]
    assert LikedIndex([]).score([(2, vec((5, 1.0)))]) == [None]
    assert LikedIndex([(1, [])]).score([(2, vec((5, 1.0)))]) == [None]


def test_matches_the_naive_definition():
    rng = random.Random(7)

    def random_vec():
        dims = rng.sample(range(1, 40), rng.randint(1, 6))
        return [(d, rng.uniform(0.1, 2.0)) for d in sorted(dims)]

    liked = [(rng.randint(1, 25), random_vec()) for _ in range(80)] + [(26, [])]
    candidates = [(rng.randint(1, 40), random_vec()) for _ in range(60)] + [(5, None), (6, [])]
    got = LikedIndex(liked).score(candidates)
    for (family, v), score in zip(candidates, got):
        expected = reference(family, v, liked)
        if expected is None:
            assert score is None
        else:
            assert score == pytest.approx(expected, abs=1e-6)


def test_parse_sparsevec():
    assert parse_sparsevec(None) is None
    assert parse_sparsevec("{}/32000") == []
    assert parse_sparsevec("{3:0.5,17:1e-05}/32000") == [(3, 0.5), (17, 1e-05)]


# ---------------------------------------------------------------- with the DB

def sparsevec(*dims):
    return "{" + ",".join(f"{d}:1" for d in dims) + "}/32000"


@pytest.fixture
def posts(db):
    """Posts 1-4 with embeddings; each is its own family."""
    embeddings = {1: sparsevec(1), 2: sparsevec(1, 2), 3: sparsevec(2), 4: sparsevec(3)}
    with db.cursor() as cur:
        for post_id, embedding in embeddings.items():
            cur.execute("INSERT INTO posts (id, raw_data) VALUES (%s, %s)",
                        (post_id, json.dumps({"id": post_id, "score": 0})))
            cur.execute("UPDATE post_derived SET is_processed = TRUE, tag_embedding = %s::sparsevec "
                        "WHERE post_id = %s", (embedding, post_id))
    return db


def version(db):
    with db.cursor() as cur:
        cur.execute("SELECT version FROM likes_version")
        return cur.fetchone()[0]


def test_likes_version_tracks_liked_embeddings(posts):
    run = posts.cursor().execute
    v0 = version(posts)
    run("INSERT INTO post_likes (post_id) VALUES (1)")
    v1 = version(posts)
    assert v1 > v0
    run("UPDATE post_derived SET tag_embedding = %s::sparsevec WHERE post_id = 2", (sparsevec(3),))
    assert version(posts) == v1, "an unliked post's embedding does not matter"
    run("UPDATE post_derived SET tag_embedding = tag_embedding WHERE post_id = 1")
    assert version(posts) == v1, "an unchanged embedding does not matter"
    run("UPDATE post_derived SET tag_embedding = NULL WHERE post_id = 1")
    v2 = version(posts)
    assert v2 > v1
    run("DELETE FROM post_likes WHERE post_id = 1")
    assert version(posts) > v2


@pytest.fixture
def client_no_sync(client, monkeypatch):
    import routers.posts
    monkeypatch.setattr(routers.posts, "trigger_file_sync", lambda *_: True)
    monkeypatch.setattr(knn, "_cached", None)
    return client


def similarities(client):
    response = client.get("/v1/posts")
    assert response.status_code == 200, response.text
    return {p["id"]: p["similarity"] for p in response.json()["posts"]}


def test_posts_carry_knn_similarity_and_follow_likes(posts, client_no_sync):
    client = client_no_sync
    assert set(similarities(client).values()) == {None}, "nothing liked yet"

    assert client.post("/v1/posts/1:like").status_code == 200
    s = similarities(client)
    assert s[1] == 0.0  # its only liked neighbor is itself
    assert s[2] == pytest.approx(math.sqrt(0.5) / K)
    assert s[3] == 0.0
    assert s[4] == 0.0

    assert client.post("/v1/posts/3:like").status_code == 200
    s = similarities(client)
    assert s[2] == pytest.approx(2 * math.sqrt(0.5) / K)

    assert client.get("/v1/posts/2").json()["post"]["similarity"] == pytest.approx(2 * math.sqrt(0.5) / K)

    assert client.post("/v1/posts/1:unlike").status_code == 200
    assert client.post("/v1/posts/3:unlike").status_code == 200
    assert set(similarities(client).values()) == {None}
