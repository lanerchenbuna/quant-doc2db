SET LOCAL search_path TO quant_doc2db, public;

CREATE TABLE stored_object (
    sha256 text PRIMARY KEY CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    uri text NOT NULL CHECK (uri='sha256:'||sha256),
    byte_length bigint NOT NULL CHECK (byte_length>0),
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE intake_record (
    intake_id uuid PRIMARY KEY,
    source_version_id uuid NOT NULL,
    document_id uuid REFERENCES source_document,
    record_sha256 text NOT NULL REFERENCES stored_object,
    original_sha256 text NOT NULL REFERENCES stored_object,
    metadata_sha256 text NOT NULL REFERENCES stored_object,
    received_at timestamptz NOT NULL,
    route text NOT NULL CHECK (route IN ('READY','NEEDS_REVIEW','OUT_OF_SCOPE')),
    storage_reason text NOT NULL,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload)='object')
);
CREATE TABLE source_artifact (
    document_id uuid PRIMARY KEY REFERENCES source_document,
    source_key text NOT NULL,
    source_system text NOT NULL,
    source_ref text NOT NULL,
    source_metadata_sha256 text NOT NULL REFERENCES stored_object,
    business_metadata_sha256 text NOT NULL REFERENCES stored_object,
    original_sha256 text NOT NULL REFERENCES stored_object
);
CREATE TABLE run_lease (
    run_id uuid PRIMARY KEY REFERENCES processing_run,
    owner uuid NOT NULL,
    fencing_token bigint NOT NULL CHECK (fencing_token>=0),
    lease_until timestamptz NOT NULL
);
CREATE TABLE processing_artifact (
    artifact_id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES processing_run,
    stage text NOT NULL CHECK (stage IN ('parse','extract','normalize','validate','repair')),
    work_key text NOT NULL CHECK (length(work_key)>0),
    revision integer NOT NULL CHECK (revision>0),
    object_sha256 text NOT NULL REFERENCES stored_object,
    artifact_ref jsonb NOT NULL CHECK (jsonb_typeof(artifact_ref)='object'),
    parent_artifact_id uuid,
    lease_owner uuid NOT NULL,
    fencing_token bigint NOT NULL CHECK (fencing_token>0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (run_id,stage,work_key,revision),
    UNIQUE (artifact_id,run_id),
    UNIQUE (artifact_id,run_id,stage,work_key),
    FOREIGN KEY (parent_artifact_id,run_id) REFERENCES processing_artifact(artifact_id,run_id),
    CHECK (parent_artifact_id IS DISTINCT FROM artifact_id),
    CHECK (artifact_ref->>'sha256'=object_sha256)
);
CREATE TABLE stage_checkpoint (
    run_id uuid NOT NULL,
    stage text NOT NULL,
    work_key text NOT NULL,
    artifact_id uuid NOT NULL,
    lease_owner uuid NOT NULL,
    fencing_token bigint NOT NULL CHECK (fencing_token>0),
    completed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id,stage,work_key),
    FOREIGN KEY (artifact_id,run_id,stage,work_key)
        REFERENCES processing_artifact(artifact_id,run_id,stage,work_key)
);
CREATE TABLE bundle_input (
    bundle_id uuid PRIMARY KEY REFERENCES statement_bundle,
    input_sha256 text NOT NULL REFERENCES stored_object,
    candidate_sha256 text NOT NULL REFERENCES stored_object,
    normalization_sha256 text NOT NULL REFERENCES stored_object
);

CREATE FUNCTION claim_lease(p_run uuid,p_owner uuid,p_seconds integer)
RETURNS run_lease LANGUAGE plpgsql SET search_path TO quant_doc2db,public AS $$
DECLARE result run_lease;
BEGIN
    IF p_seconds NOT BETWEEN 1 AND 3600 THEN RAISE EXCEPTION 'invalid lease duration'; END IF;
    PERFORM 1 FROM processing_run WHERE run_id=p_run AND state='RUNNING' FOR SHARE;
    IF NOT FOUND THEN RAISE EXCEPTION 'lease requires running run'; END IF;
    INSERT INTO run_lease VALUES(p_run,p_owner,0,clock_timestamp()) ON CONFLICT DO NOTHING;
    SELECT * INTO STRICT result FROM run_lease WHERE run_id=p_run FOR UPDATE;
    IF result.lease_until>clock_timestamp() THEN
        IF result.owner=p_owner THEN RETURN result; END IF;
        RAISE EXCEPTION 'lease busy';
    END IF;
    UPDATE run_lease SET owner=p_owner,fencing_token=fencing_token+1,
        lease_until=clock_timestamp()+make_interval(secs=>p_seconds)
        WHERE run_id=p_run RETURNING * INTO result;
    RETURN result;
END $$;

CREATE FUNCTION assert_lease(p_run uuid,p_owner uuid,p_token bigint)
RETURNS void LANGUAGE plpgsql SET search_path TO quant_doc2db,public AS $$
DECLARE current_lease run_lease;
BEGIN
    PERFORM 1 FROM processing_run WHERE run_id=p_run AND state='RUNNING' FOR SHARE;
    IF NOT FOUND THEN RAISE EXCEPTION 'lease requires running run'; END IF;
    SELECT * INTO current_lease FROM run_lease WHERE run_id=p_run FOR UPDATE;
    IF NOT FOUND OR current_lease.owner<>p_owner OR current_lease.fencing_token<>p_token
        OR current_lease.lease_until<=clock_timestamp() THEN
        RAISE EXCEPTION 'stale or expired lease';
    END IF;
