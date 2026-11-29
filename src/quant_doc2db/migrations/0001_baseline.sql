-- Immutable v0.2 baseline; transaction managed by the migration runner.
-- quant-doc2db v0.2：PostgreSQL 16+ 最小持久化契约。
-- 在空的专用数据库执行；本脚本不删除已有数据，也不是历史 schema 的迁移脚本。
-- 应用需使用受限角色；禁止业务角色绕过触发器。首次安装 pgcrypto 由 DBA 完成。
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE SCHEMA IF NOT EXISTS quant_doc2db;
SET search_path TO quant_doc2db, public;

CREATE TABLE source_document (
    document_id uuid PRIMARY KEY,
    issuer_id text NOT NULL,
    source_ref text NOT NULL,
    source_revision integer NOT NULL CHECK (source_revision > 0),
    supersedes_document_id uuid REFERENCES source_document(document_id),
    bytes_sha256 text NOT NULL CHECK (bytes_sha256 ~ '^[0-9a-f]{64}$'),
    metadata_sha256 text NOT NULL CHECK (metadata_sha256 ~ '^[0-9a-f]{64}$'),
    object_uri text NOT NULL,
    published_raw text NOT NULL,
    published_precision text NOT NULL CHECK (published_precision IN ('timestamp','date')),
    public_available_at timestamptz NOT NULL,
    received_at timestamptz NOT NULL,
    -- 仅用于同一公开时刻的来源先后次序，须有官方版本关系或人工裁决证据。
    -- 无法确定先后则不发布；禁止用随机 UUID 或模型置信度裁决来源冲突。
    publication_order integer NOT NULL CHECK (publication_order > 0),
    publication_order_evidence text NOT NULL,
    UNIQUE (issuer_id, source_ref, source_revision),
    UNIQUE (issuer_id, public_available_at, publication_order),
    UNIQUE (issuer_id, source_ref, bytes_sha256, metadata_sha256),
    UNIQUE (document_id, issuer_id)
);

CREATE TABLE processing_run (
    run_id uuid PRIMARY KEY,
    document_id uuid NOT NULL REFERENCES source_document,
    processing_fingerprint text NOT NULL UNIQUE CHECK (processing_fingerprint ~ '^[0-9a-f]{64}$'),
    -- 精确记录 parser/model/prompt/schema/normalizer/alias/rules/config 的版本及 hash。
    manifest jsonb NOT NULL CHECK (jsonb_typeof(manifest) = 'object'),
    state text NOT NULL CHECK (state IN ('RUNNING','SUCCEEDED','FAILED')),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    CHECK ((state='RUNNING' AND finished_at IS NULL) OR
           (state IN ('SUCCEEDED','FAILED') AND finished_at IS NOT NULL AND finished_at>=started_at)),
    UNIQUE (run_id, document_id)
);

-- 一个稳定处理指纹对应一个逻辑 run；失败重试对应新的 attempt，不创建重复逻辑 run。
CREATE TABLE processing_attempt (
    attempt_id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES processing_run,
    attempt_no integer NOT NULL CHECK (attempt_no>0),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz NOT NULL,
    outcome text NOT NULL CHECK (outcome IN ('SUCCEEDED','FAILED','CANCELLED')),
    error_code text,
    CHECK (finished_at>=started_at),
    UNIQUE (run_id,attempt_no)
);

