---
version: alpha
name: DontPanic
description: "Local operator console for AI coding agents, and the future Kids Muse dashboard. Data-dense web dashboard, dark by default with a light peer. Inherits the Silex base (SILEX-DESIGN-STANDARD.md v1)."
colors:
  primary: "#60A5FA"
  dark:
    background: "#0B0F17"
    surface-1: "#121826"
    surface-2: "#1A2233"
    border: "#283142"
    text-1: "#E8EDF4"
    text-2: "#9FB0C3"
    text-3: "#64748B"
    bucket-needs-auth: "#F87171"
    bucket-needs-decision: "#FBBF24"
    bucket-agent-runnable: "#60A5FA"
    bucket-auto-safe: "#4ADE80"
    bucket-uncertain: "#A78BFA"
    bucket-quiet: "#94A3B8"
    freshness-unproven: "#64748B"
    scope-fleet: "#818CF8"
    scope-project: "#2DD4BF"
    hazard: "#EF4444"
    hazard-on: "#FFFFFF"
  light:
    background: "#FBFCFD"
    surface-1: "#FFFFFF"
    surface-2: "#F1F5F9"
    border: "#E2E8F0"
    text-1: "#0F172A"
    text-2: "#475569"
    text-3: "#94A3B8"
    bucket-needs-auth: "#DC2626"
    bucket-needs-decision: "#D97706"
    bucket-agent-runnable: "#2563EB"
    bucket-auto-safe: "#16A34A"
    bucket-uncertain: "#7C3AED"
    bucket-quiet: "#64748B"
    freshness-unproven: "#94A3B8"
    scope-fleet: "#4F46E5"
    scope-project: "#0D9488"
    scope-global: "#475569"
    hazard: "#DC2626"
typography:
  hero:
    fontFamily: Inter
    fontSize: 48px
    fontWeight: 700
    lineHeight: 1.25
  section:
    fontFamily: Inter
    fontSize: 32px
    fontWeight: 600
    lineHeight: 1.25
  count:
    fontFamily: Inter
    fontSize: 24px
    fontWeight: 600
    lineHeight: 1.25
  title:
    fontFamily: Inter
    fontSize: 18px
    fontWeight: 600
    lineHeight: 1.25
  body:
    fontFamily: Inter
    fontSize: 16px
    fontWeight: 400
    lineHeight: 1.5
  meta:
    fontFamily: Inter
    fontSize: 14px
    fontWeight: 500
    lineHeight: 1.5
  mono:
    fontFamily: JetBrains Mono
    fontSize: 13px
    fontWeight: 400
    lineHeight: 1.5
  provenance:
    fontFamily: Inter
    fontSize: 12px
    fontWeight: 500
    lineHeight: 1.5
rounded:
  comfort: 10px
  dense: 6px
  legacy: 8px
spacing:
  unit: 4px
  space-1: 4px
  space-2: 8px
  space-3: 12px
  space-4: 16px
  space-5: 24px
  space-6: 32px
  space-8: 48px
  comfort-card-pad: 16px
  comfort-row-py: 12px
  comfort-stack-gap: 12px
  comfort-group-gap: 24px
  comfort-meta-gap: 12px
  dense-card-pad: 8px
  dense-row-py: 6px
  dense-stack-gap: 4px
  dense-group-gap: 12px
  dense-meta-gap: 8px
  grid-columns: "24"
  target-min-pointer: 32px
  target-min-touch: 44px
components:
  app:
    backgroundColor: "{colors.dark.background}"
    textColor: "{colors.dark.text-1}"
    typography: "{typography.body}"
  card:
    backgroundColor: "{colors.dark.surface-1}"
    textColor: "{colors.dark.text-1}"
    rounded: "{rounded.comfort}"
    padding: "{spacing.comfort-card-pad}"
  card-hover:
    backgroundColor: "{colors.dark.surface-2}"
  card-border:
    backgroundColor: "{colors.dark.border}"
  text-secondary:
    textColor: "{colors.dark.text-2}"
  text-muted:
    textColor: "{colors.dark.text-3}"
  bucket-needs-auth:
    textColor: "{colors.dark.bucket-needs-auth}"
  bucket-needs-decision:
    textColor: "{colors.dark.bucket-needs-decision}"
  bucket-agent-runnable:
    textColor: "{colors.dark.bucket-agent-runnable}"
  focus-ring:
    backgroundColor: "{colors.dark.bucket-agent-runnable}"
  bucket-auto-safe:
    textColor: "{colors.dark.bucket-auto-safe}"
  bucket-uncertain:
    textColor: "{colors.dark.bucket-uncertain}"
  bucket-quiet:
    textColor: "{colors.dark.bucket-quiet}"
  freshness-unproven:
    textColor: "{colors.dark.freshness-unproven}"
  scope-fleet:
    textColor: "{colors.dark.scope-fleet}"
  scope-project:
    textColor: "{colors.dark.scope-project}"
  armed-terminal:
    backgroundColor: "{colors.dark.hazard}"
  armed-terminal-label:
    textColor: "{colors.dark.hazard-on}"
  light-app:
    backgroundColor: "{colors.light.background}"
    textColor: "{colors.light.text-1}"
  light-card:
    backgroundColor: "{colors.light.surface-1}"
    rounded: "{rounded.comfort}"
  light-card-hover:
    backgroundColor: "{colors.light.surface-2}"
  light-card-border:
    backgroundColor: "{colors.light.border}"
  light-text-secondary:
    textColor: "{colors.light.text-2}"
  light-text-muted:
    textColor: "{colors.light.text-3}"
  light-bucket-needs-auth:
    textColor: "{colors.light.bucket-needs-auth}"
  light-bucket-needs-decision:
    textColor: "{colors.light.bucket-needs-decision}"
  light-bucket-agent-runnable:
    textColor: "{colors.light.bucket-agent-runnable}"
  light-bucket-auto-safe:
    textColor: "{colors.light.bucket-auto-safe}"
  light-bucket-uncertain:
    textColor: "{colors.light.bucket-uncertain}"
  light-bucket-quiet:
    textColor: "{colors.light.bucket-quiet}"
  light-freshness-unproven:
    textColor: "{colors.light.freshness-unproven}"
  light-scope-fleet:
    textColor: "{colors.light.scope-fleet}"
  light-scope-project:
    textColor: "{colors.light.scope-project}"
  light-scope-global:
    textColor: "{colors.light.scope-global}"
  light-armed-terminal:
    backgroundColor: "{colors.light.hazard}"
  dense-card:
    rounded: "{rounded.dense}"
    padding: "{spacing.dense-card-pad}"
