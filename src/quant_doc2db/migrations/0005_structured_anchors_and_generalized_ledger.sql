SET LOCAL search_path TO quant_doc2db, public;

-- 0005: Append-only generalized tables for structured XBRL/statement anchors, dimensional
-- segment/footnote observations, grounded prose semantic findings, and dual-contract PIT
-- queries. Leaves legacy statement_bundle & fact_observation untouched so 0001-0004 hashes
-- and cn_bs.v1 fixtures remain 100% byte-reproducible.

CREATE TABLE structured_anchor_set (
    anchor_set_id uuid PRIMARY KEY,
    document_id uuid NOT NULL REFERENCES source_document(document_id),
    issuer_id text NOT NULL,
    source_kind text NOT NULL CHECK (source_kind IN ('sec_ixbrl', 'cn_xbrl', 'verified_statement')),
    currency text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    anchor_set_sha256 text NOT NULL CHECK (anchor_set_sha256 ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (document_id, issuer_id) REFERENCES source_document(document_id, issuer_id),
    UNIQUE (document_id, anchor_set_sha256)
);

CREATE TRIGGER immutable_guard BEFORE UPDATE OR DELETE ON structured_anchor_set
    FOR EACH ROW EXECUTE FUNCTION deny_mutation();

CREATE TABLE generalized_bundle (
    bundle_id uuid PRIMARY KEY,
    run_id uuid NOT NULL,
    document_id uuid NOT NULL,
    issuer_id text NOT NULL,
    domain_type text NOT NULL CHECK (domain_type IN (
        'segment_disclosure',
        'footnote_schedule',
        'mda_attribution',
        'accounting_policy_change',
        'financial_statement'
    )),
    scope text NOT NULL CHECK (scope IN ('consolidated', 'parent')),
    period_kind text NOT NULL CHECK (period_kind IN ('instant', 'duration')),
    period_start date,
    period_end date NOT NULL,
    currency text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    raw_unit text,
    candidate_revision integer NOT NULL CHECK (candidate_revision > 0),
    parent_bundle_id uuid REFERENCES generalized_bundle(bundle_id),
    raw_bundle_sha256 text NOT NULL CHECK (raw_bundle_sha256 ~ '^[0-9a-f]{64}$'),
    bundle_hash text CHECK (bundle_hash ~ '^[0-9a-f]{64}$'),
    sealed_at timestamptz,
    mutation_generation bigint NOT NULL DEFAULT 0,
    CHECK (
        (period_kind = 'instant' AND period_start IS NULL)
        OR (period_kind = 'duration' AND period_start IS NOT NULL AND period_start <= period_end)
    ),
    CHECK ((bundle_hash IS NULL) = (sealed_at IS NULL)),
    FOREIGN KEY (run_id, document_id) REFERENCES processing_run(run_id, document_id),
    FOREIGN KEY (document_id, issuer_id) REFERENCES source_document(document_id, issuer_id),
    UNIQUE (run_id, domain_type, period_end, scope, currency, candidate_revision),
    UNIQUE (bundle_id, document_id),
    UNIQUE (bundle_id, bundle_hash)
);

CREATE TABLE dimensional_observation (
    bundle_id uuid NOT NULL,
    document_id uuid NOT NULL,
    item_id text NOT NULL CHECK (item_id ~ '^[a-z][a-z0-9_]{0,63}$'),
    metric_id text NOT NULL CHECK (metric_id ~ '^[a-z][a-z0-9_]{0,63}$'),
    semantic_role text NOT NULL CHECK (semantic_role IN (
        'operating_segment',
        'inter_segment_elimination',
        'corporate_unallocated',
        'consolidated_total',
        'line_item'
    )),
    member_key text NOT NULL CHECK (member_key ~ '^[a-z][a-z0-9_]{0,63}$'),
    member_label text NOT NULL,
    value_status text NOT NULL CHECK (value_status IN (
        'observed', 'not_reported', 'not_applicable', 'unreadable', 'conflicting'
    )),
    raw_numeric_text text,
    sign_convention text NOT NULL CHECK (sign_convention IN (
        'as_printed',
        'elimination_deduction_positive_printed',
        'parentheses_negative',
        'ambiguous'
    )),
    sign_multiplier smallint CHECK (sign_multiplier IN (-1, 1)),
    normalized_value numeric(68, 20),
    unit_scale numeric(20, 0) CHECK (unit_scale > 0),
    display_decimals smallint CHECK (display_decimals BETWEEN 0 AND 12),
    reported_quantum numeric(68, 20) CHECK (reported_quantum > 0),
    rounding_error_bound numeric(68, 20) CHECK (rounding_error_bound >= 0),
    evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object'),
    missing_reason text,
    PRIMARY KEY (bundle_id, item_id),
    FOREIGN KEY (bundle_id, document_id) REFERENCES generalized_bundle(bundle_id, document_id),
    CHECK (normalized_value IS NULL OR normalized_value <> 'NaN'::numeric),
    CHECK (
        (
            value_status = 'observed'
            AND normalized_value IS NOT NULL
            AND raw_numeric_text IS NOT NULL
            AND sign_multiplier IS NOT NULL
            AND unit_scale IS NOT NULL
            AND display_decimals IS NOT NULL
            AND reported_quantum IS NOT NULL
            AND rounding_error_bound IS NOT NULL
            AND missing_reason IS NULL
        )
        OR (
            value_status <> 'observed'
            AND normalized_value IS NULL
            AND missing_reason IS NOT NULL
        )
    )
);

CREATE TABLE semantic_finding (
    bundle_id uuid NOT NULL,
    document_id uuid NOT NULL,
    finding_id text NOT NULL CHECK (finding_id ~ '^[a-z][a-z0-9_]{0,63}$'),
    category text NOT NULL CHECK (category IN (
        'restatement_reason',
        'policy_change',
        'mda_driver',
        'segment_basis_note',
        'contingency',
        'related_party'
    )),
    subject text NOT NULL,
    direction text NOT NULL CHECK (direction IN (
        'positive',
        'negative',
        'neutral',
        'restatement_up',
        'restatement_down',
        'scope_change'
    )),
    claim_text text NOT NULL,
    referenced_metrics text[] NOT NULL DEFAULT '{}',
    grounded_spans jsonb NOT NULL CHECK (
        jsonb_typeof(grounded_spans) = 'array' AND jsonb_array_length(grounded_spans) >= 1
    ),
    PRIMARY KEY (bundle_id, finding_id),
    FOREIGN KEY (bundle_id, document_id) REFERENCES generalized_bundle(bundle_id, document_id)
);

CREATE FUNCTION guard_generalized_child() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
DECLARE b generalized_bundle; target uuid;
BEGIN
    target := CASE WHEN TG_OP = 'DELETE' THEN OLD.bundle_id ELSE NEW.bundle_id END;
    SELECT * INTO STRICT b FROM generalized_bundle WHERE bundle_id = target FOR UPDATE;
    IF b.sealed_at IS NOT NULL THEN
        RAISE EXCEPTION 'generalized_bundle already sealed';
    END IF;
    UPDATE generalized_bundle SET mutation_generation = mutation_generation + 1
        WHERE bundle_id = target;
    IF TG_OP = 'DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF;
END $$;

CREATE TRIGGER dimensional_obs_guard BEFORE INSERT OR UPDATE OR DELETE ON dimensional_observation
    FOR EACH ROW EXECUTE FUNCTION guard_generalized_child();
CREATE TRIGGER semantic_finding_guard BEFORE INSERT OR UPDATE OR DELETE ON semantic_finding
    FOR EACH ROW EXECUTE FUNCTION guard_generalized_child();

CREATE FUNCTION guard_generalized_bundle() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
BEGIN
    IF TG_OP = 'DELETE' OR OLD.sealed_at IS NOT NULL THEN
        RAISE EXCEPTION 'sealed generalized_bundle is immutable';
    END IF;
    IF pg_trigger_depth() > 1
       AND NEW.mutation_generation = OLD.mutation_generation + 1
       AND (to_jsonb(NEW) - 'mutation_generation') = (to_jsonb(OLD) - 'mutation_generation') THEN
        RETURN NEW;
    END IF;
    IF NEW.sealed_at IS NULL
       OR (to_jsonb(NEW) - 'bundle_hash' - 'sealed_at')
          IS DISTINCT FROM (to_jsonb(OLD) - 'bundle_hash' - 'sealed_at') THEN
        RAISE EXCEPTION 'generalized_bundle immutable except seal';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER generalized_bundle_guard BEFORE UPDATE OR DELETE ON generalized_bundle
    FOR EACH ROW EXECUTE FUNCTION guard_generalized_bundle();

CREATE FUNCTION seal_generalized_bundle(p_bundle_id uuid) RETURNS text LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
DECLARE b generalized_bundle; obs_payload jsonb; sem_payload jsonb; ctx jsonb; h text;
BEGIN
    SELECT * INTO STRICT b FROM generalized_bundle WHERE bundle_id = p_bundle_id FOR UPDATE;
    IF b.sealed_at IS NOT NULL THEN RETURN b.bundle_hash; END IF;
    SELECT COALESCE(jsonb_agg(to_jsonb(o) ORDER BY o.item_id), '[]'::jsonb)
        INTO obs_payload FROM dimensional_observation o WHERE o.bundle_id = p_bundle_id;
    SELECT COALESCE(jsonb_agg(to_jsonb(s) ORDER BY s.finding_id), '[]'::jsonb)
        INTO sem_payload FROM semantic_finding s WHERE s.bundle_id = p_bundle_id;
    IF jsonb_array_length(obs_payload) = 0 AND jsonb_array_length(sem_payload) = 0 THEN
        RAISE EXCEPTION 'cannot seal empty generalized_bundle';
    END IF;
    ctx := to_jsonb(b) - 'bundle_hash' - 'sealed_at' - 'mutation_generation';
    h := encode(
        digest(
            jsonb_build_object(
                'context', ctx,
                'observations', obs_payload,
                'semantic_findings', sem_payload
            )::text,
            'sha256'
        ),
        'hex'
    );
    UPDATE generalized_bundle SET bundle_hash = h, sealed_at = clock_timestamp()
        WHERE bundle_id = p_bundle_id;
    RETURN h;
END $$;

CREATE TABLE generalized_receipt (
    receipt_id uuid PRIMARY KEY,
    bundle_id uuid NOT NULL,
    bundle_hash text NOT NULL,
    ruleset_hash text NOT NULL CHECK (ruleset_hash ~ '^[0-9a-f]{64}$'),
    overall_status text NOT NULL CHECK (overall_status IN ('PASS', 'NEEDS_REVIEW', 'QUARANTINED')),
    grounding_verified boolean NOT NULL,
    report jsonb NOT NULL CHECK (jsonb_typeof(report) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (bundle_id, bundle_hash) REFERENCES generalized_bundle(bundle_id, bundle_hash),
    UNIQUE (receipt_id, bundle_id),
    CHECK (overall_status <> 'PASS' OR grounding_verified)
);

CREATE TRIGGER immutable_guard BEFORE UPDATE OR DELETE ON generalized_receipt
    FOR EACH ROW EXECUTE FUNCTION deny_mutation();

CREATE TABLE generalized_release (
    release_id uuid PRIMARY KEY,
    bundle_id uuid NOT NULL UNIQUE REFERENCES generalized_bundle(bundle_id),
    receipt_id uuid NOT NULL,
    available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    release_seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    FOREIGN KEY (receipt_id, bundle_id) REFERENCES generalized_receipt(receipt_id, bundle_id)
);

CREATE FUNCTION guard_generalized_release() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db, public AS $$
DECLARE v generalized_receipt;
BEGIN
    SELECT * INTO STRICT v FROM generalized_receipt
        WHERE receipt_id = NEW.receipt_id AND bundle_id = NEW.bundle_id;
    IF v.overall_status <> 'PASS' OR NOT v.grounding_verified THEN
        RAISE EXCEPTION 'generalized_release requires PASS receipt with verified grounding';
    END IF;
    NEW.available_at := clock_timestamp();
    RETURN NEW;
END $$;

CREATE TRIGGER generalized_release_guard BEFORE INSERT ON generalized_release
    FOR EACH ROW EXECUTE FUNCTION guard_generalized_release();
CREATE TRIGGER immutable_guard BEFORE UPDATE OR DELETE ON generalized_release
    FOR EACH ROW EXECUTE FUNCTION deny_mutation();

REVOKE ALL ON TABLE
    structured_anchor_set,
    generalized_bundle,
    dimensional_observation,
    semantic_finding,
    generalized_receipt,
    generalized_release
FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA quant_doc2db FROM PUBLIC;