CREATE TABLE statement_bundle (
    bundle_id uuid PRIMARY KEY,
    run_id uuid NOT NULL,
    document_id uuid NOT NULL,
    issuer_id text NOT NULL,
    -- 一张报表的本期列与比较列是不同 bundle；不用报告标题日期替换列日期。
    as_of_date date NOT NULL,
    statement_type text NOT NULL DEFAULT 'balance_sheet' CHECK (statement_type='balance_sheet'),
    scope text NOT NULL DEFAULT 'consolidated' CHECK (scope='consolidated'),
    currency text NOT NULL DEFAULT 'CNY' CHECK (currency='CNY'),
    period_kind text NOT NULL DEFAULT 'instant' CHECK (period_kind='instant'),
    industry_profile text NOT NULL DEFAULT 'non_financial' CHECK (industry_profile='non_financial'),
    presentation text NOT NULL DEFAULT 'classified' CHECK (presentation='classified'),
    equity_breakdown text CHECK (equity_breakdown IN ('present','absent')),
    column_label text NOT NULL,
    table_locator jsonb NOT NULL,
    candidate_revision integer NOT NULL CHECK (candidate_revision>0),
    parent_bundle_id uuid REFERENCES statement_bundle,
    -- seal_bundle() 计算此 hash；seal 后修改必须创建 candidate_revision+1。
    bundle_hash text CHECK (bundle_hash ~ '^[0-9a-f]{64}$'),
    sealed_at timestamptz,
    CHECK ((bundle_hash IS NULL) = (sealed_at IS NULL)),
    FOREIGN KEY (run_id, document_id) REFERENCES processing_run(run_id, document_id),
    FOREIGN KEY (document_id, issuer_id) REFERENCES source_document(document_id, issuer_id),
    UNIQUE (run_id, as_of_date, scope, currency, candidate_revision),
    UNIQUE (bundle_id, document_id),
    UNIQUE (bundle_id, bundle_hash)
);

CREATE TABLE fact_observation (
    bundle_id uuid NOT NULL,
    document_id uuid NOT NULL,
    field_id text NOT NULL CHECK (field_id IN (
        'total_assets','total_liabilities','total_equity','current_liabilities',
        'non_current_liabilities','current_assets','non_current_assets',
        'equity_attr_parent','minority_interest')),
    value_status text NOT NULL CHECK (value_status IN
        ('observed','not_reported','not_applicable','unreadable','conflicting')),
    raw_numeric_text text,
    raw_unit text,
    display_decimals smallint CHECK (display_decimals BETWEEN 0 AND 12),
    rounding_mode text CHECK (rounding_mode IN ('nearest','truncated','unspecified','exact')),
    unit_scale numeric(20,0) CHECK (unit_scale IN (1,1000,10000,1000000,100000000)),
    -- 为最多38位原始数值、最高1e8缩放与最小半量子保留精度，禁止float中转。
    normalized_value numeric(68,20),
    reported_quantum numeric(68,20) CHECK (reported_quantum>0),
    rounding_error_bound numeric(68,20) CHECK (rounding_error_bound>=0),
    evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence)='object'),
    missing_reason text,
    PRIMARY KEY (bundle_id, field_id),
    FOREIGN KEY (bundle_id, document_id) REFERENCES statement_bundle(bundle_id, document_id),
    CHECK (normalized_value IS NULL OR normalized_value <> 'NaN'::numeric),
    CHECK (reported_quantum IS NULL OR reported_quantum <> 'NaN'::numeric),
    CHECK (rounding_error_bound IS NULL OR rounding_error_bound <> 'NaN'::numeric),
    CHECK ((value_status='observed' AND normalized_value IS NOT NULL AND
            raw_numeric_text IS NOT NULL AND raw_unit IS NOT NULL AND unit_scale IS NOT NULL AND
            display_decimals IS NOT NULL AND rounding_mode IS NOT NULL AND
            reported_quantum IS NOT NULL AND rounding_error_bound IS NOT NULL AND
            evidence ?& ARRAY['value_cells','row_label_cells','column_header_cells','unit_cells','scope_cells'])
        OR (value_status<>'observed' AND normalized_value IS NULL AND missing_reason IS NOT NULL))
);

