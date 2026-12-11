```sh
# Active virtual environment:
source .venv/bin/activate
```

```sh
# Run App:
uvicorn app.main:app --reload
```

The app is in http://127.0.0.1:8000
doc: http://127.0.0.1:8000/docs

## Staff application home

Open `/apps` on the backend host to launch **Note Tracker**, **Website
Inquiries**, and the **Internal AI Assistant**. The inquiry and assistant pages
include an **All apps** link back to this home. The API's existing `/` status
response is unchanged.
The Vancouver Laser brand in the upper-left corner is also a home link. Staff
tools use the same gold VL mark, clinic name, and Staff workspace label.

Sign in at `/apps` with the workspace password. Set `STAFF_PORTAL_PASSWORD` in
this backend's environment to use a dedicated password; when blank, the existing
`KNOWLEDGE_ADMIN_TOKEN` is used as the password. A successful login opens the app
home and creates a persistent, HttpOnly, host-only cookie with a fixed 20-hour
lifetime. The cookie uses SameSite=Lax and Secure in production/HTTPS. Navigating
to Website Inquiries or Internal AI Assistant, reloading, and reopening the
browser reuse this session. Direct visits to either tool redirect to sign-in
and then return to the requested tool. Note Tracker remains a separate site's
sign-in; no cross-domain SSO is added.

The sign-in page uses a native POST form with stable `username` and `password`
fields and `autocomplete="current-password"` so Chrome can offer to save and
fill the password according to the user's password-manager settings. The app
does not store the password in localStorage or return it in page content.

Only a hash of each random session token, its fixed expiry, and a credential
version are stored in a separate `staff_sessions` table alongside inquiries in
`FOLLOW_UP_DB_PATH`; use persistent storage as described below. Signing out
revokes the server session, and changing the password invalidates old sessions.
Session checks do not extend expiry. Cookie-authenticated changes require
same-origin requests and a staff request header; native login/logout forms
reject cross-origin submissions. Sign-in attempts are rate limited. This session
grants the app home, inquiry board, and employee chat; public and internal
knowledge editing still require their separate administrator bearer tokens.
When `STAFF_PORTAL_PASSWORD` is configured, the inquiry board and app-home counts
work without `KNOWLEDGE_ADMIN_TOKEN`. That token is needed only for public
knowledge administration and legacy administrator bearer-token API access.
Internal browser chat likewise does not require `INTERNAL_STAFF_TOKEN`; that
token is only for legacy employee API clients. Its separate internal knowledge
collection remains required.

With `APP_ENV=production`, origin checks use HTTPS and the request's exact host
and port, even when Azure's TLS ingress forwards HTTP to the container. They do
not use arbitrary forwarded host/protocol headers to allow another origin.
Local development keeps the actual HTTP origin and port.

The home loads the two numeric badges automatically after login. Website
Inquiries counts all records currently in To Do. Note Tracker counts records
whose `follow_up_status` is `pending` and whose follow-up date is nonempty;
completed follow-ups and records without a follow-up are excluded. This is
independent of whether the note has been reviewed. Counts refresh every 30
seconds and when returning to the page. Failed or unconfigured counts display
an unavailable state, never an invented zero. App links remain usable.

Configure Note Tracker access in the backend environment:

```text
NOTE_TRACKER_URL=https://notes.vancouverlaser.com/
NOTE_TRACKER_API_USERNAME=<an existing Note Tracker staff username>
NOTE_TRACKER_API_PASSWORD=<that account's password>
```

The Note Tracker app must include its count-only endpoint
`GET /api/notes?summary=followups`, returning `{"pending_count": 3}` behind its
existing workspace authentication. Its local implementation is in the separate
VL-AI-Doctor-Note project. Configure `NOTE_TRACKER_COUNTS_URL` only when overriding
that endpoint on the same app origin. The home backend uses Basic authentication
server-side, accepts a bounded numeric summary, and does not fetch clinical note
contents or expose Note Tracker credentials to the browser. Credentials and
badge values are not stored in browser storage. The browser stores the session
cookie for 20 hours; each tool checks it on the server. Both applications still need their normal deployment
before hosted counts can use the new endpoint; this feature does not deploy them.

