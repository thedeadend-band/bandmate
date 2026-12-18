# Records and reviewed research

Phase 3 is implemented on `codex/ai-booking-agent`, with no live provider calls
performed during development. It includes an optional OpenCage adapter,
reviewed public artist gigs and separately consented AI extraction. See
[provider setup and limits](DISCOVERY_PROVIDERS.md).

## Human-maintained records

Band members and site admins can edit contacts, locations, peers and opportunities
for the active band. Saves reject stale revisions. Merging two records archives
the source with its notes, moves related records and evidence to the target,
and preserves old suppression matches through aliases.
Opportunities from different years cannot merge. Starting next year's edition
copies basic identity/relationships but no dates or date evidence.

Use the search box above a selector to narrow locations by name, city or
state, contacts by name or email, and opportunity merge targets by name or
date. Searching keeps the current selection. Choose a result from the list
to change the link. On a gig or opportunity, the selected location determines
the booking contact.

### Delete a location, contact or opportunity

Choose **Delete** beside **Edit** on the record page. Review the affected
links and unsent emails, then confirm. The confirmation page links to any
opportunities or active gigs that still require the record. Move those links
first. Manage confirmed gigs from **Gigs**.

Deletion removes the record from active lists, maps and outreach. Removing a
contact leaves its locations available for another booking contact. Removing a
location keeps its contact and peers. Removing an opportunity keeps its location
and contact and removes the opportunity's reminders from the calendar.

BandMate cancels pending outreach for the record and retains an archived copy
for history. Existing Gmail drafts and messages stay in Gmail. A deleted
contact's address can be used again. Existing opt-outs remain in effect.
### Bulk delete or blacklist

In **Locations**, **Contacts** or **Opportunities**, filter the list and use
**Rows per page** below the table to show 10, 25 (the default), 50, 100 or
**All** matching records. Choose **Edit** and check individual rows or select
the whole current page. The action bar shows the count. Changing pages, page
size or filters starts a new selection.

Choose **Delete** to review the records. Any records needed for an active
gig, linked opportunity or email in progress are listed separately and kept.
Confirm to archive only the eligible records. If the reviewed records change
before confirmation, review them again.

Choose **Blacklist** to hide records and block outreach. Enter a shared reason
and confirm. A blacklisted location or contact also hides linked opportunities.
Blacklisting an opportunity leaves the contact and location available for
other bookings. Existing Gmail drafts and messages stay in Gmail.

Published application opening dates and verified deadlines require a source URL
and excerpt identifying the relevant cycle. The application deadline may fall in
the preceding calendar year. The event date must match its event year. Editing unrelated
notes does not silently refresh a date's verification timestamp.

## Import a watchlist and location list

Under **Booking → Leads → Import leads**, upload each CSV or JSON file separately.
Choose a destination, click **Continue**, and check the selected columns. The
preview preselects supported directory fields. Unchecked columns are discarded.

- **Review peers, locations and opportunities** lets you accept or reject each suggestion.
- **Import directly (skip Review)** saves trusted records when you click **Import directly**.
  It also accepts matching pending imports from the file. Existing values are preserved
  and empty fields can be filled. Only incomplete opportunities and conflicts need
  individual review. When a performance date or contact is missing, the available
  location and contact details are still saved. Malformed files show a row error
  and roll back the upload.
- **Research these leads with Lead Search** queues selected text for AI research.
  The first two destinations use no OpenAI requests.

Import the files in either order. A peer's `linked_master_lead_ids` lists
semicolon-separated location `lead_id` values. Links become active when both records
are approved in the same band. Open the suggestion to supply any missing performance
date or booking contact. Reimporting identical accepted rows skips them. Rejected
rows stay rejected. Suppressions apply to both direct and reviewed imports.

## Home base and outreach

In **Settings → Band home base**, a site admin can enter decimal latitude and
longitude for the current band. Use negative longitude west of Greenwich.
The search center under **Booking → Preferences → Search Information** remains
independent and continues to control research and opportunity ranking.

Distances are great-circle miles. Opportunities and gigs use their own location.
Contacts and peers use the nearest linked location, including venues from peer gigs.
Review uses coordinates in the suggestion. Clear the mileage filter to include
unmapped rows. When OpenCage is configured, saving or accepting a location with
missing coordinates queues a lookup. **Find location coordinates** also works
from an opportunity with an unmapped location.

Leave **Maximum outreach distance** blank for unlimited mileage. With a limit,
the opportunity location must be mapped and in range. Every To, Cc and Bcc address
must also match an active contact with an in-range location. BandMate checks this
at preview, approval and delivery. Changing a list filter never changes this limit.

## Research lifecycle and limits

Only a manager creates/approves research scopes. Approval expires after 15 minutes,
is actor/group-bound and creates one idempotent job. Queued work expires after two
days. Feature, role, cancellation, credential generation and lease ownership are
rechecked before provider operations and before storing results. No network calls
occur in page renders or database transactions. Ten research jobs per band per UTC
day are allowed, including scheduled jobs and failed attempts to run approved work.

