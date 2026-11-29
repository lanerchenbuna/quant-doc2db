SET LOCAL search_path TO quant_doc2db, public;

-- 0006: Append-only generalized withdrawal, frozen snapshots, and dual-contract PIT parity
-- for `generalized_bundle` & `generalized_release` (leaving 0001-0005 byte-identical).

ALTER TABLE generalized_bundle
    ADD COLUMN bundle_payload jsonb CHECK (
        bundle_payload IS NULL OR jsonb_typeof(bundle_payload) = 'object'
    );

-- Preserve explicit `available_at` when supplied (e.g. audited backfill replay), else clock_timestamp()
CREATE OR REPLACE FUNCTION guard_generalized_release() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
DECLARE v generalized_receipt;
BEGIN
    SELECT * INTO STRICT v FROM generalized_receipt
        WHERE receipt_id = NEW.receipt_id AND bundle_id = NEW.bundle_id;
    IF v.overall_status <> 'PASS' OR NOT v.grounding_verified THEN
        RAISE EXCEPTION 'generalized_release requires PASS receipt with verified grounding';
    END IF;
    IF NEW.available_at IS NULL THEN
        NEW.available_at := clock_timestamp();
    END IF;
    RETURN NEW;
END $$;

ALTER TABLE generalized_release ALTER COLUMN available_at DROP DEFAULT;

CREATE TABLE generalized_release_state (
    release_id uuid PRIMARY KEY REFERENCES generalized_release(release_id),
    withdrawn boolean NOT NULL DEFAULT false
);

INSERT INTO generalized_release_state(release_id, withdrawn)
SELECT r.release_id, false FROM generalized_release r;

CREATE FUNCTION init_generalized_release_state() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
BEGIN
    INSERT INTO generalized_release_state(release_id, withdrawn) VALUES (NEW.release_id, false);
    RETURN NEW;
END $$;

CREATE TRIGGER generalized_release_state_init AFTER INSERT ON generalized_release
    FOR EACH ROW EXECUTE FUNCTION init_generalized_release_state();

CREATE TRIGGER generalized_release_state_no_delete BEFORE DELETE ON generalized_release_state
    FOR EACH ROW EXECUTE FUNCTION guard_release_state_delete();

CREATE TABLE generalized_release_withdrawal (
    release_id uuid PRIMARY KEY REFERENCES generalized_release(release_id),
    withdrawn_at timestamptz NOT NULL,
    reason text NOT NULL CHECK (length(btrim(reason)) > 0),
    actor_id text NOT NULL CHECK (length(btrim(actor_id)) > 0)
);

CREATE FUNCTION guard_generalized_withdrawal() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
BEGIN
    PERFORM 1 FROM generalized_release WHERE release_id = NEW.release_id FOR UPDATE;
    UPDATE generalized_release_state SET withdrawn = true WHERE release_id = NEW.release_id;
    IF NEW.withdrawn_at IS NULL THEN
        NEW.withdrawn_at := clock_timestamp();
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER generalized_withdrawal_guard BEFORE INSERT ON generalized_release_withdrawal
    FOR EACH ROW EXECUTE FUNCTION guard_generalized_withdrawal();
CREATE TRIGGER immutable_guard BEFORE UPDATE OR DELETE ON generalized_release_withdrawal
    FOR EACH ROW EXECUTE FUNCTION deny_mutation();

