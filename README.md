# ITHub

IT asset management and request tracking for medium-to-large organizations.

- **Assets**: a unique asset tag, assigned org, installation location, owner, status, and admin-defined metadata (MAC address, serial number, and so on). Edits use optimistic locking, so two technicians can't silently overwrite each other.
- **CSV import and export**: managers and administrators download the asset list (with its current filters) as CSV, edit it in a spreadsheet, and import it back to create or update many assets at once.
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
| Manage orgs | | | ✓ |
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
  events/       EventBus protocol + in-process bus, transactional outbox + dispatcher, handlers
  db/           engine (SQLite pragmas: WAL, foreign keys) and ORM models
  auth/         Argon2 hashing, CSRF, FastAPI dependencies (current user, require_permission)
  web/          routes, Jinja2 templates, static files
  main.py       composition root (create_app)
  cli.py        `ithub migrate`, `ithub create-admin`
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