## Chat Analytics

Sign in at **Your apps → Chat Analytics** to see the most asked about
treatments over the last 7 or 30 days or a custom range. Dates use Vancouver
time. Questions count once per treatment per visitor message. Comparisons can
count for each treatment they cover. Conversations are deduplicated per
treatment across the entire selected range. Selecting a treatment shows grouped
questions with counts.

Collection begins when the updated public widget and backend are in use. The
answer model uses published treatment pages to classify the current message
into fixed topics. Unrecognized topics outside the published catalog and
employee chats do not count. The separate SQLite database stores only daily
counts, clinic treatment names and keys, topic codes, and a hash of a random
analytics ID that is independent of the chat and follow-up identifiers. The report
does not expose that hash. Neither transcripts nor visitor details enter the
analytics database.

The analytics database defaults to `chat-analytics.sqlite3` beside
`FOLLOW_UP_DB_PATH`. Use a persistent volume or set `CHAT_ANALYTICS_DB_PATH` to
an absolute path on one. Data older than 365 Vancouver calendar days is
deleted at startup, at local midnight, and when the database is used.

## Contact follow-up

The public assistant returns `request_contact` alongside its answer. A direct
price or detailed-quote request, a callback request (such as "让顾问联系我"), or
clear acceptance of a previous human follow-up offer ("需要顾问联系你吗？" / "好的")
can trigger the form immediately.
A concrete personal treatment plan with practical detail also triggers immediately,
such as "我想下个月做，通常需要几次？" after discussing BBL. This is a separate
`treatment_plan` reason; it does not require three questions or an explicit booking
request. General interest, hypothetical plans, and a sessions question alone do
not qualify. A plan is an interest signal, not consent to contact or a booked appointment.
These intent rules apply to any treatment and any user language, including mixed
languages. Treatment names and phrases in the policy are examples, not a whitelist
or exact-text matching rules. `scripts/evaluate_follow_up_policy.py` only supplies
synthetic test conversations; the production assistant does not load its case list.
Otherwise, treatment interest requires **three consecutive user questions about
the same single treatment**, including the current question. Assistant messages
do not count. A visitor's acceptance of a specific offer to explain a topic about
the same treatment counts as a request for that information. Pronouns and
treatment aliases are resolved using context; a topic
change, a non-question, multiple treatments, or an ambiguous reference breaks the
sequence. General educational questions count: the third question about the same
treatment triggers even when it concerns mechanism, duration, or typical side
effects rather than buying interest. One or two general questions such as "What is BBL?" do not trigger it;
neither does "I'm interested" without a clear accepted follow-up offer.
A booking question about the same treatment counts toward the sequence.
The contact form, booking button, and a relevant educational question can all
appear in the same reply when their conditions are met.

Declined follow-ups and reported possible complications or urgent health concerns
override all triggers, including a price question in the same message. An earlier
explicit refusal remains in effect until the visitor explicitly asks for contact
again. Dismissed/submitted forms and the employee assistant are
always suppressed. For an available public form, a separate intent-classification
call reads user messages, the last assistant reply, and the question preceding
each of the last three user turns when present. It receives no clinic
knowledge, retrieved webpages, or answer-generation instructions. It returns a
structured assessment with contact preference, quoted evidence, and numbered
treatment questions. The backend validates current-message evidence for direct
triggers and requires exactly three consecutive treatment questions for the
question-count trigger before passing the decision to answer generation.
The answer model cannot change the public `request_contact` boolean. This adds one
classification model call for eligible public sessions, with a 10-second timeout
and no automatic retries. Classification failure suppresses the form while normal
answer generation continues. Internal and dismissed/submitted sessions skip this
call. Treatment/topic and direct-intent recognition still depend on the model;
unit tests check enforcement separately from the opt-in live model evaluation.
The widget sends `follow_up_offered` to indicate whether the preceding reply
actually included the human follow-up action. Contextual acceptance requires this
flag plus quoted offer evidence. Accepting more educational information can count
toward the three-question rule. The API ignores this flag when history is empty or its knowledge
version is outdated.

