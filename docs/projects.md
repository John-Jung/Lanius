# Projects

At launch, choose a temporary project or a named project. Each named project
has its own database and data directory under `~/.lanius/projects/`, so captured
traffic, scope, proxy settings and open tabs stay separate. Use **Settings >
Project > Switch** to return to the chooser. The previous single-database
workspace remains available as **Previous work**.

Open **Advanced** before starting a project to set the primary proxy bind
address and port. **Use project listener** restores the project's listener
configuration for the next start. **Disable MCP at startup** turns off the
desktop engine's MCP endpoint. The API port in the same panel is the port the
Lanius window uses to reach the engine. These startup preferences are stored
on this device.

Use **Save project…** next to **Temporary project** to name the current
workspace and keep working. The project appears in the chooser with its
captures, open tabs, settings and browser profile. Closing or switching away
from a temporary project asks whether to save it, delete it, or return to your
work.

To keep a named project somewhere else, such as an encrypted volume or a
client folder, use **Change…** under **Save location** when creating it.
Lanius creates a new folder named after the project inside the chosen folder
and stores the database and browser data there; the project list still finds
it from `~/.lanius/projects/`. If that folder is unavailable, for example on a
drive that is not connected, the project stays in the list but will not open
until the folder is back.

Closing the window or quitting Lanius saves pending Replay and Decoder edits
before stopping the engine. A progress circle stays visible while saving and
cleaning up. If saving fails, the window stays open so you can retry or cancel.

## Backups and exports

Work is saved as you go. **Settings > Project > Back up complete database**
downloads a consistent SQLite snapshot with every HTTP body and WebSocket
message.

In the desktop app, both JSON exports and the complete database backup open a
**Save As** dialog. Choose the folder and filename there; cancelling leaves no
export file. Pending tab edits are saved before exporting. A failed download
does not replace an existing backup at the selected path.

The JSON export is intended for sharing smaller projects: it holds at most
100,000 HTTP flows, omits WebSocket messages, and its readable body encoding
cannot preserve arbitrary binary bytes. Projects above that limit receive an
error instead of a silently shortened JSON export. A second JSON button leaves
the capture out when you only want to pass on a scope and a set of requests.

**Import project** accepts JSON exports and `.sqlite`, `.sqlite3`, or `.db`
Lanius backups. SQLite restores the complete capture, including binary bodies,
WebSocket messages, bookmarks, issues and saved payload lists. Older backups
are upgraded on a temporary copy; the selected file is left unchanged.
Lanius checks the backup before stopping capture, then pauses the proxy during
restoration. HTTP History reloads from the restored project.

Importing a project also replaces the open Replay and Decoder tabs. Pending
writes from the previous workspace finish before the import starts, and tabs
absent from the imported project are cleared.

**Import Lanius / Burp settings** accepts a capture-free Lanius settings JSON
or a Burp settings JSON. A Burp import converts target scope, HTTP Match &
Replace rules, active proxy listeners, HTTP protocol preferences, capture
scope restriction, and an unauthenticated SOCKS route. Credentials, client
certificates, TLS bypasses, extensions, macros, scheduled tasks, and
destination-specific upstream routes are never imported. Unsupported entries
among otherwise convertible rules and routes are counted in the result.

You can also drop either settings file anywhere on the Lanius window. Lanius
shows the detected source and counts before applying it. Dropping a file on the
startup project chooser creates a named project from the filename; dropping it
inside an open project keeps that project's captured HTTP history. No change is
made until the confirmation is accepted.

## Cleaning up

Use **Settings > Project > Compact project > Response body cleanup** to
remove only recorded HTTP response bodies. Filter by local capture dates,
content type, or stored body size. Both selected calendar dates are included.
**Keep bookmarked response bodies** is on by default. The preview counts each
matching response and estimates which body bytes can be freed. A shared
body contributes to that estimate only if every reference is selected.

Cleanup preserves the request body, headers, original response size, URL
and timing. The deleted response body can no longer appear in search,
previews or downloads. Enable **Shrink the database file after cleanup** to
return unused pages to disk. If the free-space check blocks rebuilding the
file, body cleanup can still free pages for future captures to reuse.

The same screen shows which captured targets use space. Select targets to
remove their requests and compact the database, or compact only to reclaim
pages freed earlier. The preview shows request counts and the confirmation
names what will be deleted.
During cleanup, the screen shows the current database step and elapsed time.
The deletion step also shows the share of selected requests processed; search
index optimization and database rebuilding do not have a reliable percentage.

Lanius shares byte-identical static HTTP response bodies within each project.
Eligible bodies are at least 1 KiB and come from successful GET requests for
assets such as scripts, stylesheets, images, media, fonts, and WebAssembly.
Each capture keeps its URL, headers, timings, and access to the original body.
History uses a compact trigram index and still matches literal text in bodies
and headers.

Existing projects migrate their saved responses and search index on first open.
Large projects can take minutes. An interrupted upgrade resumes from its last
committed batch. Use **Compact database only** afterward to return freed pages
to disk.

In direct SQLite queries, a shared response has a `flows.response_body_id`
pointing to `flow_response_bodies.id`. Read `flow_response_bodies.body` for
shared responses and `flows.response_body` for inline responses.

### HTTP History search index

**Settings > Project > Compact project > HTTP History search index** can index
URLs, headers, and other metadata without indexing HTTP bodies. Changing the
setting rebuilds the index for existing history and applies to future captures.
Captured bodies stay available. Use **Compact database only** after the rebuild
to reclaim space on disk. The setting travels with Lanius project backups and
JSON exports.

In metadata mode, enter a term in HTTP History and select **Search bodies too**
to search the stored payloads with the current filters. This scan may take
longer, especially when a term is rare. Editing the term returns to the index
until you select **Search bodies too** again.

HTTP History uses a separate table of small summary rows, so listing requests
does not read large request or response bodies. This table is built once when
an older project is opened or imported.
Request and response bodies larger than 8 MiB remain available in the capture
but are skipped by both text search modes to keep each row bounded.

## Settings that travel with a project

Scope rules, Match &amp; Replace rules, upstream proxy chains, upstream CA
certificates, upstream certificate exceptions, the project-wide certificate
verification choice and the Lockdown project switch are stored in the project
database, so they are included in exports. Importing a project keeps the
current CA trust, certificate exceptions and verification choice. Appearance,
shortcuts and other machine-level choices are not. See [settings.md](settings.md).