---

# DESIGN.md: DontPanic

> Starter draft for review, not yet committed. Token values are read from `Silex-Research/DontPanic` `main` at `f0a31d8`, and the Kids Muse branches were checked up to `forge/kids-release-wo10` at `bf6eccb`. Values marked [PROPOSED] are recommendations, not decisions.

## Overview

DontPanic keeps AI coding agents honest. Its operator console is a calm, serious control room that answers, in order: what needs me, why, can I trust it, and what happens if I act.

- **Baseline:** IBM Carbon Design System for colour roles, type roles and component behaviour, with the Ant Design 24-column grid and spacing scale. Do not mix in a mobile or consumer baseline on this surface.
- **Operator console:** static web dashboard in `dashboard/`, served locally. Dark is the default theme; light is a first-class peer. Two densities, comfort (cards) and dense (rows), switched by `data-density`.
- **Kids Muse dashboard:** no dashboard UI exists yet, on `main` or on the kids branches, and none was found elsewhere. `main` has only the Muse broker (`scripts/dontpanic_orchestrate/muse_broker/`); `forge/kids-release-wo10` adds `threads_dashboard.py`, which returns data projections, "never markup". Once built, the Kids Muse dashboard shares this file's `--dp-*` tokens and baseline.
- Token sources: `dashboard/tokens.css` (semantic `--dp-*`, bucket, freshness, scope, run-state and hazard tokens, type, density), `dashboard/lib/tokens.js` (theme and density controller), `dashboard/core.css` (legacy variables, spacing and type scales), `dashboard/legacy-theme-bridge.css` (maps legacy names to `--dp-*`), and `docs/design/operator-console-redesign.md` §2 and §8.

## Colors

Dark values first, then light. Front matter groups them as `colors.dark.*` and `colors.light.*`.

- **Neutrals:** background #0B0F17 / #FBFCFD; surface 1 #121826 / #FFFFFF; surface 2 #1A2233 / #F1F5F9; border #283142 / #E2E8F0; text 1 #E8EDF4 / #0F172A; text 2 #9FB0C3 / #475569; text 3 #64748B / #94A3B8.
- **Action buckets:** needs auth #F87171 / #DC2626; needs decision #FBBF24 / #D97706; agent-runnable #60A5FA / #2563EB; auto-safe #4ADE80 / #16A34A; uncertain #A78BFA / #7C3AED; quiet #94A3B8 / #64748B.
- **Freshness:** fresh, aging and stale reuse the green, amber and red bucket hues; unproven #64748B / #94A3B8, drawn as a hollow ring. Filled dot means proven; hollow ring means asserted.
- **Scope:** fleet #818CF8 / #4F46E5; project #2DD4BF / #0D9488; global uses text 3 in dark and #475569 in light.
- **Run state:** running, waiting, conflicted and complete reuse blue, amber, red and green; idle uses text 3.
- **Primary (alias):** #60A5FA, the dark agent-runnable blue, named `primary` only because the format expects a primary colour; DontPanic has no separate brand colour.
- **Hazard:** #EF4444 / #DC2626, label `--hazard-on` #FFFFFF, reserved for the armed terminal only. White on #EF4444 measures 3.76:1 (lint), below 4.5:1 for normal text; fine for large text or glyphs (3:1). Check the armed-terminal label size.
- Legacy pages read `--bg-*`, `--text-*` and `--border`, bridged to `--dp-*`. Legacy accents in `core.css` (`--accent`, `--green`, `--red` and others) are still raw hex.
- Colour is never the only signal: buckets carry a text label and a group position; freshness pairs the dot with a timestamp.

