-- A version 1 database of the web harness, as text (ARCHITECTURE.md 6.3, 15.3 and step A3.16): the schema
-- of web/app/migrations/001_v1.sql and two conversations of the user alice, each holding one of the two
-- version 1 golden transcripts as version 1 stored it. demo/prepare.py turns it into the harness.db the demo
-- starts on, so every run of the demo is also a run of the migration.
BEGIN TRANSACTION;
CREATE TABLE audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL);
INSERT INTO "audit" VALUES(1,1797976800.0,'alice','settings.set','{"key":"limits.steps","value":12}');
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
INSERT INTO "conversations" VALUES('c_0001000000000001','alice','Version 1: log retention','single','coder','native','{}','["external"]',5,1797976800.0,1797976800.0,NULL);
INSERT INTO "conversations" VALUES('c_0001000000000002','alice','Version 1: an orchestrated turn','orchestrator','frontier/claude-fable-5-2','native','{}','["external","internal"]',12,1797976860.0,1797976860.0,NULL);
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
INSERT INTO "messages" VALUES('m_a000000000000001','c_0001000000000001','t_0001000000000001','r_a000000000000001','alice',1,'user',NULL,NULL,'What does the handbook say about log retention?','',1,0,NULL,'{"prompt_tokens":0,"completion_tokens":0,"cached_tokens":0,"reasoning_tokens":0}',NULL,1797976800.0);
INSERT INTO "messages" VALUES('m_a000000000000002','c_0001000000000001','t_0001000000000001','r_a000000000000001','alice',2,'assistant','coder',NULL,'','The handbook is on the docs server. I will search it.',0,0,'tool_calls','{"prompt_tokens":412,"completion_tokens":58,"cached_tokens":0,"reasoning_tokens":31}',0.0,1797976800.0);
INSERT INTO "messages" VALUES('m_a000000000000003','c_0001000000000001','t_0001000000000001','r_a000000000000001','alice',4,'assistant','coder',NULL,'The handbook says container logs are kept for 14 days and traces for 90 days.','',1,0,'stop','{"prompt_tokens":506,"completion_tokens":24,"cached_tokens":0,"reasoning_tokens":0}',0.0,1797976800.0);
INSERT INTO "messages" VALUES('m_b000000000000001','c_0001000000000002','t_0001000000000002','r_b000000000000000','alice',1,'user',NULL,NULL,'How is the stack doing right now, and is there a newer llama.cpp release?','',1,0,NULL,'{"prompt_tokens":0,"completion_tokens":0,"cached_tokens":0,"reasoning_tokens":0}',NULL,1797976860.0);
INSERT INTO "messages" VALUES('m_b000000000000002','c_0001000000000002','t_0001000000000002','r_b000000000000000','alice',2,'assistant','frontier/claude-fable-5-2',NULL,'I will check the stack and look up the release in parallel.','',0,0,'tool_calls','{"prompt_tokens":1840,"completion_tokens":212,"cached_tokens":0,"reasoning_tokens":0}',0.0232,1797976860.0);
INSERT INTO "messages" VALUES('m_b000000000000003','c_0001000000000002','t_0001000000000002','r_b000000000000001','alice',5,'assistant','coder',NULL,'','A snapshot answers this.',0,0,'tool_calls','{"prompt_tokens":620,"completion_tokens":44,"cached_tokens":0,"reasoning_tokens":22}',0.0,1797976860.0);
INSERT INTO "messages" VALUES('m_b000000000000005','c_0001000000000002','t_0001000000000002','r_b000000000000002','alice',7,'assistant','coder-fast',NULL,'','',0,0,'tool_calls','{"prompt_tokens":540,"completion_tokens":30,"cached_tokens":0,"reasoning_tokens":0}',0.0,1797976860.0);
INSERT INTO "messages" VALUES('m_b000000000000004','c_0001000000000002','t_0001000000000002','r_b000000000000001','alice',9,'assistant','coder',NULL,'No alerts are firing. GPU 0 is at 41 % and coder is loaded.','',0,0,'stop','{"prompt_tokens":790,"completion_tokens":26,"cached_tokens":0,"reasoning_tokens":0}',0.0,1797976860.0);
INSERT INTO "messages" VALUES('m_b000000000000006','c_0001000000000002','t_0001000000000002','r_b000000000000002','alice',10,'assistant','coder-fast',NULL,'The newest release listed is b9999, published on 2026-12-20 (https://example.com/llama.cpp/releases).','',0,0,'stop','{"prompt_tokens":700,"completion_tokens":38,"cached_tokens":0,"reasoning_tokens":0}',0.0,1797976860.0);
INSERT INTO "messages" VALUES('m_b000000000000007','c_0001000000000002','t_0001000000000002','r_b000000000000000','alice',11,'assistant','frontier/claude-fable-5-2',NULL,'The stack is healthy: no alerts, GPU 0 at 41 %, coder loaded. The newest llama.cpp release is b9999 from 2026-12-20.','',1,0,'stop','{"prompt_tokens":2260,"completion_tokens":96,"cached_tokens":0,"reasoning_tokens":0}',0.02192,1797976860.0);
CREATE TABLE runs (
  id TEXT PRIMARY KEY, turn_id TEXT NOT NULL REFERENCES turns(id), user_id TEXT NOT NULL,
  parent_run_id TEXT, role TEXT NOT NULL CHECK (role IN ('root','worker')),
  task_type TEXT, goal TEXT,
  delegate_call_id TEXT,              -- worker: the k_ id of the delegate tool call that started it
  model_requested TEXT NOT NULL, model_answered TEXT, fallback INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL, reason TEXT, steps INTEGER NOT NULL DEFAULT 0,
  usage TEXT NOT NULL DEFAULT '{}', cost_usd REAL, started REAL NOT NULL, ended REAL);