CREATE TABLE validation_receipt (
    receipt_id uuid PRIMARY KEY,
    bundle_id uuid NOT NULL,
    bundle_hash text NOT NULL,
    ruleset_hash text NOT NULL CHECK (ruleset_hash ~ '^[0-9a-f]{64}$'),
    validator_version text NOT NULL,
    overall_status text NOT NULL CHECK (overall_status IN ('PASS','NEEDS_REVIEW','QUARANTINED')),
    hard_fail_count integer NOT NULL CHECK (hard_fail_count>=0),
    unknown_count integer NOT NULL CHECK (unknown_count>=0),
    evidence_verified boolean NOT NULL,
    report jsonb NOT NULL CHECK (jsonb_typeof(report)='object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (bundle_id,bundle_hash) REFERENCES statement_bundle(bundle_id,bundle_hash),
    UNIQUE (bundle_id,bundle_hash,ruleset_hash,validator_version),
    UNIQUE (receipt_id,bundle_id),
    CHECK (overall_status<>'PASS' OR
           (hard_fail_count=0 AND unknown_count=0 AND evidence_verified))
);

CREATE TABLE statement_release (
    release_id uuid PRIMARY KEY,
    bundle_id uuid NOT NULL UNIQUE REFERENCES statement_bundle,
    receipt_id uuid NOT NULL,
    -- 触发器写入发布事务逻辑时间；数据物理可见性以事务提交为准。
    available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    release_seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    FOREIGN KEY (receipt_id,bundle_id) REFERENCES validation_receipt(receipt_id,bundle_id)
);

CREATE TABLE release_withdrawal (
    release_id uuid PRIMARY KEY REFERENCES statement_release,
    withdrawn_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    reason text NOT NULL,
    actor_id text NOT NULL
);

CREATE TABLE dataset_snapshot (
    snapshot_id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    frozen_at timestamptz,
    manifest_hash text CHECK (manifest_hash ~ '^[0-9a-f]{64}$'),
    CHECK ((frozen_at IS NULL) = (manifest_hash IS NULL))
);

CREATE TABLE snapshot_member (
    snapshot_id uuid NOT NULL REFERENCES dataset_snapshot,
    document_id uuid NOT NULL,
    issuer_id text NOT NULL,
    as_of_date date NOT NULL,
    scope text NOT NULL CHECK (scope='consolidated'),
    currency text NOT NULL CHECK (currency='CNY'),
    release_id uuid NOT NULL REFERENCES statement_release,
    PRIMARY KEY (snapshot_id,document_id,issuer_id,as_of_date,scope,currency),
    UNIQUE (snapshot_id,release_id)
);

CREATE FUNCTION deny_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only; create a new version/event', TG_TABLE_NAME;
END $$;

CREATE FUNCTION guard_observation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE b statement_bundle; target uuid;
BEGIN
    target := CASE WHEN TG_OP='DELETE' THEN OLD.bundle_id ELSE NEW.bundle_id END;
    IF TG_OP='UPDATE' AND (NEW.bundle_id,NEW.field_id,NEW.document_id) IS DISTINCT FROM
                         (OLD.bundle_id,OLD.field_id,OLD.document_id) THEN
        RAISE EXCEPTION 'observation identity is immutable';
    END IF;
    SELECT * INTO STRICT b FROM statement_bundle WHERE bundle_id=target FOR UPDATE;
    IF b.sealed_at IS NOT NULL THEN RAISE EXCEPTION 'bundle already sealed'; END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF;
END $$;
CREATE TRIGGER fact_guard BEFORE INSERT OR UPDATE OR DELETE ON fact_observation
FOR EACH ROW EXECUTE FUNCTION guard_observation();

CREATE FUNCTION guard_bundle() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' OR OLD.sealed_at IS NOT NULL THEN
        RAISE EXCEPTION 'bundle context is immutable; create a new candidate';
    END IF;
    IF (to_jsonb(NEW)-'bundle_hash'-'sealed_at') IS DISTINCT FROM
       (to_jsonb(OLD)-'bundle_hash'-'sealed_at') OR NEW.sealed_at IS NULL THEN
        RAISE EXCEPTION 'only sealing an unsealed bundle is allowed';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER bundle_guard BEFORE UPDATE OR DELETE ON statement_bundle
FOR EACH ROW EXECUTE FUNCTION guard_bundle();

CREATE FUNCTION seal_bundle(p_bundle_id uuid) RETURNS text LANGUAGE plpgsql AS $$
DECLARE b statement_bundle; payload jsonb; result_hash text; n integer;
BEGIN
    SELECT * INTO STRICT b FROM statement_bundle WHERE bundle_id=p_bundle_id FOR UPDATE;
    IF b.sealed_at IS NOT NULL THEN RETURN b.bundle_hash; END IF;
    SELECT count(*),jsonb_agg(to_jsonb(f) ORDER BY f.field_id) INTO n,payload
      FROM fact_observation f WHERE f.bundle_id=p_bundle_id;
    IF n<>9 THEN RAISE EXCEPTION 'bundle must contain 9 field states, got %',n; END IF;
    result_hash := encode(digest(jsonb_build_object(
        'context',to_jsonb(b)-'bundle_hash'-'sealed_at','facts',payload)::text,'sha256'),'hex');
    UPDATE statement_bundle SET bundle_hash=result_hash,sealed_at=clock_timestamp()
      WHERE bundle_id=p_bundle_id;
    RETURN result_hash;
END $$;

CREATE FUNCTION guard_release() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE v validation_receipt; b statement_bundle; d source_document; r processing_run;
BEGIN
    SELECT * INTO STRICT b FROM statement_bundle WHERE bundle_id=NEW.bundle_id FOR UPDATE;
    SELECT * INTO STRICT v FROM validation_receipt WHERE receipt_id=NEW.receipt_id;
    SELECT * INTO STRICT d FROM source_document WHERE document_id=b.document_id;
    SELECT * INTO STRICT r FROM processing_run WHERE run_id=b.run_id;
    IF v.bundle_id<>b.bundle_id OR v.bundle_hash<>b.bundle_hash OR
       v.overall_status<>'PASS' OR v.hard_fail_count<>0 OR v.unknown_count<>0 OR
       NOT v.evidence_verified OR b.sealed_at IS NULL OR r.state<>'SUCCEEDED' THEN
        RAISE EXCEPTION 'release requires a sealed bundle and matching PASS receipt from a succeeded run';
    END IF;
    IF (SELECT count(*) FROM fact_observation WHERE bundle_id=b.bundle_id AND
        field_id IN ('total_assets','total_liabilities','total_equity') AND value_status='observed')<>3 THEN
        RAISE EXCEPTION 'three required totals must be observed';
    END IF;
    NEW.available_at := clock_timestamp();
    IF d.public_available_at>NEW.available_at OR d.received_at>NEW.available_at OR
       r.finished_at>NEW.available_at OR v.created_at>NEW.available_at THEN
        RAISE EXCEPTION 'cannot publish before source, receipt or run is available';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER release_guard BEFORE INSERT ON statement_release
FOR EACH ROW EXECUTE FUNCTION guard_release();

CREATE FUNCTION guard_withdrawal() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM statement_release WHERE release_id=NEW.release_id FOR UPDATE;
    NEW.withdrawn_at := clock_timestamp();
    RETURN NEW;
END $$;
CREATE TRIGGER withdrawal_guard BEFORE INSERT ON release_withdrawal
FOR EACH ROW EXECUTE FUNCTION guard_withdrawal();

CREATE FUNCTION guard_snapshot_member() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE s dataset_snapshot; b statement_bundle; target uuid;
BEGIN
    target := CASE WHEN TG_OP='DELETE' THEN OLD.snapshot_id ELSE NEW.snapshot_id END;
    IF TG_OP='UPDATE' AND NEW.snapshot_id<>OLD.snapshot_id THEN
        RAISE EXCEPTION 'cannot move snapshot members';
    END IF;
    SELECT * INTO STRICT s FROM dataset_snapshot WHERE snapshot_id=target FOR UPDATE;
    IF s.frozen_at IS NOT NULL THEN RAISE EXCEPTION 'snapshot frozen'; END IF;
    IF TG_OP='DELETE' THEN RETURN OLD; END IF;
    SELECT sb.* INTO STRICT b FROM statement_bundle sb JOIN statement_release sr
      ON sr.bundle_id=sb.bundle_id WHERE sr.release_id=NEW.release_id;
    IF (NEW.document_id,NEW.issuer_id,NEW.as_of_date,NEW.scope,NEW.currency) IS DISTINCT FROM
       (b.document_id,b.issuer_id,b.as_of_date,b.scope,b.currency) THEN
        RAISE EXCEPTION 'snapshot member key differs from referenced release';
    END IF;
    IF EXISTS(SELECT 1 FROM release_withdrawal WHERE release_id=NEW.release_id) THEN
        RAISE EXCEPTION 'cannot add a withdrawn release to a new snapshot';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER snapshot_member_guard BEFORE INSERT OR UPDATE OR DELETE ON snapshot_member
FOR EACH ROW EXECUTE FUNCTION guard_snapshot_member();

CREATE FUNCTION guard_snapshot() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' OR OLD.frozen_at IS NOT NULL OR NEW.frozen_at IS NULL OR
       (to_jsonb(NEW)-'frozen_at'-'manifest_hash') IS DISTINCT FROM
       (to_jsonb(OLD)-'frozen_at'-'manifest_hash') THEN
        RAISE EXCEPTION 'snapshot immutable except first freeze';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER snapshot_guard BEFORE UPDATE OR DELETE ON dataset_snapshot
FOR EACH ROW EXECUTE FUNCTION guard_snapshot();

CREATE FUNCTION freeze_snapshot(p_snapshot_id uuid) RETURNS text LANGUAGE plpgsql AS $$
DECLARE s dataset_snapshot; payload jsonb; h text;
BEGIN
    SELECT * INTO STRICT s FROM dataset_snapshot WHERE snapshot_id=p_snapshot_id FOR UPDATE;
    IF s.frozen_at IS NOT NULL THEN RETURN s.manifest_hash; END IF;
    -- 与 withdrawal 串行；冻结后发生的撤回不会改变已经冻结的 manifest。
    PERFORM r.release_id FROM statement_release r JOIN snapshot_member m USING(release_id)
      WHERE m.snapshot_id=p_snapshot_id ORDER BY r.release_id FOR SHARE OF r;
    SELECT jsonb_agg(jsonb_build_object('release_id',m.release_id,'bundle_hash',b.bundle_hash)
                     ORDER BY m.release_id) INTO payload
      FROM snapshot_member m JOIN statement_release r USING(release_id)
      JOIN statement_bundle b USING(bundle_id) WHERE m.snapshot_id=p_snapshot_id;
    IF payload IS NULL THEN RAISE EXCEPTION 'cannot freeze an empty snapshot'; END IF;
    IF EXISTS(SELECT 1 FROM snapshot_member m JOIN release_withdrawal w USING(release_id)
              WHERE m.snapshot_id=p_snapshot_id) THEN
        RAISE EXCEPTION 'snapshot contains withdrawn releases; remove them before freeze';
    END IF;
    h:=encode(digest(payload::text,'sha256'),'hex');
    UPDATE dataset_snapshot SET frozen_at=clock_timestamp(),manifest_hash=h
      WHERE snapshot_id=p_snapshot_id;
    RETURN h;
END $$;

-- 明确的不可变对象；作业状态允许更新，但不能改变指纹和来源（下面独立约束）。
DO $$ DECLARE t text; BEGIN
    FOREACH t IN ARRAY ARRAY['source_document','processing_attempt','validation_receipt','statement_release','release_withdrawal'] LOOP
        EXECUTE format('CREATE TRIGGER immutable_guard BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION deny_mutation()',t);
    END LOOP;
END $$;
CREATE FUNCTION guard_run() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' OR NOT (
       (OLD.state='RUNNING' AND NEW.state IN ('SUCCEEDED','FAILED')) OR
       (OLD.state='FAILED' AND NEW.state='RUNNING')) OR
       (to_jsonb(NEW)-'state'-'finished_at') IS DISTINCT FROM (to_jsonb(OLD)-'state'-'finished_at') THEN
        RAISE EXCEPTION 'allowed: RUNNING to terminal, FAILED to RUNNING; log each completed attempt';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER run_guard BEFORE UPDATE OR DELETE ON processing_run
