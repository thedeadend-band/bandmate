# Reviewed outreach and calendar publication

Phase 4 extends `codex/ai-booking-agent` after Phase 3 commit `82e86c4`.
Migration `0005_reviewed_outreach` adds templates/versions, editable drafts,
immutable send approvals, scoped conversation checks/replies and publication links.
Development validation uses mocked providers and disposable databases only.

## Manual outreach

On a Location or Opportunity page, choose **Log outreach** under **Date Last
Contacted**. Select the date and method, add an optional note and choose **Save
outreach**. Use **Outreach history** to review or remove a manual entry.
This works without Gmail or an email address. It sends no mail, uses no email
allowance and leaves the opportunity stage unchanged.

Logging an opportunity updates its location and linked contact. Logging a
location applies to that location and its opportunities. Dates for a specific
opportunity do not carry over to unrelated dates or other locations that share
the same contact. **Date Last Contacted** and the campaign filters use the latest
activity, including email. A manual date stays on the calendar day you chose.

## Email campaigns

After migration `0030_gmail_sending_and_draft_tracking`, open **Booking → Outreach → Start email
campaign**. A site admin must first authorize the band mailbox under **Settings →
Gmail**. Choose **Authorize Gmail drafts and reviewed sending** for both delivery
options. Existing send-only grants continue to support reviewed sends.

1. Select one location or several. Only active locations with a valid linked
   booking email are available. Holds, opt-outs and the band's outreach radius
   apply. Select one location per address. Filters use location type, straight-line
   miles from home and the most recent email or manual outreach date.
   **Never contacted** includes addresses with no recorded activity. A miles
   filter excludes unmapped locations. The header checkbox selects the current
   page. Search by location, city, contact name or email. Selections carry over
   when you search, change pages, change page size or sort. Changing the type,
   distance or contact date filter clears selections outside the new results.
2. Choose a saved template for each selected location type or write a shared
   message with placeholders. The location supplies both `{{venue_name}}` and
   `{{event_name}}`. The booking contact supplies `{{contact_name}}` and
   `{{organizer_name}}`. Each location gets a separate email.
3. Choose **Create Gmail drafts** or **Review and send**. Review the personalized
   messages, edit individual emails if needed, then explicitly confirm. Before
   that confirmation the emails remain in BandMate. Return to the campaign
   from Outreach to review a subset or check progress.
4. The regular Booking worker creates each approved draft in the connected
   mailbox using [Gmail drafts.create](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.drafts/create)
   or delivers each approved email. Creating a draft does not update contact
   dates or start the recipient cooldown. Finish editing or sending exported drafts in
   Gmail. BandMate keeps the original copy and the draft ID. Contact sync can
   pick up subsequent Gmail sends. If creation is unconfirmed, check Gmail
   Drafts before trying again. BandMate does not replay the request.

## Daily delivery and draft tracking

In **Settings → Gmail**, a site admin can set the **Daily email limit** for
the current band. The default is 100 messages per rolling 24 hours. Saving
the limit leaves the connection intact. The former server environment variable
no longer controls approvals.

The Booking worker checks capacity before submitting mail. Confirmed sends,
in-flight and uncertain transmissions, and tracked manual sends from Gmail
share the band's allowance. A queued message counts when transmission starts.
An approved campaign continues automatically as earlier sends leave the window.
The campaign page shows the next check in local time. Select **Queued** to
cancel a message before transmission. If the quota delays a campaign message,
the worker has 24 hours from its scheduled retry to resume processing. It still
rechecks authorization, recipients, message content, distance and opt-outs.

Enable **Settings → Gmail → Enable contact sync** to match campaign drafts
sent directly in Gmail. A matched send updates the campaign and counts against
available capacity after sync. BandMate cannot throttle Gmail itself. Ordinary
mail sent outside BandMate also uses Google's allowance.

For an unsent campaign, choose **Delete** in **Booking → Outreach → Email
campaigns**, or expand **Delete campaign** on the campaign page. Confirmation
cancels queued sends and draft exports, including sends waiting for the daily
limit, and removes the local emails and tracking. Gmail drafts remain in the
mailbox. Check Gmail Sent first because sync can lag or miss a match.
Sent mail, including a matched manual send, and uncertain sends prevent
deletion. If a worker is processing a message, refresh after it finishes.

## Blacklist a location

