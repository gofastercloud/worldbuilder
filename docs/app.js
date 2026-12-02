(() => {
  'use strict';

  // ---- Scroll-reactive borderless header
  const siteHeader = document.getElementById('site-header');
  const syncHeader = () => {
    if (!siteHeader) return;
    siteHeader.classList.toggle('is-scrolled', window.scrollY > 24);
  };
  syncHeader();
  window.addEventListener('scroll', syncHeader, { passive: true });

  // ---- Hero interactive video switcher
  const DEMOS = {
    elderglen: {
      src: 'assets/demos/demo-elderglen-showcase.mp4#t=1.2',
      poster: 'assets/demos/demo-elderglen-showcase.png',
      vtt: 'assets/demos/demo-elderglen-showcase.vtt',
      hasAudio: true,
      caption: '<strong>Realm of Elderglen (narrated walkthrough).</strong> Unmute for voiceover and an auto-ducked orchestral score covering the 3D causal graph, tectonic and Parchment maps, 49 artworks, and the Content reader.',
    },
    '3d': {
      src: 'assets/demos/demo-3d-universe.mp4#t=1.2',
      poster: 'assets/demos/demo-3d-universe.png?v=2',
      caption: '<strong>3D causal universe.</strong> Switch between Constellation, Chronos Helix, Causal Strata, and Orbital Sphere layouts with causal particle streams and radar navigation.',
    },
    dataviz: {
      src: 'assets/demos/demo-dataviz.mp4#t=1.2',
      poster: 'assets/demos/demo-dataviz.png?v=2',
      caption: '<strong>Timeline, map, trade, and life.</strong> Animated Bézier causal arcs, Era Density Scrubber, biome halo atlas, 3-column Trade Sankey, and Ecological Web.',
    },
    gallery: {
      src: 'assets/demos/demo-command-gallery.mp4#t=1.2',
      poster: 'assets/demos/demo-command-gallery.png?v=2',
      hasAudio: true,
      caption: '<strong>Gallery, soundtrack, and voices.</strong> Click <em>Unmute Audio</em> to hear the looping Lyria ambient score and voiced characters (<em>Selene</em> and <em>Lyra</em>) across 20 fal.ai artworks, Lightbox, and Telemetry HUD.',
    },
  };

  const demoVideo = document.getElementById('demo-video');
  const demoTrack = document.getElementById('demo-track');
  const demoCaption = document.getElementById('demo-caption');
  const unmuteBtn = document.getElementById('stage-unmute');

  function syncUnmuteBtn() {
    if (!unmuteBtn || !demoVideo) return;
    const muted = demoVideo.muted;
    unmuteBtn.textContent = muted ? 'Unmute Audio' : 'Sound On';
    unmuteBtn.setAttribute('aria-pressed', String(!muted));
    unmuteBtn.classList.toggle('unmuted', !muted);
  }
  syncUnmuteBtn();

  unmuteBtn?.addEventListener('click', () => {
    if (!demoVideo) return;
    demoVideo.muted = !demoVideo.muted;
    if (!demoVideo.muted) demoVideo.play().catch(() => {});
    syncUnmuteBtn();
  });
  demoVideo?.addEventListener('volumechange', syncUnmuteBtn);

  function syncCaptionTrack(vttSrc) {
    if (!demoVideo || !demoTrack) return;
    const textTrack = demoVideo.textTracks && demoVideo.textTracks[0];
    if (vttSrc) {
      demoTrack.src = vttSrc;
      demoTrack.default = true;
      if (textTrack) textTrack.mode = 'showing';
    } else {
      demoTrack.removeAttribute('src');
      demoTrack.default = false;
      if (textTrack) textTrack.mode = 'disabled';
    }
  }

  const prefersReducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)');
  const syncReducedMotionVideos = () => {
    if (!prefersReducedMotion?.matches) return;
    document.querySelectorAll('video').forEach((video) => {
      video.removeAttribute('autoplay');
      if (!video.closest('.clip-media')) {
        video.controls = true;
      }
      video.pause();
    });
  };
  syncReducedMotionVideos();
  prefersReducedMotion?.addEventListener?.('change', syncReducedMotionVideos);

  document.querySelectorAll('.stage-tab').forEach((btn) => {
    btn.addEventListener('click', () => {
      const key = btn.dataset.demo;
      const d = DEMOS[key];
      if (!d || !demoVideo) return;
      document.querySelectorAll('.stage-tab').forEach((b) => {
        const on = b === btn;
        b.classList.toggle('active', on);
        b.setAttribute('aria-selected', String(on));
      });
      if (unmuteBtn) unmuteBtn.hidden = !d.hasAudio;
      if (!d.hasAudio) demoVideo.muted = true;
      demoVideo.poster = d.poster;
      const srcEl = demoVideo.querySelector('source');
      if (srcEl) srcEl.src = d.src;
      syncCaptionTrack(d.vtt || '');
      demoVideo.load();
      if (!prefersReducedMotion?.matches) {
        demoVideo.play().catch(() => {});
      }
      syncUnmuteBtn();
      if (demoCaption) demoCaption.innerHTML = d.caption;
    });
  });

  // ---- Clip plate poster-first playback
  document.querySelectorAll('.clip-plate').forEach((plate, idx) => {
    const video = plate.querySelector('video');
    const playBtn = plate.querySelector('.clip-play-btn');
    if (!video || !playBtn) return;

    const startClip = () => {
      playBtn.hidden = true;
      video.controls = true;
      if (idx === 2) video.muted = false;
      video.play().catch(() => {});
    };

    playBtn.addEventListener('click', startClip);
    video.addEventListener('ended', () => {
      playBtn.hidden = false;
    });
  });

  // ---- Multi-agent install switcher
  const AGENTS = {
    agy: {
      title: 'Antigravity (Gemini): native plugin and OAuth MCP',
      desc: 'Symlink or clone WorldBuilder into your plugins folder. Antigravity discovers plugin.json, all 15 skills, and mcp_config.json for fal.ai browser OAuth without an API key.',
      code: `git clone https://github.com/gofastercloud/worldbuilder.git ~/worldbuilder\nln -s ~/worldbuilder ~/.gemini/config/plugins/worldbuilder`,
      note: 'Open Customizations, then WorldBuilder to sign in to fal.ai via OAuth, then ask Antigravity to start a world or illustrate an entity.',
      specs: [
        ['Manifest', 'plugin.json auto-discovered'],
        ['Skills', '15 modular skills on demand'],
        ['Media MCP', 'mcp_config.json (fal.ai OAuth)'],
        ['Runtime', 'Python 3.9+ stdlib only'],
      ],
    },
    claude: {
      title: 'Claude Code & Cowork: plugin and slash commands',
      desc: 'Load directly in Claude Code or upload as a Cowork plugin. Includes 11 /wb-* slash commands and .mcp.json configured for fal.ai OAuth.',
      code: `git clone https://github.com/gofastercloud/worldbuilder.git ~/worldbuilder\nclaude --plugin-dir ~/worldbuilder`,
      note: 'In Cowork, open Customize, go to Plugins, and upload the repo zip or add it as a marketplace. Try /wb-wizard, /wb-visualise, or /wb-art.',
      specs: [
        ['Manifest', '.claude-plugin/plugin.json'],
        ['Commands', '11 /wb-* workflow shortcuts'],
        ['Media MCP', '.mcp.json (fal.ai OAuth)'],
        ['Runtime', 'Python 3.9+ stdlib only'],
      ],
    },
    codex: {
      title: 'Codex / ChatGPT: portable skills bundle',
      desc: 'Copy or symlink all 15 skill folders together into your Codex skills directory so compile, visualiser, and usage scripts share the vendored PyYAML library.',
      code: `git clone https://github.com/gofastercloud/worldbuilder.git ~/worldbuilder\nmkdir -p ~/.codex/skills\nln -s ~/worldbuilder/skills/* ~/.codex/skills/`,
      note: 'For artwork generation, add the remote Streamable HTTP MCP server https://mcp.fal.ai/mcp-relay with OAuth.',
      specs: [
        ['Discovery', '~/.codex/skills/* symlinks'],
        ['Shared lib', 'Vendored PyYAML in world-validate'],
        ['Media MCP', 'mcp.fal.ai/mcp-relay (OAuth)'],
        ['Runtime', 'Python 3.9+ stdlib only'],
      ],
    },
  };

  const agentPanel = document.getElementById('agent-panel');
  const agentTabs = Array.from(document.querySelectorAll('.agent-tab'));
  let copyTimer = null;

  async function copyCommand(text) {
    if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch {
        // Fall through to execCommand fallback
      }
    }
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-9999px';
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand('copy');
    } catch {
      ok = false;
    }
    ta.remove();
    return ok;
  }

  function renderAgent(key) {
    const a = AGENTS[key];
    if (!a || !agentPanel) return;
    agentPanel.innerHTML = '';

    const head = document.createElement('div');
    head.className = 'agent-panel-head';
    const h3 = document.createElement('h3');
    h3.textContent = a.title;
    const p = document.createElement('p');
    p.textContent = a.desc;
    head.append(h3, p);

    const wrap = document.createElement('div');
    wrap.className = 'code-wrap';

    const bar = document.createElement('div');
    bar.className = 'code-header';
    const label = document.createElement('span');
    label.className = 'code-label';
    label.textContent = 'Shell';

    const copy = document.createElement('button');
    copy.type = 'button';
    copy.className = 'copy-btn';
    copy.textContent = 'Copy';

    const status = document.createElement('span');
    status.className = 'sr-only';
    status.setAttribute('role', 'status');
    status.setAttribute('aria-live', 'polite');

    bar.append(label, copy, status);

    const pre = document.createElement('pre');
    pre.className = 'code-block';
    const code = document.createElement('code');
    code.textContent = a.code;
    pre.appendChild(code);

    copy.addEventListener('click', async () => {
      const ok = await copyCommand(a.code);
      clearTimeout(copyTimer);
      copy.textContent = ok ? 'Copied!' : 'Copy failed';
      copy.classList.toggle('is-copied', ok);
      status.textContent = ok
        ? `Copied ${a.title} install command to clipboard.`
        : 'Copy failed; select the command text manually.';
      copyTimer = setTimeout(() => {
        copy.textContent = 'Copy';
        copy.classList.remove('is-copied');
        status.textContent = '';
      }, 1600);
    });

    wrap.append(bar, pre);
    const note = document.createElement('p');
    note.className = 'agent-note';
    note.textContent = a.note;

    const mainCol = document.createElement('div');
    mainCol.className = 'agent-main';
    mainCol.append(head, wrap, note);

    const specCol = document.createElement('dl');
    specCol.className = 'agent-specs';
    (a.specs || []).forEach(([k, v]) => {
      const row = document.createElement('div');
      const dt = document.createElement('dt');
      dt.textContent = k;
      const dd = document.createElement('dd');
      dd.textContent = v;
      row.append(dt, dd);
      specCol.appendChild(row);
    });

    const layout = document.createElement('div');
    layout.className = 'agent-layout';
    layout.append(mainCol, specCol);
    agentPanel.appendChild(layout);
  }

  function activateAgent(key, focusTab = false) {
    const target = agentTabs.find((t) => t.dataset.agent === key);
    if (!target) return;
    agentTabs.forEach((btn) => {
      const on = btn === target;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-selected', String(on));
      btn.setAttribute('tabindex', on ? '0' : '-1');
    });
    if (agentPanel && target.id) {
      agentPanel.setAttribute('aria-labelledby', target.id);
    }
    renderAgent(key);
    if (focusTab) target.focus();
  }

  agentTabs.forEach((btn, idx) => {
    btn.addEventListener('click', () => activateAgent(btn.dataset.agent));
    btn.addEventListener('keydown', (e) => {
      let nextIdx = null;
      if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
        nextIdx = (idx + 1) % agentTabs.length;
      } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
        nextIdx = (idx - 1 + agentTabs.length) % agentTabs.length;
      } else if (e.key === 'Home') {
        nextIdx = 0;
      } else if (e.key === 'End') {
        nextIdx = agentTabs.length - 1;
      }
      if (nextIdx !== null) {
        e.preventDefault();
        activateAgent(agentTabs[nextIdx].dataset.agent, true);
      }
    });
  });
  activateAgent('agy');

  // ---- 15 Skills Index
  const SKILLS = [
    ['worldbuilding', 'Core contract, causal procedure, routing table & magic gate'],
    ['world-wizard', 'Guided or YOLO world creation, validated stage by stage'],
    ['geography-and-climate', 'Continents, terrain, biomes, climate profiles, flora & fauna'],
    ['economy-and-trade', 'Resources, currencies, trade routes, guilds & economic shocks'],
    ['peoples', 'Species, races, languages, lineages, factions & characters'],
    ['magic-systems', 'Hard/soft magic rules gated strictly by world_flags.magic'],
    ['history-and-events', 'Calendars, eras, timelines, causes, consequences & traces'],
    ['folklore-and-traditions', 'Myths, customs & taboos derived from real distorted events'],
    ['world-validate', 'Deterministic graph checker: links, lifespans, flags & causality'],
    ['world-visualiser', 'Single-file (or --serve) 3D Graph, Timeline, Terrain Map, Trade, Life, Gallery & Content Reader'],
    ['world-art', 'fal.ai OAuth MCP artwork, painted maps, soundtracks & character voices + cost ledger'],
    ['writing', 'Context-loaded chapters, dated short stories (event/myth/era) & D&D 5e campaigns'],
    ['world-review', '9 editorial personas (continuity, worldrules, pacing, prose…)'],
    ['prose-check', 'Stdlib Flesch-Kincaid, Gunning Fog, dialogue ratio & outliers'],
    ['world-compile', 'Export chapters into clean Markdown or single-file HTML manuscripts'],
  ];

  const SKILL_PHASES = {
    worldbuilding: 'design',
    'world-wizard': 'design',
    'geography-and-climate': 'design',
    'economy-and-trade': 'design',
    peoples: 'design',
    'magic-systems': 'design',
    'history-and-events': 'design',
    'folklore-and-traditions': 'design',
    'world-validate': 'atlas',
    'world-visualiser': 'atlas',
    'world-art': 'atlas',
    writing: 'write',
    'world-review': 'write',
    'prose-check': 'write',
    'world-compile': 'write',
  };

  const skillsGrid = document.getElementById('skills-grid');
  const skillFilterBtns = Array.from(document.querySelectorAll('.skills-filter'));

  function renderSkills(phase = 'all') {
    if (!skillsGrid) return;
    skillsGrid.innerHTML = '';
    SKILLS.forEach(([name, desc], idx) => {
      const itemPhase = SKILL_PHASES[name] || 'design';
      if (phase !== 'all' && itemPhase !== phase) return;
      const item = document.createElement('li');
      item.className = 'skill-item';
      item.dataset.phase = itemPhase;
      const num = document.createElement('span');
      num.className = 'skill-num';
      num.textContent = String(idx + 1).padStart(2, '0');
      const slug = document.createElement('strong');
      slug.className = 'skill-slug';
      slug.textContent = name;
      const sp = document.createElement('span');
      sp.className = 'skill-desc';
      sp.textContent = desc;
      item.append(num, slug, sp);
      skillsGrid.appendChild(item);
    });
  }

  renderSkills('all');
  skillFilterBtns.forEach((btn) => {
    btn.addEventListener('click', () => {
      const phase = btn.dataset.phase || 'all';
      skillFilterBtns.forEach((b) => {
        const on = b === btn;
        b.classList.toggle('active', on);
        b.setAttribute('aria-pressed', String(on));
      });
      renderSkills(phase);
    });
  });

  // ---- Artwork Lightbox
  const lb = document.getElementById('lightbox');
  const lbImg = document.getElementById('lb-img');
  const lbTitle = document.getElementById('lb-title');
  const lbSub = document.getElementById('lb-sub');
  const lbClose = document.getElementById('lb-close');
  let lastTrigger = null;

  function openLb(btn) {
    if (!lb || !lbImg) return;
    lastTrigger = btn;
    lbImg.src = btn.dataset.full || '';
    lbImg.alt = btn.dataset.title || '';
    if (lbTitle) lbTitle.textContent = btn.dataset.title || '';
    if (lbSub) lbSub.textContent = btn.dataset.meta || '';
    lb.hidden = false;
    document.body.style.overflow = 'hidden';
    lbClose?.focus();
  }

  function closeLb() {
    if (!lb || lb.hidden) return;
    lb.hidden = true;
    document.body.style.overflow = '';
    const triggerToFocus = lastTrigger;
    lastTrigger = null;
    if (triggerToFocus && typeof triggerToFocus.focus === 'function') {
      triggerToFocus.focus();
    }
  }

  document.querySelectorAll('.art-plate-btn').forEach((btn) => {
    btn.addEventListener('click', () => openLb(btn));
  });
  lbClose?.addEventListener('click', closeLb);
  lb?.addEventListener('click', (e) => { if (e.target === lb) closeLb(); });
  document.addEventListener('keydown', (e) => {
    if (!lb || lb.hidden) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      closeLb();
    } else if (e.key === 'Tab') {
      e.preventDefault();
      lbClose?.focus();
    }
  });
})();