FOR EACH ROW EXECUTE FUNCTION guard_run();

CREATE INDEX bundle_lookup ON statement_bundle(issuer_id,as_of_date,scope,currency);
CREATE INDEX source_time_lookup ON source_document(issuer_id,public_available_at,publication_order);
CREATE INDEX release_time_lookup ON statement_release(available_at);

-- 函数不依赖调用连接的 search_path；部署时将此 schema 的 CREATE 权限留给迁移角色。
ALTER FUNCTION deny_mutation() SET search_path TO quant_doc2db, public;
ALTER FUNCTION guard_observation() SET search_path TO quant_doc2db, public;
ALTER FUNCTION guard_bundle() SET search_path TO quant_doc2db, public;
ALTER FUNCTION seal_bundle(uuid) SET search_path TO quant_doc2db, public;
ALTER FUNCTION guard_release() SET search_path TO quant_doc2db, public;
ALTER FUNCTION guard_withdrawal() SET search_path TO quant_doc2db, public;
ALTER FUNCTION guard_snapshot_member() SET search_path TO quant_doc2db, public;
ALTER FUNCTION guard_snapshot() SET search_path TO quant_doc2db, public;
ALTER FUNCTION freeze_snapshot(uuid) SET search_path TO quant_doc2db, public;
ALTER FUNCTION guard_run() SET search_path TO quant_doc2db, public;

