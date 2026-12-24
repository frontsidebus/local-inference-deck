-- The database of the web harness (ARCHITECTURE.md section 6.2). Owned by core; nobody else opens it.
-- Ids are <letter>_<16 hex>, times are Unix seconds, JSON columns hold UTF-8 JSON text.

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
  UNIQUE (conversation_id, client_id));
CREATE INDEX turns_user_started ON turns (user_id, started);

CREATE TABLE runs (
  id TEXT PRIMARY KEY, turn_id TEXT NOT NULL REFERENCES turns(id), user_id TEXT NOT NULL,
  parent_run_id TEXT, role TEXT NOT NULL CHECK (role IN ('root','worker')),
  task_type TEXT, goal TEXT,
  delegate_call_id TEXT,              -- worker: the k_ id of the delegate tool call that started it
  model_requested TEXT NOT NULL, model_answered TEXT, fallback INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL, reason TEXT, steps INTEGER NOT NULL DEFAULT 0,
  usage TEXT NOT NULL DEFAULT '{}', cost_usd REAL, started REAL NOT NULL, ended REAL);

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
  finish_reason TEXT, usage TEXT, cost_usd REAL, created REAL NOT NULL);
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
  duration_ms INTEGER, started REAL NOT NULL, ended REAL);

CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_by TEXT, updated REAL NOT NULL);

CREATE TABLE audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL);
