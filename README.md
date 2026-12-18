# ITHub

IT asset management and request tracking for medium-to-large organizations.

- **Assets**: a unique asset tag, assigned org, installation location, owner, status, and admin-defined metadata (MAC address, serial number, and so on). Edits use optimistic locking, so two technicians can't silently overwrite each other.
- **CSV import and export**: managers and administrators download the asset list (with its current filters) as CSV, edit it in a spreadsheet, and import it back to create or update many assets at once.
- **Fleet health (Intune)**: optional. ITHub reads each org's Entra device groups from Microsoft Graph on a schedule, matches each device to the asset whose tag is its serial number, and shows coverage, non-compliant and stale devices, devices with no asset record, and assets missing from Intune.
- **Requests**: users raise new-asset, repair, transfer, return or other requests. IT staff assign them, work them (open → in progress → fulfilled / rejected) and discuss them in comments.
- **RBAC**: administrator, manager (IT technician) and user roles. Regular users only see assets in their own org (or assigned to them) and only their own requests.
- **Event-driven**: every change emits a domain event through a transactional outbox. Handlers build the audit log and send notifications.

Stack: FastAPI, SQLAlchemy 2 + Alembic on SQLite, and server-rendered Jinja2 pages with [htmx](https://htmx.org), one hand-written stylesheet, self-hosted [Inter](https://rsms.me/inter/) and [Lucide](https://lucide.dev) icons. Every front-end file is committed to the repo (licences beside them in `static/`), so there is no Node toolchain.

Technicians land on the request queue (oldest first, one-click "Take it"). The header search on every page opens an asset directly from an exact tag, serial or MAC, or a request from `#12`; press `/` to focus it.

## Roles

| Capability | User | Manager (IT technician) | Administrator |
|---|:-:|:-:|:-:|
| View assets | own org + assets they own | all | all |
| Create / edit / retire assets, fill in metadata values | | ✓ | ✓ |
| Import and export assets as CSV | | ✓ | ✓ |
| Maintain installation locations | | own org's | all, including shared |
| See Fleet health, refresh it, link devices to assets | | ✓ | ✓ |
| Manage orgs; map Intune groups to orgs | | | ✓ |
| Define metadata fields | | | ✓ |
| Submit requests; comment on / cancel their own | ✓ | ✓ | ✓ |
| See all requests, assign them, change their status | | ✓ | ✓ |
| Manage user accounts and roles | | | ✓ |
| Browse the audit log | history of assets they can see | ✓ | ✓ |

Records a user may not see return **404**, not 403, so their existence isn't revealed.

## CSV import and export

**Export**: on the Assets page, *Export CSV* downloads every asset matching the current search and filters. The file is UTF-8 with a byte order mark, so Excel shows accented characters correctly.

**Import**: *Assets → Import* takes a CSV with one asset per row. The first row names the columns:

| Column | Contains |
|---|---|
| `asset_tag` | Always needed. A row with an existing tag updates that asset; any other tag creates one. Tags can't be renamed by import. |
| `name` | Name or model |
| `status` | `in_stock`, `deployed`, `in_repair` or `retired` (the labels shown in the app work too) |
| `org` | The org's code or name |
| `location` | A location's name, from the asset's org or a shared one |
| `owner` | The owner's username, or empty for none |
| `version` | Written by the export. If the asset has changed since, the row is refused, so an old export can't overwrite someone's newer edit. Empty it to skip the check. |
| `<field key>` | One column per active metadata field, named by its key. Yes/no fields take `yes` or `no`. |

- New assets need `status`, `org` and `location`. When updating, a column left out of the file keeps its current values, and an empty cell clears the value.
- Every row is checked with the asset form's rules. If any row has a problem, nothing is saved and the page lists each problem by line and column. *Check file* runs the same checks and reports what would be created and updated, without saving anything.
- Each created or updated asset gets its usual audit history entry, attributed to whoever imported the file.
- Files may be comma- or semicolon-separated, and must be UTF-8 and at most 1 MB (about 5,000 assets); split bigger ones.
- On export, text starting with `=`, `+`, `-` or `@` gets a leading `'`, so spreadsheets don't run it as a formula. Import removes the `'` again.

## Fleet health (Intune)

The **Fleet** page compares each org's assets with the devices in its Entra ID device groups (nested groups included). It is read-only towards Microsoft: ITHub never changes anything in Entra or Intune.

**Connect it** (once):

1. In Entra ID, register an app and grant it the *application* permissions `Device.Read.All`, `GroupMember.Read.All` and `DeviceManagementManagedDevices.Read.All`, with admin consent. Optionally add `User.ReadBasic.All` so a device's page can name the users who signed in to it (without it they show by object ID). Create a client secret.
2. Set `ITHUB_GRAPH_TENANT_ID`, `ITHUB_GRAPH_CLIENT_ID`, `ITHUB_GRAPH_CLIENT_SECRET` and, so ITHub can warn before it lapses, `ITHUB_GRAPH_SECRET_EXPIRES` (`YYYY-MM-DD`). Restart ITHub.
3. **Admin → Intune**: add each device group's object ID and the org it belongs to (*Check group* shows its name and device count first). An org can have several groups. *Sync now* fetches them straight away.

**How often it calls Graph.** Pages read the snapshot the last sync stored, with one exception below. A full sync runs every 6 hours (`ITHUB_INTUNE_SYNC_INTERVAL_HOURS`) and costs about one request per group per 999 devices, plus one `$batch` request per 20 *new* devices to look up their Intune details (details are refreshed weekly). The exception: memory, processor, OS edition, BIOS, TPM, IP address, join type and recent sign-ins exist only on Graph's beta endpoint, one device at a time, so a device's page reads them when someone opens it, after the page has loaded. That costs one request, plus one per user to name, at most once an hour per device; the reads count towards the daily budget and stop when it's used up. Managers can refresh one org or all of them from the Fleet page, at most once per 15 minutes per scope, and refreshes stop for the day after 500 requests (`ITHUB_INTUNE_DAILY_REQUEST_BUDGET`). Throttled requests wait as long as Graph's `Retry-After` asks. Every run is listed under Admin → Intune with its request count. `ithub intune-sync` runs one from the command line.

**What the Fleet page counts.** Deployed and in-repair assets in orgs that have groups. Assets are tagged with the device's serial number, so an asset is *matched* when a device whose serial is its tag (ignoring case, spaces and dashes) is in one of its org's groups, and then *compliant*, *non-compliant*, or *not seen recently* (no sign-in for `ITHUB_INTUNE_STALE_DAYS`, default 30). Other buckets: *Not in Intune* (with the reason; an asset whose tag isn't its serial lands here until someone links it by hand), *Not in ITHub* (a device with no asset; create the asset from the device page), *Mismatched* (enrolled, but the asset is retired, in stock, marked not managed, or in another org), and *Not managed* — assets someone marked as not expected in Intune (engineering kit, offline devices), which stay out of the coverage figure. Links can also be made or removed by hand (from the device's page, or Unlink on the asset's page); a device unlinked by hand isn't re-linked by serial. A linked device has one page, its asset's: the Overview summarizes what the last sync read from Intune and the Intune tab holds the full device details.

The snapshot stores what a device's page shows: device names, models, compliance and last sign-in; Wi-Fi and Ethernet MAC, IMEI, phone number and carrier; storage, encryption, threat level and enrollment details; the primary user's name, UPN and email; and, once someone has opened the page, the beta details above and the users who recently signed in. It stores nothing else from Graph. On a device's page, the MAC addresses are checked against the asset's MAC address fields, and Intune's primary user against the asset's owner.

**Behind a proxy that inspects HTTPS?** If *Check group* says it couldn't verify Microsoft Graph's certificate (`self-signed certificate in certificate chain`), the network re-signs HTTPS with its own root CA, which the container doesn't trust. Ask for that root CA as a PEM file, mount it into the container and point `ITHUB_CA_FILE` at it (see `docker-compose.yml`). It is added to the system's trusted CAs, not swapped in for them. Alternatively, have `login.microsoftonline.com` and `graph.microsoft.com` exempted from inspection. Never turn verification off: the client secret travels over this connection.

## Run with Docker

```bash
echo "ITHUB_SECRET_KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')" > .env
docker compose up -d --build
docker compose exec ithub ithub create-admin --username admin   # prompts for a password
```

Open http://localhost:8000 and sign in. Then, as the administrator:

1. **Admin → Orgs**: create your orgs.
2. **Admin → Metadata fields**: define fields such as *MAC address* (type MAC address) or *Serial number*.
3. **Admin → Users**: create technicians (manager role) and users (user role, with an org).
4. **Locations**: add installation locations. Give each one an org, or leave it shared by every org. Managers add and edit their own org's locations; shared ones are admin-only. An asset's form offers only its org's locations plus the shared ones.

The container applies database migrations on every start. Data lives in the `ithub-data` volume at `/data/ithub.db`.

**Behind HTTPS** (recommended for production), terminate TLS at a reverse proxy and set `ITHUB_COOKIE_SECURE=true`.

**Backups**: use SQLite's online backup, which is safe while the app runs:

```bash
docker compose exec ithub python -c "import sqlite3; s=sqlite3.connect('/data/ithub.db'); d=sqlite3.connect('/data/backup.db'); s.backup(d)"
docker compose cp ithub:/data/backup.db ./ithub-backup.db
```

## Configuration

All settings are environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `ITHUB_SECRET_KEY` | — (required to serve) | Signs session cookies. At least 16 characters; keep it secret. |
| `ITHUB_DATABASE_URL` | `sqlite:///./ithub.db` (`sqlite:////data/ithub.db` in Docker) | SQLAlchemy database URL |
| `ITHUB_COOKIE_SECURE` | `false` | Send the session cookie over HTTPS only |
| `ITHUB_SESSION_MAX_AGE` | `28800` | Session lifetime in seconds (8 h) |
| `ITHUB_DISPATCH_INTERVAL` | `1.0` | Seconds between outbox delivery runs |
| `ITHUB_PAGE_SIZE` | `50` | Rows per page in lists |
| `ITHUB_GRAPH_TENANT_ID`, `ITHUB_GRAPH_CLIENT_ID`, `ITHUB_GRAPH_CLIENT_SECRET` | empty (Fleet off) | The Entra app registration ITHub reads Intune data with |
| `ITHUB_GRAPH_SECRET_EXPIRES` | — | The client secret's expiry date; Admin → Intune warns 30 days ahead |
| `ITHUB_CA_FILE` | — | PEM file of extra CA certificates to trust for calls to Microsoft (a proxy's root CA); added to the system's |
| `ITHUB_INTUNE_SYNC_ENABLED` | `true` | Run the scheduled sync in-process |
| `ITHUB_INTUNE_SYNC_INTERVAL_HOURS` | `6` | Hours between scheduled syncs |
| `ITHUB_INTUNE_REFRESH_COOLDOWN_MINUTES` | `15` | Minimum gap between manual refreshes of the same scope |
| `ITHUB_INTUNE_DAILY_REQUEST_BUDGET` | `500` | Graph requests per 24 h after which manual refreshes stop |
| `ITHUB_INTUNE_STALE_DAYS` | `30` | Days without a sign-in before a device counts as not seen recently |

## CI/CD

- **CI** (`.github/workflows/ci.yml`) runs on every pull request. The `main` ruleset requires its four checks to pass before a PR can merge, so CI doesn't run again on `main`. It has two jobs:
  - black, ruff, and the test suite with coverage, on Python 3.12, 3.13 and 3.14
  - a Docker smoke test: it builds the image with `docker compose`, waits for `/healthz`, creates an admin through the CLI, and checks that the sign-in page renders
- **CD** (`.github/workflows/release.yml`) runs only when you **publish a GitHub release**. It re-runs CI, then checks that the release tag matches `__version__` in `src/ithub/__init__.py`, so `1.2.0` must be tagged `v1.2.0`. It then pushes a multi-arch image (amd64 and arm64) to GitHub Container Registry as `ghcr.io/<owner>/ithub:<version>` and `:<major>.<minor>`, plus `:latest` for releases that aren't prereleases.
- **Dependabot** (`.github/dependabot.yml`) opens weekly update PRs for the Python dependencies, the pinned GitHub Actions and the Docker base image. The vendored front-end files (htmx, Inter, JetBrains Mono, Lucide icons) aren't covered and are updated by hand.

To cut a release:
1. Bump `__version__` and merge it to `main`.
2. Create a release on GitHub with the tag `v<version>`.
3. Wait for the "Release" workflow to finish.

The first push creates the package on GHCR, where it is private by default; change its visibility under the package settings if needed.

## Local development

Requires Python 3.12+.

```bash
python -m venv venv
source venv/bin/activate            # Windows PowerShell: .\venv\Scripts\Activate.ps1
pip install -e ".[dev]"

export ITHUB_SECRET_KEY=dev-only-secret-key-change-me
ithub migrate                       # creates ./ithub.db
ithub create-admin --username admin
uvicorn ithub.main:create_app --factory --reload
```

Checks:

```bash
black --check .
ruff check .
python -m unittest discover
python -m coverage run -m unittest discover && python -m coverage report
```

Tests use in-memory SQLite and fakes only: no network, no external services, no live database.

### Schema changes

Edit `src/ithub/db/models.py`, then generate and review a migration:

```bash
alembic revision --autogenerate -m "describe the change"
```

`tests/test_runtime.py` fails if the models and migrations drift apart.

## Architecture

```
browser ──► web/routes ──► services ──► SQLite (entity rows + outbox_events, one transaction)
             (HTML, CSRF,   (RBAC, policy,          │
              auth deps)     domain rules)          ▼
                                   OutboxDispatcher (background task, every 1 s)
                                           │ publishes to EventBus
                               ┌───────────┴────────────┐
                        AuditLogHandler           NotificationHandler → Notifier
                        (audit_log table)         (LogNotifier by default)
```

```
src/ithub/
  domain/       pure rules: roles & permissions, visibility policies, metadata validation,
                request state machine, domain events (no I/O)
  services/     one service per aggregate: checks permissions, applies rules, writes rows
                and the outbox event in the same transaction
  integrations/ Microsoft Graph client (stdlib HTTP, retries, $batch); tests use a fake
  events/       EventBus protocol + in-process bus, transactional outbox + dispatcher, handlers
  db/           engine (SQLite pragmas: WAL, foreign keys) and ORM models
  auth/         Argon2 hashing, CSRF, FastAPI dependencies (current user, require_permission)
  web/          routes, Jinja2 templates, static files
  main.py       composition root (create_app)
  cli.py        `ithub migrate`, `ithub create-admin`, `ithub intune-sync`
migrations/     Alembic migrations
tests/          unittest suites; tests/fixtures/ has fakes and fake data
```

**Design notes**

- **Why server-rendered pages + htmx?** It uses one language and one toolchain (Python, black, ruff, unittest), with no npm dependency churn and no separate SPA whose API contract can drift. RBAC is enforced in exactly one place, and every page is testable with FastAPI's `TestClient`. htmx adds live search and in-place comment posting without a build step.
- **Events.** Events are recorded in the outbox inside the same transaction as the change, so none are lost if the process dies. Delivery is at-least-once: the audit handler is idempotent (keyed on the event id), and failed deliveries are retried up to 10 times with the error recorded on the outbox row. The `EventBus` and `Notifier` protocols allow swapping in a broker (Redis, RabbitMQ) or real notifications (email, Teams) without touching services.
- **One worker.** SQLite allows one writer at a time and the dispatcher runs in-process, so the app runs a single uvicorn worker. Moving to PostgreSQL would need more than a new `ITHUB_DATABASE_URL`: asset search uses SQLite's `json_each` and a Unicode `casefold()` function the app registers on each connection, and running multiple workers would need the dispatcher to claim outbox rows.
- **Sessions.** The signed cookie holds only an opaque token; sessions live in the `user_sessions` table. Signing out, a password change or reset, and deactivation revoke them on the server, so a copied cookie stops working at once.
- **Concurrency.** Asset edits use a version number, and request status and assignment changes only apply if the request is still in the state the user saw, so two technicians can't both close the same request. A conflicting asset edit comes back with the user's changes kept and the saved values shown beside them.
- **Metadata.** Custom field values are stored as JSON on the asset and validated against the active definitions. A field's key and type are fixed once created. Retiring a field hides it from forms but keeps existing values.
- **Privacy.** Events, audit entries and logs carry ids and change sets only. Profile edits (name, email) are recorded as "changed" without values. Access logs are disabled in the container because they include client IPs and query strings. The default `LogNotifier` logs ids at INFO on the `ithub.events.handlers` logger, which the app sends to stderr. SQL errors never include bound parameters.

## Not included yet

These are possible next steps: a JSON REST API with API tokens, SSO (OIDC/LDAP: authentication sits behind `AuthService` and `PasswordHasher`), email/Teams notifiers, and login rate limiting.
