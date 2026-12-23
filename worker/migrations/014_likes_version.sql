-- Migration 014: KNN similarity replaces the mean-profile cosine (expand step)
--
-- The API now scores a page against every liked post (KNN-10, see
-- api/knn.py) and keeps the liked posts' embeddings in memory. It reloads
-- them when likes_version changes; the triggers below bump it whenever the
-- liked set or a liked post's embedding changes, so every writer (API likes,
-- worker embedding jobs, the posts tag-reset trigger) invalidates the cache.
--
-- user_profile is no longer written. It stays so an older api image keeps
-- working during the rollout; a later migration drops it.

CREATE TABLE likes_version (
    id      INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    version BIGINT  NOT NULL DEFAULT 0
);

INSERT INTO likes_version (id) VALUES (1);

CREATE FUNCTION bump_likes_version() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE likes_version SET version = version + 1 WHERE id = 1;
    RETURN NULL;
END $$;

-- Statement level: a bulk like or unlike bumps once.
CREATE TRIGGER post_likes_bump_likes_version
    AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON post_likes
    FOR EACH STATEMENT EXECUTE FUNCTION bump_likes_version();

CREATE FUNCTION bump_likes_version_if_liked() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM post_likes WHERE post_id = NEW.post_id) THEN
        UPDATE likes_version SET version = version + 1 WHERE id = 1;
    END IF;
    RETURN NULL;
END $$;

CREATE TRIGGER post_derived_bump_likes_version
    AFTER UPDATE OF tag_embedding ON post_derived
    FOR EACH ROW
    WHEN (OLD.tag_embedding IS DISTINCT FROM NEW.tag_embedding)
    EXECUTE FUNCTION bump_likes_version_if_liked();
