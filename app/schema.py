VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    sequence INTEGER NOT NULL CHECK(sequence > 0),
    body TEXT NOT NULL,
    withdrawn INTEGER NOT NULL CHECK(withdrawn IN (0,1))
);
CREATE TABLE IF NOT EXISTS changes (
    change_no INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    body TEXT NOT NULL,
    withdrawn INTEGER NOT NULL,
    UNIQUE (document_id, sequence)
);
CREATE TABLE IF NOT EXISTS policies (
    revision INTEGER PRIMARY KEY AUTOINCREMENT,
    body TEXT NOT NULL,
    author TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS releases (
    generation INTEGER PRIMARY KEY AUTOINCREMENT,
    revision INTEGER NOT NULL REFERENCES policies(revision),
    parent INTEGER REFERENCES releases(generation),
    high_water INTEGER NOT NULL,
    checksum TEXT NOT NULL,
    reason TEXT NOT NULL,
    actor TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS release_documents (
    generation INTEGER NOT NULL REFERENCES releases(generation),
    document_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (generation, document_id)
);
CREATE TABLE IF NOT EXISTS postings (
    generation INTEGER NOT NULL REFERENCES releases(generation),
    term TEXT NOT NULL,
    document_id TEXT NOT NULL,
    frequency INTEGER NOT NULL,
    PRIMARY KEY (generation, term, document_id)
);
CREATE TABLE IF NOT EXISTS live (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    generation INTEGER NOT NULL REFERENCES releases(generation)
);
CREATE TABLE IF NOT EXISTS journal (
    event INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    generation INTEGER,
    details TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS requests (
    actor TEXT NOT NULL,
    key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    response TEXT NOT NULL,
    PRIMARY KEY (actor, key)
);
CREATE TABLE IF NOT EXISTS impressions (
    id TEXT PRIMARY KEY,
    actor TEXT NOT NULL,
    generation INTEGER NOT NULL,
    ids TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS responses (
    impression TEXT NOT NULL REFERENCES impressions(id) ON DELETE CASCADE,
    item TEXT NOT NULL,
    event TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (impression, item, event)
);
CREATE INDEX IF NOT EXISTS changes_by_document ON changes(document_id, change_no DESC);
CREATE INDEX IF NOT EXISTS impression_actor ON impressions(actor, generation);
CREATE INDEX IF NOT EXISTS journal_generation ON journal(generation, event DESC);
-- 复盘：按班次与当时品类记录的曝光明细。补录以批次为完整单元，发布只收录完整批次。
CREATE TABLE IF NOT EXISTS retro_batches (
    batch_id TEXT PRIMARY KEY,
    actor TEXT NOT NULL,
    declared_count INTEGER,
    record_count INTEGER NOT NULL DEFAULT 0,
    checksum TEXT,
    status TEXT NOT NULL CHECK(status IN ('open','complete')),
    note TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    sealed_at TEXT
);
CREATE TABLE IF NOT EXISTS retro_exposures (
    exposure_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES retro_batches(batch_id),
    seq INTEGER NOT NULL,
    shift TEXT NOT NULL,
    category TEXT NOT NULL,
    on_time INTEGER NOT NULL CHECK(on_time IN (0,1)),
    occurred_at TEXT,
    raw TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS retro_exposure_shift_category
    ON retro_exposures(shift, category);
CREATE INDEX IF NOT EXISTS retro_exposure_batch ON retro_exposures(batch_id);
CREATE TABLE IF NOT EXISTS retro_versions (
    version INTEGER PRIMARY KEY AUTOINCREMENT,
    parent INTEGER REFERENCES retro_versions(version),
    record_count INTEGER NOT NULL,
    complete_batches INTEGER NOT NULL,
    checksum TEXT NOT NULL,
    summary TEXT NOT NULL,
    reason TEXT NOT NULL,
    actor TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS retro_version_strata (
    version INTEGER NOT NULL REFERENCES retro_versions(version),
    shift TEXT NOT NULL,
    category TEXT NOT NULL,
    total INTEGER NOT NULL,
    on_time INTEGER NOT NULL,
    PRIMARY KEY (version, shift, category)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS retro_live (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    version INTEGER NOT NULL REFERENCES retro_versions(version)
);
CREATE TABLE IF NOT EXISTS retro_compositions (
    selection_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    preset TEXT,
    weights TEXT NOT NULL,
    volume INTEGER NOT NULL,
    version INTEGER NOT NULL REFERENCES retro_versions(version),
    report TEXT NOT NULL,
    marked INTEGER NOT NULL DEFAULT 0 CHECK(marked IN (0,1)),
    actor TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS retro_composition_marked ON retro_compositions(marked, created);
"""
