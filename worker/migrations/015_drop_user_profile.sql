-- Migration 015: drop user_profile (contract step of 014)
--
-- api and worker score with KNN-10 over the liked posts since 014 and no
-- longer read or write user_profile. Images older than 014 no longer run
-- against this schema.

DROP TABLE user_profile;