-- 应用职责（不伪装成 DDL 已完成）：
-- 1. 发布者在同一事务内复核实际规则报告与原文证据；普通入库角色不得伪造 PASS receipt。
-- 2. 证据 JSON 的 cell/bbox/schema 校验、规则 DSL、哈希规范、源冲突裁决由应用实现。
-- 3. source_document 精确时间须有公开来源证据；日期精度映射到次日 00:00 Asia/Shanghai。
-- 4. snapshot manifest 必须包含所需历史源版本，不能只选每个事实当前最新 release。
-- 5. 此处时间是发布事务逻辑时间，不声称等于 PostgreSQL 物理 commit timestamp。
-- quant-doc2db v0.2：两个查询函数均先选完整报表列 bundle，再展开科目。
-- 先执行 schema.sql。所有时间参数传带时区 timestamp，禁止用日期隐式代表开盘时点。
SET search_path TO quant_doc2db, public;

CREATE FUNCTION operational_asof(
    p_issuer_id text, p_as_of_date date, p_cutoff timestamptz
) RETURNS TABLE (
    issuer_id text, as_of_date date, scope text, currency text,
    field_id text, value_status text, normalized_value numeric,
    document_id uuid, bundle_id uuid, release_id uuid,
    public_available_at timestamptz, available_at timestamptz,
    evidence jsonb
) LANGUAGE sql STABLE AS $$
    WITH eligible AS (
        SELECT b.*,r.release_id,r.available_at,r.release_seq,
               d.public_available_at,d.publication_order,
               row_number() OVER (
                 PARTITION BY b.issuer_id,b.as_of_date,b.scope,b.currency
                 ORDER BY d.public_available_at DESC,d.publication_order DESC,
                          r.available_at DESC,r.release_seq DESC
               ) AS choice
        FROM statement_release r JOIN statement_bundle b USING(bundle_id)
        JOIN source_document d USING(document_id)
        WHERE b.issuer_id=p_issuer_id AND b.as_of_date=p_as_of_date
          AND d.public_available_at<=p_cutoff AND r.available_at<=p_cutoff
          AND NOT EXISTS (
              SELECT 1 FROM release_withdrawal w
              WHERE w.release_id=r.release_id AND w.withdrawn_at<=p_cutoff
          )
    )
    SELECT e.issuer_id,e.as_of_date,e.scope,e.currency,
           f.field_id,f.value_status,f.normalized_value,
           e.document_id,e.bundle_id,e.release_id,e.public_available_at,e.available_at,f.evidence
    FROM eligible e JOIN fact_observation f USING(bundle_id)
    WHERE e.choice=1 ORDER BY f.field_id