Gmail scopes include inclusive UTC dates, up to 20 simple keywords (no arbitrary
Gmail operators), 1–100 new messages and 1–365 days' retention. Search matches any
approved keyword. Each worker slice lists at most five messages and checkpoints
progress after each message. History enumeration is capped at 20 pages/2,000 changed
IDs before targeted rescan; search caps at 100 pages. Reaching a limit does not
advance the stored history checkpoint. Narrow dates/keywords for further imports.
Repeated messages and previously removed messages do not create new candidates.

Only selected headers, correspondent addresses, thread/message references and up
to 1,000 characters of Gmail's snippet are stored. No full body/attachments are
requested. All results enter review; email dates never become application/event
dates. Import approval does not authorize disclosure to OpenAI; AI extraction
requires a separate per-candidate preview and consent. Changed import scope causes
a fresh targeted search rather than reusing an unrelated history checkpoint.

Public sources must use HTTPS on port 443. Every DNS address must be public; the
socket connects to a validated IP while TLS verifies the original hostname.
Redirects repeat safety/role/suppression checks and cannot cross hosts. Robots
disallow/rate policies, non-200 responses other than absent robots, compressed
responses and unsupported content types fail closed. Limits: four request hops,
15-second socket timeout, 30-second body-read budget, 64 KB robots and 1 MB source.
No authenticated social scraping, browser challenges or login bypass is supported.

JSON-LD Event/MusicEvent/Festival fields yield at most 20 review candidates;
otherwise a page title/excerpt becomes one lead. Event `startDate` is not an
application deadline. Structured evidence is retained with proposals. Unchanged
findings deduplicate; changed evidence returns to review without overwriting
human records. Source text cannot authorize actions. Blocked sources need manual
review or an approved alternative URL.

Candidate acceptance requires an editor/manager to review the opportunity form.
An observed contact address can be explicitly saved, with band-local email dedupe
and suppression checks. No candidate automatically sends mail or publishes a gig.

## Suppression, retention and export

**Booking → Blacklist** lists this band's hidden locations, contacts and
opportunities. An opportunity appears once, with every matching reason and
the names of any linked locations or contacts responsible for hiding it.
Choose **View restriction** to open the matching rule. **Manage restrictions
& opt-outs** also shows rules without a matching record and opt-outs that
remain in effect after visibility has been restored.

Managers blacklist stable record identities, email addresses, exact URLs, domains
or name/city pairs. Aliases survive renames/merges and stop rediscovery. Linked
blacklisted entities hide opportunities and Calendar overlays. Restoring visibility
preserves opt-outs. Clearing an opt-out is a separate manager action requiring a
reason documenting renewed permission; it does not clear an active blacklist.

The scheduler purges expired imported email even when Booking is OFF. Email/evidence
views and exports also enforce expiry before displaying retained content. Removal
clears references, candidate content/AI analysis and copied Gmail evidence and keeps only
content-free dedupe hashes. Observed Gmail history deletions use the same cleanup.
Manager removal cancels pending imports. Human-reviewed contact/opportunity fields
and notes remain separate, as disclosed before removal. Backups follow the operator's
retention policy; deleting live excerpts does not erase old backups.

Managers can export same-band records/evidence/reminders/suppressions or retained
mail metadata as JSON. Responses are `no-store`; credentials are never included.
These exports are review aids, not a replacement for a secured database backup.

## Reminders and scheduling

Follow-ups, published application dates, event dates and predicted windows appear
as read-only Booking overlays in the existing Calendar. Completed reminders drop
out of Calendar. Booking-disabled/non-role users cannot see private overlays.
No overlay creates a Google Calendar mutation or modifies an ICS row.

A successful public-source run can be explicitly enabled for daily, weekly or
30-day revisits of that exact URL. Scheduled sources remain linked from Research & review even when
their original run falls outside the recent-run list. Disabling a schedule prevents
future enqueues; cancel any already-queued run separately. Losing manager access
or disabling Booking disables its schedule when next due; re-enable deliberately
after restoring access. There is no automatic recurring Gmail import or AI call.

```sh
.venv/bin/python manage.py booking_enqueue_due
.venv/bin/python manage.py booking_worker --once
```

The first command only enqueues/cleans locally; the second can contact providers
for approved work. Run against staging only after configuring authorized accounts.
Retryable public-source/import transport/429/5xx failures back off, with at most
four consecutive failed slices. AI calls are not automatically retried. UI errors
are sanitized codes. Cancellation/revocation cannot undo a remote
read already in flight, but results cannot be stored after the final gate fails.

## Provider boundaries and remaining acceptance

Search returns unverified leads; following a result requires a separate approved
public-source fetch. Coordinates require review before they affect location data.
Public artist gigs remain separate from the band's own opportunities. AI facts
require exact supporting quotes and remain unverified suggestions; nothing is
automatically promoted into records, contacts or deadlines.

Operators must configure provider accounts, quotas and reviewed model prices,
verify provider plan/storage terms, and complete live-provider and staging LXC
acceptance. See [discovery providers](DISCOVERY_PROVIDERS.md) and
[current acceptance](PHASE_3_DISCOVERY_ACCEPTANCE.md). Reviewed drafts, sending,
reply threading and explicit calendar publication belong to Phase 4.
