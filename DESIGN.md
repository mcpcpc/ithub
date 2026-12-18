# ITHub frontend design

How the ITHub web UI is built and how it should look, feel and behave. This
describes the frontend as it is today: when you add a page, match what's here;
when you deliberately change a rule, update this file in the same commit.

Source of truth for the values below: `src/ithub/web/static/app.css`. If this
document and the stylesheet disagree, the stylesheet wins and this file is
stale.

## Principles

1. **A calm work tool.** Neutral greys, one accent colour, colour used only to
   carry meaning (status, danger, focus). No decoration for its own sake.
2. **Server-rendered first, enhanced second.** Every page and every action
   works with JavaScript disabled. htmx and `app.js` make things faster and
   smoother; they never make them possible.
3. **No build step.** Everything the browser loads is a committed file in
   `static/` — no Node, no bundler, no CDN. Third-party assets ship with their
   licence beside them.
4. **Office and on-site phones are equal citizens.** Technicians use this on a
   phone in a server room. Every view has a deliberate small-screen layout, not
   just a squeezed desktop one.
5. **Accessible by default.** Real labels, real buttons, focus that's always
   visible, errors that announce themselves. See [Accessibility](#accessibility).
6. **Plain language.** Copy talks to people ("Waiting for someone in IT to pick
   this up"), not about database rows. History is rendered by `presenters.py`
   as sentences, never as raw field diffs.

## Stack

| Piece | What | Where |
|---|---|---|
| Templates | Jinja2, server-rendered | `src/ithub/web/templates/` |
| Shared context, filters | `render()`, `is_htmx()`, flash, date filters | `src/ithub/web/templating.py` |
| Styles | One hand-written stylesheet, no preprocessor | `static/app.css` |
| Interactivity | htmx 2.0.11 (vendored) | `static/htmx-2.0.11.min.js` |
| Progressive enhancements | ~50 lines of vanilla JS | `static/app.js` |
| Icons | Lucide, as a single SVG sprite | `static/icons.svg` |
| Fonts | Inter (UI), JetBrains Mono (tags, MACs, code), self-hosted woff2 | `static/fonts/` |

`app.css` and `app.js` are cache-busted with `?v={{ app_version }}`, so bump
the version when you ship frontend changes.

### Constraints from the Content Security Policy

`security.py` sends `default-src 'self'; script-src 'self'; style-src 'self'`.
In practice:

- **No inline `<script>`, no inline `style="…"`, no `on*=` handlers.** Put CSS
  in `app.css` and behaviour in `app.js` (or an htmx attribute).
- htmx is configured with `allowEval: false` and `allowScriptTags: false`
  (see the `htmx-config` meta tag in `base.html`), so `hx-on`, `js:` values
  and scripts in swapped HTML don't run.
- No external fonts, images or scripts. `img-src` allows `data:` (used by the
  `<select>` chevron).

## Visual language

### Colour

Light theme only (`color-scheme: light`). All colours are CSS custom
properties on `:root`; use the token, never a new hex value.

| Role | Tokens | Use |
|---|---|---|
| Page & surfaces | `--bg` `#f7f7f8`, `--surface` `#fff`, `--surface-hover`, `--surface-sunken` | Page background, panels/tables, hover rows, active nav, callouts |
| Text | `--ink` `#16181d`, `--ink-2` `#464b55`, `--ink-3` `#676d79` | Primary, secondary, tertiary/meta text. `.subtle` = ink-2, `.muted` = ink-3 |
| Lines | `--line`, `--line-strong`, `--line-input` | Dividers, button borders, input borders (darker for 3:1 contrast) |
| Accent | `--accent` `#4f46e5` (indigo), `-hover`, `-soft`, `-ink` | Primary buttons, links, focus ring, avatar, "IT" badge |
| Danger | `--danger` `#b42318`, `-hover`, `-soft` | Destructive buttons, errors, required asterisk |
| Status chips | `--chip-{blue,green,amber,red,grey,violet}` + `-bg` + `-dot` | Status chips, alerts, and the Fleet bar/legend swatches only |

Status colour mapping (in `_macros.html`) — keep these consistent everywhere:

| Asset status | Tone | Request status | Tone |
|---|---|---|---|
| In stock | blue | Open | blue |
| Deployed | green | In progress | amber |
| In repair | amber | Fulfilled | green |
| Retired | grey | Rejected / Cancelled | grey |

Intune health and Fleet reconciliation buckets (`m.intune_health`, the
`.fill-*` classes):

| Bucket | Tone |
|---|---|
| Compliant | green |
| Not seen recently | amber |
| Non-compliant | red (`--chip-red*`; the only status red — `--danger` stays for errors and destructive actions) |
| Not in Intune | grey dot |
| Not managed | grey background, dashed outline (`.chip-outline`) |
| Mismatched | blue |
| Not in ITHub | violet |

Violet is used only for **Not in ITHub**; keep it reserved for statuses rather
than decoration. The Fleet colours are only CVD-distinguishable with their
labels, so a bar always ships with its legend (or table) and every segment has
a `<title>`.

### Typography

- Base: **Inter 14px / 1.5**, weights 400/500/600 only, with `cv11` and `ss01`
  enabled (single-storey `a`, open digits).
- Scale: `h1` 20/28 semibold, slightly negative tracking; `h2` 14/20 semibold;
  `h3` 13/20 semibold. Table text 13px, table headers and meta 12px. There's no
  bigger type than `h1` — this is a dense tool, not a marketing page.
- **Monospace** (`.tag`, `.mono`, `code`): asset tags, MAC/IP addresses, CSV
  column names. An asset tag is *always* rendered with `.tag` (via the
  `m.asset_tag()` macro, which also decides whether it's a link).
- Numbers that line up (IDs, ages, dates, counts) use tabular figures:
  `.num`, `time` and `.tag` get it automatically.

### Space, shape, depth

- Spacing is on a 4px rhythm (4, 6, 8, 10, 12, 16, 20, 24, 32…). Page gutter is
  `--gutter` (24px, 16px on phones); content max width is `--page-max` 1200px.
- Radii: `--radius` 6px for controls, `--radius-sm` 4px for small bits, 8px for
  panels/tables/menus, `999px` for chips and badges.
- Depth comes from 1px borders, not shadows. The only shadow is
  `--shadow-menu` on dropdown panels.
- Control heights: 32px buttons, 36px inputs on desktop; **40px buttons / 44px
  inputs at 16px font on phones** (tap targets, and no iOS zoom-on-focus).

### Motion

- Transitions are 120ms on colour/border/shadow with `--ease`
  (`cubic-bezier(0.16, 1, 0.3, 1)`); menus fade/slide in over 100ms.
- `prefers-reduced-motion: reduce` turns all animation and transition off.
  Don't add motion that would be needed to understand the UI.

### Icons

Lucide, 16px (`.icon`) or 14px (`.icon-sm`), `stroke="currentColor"` so they
take the text colour. Always via the macro:

```jinja
{{ m.icon("wrench") }}            {# 16px #}
{{ m.icon("map-pin", "icon icon-sm") }}
```

Icons are decorative (`aria-hidden`) — the adjacent text carries the meaning.
An icon-only control needs an `aria-label` (see the mobile menu `summary`).

To add an icon, copy its SVG from the same Lucide version noted at the top of
`icons.svg` and add a `<symbol id="i-<name>" viewBox="0 0 24 24" …>` with the
same stroke attributes as its neighbours. Don't link to a CDN.

Request types each have a fixed icon (`REQUEST_TYPE_ICONS` in
`templating.py`): new asset → package, repair → wrench, transfer →
arrow-right-left, return → undo-2, other → circle-help.

## Layout

### App shell (`base.html`)

- **Sticky top bar** (52px, translucent white with blur): brand mark, main nav
  (Queue/Home · Assets · Fleet · Requests · Locations · Admin ▾), global search, and
  the account menu (avatar with initials).
- **Fleet** appears only when Intune is connected (`intune_enabled`) and the
  user can see every asset (`ASSET_VIEW_ALL`); **Admin › Intune** needs
  `ORG_MANAGE`.
- Nav items appear only when the user has the permission (`can(P.…)`). The
  first item is labelled **Queue** for staff and **Home** for users — same URL,
  different landing page.
- **Global search**: `/search?q=…`, placeholder "Tag, serial, MAC or
  #request", **`/` focuses it** from anywhere that isn't a text field.
- Flash messages render at the top of `<main>` on the next full page load.
- Footer shows only the version.
- Below 820px the nav and account menu collapse into one hamburger menu, and
  the search drops to its own full-width row.

### Page anatomy

Every page under `{% block content %}` follows the same skeleton:

```
crumbs           (detail/edit pages only)  Assets › FIN-LAPTOP-1042 › Edit
page-header      h1 + .lede on the left, .page-actions on the right
[alerts]         error summary / conflict warning
body             one of the layouts below
```

- **List page**: `.toolbar` (search + filters) → `.result-meta` (count,
  "Clear filters", "Export CSV") → `.table-wrap` table → `m.pager`.
- **Detail page**: `.split` — main column (panels and `.section`s: metadata,
  related requests, comments, history) + a 300px `<aside class="panel">` of
  properties (`.props` definition list) and actions. On phones the aside moves
  **above** the main column, so status and actions come first.
- **Asset page** (`assets/detail.html`): the one page for an asset *and* the
  Intune device linked to it. Each fact has one home: the header has the
  tag, the asset status chip, the Intune health chip and the asset's name; the
  aside has ITHub's properties (and an Intune line only when something needs
  explaining); the Overview's Intune panel has what the scheduled sync stored
  (no Graph calls). `nav.tabs` (`?tab=overview`, `intune`, `requests`,
  `history`) carries the request count. The Intune tab reuses the
  `fleet/_device_*.html` partials. A linked
  `/fleet/devices/{id}` redirects to the asset's Intune tab, so the Fleet
  device page only ever shows devices with no asset.
- **Form page**: one `<form class="panel">` made of `.form-section`s (an `h2`, a
  `.hint`, then a two-column `.form-grid`), ending in a `.form-actions` bar
  (Cancel left via `.spacer`, primary right). `.narrow` (560px) for short forms.
- **Auth/error pages**: centered card (`.auth-shell`/`.auth-card`,
  `.error-page`).

At most **one primary button per view**: the thing you most likely came to do
(New request, Save, Start work). Everything else is a default or ghost button.

## Components

Reach for these before writing new CSS. Most have a macro in
`templates/_macros.html`; import it with
`{% import "_macros.html" as m with context %}` (already done in `base.html`).

| Component | Markup / macro | Notes |
|---|---|---|
| Button | `.btn`, `.btn-primary`, `.btn-danger`, `.btn-danger-solid`, `.btn-ghost`, `.btn-sm`, `.btn-block`, `.link-btn` | Icon goes before the label. Links styled as buttons are fine for navigation; mutations are always a `<form method="post">` |
| One-click action | `m.action_form(action, label, cls, confirm=…, fields=…)` | POST with CSRF. Passing `confirm` makes it a boosted htmx form with a confirm dialog — use it for anything destructive or irreversible |
| Text / select / textarea / checkbox | `m.input`, `m.select`, `m.textarea`, `m.checkbox` | Wire up label, required `*`, hint, error and `aria-describedby`/`aria-invalid` for you |
| Error summary | `m.error_summary(errors, labels)` | Top of every form that can fail; links jump to the field |
| Conflict warning | `.alert-warning` + `saved=` on fields | Optimistic-lock conflicts: keep the user's input, show "Saved by someone else: …" under changed fields |
| Alert | `.alert` + `-success` / `-error` / `-warning` / `-info` | Leading icon, short sentence |
| Callout | `.callout` | Neutral "what's going on" explainer (request detail sidebar) |
| Status chip | `m.asset_status(v)`, `m.request_status(v)`, `m.inactive(active)` | Never hand-pick a chip colour for a status |
| Request type | `m.request_type(v)` | Icon + label |
| Asset tag | `m.asset_tag(asset)` | Links only if the viewer can open it — no dead links to 404s |
| Dates | `m.age(dt)` (`3d`), `m.when(dt)` (`2 Dec 2026`) | Both are `<time datetime>` with the full UTC timestamp in `title` |
| Panel | `.panel` › `.panel-head` / `.panel-body` / `.props-side` | White card, 1px border, 8px radius |
| Section | `.section` › `.section-head` (`h2` + `.count`, optional link) | Spacing between stacked blocks on a page |
| Table | `.table-wrap` › `table.table` with a visually hidden `<caption>` | See phone layout below |
| Tabs | `nav.tabs` with `aria-current="page"` and `.badge` counts | Real links (`?view=…`), not JS tabs |
| Menu | `details.menu` › `summary` + `.menu-panel` | No JS needed to open; `app.js` adds Escape and click-outside |
| Empty state | `m.empty(icon, title, text, action_url, action_label)` | Says why it's empty and what to do next; differs for "no results" vs "nothing yet" vs "not allowed" |
| Pager | `m.pager(page, request, noun)` | "1–25 of 140 assets", Previous/Next preserve the query string |
| History timeline | `m.history(items)` | Grouped by Today / Yesterday / date; long change lists collapse into `<details>` |
| Comments | `requests/_comments.html` | Staff get an "IT" `.staff` badge |
| Card list | `ul.cards` › `li.card-row` | The user home page's "Your equipment" |
| Stat tiles | `ul.tiles` › `li.tile` (or `a.tile` when it opens a worklist) with `.tile-label`, `.tile-value`, `.tile-sub` | Fleet overview headline numbers; 5 → 3 → 2 columns as the page narrows. |
| Segmented bar | `m.fleet_bar(segments, label, tall=…)` + `m.bar_bracket(start, end, below=…)` | SVG rects sized with `x`/`width` attributes (the CSP forbids inline styles); 2px surface gap between parts, `<title>` per part, `role="img"` with a summary label |
| Legend | `ul.legend` › `li` with `.swatch.fill-<bucket>` | Every segmented bar has one; numbers in `--ink`, labels in `--ink-2` |
| Intune health | `m.intune_health(v)`, `m.device_name(device)` | Same never-hand-pick rule as the other status chips |
| Panel pair | `.panel-pair` › two `.panel`s | Side-by-side panels in a page's main column (the device page's Intune details); one column from 1024px down |
| Meter | `svg.meter` › `rect.meter-track` + `rect.meter-fill` sized with `width` | A one-value bar (storage used); SVG for the same CSP reason as the segmented bar |
| Match note | `.match-note.match-ok` / `.match-warn` + icon | Under a value, compares it with ITHub's own record ("Matches the asset's MAC address") |

## Responsive behaviour

Two breakpoints, desktop-first:

- **≤1024px**: narrower sidebar (260px) and search (220px).
- **≤820px (phone)**:
  - Hamburger menu; full-width 40px search.
  - `.split` collapses to one column with the aside first; `.form-grid` to one
    column.
  - Larger controls (see [Space](#space-shape-depth)); page-action and
    form-action buttons stretch to fill the row; `.form-actions` becomes
    **sticky** at the bottom of the viewport.
  - Toolbar filters hide behind a **Filters** toggle (`data-filters-toggle`),
    but stay open if any filter is active (`data-active` on the `<select>`).
  - **Tables become stacked cards.** `thead` is hidden and each `tr` becomes a
    flex/grid block. Use the helper classes on cells to arrange them:
    - `card-grid` on the `tr` with `c-lead`, `c-trail`, `c-line2`, `c-line3`
      on the cells (assets list), or `req-row` with `c-title`, `c-asset`,
      `c-age`, … (requests table);
    - `hide-sm-cell` for columns that would be redundant, `only-sm` for a
      combined summary cell shown only on phones;
    - `data-label="Owner"` to prefix a cell's value with its label.
  - `.hide-sm` / `.show-sm` swap inline text (e.g. "Assigned to me" → "Mine").

When you add a table, check it at 375px wide before you're done. (Headless
Chrome/Edge won't open a window narrower than ~500px; frame the page in a
375px-wide iframe instead of trusting `--window-size=375,…`.)

## Interaction patterns (htmx)

htmx is used narrowly, for a handful of interactions where a full reload would
feel slow. Each one also works as a plain form.

| Pattern | Where | How |
|---|---|---|
| Live search & filters | Assets list, Requests list | `form.toolbar` with `hx-get` to the same URL, `hx-target="#…-results"`, `hx-trigger="input delay:250ms, change, submit"`, `hx-push-url="true"`. The route returns only `_results.html` when `HX-Target` matches; otherwise the full page. A `<noscript>` Search button covers no-JS |
| Dependent select | Location options on the asset and request forms | `hx-get` an `_options.html` fragment when the org changes |
| Inline comment | Request detail | `hx-post` swaps the `#comments` section's `outerHTML`; validation errors re-render in place |
| Deferred panel | Device page's Intune details | The partial renders with "Loading…" placeholders and `hx-get` + `hx-trigger="load"` + `hx-swap="outerHTML"`; the route does the slow work (a Graph read) and returns the same partial without the trigger, so it loads once |
| Confirmed actions | `m.action_form(confirm=…)`, password reset | `hx-boost` + `hx-confirm`, `hx-push-url="false"` so the URL doesn't change |

Rules:

- **Partials** are templates named with a leading underscore
  (`_results.html`, `_comments.html`, `_options.html`). The full page
  `{% include %}`s the same partial, so there's one source of markup.
- Every htmx request carries the CSRF token via `hx-headers` on `<body>`.
- `responseHandling` in `base.html` swaps 2xx/3xx, 401/409 and 422 responses
  (so validation errors render) and treats other 4xx/5xx as errors without
  swapping. An expired session gets `HX-Redirect: /login` (`errors.py`).
- In-flight feedback is CSS only: the results area dims to 60% after 80ms and
  the search icon pulses (`.htmx-request`). htmx's own indicator styles are off.
- `historyCacheSize: 0` — pages carry access-scoped data, so htmx doesn't keep
  snapshots in localStorage (pages are also `Cache-Control: no-store`).

## Forms and validation

- Forms post with `novalidate`; the server validates and re-renders with
  status **422**, the user's input preserved, an `error_summary` at the top
  (focused on load by `app.js`), and a message under each bad field.
- Required fields show a red `*` (hidden from screen readers; `required` is
  the real signal).
- Successful mutations **redirect (303)** and flash a one-line confirmation —
  Post/Redirect/Get, so refresh never resubmits.
- Optimistic locking: edits carry a hidden `version`. On conflict, show the
  amber "Someone else saved this…" alert and the other person's values under
  each differing field, keeping the user's own input in the form.
- Destructive actions confirm first and say what will happen in the
  confirmation ("Reject #12? It closes for good and the requester is
  notified.").

## Accessibility

- Skip link to `#main`; landmarks (`header`, `nav[aria-label]`, `main`,
  `aside[aria-label]`); breadcrumbs are a labelled `nav` with
  `aria-current="page"`.
- Every input has a `<label>` (visually hidden in toolbars). Hints and errors
  are linked with `aria-describedby`; invalid fields get `aria-invalid`.
- Visible focus everywhere: 2px accent outline on `:focus-visible`, plus a soft
  focus ring on inputs.
- Current nav item / tab: `aria-current="page"`, not just a colour.
- Result counts are `aria-live="polite"` so live search announces results.
- Tables have a (visually hidden) `<caption>` and `scope="col"` headers.
- Status is never colour-only: chips always include their text label.
- Text contrast: `--ink-3` on white and `--line-input` borders are chosen to
  meet WCAG AA (4.5:1 text, 3:1 UI). Re-check if you change them.

## Content and tone

- Sentence case for everything: headings, buttons, menu items ("New asset",
  not "New Asset").
- Buttons say what they do: "Raise a request", "Take it", "Start work",
  "Mark fulfilled", "Check file".
- Page ledes explain scope in one sentence, adapted to the viewer ("Every
  tracked asset." vs "Assets in your org and assets assigned to you.").
- Empty states and callouts explain what happens next, not just that
  nothing's there.
- Records the user can't see return 404 — the UI never hints they exist
  (hence `asset_visible()` before linking).
- Dates: `2 Dec 2026` / `2 Dec 2026, 14:05 UTC`; ages: `now`, `12m`, `5h`,
  `3d`, `6w`. All times are UTC.
- Use `—` for an empty value in tables and "Unassigned" for a missing
  owner/assignee.

## Adding a page — checklist

1. Extend `base.html`; set `{% block title %}`.
2. Use the page anatomy above: crumbs (if nested), `page-header` with an `h1`
   and lede, then a list/detail/form layout.
3. Build from macros and existing classes; add CSS to `app.css` only for
   genuinely new components, in the matching section, using tokens.
4. Gate links and actions with `can(P.…)`; the route must enforce the same
   permission.
5. Make it work without JavaScript first; add htmx only if a full reload is
   noticeably worse, and render a `_partial.html` that the full page includes.
6. No inline scripts or styles (CSP).
7. Check it at 375px wide and with the keyboard only.
8. Add a route test in `tests/test_web.py`.
