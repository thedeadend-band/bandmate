# Gmail onboarding

Phase 2 implements separate read-only Gmail authorization and explicit connection
checks. Phase 3 adds targeted imports; Phase 4 adds separately authorized reviewed
sending and scoped reply checks. See [outreach](OUTREACH.md).

Under **Settings → Gmail**, enter the client ID, client
secret and exact registered redirect URI ending in `/booking/gmail/callback/`.
These settings belong to the active band. BandMate encrypts the client secret
and leaves the secret field blank when the page reloads. Leave it blank to keep
the saved secret for an unchanged client ID. Changing the OAuth configuration
clears the existing authorization. Select **Connect Gmail** after saving.

Use HTTPS outside local development. For development with DEBUG on, the
registered callback can use HTTP on localhost or the loopback address.
See [local setup](LOCAL_TESTING.md). Only site admins can
manage the client configuration and authorize the mailbox.

The initial grant requests only `https://www.googleapis.com/auth/gmail.readonly`. State is
bound to user, session, Group, connection generation and a ten-minute expiry;
PKCE verifiers are encrypted and erased after consumption. Changed band/role,
expired/replayed consent and disconnect/reconnect races fail closed. The callback
checks the authenticated mailbox with `users/me/profile`, normalizes it to lower
case and enforces one mailbox per band through a unique DB constraint. A collision
never discloses the other band's identity.
[Profile API](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users/getProfile).

## Campaign permissions

For Gmail Drafts, add `https://www.googleapis.com/auth/gmail.compose` to the
OAuth project's data access configuration and review Google's
[scope requirements](https://developers.google.com/workspace/gmail/api/auth/scopes).
In **Settings → Gmail**, choose **Authorize Gmail drafts and reviewed sending**
and approve access to the same mailbox. This permission allows managing drafts
and sending mail. The separate **Authorize reviewed sending** option requests
only send access in addition to read access. Reconnecting with read-only
consent disables both actions in BandMate. Changing authorization invalidates
outstanding approvals, so finish queued work first.

## Booking contact activity

In **Settings → Gmail**, a site admin can choose **Enable contact sync** for the
connected band. The regular Booking worker checks the mailbox about every ten
minutes after completing a pass. Initial history runs in batches and can take
longer. This feature works independently of AI jobs and Gmail send permission.

Once enabled, choose **Sync now** in **Settings → Gmail** or **Booking →
Outreach**. Any band member can request a refresh from Outreach. The request
makes the band's next incremental check due immediately. The Booking worker
picks it up after other queued jobs. Repeated clicks do not start another pass.
Retrying a partial scan resumes at the saved page when possible.

Both pages show the last successful sync in your local time, queue status,
errors and live progress. The bar counts distinct booking addresses, not
messages. Each address batch advances once its last page is processed, so
the message count can increase while the bar stays still. A message involving
multiple batches can be checked more than once. If the queue is stalled, check
that the regular `booking-worker.service` is running.

BandMate searches for saved booking addresses and checks the actual From header
on received mail and To, Cc and Bcc on sent mail. The worker reads address
headers, labels and delivery timestamps, without fetching subjects, snippets,
bodies or attachments. It skips drafts, spam and trash. An unread badge means
at least one received message from that address is unread in the inbox, even if a
newer message was sent. Reading or archiving the message in Gmail clears the badge
on the next completed check. The sync never marks messages read.

For outstanding campaign drafts, the same contact sync also checks Sent for
the original mailbox and booking address. It checks the BandMate draft header,
original Message-ID or an unambiguous matching Gmail thread without reply
headers. [Gmail assigns a new ID when a draft is sent](https://developers.google.com/workspace/gmail/api/guides/drafts).
A missing draft alone does not prove delivery. Edits, removed headers, changed
recipients or threads and older exports can prevent a match. A matched Gmail
message ID and timestamp remain part of campaign history after sync stops.

Locations and opportunities share activity with their linked contact. Confirmed
outreach updates the date immediately even when contact sync is off. Gmail can
advance this date. The date records the latest known exchange, so deleting mail
does not move it backward. Stopping sync, disconnecting or changing the mailbox,
or removing imported email data clears synced activity and preserves confirmed
outreach. The worker stores address hashes, timestamps, unread flags and
pagination checkpoints separately from Gmail Search evidence.

## Authorization and imports

Refresh tokens are encrypted with the band's `gmail-refresh` purpose. Explicit
profile tests run in the Booking worker, with fresh feature/role/generation checks,
bounded retries and visible sanitized errors. A revoked grant disconnects only
its own band. No page load scans mail. Import approval does not send email content
to OpenAI; subsequent AI extraction needs separate per-candidate disclosure consent.

Disconnect removes the current mailbox address, encrypted token and history cursor
and invalidates pending consent. Connection audit records remain; secured backups
follow operator retention. Users may revoke Google-side authorization separately.
Existing imported data follows its approved retention period or can be removed
from Review; disconnect does not erase reviewed records or excerpts.

Band members preview an inclusive UTC date range, simple keywords, message cap and
retention duration, then approve that exact scope. Preview alone makes no Gmail
request. The worker searches matching messages and reads only selected headers
and Gmail snippets (up to 1,000 retained characters), never full bodies/attachments.
Candidates are suggestions; correspondence dates are never event dates/deadlines.
There is no automatic AI processing or scheduled mailbox import. See
[separate AI consent and retention](DISCOVERY_PROVIDERS.md).

Successful complete runs retain a scope-bound history checkpoint. Subsequent
identical scopes use history deltas intersected with the approved search; expired
history falls back to that targeted search, never an unrestricted mailbox scan.
Deleted messages observed in history clear retained content and derived candidate
AI analysis. Expiry, export and
member removal operate only within the current band. Content-free tombstones
prevent re-import; human-reviewed records and notes remain separate.
See [limits and recovery](RESEARCH_AND_RECORDS.md),
[metadata reads](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/get),
[history](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.history/list)
and [synchronization](https://developers.google.com/workspace/gmail/api/guides/sync).

`gmail.readonly` is restricted. Production multi-band availability requires the
applicable Google verification/security-assessment gates; mocked tests do not
satisfy them. Phase 4 implements separately consented `gmail.send`, bound to the
existing verified mailbox, and sends that band members explicitly approve after reviewing the exact content. Read-only
reconnect does not inherit send capability. Uncertain sends are never replayed.
[Google scope requirements](https://developers.google.com/workspace/gmail/api/auth/scopes).