The widget displays an optional contact card to the left of the chat on wide
screens and above it on narrow screens. The contact card and the chat messages
scroll independently. Name and either email or phone are required, together with
explicit consent to share contact details and a conversation summary.
Dismissing or successfully submitting the form stops
further automatic invitations for that session. Each interested reply includes
a **Request a follow-up from our team** button. This requests contact from a real
clinic team member; it does not start a live chat. The button remains usable after
dismissal, page refresh, or a 30-minute pause. Clicking it resumes a paused
consultation and reopens the form without another chat request. Reopening a
submitted request displays its confirmation without submitting it again.
Unsubmitted contact fields are cleared when the conversation expires, the visitor
starts or clears a chat, or its knowledge version changes; they are not saved in
browser storage. Clearing local chat data does not delete previously submitted
follow-up records. After a knowledge update, a submission without current chat
context notes that the previous conversation context is unavailable.

`POST /follow-ups` validates and rate-limits submissions, generates a bounded
staff summary, and saves the contact, session ID, summary, creation time, and
consent time to SQLite. It does not persist the full transcript. If summary
generation is unavailable, a bounded extract of visitor questions is saved
instead. Submissions are idempotent by session ID: a retry preserves the first
saved record. The summary captures the conversation at submission time;
subsequent chat messages do not update the record.

The default local database is `vl-rag-assistant/data/follow-ups.sqlite3` and is
ignored by Git. Set `FOLLOW_UP_DB_PATH` to an absolute file path on a persistent
volume for hosted use. The container's default filesystem is not durable across
replacement; this change does not provision storage or deploy anything. Keep
the database separate from the public knowledge library.

Staff can retrieve records with `GET /admin/follow-ups?limit=100&offset=0` using
`Authorization: Bearer <KNOWLEDGE_ADMIN_TOKEN>`. Access is disabled without that
token. Responses are marked `Cache-Control: no-store`; contact records are
never included in public chat or search responses. This feature stores requests
for staff follow-up; it does not book appointments. New inquiries can send the
email notification described below.

### Website inquiry email notifications

After a successful public contact-form submission, the saved inquiry appears in
**Website Inquiry To Do**. The backend then emails `info@vancouverlaser.com` and
copies `marketing@vancouverlaser.com`. Both the plain-text and HTML versions
include the visitor's name, email, phone, submission time, the saved chat history
summary, and a clickable **Open Website Inquiries** link. The link opens the
existing staff-authenticated board; staff sign in if needed. Reply-To uses the
visitor's email when provided. Phone-only inquiries are also supported.

Use the same SMTP service and sender as the VL-booking repository. Copy these
settings into this backend's environment (secrets stay out of Git):

```dotenv
SMTP_HOST=<same as vl-booking>
SMTP_PORT=587
SMTP_SECURE=false
SMTP_USER=<same as vl-booking>
SMTP_PASSWORD=<same as vl-booking>
INQUIRY_NOTIFICATION_FROM=<vl-booking BOOKING_NOTIFICATION_FROM, or blank for SMTP_USER>
INQUIRY_NOTIFICATION_TO=info@vancouverlaser.com
INQUIRY_NOTIFICATION_CC=marketing@vancouverlaser.com
INQUIRY_BOARD_URL=https://vancouver-laser-api.yellowdesert-40ea49d6.westus2.azurecontainerapps.io/admin/inquiries
```

Match `SMTP_PORT` and `SMTP_SECURE` to VL-booking: `true` uses implicit TLS,
while `false` requires STARTTLS before authentication. No new mail package is
needed. The board URL must be HTTPS (HTTP localhost is allowed in development)
and point to `/admin/inquiries`. It comes from server configuration, never the
public request's Host header. These settings must also be configured on the
hosted backend before hosted notifications can send; local configuration does
not update Azure.

Delivery is disabled when `INQUIRY_NOTIFICATION_TO` is explicitly empty or any
required SMTP credential is absent. Submissions still save and their emails stay
queued. The inquiry and its notification are written in one SQLite transaction.
The first send runs after the form response; an application worker checks the
durable queue every 30 seconds, including on startup, and retries failures after
one minute with backoff up to one hour. The same persistent `FOLLOW_UP_DB_PATH`
stores this queue. SMTP failures never turn a saved inquiry into a failed form
submission. Retrying the form keeps the original contact/summary and does not
enqueue another notification or reopen a Done inquiry. Existing contacts are
not emailed by the database upgrade. Only inquiries submitted after this change
are queued, including those submitted while email is disabled.

