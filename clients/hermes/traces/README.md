# Hermes agent events for the trace store (optional)

`spark-trace-hook.py` is a Hermes Agent shell hook that records what the agent did (sessions, tool
calls, delegations, kanban tasks, model requests) in the trace store on Walter, index
`spark-agent-events`. The trace store itself, what it holds and how to search it:
[walter/traces/README.md](../../../walter/traces/README.md).

Nothing installs it for you: `clients/install.sh` does not touch it and it is off until the config
file below exists. It needs only Python 3 and the SSH access to Walter that `spark-model` already
uses.

## What is shipped

One document per hook event. Tested against Hermes Agent v0.21.6 hook payloads.

| Hermes event | `event_kind` | Recorded |
|---|---|---|
| `on_session_start`, `on_session_end`, `on_session_finalize`, `on_session_reset` | `session` | session id, profile, working directory, model, platform, outcome |
| `post_tool_call` | `tool` | tool name, **arguments** (`tool_input`), duration, `status` (`ok` or the error), error type and message, turn and tool call ids |
| `post_api_request` | `llm` | model, token usage as the agent saw it, duration (the full content of the call is in `spark-llm-calls`) |
| `subagent_start`, `subagent_stop` | `delegation` | parent session, child session, role, goal, summary, status |
| `kanban_task_*`, `on_kanban_worker_*` | `kanban` | board, task id, assignee, run id, summary, exit reason |

**Private content.** Tool arguments are file paths, shell commands, patches and search queries;
goals and summaries are project text. Each text field is cut at 8,000 characters. Tool **results**
are not recorded unless `SPARK_TRACES_TOOL_RESULT=1`. Set `SPARK_TRACES_TOOL_INPUT=0` to drop the
arguments too. The local spool holds the same content until it is shipped (mode 0600).

## The ingest path

```
Hermes --stdin JSON--> spark-trace-hook.py --append--> ~/.local/state/spark-traces/spool.ndjson
                              |  at most every 30 s, and at once after a session, delegation or kanban end
                              v
        detached "--flush":  ssh ${BACKEND_SSH_USER}@${BACKEND_LAN_IP}  curl --data-binary @- \
                                 http://${BACKEND_WG_IP}:7280/api/v1/spark-agent-events/ingest
```

Why SSH: Quickwit's API has no authentication and listens only on Walter's WireGuard address. The
workstation already has key-based SSH to Walter, so this path adds no listener, no credential and
nothing reachable from the internet, and whoever can write traces could already log in to Walter.
The alternative, an ingest endpoint on the edge with its own token, would put an
internet-reachable write path in front of the store; it was not built.

The hook itself never touches the network. It takes about 10 ms, prints nothing and always exits 0,
so it cannot block, change or fail a tool call. If Walter is unreachable the batch stays in the
spool directory and is retried by a later flush; batches older than 7 days are deleted; the spool is
capped at 50 MB, after which new events are dropped and counted.

## Install

1. Turn the trace store on first ([runbook](../../../docs/runbooks/traces-deploy.md)): the index must
   exist.
2. Write `~/.config/spark/traces.env` (mode 600). The values are the `site.env` values of the named
   keys:
   ```
   SPARK_TRACES_SSH=<BACKEND_SSH_USER>@<BACKEND_LAN_IP>
   SPARK_TRACES_URL=http://<BACKEND_WG_IP>:7280
   ```
   Optional keys and their defaults are listed at the top of `spark-trace-hook.py`.
3. Check the path end to end, before Hermes is involved:
   ```bash
   H=clients/hermes/traces/spark-trace-hook.py
   echo '{"hook_event_name":"on_session_start","session_id":"install-check","profile":"default","extra":{}}' | python3 $H
   python3 $H --flush && python3 $H --status      # expected: "shipped": 1, spool 0 bytes
   ```
4. Add the hooks to `~/.hermes/config.yaml`. Print the entries, with this checkout's absolute path:
   ```bash
   python3 $H --print-hooks
   ```
   Merge them under the existing `hooks:` key by hand: every event is a list, so **append** the entry
   where the event already has one (the agent judge's `post_tool_call`, `on_session_start` and
   `on_session_end` entries stay as they are). The entries carry `managed_by: spark-traces`; the
   judge's installer only rewrites entries marked `managed_by: agent-judge`
   ([contracts/hermes-profile.yaml](../../../contracts/hermes-profile.yaml)). For other Hermes
   profiles, repeat this in `~/.hermes/profiles/<name>/config.yaml`.
5. Hermes asks once per new hook command before it runs it. Approve it at the prompt of the next
   interactive `hermes` start. Non-interactive runs (gateway, cron, kanban workers) skip a hook that
   was never approved and log a warning, so start one interactive session first.

Keep the checkout where it is, or copy the script somewhere stable and print the hooks from there:
the command in `config.yaml` is an absolute path.

## Check and remove

```bash
python3 clients/hermes/traces/spark-trace-hook.py --status
# on Walter, or in the trace UI (index spark-agent-events):
curl -s "http://${BACKEND_WG_IP}:7280/api/v1/spark-agent-events/search?query=session_id:install-check"
```

Turn it off: delete `~/.config/spark/traces.env` (the hook then exits at once), or remove the
`managed_by: spark-traces` entries from `config.yaml`. Local leftovers: `~/.local/state/spark-traces`.

## Not covered

- Only Hermes. Claude Code, Codex and OpenCode have no shipper here; their gateway calls are in
  `spark-llm-calls` like everyone's.
- Events from a Hermes that runs on another machine need the same install there.
- The session id links the two indexes only loosely: `spark-llm-calls` has no Hermes session id
  field. Correlate by key alias and time.
