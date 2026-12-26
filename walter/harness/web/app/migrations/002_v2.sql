-- Schema version 1 -> 2 (ARCHITECTURE.md sections 6.2 and 6.3): columns, all nullable, and six tables.
-- Statements only: the store runs this inside one BEGIN IMMEDIATE ... COMMIT and writes
-- PRAGMA user_version = 2 as the last statement before the COMMIT, so a failure leaves version 1.

ALTER TABLE turns ADD COLUMN trace_id TEXT;         -- 32 hex, made by the core when the turn starts (9.13)
ALTER TABLE turns ADD COLUMN swarm TEXT;            -- JSON: the request's swarm option, NULL for an ordinary turn
ALTER TABLE turns ADD COLUMN user_text TEXT;        -- what the user sent, until their message row is stored; then NULL
ALTER TABLE turns ADD COLUMN notes TEXT;            -- JSON: {"notices": [...], "hits": [...]} of the turn's notice and limit.hit events

ALTER TABLE runs ADD COLUMN selection TEXT;         -- JSON: the selection record (9.10); NULL for a version 1 row
ALTER TABLE runs ADD COLUMN timing TEXT;            -- JSON: {"queue_ms","model_ms","tool_ms","duration_ms"}
ALTER TABLE runs ADD COLUMN swarm_id TEXT;          -- the s_ id of the swarm the run is a member of
ALTER TABLE runs ADD COLUMN member TEXT;            -- the member's name in its swarm
ALTER TABLE runs ADD COLUMN round INTEGER;          -- the swarm round the run belongs to
ALTER TABLE runs ADD COLUMN after TEXT;             -- JSON list of run ids whose reports the run was given
ALTER TABLE runs ADD COLUMN max_steps INTEGER;      -- the step limit the run started with
ALTER TABLE runs ADD COLUMN taint TEXT;             -- JSON: the run's taint as last reported (run.started, then run.completed); store only

ALTER TABLE messages ADD COLUMN timing TEXT;        -- JSON: {"queue_ms","ttft_ms","duration_ms","attempts","completion_tps"}

ALTER TABLE tool_calls ADD COLUMN rule TEXT;        -- the policy rule of the decision (also for run and ask)
ALTER TABLE tool_calls ADD COLUMN timing TEXT;      -- JSON: {"queue_ms","approval_ms","exec_ms"}
ALTER TABLE tool_calls ADD COLUMN artifact TEXT;    -- JSON: {"file_id","name","version"} on an artifact_write call

CREATE TABLE swarms (
  id TEXT PRIMARY KEY, turn_id TEXT NOT NULL REFERENCES turns(id), user_id TEXT NOT NULL,
  run_id TEXT NOT NULL,               -- the root run that called the tool
  tool_call_id TEXT NOT NULL,         -- the k_ id of the swarm tool call
  name TEXT NOT NULL, pattern TEXT NOT NULL,
  spec TEXT NOT NULL,                 -- {"members": [{"name","role","count"}], "rounds_max", "runs_max"}
  status TEXT NOT NULL,               -- running | completed | limit | cancelled | failed | interrupted
  stop_reason TEXT, rounds INTEGER NOT NULL DEFAULT 0, runs INTEGER NOT NULL DEFAULT 0,
  verdict TEXT, tally TEXT,           -- panel and refine: the verdict and {"approve","reject","abstain","voters"}
  usage TEXT NOT NULL DEFAULT '{}', cost_usd REAL, started REAL NOT NULL, ended REAL);
CREATE INDEX swarms_turn ON swarms (turn_id);

CREATE TABLE files (
  id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id), user_id TEXT NOT NULL,
  origin TEXT NOT NULL CHECK (origin IN ('upload','artifact')),
  name TEXT NOT NULL,                 -- contracts.FILE_NAME_RE; never part of a path or a URL
  kind TEXT NOT NULL CHECK (kind IN ('markdown','text','json','csv','code','log')),
  classes TEXT NOT NULL DEFAULT '[]', -- data classes, the union over all versions; only ever joined
  version INTEGER NOT NULL DEFAULT 1, -- the current version
  state TEXT NOT NULL CHECK (state IN ('live','deleted')),
  created REAL NOT NULL, updated REAL NOT NULL, deleted REAL);
CREATE UNIQUE INDEX files_name ON files (conversation_id, name) WHERE state = 'live';
CREATE INDEX files_user ON files (user_id, state);

CREATE TABLE file_versions (
  file_id TEXT NOT NULL REFERENCES files(id), version INTEGER NOT NULL, user_id TEXT NOT NULL,
  turn_id TEXT, run_id TEXT, tool_call_id TEXT,      -- NULL for an upload
  bytes INTEGER NOT NULL, chars INTEGER NOT NULL, lines INTEGER NOT NULL, sha256 TEXT NOT NULL,
  classes TEXT NOT NULL DEFAULT '[]', -- what this version was stamped with when it was written
  origin TEXT,                        -- artifact: {"model","role","task_type","tools": [name]}; upload: NULL
  meta TEXT NOT NULL DEFAULT '{}',    -- {"hidden_chars": n, "defanged": n, "title": str}
  content TEXT,                       -- the text; NULL once the version is pruned or the file deleted
  created REAL NOT NULL, PRIMARY KEY (file_id, version));

CREATE TABLE turn_files (             -- what a turn was sent with
  turn_id TEXT NOT NULL REFERENCES turns(id), file_id TEXT NOT NULL REFERENCES files(id),
  version INTEGER NOT NULL, inline TEXT NOT NULL,    -- full | head | none
  info TEXT NOT NULL,                 -- the entry of files.attached as JSON, so a reload equals the event
  PRIMARY KEY (turn_id, file_id));

CREATE TABLE teams (                  -- a user's own swarm teams (9.11); never shared between users
  user_id TEXT NOT NULL, name TEXT NOT NULL,         -- name: contracts.TEAM_NAME_RE; on the wire `my.<name>`
  description TEXT NOT NULL DEFAULT '',              -- shown in the page only, never sent to a model
  spec TEXT NOT NULL,                 -- {"pattern","members": [{"name","role","count","lens"}],"rounds","quorum"}
  created REAL NOT NULL, updated REAL NOT NULL, PRIMARY KEY (user_id, name));

CREATE TABLE turn_events (            -- the journal (9.13): every non-delta event, without its text
  turn_id TEXT NOT NULL, seq INTEGER NOT NULL, ts REAL NOT NULL,
  user_id TEXT NOT NULL, conversation_id TEXT NOT NULL, type TEXT NOT NULL,
  body TEXT NOT NULL,                 -- contracts.journal_body(event) as JSON
  PRIMARY KEY (turn_id, seq));
CREATE INDEX turn_events_ts ON turn_events (ts);