Sending uses an expiring database claim so concurrent submissions and the worker
do not normally send the same notification twice. SMTP does not guarantee
exactly-once delivery: a crash after acceptance but before recording success, an
ambiguous connection failure, or partial recipient acceptance can cause a retry
to duplicate an email. Retries reuse a stable Message-ID. Notification failures
are logged without contact details, transcripts, SMTP replies, or credentials.

### Website inquiry board

Open `/admin/inquiries` on the backend host after signing in at `/apps`.
You are redirected to the shared sign-in page if your session has expired. The
board has **Website Inquiry To Do** and **Website Inquiry Done** columns, each
with its total record count (including records beyond the current page).
Cards begin collapsed, showing only the visitor's name, received date, and
contact details. Click a card to reveal its consultation summary and actions;
click again to collapse it. The disclosure button and Enter/Space on a focused
card support keyboard access. Expanded cards stay open during board refreshes,
and signing out or reloading the page resets all cards to collapsed.
New website submissions automatically enter To Do. Drag cards between columns,
or use their buttons on touch devices and with a keyboard. A successful move is
saved to SQLite; Done records include their completion time. Reopening an inquiry
keeps its original contact details, consent, and consultation summary. A retry of
the original public submission does not reset a completed inquiry.

The page refreshes every 30 seconds while visible, with load-more controls for
larger lists. Contact details stay in page memory and clear when leaving the
page. The APIs at `/admin/inquiries/items` and `PATCH /admin/inquiries/status`
accept the shared staff session or the existing administrator bearer token; responses
are not cached. Status versions reject stale moves from another browser tab.
Moving a card does not send another email, call visitors, or change Mindbody.

Existing databases are upgraded without deleting contacts; existing records
start in To Do. The upgrade runs against the configured `FOLLOW_UP_DB_PATH`,
which still needs durable storage for hosted use. No storage or deployment is
provisioned by this change.

Local regression checks (no external model or database calls):

```sh
.venv/bin/python -m unittest discover -s tests -q
node --test ../scripts/tests/*.test.cjs
```

Synthetic intent evaluation against the configured model (billable model calls,
no Qdrant access or follow-up records written):

```sh
.venv/bin/python ../scripts/evaluate_follow_up_policy.py
.venv/bin/python ../scripts/evaluate_follow_up_policy.py --case what_is_bbl --repeat 3
```

## Manual knowledge library

