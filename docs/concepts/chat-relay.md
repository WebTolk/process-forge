# Chat Relay

Chat relay keeps the complete received message body after secret redaction in the project's selected SQLite database. The default is `.pf/data/pf.sqlite3`. The `history_records` table uses `kind='chat'`, the exact session ID in `stream` and a session-local `position`. Explicit exports can include the text. An event or outbox payload carries metadata by default.

Both historical transcript filenames are supported by the offline history migration. It preserves any truncation marker written by earlier releases. [Journal migration](hook-journal-sqlite.md)

Each record is one `schemas/chat-message.schema.json` object. Participants can be
human operators, orchestrator agents, regular agents, subagents, or tools.

## Recording

```bash
python bin/pf.py chat-record --project-root <project-root> --session-id session-demo --participant operator --role user --content "Start"
```

`chat-record` commits the transcript record and emits `chat.message.recorded`.

Automatic capture is deliberately narrower than the generic transcript model:
the current Codex adapter records `UserPromptSubmit` user prompts and the
`last_assistant_message` supplied by `Stop`, `SubagentStop` or `SessionEnd`,
subject to valid project/session binding and enabled hook collection. PF-owned
codex-exec worker input summaries and collectible expected reports use explicit
provenance checks. Host hook registration and available provider fields limit
capture: interim streaming output and a complete conversation are not guaranteed.
See [hooks and events](hooks-events.md).

By default, the emitted event contains:

- message id
- participant metadata
- role
- `content_hash`
- redaction state
- local `content_ref`

It does not include full content unless `--include-content` is passed.

## Export

```bash
python bin/pf.py chat-export --project-root <project-root> --session-id session-demo --target wtaicc --outbox
```

`chat-export` writes a file-only payload under:

```text
.pf/runtime/hooks/outbox/wtaicc/
```

Default export mode is `metadata_only`. Full redacted content requires
`--include-content`.

## Privacy

Chat relay redacts secret-like values before storing private history in the
selected project SQLite database. Include that database in project backups.
Network delivery is disabled by default.

Raw provider payloads are stored separately in the private project Raw Hook
Journal. A project event/outbox payload must not contain a full raw body.

Recommended assignment-level options:

```yaml
chat_capture:
  enabled: false
  include_content: false
  max_message_chars: 20000
  redact_patterns:
    - secret_like
    - api_key_like
    - password_like
  allow_private_paths: false
  send_to_outbox: true
```