Open a location and choose **Blacklist location** under **Booking contact**.
Enter the reason and select **Blacklist and block outreach**. BandMate hides
the location and linked opportunities from normal results for this band,
cancels pending sends and draft exports, and blocks future outreach. Other
locations that share the same booking contact remain eligible. You cannot
recall a message already handed to Gmail. Remove existing drafts in Gmail.

Find the location and reason under **Booking → Preferences → Blacklist &
opt-outs**. Restoring visibility keeps the outreach restriction in place.
After renewed permission, resolve the contact restriction separately.

## Templates and drafts

Set the band's public website under **Settings → Band website**. In **Booking →
Outreach**, use `{{band_website}}` in the subject or body, or select text in the
editor and choose **Insert or edit link → Band website**. This setting is
independent of the EPK link. Changes apply to future drafts.

Choose **Preview** beside a template to see its latest saved version with the
band's name and links and sample booking details. The preview flags missing
links and shows the plain-text fallback for formatted messages. It works
without a Gmail connection and creates no drafts or delivery jobs.

Managers maintain named venue/festival/civic/follow-up templates. Every save adds
an immutable version; earlier drafts retain their original version. Only documented
`{{placeholder}}` substitutions are accepted—no Django template execution. A draft
requires every referenced value; missing venue, EPK, prior-contact context or other
facts must be supplied/reviewed before creating it. Blank-template drafts can be
written manually by editors/managers. Opportunity detail links to its outreach
history, compose form, reminders and calendar publication.

Phase 5 adds a reviewed EPK resource selector to composition. It copies the URL
and resource revision into this draft, without private resource notes. Later edits
or archiving do not rewrite existing drafts or approved messages. See
[gig preparation and resources](GIG_PREPARATION.md).

Use the **Body** toolbar to format templates and drafts or choose **HTML** to
edit the source. The editor supports bold, italic, underline, strikethrough,
headings, lists and links. Select text, open the link tool and choose **EPK**
to use the draft's `{{epk_url}}` as the link destination. BandMate removes
images, custom styles, scripts and unsupported markup. The 12,000-character
limit includes HTML. Existing plain-text messages retain their original format.

Review To, Cc, Bcc, subject and the formatted message before sending. Expand
**Plain-text version** to check link destinations and the fallback for readers
who disable HTML. Both parts are covered by approval and sent together through
Gmail. Recipients must be distinct. Cc and Bcc each allow up to four addresses,
with nine total. Attachments, automatic uploads and sender aliases are unavailable.
Saves use optimistic revisions.

Personalization fills reviewed opportunity/contact/band values into the selected
version. Optional AI assistance selects and orders up to 20 existing paragraphs;
it cannot write new factual claims, change addresses/links or send mail. This is
intentionally narrower than free-form AI rewriting. The manager approves the exact
subject/paragraph disclosure, model, pricing, token caps and maximum estimated
cost separately. A result stays a suggestion until an editor/manager reviews and
adopts it. Review for omitted context or changed meaning even when every paragraph
is preserved verbatim. AI does not verify the underlying human-supplied facts.

Draft arrangement uses the same per-band key/model policy, worst-case budget
reservation, input-token counting, bounded structured output, actual estimated
usage settlement and uncertain-call handling as extraction. It has no tools and
is never automatically retried or scheduled. Editing or approving the draft
invalidates pending AI work. No Gmail history is automatically included; only
reviewed text in the displayed draft scope is disclosed.

## Gmail authorization and send approval

Start with the existing separate `gmail.readonly` connection. A site admin can then
choose **Authorize reviewed sending**, which adds `gmail.send` through a separate
OAuth state bound to the same verified mailbox, actor, session and credential
generation. A different mailbox or missing send scope fails closed. A read-only
reconnect does not silently retain send capability even if Google returns a broader
previous grant. OAuth/Google verification remains an operator release prerequisite.

For a single draft, a band member opens **Review recipients and send**, sees the actual sender, every
recipient, subject, entire body, lack of attachments, suppression result and
previous approvals, then deliberately checks consent and clicks **Send approved
message**. The POST creates one approval per draft and one idempotent worker job.
Approval captures exact content, SHA-256 hash, MIME payload, sender, credential
generation, actor, RFC Message-ID and expiry (24 hours). The draft is locked and
the immutable proof is protected from accidental record deletion. It can be
cancelled while still approved, before the worker marks transmission started.

The daily limit applies to delivery. Each recipient, including
Cc and Bcc, can have one approval from that band per rolling 24 hours across
campaigns and individual messages. Failed or cancelled approvals still count
for that recipient. Gmail's own sending limits still apply. Follow-ups require
separate review.

