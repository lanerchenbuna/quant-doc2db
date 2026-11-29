SET LOCAL search_path TO quant_doc2db, public;

-- 1. Allow uncontested single announcements to keep publication_order NULL instead of
--    fabricating order=1, while still requiring distinct explicit orders for distinct
--    announcements at the exact same (issuer_id, public_available_at) and allowing
--    same-source revisions (source_revision > prior) to coexist.
DO $$
DECLARE cname text;
BEGIN
    SELECT k.conname INTO cname
    FROM pg_constraint k
    JOIN pg_class c ON c.oid = k.conrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'quant_doc2db'
      AND c.relname = 'source_document'
      AND k.contype = 'u'
      AND pg_get_constraintdef(k.oid) = 'UNIQUE (issuer_id, public_available_at, publication_order)';
    IF cname IS NULL THEN
        RAISE EXCEPTION 'expected baseline publication_order unique constraint not found';
    END IF;
    EXECUTE format('ALTER TABLE quant_doc2db.source_document DROP CONSTRAINT %I', cname);
END $$;

ALTER TABLE source_document ALTER COLUMN publication_order DROP NOT NULL;
ALTER TABLE source_document ALTER COLUMN publication_order_evidence DROP NOT NULL;
ALTER TABLE source_document ADD CONSTRAINT source_document_publication_order_pair_check
    CHECK ((publication_order IS NULL) = (publication_order_evidence IS NULL));
ALTER TABLE source_document ADD CONSTRAINT source_document_no_self_supersede
    CHECK (supersedes_document_id IS DISTINCT FROM document_id);

CREATE FUNCTION guard_source_document() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
DECLARE target_issuer text;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('quant_doc2db.source:' || NEW.issuer_id));
    IF NEW.supersedes_document_id IS NOT NULL THEN
        SELECT issuer_id INTO target_issuer
        FROM source_document WHERE document_id = NEW.supersedes_document_id;
        IF NOT FOUND OR target_issuer <> NEW.issuer_id THEN
            RAISE EXCEPTION 'supersedes_document_id must reference an existing source of the same issuer';
        END IF;
    END IF;
    IF EXISTS (
        SELECT 1 FROM source_document d
        WHERE d.issuer_id = NEW.issuer_id
          AND d.public_available_at = NEW.public_available_at
          AND d.source_ref <> NEW.source_ref
          AND (
              NEW.publication_order IS NULL
              OR d.publication_order IS NULL
              OR NEW.publication_order = d.publication_order
          )
    ) THEN
        RAISE EXCEPTION 'same-timestamp sources require distinct publication_order';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER source_order_guard BEFORE INSERT ON source_document
    FOR EACH ROW EXECUTE FUNCTION guard_source_document();

