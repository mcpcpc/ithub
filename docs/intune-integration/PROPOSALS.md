# Intune / Entra ID integration: design proposals

Draft for discussion, 2026-12-10. Visual mockups: [`mockups.html`](mockups.html) (open it from this folder in a browser; it uses the app's real stylesheet).

## The question

Microsoft Graph can list every Entra ID device in an Intune group, for example:

```
GET https://graph.microsoft.com/v1.0/groups/{group-id}/transitiveMembers/microsoft.graph.device
```

Each org may have several such groups, and some ITHub assets (engineering and test equipment, for example) are never enrolled in Intune. How should ITHub show fleet status (which assets are in Intune, which devices are non-compliant, what's missing on either side) without calling the API more than it needs to?

**Short answer:** sync the groups into a local snapshot on a modest schedule, and render every page from that snapshot (never from Graph). Then build the UI in three phases: a top-level **Fleet** page first (A), Intune state on the asset list and asset page next (B), alerts and history last (C). The one concept every phase needs is a per-asset **"Not managed by Intune"** flag, so engineering assets don't show up as "missing" forever.

---

## 1. What's already in place

**App registration "ITHub Intune Reader"**: single tenant, client credentials (one secret). Application permissions, admin-consented:

| Permission | What ITHub uses it for |
|---|---|
| `GroupMember.Read.All` | List a group's (transitive) members |
| `Device.Read.All` | Read the Entra device properties of those members |
| `DeviceManagementManagedDevices.Read.All` | Read Intune details: serial number, last check-in, primary user |
| `User.Read` (delegated) | Not used by an app-only flow. Safe to remove for least privilege |

All three application permissions are read-only, which is right: ITHub should report on devices and link to the Intune admin center, never change them.

**Configuration (to check).** `Settings` reads only `ITHUB_*` environment variables, with `env_file=None`. Docker Compose reads `.env`, but it only passes through variables listed under `environment:` in `docker-compose.yml`. So the Graph credentials need to:

1. Use `ITHUB_`-prefixed names, for example `ITHUB_GRAPH_TENANT_ID`, `ITHUB_GRAPH_CLIENT_ID` and `ITHUB_GRAPH_CLIENT_SECRET` (a `SecretStr`, so it can't be logged or rendered). I didn't open `.env`, so I haven't checked the names you used.
2. Be added to `docker-compose.yml`'s `environment:` block, as optional variables (`${ITHUB_GRAPH_CLIENT_SECRET:-}`) so the integration stays off until they're set.

Entra client secrets expire (24 months at most). ITHub can't read the expiry date without another permission (`Application.Read.All`), so the proposal adds an optional `ITHUB_GRAPH_SECRET_EXPIRES=2028-06-01` that drives a 30-day warning on the sync page. A `401` during a sync is reported as "client secret expired or revoked".

## 2. What Graph returns, and why we need two calls

| | Entra device (from `transitiveMembers`) | Intune managed device (`/deviceManagement/managedDevices`) |
|---|---|---|
| Identity | `id`, `deviceId`, `displayName` (hostname) | `id`, `azureADDeviceId` (= Entra `deviceId`), `deviceName` |
| **Serial number** | **not available** | `serialNumber` |
| Health | `isCompliant`, `isManaged`, `accountEnabled`, `approximateLastSignInDateTime` | `complianceState`, `lastSyncDateTime` |
| Hardware / OS | `manufacturer`, `model`, `operatingSystem`, `operatingSystemVersion` | `manufacturer`, `model`, `osVersion` |
| People | none | `userPrincipalName` (PII: don't log it) |

The catch: ITHub identifies assets by **serial number and MAC address** (admin-defined metadata fields in `assets.custom_fields`), not by hostname, but the group endpoint doesn't return serials. So:

- **Tier 1, cheap and frequent:** one paged call per group (`$select` the fields above, `$top=999`). This alone gives compliance, enabled/disabled, last sign-in and group membership.
- **Tier 2, once per device:** look up the Intune record by `azureADDeviceId` to get the serial number, batched 20 per `$batch` request. **Serial numbers don't change**, so this runs only for devices the snapshot hasn't seen before. That's the main cost saving.

## 3. Data strategy: how often ITHub calls Graph

| | S1. Live lookup per page view (with TTL cache) | S2. Scheduled snapshot | **S3. Snapshot + on-demand refresh (recommended)** |
|---|---|---|---|
| Graph calls scale with | Page views | Groups × schedule | Groups × schedule, plus capped manual refreshes |
| Fleet view | Needs a full sweep on every cache miss anyway | Instant | Instant |
| Filter, sort, CSV export, paging | Only within what was fetched | Plain SQL | Plain SQL |
| History ("non-compliant since 1 Dec") | None | Yes | Yes |
| Graph down or secret expired | Blank panels and errors | Last good data, labelled "as of" | Same |
| Freshness | Seconds to minutes | Up to the schedule interval | Schedule, or minutes when someone needs it |

**Illustrative budget** (the mockups' numbers: 7 groups, ~1,130 devices, each group under 999 devices):

| Activity | Graph requests |
|---|---|
| One sweep of all groups (tier 1) | 7 (one more per extra 999 devices in a group) |
| Every 6 h | ~28 a day |
| First-ever serial lookup (tier 2) | ~1,130 lookups in ~57 `$batch` calls, once |
| New devices after that | typically 0–20 lookups a day |
| Manual "Refresh" | ≤ 1 per org per 15 min, under a daily soft cap |
| *For comparison, S1:* 10 technicians × 20 asset views a day | 200–400 a day, rising with use |

**Rules the Graph client follows:**

- One sync at a time. A manual refresh is per org and has a 15-minute cooldown after any run that touched that org.
- `$select` only the needed fields; page with `@odata.nextLink`.
- On `429` or `503`, wait for `Retry-After`, back off, and give up after a few tries. A failed run is recorded and the previous snapshot stays in place.
- Fetch one token per run (client credentials: a single POST, no MSAL needed).
- Count every HTTP request, and every `$batch` sub-request, into `intune_sync_runs`, so the cost shown on the admin page is measured rather than estimated.
- Run in-process, like `run_dispatcher` in `main.py` (an asyncio task with the blocking work in `asyncio.to_thread`), behind an `ITHUB_INTUNE_SYNC_ENABLED` setting. The container runs one uvicorn worker today. If that changes, a lease row in `intune_sync_runs` keeps runs single.
- Hide the client behind a small `GraphClient` protocol injected into `create_app`, the same way `notifier` and `hasher` are, so tests use a fake and coverage stays above the 80% gate. The runtime has no HTTP client dependency today. `httpx` is the natural addition; `urllib` works if you'd rather not add one.

## 4. Matching devices to assets

The sync tries these in order. The first unambiguous match wins.

1. **A manual link** (set by a technician). It always wins, and the sync never undoes it.
2. **Serial number:** Intune `serialNumber` compared with the configured metadata field, after trimming and uppercasing. Junk serials that OEMs ship (`To be filled by O.E.M.`, `Default string`, `System Serial Number`, `0`) are ignored.
3. **MAC address** (optional), compared with the MAC metadata field after normalizing.
4. **Hostname**, but only if you add a hostname metadata field.

Ambiguous cases are never linked automatically. They're shown with a reason instead: two assets with the same serial, or a device found in another org's group (a likely wrong org or misfiled device). See "Why it's here" in mockup A4.

## 5. UX proposals

People involved: **admins** configure groups and watch the sync; **managers (technicians)** triage and reconcile; **users** aren't involved at first.

### Every proposal needs this: "Not managed by Intune"

A per-asset flag with a reason (*engineering / test equipment*, *offline or air-gapped*, *no OS*, *managed by another tool*, *other*) and an optional note. It:

- removes the asset from "In ITHub, not in Intune" and from the coverage denominator,
- is set from the Fleet page, the asset form, or in bulk with CSV import (a new `intune` column taking `expected` or `not_managed`),
- goes through `AssetService`, so it's versioned and audited, and it can be reversed.

Without it, every list of missing devices fills up with engineering equipment and people stop reading it.

### A. Fleet: the fleet health home (your idea, refined): mockups A1–A4

**Fleet** gets its own item in the main nav (`/fleet`), between Assets and Requests, rather than a button on the Assets page. It's where a manager or admin goes to check on the fleet, so it should be one click from anywhere, not hidden under another page.

- **Nav (A1):** *Queue · Assets · Fleet · Requests · Locations · Admin*. The nav says "Fleet" and the page title says "Fleet health". On phones it joins the menu.
  - **Who sees it:** managers and admins (`ASSET_VIEW_ALL`). Admins see it from day one, with a first-run state that links to group setup, so the feature can be discovered. Managers see it once at least one group is configured, so they never land on an empty page.
  - **No count badge in the nav.** A number on every page becomes wallpaper, and a permanently red nav item trains people to ignore red. The urgent numbers live on the page itself and, in phase 3, on the Queue's health card.
  - **Queue stays the managers' landing page.** The queue is the work to do; Fleet is the state of things.

- **Overview (A2):** scope filters (org, group), the snapshot time and a **Refresh** button with its cooldown, five stat tiles (coverage %, non-compliant, not seen in 30+ days, in Intune but not ITHub, in ITHub but not Intune), and a **reconciliation bar**. The bar is the Venn diagram of "ITHub assets" and "devices in Intune groups" laid flat: the overlap in the middle is split by health, and the two kinds of gap sit at either end. A by-org table repeats the numbers with a small bar per org.
- **Worklist (A3):** tabs for each question, as saved filters with the URL holding the state. Clicking a row opens a device inspector with the Intune details, the matched asset, **Raise a request** (prefilled) and **Open in Intune admin center**.
- **Reconcile (A4):** both directions. Each row has a **"Why it's here"** reason (left a group on 12 Nov, never enrolled, no serial recorded, found in another org's group), and the actions match the reason: *Link…*, *Not managed…*, *Transfer…*, *Create asset* (opens the normal form, prefilled).

✅ Changes no existing page, so it's low risk. Ships first and validates matching on real data.
⚠️ People have to go and look (a nav item helps, but it's still a separate place); nothing shows on the asset itself until phase 2.

### B. Woven into existing pages: mockups B1–B2

- **Asset list:** an *Intune* column and filter (*Needs attention*, *Non-compliant*, *Not seen*, *Not in Intune*, *Not managed*), done as a `LEFT JOIN`, so paging, sorting and CSV export all work. The export adds read-only columns.
- **Asset page:** an *Intune* side panel. It shows the matched state, *Not in Intune* (with Link / Not managed), *Not managed* (with reason and who marked it), or *org has no groups*. The title gets a red chip only when there's a problem.

✅ Seen in passing, where technicians already work. Uses the same snapshot and tables as A.
⚠️ No fleet-level picture on its own, and two existing templates change.

### C. Exception-driven: mockups C1–C2

- A **Device health** card on the technician queue.
- Intune transitions (compliance changed, linked, left its groups) become domain events through the existing outbox, so they appear in the asset's **History** and reach the `NotificationHandler` with no new plumbing.
- Opt-in, deduplicated **auto-requests**, for example "non-compliant for 7+ days".

✅ Problems come to the technician instead of the technician going to find them.
⚠️ Needs a few weeks of history to set thresholds, and it's noisy if switched on too early.

### Comparison

| | A. Fleet page | B. Woven in | C. Exceptions |
|---|---|---|---|
| Build effort (after the shared sync) | Medium | Small | Medium |
| Graph cost | same for all three: set by the sync, not the UI | | |
| Discoverability | Low to medium | High | Highest |
| Risk to existing pages | None | Low | Low |
| Best for | Audits, reconciliation, management reporting | Day-to-day triage | Staying on top without checking |

### Setup pages (all proposals): mockups S1–S2

- **Admin → Orgs → *org* → Intune groups:** add a group by object ID. **Check group** makes one call to confirm the group exists, fill in its name and device count, and warn if devices overlap with another org's groups.
- **Admin → Intune sync:** the schedule, cooldown, matching rules, token and secret status, recent runs (outcome, devices, changes, requests, duration), and the daily request count against a soft cap.

### Permissions

| Action | Who | Existing permission |
|---|---|---|
| See Fleet and the Intune panels and columns | Managers, admins | `ASSET_VIEW_ALL` |
| Link or unlink a device, mark Not managed, Refresh | Managers, admins | `ASSET_WRITE` |
| Configure groups, see the sync page | Admins | `ORG_MANAGE` |

Regular users see nothing new. Showing users their own device's compliance on Home is a possible later addition.

## 6. Data model sketch (one Alembic migration)

```text
intune_groups        id, org_id → orgs, group_object_id (unique), label, active,
                     device_count, last_synced_at
intune_devices       id, entra_object_id (unique), entra_device_id (idx), managed_device_id,
                     display_name, serial_number (idx), manufacturer, model, os, os_version,
                     account_enabled, is_compliant, is_managed, compliance_state,
                     last_signin_at, last_checkin_at, primary_user_upn,
                     first_seen_at, last_seen_at, non_compliant_since, gone_since
intune_device_groups device_id → intune_devices, group_id → intune_groups   (PK both)
asset_device_links   asset_id → assets (unique), device_id → intune_devices (unique),
                     matched_by ('manual' | 'serial' | 'mac' | 'hostname'), linked_at, linked_by
intune_sync_runs     id, trigger ('schedule' | 'refresh' | 'check'), org_id?, actor_id?,
                     started_at, finished_at, outcome, devices, changes, requests, error
assets (+2 columns)  intune_expected BOOL DEFAULT TRUE, intune_exempt_reason VARCHAR NULL
```

Domain events: `DeviceLinked`, `DeviceUnlinked`, `DeviceComplianceChanged`, `DeviceLeftGroups`, `AssetIntuneExpectationChanged`. Only meaningful transitions emit an event; a moving "last check-in" never does.

Removed devices are kept, with `gone_since` set, so "left *IMG Lab workstations* on 12 Nov" can be shown. They're purged after a retention period (setting).

## 7. Recommended path

0. **Spike, no UI:** an `ithub intune check` CLI command. It authenticates, sweeps the configured groups, looks up serials, and prints device counts, the match rate against assets, the request count and timings. It proves the permissions and serial quality on real data before any UI work, and it's a few hours of work.
1. **Phase 1:** the sync and snapshot, the setup pages (S1, S2), the Fleet page (A1–A4) and the *Not managed* flag.
2. **Phase 2:** the Intune column, filter and asset-page panel (B1, B2).
3. **Phase 3:** the queue card, history events, notifications, then opt-in auto-requests (C1, C2).

## 8. Open questions

1. Is the org → group mapping always one-to-many, or can a single Entra group legitimately span orgs? (The mockups warn about overlap; the alternative is to map by group and then by location or owner.)
2. Which metadata field holds the serial number in production, and roughly what share of deployed assets have it filled in? That decides whether hostname matching is worth adding.
3. Is a 6-hour schedule fresh enough for compliance follow-up, or do you want hourly during business hours (still only ~7 requests per sweep)?
4. Things to confirm in Graph Explorer before building:
   - `managedDevices?$filter=azureADDeviceId eq '…'` returns one device.
   - The cast `transitiveMembers/microsoft.graph.device` accepts `$top=999` and `$select`.
   - Whether `$count` on it needs the `ConsistencyLevel: eventual` header.
5. Who owns rotating the client secret, and when does the current one expire?
6. How long should devices that left their groups be kept?

## Security notes

- The secret comes only from the environment, as a `SecretStr`. It's never rendered, logged or stored in the database. Tokens are kept in memory only.
- Outbound calls go only to `login.microsoftonline.com` and `graph.microsoft.com`. Pages never reach Graph.
- `primary_user_upn` is personal data: show it truncated in the UI, never log it, and leave it out of CSV export unless asked.
- Tenant and client IDs aren't secrets, but keep them out of the repo and these docs anyway. They belong in `.env`.

## Proposal A as built

Proposal A shipped with the setup pages and the "Not managed by Intune" flag. Where the build differs from the sections above:

- **Group setup lives in one place**, Admin → Intune, rather than on each org's page. It also shows the connection, the secret's expiry, the request budget and the last 20 sync runs.
- **Device details have their own page** (`/fleet/devices/{id}`) instead of a side inspector. It's where devices get linked to assets by hand, unlinked, or turned into a new asset (`/assets/new?from_device=…` prefills the serial as the asset tag, plus model and org).
- **The asset tag is the serial number.** Assets are tagged with the device's serial, so the sync matches Intune's `serialNumber` against the asset tag. There's no separate serial field or setting. Matching ignores case, spaces and dashes and skips placeholder serials; two tags that differ only by those separators match neither. On the first real sync, 112 of 125 device serials equalled an asset tag. Assets tagged some other way get linked by hand, and hand links are never overridden. This also answers open question 2.
- **"Mismatched" became its own bucket**: enrolled devices whose asset is retired, in stock, marked not managed, or in another org. Before, these had no home.
- **No group filter on the Fleet page.** The org filter, plus the groups column in the worklists, covered what it was meant for.
- **No new dependency.** The Graph client uses the standard library's `urllib`, with an allowlist of the two Microsoft hosts.
- **Primary user UPNs are shown in full** to IT staff on the device page and in worklists, because they need them to contact the user. They aren't logged or exported to CSV.
- **Devices that leave every group are kept**, marked with when they left (open question 6 is still open), and drop out of every count.
- `ithub intune-sync` runs a sync from the command line.