## Typography

Two families with strict roles: Inter (sans) for decisions, titles, labels, body and actions; JetBrains Mono only for literal machine strings such as commands, paths and ids. **Cleanup:** neither font is bundled in the repo, so the system fallbacks render today. Bundle them with their licences, or change the tokens to the fallback stack.

Scale (1.25 ratio): hero 48/700, section 32/600, count 24/600, title 18/600, body 16/400, meta 14/500, mono 13/400, provenance 12/500. Line height 1.5 for body, 1.25 for headings and counts. Prose is capped at 72ch. A legacy scale in `core.css` runs 11, 12, 13, 16, 20, 28 px.

[PROPOSED] Express sizes in `rem` so browser zoom and text scaling work to 200%.

## Layout

- **Spacing scale** (`core.css`): 4, 8, 12, 16, 24, 32, 48 px, a 4 px base matching Carbon and Ant.
- **Density:** comfort card padding 16, row padding 12, stack gap 12, group gap 24, meta gap 12; dense 8, 6, 4, 12, 8.
- **Grid [PROPOSED]:** Ant Design 24 columns; gutter 24 px desktop, 16 px tablet, 8 px mobile.
- **Breakpoints. Cleanup:** the CSS uses six unrelated breakpoints: 480, 600, 860, 900, 960 and 1100 px. [PROPOSED] Standardise on mobile < 600 px, tablet 600–1023 px, desktop ≥ 1024 px, wide ≥ 1440 px. Pages stack to one column below 600 px; tables scroll horizontally rather than clip.

## Elevation & Depth

No elevation or shadow tokens exist. Surfaces are separated by `--dp-border`. [PROPOSED] Keep surfaces flat and add one shadow token only for floating layers such as menus and the terminal dock.

## Shapes

Radius `--dp-radius` is 10 px in comfort and 6 px in dense; legacy `--radius` is 8 px. Scope is shown as a 3 px left accent bar. Focus ring is 2 px in agent-runnable blue.

## Components

- Start from the existing dashboard components before adding new ones.
- **ActionItem:** the atom, rendered as a comfort card or a dense row with the same fields.
- **Armed terminal:** the only place hazard red appears.
- **States:** loading, empty, stale or unproven, and error states for each page. Stale is the honest fallback when data has not been rebuilt.

## Do's and Don'ts

- Do use `--dp-*` and the semantic meaning tokens. Don't reuse hazard red for a bucket or status.
- Do pair every colour signal with a word or glyph.
- Don't put debug labels in shipped UI. Don't add animated UI kits, shaders or 3D.

### No hardcoded off-token styling

Use only `dashboard/tokens.css` and the `core.css` scale variables. No raw hex, `rgb()`, or arbitrary px spacing, radius or font size in component or page CSS. `dashboard/tests/unit/tokens.test.js` enforces this for `dashboard/components/` only.

**Cleanup:** raw hex remains in six CSS files: `dashboard/pages/architecture/architecture.css` (141), `dashboard/pages/what-now/what-now.css` (26), `dashboard/pages/health/health.css` (9), `dashboard/pages/settings/settings.css` (9), `dashboard/terminal-dock.css` (8) and `dashboard/pages/mission-control/mission-control.css` (3). [PROPOSED] Move them to tokens and extend the test to all dashboard CSS.

### Rendered-screenshot visual check

Before handoff or approval, serve the dashboard and capture browser screenshots at desktop, tablet and mobile widths, in dark and light themes and both densities, including empty, loading, error or stale, and armed terminal states. Playwright already captures architecture snapshots (`dashboard/tests/playwright/`). Inspect alignment, whitespace, hierarchy, contrast and overflow. A UI change is never signed off from code alone.

### Seat workflow

- **Design** owns this file and the tokens, and reviews rendered screenshots against it.
- **Engineering** reads this file before any UI change, builds on tokens, and attaches the screenshots above.
- **Review** flags off-token values and checks the screenshots for alignment, whitespace, hierarchy, contrast and responsiveness.

## Motion (Silex)

- Every animation has a purpose: feedback, state change, spatial continuity or explanation. UI motion stays under 300 ms and animates only transform and opacity.
- CSS transitions first; at most one motion library.
- The running state uses a slow pulse. `prefers-reduced-motion` turns the pulse into a static ring and stops transitions (`dashboard/components/action-item.css`).

## Accessibility (Silex)

- Targets: 32 × 32 px minimum for pointer controls [PROPOSED, Carbon compact controls]; 44 × 44 CSS px on touch web.
- Text at least 4.5:1; UI glyphs and control borders at least 3:1, in both themes (spec §8).
- Full keyboard path for the core loop, with a visible focus ring. Focus order follows the reading order.
- Works at 200% zoom.

## Honesty and content (Silex)

- No fake data in shipped UI: no invented counts, statuses or freshness. Sample content in design files is marked "Example".
- Unproven or stale data is shown as unproven or stale, never as current. Unknown values are shown as unknown.
- Evidence and provenance lines name their source and when it was checked.