$$;

CREATE FUNCTION market_asof(
    p_snapshot_id uuid, p_issuer_id text, p_as_of_date date, p_cutoff timestamptz
) RETURNS TABLE (
    snapshot_id uuid, issuer_id text, as_of_date date, scope text, currency text,
    field_id text, value_status text, normalized_value numeric,
    document_id uuid, bundle_id uuid, release_id uuid,
    public_available_at timestamptz, available_at timestamptz,
    evidence jsonb
) LANGUAGE plpgsql STABLE AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM dataset_snapshot s
                   WHERE s.snapshot_id=p_snapshot_id AND s.frozen_at IS NOT NULL) THEN
        RAISE EXCEPTION 'market_asof requires an existing frozen snapshot';
    END IF;
    RETURN QUERY
    WITH eligible AS (
        SELECT b.*,r.release_id,r.available_at,r.release_seq,
               d.public_available_at,d.publication_order,
               row_number() OVER (
                 PARTITION BY b.issuer_id,b.as_of_date,b.scope,b.currency
                 ORDER BY d.public_available_at DESC,d.publication_order DESC,
                          r.available_at DESC,r.release_seq DESC
               ) AS choice
        FROM snapshot_member m JOIN statement_release r ON r.release_id=m.release_id
        JOIN statement_bundle b ON b.bundle_id=r.bundle_id
        JOIN source_document d ON d.document_id=b.document_id
        WHERE m.snapshot_id=p_snapshot_id AND b.issuer_id=p_issuer_id
          AND b.as_of_date=p_as_of_date AND d.public_available_at<=p_cutoff
        -- 故意不按 received_at/available_at 与历史 cutoff 比较：这是固定版本的市场公开信息重建。
        -- 冻结后的 manifest 不受未来 withdrawal 改写；修错需新 snapshot_id。
    )
    SELECT p_snapshot_id,e.issuer_id,e.as_of_date,e.scope,e.currency,
           f.field_id,f.value_status,f.normalized_value,
           e.document_id,e.bundle_id,e.release_id,e.public_available_at,e.available_at,f.evidence
    FROM eligible e JOIN fact_observation f ON f.bundle_id=e.bundle_id
    WHERE e.choice=1 ORDER BY f.field_id;
END $$;
ALTER FUNCTION operational_asof(text,date,timestamptz) SET search_path TO quant_doc2db, public;
ALTER FUNCTION market_asof(uuid,text,date,timestamptz) SET search_path TO quant_doc2db, public;

-- 例：查询截止 2025-04-15 09:30 +08 时，本系统已发布的 2024 年末资产负债表。
-- SELECT * FROM quant_doc2db.operational_asof('issuer:example','2024-12-31','2025-04-15 09:30:00+08');
-- 市场信息重建必须指定实存、冻结的 snapshot UUID，不能使用隐式 latest。
-- SELECT * FROM quant_doc2db.market_asof(:snapshot_id,'issuer:example','2024-12-31','2025-04-15 09:30:00+08');
-- 两种查询无合格版本时返回零行；不得回退到未来版，也不得把缺失填成 0。
