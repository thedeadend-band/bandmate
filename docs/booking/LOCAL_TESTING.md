# Persistent local test instance

From the repository root, use the existing virtual environment:

```sh
.venv/bin/python ops/local_test.py setup
.venv/bin/python ops/local_test.py run
```

Open **http://127.0.0.1:8000**. Usernames and generated passwords are in
`.local-test/login.txt` (private, ignored by Git). Sign in as `localmanager` and
choose **Local Test Band**. You may also see the migration-created Default group;
use the explicitly named test bands for this walkthrough.

The launcher always uses `.local-test/db.sqlite3` and separate songs, uploads,
static files, caches, wizard staging and encryption keys. It does not modify the
repository's original `db.sqlite3` or songs. Data survives server restarts.
Repeating `setup` applies migrations and refreshes static files without resetting
sample records, roles, passwords or edits. The first setup with the South Sound
examples adds them to an existing Local Test Band. All files remain local and ignored by Git.

Stop with **Ctrl+C** in the server terminal. To restart, rerun the `run` command.
Use `run --port 8765` if 8000 is occupied. The listener binds only to 127.0.0.1.
Changes to Python code require restarting this launcher. No system service is installed.

## Suggested walkthrough

1. **Booking → Opportunities:** open Copperline Friday Support Slot to edit
   its stage, notes, and follow-up. Valley Junction Fair North Stage Applications
   has an application link, opening date, deadline, and evidence.
2. **Contacts and Locations:** open Mara Ellison to see two location links,
   and open Copperline Listening Room from the Locations map pin. Hover or focus a
   pin to see its name. The basemap ships with BandMate and works without a tile service.
3. **EPK / Email templates:** edit the band's single press kit URL or a template.
   The South Sound examples are fictional and use reserved addresses,
   phone numbers, and `example.invalid` links.
4. **Outreach:** open the sample draft or create another from the lead. Choose a
   template and verify the EPK link, recipient, subject and complete body.
5. **Opportunities → Confirmed gigs:** open Tideflats Night Market Courtyard Stage, change its setlist/notes, add a rehearsal
   and mark it complete. The linked setlist includes an eight-second quiet test tone
   for player/lyrics/export checks. Upload your own test audio if desired.
6. **Calendar:** inspect rehearsal/reminder overlays. Create/edit/delete local
   events, then use the gig's **Calendar publication** page to explicitly publish,
   update or unlink its event. No Google account is needed for these local actions.
7. **Permissions:** sign out and use `localeditor` or `localviewer`; all three accounts can use Booking and have separate Calendar roles. Only `localmanager` is a
   site administrator. Editors cannot edit manager-owned setlists.
8. **Jobs:** use the play buttons for Peer Search, Gmail Search,
   Location Search, Opportunity Search, and URL Search. Review the scope and approve the run.
   Open **Review** to confirm a suggestion and save it with its linked records.
   With search center coordinates or a unique U.S. Census place name saved in
   Preferences, Location Search can search each nearby U.S. Census place,
   nearest first. The preview shows the places and estimated cost. Each city consumes a request and counts toward
   the band's AI limits, so a wide radius can span several budget periods.
   Set a target for Peer, Location, or Opportunity Search to allow bounded
   follow-up requests. The preview shows the maximum total and average estimate
   at the target. In city-by-city mode, leave the target blank to visit the full list.
   A site admin can configure **Automated Runs** on Jobs. The local launcher
   advances enabled schedules while it runs. Review the sequence and per-run
   dollar limit before enabling a schedule with live credentials.
9. **Independent Calendar:** switch to **Local Control Band (Booking off)**.
   Booking is unavailable; the local Calendar remains editable for manager/editor.

## Provider boundary

The walkthrough starts with no Gmail or Google Calendar connection. Public
keyword search and geocoding are off until configured, and the Gmail sending
quota is zero. The launcher runs OpenAI key tests, manually approved Review AI
jobs, coordinate lookups, and optional Brave Search jobs.
Existing unit/integration tests cover those workflows with mocked transports:

```sh
DJANGO_LOG_LEVEL=ERROR .venv/bin/python manage.py test player booking calendar_integrations
```

Use test accounts and credentials for live integration testing. For Gmail, enable the
Gmail API on a Google Cloud project, configure an OAuth consent screen with your
test account, and create a Web application client. Register
`http://127.0.0.1:8000/booking/gmail/callback/` as an exact redirect URI and
enter the client ID, client secret and registered URI under **Settings → Gmail**.
Use the same host and port throughout sign-in and consent.
In **Settings → OpenAI model allowlist and pricing**, enter the model IDs and
verified rates for the band. Save the OpenAI key and run **Test key connection**
before enabling AI. Re-run the key test after adding a model.
For public AI jobs, choose a model supporting Responses web search and set the
band's search location and radius in **Booking → Preferences**. For Gmail Search,
connect the band's mailbox. It pages through inbox and sent messages and resumes
after the daily request limit resets. Message analysis is subject to the approved
text and token limits, and skips previously analyzed or removed messages.

```sh
# In another terminal, run other approved Booking jobs, including legacy imports
.venv/bin/python ops/local_test.py worker --providers
```

In Settings, enter the OpenAI key and click **Test key connection** before
enabling AI and setting its limits. In Gmail, review and authorize the read-only
connection. The local launcher keeps the Gmail sending quota at zero. See `GMAIL_OAUTH.md`,
`CALENDAR_OAUTH_AND_EDITING.md`, `OPENAI_SETUP.md` and `INSTALL_UPDATE.md` before
setting up that separate profile. The existing audio wizard can contact its own
external services if you explicitly use its search/download features.

## OpenCage and optional Brave Search

Sign in as the band admin and open **Settings → OpenCage**. Enter the
API key and a positive daily lookup limit. Click **Find location coordinates**
on a saved Location or Search Information page with empty coordinates.
Saving a manual location or confirming a reviewed location also queues a lookup
when coordinates are missing.

Configure an optional Brave key and daily limit in **Settings → Brave Search**
if you use the older keyword search. Use an account that permits storing result
URLs, titles, and snippets as leads.
See [Discovery provider settings](DISCOVERY_PROVIDERS.md) and
[Brave's data retention guidance](https://api-dashboard.search.brave.com/documentation/resources/help-feedback).
For a specific public page, use **URL Search** with the band's OpenAI model.

Existing environment settings are supported as fallbacks. For environment-only
Brave or OpenAI testing, run the launcher with `--providers`. The standard
launcher can also load the legacy `.local-test/openai-models.json` fallback.

These are local test credentials and data, not production configuration. The
launcher is designed for one development process; stop it before setup/migration.
