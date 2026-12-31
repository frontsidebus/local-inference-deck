# The log reader: architecture

Attackers write part of every security log: user names, commands, web addresses, request bodies. Some of that text is
aimed at the AI that will read it. The log reader lets a chat answer questions about such logs while **no chat,
worker or team ever receives text from a log**.

- One restricted model reads a sample of the events, taken from the whole time range, and fills in a form.
- Code counts, over the whole time range, what a few fixed queries match.
- Code checks every value from both, and only checked values reach the chat.

It is optional and off by default (`logs.reader_only`). This file describes the design; for how to use it see the
[README](README.md#the-log-reader), and to install it the
[runbook](../../docs/runbooks/harness-deploy.md#9-the-log-reader-optional). Section numbers are those of
[ARCHITECTURE.md](ARCHITECTURE.md).

## Data flow

![Data flow of the log reader: raw log text reaches only the reader model and harness code; the chat model gets checked values; the person sees everything on the page](log-reader-dataflow.svg)

## One question, step by step

1. **The chat model calls `ask_reader`** with a log, a question, a length in hours and, if needed, when the range
   ended. It cannot name fields or write a query.
2. **The harness fixes the scope:** the log, the time range, the fields and the page size, from the log source.
3. **The harness counts.** It runs the operator's queries for that log over the whole range. No model is involved.
4. **The reader searches.** It writes the queries; the harness adds the fixed scope to each. It opens at most
   `limits.events` events (100 in the example). A search with more matches than a page gets some from every part of
   the time range ([The sample](#the-sample)).
5. **The reader fills in a form:** for each group of events a category, a severity and a note.
6. **Code checks** the form and the counts. Categories and severities must be in the profile. Addresses, times, ports
   and hashes are parsed and written anew. Anything else is dropped.
7. **The chat model gets one JSON report** and answers.

## Who sees what

| | Chat model | Reader model | Person, on the page | Harness log |
|---|---|---|---|---|
| Raw events | no | the sample it opened | yes, in the reader's run | no |
| The reader's queries, notes, summary | no | its own | yes | no |
| What the sample covers: number, times | yes | no | yes, in the `ask_reader` result | no |
| Counts | yes | no | yes, in the `ask_reader` result | no |
| Categories, severities, checked values | yes | its own form | yes | no |
| Error text of the log server | no | no | no | no |

The report still has the data class `hostile`: attackers choose the addresses in it. So the conversation is
tainted, and neither a frontier model (unless `privacy.hostile_to_frontier`) nor a `trusted_input_only` model is
offered the tool.

## Parts

| Part | Where | Job |
|---|---|---|
| Closed connection | `web/app/tools/__init__.py` | Hides the log connection from every run and refuses calls to it. `read_log` is the one way in |
| `AskReader` | `web/app/engine/logreader.py` | The tool: who may use it, its arguments, the reader's run, the report |
| `_LogServer` | the same file | Every call to the log server, of all readers together, at one pace |
| `_Counting` | the same file | The operator's counts |
| `_Search` | the same file | One query of the reader: its pages, taken from every part of the time range |
| `_Reading` | the same file | The reader's model calls and searches, what the sample covers, and the events that show it all on the page |
| Glovebox | a wheel, pinned by SHA-256 | Drives the reader, checks the form, builds the safe report. A separate package, not published yet |
| Log source | `/srv/harness/config/log-source` | The operator's `source.toml` and one profile per log. Example: [log-source.example/](log-source.example/) |

The reader is an ordinary worker run (`log-reader`): slots, limits, usage and the stop button apply. Its model reads
attacker text, so it must be local, able to call tools and not `trusted_input_only`. Nothing stands in for it.

## The sample

Log servers answer newest first. On a busy log, 100 events are then the last few minutes of a day, and the reader never
sees an attack at noon. So the harness decides where in the time range the events come from; the reader writes only the
query.

- **A search whose matches fit on one page** gets all of them, with one call.
- **A search with more** is divided into `limits.parts` equal parts of the time range (6 in the example: four hours each
  for a day). A page takes one event from each part in turn, the newest of the part first, until it is full.
- **A part with few matches leaves its places to the others**, so a short burst still fills the page.
- **The next page** goes on in every part where the last one ended. No event comes twice, and none is skipped.

The reader is told that one page already spans the range, and to give each part of the question its own query before it
asks for a second page. That is advice to a model: now and then it still pages through one kind of event, and `totals`
in the report shows it. So choose `limits.page` small enough that `page` × `searches` fits in `events`. Otherwise the
first pages use up all events and the last searches get nothing.

The report says what the opened events cover. All of it is computed by code, from times that passed the check:

```json
{"report_covers": "only the events the reader opened. Where more matched, they are a sample: …",
 "sample": {"events": 100, "oldest": "2026-12-01T01:12:09Z", "newest": "2026-12-01T23:59:41Z",
   "events_in_each_part_of_the_range": [17, 16, 17, 17, 16, 17]}}
```

The first number is the oldest part. It is still a sample: within a part it holds the newest matches of the reader's
queries, not a random choice, and a busy address can fill it. Totals come from the counts.

`limits.parts = 1` gives the newest events only. Each part is one more call to the log server per query, at the common
pace: with 6 parts and 100 calls a minute, about 4 seconds for a query with many matches.

## Counts

A sample misleads when a log is busy: 100 events can all be of one address. The counts cover every event.

**Why the queries are the operator's.** The reader has read attacker text, so a query it writes could be steered,
and a number under a wrong name is a wrong fact. A fixed query with a fixed name always means the same.

```toml
[counts]
tool = "facets"
top = 10

[logs.ssh.counts]
successful_logins = { query = "type:login_success", by = ["src_ip"] }
```

`by` names checked fields of the log's profile, never a time. What the chat model gets:

```json
{"counts_cover": "every event of the time range that the count's fixed query matches; other = not listed by value",
 "counts": {"successful_logins": {"total": 44,
   "timeline": {"from": "2026-12-01T10:00:00Z", "step_minutes": 60, "counts": [12, 0, 32]},
   "by": {"src_ip": {"listed": {"203.0.113.7": 30, "203.0.113.9": 10}, "other": 4}}}},
 "failed_counts": []}
```

- **`listed`** holds the most frequent values that passed the check, at most `top`.
- **`other`** is the rest of the total: values past the top, events without the field, and values that failed the
  check. An attacker's text in such a field becomes a number here.
- **`timeline`** has at most 25 steps. The first and last can be cut short by the range.
- **A total of 0** is only as good as the log: first check that the log records such events at all.
- **`failed_counts`** names what could not be counted. A failed count is never shown as zero.
- The counts do not depend on the question. The reader does not get them.

**What the log server must offer.** The search tool answers newest first, with the total of the range it was asked for
(without a total there is no division into parts) and, if wanted, a histogram
`{"interval_s": 900, "buckets": [{"t": <Unix seconds>, "count": 12}]}`. The counting tool takes the search's scope
arguments, the field list and `size`, and answers `{"facets": {"<field>": {"values": [{"value": "…", "count": 12}]}}}`.
Without `[counts]`, or for a log without a counts table, there are no counts and everything else works.

## When something fails

| What | Result |
|---|---|
| `source.toml`, a profile or the wheel is missing or wrong | No `ask_reader`, and **all** external connections closed. Admin, Routing names the problem |
| A count fails or takes too long | It is listed in `failed_counts`; the reader still reads |
| Every search fails | An error that says it says nothing about the logs, never "nothing found" |
| The reader gives no usable form | The same error. The counts are not returned either: ask again |
| The person presses stop | Counting or reading ends, and so does the turn |

## Bounds

| Bound | Value |
|---|---|
| Events one question opens, searches, longest range | `limits.events`, `limits.searches`, `limits.hours` |
| Parts of the time range a page is taken from | `limits.parts`, default 6, at most 24 |
| Calls to the log server, all readers together | `limits.calls_per_minute`, default 100, evenly spaced |
| Counts per log, fields per count, values per field | 8, 4, `counts.top` (at most 20) |
| Calls per count | two: one for the total and the timeline, one for the values |
| Time for all counts of a question | 30 seconds |
| Questions per turn | the turn's delegation limit |

The counts do not use up the turn's tool calls, because no model decides them. Each search of the reader uses one,
whatever the number of parts.

## What it does not do

- **It does not make the reader immune.** A planted line can still lead it to a wrong category or severity. The rules
  of the profile catch some of that and appear as `rule_disagreements`.
- **It does not read everything.** An event that no count covers and the sample missed is not in the report.
- **Attackers influence the counts by what they do.** Many addresses with many events can push another one out of the
  top. It is then in `other`.
- **Pasted text is not covered**, and a conversation that already holds log text keeps it.
- **It cannot say which command was typed.** That is the point: open the reader's run to see it.

## Tests

| File | What it shows |
|---|---|
| `tests/engine/test_engine_logreader.py` | A marker in every field an attacker can write, and in every word of the reader, never reaches another model; the sample, counts, failures, pace, limits, stop, wrong log sources |
| `tests/tools/test_tools_logreader.py` | The connection is closed for every run |

They run with a small stand-in for Glovebox, and a second time with the real one when `GLOVEBOX_DIR` names a
directory that holds the pinned wheel. CI doesn't have the wheel, so it runs only the stand-in: run them with the real
one before a change to the log reader is merged.