INSERT INTO "runs" VALUES('r_a000000000000001','t_0001000000000001','alice',NULL,'root',NULL,NULL,NULL,'coder','coder',0,'completed',NULL,2,'{"prompt_tokens":918,"completion_tokens":82,"cached_tokens":0,"reasoning_tokens":31}',0.0,1797976800.0,1797976800.0);
INSERT INTO "runs" VALUES('r_b000000000000000','t_0001000000000002','alice',NULL,'root',NULL,NULL,NULL,'frontier/claude-fable-5-2','frontier/claude-fable-5-2',0,'completed',NULL,2,'{"prompt_tokens":4100,"completion_tokens":308,"cached_tokens":0,"reasoning_tokens":0}',0.04512,1797976860.0,1797976860.0);
INSERT INTO "runs" VALUES('r_b000000000000001','t_0001000000000002','alice','r_b000000000000000','worker','logs','Report the current health of the stack: firing alerts, GPU state, loaded models.','k_b000000000000001','coder','coder',0,'completed',NULL,2,'{"prompt_tokens":1410,"completion_tokens":70,"cached_tokens":0,"reasoning_tokens":22}',0.0,1797976860.0,1797976860.0);
INSERT INTO "runs" VALUES('r_b000000000000002','t_0001000000000002','alice','r_b000000000000000','worker','research','Find the newest llama.cpp release and its date. Give the source URL.','k_b000000000000002','coder-fast','coder-fast',0,'completed',NULL,2,'{"prompt_tokens":1240,"completion_tokens":68,"cached_tokens":0,"reasoning_tokens":0}',0.0,1797976860.0,1797976860.0);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_by TEXT, updated REAL NOT NULL);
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
INSERT INTO "tool_calls" VALUES('k_a000000000000001','c_0001000000000001','t_0001000000000001','r_a000000000000001','alice',3,'call_0001','docs__search','docs','{"query": "log retention"}','ask','ok','external','Handbook, section 4: container logs are kept for 14 days, traces for 90 days.',77,0,NULL,'{"decision":"allow","by":"alice"}',NULL,184,1797976800.0,1797976800.0);
INSERT INTO "tool_calls" VALUES('k_b000000000000001','c_0001000000000002','t_0001000000000002','r_b000000000000000','alice',3,'toolu_01','delegate',NULL,'{"task_type": "logs", "goal": "Report the current health of the stack: firing alerts, GPU state, loaded models."}','run','ok','internal','No alerts are firing. GPU 0 is at 41 % and coder is loaded.
[worker: model=coder steps=2 tools=telemetry__telemetry_snapshot status=completed]',142,0,NULL,NULL,'r_b000000000000001',3900,1797976860.0,1797976860.0);
INSERT INTO "tool_calls" VALUES('k_b000000000000002','c_0001000000000002','t_0001000000000002','r_b000000000000000','alice',4,'toolu_02','delegate',NULL,'{"task_type": "research", "goal": "Find the newest llama.cpp release and its date. Give the source URL."}','run','ok','external','The newest release listed is b9999, published on 2026-12-20 (https://example.com/llama.cpp/releases).
[worker: model=coder-fast steps=2 tools=web_search status=completed]',170,0,NULL,NULL,'r_b000000000000002',5200,1797976860.0,1797976860.0);
INSERT INTO "tool_calls" VALUES('k_b000000000000003','c_0001000000000002','t_0001000000000002','r_b000000000000001','alice',6,'call_a1','telemetry__telemetry_snapshot','telemetry','{"sections": ["status", "alerts", "gpus", "models"]}','run','ok','internal','{"status":"ok","alerts":[],"gpus":[{"index":0,"util_percent":41}],"models":["coder"]}',85,0,NULL,NULL,NULL,96,1797976860.0,1797976860.0);
INSERT INTO "tool_calls" VALUES('k_b000000000000004','c_0001000000000002','t_0001000000000002','r_b000000000000002','alice',8,'call_b1','web_search',NULL,'{"query": "llama.cpp latest release"}','run','ok','external','1. llama.cpp releases - https://example.com/llama.cpp/releases - b9999, published 2026-12-20',92,0,NULL,NULL,NULL,640,1797976860.0,1797976860.0);
CREATE TABLE turns (
  id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(id), user_id TEXT NOT NULL,
  client_id TEXT,                     -- idempotency key from the browser
  mode TEXT NOT NULL, model TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('running','completed','failed','cancelled','limit','interrupted')),
  reason TEXT, usage TEXT NOT NULL DEFAULT '{}', cost_usd REAL, cost_known INTEGER NOT NULL DEFAULT 1,
  fallback INTEGER NOT NULL DEFAULT 0, started REAL NOT NULL, ended REAL,
  UNIQUE (conversation_id, client_id));
INSERT INTO "turns" VALUES('t_0001000000000001','c_0001000000000001','alice','old','single','coder','completed',NULL,'{"prompt_tokens":918,"completion_tokens":82,"cached_tokens":0,"reasoning_tokens":31}',0.0,1,0,1797976800.0,1797976800.0);
INSERT INTO "turns" VALUES('t_0001000000000002','c_0001000000000002','alice','old','orchestrator','frontier/claude-fable-5-2','completed',NULL,'{"prompt_tokens":6750,"completion_tokens":446,"cached_tokens":0,"reasoning_tokens":22}',0.04512,1,0,1797976860.0,1797976860.0);
CREATE TABLE users (
  user_id TEXT PRIMARY KEY, email TEXT, display TEXT, first_seen REAL NOT NULL, last_seen REAL NOT NULL);
INSERT INTO "users" VALUES('alice','alice@example.com','alice',1797976800.0,1797976920.0);
INSERT INTO "users" VALUES('demo',NULL,'demo',1797976800.0,1797976920.0);
CREATE INDEX conversations_user ON conversations (user_id, deleted, updated DESC);
CREATE INDEX turns_user_started ON turns (user_id, started);
CREATE INDEX messages_conv ON messages (conversation_id, seq);
COMMIT;
PRAGMA user_version = 1;
