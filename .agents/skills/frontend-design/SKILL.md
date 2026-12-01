---
name: frontend-design
description: Vendor-agnostic anti-slop UI, typography, layout, and visual self-verification rules for building polished landing pages, dashboards, and web apps.
argument-hint: "<page, component, or design brief>"
---

**Auto-applied for UI work:** these rules are mandatory and automatically loaded on every website, landing page, web app, UI, styling, or rendered-media ticket (`$ARGUMENTS`), not only when `/frontend-design` is explicitly invoked. Derived from Google DeepMind `demolab` frontend-design guidance; works identically across Claude Code, Antigravity, and Codex.

## 1. Anti-Slop & Visual Direction
- **Subject-driven palette:** derive colours, surfaces, and contrast rhythm from the actual domain and materials of the project — never default reflexively to dark-slate + neon purple glows or generic beige/rust templates unless explicitly requested.
- **No UI clutter:** avoid decorative pill badges, eyebrow kickers above every heading, floating icon chips, fake product mockups built from styled `<div>`s, and nested "Cardocalypses" (cards inside cards).
- **Prefer real structure over chrome:** use whitespace, alignment, typography, and subtle 1px hairlines rather than stacked drop-shadows and glowing borders.

## 2. Typography Discipline
- **Font cap:** at most **2 font families** (e.g. one expressive display/sans + one monospace for code). Avoid falling back to plain system/Inter defaults when a purposeful pairing fits better.
- **Scale cap:** at most **3 consistent body/heading scales** with clear hierarchy (`>= 13px` minimum readable body text).
- **Contrast:** maintain WCAG AA contrast on all text, interactive controls, and muted captions.

## 3. Layout & Hero Composition
- **Match the page type:** skip traditional centered hero banners for dashboards, docs, or data-dense apps — open directly into the working interface. For landing pages, prefer a bold, edge-to-edge opening composition over a boxed 50/50 split.
- **Compact navigation:** keep desktop navigation on a single clean horizontal line with clear brand hierarchy.
- **Edge-to-edge bleed:** let hero surfaces or visuals bleed cleanly to the top edge (`y = 0`) behind a borderless header, adding surface separation on scroll.

## 4. Mandatory Visual Self-Verification
Never declare UI work done from unit tests or HTML source alone:
1. Render the page locally and capture a screenshot (desktop + mobile viewport if responsive).
2. **Inspect the rendered screenshot directly** (check alignment, contrast, overflow, spacing, and visual hierarchy) and fix any defects before handing off to `reviewer`.
3. Include the screenshot path or visual check summary in the ticket/PR notes so `reviewer` can verify the rendered output too.

## 5. Runtime-Native Visual Capture
Choose the capture mechanism native to your runtime:
- **Antigravity:** invoke the `/browser` subagent to render the local URL at desktop and mobile viewports and inspect the captured screenshots.
- **Claude Code:** use Playwright MCP or Chrome DevTools MCP (falling back to headless Playwright CLI when no browser MCP is attached) to capture and inspect desktop and mobile views.
- **Codex:** run headless Playwright CLI (for example `npx playwright screenshot`) to capture desktop and mobile screenshots, then open and inspect the rendered image files directly.
