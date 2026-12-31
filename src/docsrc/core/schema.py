"""Initial unified registry schema; no legacy database is opened."""
SCHEMA_VERSION = 44
SOURCE_RESEARCH_PRIORITY_COLUMN = "research_priority TEXT NOT NULL DEFAULT 'standard' CHECK (research_priority IN ('high','standard','experimental'))"
SCHEMA = """
CREATE TABLE IF NOT EXISTS installation (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    id TEXT NOT NULL UNIQUE,
    library TEXT NOT NULL,
    bound INTEGER NOT NULL DEFAULT 0 CHECK (bound IN (0,1))
);
CREATE TABLE IF NOT EXISTS collections (
    id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS collection_names (
    collection TEXT PRIMARY KEY REFERENCES collections(id),
    display_name TEXT NOT NULL CHECK (length(display_name) BETWEEN 1 AND 128),
    revision INTEGER NOT NULL CHECK (revision >= 1)
);
CREATE TABLE IF NOT EXISTS collection_storage (
    collection TEXT PRIMARY KEY REFERENCES collections(id),
    storage_key TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS collection_transfers (
    collection TEXT PRIMARY KEY REFERENCES collections(id),
    transfer_id TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK (state IN ('frozen','retired','incoming')),
    source_installation TEXT NOT NULL,
    target_installation TEXT,
    snapshot_digest TEXT NOT NULL,
    commitment TEXT NOT NULL,
    secret TEXT
);
CREATE TABLE IF NOT EXISTS collection_lineage (
    collection TEXT NOT NULL REFERENCES collections(id),
    transfer_id TEXT PRIMARY KEY,
    source_installation TEXT NOT NULL,
    target_installation TEXT NOT NULL,
    snapshot_digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    namespace TEXT NOT NULL,
    external_id TEXT NOT NULL,
    current_version_id TEXT,
    visibility TEXT NOT NULL DEFAULT 'active' CHECK (visibility IN ('active','withdrawn','deleting')),
    UNIQUE (collection, namespace, external_id),
    UNIQUE (collection, id),
    FOREIGN KEY (id, current_version_id) REFERENCES versions(document_id, id)
);
CREATE TABLE IF NOT EXISTS versions (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES documents(id),
    fingerprint TEXT NOT NULL,
    metadata TEXT NOT NULL,
    coverage TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    UNIQUE (document_id, fingerprint),
    UNIQUE (document_id, id)
);
CREATE INDEX IF NOT EXISTS versions_capture_url ON versions(json_extract(metadata,'$.source_url'))
    WHERE json_valid(metadata);
CREATE TABLE IF NOT EXISTS artifacts (
    version_id TEXT NOT NULL REFERENCES versions(id),
    role TEXT NOT NULL,
    name TEXT NOT NULL,
    media_type TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    PRIMARY KEY (version_id, role, name)
);
CREATE INDEX IF NOT EXISTS artifacts_by_path ON artifacts(path);
CREATE UNIQUE INDEX IF NOT EXISTS markdown_paths ON artifacts(path) WHERE role='markdown';
CREATE TABLE IF NOT EXISTS library_catalog (
    document_id TEXT PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    version_id TEXT NOT NULL REFERENCES versions(id),
    kind TEXT NOT NULL,
    date_key TEXT NOT NULL,
    date_start TEXT,
    date_end TEXT,
    year TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS library_authors (
    document_id TEXT NOT NULL REFERENCES library_catalog(document_id) ON DELETE CASCADE,
    author_key TEXT NOT NULL,
    display TEXT NOT NULL,
    PRIMARY KEY (document_id, author_key)
);
CREATE INDEX IF NOT EXISTS library_author_lookup ON library_authors(author_key,document_id);
CREATE TABLE IF NOT EXISTS library_tags (
    document_id TEXT NOT NULL REFERENCES library_catalog(document_id) ON DELETE CASCADE,
    tag TEXT NOT NULL,
    PRIMARY KEY (document_id,tag)
);
CREATE INDEX IF NOT EXISTS library_tag_lookup ON library_tags(tag,document_id);
CREATE VIRTUAL TABLE IF NOT EXISTS library_keywords USING fts5(
    title, authors, tags, body, tokenize='unicode61 remove_diacritics 0'
);
CREATE TRIGGER IF NOT EXISTS catalog_keywords_delete AFTER DELETE ON library_catalog
BEGIN
    DELETE FROM library_keywords WHERE rowid=OLD.rowid;
END;

-- Semantic organization is independent of accepted versions and delivery.
CREATE TABLE IF NOT EXISTS semantic_taxonomies (
    collection TEXT PRIMARY KEY REFERENCES collections(id),
    revision INTEGER NOT NULL CHECK (revision > 0)
);
CREATE TABLE IF NOT EXISTS semantic_topics (
    collection TEXT NOT NULL REFERENCES semantic_taxonomies(collection),
    id TEXT NOT NULL,
    path TEXT NOT NULL,
    label TEXT NOT NULL,
    description TEXT NOT NULL,
    aliases TEXT NOT NULL,
    PRIMARY KEY (collection,id),
    UNIQUE (collection,path)
);
CREATE TABLE IF NOT EXISTS semantic_jobs (
    collection TEXT NOT NULL REFERENCES semantic_taxonomies(collection),
    id TEXT NOT NULL,
    taxonomy_revision INTEGER NOT NULL CHECK (taxonomy_revision > 0),
    model TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'classify' CHECK (kind IN ('classify','consolidate','dossier')),
    state TEXT NOT NULL CHECK (state IN ('running','succeeded','failed','cancelled')),
    created_at TEXT NOT NULL,
    finished_at TEXT,
    input_tokens INTEGER CHECK (input_tokens >= 0),
    output_tokens INTEGER CHECK (output_tokens >= 0),
    cost REAL CHECK (cost >= 0),
    error_code TEXT CHECK (error_code IN ('provider_error','invalid_response','budget_exceeded',
        'interrupted','operator_cancelled','source_changed')),
    PRIMARY KEY (collection,id),
    CHECK ((state='running') = (finished_at IS NULL)),
    CHECK ((state IN ('failed','cancelled')) = (error_code IS NOT NULL))
);

-- Hosted scheduling is disabled until explicitly resumed by an owner.
CREATE TABLE IF NOT EXISTS semantic_schedules (
    collection TEXT PRIMARY KEY REFERENCES collections(id),
    revision INTEGER NOT NULL CHECK (revision > 0),
    enabled INTEGER NOT NULL CHECK (enabled IN (0,1)),
    model TEXT NOT NULL,
    selector TEXT NOT NULL,
    interval_seconds INTEGER NOT NULL CHECK (interval_seconds BETWEEN 10 AND 86400),
    max_input_tokens INTEGER NOT NULL CHECK (max_input_tokens BETWEEN 4000 AND 100000),
    max_output_tokens INTEGER NOT NULL CHECK (max_output_tokens BETWEEN 1024 AND 16384),
    max_documents INTEGER NOT NULL CHECK (max_documents BETWEEN 1 AND 128),
    max_batches_per_day INTEGER NOT NULL CHECK (max_batches_per_day BETWEEN 1 AND 100),
    usage_day TEXT,
    attempts_today INTEGER NOT NULL DEFAULT 0 CHECK (attempts_today >= 0),
    due_at TEXT,
    active_job_id TEXT,
    last_job_id TEXT,
    last_status TEXT NOT NULL CHECK (last_status IN ('configured','paused','ready','running',
        'idle','succeeded','budget_exhausted','manual_job','source_changed','interrupted',
        'provider_error','invalid_response','prepare_failed','publication_failed','blocked_sources','missing_credential')),
    FOREIGN KEY (collection,active_job_id) REFERENCES semantic_jobs(collection,id),
    FOREIGN KEY (collection,last_job_id) REFERENCES semantic_jobs(collection,id),
    CHECK ((enabled=1 AND due_at IS NOT NULL) OR (enabled=0 AND due_at IS NULL AND active_job_id IS NULL))
);
CREATE INDEX IF NOT EXISTS semantic_schedules_due ON semantic_schedules(enabled,due_at,collection);

CREATE TABLE IF NOT EXISTS semantic_taxonomy_proposals (
    collection TEXT NOT NULL,
    job_id TEXT NOT NULL,
    taxonomy_revision INTEGER NOT NULL CHECK (taxonomy_revision > 0),
    digest TEXT NOT NULL,
    merges TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending','applied','discarded')),
    applied_revision INTEGER,
    PRIMARY KEY (collection,job_id),
    FOREIGN KEY (collection,job_id) REFERENCES semantic_jobs(collection,id) ON DELETE CASCADE,
    CHECK ((state='applied')=(applied_revision IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS semantic_one_pending_proposal
    ON semantic_taxonomy_proposals(collection) WHERE state='pending';
CREATE UNIQUE INDEX IF NOT EXISTS semantic_one_running_job
    ON semantic_jobs(collection) WHERE state='running';
CREATE TABLE IF NOT EXISTS semantic_job_items (
    collection TEXT NOT NULL,
    job_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    PRIMARY KEY (collection,job_id,document_id),
    UNIQUE (collection,job_id,ordinal),
    FOREIGN KEY (collection,job_id) REFERENCES semantic_jobs(collection,id) ON DELETE CASCADE,
    FOREIGN KEY (collection,document_id) REFERENCES documents(collection,id) ON DELETE CASCADE,
    FOREIGN KEY (document_id,version_id) REFERENCES versions(document_id,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS semantic_jobs_by_document ON semantic_job_items(collection,document_id,job_id);


-- Dossier provenance uses the exact input versions in semantic_job_items.
-- Only the latest completed synthesis per topic/author scope is retained.
CREATE TABLE IF NOT EXISTS semantic_dossier_runs (
    collection TEXT NOT NULL,
    job_id TEXT NOT NULL,
    topic_id TEXT NOT NULL,
    author_key TEXT NOT NULL,
    topic_digest TEXT NOT NULL,
    member_digest TEXT NOT NULL,
    prompt_digest TEXT NOT NULL,
    max_input_tokens INTEGER NOT NULL CHECK (max_input_tokens BETWEEN 4000 AND 100000),
    max_output_tokens INTEGER NOT NULL CHECK (max_output_tokens BETWEEN 1024 AND 16384),
    document_count INTEGER NOT NULL CHECK (document_count BETWEEN 1 AND 1000),
    result TEXT,
    PRIMARY KEY (collection,job_id),
    FOREIGN KEY (collection,job_id) REFERENCES semantic_jobs(collection,id) ON DELETE CASCADE,
    FOREIGN KEY (collection,topic_id) REFERENCES semantic_topics(collection,id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS semantic_dossier_latest
    ON semantic_dossier_runs(collection,topic_id,author_key) WHERE result IS NOT NULL;

-- Completed ranges are local semantic derivatives, not delivery artifacts.
CREATE TABLE IF NOT EXISTS semantic_sections (
    collection TEXT NOT NULL,
    job_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('section','final')),
    body_sha256 TEXT NOT NULL,
    total_chars INTEGER NOT NULL CHECK (total_chars > 0),
    start_char INTEGER NOT NULL CHECK (start_char >= 0),
    end_char INTEGER NOT NULL CHECK (end_char <= total_chars AND end_char >= start_char),
    summary TEXT,
    PRIMARY KEY (collection,job_id),
    FOREIGN KEY (collection,job_id,document_id) REFERENCES semantic_job_items(collection,job_id,document_id) ON DELETE CASCADE,
    FOREIGN KEY (document_id,version_id) REFERENCES versions(document_id,id) ON DELETE CASCADE,
    CHECK ((mode='section' AND start_char<end_char) OR
           (mode='final' AND start_char=end_char AND end_char=total_chars))
);
CREATE INDEX IF NOT EXISTS semantic_sections_document
    ON semantic_sections(collection,document_id,version_id,start_char);
CREATE TABLE IF NOT EXISTS semantic_section_topics (
    collection TEXT NOT NULL,
    job_id TEXT NOT NULL,
    topic_id TEXT NOT NULL,
    PRIMARY KEY (collection,job_id,topic_id),
    FOREIGN KEY (collection,job_id) REFERENCES semantic_sections(collection,job_id) ON DELETE CASCADE,
    FOREIGN KEY (collection,topic_id) REFERENCES semantic_topics(collection,id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS semantic_classifications (
    collection TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    job_id TEXT NOT NULL,
    summary TEXT NOT NULL,
    PRIMARY KEY (collection,document_id),
    FOREIGN KEY (collection,document_id) REFERENCES documents(collection,id) ON DELETE CASCADE,
    FOREIGN KEY (document_id,version_id) REFERENCES versions(document_id,id) ON DELETE CASCADE,
    FOREIGN KEY (collection,job_id) REFERENCES semantic_jobs(collection,id)
);

-- Rebuildable full-text summary projection, never a source/delivery artifact.
CREATE VIRTUAL TABLE IF NOT EXISTS semantic_summary_keywords USING fts5(
    summary, collection UNINDEXED, document_id UNINDEXED, version_id UNINDEXED,
    tokenize='unicode61 remove_diacritics 0'
);
CREATE TRIGGER IF NOT EXISTS semantic_summary_insert AFTER INSERT ON semantic_classifications
BEGIN
    INSERT INTO semantic_summary_keywords(rowid,summary,collection,document_id,version_id)
    VALUES (NEW.rowid,NEW.summary,NEW.collection,NEW.document_id,NEW.version_id);
END;
CREATE TRIGGER IF NOT EXISTS semantic_summary_delete AFTER DELETE ON semantic_classifications
BEGIN
    DELETE FROM semantic_summary_keywords WHERE rowid=OLD.rowid;
END;
CREATE TRIGGER IF NOT EXISTS semantic_summary_update AFTER UPDATE ON semantic_classifications
BEGIN
    DELETE FROM semantic_summary_keywords WHERE rowid=OLD.rowid;
    INSERT INTO semantic_summary_keywords(rowid,summary,collection,document_id,version_id)
    VALUES (NEW.rowid,NEW.summary,NEW.collection,NEW.document_id,NEW.version_id);
END;

CREATE TABLE IF NOT EXISTS semantic_topic_assignments (
    collection TEXT NOT NULL,
    document_id TEXT NOT NULL,
    topic_id TEXT NOT NULL,
    PRIMARY KEY (collection,document_id,topic_id),
    FOREIGN KEY (collection,document_id) REFERENCES semantic_classifications(collection,document_id) ON DELETE CASCADE,
    FOREIGN KEY (collection,topic_id) REFERENCES semantic_topics(collection,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS semantic_topic_lookup ON semantic_topic_assignments(collection,topic_id,document_id);

-- Provisional definitions are reusable by inference, not by research or publication.
CREATE TABLE IF NOT EXISTS semantic_review_settings (
    collection TEXT PRIMARY KEY REFERENCES collections(id),
    mode TEXT NOT NULL CHECK (mode IN ('automatic','review-new','review-all'))
);
CREATE TABLE IF NOT EXISTS semantic_provisional_topics (
    collection TEXT NOT NULL,
    topic_id TEXT NOT NULL,
    PRIMARY KEY (collection,topic_id),
    FOREIGN KEY (collection,topic_id) REFERENCES semantic_topics(collection,id) ON DELETE CASCADE
);
-- Review-all also needs a queue entry for a document with zero proposed tags.
CREATE TABLE IF NOT EXISTS semantic_review_documents (
    collection TEXT NOT NULL,
    document_id TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('review-new','review-all')),
    PRIMARY KEY (collection,document_id),
    FOREIGN KEY (collection,document_id) REFERENCES documents(collection,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS semantic_pending_assignments (
    collection TEXT NOT NULL,
    document_id TEXT NOT NULL,
    topic_id TEXT NOT NULL,
    PRIMARY KEY (collection,document_id,topic_id),
    FOREIGN KEY (collection,document_id) REFERENCES semantic_review_documents(collection,document_id) ON DELETE CASCADE,
    FOREIGN KEY (collection,topic_id) REFERENCES semantic_topics(collection,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS semantic_pending_topic_lookup
    ON semantic_pending_assignments(collection,topic_id,document_id);

-- One compact, job-owned comparison per explicitly reindexed source.
-- Topic paths in the snapshots are historical display data, not memberships.
CREATE TABLE IF NOT EXISTS semantic_reindex_results (
    collection TEXT NOT NULL,
    job_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    before_model TEXT,
    before_summary TEXT,
    before_tags TEXT NOT NULL,
    proposed_summary TEXT,
    proposed_tags TEXT,
    approved_tags TEXT,
    state TEXT NOT NULL CHECK (state IN ('running','pending','approved','discarded')),
    PRIMARY KEY (collection,job_id,document_id),
    FOREIGN KEY (collection,job_id,document_id) REFERENCES semantic_job_items(collection,job_id,document_id) ON DELETE CASCADE,
    CHECK ((state='running')=(proposed_summary IS NULL)),
    CHECK ((proposed_summary IS NULL)=(proposed_tags IS NULL)),
    CHECK ((state='approved')=(approved_tags IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS semantic_one_pending_reindex
    ON semantic_reindex_results(collection,document_id) WHERE state='pending';
CREATE TRIGGER IF NOT EXISTS semantic_reindex_review_removed
AFTER DELETE ON semantic_review_documents
BEGIN
    UPDATE semantic_reindex_results SET state='discarded'
    WHERE collection=OLD.collection AND document_id=OLD.document_id AND state='pending';
END;
CREATE TRIGGER IF NOT EXISTS semantic_reindex_job_failed
AFTER UPDATE OF state ON semantic_jobs
WHEN NEW.state IN ('failed','cancelled')
BEGIN
    DELETE FROM semantic_reindex_results WHERE collection=NEW.collection AND job_id=NEW.id AND state='running';
END;

-- A projection owns the visible note; artifacts retain exact accepted bytes.
-- NULL taxonomy/job denotes deterministic presentation without enrichment.
CREATE TABLE IF NOT EXISTS semantic_note_projections (
    collection TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    taxonomy_revision INTEGER CHECK (taxonomy_revision > 0),
    job_id TEXT,
    PRIMARY KEY (collection,document_id),
    FOREIGN KEY (collection,document_id) REFERENCES documents(collection,id) ON DELETE CASCADE,
    FOREIGN KEY (document_id,version_id) REFERENCES versions(document_id,id) ON DELETE CASCADE,
    FOREIGN KEY (collection,job_id) REFERENCES semantic_jobs(collection,id),
    CHECK ((taxonomy_revision IS NULL) = (job_id IS NULL))
);
CREATE TABLE IF NOT EXISTS semantic_note_intents (
    collection TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    id TEXT NOT NULL UNIQUE,
    digest TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('pending','cleanup')),
    plan TEXT NOT NULL,
    PRIMARY KEY (collection,document_id),
    FOREIGN KEY (collection,document_id) REFERENCES documents(collection,id),
    FOREIGN KEY (document_id,version_id) REFERENCES versions(document_id,id)
);

CREATE TRIGGER IF NOT EXISTS semantic_document_changed
AFTER UPDATE OF current_version_id,visibility ON documents
WHEN OLD.current_version_id IS NOT NEW.current_version_id OR NEW.visibility<>'active'
BEGIN
    -- Cancel uncertain in-flight results before they can enter the index.
    UPDATE semantic_jobs SET state='cancelled',error_code='source_changed',
        finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
    WHERE collection=NEW.collection AND state='running' AND id IN (
        SELECT job_id FROM semantic_job_items WHERE collection=NEW.collection AND document_id=NEW.id
    );
    -- Withdrawn/deleted evidence may not survive inside a cached synthesis,
    -- even if the source was not directly cited or had since been revised.
    DELETE FROM semantic_dossier_runs WHERE collection=NEW.collection AND NEW.visibility<>'active'
    AND job_id IN (SELECT job_id FROM semantic_job_items WHERE collection=NEW.collection AND document_id=NEW.id);
    DELETE FROM semantic_sections WHERE collection=NEW.collection AND document_id=NEW.id;
    DELETE FROM semantic_review_documents WHERE collection=NEW.collection AND document_id=NEW.id;
    DELETE FROM semantic_reindex_results WHERE collection=NEW.collection AND document_id=NEW.id AND NEW.visibility<>'active';
    DELETE FROM semantic_classifications WHERE collection=NEW.collection AND document_id=NEW.id;
END;

CREATE TABLE IF NOT EXISTS path_tag_vocabulary (
    collection TEXT NOT NULL REFERENCES collections(id),
    tag TEXT NOT NULL,
    PRIMARY KEY (collection,tag)
);
CREATE TABLE IF NOT EXISTS export_checkpoints (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL REFERENCES collections(id),
    name TEXT NOT NULL,
    selector TEXT NOT NULL,
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (actor,collection,name)
);
CREATE TABLE IF NOT EXISTS tweet_match_index (
    document_id TEXT PRIMARY KEY REFERENCES documents(id),
    status_id TEXT,
    author_key TEXT NOT NULL,
    timestamp_minute TEXT,
    timestamp_date TEXT,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tweet_match_lookup ON tweet_match_index(author_key,timestamp_date);
CREATE TABLE IF NOT EXISTS document_aliases (
    collection TEXT NOT NULL,
    namespace TEXT NOT NULL,
    external_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    verified_by TEXT NOT NULL,
    evidence TEXT NOT NULL,
    verified_at TEXT NOT NULL,
    PRIMARY KEY (collection, namespace, external_id),
    FOREIGN KEY (collection, document_id) REFERENCES documents(collection, id)
);
CREATE TABLE IF NOT EXISTS requests (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL REFERENCES collections(id),
    id TEXT NOT NULL,
    binding TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','saved','duplicate')),
    version_id TEXT REFERENCES versions(id),
    operation_id TEXT UNIQUE,
    PRIMARY KEY (actor, collection, id),
    CHECK ((status = 'pending' AND version_id IS NULL AND operation_id IS NOT NULL)
           OR (status <> 'pending' AND version_id IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS acquisition_requests (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL REFERENCES collections(id),
    id TEXT NOT NULL,
    binding TEXT NOT NULL,
    cache_key TEXT,
    relative_path TEXT,
    parent_id TEXT,
    ordinal INTEGER,
    vision_attempted INTEGER NOT NULL DEFAULT 0 CHECK (vision_attempted IN (0,1)),
    PRIMARY KEY (actor, collection, id),
    UNIQUE (actor, collection, parent_id, ordinal),
    FOREIGN KEY (actor, collection, parent_id) REFERENCES acquisition_requests(actor,collection,id),
    CHECK ((parent_id IS NULL AND ordinal IS NULL) OR (parent_id IS NOT NULL AND ordinal >= 1))
);
CREATE TABLE IF NOT EXISTS acquisition_groups (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL,
    id TEXT NOT NULL,
    work_id TEXT UNIQUE,
    plan TEXT NOT NULL,
    completed_at TEXT,
    PRIMARY KEY (actor, collection, id),
    FOREIGN KEY (actor,collection,id) REFERENCES acquisition_requests(actor,collection,id)
);
CREATE INDEX IF NOT EXISTS acquisition_cache ON acquisition_requests(collection,cache_key);
CREATE TABLE IF NOT EXISTS observations (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL,
    request_id TEXT NOT NULL,
    version_id TEXT NOT NULL REFERENCES versions(id),
    producer TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    detail TEXT NOT NULL,
    observed_namespace TEXT NOT NULL,
    observed_external_id TEXT NOT NULL,
    PRIMARY KEY (actor, collection, request_id),
    FOREIGN KEY (actor, collection, request_id) REFERENCES requests(actor, collection, id)
);
CREATE TABLE IF NOT EXISTS observation_artifacts (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL,
    request_id TEXT NOT NULL,
    role TEXT NOT NULL,
    name TEXT NOT NULL,
    media_type TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size >= 0),
    PRIMARY KEY (actor, collection, request_id, role, name),
    FOREIGN KEY (actor, collection, request_id) REFERENCES observations(actor, collection, request_id)
);
CREATE INDEX IF NOT EXISTS observation_artifacts_by_path ON observation_artifacts(path);
CREATE TABLE IF NOT EXISTS staging_limits (
    collection TEXT PRIMARY KEY REFERENCES collections(id),
    max_items INTEGER NOT NULL CHECK (max_items > 0),
    max_bytes INTEGER NOT NULL CHECK (max_bytes > 0)
);
CREATE TABLE IF NOT EXISTS stage_payloads (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    candidate_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('writing','owned','cleanup')),
    plan TEXT NOT NULL,
    byte_size INTEGER NOT NULL CHECK (byte_size >= 0)
);
CREATE INDEX IF NOT EXISTS stage_payload_owner ON stage_payloads(candidate_id);
CREATE TABLE IF NOT EXISTS stage_candidates (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    fingerprint TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('inbox','filtered','promoting','promoted_cleanup','promoted','discarding','discarded')),
    retrieval TEXT NOT NULL CHECK (retrieval IN ('unacquired','acquiring','ready','failed','uncertain','none')),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    input_payload TEXT REFERENCES stage_payloads(id),
    prepared_payload TEXT REFERENCES stage_payloads(id),
    baseline TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    promotion_actor TEXT,
    promotion_id TEXT,
    UNIQUE (collection,fingerprint),
    UNIQUE (collection,id)
);
CREATE INDEX IF NOT EXISTS stage_inbox ON stage_candidates(collection,state,updated_at);
CREATE TABLE IF NOT EXISTS document_references (
    collection TEXT NOT NULL REFERENCES collections(id),
    source_namespace TEXT NOT NULL,
    source_key TEXT NOT NULL,
    source_candidate TEXT,
    locator TEXT NOT NULL,
    target_namespace TEXT NOT NULL,
    target_key TEXT NOT NULL,
    target_candidate TEXT,
    PRIMARY KEY(collection,source_namespace,source_key,locator),
    FOREIGN KEY(collection,source_candidate) REFERENCES stage_candidates(collection,id),
    FOREIGN KEY(collection,target_candidate) REFERENCES stage_candidates(collection,id)
);
CREATE INDEX IF NOT EXISTS document_references_target ON document_references(collection,target_namespace,target_key);
CREATE INDEX IF NOT EXISTS document_references_locator ON document_references(collection,locator);
CREATE TRIGGER IF NOT EXISTS document_references_discard AFTER UPDATE OF state ON stage_candidates
WHEN NEW.state='discarded' BEGIN
    DELETE FROM document_references WHERE collection=NEW.collection AND
        (source_candidate=NEW.id OR target_candidate=NEW.id);
END;
CREATE TRIGGER IF NOT EXISTS document_references_delete BEFORE DELETE ON documents BEGIN
    DELETE FROM document_references WHERE collection=OLD.collection AND
        ((source_namespace,source_key)=(OLD.namespace,OLD.external_id) OR
         (target_namespace,target_key)=(OLD.namespace,OLD.external_id));
END;
CREATE TABLE IF NOT EXISTS stage_requests (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL REFERENCES collections(id),
    id TEXT NOT NULL,
    binding TEXT NOT NULL,
    admission TEXT NOT NULL CHECK (admission IN ('stage','classify')),
    candidate_id TEXT NOT NULL,
    PRIMARY KEY (actor,collection,id),
    FOREIGN KEY (collection,candidate_id) REFERENCES stage_candidates(collection,id)
);
CREATE INDEX IF NOT EXISTS stage_requests_candidate ON stage_requests(candidate_id,collection,actor,id);
-- Private lookup keys only. Content and judgments retain their original lifetimes.
CREATE TABLE IF NOT EXISTS capture_seen (
    collection TEXT NOT NULL REFERENCES collections(id),
    actor TEXT NOT NULL,
    request_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY(collection,actor,request_id,digest)
);
CREATE INDEX IF NOT EXISTS capture_seen_lookup ON capture_seen(collection,digest,seen_at DESC);
CREATE TABLE IF NOT EXISTS stage_rejected_examples (
    collection TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('twitter','rss')),
    author_key TEXT NOT NULL,
    identity_digest TEXT NOT NULL,
    excerpt TEXT NOT NULL CHECK (length(excerpt) BETWEEN 1 AND 2048),
    format TEXT NOT NULL CHECK (format IN ('text','markdown')),
    truncated INTEGER NOT NULL CHECK (truncated IN (0,1)),
    rejected_at TEXT NOT NULL,
    published_at TEXT,
    PRIMARY KEY (collection,candidate_id),
    FOREIGN KEY (collection,candidate_id) REFERENCES stage_candidates(collection,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS stage_rejected_by_author ON stage_rejected_examples(collection,kind,author_key,rejected_at);
CREATE TABLE IF NOT EXISTS review_requests (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL REFERENCES collections(id),
    id TEXT NOT NULL,
    binding TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('acquire','refresh','promote','filter','restore','discard')),
    status TEXT NOT NULL CHECK (status IN ('pending','done','failed','uncertain')),
    PRIMARY KEY (actor,collection,id),
    FOREIGN KEY (collection,candidate_id) REFERENCES stage_candidates(collection,id)
);
CREATE INDEX IF NOT EXISTS review_requests_candidate ON review_requests(candidate_id,collection,action,status);
CREATE TABLE IF NOT EXISTS lifecycle_events (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    document_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('withdraw','delete')),
    manifest_digest TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS lifecycle_event_once ON lifecycle_events(document_id,version_id,kind);
CREATE TABLE IF NOT EXISTS suppressed_identities (
    collection TEXT NOT NULL REFERENCES collections(id),
    digest TEXT NOT NULL,
    deleted_document_id TEXT NOT NULL,
    PRIMARY KEY (collection,digest)
);
CREATE TRIGGER IF NOT EXISTS capture_seen_suppress AFTER INSERT ON suppressed_identities
BEGIN
    DELETE FROM capture_seen WHERE collection=NEW.collection AND (actor,request_id) IN (
        SELECT actor,request_id FROM capture_seen WHERE collection=NEW.collection AND digest=NEW.digest);
END;
CREATE TRIGGER IF NOT EXISTS stage_rejected_delete_identity AFTER INSERT ON suppressed_identities
BEGIN
    DELETE FROM stage_rejected_examples WHERE collection=NEW.collection AND identity_digest=NEW.digest;
END;
CREATE TABLE IF NOT EXISTS suppressed_acquisitions (
    collection TEXT NOT NULL REFERENCES collections(id),
    cache_key TEXT NOT NULL,
    deleted_document_id TEXT NOT NULL,
    PRIMARY KEY (collection,cache_key)
);
CREATE TABLE IF NOT EXISTS revoked_requests (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL REFERENCES collections(id),
    id TEXT NOT NULL,
    PRIMARY KEY (actor,collection,id)
);
CREATE TABLE IF NOT EXISTS deletion_operations (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    document_id TEXT NOT NULL UNIQUE,
    digest TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','completed')),
    plan TEXT,
    summary TEXT NOT NULL,
    created_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE TABLE IF NOT EXISTS deletion_files (
    operation_id TEXT NOT NULL REFERENCES deletion_operations(id),
    ordinal INTEGER NOT NULL,
    root TEXT NOT NULL CHECK (root IN ('library','state')),
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('pending','moving','quarantined','done')),
    PRIMARY KEY (operation_id,ordinal)
);
CREATE TABLE IF NOT EXISTS capture_requests (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL REFERENCES collections(id),
    capture_id TEXT NOT NULL,
    core_id TEXT NOT NULL,
    binding TEXT NOT NULL,
    client_item_id TEXT NOT NULL,
    handling TEXT NOT NULL CHECK (handling IN ('retain','stage','forward')),
    accepted_scope TEXT NOT NULL,
    retrieval INTEGER NOT NULL CHECK (retrieval IN (0,1)),
    confidence TEXT NOT NULL,
    note TEXT,
    rationale TEXT,
    received_at TEXT NOT NULL,
    delivery_event_id TEXT,
    delivery_coverage TEXT,
    PRIMARY KEY (actor,collection,capture_id),
    UNIQUE (actor,collection,core_id),
    FOREIGN KEY (collection,delivery_event_id) REFERENCES delivery_events(collection,id),
    CHECK ((delivery_event_id IS NULL)=(delivery_coverage IS NULL)),
    CHECK (handling='forward' OR delivery_event_id IS NULL)
);
CREATE TABLE IF NOT EXISTS capture_archive_forwards (
    actor TEXT NOT NULL,
    collection TEXT NOT NULL,
    capture_id TEXT NOT NULL,
    event_id TEXT,
    PRIMARY KEY (actor,collection,capture_id),
    FOREIGN KEY (actor,collection,capture_id) REFERENCES capture_requests(actor,collection,capture_id) ON DELETE CASCADE,
    FOREIGN KEY (collection,event_id) REFERENCES delivery_events(collection,id)
);
-- Directory metadata is independent of document identity and scheduling.
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('unknown','person','publication','organization','search')),
    aliases TEXT NOT NULL,
    categories TEXT NOT NULL,
    monitoring_reason TEXT NOT NULL DEFAULT '',
    revision INTEGER NOT NULL CHECK (revision > 0), """ + SOURCE_RESEARCH_PRIORITY_COLUMN + """,
    UNIQUE (collection,id)
);
CREATE TABLE IF NOT EXISTS source_modifications (
    collection TEXT NOT NULL,
    source_id TEXT PRIMARY KEY,
    modified_at TEXT NOT NULL,
    FOREIGN KEY (collection,source_id) REFERENCES sources(collection,id) ON DELETE CASCADE
);
CREATE TRIGGER IF NOT EXISTS source_revision_time AFTER UPDATE OF revision ON sources
WHEN OLD.revision <> NEW.revision
BEGIN
    INSERT INTO source_modifications VALUES (NEW.collection, NEW.id, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    ON CONFLICT(source_id) DO UPDATE SET modified_at=excluded.modified_at;
END;
CREATE TABLE IF NOT EXISTS source_endpoints (
    collection TEXT NOT NULL,
    platform TEXT NOT NULL,
    locator TEXT NOT NULL,
    source_id TEXT NOT NULL,
    PRIMARY KEY (collection,platform,locator),
    FOREIGN KEY (collection,source_id) REFERENCES sources(collection,id)
);
CREATE INDEX IF NOT EXISTS source_endpoint_owner ON source_endpoints(collection,source_id);
CREATE TABLE IF NOT EXISTS endpoint_profiles (
    collection TEXT NOT NULL,
    platform TEXT NOT NULL,
    locator TEXT NOT NULL,
    display_name TEXT NOT NULL,
    profile_url TEXT,
    checked_at INTEGER NOT NULL,
    PRIMARY KEY (collection,platform,locator),
    FOREIGN KEY (collection,platform,locator) REFERENCES source_endpoints(collection,platform,locator) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS source_library_bylines (
    collection TEXT NOT NULL,
    author_key TEXT NOT NULL,
    source_id TEXT NOT NULL,
    PRIMARY KEY (collection,author_key),
    FOREIGN KEY (collection,source_id) REFERENCES sources(collection,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS connector_instances (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    generation TEXT NOT NULL UNIQUE,
    definition TEXT NOT NULL,
    scope_digest TEXT NOT NULL,
    config_revision INTEGER NOT NULL CHECK (config_revision > 0),
    enabled INTEGER NOT NULL CHECK (enabled IN (0,1)),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS connector_runtime (
    instance_id TEXT PRIMARY KEY REFERENCES connector_instances(id),
    cursor TEXT,
    due_at TEXT NOT NULL,
    window_begin TEXT,
    window_end TEXT,
    last_completed_end TEXT,
    last_attempt TEXT,
    last_success TEXT,
    lease_epoch INTEGER NOT NULL DEFAULT 0,
    lease_until TEXT,
    failure_count INTEGER NOT NULL DEFAULT 0,
    coverage TEXT CHECK (coverage IN ('complete_window','provider_window','continuation')),
    counts TEXT NOT NULL DEFAULT '{}',
    error_code TEXT,
    CHECK ((window_begin IS NULL)=(window_end IS NULL))
);
CREATE INDEX IF NOT EXISTS connector_due ON connector_runtime(due_at);
CREATE TABLE IF NOT EXISTS connector_items (
    instance_id TEXT NOT NULL REFERENCES connector_instances(id),
    item_key TEXT NOT NULL,
    binding TEXT NOT NULL,
    request_id TEXT NOT NULL,
    admission TEXT NOT NULL CHECK (admission IN ('stage','auto_save','classify')),
    disposition TEXT NOT NULL CHECK (disposition IN ('saved','duplicate','staged','filtered','promoted','discarded','suppressed','transient')),
    observed_at TEXT NOT NULL,
    post_type TEXT CHECK (post_type IN ('post','reply')),
    source_key TEXT,
    PRIMARY KEY(instance_id,item_key),
    UNIQUE(instance_id,request_id)
);
CREATE TABLE IF NOT EXISTS connector_batches (
    instance_id TEXT NOT NULL REFERENCES connector_instances(id),
    work_id TEXT NOT NULL PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('writing','ready','cleanup')),
    plan TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size>=0)
);
CREATE UNIQUE INDEX IF NOT EXISTS connector_ready_source ON connector_batches(
    instance_id,coalesce(json_extract(plan,'$.author'),'')
) WHERE state='ready';
-- Historical discovery has an independent durable checkpoint per watched
-- endpoint. The ordinary monitoring lease/batch is never repurposed.
CREATE TABLE IF NOT EXISTS connector_archives (
    instance_id TEXT NOT NULL REFERENCES connector_instances(id),
    source_key TEXT NOT NULL,
    job_id TEXT NOT NULL UNIQUE,
    revision INTEGER NOT NULL CHECK (revision>0),
    status TEXT NOT NULL CHECK (status IN ('running','paused','completed','cancelled')),
    due_at TEXT NOT NULL,
    state TEXT NOT NULL,
    PRIMARY KEY (instance_id,source_key)
);
CREATE INDEX IF NOT EXISTS connector_archives_due ON connector_archives(status,due_at);
-- Installation-local rate accounting is not portable with a collection.
CREATE TABLE IF NOT EXISTS archive_provider_quota (
    provider TEXT PRIMARY KEY,
    requests_per_hour INTEGER NOT NULL CHECK (requests_per_hour>0),
    share_percent INTEGER NOT NULL CHECK (share_percent BETWEEN 0 AND 100),
    window_hour INTEGER NOT NULL,
    archive_attempts INTEGER NOT NULL CHECK (archive_attempts>=0),
    live_attempts INTEGER NOT NULL CHECK (live_attempts>=0),
    next_archive_at TEXT,
    pause_until TEXT
);
-- Delivery headers intentionally survive source/version deletion. They contain
-- no document content, metadata, filenames, private capture reasons or paths.
CREATE TABLE IF NOT EXISTS delivery_events (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    origin_installation TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    prior_version_id TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('accepted','withdraw','delete')),
    accepted_event_id TEXT,
    manifest_digest TEXT NOT NULL,
    event_digest TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    UNIQUE (collection,id),
    UNIQUE (collection,sequence),
    UNIQUE (collection,version_id,kind),
    FOREIGN KEY (collection,accepted_event_id) REFERENCES delivery_events(collection,id),
    CHECK ((kind='accepted')=(accepted_event_id IS NULL))
);
CREATE INDEX IF NOT EXISTS delivery_events_document ON delivery_events(collection,document_id);
CREATE TABLE IF NOT EXISTS library_bookmarks (
    collection TEXT NOT NULL,
    document_id TEXT NOT NULL,
    marked_at TEXT NOT NULL,
    PRIMARY KEY (collection,document_id),
    FOREIGN KEY (collection,document_id) REFERENCES documents(collection,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS library_bookmarks_recent ON library_bookmarks(collection,marked_at DESC,document_id);
CREATE TABLE IF NOT EXISTS delivery_waiting (
    collection TEXT NOT NULL,
    event_id TEXT PRIMARY KEY,
    approved_at TEXT NOT NULL,
    variant TEXT NOT NULL CHECK (variant IN ('archive','transient')),
    reason TEXT NOT NULL CHECK (reason IN ('no_subscription','no_matching_subscription')),
    FOREIGN KEY (collection,event_id) REFERENCES delivery_events(collection,id)
);
CREATE INDEX IF NOT EXISTS delivery_waiting_collection ON delivery_waiting(collection,approved_at,event_id);
CREATE TABLE IF NOT EXISTS delivery_waiting_limits (
    collection TEXT PRIMARY KEY REFERENCES collections(id),
    revision INTEGER NOT NULL CHECK (revision > 0),
    max_items INTEGER NOT NULL CHECK (max_items BETWEEN 1 AND 100000)
);
CREATE TABLE IF NOT EXISTS delivery_waiting_staged (
    collection TEXT NOT NULL,
    candidate_id TEXT PRIMARY KEY,
    FOREIGN KEY (collection,candidate_id) REFERENCES stage_candidates(collection,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS consumer_subscriptions (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    name TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('paused','active','revoked')),
    backfill TEXT NOT NULL CHECK (backfill IN ('from_now','current')),
    revision INTEGER NOT NULL CHECK (revision > 0),
    created_at TEXT NOT NULL,
    filter TEXT NOT NULL CHECK (filter IN ('all_admitted','relevant','time_sensitive','archived')),
    max_age_seconds INTEGER CHECK (max_age_seconds>0),
    horizon_seconds TEXT,
    UNIQUE (collection,id),
    UNIQUE (collection,name)
);
-- Source metadata is shared unless the owner turned it off for this subscription.
CREATE TABLE IF NOT EXISTS consumer_source_opt_out (
    collection TEXT NOT NULL,
    subscription_id TEXT PRIMARY KEY,
    FOREIGN KEY (collection,subscription_id) REFERENCES consumer_subscriptions(collection,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS consumer_deliveries (
    collection TEXT NOT NULL REFERENCES collections(id),
    subscription_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending','leased','acked','revoked')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    due_at TEXT NOT NULL,
    lease_id TEXT,
    lease_until TEXT,
    ack_id TEXT,
    acked_at TEXT,
    ack_lease_id TEXT,
    PRIMARY KEY (subscription_id,event_id),
    UNIQUE (subscription_id,ack_id),
    FOREIGN KEY (collection,subscription_id) REFERENCES consumer_subscriptions(collection,id),
    FOREIGN KEY (collection,event_id) REFERENCES delivery_events(collection,id),
    CHECK ((state='leased' AND lease_id IS NOT NULL AND lease_until IS NOT NULL)
        OR (state<>'leased' AND lease_id IS NULL AND lease_until IS NULL)),
    CHECK ((state='acked' AND ack_id IS NOT NULL AND acked_at IS NOT NULL AND ack_lease_id IS NOT NULL)
        OR (state<>'acked' AND ack_id IS NULL AND acked_at IS NULL AND ack_lease_id IS NULL))
);
CREATE INDEX IF NOT EXISTS consumer_delivery_due ON consumer_deliveries(subscription_id,state,due_at);
CREATE INDEX IF NOT EXISTS consumer_deliveries_event_state ON consumer_deliveries(collection,event_id,state);
CREATE UNIQUE INDEX IF NOT EXISTS consumer_one_lease ON consumer_deliveries(subscription_id) WHERE state='leased';
-- Installation-specific; never copied in collection bundles.
CREATE TABLE IF NOT EXISTS consumer_credentials (
    subscription_id TEXT PRIMARY KEY REFERENCES consumer_subscriptions(id),
    token_digest TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS service_credentials (
    id TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('owner','capture','reader')),
    label TEXT NOT NULL,
    token_digest TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    collection TEXT REFERENCES collections(id),
    CHECK ((role='owner' AND collection IS NULL) OR (role IN ('capture','reader') AND collection IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS save_intents (
    id TEXT PRIMARY KEY REFERENCES requests(operation_id),
    plan TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS replacement_cleanup (
    operation_id TEXT PRIMARY KEY REFERENCES requests(operation_id),
    path TEXT NOT NULL UNIQUE,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL
);

-- Prospective admission configuration and content-free decision receipts.
CREATE TABLE IF NOT EXISTS admission_settings (
    collection TEXT PRIMARY KEY REFERENCES collections(id),
    revision INTEGER NOT NULL CHECK (revision>0),
    config TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS admission_runs (
    collection TEXT NOT NULL REFERENCES collections(id),
    id TEXT NOT NULL,
    actor TEXT NOT NULL,
    config_revision INTEGER NOT NULL,
    model TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    state TEXT NOT NULL CHECK (state IN ('running','succeeded','failed','uncertain')),
    reserved_tokens INTEGER NOT NULL CHECK (reserved_tokens>=0),
    reserved_cost REAL NOT NULL CHECK (reserved_cost>=0),
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost REAL,
    error_code TEXT,
    PRIMARY KEY (collection,id)
);
CREATE INDEX IF NOT EXISTS admission_run_budget ON admission_runs(collection,started_at);
CREATE TABLE IF NOT EXISTS admission_decisions (
    collection TEXT NOT NULL REFERENCES collections(id),
    actor TEXT NOT NULL,
    request_id TEXT NOT NULL,
    author_key TEXT,
    input_digest TEXT NOT NULL,
    rubric_digest TEXT NOT NULL,
    config_revision INTEGER NOT NULL,
    policy TEXT NOT NULL,
    model TEXT NOT NULL,
    run_id TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    proposed TEXT,
    effective TEXT,
    rationale TEXT,
    outcome TEXT CHECK (outcome IN ('archive','review','filter','delivery_pending')),
    reason TEXT,
    PRIMARY KEY (collection,actor,request_id),
    FOREIGN KEY (collection,run_id) REFERENCES admission_runs(collection,id)
);
CREATE INDEX IF NOT EXISTS admission_source_decisions ON admission_decisions(collection,actor,author_key);
-- One operator-initiated run spans multiple admission requests. Keep only
-- receipt references here so history cannot extend the life of evidence.
CREATE TABLE IF NOT EXISTS inbox_classification_runs (
    collection TEXT NOT NULL REFERENCES collections(id),
    id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    summary TEXT NOT NULL,
    PRIMARY KEY (collection,id)
);
CREATE TABLE IF NOT EXISTS inbox_classification_items (
    collection TEXT NOT NULL,
    run_id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK (position>=0),
    candidate TEXT NOT NULL,
    previous_actor TEXT,
    previous_request TEXT,
    attempt_actor TEXT,
    attempt_request TEXT,
    action TEXT NOT NULL,
    reason TEXT,
    PRIMARY KEY (collection,run_id,position),
    FOREIGN KEY (collection,run_id) REFERENCES inbox_classification_runs(collection,id) ON DELETE CASCADE,
    CHECK ((previous_actor IS NULL)=(previous_request IS NULL)),
    CHECK ((attempt_actor IS NULL)=(attempt_request IS NULL))
);
CREATE INDEX IF NOT EXISTS inbox_classification_outcomes ON inbox_classification_items(collection,run_id,action,position);
-- Short-lived private evidence for automated decisions; independent of replay records.
CREATE TABLE IF NOT EXISTS admission_audit (
    collection TEXT NOT NULL,
    actor TEXT NOT NULL,
    request_id TEXT NOT NULL,
    identity_digests TEXT NOT NULL,
    evidence TEXT NOT NULL,
    assessed_at TEXT NOT NULL,
    acted_at TEXT,
    action TEXT CHECK (action IN ('saved','filtered','forwarded','forwarded_review')),
    PRIMARY KEY (collection,actor,request_id),
    FOREIGN KEY (collection,actor,request_id) REFERENCES admission_decisions(collection,actor,request_id) ON DELETE CASCADE,
    CHECK ((acted_at IS NULL) = (action IS NULL))
);
CREATE INDEX IF NOT EXISTS admission_audit_recent ON admission_audit(collection,acted_at DESC,actor,request_id);
CREATE TRIGGER IF NOT EXISTS admission_audit_delete_identity AFTER INSERT ON suppressed_identities
BEGIN
    DELETE FROM admission_audit WHERE collection=NEW.collection AND EXISTS (
        SELECT 1 FROM json_each(identity_digests) WHERE value=NEW.digest);
END;
CREATE TABLE IF NOT EXISTS admission_delivery_blocks (
    collection TEXT NOT NULL REFERENCES collections(id),
    version_id TEXT NOT NULL,
    PRIMARY KEY(collection,version_id)
);
CREATE TRIGGER IF NOT EXISTS admission_discard_redact AFTER UPDATE OF state ON stage_candidates
WHEN NEW.state IN ('discarding','discarded')
BEGIN
    UPDATE admission_decisions SET rationale=NULL
    WHERE collection=NEW.collection AND (actor,request_id) IN (
        SELECT actor,id FROM stage_requests WHERE collection=NEW.collection AND candidate_id=NEW.id);
END;
CREATE TRIGGER IF NOT EXISTS admission_stage_removed BEFORE DELETE ON stage_requests
BEGIN
    UPDATE admission_decisions SET rationale=NULL
    WHERE collection=OLD.collection AND actor=OLD.actor AND request_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS admission_request_removed BEFORE DELETE ON requests
BEGIN
    UPDATE admission_decisions SET rationale=NULL
    WHERE collection=OLD.collection AND actor=OLD.actor AND request_id=OLD.id;
END;

-- Frozen admission assessments and independently settled offers.
CREATE TABLE IF NOT EXISTS delivery_ext_assessments (
    collection TEXT NOT NULL,
    event_id TEXT PRIMARY KEY,
    assessment TEXT NOT NULL,
    FOREIGN KEY (collection,event_id) REFERENCES delivery_events(collection,id)
);
CREATE INDEX IF NOT EXISTS delivery_assessments_capture_url ON delivery_ext_assessments
    (collection,json_extract(assessment,'$.document.source_url')) WHERE json_valid(assessment);
CREATE TABLE IF NOT EXISTS delivery_ext_offers (
    collection TEXT NOT NULL,
    subscription_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    variant TEXT NOT NULL CHECK (variant IN ('archive','transient')),
    deadline TEXT,
    expiry_rule TEXT,
    expired_at TEXT,
    PRIMARY KEY(subscription_id,event_id),
    FOREIGN KEY(collection,subscription_id) REFERENCES consumer_subscriptions(collection,id),
    FOREIGN KEY(collection,event_id) REFERENCES delivery_events(collection,id)
);
CREATE INDEX IF NOT EXISTS delivery_ext_deadlines ON delivery_ext_offers(collection,deadline) WHERE expired_at IS NULL;
CREATE TABLE IF NOT EXISTS delivery_ext_archived (
    collection TEXT NOT NULL,
    event_id TEXT PRIMARY KEY,
    manifest_digest TEXT NOT NULL,
    FOREIGN KEY(collection,event_id) REFERENCES delivery_events(collection,id)
);
CREATE TABLE IF NOT EXISTS delivery_ext_transients (
    collection TEXT NOT NULL REFERENCES collections(id),
    version_id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL,
    identity_digest TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('writing','owned','cleanup','purged')),
    plan TEXT,
    byte_size INTEGER NOT NULL CHECK (byte_size>=0),
    created_at TEXT NOT NULL,
    settled_at TEXT,
    event_id TEXT,
    candidate_id TEXT,
    UNIQUE(collection,identity_digest,fingerprint),
    FOREIGN KEY(collection,event_id) REFERENCES delivery_events(collection,id)
);
CREATE INDEX IF NOT EXISTS delivery_ext_transient_documents ON delivery_ext_transients(collection,identity_digest);
CREATE TABLE IF NOT EXISTS delivery_ext_retention (
    collection TEXT PRIMARY KEY REFERENCES collections(id),
    revision INTEGER NOT NULL,
    grace_seconds INTEGER NOT NULL CHECK(grace_seconds>=0),
    recovery_seconds INTEGER CHECK(recovery_seconds>0)
);
CREATE TABLE IF NOT EXISTS delivery_ext_reviews (
    collection TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    request_id TEXT NOT NULL,
    binding TEXT NOT NULL,
    assessment TEXT NOT NULL,
    disposition TEXT NOT NULL CHECK(disposition IN ('delivery','archive_only')),
    completed_at TEXT,
    result TEXT,
    PRIMARY KEY(collection,actor,request_id),
    FOREIGN KEY(collection,candidate_id) REFERENCES stage_candidates(collection,id)
);
CREATE INDEX IF NOT EXISTS delivery_ext_review_candidate ON delivery_ext_reviews(collection,candidate_id);

CREATE TABLE IF NOT EXISTS delivery_ext_intakes (
    collection TEXT NOT NULL REFERENCES collections(id),
    actor TEXT NOT NULL,
    request_id TEXT NOT NULL,
    candidate_id TEXT,
    keep_review INTEGER NOT NULL CHECK(keep_review IN (0,1)),
    PRIMARY KEY(collection,actor,request_id)
);
CREATE INDEX IF NOT EXISTS delivery_ext_intakes_candidate ON delivery_ext_intakes(candidate_id,collection);
"""