END $$;

CREATE FUNCTION renew_lease(p_run uuid,p_owner uuid,p_token bigint,p_seconds integer)
RETURNS run_lease LANGUAGE plpgsql SET search_path TO quant_doc2db,public AS $$
DECLARE result run_lease;
BEGIN
    IF p_seconds NOT BETWEEN 1 AND 3600 THEN RAISE EXCEPTION 'invalid lease duration'; END IF;
    PERFORM assert_lease(p_run,p_owner,p_token);
    UPDATE run_lease SET lease_until=clock_timestamp()+make_interval(secs=>p_seconds)
        WHERE run_id=p_run RETURNING * INTO result;
    RETURN result;
END $$;

CREATE FUNCTION guard_stage_write() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db,public AS $$
BEGIN
    PERFORM assert_lease(NEW.run_id,NEW.lease_owner,NEW.fencing_token);
    RETURN NEW;
END $$;
CREATE TRIGGER artifact_lease_guard BEFORE INSERT ON processing_artifact
    FOR EACH ROW EXECUTE FUNCTION guard_stage_write();
CREATE TRIGGER checkpoint_lease_guard BEFORE INSERT ON stage_checkpoint
    FOR EACH ROW EXECUTE FUNCTION guard_stage_write();

DO $$ DECLARE t text; BEGIN
    FOREACH t IN ARRAY ARRAY['stored_object','intake_record','source_artifact',
        'processing_artifact','stage_checkpoint','bundle_input','schema_migrations'] LOOP
        EXECUTE format('CREATE TRIGGER immutable_guard BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION deny_mutation()',t);
    END LOOP;
END $$;

-- Child writes must change the locked parent tuple, not only take a row lock.
-- An older REPEATABLE READ snapshot then fails with serialization_failure instead
-- of sealing an obsolete child set. This is a storage fix, not a new hash policy.
ALTER TABLE statement_bundle ADD COLUMN mutation_generation bigint NOT NULL DEFAULT 0;
CREATE OR REPLACE FUNCTION guard_bundle() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db,public AS $$
BEGIN
    IF TG_OP='DELETE' OR OLD.sealed_at IS NOT NULL THEN
        RAISE EXCEPTION 'bundle context is immutable; create a new candidate';
    END IF;
    IF pg_trigger_depth()>1 AND NEW.mutation_generation=OLD.mutation_generation+1
        AND (to_jsonb(NEW)-'mutation_generation')=(to_jsonb(OLD)-'mutation_generation') THEN
        RETURN NEW;
    END IF;
    IF (to_jsonb(NEW)-'bundle_hash'-'sealed_at') IS DISTINCT FROM
       (to_jsonb(OLD)-'bundle_hash'-'sealed_at') OR NEW.sealed_at IS NULL THEN
        RAISE EXCEPTION 'only sealing an unsealed bundle is allowed';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION guard_observation() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db,public AS $$
DECLARE target uuid;
BEGIN
    target:=CASE WHEN TG_OP='DELETE' THEN OLD.bundle_id ELSE NEW.bundle_id END;
    IF TG_OP='UPDATE' AND (NEW.bundle_id,NEW.field_id,NEW.document_id) IS DISTINCT FROM
        (OLD.bundle_id,OLD.field_id,OLD.document_id) THEN
        RAISE EXCEPTION 'observation identity is immutable';
    END IF;
    UPDATE statement_bundle SET mutation_generation=mutation_generation+1
        WHERE bundle_id=target AND sealed_at IS NULL;
    IF NOT FOUND THEN RAISE EXCEPTION 'bundle already sealed or missing'; END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF;
END $$;

CREATE OR REPLACE FUNCTION seal_bundle(p_bundle_id uuid) RETURNS text LANGUAGE plpgsql
SET search_path TO quant_doc2db,public AS $$
DECLARE b statement_bundle; payload jsonb; result_hash text; n integer;
BEGIN
    SELECT * INTO STRICT b FROM statement_bundle WHERE bundle_id=p_bundle_id FOR UPDATE;
    IF b.sealed_at IS NOT NULL THEN RETURN b.bundle_hash; END IF;
    SELECT count(*),jsonb_agg(to_jsonb(f) ORDER BY f.field_id) INTO n,payload
        FROM fact_observation f WHERE f.bundle_id=p_bundle_id;
    IF n<>9 THEN RAISE EXCEPTION 'bundle must contain 9 field states, got %',n; END IF;
    result_hash:=encode(digest(jsonb_build_object(
        'context',to_jsonb(b)-'bundle_hash'-'sealed_at'-'mutation_generation',
        'facts',payload)::text,'sha256'),'hex');
    UPDATE statement_bundle SET bundle_hash=result_hash,sealed_at=clock_timestamp()
        WHERE bundle_id=p_bundle_id;
    RETURN result_hash;
END $$;

REVOKE ALL ON SCHEMA quant_doc2db FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA quant_doc2db FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA quant_doc2db FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA quant_doc2db FROM PUBLIC;