-- 2. Validity-bounded external issuer identifier mapping (never overlaps for same key).
CREATE TABLE issuer_identifier_map (
    mapping_id uuid PRIMARY KEY,
    issuer_id uuid NOT NULL,
    identifier_namespace text NOT NULL CHECK (length(btrim(identifier_namespace)) > 0),
    identifier_value text NOT NULL CHECK (length(btrim(identifier_value)) > 0),
    valid_from date NOT NULL,
    valid_to date,
    basis text NOT NULL CHECK (length(btrim(basis)) > 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (valid_to IS NULL OR valid_to >= valid_from),
    UNIQUE (identifier_namespace, identifier_value, valid_from)
);

CREATE FUNCTION guard_issuer_identifier_map() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(
        hashtext('quant_doc2db.issuer_map:' || NEW.identifier_namespace || ':' || NEW.identifier_value)
    );
    IF EXISTS (
        SELECT 1 FROM issuer_identifier_map m
        WHERE m.identifier_namespace = NEW.identifier_namespace
          AND m.identifier_value = NEW.identifier_value
          AND daterange(m.valid_from, m.valid_to, '[]') && daterange(NEW.valid_from, NEW.valid_to, '[]')
    ) THEN
        RAISE EXCEPTION 'overlapping issuer identifier validity window';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER issuer_map_overlap_guard BEFORE INSERT ON issuer_identifier_map
    FOR EACH ROW EXECUTE FUNCTION guard_issuer_identifier_map();
CREATE TRIGGER immutable_guard BEFORE UPDATE OR DELETE ON issuer_identifier_map
    FOR EACH ROW EXECUTE FUNCTION deny_mutation();

-- 3. Snapshot/withdrawal concurrency guards under both READ COMMITTED and REPEATABLE READ.
ALTER TABLE dataset_snapshot ADD COLUMN mutation_generation bigint NOT NULL DEFAULT 0;

CREATE TABLE release_state (
    release_id uuid PRIMARY KEY REFERENCES statement_release,
    withdrawn boolean NOT NULL DEFAULT false
);

INSERT INTO release_state(release_id, withdrawn)
SELECT r.release_id, EXISTS(SELECT 1 FROM release_withdrawal w WHERE w.release_id = r.release_id)
FROM statement_release r;

CREATE FUNCTION init_release_state() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
BEGIN
    INSERT INTO release_state(release_id, withdrawn) VALUES (NEW.release_id, false);
    RETURN NEW;
END $$;

CREATE TRIGGER release_state_init AFTER INSERT ON statement_release
    FOR EACH ROW EXECUTE FUNCTION init_release_state();

CREATE FUNCTION guard_release_state_delete() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
BEGIN
    RAISE EXCEPTION 'release_state cannot be deleted';
END $$;

CREATE TRIGGER release_state_no_delete BEFORE DELETE ON release_state
    FOR EACH ROW EXECUTE FUNCTION guard_release_state_delete();

CREATE OR REPLACE FUNCTION guard_withdrawal() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
BEGIN
    PERFORM 1 FROM statement_release WHERE release_id = NEW.release_id FOR UPDATE;
    UPDATE release_state SET withdrawn = true WHERE release_id = NEW.release_id;
    NEW.withdrawn_at := clock_timestamp();
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION guard_snapshot() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
BEGIN
    IF TG_OP = 'DELETE' OR OLD.frozen_at IS NOT NULL THEN
        RAISE EXCEPTION 'snapshot immutable except first freeze';
    END IF;
    IF pg_trigger_depth() > 1
       AND NEW.mutation_generation = OLD.mutation_generation + 1
       AND (to_jsonb(NEW) - 'mutation_generation') = (to_jsonb(OLD) - 'mutation_generation') THEN
        RETURN NEW;
    END IF;
    IF NEW.frozen_at IS NULL
       OR (to_jsonb(NEW) - 'frozen_at' - 'manifest_hash')
          IS DISTINCT FROM (to_jsonb(OLD) - 'frozen_at' - 'manifest_hash') THEN
        RAISE EXCEPTION 'snapshot immutable except first freeze';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION guard_snapshot_member() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
DECLARE b statement_bundle; target uuid; active_ok boolean;
BEGIN
    target := CASE WHEN TG_OP = 'DELETE' THEN OLD.snapshot_id ELSE NEW.snapshot_id END;
    IF TG_OP = 'UPDATE' AND NEW.snapshot_id <> OLD.snapshot_id THEN
        RAISE EXCEPTION 'cannot move snapshot members';
    END IF;
    UPDATE dataset_snapshot SET mutation_generation = mutation_generation + 1
        WHERE snapshot_id = target AND frozen_at IS NULL;
    IF NOT FOUND THEN
        IF EXISTS (SELECT 1 FROM dataset_snapshot WHERE snapshot_id = target AND frozen_at IS NOT NULL) THEN
            RAISE EXCEPTION 'snapshot frozen';
        END IF;
        RAISE EXCEPTION 'snapshot missing';
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    SELECT sb.* INTO STRICT b FROM statement_bundle sb JOIN statement_release sr
        ON sr.bundle_id = sb.bundle_id WHERE sr.release_id = NEW.release_id;
    IF (NEW.document_id, NEW.issuer_id, NEW.as_of_date, NEW.scope, NEW.currency) IS DISTINCT FROM
       (b.document_id, b.issuer_id, b.as_of_date, b.scope, b.currency) THEN
        RAISE EXCEPTION 'snapshot member key differs from referenced release';
    END IF;
    SELECT NOT rs.withdrawn INTO STRICT active_ok
        FROM release_state rs WHERE rs.release_id = NEW.release_id FOR SHARE;
    IF NOT active_ok OR EXISTS (SELECT 1 FROM release_withdrawal WHERE release_id = NEW.release_id) THEN
        RAISE EXCEPTION 'cannot add a withdrawn release to a new snapshot';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION freeze_snapshot(p_snapshot_id uuid) RETURNS text LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
DECLARE s dataset_snapshot; payload jsonb; h text;
BEGIN
    SELECT * INTO STRICT s FROM dataset_snapshot WHERE snapshot_id = p_snapshot_id FOR UPDATE;
    IF s.frozen_at IS NOT NULL THEN RETURN s.manifest_hash; END IF;
    PERFORM rs.release_id
        FROM release_state rs JOIN snapshot_member m USING (release_id)
        WHERE m.snapshot_id = p_snapshot_id ORDER BY rs.release_id FOR SHARE OF rs;
    SELECT jsonb_agg(jsonb_build_object('release_id', m.release_id, 'bundle_hash', b.bundle_hash)
                     ORDER BY m.release_id) INTO payload
        FROM snapshot_member m JOIN statement_release r USING (release_id)
        JOIN statement_bundle b USING (bundle_id) WHERE m.snapshot_id = p_snapshot_id;
    IF payload IS NULL THEN RAISE EXCEPTION 'cannot freeze an empty snapshot'; END IF;
    IF EXISTS (
        SELECT 1 FROM snapshot_member m JOIN release_state rs USING (release_id)
        WHERE m.snapshot_id = p_snapshot_id AND rs.withdrawn
    ) OR EXISTS (
        SELECT 1 FROM snapshot_member m JOIN release_withdrawal w USING (release_id)
        WHERE m.snapshot_id = p_snapshot_id
    ) THEN
        RAISE EXCEPTION 'snapshot contains withdrawn releases; remove them before freeze';
    END IF;
    h := encode(digest(payload::text, 'sha256'), 'hex');
    UPDATE dataset_snapshot SET frozen_at = clock_timestamp(), manifest_hash = h
        WHERE snapshot_id = p_snapshot_id;
    RETURN h;
END $$;

-- 4. Upgrade operational_asof & market_asof to honor same-source revisions and explicit
--    supersedes_document_id lineage among cutoff-eligible releases (preventing an older
--    mis-dated revision from shadowing its corrected successor) while strictly rejecting
--    unresolved same-timestamp ties across distinct sources.
CREATE OR REPLACE FUNCTION operational_asof(
    p_issuer_id text, p_as_of_date date, p_cutoff timestamptz
) RETURNS TABLE (
    issuer_id text, as_of_date date, scope text, currency text,
    field_id text, value_status text, normalized_value numeric,
    document_id uuid, bundle_id uuid, release_id uuid,
    public_available_at timestamptz, available_at timestamptz,
    evidence jsonb
) LANGUAGE plpgsql STABLE SET search_path TO quant_doc2db, public AS $$
#variable_conflict use_column
DECLARE conflict_exists boolean;
BEGIN
    WITH RECURSIVE base_eligible AS (
        SELECT b.issuer_id, b.as_of_date, b.scope, b.currency, b.document_id,
               d.source_ref, d.source_revision, d.supersedes_document_id,
               d.public_available_at, d.publication_order
        FROM statement_release r
        JOIN statement_bundle b ON b.bundle_id = r.bundle_id
        JOIN source_document d ON d.document_id = b.document_id
        WHERE b.issuer_id = p_issuer_id
          AND b.as_of_date = p_as_of_date
          AND d.public_available_at <= p_cutoff
          AND r.available_at <= p_cutoff
          AND NOT EXISTS (
              SELECT 1 FROM release_withdrawal w
              WHERE w.release_id = r.release_id AND w.withdrawn_at <= p_cutoff
          )
    ),
    superseded_chain(issuer_id, as_of_date, scope, currency, superseded_doc_id, depth) AS (
        SELECT e.issuer_id, e.as_of_date, e.scope, e.currency, e.supersedes_document_id, 1
        FROM base_eligible e WHERE e.supersedes_document_id IS NOT NULL
        UNION
        SELECT sc.issuer_id, sc.as_of_date, sc.scope, sc.currency, d.supersedes_document_id, sc.depth + 1
        FROM superseded_chain sc
        JOIN source_document d ON d.document_id = sc.superseded_doc_id AND d.issuer_id = sc.issuer_id
        WHERE d.supersedes_document_id IS NOT NULL AND sc.depth < 64
    ),
    unsuperseded AS (
        SELECT e.*
        FROM base_eligible e
        WHERE NOT EXISTS (
            SELECT 1 FROM base_eligible newer
            WHERE newer.issuer_id = e.issuer_id
              AND newer.as_of_date = e.as_of_date
              AND newer.scope = e.scope
              AND newer.currency = e.currency
              AND newer.source_ref = e.source_ref
              AND newer.source_revision > e.source_revision
        )
        AND NOT EXISTS (
            SELECT 1 FROM superseded_chain sc
            WHERE sc.issuer_id = e.issuer_id
              AND sc.as_of_date = e.as_of_date
              AND sc.scope = e.scope
              AND sc.currency = e.currency
              AND sc.superseded_doc_id = e.document_id
        )
    ),
    top_ts AS (
        SELECT u.scope, u.currency, max(u.public_available_at) AS max_pub
        FROM unsuperseded u GROUP BY u.scope, u.currency
    )
    SELECT EXISTS (
        SELECT 1
        FROM unsuperseded u1
        JOIN unsuperseded u2
          ON u1.scope = u2.scope
         AND u1.currency = u2.currency
         AND u1.public_available_at = u2.public_available_at
         AND u1.source_ref <> u2.source_ref
        JOIN top_ts t
          ON t.scope = u1.scope
         AND t.currency = u1.currency
         AND t.max_pub = u1.public_available_at
        WHERE u1.publication_order IS NULL
           OR u2.publication_order IS NULL
           OR u1.publication_order = u2.publication_order
    ) INTO conflict_exists;

    IF conflict_exists THEN
        RAISE EXCEPTION 'unresolved publication_order for same-timestamp sources';
    END IF;

    RETURN QUERY
    WITH RECURSIVE base_eligible AS (
        SELECT b.*, r.release_id, r.available_at, r.release_seq,
               d.source_ref, d.source_revision, d.supersedes_document_id,
               d.public_available_at, d.publication_order
        FROM statement_release r
        JOIN statement_bundle b ON b.bundle_id = r.bundle_id
        JOIN source_document d ON d.document_id = b.document_id
        WHERE b.issuer_id = p_issuer_id
          AND b.as_of_date = p_as_of_date
          AND d.public_available_at <= p_cutoff
          AND r.available_at <= p_cutoff
          AND NOT EXISTS (
              SELECT 1 FROM release_withdrawal w
              WHERE w.release_id = r.release_id AND w.withdrawn_at <= p_cutoff
          )
    ),
    superseded_chain(issuer_id, as_of_date, scope, currency, superseded_doc_id, depth) AS (
        SELECT e.issuer_id, e.as_of_date, e.scope, e.currency, e.supersedes_document_id, 1
        FROM base_eligible e WHERE e.supersedes_document_id IS NOT NULL
        UNION
        SELECT sc.issuer_id, sc.as_of_date, sc.scope, sc.currency, d.supersedes_document_id, sc.depth + 1
        FROM superseded_chain sc
        JOIN source_document d ON d.document_id = sc.superseded_doc_id AND d.issuer_id = sc.issuer_id
        WHERE d.supersedes_document_id IS NOT NULL AND sc.depth < 64
    ),
    unsuperseded AS (
        SELECT e.*
        FROM base_eligible e
        WHERE NOT EXISTS (
            SELECT 1 FROM base_eligible newer
            WHERE newer.issuer_id = e.issuer_id
              AND newer.as_of_date = e.as_of_date
              AND newer.scope = e.scope
              AND newer.currency = e.currency
              AND newer.source_ref = e.source_ref
              AND newer.source_revision > e.source_revision
        )
        AND NOT EXISTS (
            SELECT 1 FROM superseded_chain sc
            WHERE sc.issuer_id = e.issuer_id
              AND sc.as_of_date = e.as_of_date
              AND sc.scope = e.scope
              AND sc.currency = e.currency
              AND sc.superseded_doc_id = e.document_id
        )
    ),
    ranked AS (
        SELECT u.*,
               row_number() OVER (
                   PARTITION BY u.issuer_id, u.as_of_date, u.scope, u.currency
                   ORDER BY u.public_available_at DESC,
                            COALESCE(u.publication_order, 0) DESC,
                            u.source_revision DESC,
                            u.available_at DESC,
                            u.release_seq DESC
               ) AS choice
        FROM unsuperseded u
    )
    SELECT k.issuer_id, k.as_of_date, k.scope, k.currency,
           f.field_id, f.value_status, f.normalized_value,
           k.document_id, k.bundle_id, k.release_id,
           k.public_available_at, k.available_at, f.evidence
    FROM ranked k
    JOIN fact_observation f ON f.bundle_id = k.bundle_id
    WHERE k.choice = 1
    ORDER BY f.field_id;
END $$;

CREATE OR REPLACE FUNCTION market_asof(
    p_snapshot_id uuid, p_issuer_id text, p_as_of_date date, p_cutoff timestamptz
) RETURNS TABLE (
    snapshot_id uuid, issuer_id text, as_of_date date, scope text, currency text,
    field_id text, value_status text, normalized_value numeric,
    document_id uuid, bundle_id uuid, release_id uuid,
    public_available_at timestamptz, available_at timestamptz,
    evidence jsonb
) LANGUAGE plpgsql STABLE SET search_path TO quant_doc2db, public AS $$
#variable_conflict use_column
DECLARE conflict_exists boolean;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM dataset_snapshot s
        WHERE s.snapshot_id = p_snapshot_id AND s.frozen_at IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'market_asof requires an existing frozen snapshot';
    END IF;

    WITH RECURSIVE base_eligible AS (
        SELECT b.issuer_id, b.as_of_date, b.scope, b.currency, b.document_id,
               d.source_ref, d.source_revision, d.supersedes_document_id,
               d.public_available_at, d.publication_order
        FROM snapshot_member m
        JOIN statement_release r ON r.release_id = m.release_id
        JOIN statement_bundle b ON b.bundle_id = r.bundle_id
        JOIN source_document d ON d.document_id = b.document_id
        WHERE m.snapshot_id = p_snapshot_id
          AND b.issuer_id = p_issuer_id
          AND b.as_of_date = p_as_of_date
          AND d.public_available_at <= p_cutoff
    ),
    superseded_chain(issuer_id, as_of_date, scope, currency, superseded_doc_id, depth) AS (
        SELECT e.issuer_id, e.as_of_date, e.scope, e.currency, e.supersedes_document_id, 1
        FROM base_eligible e WHERE e.supersedes_document_id IS NOT NULL
        UNION
        SELECT sc.issuer_id, sc.as_of_date, sc.scope, sc.currency, d.supersedes_document_id, sc.depth + 1
        FROM superseded_chain sc
        JOIN source_document d ON d.document_id = sc.superseded_doc_id AND d.issuer_id = sc.issuer_id
        WHERE d.supersedes_document_id IS NOT NULL AND sc.depth < 64
    ),
    unsuperseded AS (
        SELECT e.*
        FROM base_eligible e
        WHERE NOT EXISTS (
            SELECT 1 FROM base_eligible newer
            WHERE newer.issuer_id = e.issuer_id
              AND newer.as_of_date = e.as_of_date
              AND newer.scope = e.scope
              AND newer.currency = e.currency
              AND newer.source_ref = e.source_ref
              AND newer.source_revision > e.source_revision
        )
        AND NOT EXISTS (
            SELECT 1 FROM superseded_chain sc
            WHERE sc.issuer_id = e.issuer_id
              AND sc.as_of_date = e.as_of_date
              AND sc.scope = e.scope
              AND sc.currency = e.currency
              AND sc.superseded_doc_id = e.document_id
        )
    ),
    top_ts AS (
        SELECT u.scope, u.currency, max(u.public_available_at) AS max_pub
        FROM unsuperseded u GROUP BY u.scope, u.currency
    )
    SELECT EXISTS (
        SELECT 1
        FROM unsuperseded u1
        JOIN unsuperseded u2
          ON u1.scope = u2.scope
         AND u1.currency = u2.currency
         AND u1.public_available_at = u2.public_available_at
         AND u1.source_ref <> u2.source_ref
        JOIN top_ts t
          ON t.scope = u1.scope
         AND t.currency = u1.currency
         AND t.max_pub = u1.public_available_at
        WHERE u1.publication_order IS NULL
           OR u2.publication_order IS NULL
           OR u1.publication_order = u2.publication_order
    ) INTO conflict_exists;

    IF conflict_exists THEN
        RAISE EXCEPTION 'unresolved publication_order for same-timestamp sources';
    END IF;

    RETURN QUERY
    WITH RECURSIVE base_eligible AS (
        SELECT b.*, r.release_id, r.available_at, r.release_seq,
               d.source_ref, d.source_revision, d.supersedes_document_id,
               d.public_available_at, d.publication_order
        FROM snapshot_member m
        JOIN statement_release r ON r.release_id = m.release_id
        JOIN statement_bundle b ON b.bundle_id = r.bundle_id
        JOIN source_document d ON d.document_id = b.document_id
        WHERE m.snapshot_id = p_snapshot_id
          AND b.issuer_id = p_issuer_id
          AND b.as_of_date = p_as_of_date
          AND d.public_available_at <= p_cutoff
    ),
    superseded_chain(issuer_id, as_of_date, scope, currency, superseded_doc_id, depth) AS (
        SELECT e.issuer_id, e.as_of_date, e.scope, e.currency, e.supersedes_document_id, 1
        FROM base_eligible e WHERE e.supersedes_document_id IS NOT NULL
        UNION
        SELECT sc.issuer_id, sc.as_of_date, sc.scope, sc.currency, d.supersedes_document_id, sc.depth + 1
        FROM superseded_chain sc
        JOIN source_document d ON d.document_id = sc.superseded_doc_id AND d.issuer_id = sc.issuer_id
        WHERE d.supersedes_document_id IS NOT NULL AND sc.depth < 64
    ),
    unsuperseded AS (
        SELECT e.*
        FROM base_eligible e
        WHERE NOT EXISTS (
            SELECT 1 FROM base_eligible newer
            WHERE newer.issuer_id = e.issuer_id
              AND newer.as_of_date = e.as_of_date
              AND newer.scope = e.scope
              AND newer.currency = e.currency
              AND newer.source_ref = e.source_ref
              AND newer.source_revision > e.source_revision
        )
        AND NOT EXISTS (
            SELECT 1 FROM superseded_chain sc
            WHERE sc.issuer_id = e.issuer_id
              AND sc.as_of_date = e.as_of_date
              AND sc.scope = e.scope
              AND sc.currency = e.currency
              AND sc.superseded_doc_id = e.document_id
        )
    ),
    ranked AS (
        SELECT u.*,
               row_number() OVER (
                   PARTITION BY u.issuer_id, u.as_of_date, u.scope, u.currency
                   ORDER BY u.public_available_at DESC,
                            COALESCE(u.publication_order, 0) DESC,
                            u.source_revision DESC,
                            u.available_at DESC,
                            u.release_seq DESC
               ) AS choice
        FROM unsuperseded u
    )
    SELECT p_snapshot_id, k.issuer_id, k.as_of_date, k.scope, k.currency,
           f.field_id, f.value_status, f.normalized_value,
           k.document_id, k.bundle_id, k.release_id,
           k.public_available_at, k.available_at, f.evidence
    FROM ranked k
    JOIN fact_observation f ON f.bundle_id = k.bundle_id
    WHERE k.choice = 1
    ORDER BY f.field_id;
END $$;

REVOKE ALL ON TABLE issuer_identifier_map, release_state FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA quant_doc2db FROM PUBLIC;