The dedicated Booking worker rechecks actor/membership/feature, exact mailbox and
credential generation, read/send scopes, lease, approval expiry, content and all
recipient/linked-record suppressions. It refreshes the band's token and verifies
`users/me/profile` before sending. It durably records `sending` before the single
`users.messages.send` request. No HTTP render or AI handler calls send. The stable
RFC Message-ID supports reconciliation; Gmail does not provide a general
idempotency guarantee for that header.

Only a response with message/thread IDs marks `sent`. A confirmed result is retained
even if access is revoked during the remote call; it must never turn into a retry.
Early-stage opportunities become contacted only after confirmed delivery, while
confirmed/declined/later-stage records are not overwritten. Errors never claim success.

## Uncertain delivery and replies

A timeout, malformed confirmation or process interruption after transmission is
`uncertain`. Lease recovery never resends. From the message page a manager can
approve **Reconcile delivery**, which searches Sent mail for the exact RFC
Message-ID and compares sender, all recipients, subject, decoded plain text and
the HTML part when present.
One exact match with SENT label confirms delivery. Missing, multiple or mismatched
results remain uncertain; they do not prove non-delivery. The read may retrieve
raw content for comparison but does not retain that provider payload. Inspect the
original mailbox before deliberately creating any replacement. Never reset a
message/job to approved/pending to force delivery.

For a confirmed message, **Check this conversation for replies** approves one
specific stored thread from the original mailbox, with 1–365 days of retention.
The worker reads metadata and up to 1,000 characters of each snippet, with at most
100 thread messages. Oversized threads fail visibly; no broad mailbox scan is used.
Stored replies link to the opportunity's sent conversation. Gmail reconnects may
use a new generation only through a new explicit check for the same mailbox.

Reply snippets share existing Gmail expiry/export/removal and tombstones. Removal
cancels pending reply reads, so an in-flight check cannot restore deleted content.
Human-edited drafts, template context and exact approved send evidence remain
separate and are disclosed as retained. Backups retain their operator-defined
lifecycle. Replies never change status, create AI calls or send follow-ups on their
own. An editor can deliberately draft a follow-up in a confirmed same-band thread;
it retains the original subject to meet Gmail's threading requirements, and the
manager still reviews and sends it. A new subject requires a separate draft.
Existing manual reminders remain available.

## Explicit calendar publication

A Booking editor/manager must also have Calendar editor/manager rights and an
eligible writable target. Confirmed active unsuppressed gigs can be published to
local or editable Google calendars. The review form includes target, title,
dates/times/timezone, all-day flag, location and description. No private notes,
attendees or invitations are copied automatically; Google uses existing safe
notification policy. Read-only Google and ICS are never writable targets.

One durable opportunity/target link prevents duplicate creation. Update uses the
current event version/ETag and fresh rights. Unlink leaves the event untouched and
retains its identity, so a later relink does not create a duplicate. Remove deletes
the linked event through the existing write pipeline. After a confirmed removal,
an explicit new publication is permitted. Pending/uncertain operations must be
resolved before changing the link. Opportunity edits never silently mutate events.

Google operations run in the separate Calendar worker, retaining live ACL checks,
ETag conflict handling and uncertain-write reconciliation. Publication operations
also recheck Booking role/feature and confirmed/suppression state before writes.
Ordinary Calendar edits continue to work while Booking is disabled.

## Reports and live acceptance

Usage includes per-model/category totals, daily estimated costs, remaining monthly
budget after reservations, recent jobs and JSON metadata export. Outreach includes
a manager-only export of exact approved content/delivery evidence and Booking audit
history. Exports are scoped to the active band and use `Cache-Control: no-store`;
credentials are excluded. OpenAI billing remains authoritative.

Before live use: review provider verification and sending policy, configure vault/
OAuth/model/pricing, test authorized staging mailboxes and calendars, exercise
revocation/timeout/reconciliation, and verify workers, backup/restore and retention.
No development test sent real mail or made a paid model call. Broader free-form AI
rewriting, attachments, automated reply polling and automatic status inference are
not part of this conservative implementation.

Provider references:
[Gmail send/MIME](https://developers.google.com/workspace/gmail/api/guides/sending),
[send endpoint](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages/send),
[thread requirements](https://developers.google.com/workspace/gmail/api/guides/threads),
[scope requirements](https://developers.google.com/workspace/gmail/api/auth/scopes).
