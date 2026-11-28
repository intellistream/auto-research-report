"""Module-owned tables. Never modifies the database-wide user_version."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_research_meta (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS wb_research_studies (
 id TEXT PRIMARY KEY, owner_user_id TEXT NOT NULL, name TEXT NOT NULL,
 description TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
 next_number INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS wb_research_owner ON wb_research_studies(owner_user_id,updated_at);
CREATE TABLE IF NOT EXISTS wb_research_jobs (
 id TEXT PRIMARY KEY,
 study_id TEXT NOT NULL REFERENCES wb_research_studies(id) ON DELETE CASCADE,
 owner_user_id TEXT NOT NULL, number INTEGER NOT NULL, query TEXT NOT NULL, days INTEGER NOT NULL,
 fingerprint TEXT NOT NULL, model_json TEXT NOT NULL, retry_of TEXT,
 status TEXT NOT NULL CHECK(status IN ('queued','running','complete','failed')),
 stage TEXT, stages_json TEXT NOT NULL DEFAULT '[]',
 created_at REAL NOT NULL, updated_at REAL NOT NULL, finished_at REAL, started_at REAL,
 error_code TEXT, retryable INTEGER NOT NULL DEFAULT 0,
 report_expires_at REAL, report_json TEXT, html TEXT, pdf BLOB,
 report_version TEXT, synthesis_status TEXT, review_status TEXT,
 UNIQUE(study_id,number)
);
CREATE INDEX IF NOT EXISTS wb_research_queue ON wb_research_jobs(status,created_at);
CREATE INDEX IF NOT EXISTS wb_research_job_owner ON wb_research_jobs(owner_user_id,study_id);
CREATE TABLE IF NOT EXISTS wb_research_keys (
 owner_user_id TEXT NOT NULL, operation TEXT NOT NULL, key_hash TEXT NOT NULL,
 body_hash TEXT NOT NULL, target_id TEXT NOT NULL, study_id TEXT NOT NULL,
 PRIMARY KEY(owner_user_id,operation,key_hash)
);
CREATE TABLE IF NOT EXISTS wb_research_usage (
 job_id TEXT PRIMARY KEY, owner_user_id TEXT NOT NULL, study_id TEXT NOT NULL,
 day TEXT NOT NULL, accepted_at REAL NOT NULL, charged INTEGER NOT NULL DEFAULT 1,
 refunded INTEGER NOT NULL DEFAULT 0, outcome TEXT NOT NULL DEFAULT 'queued'
);
CREATE INDEX IF NOT EXISTS wb_research_usage_day ON wb_research_usage(owner_user_id,day);
CREATE TABLE IF NOT EXISTS wb_research_tombstones (
 kind TEXT NOT NULL, object_id TEXT NOT NULL, owner_user_id TEXT NOT NULL,
 study_id TEXT NOT NULL, deleted_at REAL NOT NULL, reason TEXT NOT NULL,
 PRIMARY KEY(kind,object_id)
);
CREATE TABLE IF NOT EXISTS wb_research_audit (
 sequence INTEGER PRIMARY KEY, actor_user_id TEXT NOT NULL, action TEXT NOT NULL,
 study_id TEXT, job_id TEXT, at REAL NOT NULL, result TEXT NOT NULL
);
"""
