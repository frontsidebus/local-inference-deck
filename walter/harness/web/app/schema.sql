-- The database of the web harness (ARCHITECTURE.md section 6.2), schema version 2, complete.
-- Owned by core; nobody else opens it. Ids are <letter>_<16 hex>, times are Unix seconds, JSON columns
-- hold UTF-8 JSON text. A new file is made from this script; a version 1 file gets here through
-- migrations/002_v2.sql, and a test holds the two ways equal. Statements only: the store opens the
-- transaction and writes PRAGMA user_version (section 6.3).

CREATE TABLE users (
  user_id TEXT PRIMARY KEY, email TEXT, display TEXT, first_seen REAL NOT NULL, last_seen REAL NOT NULL);

CREATE TABLE conversations (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT 'New chat',
  mode TEXT NOT NULL CHECK (mode IN ('single','orchestrator')),
  model TEXT NOT NULL,                -- single: the model; orchestrator: the orchestrator model
  backend TEXT NOT NULL DEFAULT 'native',
  options TEXT NOT NULL DEFAULT '{}', -- {"web": bool, "servers": [slug, ...]}; servers = onboarded servers opted in
  taint TEXT NOT NULL DEFAULT '[]',   -- data classes that have entered the history, e.g. ["private"]
  next_seq INTEGER NOT NULL DEFAULT 1,
  created REAL NOT NULL, updated REAL NOT NULL, deleted REAL);
CREATE INDEX conversations_user ON conversations (user_id, deleted, updated DESC);

CREATE TABLE turns (
  id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id), user_id TEXT NOT NULL,
  client_id TEXT,                     -- idempotency key from the browser
  mode TEXT NOT NULL, model TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('running','completed','failed','cancelled','limit','interrupted')),
  reason TEXT, usage TEXT NOT NULL DEFAULT '{}', cost_usd REAL, cost_known INTEGER NOT NULL DEFAULT 1,
  fallback INTEGER NOT NULL DEFAULT 0, started REAL NOT NULL, ended REAL,
  -- version 2 (NULL in a row that version 1 wrote)
  trace_id TEXT,                      -- 32 hex, made by the core when the turn starts (9.13)
  swarm TEXT,                         -- JSON: the request's swarm option, NULL for an ordinary turn
  user_text TEXT,                     -- what the user sent, until their message row is stored; then NULL
  notes TEXT,                         -- JSON: {"notices": [...], "hits": [...]} of the turn's notice and limit.hit events
  UNIQUE (conversation_id, client_id));
CREATE INDEX turns_user_started ON turns (user_id, started);

CREATE TABLE runs (
  id TEXT PRIMARY KEY, turn_id TEXT NOT NULL REFERENCES turns(id), user_id TEXT NOT NULL,
  parent_run_id TEXT, role TEXT NOT NULL CHECK (role IN ('root','worker')),
  task_type TEXT, goal TEXT,
  delegate_call_id TEXT,              -- worker: the k_ id of the delegate tool call that started it
  model_requested TEXT NOT NULL, model_answered TEXT, fallback INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL, reason TEXT, steps INTEGER NOT NULL DEFAULT 0,
  usage TEXT NOT NULL DEFAULT '{}', cost_usd REAL, started REAL NOT NULL, ended REAL,
  -- version 2 (NULL in a row that version 1 wrote)
  selection TEXT,                     -- JSON: the selection record (9.10); NULL for a version 1 row
  timing TEXT,                        -- JSON: {"queue_ms","model_ms","tool_ms","duration_ms"}
  swarm_id TEXT,                      -- the s_ id of the swarm the run is a member of
  member TEXT,                        -- the member's name in its swarm
  round INTEGER,                      -- the swarm round the run belongs to
  after TEXT,                         -- JSON list of run ids whose reports the run was given
  max_steps INTEGER,                  -- the step limit the run started with
  taint TEXT);                        -- JSON: the run's taint as last reported (run.started, then run.completed); store only

CREATE TABLE messages (
  id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, turn_id TEXT NOT NULL, run_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  seq INTEGER NOT NULL,               -- order within the conversation, shared with tool_calls.seq
  role TEXT NOT NULL CHECK (role IN ('user','assistant')),
  model TEXT,                         -- the model that ANSWERED (after a breaker fallback: the local one)
  fallback_from TEXT,                 -- the frontier model that was asked, when the breaker answered
  text TEXT NOT NULL DEFAULT '',
  reasoning TEXT NOT NULL DEFAULT '', -- display only, never sent to a model
  replay INTEGER NOT NULL DEFAULT 0,  -- 1: part of the history of later turns
  synthetic INTEGER NOT NULL DEFAULT 0,
  finish_reason TEXT, usage TEXT, cost_usd REAL, created REAL NOT NULL,
  -- version 2 (NULL in a row that version 1 wrote)
  timing TEXT);                       -- JSON: {"queue_ms","ttft_ms","duration_ms","attempts","completion_tps"}
CREATE INDEX messages_conv ON messages (conversation_id, seq);

CREATE TABLE tool_calls (
  id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, turn_id TEXT NOT NULL, run_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  seq INTEGER NOT NULL,               -- shared counter with messages.seq
  call_id TEXT NOT NULL,              -- the model's tool_call id, verbatim (can be long)
  name TEXT NOT NULL, server TEXT, arguments TEXT NOT NULL,
  decision TEXT NOT NULL,             -- run | ask | deny, as decided before the call
  status TEXT NOT NULL CHECK (status IN ('running','ok','error','denied','timeout','cancelled')),
  data_class TEXT, result TEXT, result_chars INTEGER, truncated INTEGER NOT NULL DEFAULT 0,
  error TEXT,                         -- null | {"code","message"}
  approval TEXT,                      -- null | {"decision","by"}
  child_run_id TEXT,                  -- delegate calls: the worker run
  duration_ms INTEGER, started REAL NOT NULL, ended REAL,
  -- version 2 (NULL in a row that version 1 wrote)
  rule TEXT,                          -- the policy rule of the decision (also for run and ask)
  timing TEXT,                        -- JSON: {"queue_ms","approval_ms","exec_ms"}
  artifact TEXT);                     -- JSON: {"file_id","name","version"} on an artifact_write call

CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_by TEXT, updated REAL NOT NULL);

CREATE TABLE audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL);

-- --- version 2 tables ---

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