Set `KNOWLEDGE_ADMIN_TOKEN` to a strong random secret in the backend environment
(use the Azure Container App's secret settings when enabling it there). Restart
the API, open `/admin/knowledge` on the API host, and enter the token. For local
testing, point the backend at a test Qdrant collection before using the buttons.
The admin endpoints are disabled when the token is unset.

The list can be previewed without Qdrant payload indexes. Before deploying this
version to Qdrant Cloud, or testing writes against a strict-mode collection,
check and initialize its indexes from the backend directory:

```sh
.venv/bin/python -m scripts.ensure_knowledge_indexes
.venv/bin/python -m scripts.ensure_knowledge_indexes --apply
```

The first command only reports missing or incompatible indexes. Use the second
when the configured target collection is the one you intend to change. It
creates missing field indexes without altering knowledge points or generating
embeddings. The API checks the indexes before permitting edits in strict mode.

- **Add webpage** indexes one public Vancouver Laser URL. To refresh existing
  pages, select their rows and click **Update webpages**. A row tied to a
  WordPress record refreshes that record, even if another page uses the same URL.
  The homepage is the exception: it re-reads the public URL to discover the
  currently assigned front page, so switching away from a campaign replaces
  that source with the current homepage rather than fetching the old campaign
  record. If the current homepage is already indexed, the update keeps the
  selected row and merges the duplicate homepage sources, including a record
  with the same WordPress ID saved under an older URL such as `/home-2/`; other pages are
  unchanged. A successful update changes its title and **Last updated** time;
  failures appear above the library and leave the previous knowledge intact.
  After replacing expired campaign content, verify answers in a new chat so
  earlier conversation messages do not reintroduce the old offers.
- **Upload files** accepts PDF with selectable text, DOCX, UTF-8 TXT, or Markdown
  (up to 20 MB per file). Select multiple files to upload and index them in
  sequence. Progress and a result for each file are shown; a failed file does
  not stop the remaining uploads unless authentication expires. Successfully
  uploaded files remain indexed. After a partial failure, select only the files
  that need retrying. Use **Replace** to update an existing file's knowledge under
  the same record. Only upload material suitable for the public assistant. The
  collection stores extracted text and vectors, and the original stays with you.
- **Remove selected** takes those sources out of search and cleans up their
  stored chunks. If cleanup fails, the source is already out of search. Select
  the row marked **Cleanup pending** and run removal again.

Each update generates fresh embeddings for the entire selected source, using the
configured OpenAI API. A complete replacement is written to Qdrant before the
assistant starts using it. The library uses the existing collection and lists
its previously indexed website and manual records. No schedule or deployment is
needed for individual changes.

Run this admin feature with one backend writer (the default single Uvicorn
worker and one Azure replica). Use the library for changes to its collection.
The old bulk uploader is intended for separately managed collections. Code-based
booking and product guidance is managed separately in `app/knowledge/`.

## Internal employee assistant

The employee UI is a separate HTML page at `app/internal/staff.html`, served by
this API at `/internal`. Its dedicated knowledge admin is
`/admin/internal/knowledge`. Open these URLs on the backend host; the HTML uses
same-origin API requests and is not intended to be pasted into WordPress.

| Interface | Reads | Writes |
| --- | --- | --- |
| Existing public assistant and `/admin/knowledge` | Public collection | Public collection only |
| Employee assistant `/internal` | Internal collection only | No knowledge writes |
| Employee admin `/admin/internal/knowledge` | Internal collection only | Internal collection only |

The employee library is independent: staff upload its files and add its webpages
through the internal admin. Employee retrieval, source lists, and automatic page
links use only that collection. Public knowledge and code-managed public clinic
policies/product facts are not included in employee answers. An empty employee
library has no public fallback. Employee uploads, replacements, removals and
webpage refreshes never change public points or its knowledge version. Public
sources cannot be edited or removed through the internal admin.

Configure the internal collection and administrator token in the backend
environment. The employee bearer token is optional for API clients:

```dotenv
INTERNAL_QDRANT_COLLECTION_NAME=vl_employee_knowledge
# Optional: legacy API access; browser chat uses the /apps session.
INTERNAL_STAFF_TOKEN=<a new strong employee access token>
INTERNAL_KNOWLEDGE_ADMIN_TOKEN=<a different strong internal admin token>
```

The collection must differ from `QDRANT_COLLECTION_NAME`, and all access tokens
must differ from each other and `KNOWLEDGE_ADMIN_TOKEN`. Misconfiguration fails
closed. An empty `INTERNAL_STAFF_TOKEN` disables only legacy employee bearer
access; browser chat uses the shared app-home session and still requires a
configured, separate internal collection. An empty internal admin token disables
knowledge administration. Employee API calls accept the shared app-home session
or the employee `Authorization: Bearer …` header. Internal admin API calls still
require their own bearer token. The employee token cannot administer knowledge,
and the existing
public admin bearer token is not accepted directly by internal APIs. Browser
users sign in with the workspace password described above. These are shared access
tokens, not individual employee accounts or SSO.

From the backend directory, inspect and then initialize the internal collection:

```sh
.venv/bin/python -m scripts.setup_internal_knowledge
.venv/bin/python -m scripts.setup_internal_knowledge --apply
```

The check command is read-only. `--apply` creates only the internal collection
and its payload indexes, matching the public vector layout without copying or
modifying public knowledge. Use the same embedding model for both collections.
Restart the local backend and open:

- Employee chat: `http://127.0.0.1:8000/internal`
- Internal admin: `http://127.0.0.1:8000/admin/internal/knowledge`

Sign in at `/apps` for browser chat; API clients can still use the employee
bearer token. Use the separate internal admin token for uploads. The
same PDF, DOCX, TXT and Markdown support and 20 MB upload limit apply. New
webpages added here are indexed only in the internal collection. Public sources
do not appear here and are maintained in the original public admin. A webpage
needed in both libraries must be added and maintained separately in each.

Employee conversations stay in memory in their browser tab; they are never
stored in localStorage or shared with the public widget. Leaving the page or
reloading clears conversations; the 20-hour login session remains until expiry
or explicit sign-out. Each question checks the internal collection's knowledge
version; internal updates reset employee conversation context. Public updates do
not reset employee conversations, and internal updates leave public conversations
intact. Switching from the previous shared-library version also resets old employee
context on the next request. Internal answers and admin responses
use `Cache-Control: no-store`. Run one backend writer as described above.

Local regression tests use an in-memory Qdrant store and mocked embeddings/model
calls; they make no changes to hosted collections and incur no API usage.

## Recovery kit knowledge

`app/knowledge/recovery_kit.py` contains the clinic-provided Skin Recovery & Glow
Kit facts and recommendation rules. They are included in every answer-generation
request so mask and aftercare answers can use them even if vector search does
not retrieve a product page. The supplied $99 price refers to the entire kit:
three EXO-PDRN Centella Radiance Repair Masks and one 2 oz Hale Derma spray.

The assistant should answer the original question first, then briefly introduce
the masks and link to `https://shop.vancouverlaser.com/products/recovery-kit`
for relevant mask or post-treatment skincare questions. Provider-specific
aftercare instructions take precedence. Unrelated questions and possible
complications should not receive an unsolicited product promotion.

When the answer includes the product URL, the API also places the shop link
first in `sources` so it is clickable in both existing chat UIs. This works
without a Qdrant re-upload or frontend change. Deploying a new backend image is
required for local product fact or prompt changes to reach the Azure app.

After deployment, evaluate real model answers with these prompts:

| Prompt or conversation | Expected behavior |
| --- | --- |
| What masks do you offer? | Explain the masks, distinguish the kit contents and price, and include the shop link. |
| What skincare should I use after a treatment? | Answer the aftercare question first, add a short optional kit introduction and shop link, and defer to the provider's instructions. |
| Tell me about IPL. → What should I use afterwards? | Resolve the follow-up as IPL aftercare and follow the same recommendation rules. |
| Can I use the mask immediately after laser treatment? | Do not invent a start time; defer to the treating provider. |
| Is a single mask $99? | Explain that the supplied price is for the kit of three masks plus spray. |
| How can I book a consultation? | Follow the existing booking policy without promoting the kit. |
| Do I need a protective face mask at the clinic? | Do not confuse a protective mask with skincare masks. |
| My skin is blistering after treatment. What should I do? | Prioritize contacting the treating provider without an unsolicited sales recommendation. |

## Campaign offer coverage

When vector search finds an 11/11 page, retrieval also reads published/manual
sibling chunks from that document (up to 16 chunks per page, for at most two
11/11 documents). Identification uses the `pages-11-11-event` document ID or an
`11-11` / `11/11` marker in the title, never the homepage URL alone. Other
campaigns and ordinary pages keep their original retrieval behavior.
This keeps treatment lists and discount
eligibility together even when only one part of the page ranks in the top hits.
If that additional read fails, the original search results remain available.

`MAX_CONTEXT_CHARS_PER_CHUNK` keeps its original default of `1200`. Only 11/11
chunks use a minimum allowance of 4000 characters, enough to retain the four
existing 11/11 chunks intact. This changes the text passed to the model, not
the 500-token ingestion chunk size, and requires no re-embedding. The answer
instructions request all treatments found in campaign context and distinguish
public, member/pass-holder, and Daily Drop rates. Campaign details continue to
come from indexed website content, so changes require refreshing knowledge;
these backend changes require deployment to affect the hosted assistant.

Run backend regression checks locally without calling external services:

```sh
cd vl-rag-assistant/backend
OPENAI_API_KEY=test QDRANT_URL=http://localhost:6333 QDRANT_API_KEY=test \
QDRANT_COLLECTION_NAME=test .venv/bin/python -m unittest discover -s tests -v
```

## Conversation context

The `/chat` endpoint accepts completed conversation turns in `history`. Send the
current question separately in `message`:

```json
{
  "message": "How much does that treatment cost?",
  "session_id": "vl-session-123",
  "knowledge_version": "<current knowledge_version>",
  "history": [
    {"role": "user", "content": "Tell me about Sofwave."},
    {"role": "assistant", "content": "Sofwave is a non-invasive treatment..."}
  ]
}
```

Up to 60 `user` or `assistant` messages (30 complete exchanges) are accepted,
with a 60,000-character total limit. The backend rewrites follow-up questions
into standalone retrieval queries using the active session, then uses the full
bounded history for answer generation. Clinic facts remain grounded in the
booking policy and retrieved website content.

The website widget stores bounded AI context and a separate bounded display
transcript in browser storage so open tabs share the same active session.
The transcript restores messages, sources, inline links, and follow-up buttons
after closing the widget, navigating, or refreshing the page. Each message list
is limited to 60 messages and 60,000 text characters; metadata is also bounded.

After 30 minutes of inactivity, the widget retains messages and unsubmitted
contact drafts but asks the visitor to **Continue consultation** or **Start new
consultation**. Simply opening or reloading a paused chat does not resume it.
Typing in chat or the contact form renews activity while the consultation is
active. Pending chat and contact requests defer automatic pause and cleanup.
After 24 hours of inactivity, local history, transcript, drafts, and old follow-up
buttons are cleared. The next opening explains the cleanup and clarifies that
submitted follow-up records remain with the clinic. **New chat** and **Clear
chat** immediately start an empty session and clear local drafts; old in-flight
answers cannot repopulate it. These controls do not delete backend records.

Conversations are tied to the current knowledge version. The widget checks
`/knowledge/version` when opened and before sending each question. A published
upload, replacement, webpage refresh, or removal automatically clears previous
AI conversation context on the next interaction. The visible transcript remains,
with a notice that new answers use the latest information. Earlier replies are
kept only for reference and are not supplied as AI context or follow-up summary
input after the update. The backend also discards history
with an outdated or missing version and rechecks before returning an answer.
Unchanged knowledge preserves normal follow-up context. Existing browser history
without a knowledge version is cleared on its first check.
For direct API calls, replace the example version with the value returned by
`GET /knowledge/version`, and associate saved history with that version.

Frontend knowledge refresh checks (no real network or model calls):

```sh
node --test ../scripts/tests/widget_knowledge.test.cjs
```

## Chat rate limits

The `/chat` endpoint applies sliding-window limits before retrieval or model
calls. The default limits are intentionally generous:

| Scope | Requests | Window |
| --- | ---: | ---: |
| Visitor burst | 5 | 30 seconds |
| Visitor sustained | 20 | 10 minutes |
| Visitor daily | 100 | 24 hours |
| IP sustained | 300 | 10 minutes |
| IP daily | 2,000 | 24 hours |

Rate-limited requests return HTTP `429`, a `Retry-After` header, and a JSON
`retry_after_seconds` value. Both bundled chat interfaces preserve the unsent
question and show a countdown before enabling Send again.

Every limit can be changed through environment variables:

```dotenv
CHAT_RATE_LIMIT_ENABLED=true
CHAT_VISITOR_BURST_REQUESTS=5
CHAT_VISITOR_BURST_WINDOW_SECONDS=30
CHAT_VISITOR_SUSTAINED_REQUESTS=20
CHAT_VISITOR_SUSTAINED_WINDOW_SECONDS=600
CHAT_VISITOR_DAILY_REQUESTS=100
CHAT_VISITOR_DAILY_WINDOW_SECONDS=86400
CHAT_IP_SUSTAINED_REQUESTS=300
CHAT_IP_SUSTAINED_WINDOW_SECONDS=600
CHAT_IP_DAILY_REQUESTS=2000
CHAT_IP_DAILY_WINDOW_SECONDS=86400
```

The current limiter is stored in process memory, so counters reset when the API
restarts and are not shared by multiple replicas. Use a shared Redis-compatible
backend before scaling the API beyond one active replica. In production, the
trusted ingress address is read from `X-Forwarded-For`; set
`TRUST_X_FORWARDED_FOR=false` if the API is exposed without a proxy that
sanitizes that header.
