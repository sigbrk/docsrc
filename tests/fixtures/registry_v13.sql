-- Frozen v13 schema from main 413b100cf925299a1c073905ddaa0da26f588eac.
CREATE TABLE IF NOT EXISTS installation (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    id TEXT NOT NULL UNIQUE,
    library TEXT NOT NULL,
    bound INTEGER NOT NULL DEFAULT 0 CHECK (bound IN (0,1))
);
CREATE TABLE IF NOT EXISTS collections (
    id TEXT PRIMARY KEY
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
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    namespace TEXT NOT NULL,
    external_id TEXT NOT NULL,
    current_version_id TEXT,
    visibility TEXT NOT NULL DEFAULT 'active' CHECK (visibility IN ('active','withdrawn','deleting')),
    UNIQUE (collection, namespace, external_id),
    UNIQUE (collection, id),
    FOREIGN KEY (id, current_version_id) REFERENCES versions(source_id, id)
);
CREATE TABLE IF NOT EXISTS versions (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(id),
    fingerprint TEXT NOT NULL,
    metadata TEXT NOT NULL,
    coverage TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    UNIQUE (source_id, fingerprint),
    UNIQUE (source_id, id)
);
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
    source_id TEXT PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    version_id TEXT NOT NULL REFERENCES versions(id),
    kind TEXT NOT NULL,
    date_key TEXT NOT NULL,
    date_start TEXT,
    date_end TEXT,
    year TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS library_authors (
    source_id TEXT NOT NULL REFERENCES library_catalog(source_id) ON DELETE CASCADE,
    author_key TEXT NOT NULL,
    display TEXT NOT NULL,
    PRIMARY KEY (source_id, author_key)
);
CREATE INDEX IF NOT EXISTS library_author_lookup ON library_authors(author_key,source_id);
CREATE TABLE IF NOT EXISTS library_tags (
    source_id TEXT NOT NULL REFERENCES library_catalog(source_id) ON DELETE CASCADE,
    tag TEXT NOT NULL,
    PRIMARY KEY (source_id,tag)
);
CREATE INDEX IF NOT EXISTS library_tag_lookup ON library_tags(tag,source_id);
CREATE VIRTUAL TABLE IF NOT EXISTS library_keywords USING fts5(
    title, authors, tags, body, tokenize='unicode61 remove_diacritics 0'
);
CREATE TRIGGER IF NOT EXISTS catalog_keywords_delete AFTER DELETE ON library_catalog
BEGIN
    DELETE FROM library_keywords WHERE rowid=OLD.rowid;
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
    source_id TEXT PRIMARY KEY REFERENCES sources(id),
    status_id TEXT,
    author_key TEXT NOT NULL,
    timestamp_minute TEXT,
    timestamp_date TEXT,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tweet_match_lookup ON tweet_match_index(author_key,timestamp_date);
CREATE TABLE IF NOT EXISTS aliases (
    collection TEXT NOT NULL,
    namespace TEXT NOT NULL,
    external_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    verified_by TEXT NOT NULL,
    evidence TEXT NOT NULL,
    verified_at TEXT NOT NULL,
    PRIMARY KEY (collection, namespace, external_id),
    FOREIGN KEY (collection, source_id) REFERENCES sources(collection, id)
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
CREATE TABLE IF NOT EXISTS lifecycle_events (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    source_id TEXT NOT NULL,
    version_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('withdraw','delete')),
    manifest_digest TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS lifecycle_event_once ON lifecycle_events(source_id,version_id,kind);
CREATE TABLE IF NOT EXISTS suppressed_identities (
    collection TEXT NOT NULL REFERENCES collections(id),
    digest TEXT NOT NULL,
    deleted_source_id TEXT NOT NULL,
    PRIMARY KEY (collection,digest)
);
CREATE TABLE IF NOT EXISTS suppressed_acquisitions (
    collection TEXT NOT NULL REFERENCES collections(id),
    cache_key TEXT NOT NULL,
    deleted_source_id TEXT NOT NULL,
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
    source_id TEXT NOT NULL UNIQUE,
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
    handling TEXT NOT NULL CHECK (handling IN ('retain','stage')),
    accepted_scope TEXT NOT NULL,
    retrieval INTEGER NOT NULL CHECK (retrieval IN (0,1)),
    confidence TEXT NOT NULL,
    note TEXT,
    rationale TEXT,
    received_at TEXT NOT NULL,
    PRIMARY KEY (actor,collection,capture_id),
    UNIQUE (actor,collection,core_id)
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
    disposition TEXT NOT NULL CHECK (disposition IN ('saved','duplicate','staged','filtered','promoted','discarded','suppressed')),
    observed_at TEXT NOT NULL,
    PRIMARY KEY(instance_id,item_key),
    UNIQUE(instance_id,request_id)
);
CREATE TABLE IF NOT EXISTS connector_batches (
    instance_id TEXT PRIMARY KEY REFERENCES connector_instances(id),
    work_id TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK (state IN ('writing','ready','cleanup')),
    plan TEXT NOT NULL,
    size INTEGER NOT NULL CHECK (size>=0)
);
-- Delivery headers intentionally survive source/version deletion. They contain
-- no document content, metadata, filenames, private capture reasons or paths.
CREATE TABLE IF NOT EXISTS delivery_events (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    sequence INTEGER NOT NULL CHECK (sequence > 0),
    origin_installation TEXT NOT NULL,
    source_id TEXT NOT NULL,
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
CREATE INDEX IF NOT EXISTS delivery_events_source ON delivery_events(collection,source_id);
CREATE TABLE IF NOT EXISTS consumer_subscriptions (
    id TEXT PRIMARY KEY,
    collection TEXT NOT NULL REFERENCES collections(id),
    name TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('paused','active','revoked')),
    backfill TEXT NOT NULL CHECK (backfill IN ('from_now','current')),
    profile TEXT NOT NULL CHECK (profile='version-artifacts/v1'),
    revision INTEGER NOT NULL CHECK (revision > 0),
    created_at TEXT NOT NULL,
    UNIQUE (collection,id),
    UNIQUE (collection,name)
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
CREATE UNIQUE INDEX IF NOT EXISTS consumer_one_lease ON consumer_deliveries(subscription_id) WHERE state='leased';
-- Installation-specific; never copied in collection bundles.
CREATE TABLE IF NOT EXISTS consumer_credentials (
    subscription_id TEXT PRIMARY KEY REFERENCES consumer_subscriptions(id),
    token_digest TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS service_credentials (
    id TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('owner','capture')),
    label TEXT NOT NULL,
    token_digest TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    collection TEXT REFERENCES collections(id),
    CHECK ((role='owner' AND collection IS NULL) OR (role='capture' AND collection IS NOT NULL))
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
