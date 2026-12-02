# WorldBuilder

WorldBuilder is a multi-agent plugin for Antigravity, Claude Code / Cowork, and Codex that helps you build internally consistent fictional worlds. It stores history, geography, climate, economy, peoples, magic, and folklore as linked Markdown files with YAML frontmatter, runs a checker to catch contradictions, and builds a single-file interactive viewer in 3D and 2D.

Every script uses Python 3.9+ standard library modules plus a vendored copy of PyYAML, with no external runtime dependencies. You can read, edit, and version a world in Git, and run the plugin directly inside desktop agent clients.

## How it works

- Every significant event records its causes and consequences. You can query why something happened (`why`) and what a change would affect (`impact`).
- Myths, legends, customs, and superstitions are modelled as traditions that descend from real events and distort them for named reasons. A causal chain can end in the past and leave only a story behind.
- A magic yes/no flag controls whether supernatural elements are allowed. When magic is off, nothing supernatural gets written, and the checker enforces that rule.
- Generation follows a causal order: geography and climate first, then resources, peoples, economy, history, and folklore, so each layer builds on the previous one.
- The visualiser builds a self-contained `output/world-viewer.html` (with optional `--embed-media` or `--embed-images`), or serves it locally with `--serve [--port 8765]` using a zero-dependency webserver with auto-rebuild and audio streaming. It has 7 views: a 3D causal graph, timeline, cartographic map (procedural Topographic and Parchment terrain, plus an optional painted or custom `world-map.png` backdrop), trade network, climate and life, an artwork gallery (with looping world soundtrack and character voice playback), and a Content reader for generated stories and D&D 5e campaigns with clickable entity links.
- Artwork, maps, and audio connect to fal.ai's official remote MCP server (`https://mcp.fal.ai/mcp-relay`) via browser OAuth, with no API key required. Portraits, landscapes, emblems, coordinate-locked painted maps, ambient soundtracks, and character TTS voices flow straight into the visualiser.
- `skills/writing/scripts/story_campaign.py` assembles spoiler-free, dated short story briefs (anchored to an event, myth or tradition, or era) and D&D 5e-compatible campaign briefs with calibrated party tiers, DCs and CRs, magic-gate rules, faction clocks, and d6/d8 rumour tables drawn from real traditions.

## Install

### Antigravity (Gemini)

Link or copy this repository into your global or workspace plugins folder:

- Global: `~/.gemini/config/plugins/worldbuilder/`
- Workspace: `.agents/plugins/worldbuilder/`

Antigravity automatically discovers `plugin.json`, `mcp_config.json` (fal.ai OAuth MCP), and all 15 skills under `skills/`.

### Claude Code & Cowork

In Cowork, open Customize, go to Plugins, and upload this folder as a zip or add the repository as a marketplace.

In Claude Code:

```bash
claude --plugin-dir /path/to/worldbuilder
```

`.mcp.json` connects the fal.ai OAuth MCP server automatically; sign in via your browser when first prompted.

### Codex

Copy or symlink all skill folders inside `skills/` together into `~/.codex/skills/` (or `.codex/skills/` in a workspace), as the compile and visualiser scripts share the vendored YAML library in `world-validate/scripts/`. For artwork generation, connect the remote fal.ai OAuth MCP server (`https://mcp.fal.ai/mcp-relay`).

## Use

Talk to your agent as usual. The skills load automatically when you ask to start a world, add geography, design an economy or species, check consistency, or visualise your world.

In Claude Code / Cowork, you can also invoke the slash commands directly:

| Command | Skill | What it does |
|---|---|---|
| `/wb-new` | `world-wizard` | Start a project with a few guided questions |
| `/wb-wizard` | `world-wizard` | Full guided or YOLO world creation, validated at each stage |
| `/wb-validate` | `world-validate` | Check the world for contradictions and fix them |
| `/wb-visualise` | `world-visualiser` | Build or `--serve` the interactive HTML viewer (3D graph, timeline, terrain map, trade, life, gallery, content) |
| `/wb-art` | `world-art` | Generate portraits, landscapes, emblems, painted maps, and audio via fal.ai OAuth MCP |
| `/wb-review` | `world-review` | Editorial review of prose against the world |
| `/wb-write`, `/wb-story`, `/wb-campaign` | `writing` | Chapters, dated short stories (event/myth/era), and D&D 5e-compatible campaigns |
| `/wb-compile` | `world-compile` | Export a manuscript as Markdown or HTML |
| `/wb-readability` | `prose-check` | Prose readability statistics |

## Skills

`worldbuilding` (core rules and routing), `world-wizard`, `history-and-events`, `geography-and-climate`, `economy-and-trade`, `peoples`, `magic-systems`, `folklore-and-traditions`, `writing`, `world-review`, `world-validate`, `prose-check`, `world-compile`, `world-visualiser`, `world-art`.

A complete example world, The Lattice (a science-fiction setting with magic off), is in `skills/worldbuilding/assets/example-the-lattice/`.

## Scripts

All scripts require only Python 3.9+ (PyYAML is bundled):

```bash
python3 skills/world-validate/scripts/validate.py <project-dir>
python3 skills/world-validate/scripts/graph.py <project-dir> why <event-slug>
python3 skills/world-validate/scripts/graph.py <project-dir> impact <slug>
python3 skills/world-visualiser/scripts/build_viewer.py <project-dir> [--serve --port 8765]
python3 skills/writing/scripts/story_campaign.py story <project-dir> --event <slug>
python3 skills/writing/scripts/story_campaign.py campaign <project-dir> --era <prefix> --year <Y> --level 1-4
python3 skills/world-compile/scripts/compile.py <project-dir> --format md
python3 skills/prose-check/scripts/readability.py <path>
```

## Development

```bash
make verify
```

Contributor rules are in [AGENTS.md](./AGENTS.md).

## Licence

MIT. The vendored PyYAML is MIT licensed (see `skills/world-validate/scripts/vendor/`).
