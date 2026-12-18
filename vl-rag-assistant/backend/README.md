# Assistant API

The [local setup](../../README.md#local-development) runs FastAPI on port 8000.
The API serves the public chat widget, the staff workspace, and two knowledge
libraries. [Azure deployment](../../docs/azure-github-actions.md) covers the
production workflow.

## Staff application home

`/apps` authenticates staff with `STAFF_PORTAL_PASSWORD`, falling back to
`KNOWLEDGE_ADMIN_TOKEN` when unset. The HttpOnly session cookie expires after
20 hours. SQLite stores a hash of the session token, its expiry, and a
credential version. Signing out revokes the session. Changing the password
invalidates existing sessions. Production requires HTTPS and same-origin
requests for browser changes.

| Tool | Route | Access |
| --- | --- | --- |
| Website Inquiries | `/admin/inquiries` | Staff session |
| Chat Analytics | `/admin/chat-analytics` | Staff session |
| Internal AI Assistant | `/internal` | Staff session |
| Public knowledge library | `/admin/knowledge` | `KNOWLEDGE_ADMIN_TOKEN` |
| Employee knowledge library | `/admin/internal/knowledge` | `INTERNAL_KNOWLEDGE_ADMIN_TOKEN` |
| Note Tracker | `NOTE_TRACKER_URL` | Separate sign-in |

The workspace refreshes inquiry and Note Tracker counts every 30 seconds.
Note Tracker supplies a pending count through `GET /api/notes?summary=followups`.
The backend uses `NOTE_TRACKER_API_USERNAME` and `NOTE_TRACKER_API_PASSWORD`
for Basic authentication. An optional `NOTE_TRACKER_COUNTS_URL` must stay on
the Note Tracker host. Only the count reaches the workspace.

## Conversation context

`POST /chat` accepts the current `message`, an optional `session_id`, and
completed turns in `history`, oldest first. History supports up to 60 messages
and 60,000 characters. The client associates each conversation with the
`knowledge_version` from `GET /knowledge/version`. A missing or stale version
discards the supplied history and sets `history_reset` in the response.

The public widget shares the active session across tabs. It pauses after
30 minutes of inactivity and clears local history after 24 hours. Knowledge
updates reset the model context while keeping previous answers visible for
reference. Clearing a chat removes local drafts and leaves submitted inquiries
with the clinic.

## Contact follow-up

The public assistant evaluates contact requests independently of the
`show_booking` button and educational follow-up questions. All three can
appear in the same answer.

| Visitor intent | Effect on `request_contact` |
| --- | --- |
| Pricing, a quote, a callback, or a concrete personal treatment plan | Immediate invitation |
| Acceptance of a human follow-up offer | Immediate invitation when the preceding reply includes the offer and `follow_up_offered` is true |
| Three consecutive questions about one treatment | Invitation on the third question, including contextual requests for more information |
| Explicit refusal | Suppressed until the visitor requests contact again |
| Possible complications or urgent concerns | Suppressed for the message |
| Employee chat, dismissed form, or submitted form | No automatic invitation |

The policy applies across treatments and languages. A topic change,
ambiguous reference, multiple treatments, or a non-question breaks the
sequence. If intent classification fails, chat continues without an automatic
invitation.

`POST /follow-ups` requires a name, an email address or phone number, and
explicit consent. It saves contact details, the session ID, a summary, and
submission and consent timestamps. If summarization fails, a limited extract
of visitor questions replaces the summary. A repeated session ID preserves
the original submission. The full transcript stays out of the database.

### Website inquiry board

`FOLLOW_UP_DB_PATH` defaults to `vl-rag-assistant/data/follow-ups.sqlite3`.
Hosted instances need a persistent volume for this file, which also stores
staff sessions and the notification queue.

New inquiries enter **To Do**. Moving an inquiry to **Done** records its
completion time. Reopening it preserves the contact details and summary.
Status versions prevent stale updates from another browser tab.

| Endpoint | Authorization |
| --- | --- |
| `GET /admin/inquiries/items` | Staff session or public administrator bearer token |
| `PATCH /admin/inquiries/status` | Staff session or public administrator bearer token |
| `GET /admin/follow-ups` | Public administrator bearer token |

### Website inquiry email notifications

The backend queues the notification in the same SQLite transaction as the
inquiry. Delivery requires `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD`, and a
nonempty `INQUIRY_NOTIFICATION_TO`. With delivery disabled, saved notifications
remain queued.

- `SMTP_PORT` defaults to 587. `SMTP_SECURE=true` selects implicit TLS and
  `false` selects STARTTLS.
- `INQUIRY_NOTIFICATION_FROM` defaults to `SMTP_USER`. The visitor's email,
  when supplied, becomes the reply address.
- `INQUIRY_NOTIFICATION_TO` and `INQUIRY_NOTIFICATION_CC` set the recipients.
  Messages include contact details, the summary, and a staff link to
  `INQUIRY_BOARD_URL`, an HTTPS URL ending in `/admin/inquiries`.

The worker polls every 30 seconds and retries failures with increasing delays
up to one hour. A retry after partial delivery can duplicate an email.

## Chat Analytics

The staff report covers 7 days, 30 days, or a custom range within the last
365 Vancouver calendar days. `GET /admin/chat-analytics/report` accepts
`start`, `end`, and an optional `treatment` key for the topic breakdown.

A successful public chat request with a UUIDv4 `analytics_id` counts once
per recognized treatment in the message. The model classifies questions
against published treatment pages and fixed topics. Each distinct topic
counts once per treatment per message. For example, a visitor asking how
many BBL sessions they need for specific skin concerns adds one BBL question
and one count each for sessions and suitability. Comparisons can count for
multiple treatments. The report counts distinct conversations per treatment
and per topic across the selected range. Employee chats are excluded.

Daily records contain a treatment key and name, sorted comma-separated topic codes, count, and a
hash of the independent analytics ID. The analytics store excludes chat text
and contact details. Cleanup runs at startup and at Vancouver midnight.

Development defaults to `chat-analytics.sqlite3` beside the follow-up database.
`CHAT_ANALYTICS_DB_PATH` overrides the file path. A configured
`CHAT_ANALYTICS_DOCUMENTDB_URI` selects DocumentDB in development.

### Azure DocumentDB for Chat Analytics

Production requires `CHAT_ANALYTICS_DOCUMENTDB_URI`. The backend connects to
`chat_analytics.treatment_questions` with TLS certificate and hostname
verification and `retryWrites=false`. The cluster firewall must allow the
Container App's outbound addresses. The account needs read, write, delete,
collection creation, and index creation permissions.

Atomic counters group messages by day, treatment, topic set, and conversation.
A TTL index on `expires_at` supplements daily cleanup. Expired documents can
remain on disk until the TTL job runs.

A storage outage returns HTTP 503 for reports. Chat continues, and failed
background writes are lost. Production has no SQLite fallback. The `/ready`
endpoint checks Qdrant independently of analytics.

## Manual knowledge library

The public library uses `QDRANT_COLLECTION_NAME`. Each source update generates
OpenAI embeddings and publishes the complete replacement before switching
search to it. A failed update preserves the previous version. The library
requires a single writer, with one Uvicorn worker and one active replica.

- Webpage refreshes use the linked WordPress record. Homepage refreshes
  resolve the current front page and merge duplicate records.
- File uploads support PDF with selectable text, DOCX, UTF-8 TXT, and Markdown
  up to 20 MB per file. Qdrant stores extracted text and vectors.
- Removal excludes the source from search immediately. A second removal
  retries chunk deletion for sources marked **Cleanup pending**.

Strict Qdrant collections require payload indexes for edits and readiness.
From the backend directory, the first command reports index status and the
second creates missing indexes on the configured collection.

```sh
.venv/bin/python -m scripts.ensure_knowledge_indexes
.venv/bin/python -m scripts.ensure_knowledge_indexes --apply
```

### Public knowledge rules

Booking and product policies live in [app/knowledge](app/knowledge/).
[Recovery kit guidance](app/knowledge/recovery_kit.py) supplies product facts
and the shop link for relevant public answers. The retrieval service expands
matching 11/11 campaign pages with related chunks to keep treatment lists
and offer eligibility together. Campaign content comes from the indexed pages.

## Internal employee assistant

`POST /internal/chat` uses the staff session or the optional
`INTERNAL_STAFF_TOKEN` bearer token. Internal knowledge administration requires
`INTERNAL_KNOWLEDGE_ADMIN_TOKEN`. The internal tokens and public administrator
token must be distinct.

`INTERNAL_QDRANT_COLLECTION_NAME` must differ from the public collection.
The employee library uses the same embedding model and file limits, with
independent sources and versioning. Employee chat has no public fallback.
Conversations live in the browser tab and clear on reload.

The internal setup command inspects the collection by default. With
`--apply`, it creates the collection and indexes without copying public data.

```sh
.venv/bin/python -m scripts.setup_internal_knowledge
.venv/bin/python -m scripts.setup_internal_knowledge --apply
```

## Chat rate limits

The API applies sliding windows before retrieval and model calls.

| Scope | Default | Environment variable prefix |
| --- | --- | --- |
| Visitor burst | 5 per 30 seconds | `CHAT_VISITOR_BURST` |
| Visitor sustained | 20 per 10 minutes | `CHAT_VISITOR_SUSTAINED` |
| Visitor daily | 100 per 24 hours | `CHAT_VISITOR_DAILY` |
| IP sustained | 300 per 10 minutes | `CHAT_IP_SUSTAINED` |
| IP daily | 2,000 per 24 hours | `CHAT_IP_DAILY` |

Each prefix takes `_REQUESTS` and `_WINDOW_SECONDS`. `CHAT_RATE_LIMIT_ENABLED`
controls enforcement. HTTP 429 responses include `Retry-After` and
`retry_after_seconds`. Counters live in process memory and reset on restart.
`TRUST_X_FORWARDED_FOR` defaults to true in production and requires a trusted
proxy that sanitizes the header.

## Tests

The backend, widget, and ingestion suites run from this directory with test
credentials and mocked external services.

```sh
OPENAI_API_KEY=test QDRANT_URL=http://localhost:6333 QDRANT_API_KEY=test \
QDRANT_COLLECTION_NAME=test .venv/bin/python -m unittest discover -s tests -v
node --test ../scripts/tests/*.test.cjs
.venv/bin/python -m unittest discover -s ../scripts/tests -v
```

The two database integration tests require a disposable DocumentDB Local
instance on localhost. `TEST_DOCUMENTDB_PORT` enables them. The
[workflow](../../.github/workflows/deploy-backend.yml) defines the image,
test credentials, and port.

The optional [follow-up evaluation](../scripts/evaluate_follow_up_policy.py)
uses synthetic conversations and makes billable calls to the configured model.
