SET LOCAL search_path TO quant_doc2db, public;

-- Keep pre-existing runs on their original contract; only new runs default to single worker.
ALTER TABLE processing_run ADD COLUMN execution_mode text NOT NULL DEFAULT 'leased'
    CHECK (execution_mode IN ('single_worker','leased'));
ALTER TABLE processing_run ALTER COLUMN execution_mode SET DEFAULT 'single_worker';
ALTER TABLE processing_artifact ALTER COLUMN lease_owner DROP NOT NULL;
ALTER TABLE processing_artifact ALTER COLUMN fencing_token DROP NOT NULL;
ALTER TABLE processing_artifact ADD CHECK ((lease_owner IS NULL)=(fencing_token IS NULL));
ALTER TABLE stage_checkpoint ALTER COLUMN lease_owner DROP NOT NULL;
ALTER TABLE stage_checkpoint ALTER COLUMN fencing_token DROP NOT NULL;
ALTER TABLE stage_checkpoint ADD CHECK ((lease_owner IS NULL)=(fencing_token IS NULL));

CREATE FUNCTION lock_writer(p_run uuid,p_owner uuid DEFAULT NULL,p_token bigint DEFAULT NULL)
RETURNS void LANGUAGE plpgsql SET search_path TO quant_doc2db,public AS $$
DECLARE r processing_run;
BEGIN
    SELECT * INTO STRICT r FROM processing_run WHERE run_id=p_run FOR UPDATE;
    IF r.state<>'RUNNING' THEN RAISE EXCEPTION 'writer requires running run'; END IF;
    IF r.execution_mode='single_worker' THEN
        IF p_owner IS NOT NULL OR p_token IS NOT NULL THEN
            RAISE EXCEPTION 'single worker does not accept a lease';
        END IF;
    ELSE
        IF p_owner IS NULL OR p_token IS NULL THEN
            RAISE EXCEPTION 'leased run requires owner and fencing token';
        END IF;
        PERFORM assert_lease(p_run,p_owner,p_token);
    END IF;
END $$;

CREATE OR REPLACE FUNCTION guard_stage_write() RETURNS trigger LANGUAGE plpgsql
SET search_path TO quant_doc2db,public AS $$
BEGIN
    PERFORM lock_writer(NEW.run_id,NEW.lease_owner,NEW.fencing_token);
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION claim_lease(p_run uuid,p_owner uuid,p_seconds integer)
RETURNS run_lease LANGUAGE plpgsql SET search_path TO quant_doc2db,public AS $$
DECLARE result run_lease;
BEGIN
    IF p_seconds NOT BETWEEN 1 AND 3600 THEN RAISE EXCEPTION 'invalid lease duration'; END IF;
    PERFORM 1 FROM processing_run WHERE run_id=p_run AND state='RUNNING'
        AND execution_mode='leased' FOR SHARE;
    IF NOT FOUND THEN RAISE EXCEPTION 'lease requires running leased-mode run'; END IF;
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

-- Templates are migration-owned versions, not arbitrary caller-provided field counts.
CREATE TABLE statement_template (
    template_version text PRIMARY KEY,
    statement_type text NOT NULL,
    period_kind text NOT NULL,
    field_ids text[] NOT NULL CHECK (cardinality(field_ids)>0 AND array_position(field_ids,NULL) IS NULL)
);
INSERT INTO statement_template VALUES ('cn_bs.v1','balance_sheet','instant',ARRAY[
    'total_assets','total_liabilities','total_equity','current_assets','non_current_assets',
    'current_liabilities','non_current_liabilities','equity_attr_parent','minority_interest']);
CREATE TRIGGER immutable_guard BEFORE UPDATE OR DELETE ON statement_template
    FOR EACH ROW EXECUTE FUNCTION deny_mutation();
ALTER TABLE statement_bundle ADD COLUMN template_version text NOT NULL DEFAULT 'cn_bs.v1'
    REFERENCES statement_template(template_version);
-- Old sealed hashes remain reproducible. New hashes bind the template version.
ALTER TABLE statement_bundle ADD COLUMN hash_format text NOT NULL DEFAULT 'pg_bundle.v1'
    CHECK (hash_format IN ('pg_bundle.v1','pg_bundle.v2'));
ALTER TABLE statement_bundle ALTER COLUMN hash_format SET DEFAULT 'pg_bundle.v2';

CREATE OR REPLACE FUNCTION seal_bundle(p_bundle_id uuid) RETURNS text LANGUAGE plpgsql
SET search_path TO quant_doc2db,public AS $$
DECLARE b statement_bundle; t statement_template; payload jsonb; context jsonb;
        actual text[]; expected text[]; result_hash text;
BEGIN
    SELECT * INTO STRICT b FROM statement_bundle WHERE bundle_id=p_bundle_id FOR UPDATE;
    IF b.sealed_at IS NOT NULL THEN RETURN b.bundle_hash; END IF;
    SELECT * INTO STRICT t FROM statement_template WHERE template_version=b.template_version;
    IF (b.statement_type,b.period_kind) IS DISTINCT FROM (t.statement_type,t.period_kind) THEN
        RAISE EXCEPTION 'statement context does not match template';
    END IF;
    SELECT array_agg(f.field_id ORDER BY f.field_id),jsonb_agg(to_jsonb(f) ORDER BY f.field_id)
        INTO actual,payload FROM fact_observation f WHERE f.bundle_id=p_bundle_id;
    SELECT array_agg(field_id ORDER BY field_id) INTO expected FROM unnest(t.field_ids) field_id;
    IF actual IS DISTINCT FROM expected THEN
        RAISE EXCEPTION 'field set does not match template %',b.template_version;
    END IF;
    context:=to_jsonb(b)-'bundle_hash'-'sealed_at'-'mutation_generation'-'hash_format';
    IF b.hash_format='pg_bundle.v1' THEN context:=context-'template_version'; END IF;
    result_hash:=encode(digest(jsonb_build_object('context',context,'facts',payload)::text,'sha256'),'hex');
    UPDATE statement_bundle SET bundle_hash=result_hash,sealed_at=clock_timestamp()
        WHERE bundle_id=p_bundle_id;
    RETURN result_hash;
END $$;

REVOKE ALL ON statement_template FROM PUBLIC;
REVOKE ALL ON FUNCTION lock_writer(uuid,uuid,bigint) FROM PUBLIC;
