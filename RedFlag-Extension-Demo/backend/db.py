# Flask to postgres connection
import os

import psycopg2


def get_connection():
    return psycopg2.connect(
        os.getenv(
            "DATABASE_URL",
            "postgresql://redflag:redflag@localhost:5432/redflag",
        )
    )


def init_db():
    """Create the analysis cache tables used by /analyze, if they do not exist.

    The docker init scripts only run on an empty volume, so the backend
    upgrades the schema itself at startup. Claims stores one row per LLM
    finding keyed by the analyzed text's hash; sources stores each source
    separately and links it to its claim. An empty claim marks text that was
    analyzed with nothing flagged.
    """
    conn = get_connection()
    try:
        with conn, conn.cursor() as cur:
            # Cache each flagged phrase against the analyzed text's hash.
            # A NULL correctness score represents a claim the model could not verify.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS claims (
                    id          SERIAL PRIMARY KEY,
                    claim       VARCHAR(1000) NOT NULL,
                    label       VARCHAR(120),
                    correctness DECIMAL(3,2),
                    reason      VARCHAR(600),
                    text_hash   CHAR(64)      NOT NULL,
                    flagtype    VARCHAR(20),
                    CONSTRAINT ck_claims_correctness
                        CHECK (correctness IS NULL OR correctness BETWEEN 0 AND 1)
                )
                """
            )
            
            # Check to make sure the correctness column exists (which was recently added)
            cur.execute(
                "ALTER TABLE claims ADD COLUMN IF NOT EXISTS correctness DECIMAL(3,2)"
            )

            # This index helps the cache query find claims with a matching text hash.
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_claims_text_hash "
                "ON claims (text_hash)"
            )

            # Keep each citation as its own row so one claim can have multiple sources.
            # The foreign key also removes a claim's citations if that claim is deleted.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS sources (
                    id          SERIAL PRIMARY KEY,
                    claim_id    INTEGER NOT NULL REFERENCES claims (id) ON DELETE CASCADE,
                    source_data JSONB NOT NULL,
                    -- Avoid duplicate citations for a claim if persistence is retried.
                    CONSTRAINT uq_sources_claim_data UNIQUE (claim_id, source_data)
                )
                """
            )

            # Speed up joins from a cached claim to its source rows.
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_sources_claim_id ON sources (claim_id)"
            )
    finally:
        conn.close()
