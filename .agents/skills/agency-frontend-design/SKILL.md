---
name: agency-frontend-design
description: Vendor-agnostic anti-slop UI, typography, layout, and visual self-verification rules for building polished landing pages, dashboards, and web apps.
argument-hint: "<page, component, or design brief>"
---

**Auto-applied for UI work:** mandatory on every website, landing page, web app, UI, styling, or rendered-media ticket (`$ARGUMENTS`), derived from Google DeepMind `demolab` frontend-design guidance.

## 1. Anti-Slop & Visual Direction
- **Subject-driven palette:** derive colours, surfaces, and contrast rhythm from the domain — avoid generic dark-slate + neon purple glows or beige/rust defaults unless requested.
- **No UI clutter:** avoid decorative pill badges, eyebrow kickers above every heading, floating icon chips, fake `<div>` product mockups, and nested cards-inside-cards.
- **Structure over chrome:** prefer whitespace, alignment, typography, and 1px hairlines over stacked drop-shadows and glowing borders.

## 2. Typography Discipline
- **Font cap:** at most **2 font families** (expressive display/sans + monospace for code); avoid falling back to generic system/Inter defaults when a purposeful pairing fits.
- **Scale cap:** at most **3 consistent scales** (`>= 13px` readable body text).
- **Contrast:** meet WCAG AA across all text, controls, and captions.

## 3. Layout & Hero Composition
- **Match the page type:** dashboards/docs/data apps open directly into the working interface without centered hero banners; landing pages favour bold edge-to-edge openings over boxed 50/50 splits.
- **Compact navigation:** keep desktop nav on one clean horizontal line.
- **Edge-to-edge bleed:** bleed hero surfaces cleanly to `y = 0` behind a borderless header, adding surface separation on scroll.

## 4. Mandatory Visual Self-Verification
Never declare UI work done from unit tests or HTML source alone:
1. Invoke the `/browser` subagent to render the local URL at desktop and mobile viewports and capture screenshots.
2. **Inspect the rendered screenshots directly** (alignment, contrast, overflow, spacing, hierarchy) and fix defects before handing off to `reviewer`.
3. Attach the screenshot path and visual-check summary to ticket/PR notes for `reviewer`.