CREATE TABLE generalized_snapshot (
    snapshot_id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE CHECK (length(btrim(name)) > 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    frozen_at timestamptz,
    manifest_hash text CHECK (manifest_hash ~ '^[0-9a-f]{64}$'),
    mutation_generation bigint NOT NULL DEFAULT 0,
    CHECK ((frozen_at IS NULL) = (manifest_hash IS NULL))
);

CREATE TRIGGER generalized_snapshot_guard BEFORE UPDATE OR DELETE ON generalized_snapshot
    FOR EACH ROW EXECUTE FUNCTION guard_snapshot();

CREATE TABLE generalized_snapshot_member (
    snapshot_id uuid NOT NULL REFERENCES generalized_snapshot(snapshot_id),
    release_id uuid NOT NULL REFERENCES generalized_release(release_id),
    document_id uuid NOT NULL,
    issuer_id text NOT NULL,
    domain_type text NOT NULL,
    period_end date NOT NULL,
    scope text NOT NULL,
    currency text NOT NULL,
    PRIMARY KEY (snapshot_id, document_id, issuer_id, domain_type, period_end, scope, currency),
    UNIQUE (snapshot_id, release_id)
);

CREATE FUNCTION guard_generalized_snapshot_member() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
DECLARE b generalized_bundle; target uuid; active_ok boolean;
BEGIN
    target := CASE WHEN TG_OP = 'DELETE' THEN OLD.snapshot_id ELSE NEW.snapshot_id END;
    IF TG_OP = 'UPDATE' AND NEW.snapshot_id <> OLD.snapshot_id THEN
        RAISE EXCEPTION 'cannot move generalized snapshot members';
    END IF;
    UPDATE generalized_snapshot SET mutation_generation = mutation_generation + 1
        WHERE snapshot_id = target AND frozen_at IS NULL;
    IF NOT FOUND THEN
        IF EXISTS (
            SELECT 1 FROM generalized_snapshot WHERE snapshot_id = target AND frozen_at IS NOT NULL
        ) THEN
            RAISE EXCEPTION 'generalized snapshot frozen';
        END IF;
        RAISE EXCEPTION 'generalized snapshot missing';
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    SELECT gb.* INTO STRICT b FROM generalized_bundle gb
        JOIN generalized_release gr ON gr.bundle_id = gb.bundle_id
        WHERE gr.release_id = NEW.release_id;
    IF (
        NEW.document_id, NEW.issuer_id, NEW.domain_type, NEW.period_end, NEW.scope, NEW.currency
    ) IS DISTINCT FROM (
        b.document_id, b.issuer_id, b.domain_type, b.period_end, b.scope, b.currency
    ) THEN
        RAISE EXCEPTION 'generalized snapshot member key differs from referenced release';
    END IF;
    SELECT NOT rs.withdrawn INTO STRICT active_ok
        FROM generalized_release_state rs WHERE rs.release_id = NEW.release_id FOR SHARE;
    IF NOT active_ok OR EXISTS (
        SELECT 1 FROM generalized_release_withdrawal w WHERE w.release_id = NEW.release_id
    ) THEN
        RAISE EXCEPTION 'cannot add a withdrawn release to a generalized snapshot';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER generalized_snapshot_member_guard
    BEFORE INSERT OR UPDATE OR DELETE ON generalized_snapshot_member
    FOR EACH ROW EXECUTE FUNCTION guard_generalized_snapshot_member();

CREATE FUNCTION freeze_generalized_snapshot(p_snapshot_id uuid) RETURNS text LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
DECLARE s generalized_snapshot; payload jsonb; h text;
BEGIN
    SELECT * INTO STRICT s FROM generalized_snapshot WHERE snapshot_id = p_snapshot_id FOR UPDATE;
    IF s.frozen_at IS NOT NULL THEN RETURN s.manifest_hash; END IF;
    PERFORM rs.release_id
        FROM generalized_release_state rs
        JOIN generalized_snapshot_member m USING (release_id)
        WHERE m.snapshot_id = p_snapshot_id ORDER BY rs.release_id FOR SHARE OF rs;
    SELECT jsonb_agg(
        jsonb_build_object('bundle_hash', b.raw_bundle_sha256, 'release_id', m.release_id)
        ORDER BY m.release_id
    ) INTO payload
    FROM generalized_snapshot_member m
    JOIN generalized_release r USING (release_id)
    JOIN generalized_bundle b USING (bundle_id)
    WHERE m.snapshot_id = p_snapshot_id;
    IF payload IS NULL THEN
        RAISE EXCEPTION 'cannot freeze an empty generalized snapshot';
    END IF;
    IF EXISTS (
        SELECT 1 FROM generalized_snapshot_member m
        JOIN generalized_release_state rs USING (release_id)
        WHERE m.snapshot_id = p_snapshot_id AND rs.withdrawn
    ) THEN
        RAISE EXCEPTION 'generalized snapshot contains withdrawn releases';
    END IF;
    h := encode(digest(payload::text, 'sha256'), 'hex');
    UPDATE generalized_snapshot SET frozen_at = clock_timestamp(), manifest_hash = h
        WHERE snapshot_id = p_snapshot_id;
    RETURN h;
END $$;

REVOKE ALL ON TABLE
    generalized_release_state,
    generalized_release_withdrawal,
    generalized_snapshot,
    generalized_snapshot_member
FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA quant_doc2db FROM PUBLIC;
