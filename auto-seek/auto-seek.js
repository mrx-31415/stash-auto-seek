(function () {
  "use strict";

  if (window.__autoSeekLoaded) return;
  window.__autoSeekLoaded = true;

  // The server finds the start points (auto_seek.py: frames cut by Stash's
  // ffmpeg, scored by an image model); this script reads them, asks for one
  // when a scene has none yet, and drives the player.
  const PLUGIN_ID = "auto-seek";
  const ENSURED_KEY = "auto-seek:ensured";
  // A scene takes a few seconds on a typical server; a busy one can queue it
  // behind the background task's ffmpeg runs.
  const ANALYSIS_TIMEOUT_MS = 120000;

  // ── pure helpers (tests/plugin/test_auto_seek.cjs) ─────────────────────

  function formatTime(seconds) {
    const s = Math.max(0, Math.round(seconds));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const rest = String(s % 60).padStart(2, "0");
    return h ? `${h}:${String(m).padStart(2, "0")}:${rest}` : `${m}:${rest}`;
  }

  // Stash's sprite VTT: "HH:MM:SS.mmm --> HH:MM:SS.mmm" then
  // "sprite.jpg#xywh=x,y,w,h", one cue per thumbnail.
  function parseVtt(text) {
    const seconds = (stamp) => stamp.split(":").reduce((total, part) => total * 60 + parseFloat(part), 0);
    const cues = [];
    const pattern = /([\d:.]+)\s*-->\s*([\d:.]+)\s*\n[^\n#]*#xywh=(\d+),(\d+),(\d+),(\d+)/g;
    for (const match of text.matchAll(pattern)) {
      cues.push({ start: seconds(match[1]), end: seconds(match[2]), x: +match[3], y: +match[4], w: +match[5], h: +match[6] });
    }
    return cues;
  }

  function spriteCue(cues, time) {
    return cues.find((cue) => time >= cue.start && time < cue.end) || cues[cues.length - 1] || null;
  }

  // The model's acts as the settings page shows them: [backend name, label,
  // other words a search finds it by]. The backend's names (auto_seek.py
  // ACTS) stay as they are; tests/test_settings_page.py keeps the two in step.
  // Acts the backend drops (DROPPED) aren't listed.
  const ACT_GROUPS = [
    { name: "Tease", acts: [["striptease / tease", "Striptease / tease", "strip show dance pose"]] },
    {
      name: "Foreplay",
      acts: [
        ["kissing", "Kissing", "kiss making out"],
        ["massage / oil", "Massage / oil", "oiled rub"],
        ["breast worship", "Breast worship", "boobs tits nipples"],
        ["ass worship", "Ass worship", "butt"],
        ["foot play", "Foot play", "feet footjob"],
      ],
    },
    { name: "Masturbation", acts: [["masturbation / toys", "Masturbation / toys", "solo dildo vibrator toy"]] },
    {
      name: "Oral",
      acts: [
        ["oral on him", "Blowjob", "bj oral on him suck deepthroat"],
        ["oral on her", "Eating pussy", "cunnilingus oral on her lick"],
        ["69", "69", "sixty-nine sixty nine"],
      ],
    },
    {
      name: "Hands",
      acts: [
        ["handjob", "Handjob", "hj hand"],
        ["fingering", "Fingering", "finger"],
        ["titjob", "Titjob", "titfuck boobjob"],
      ],
    },
    {
      name: "Sex",
      acts: [
        ["cowgirl", "Cowgirl", "riding reverse cowgirl"],
        ["missionary", "Missionary", ""],
        ["doggy style", "Doggy style", "doggystyle from behind"],
        ["prone bone", "Prone bone", "lying flat"],
        ["side/spoon", "Spooning", "side spoon"],
        ["ballerina", "Ballerina", "standing leg up"],
        ["stand & carry", "Stand & carry", "standing lift and carry"],
        ["pile driving", "Pile driver", "piledriver pile driving"],
        ["scissoring", "Scissoring", "tribbing lesbian"],
      ],
    },
    {
      name: "Finish",
      acts: [
        ["facial", "Facial", "cum face cumshot"],
        ["in mouth", "Cum in mouth", "cum swallow"],
        ["on body", "Cum on body", "cumshot bodyshot cum"],
        ["creampie", "Creampie", "cum inside"],
      ],
    },
  ];
  const ALL_ACTS = ACT_GROUPS.flatMap((group) => group.acts.map(([name]) => name));
  const groupActs = (...names) => ACT_GROUPS.filter((group) => names.includes(group.name)).flatMap((group) => group.acts.map(([name]) => name));
  const LATER_ACTS = groupActs("Oral", "Hands", "Sex", "Finish");
  const FOREPLAY_ACTS = groupActs("Foreplay", "Masturbation").filter((name) => name !== "foot play");
  // The backend's stages (auto_seek.py STAGES), most useful first.
  const PRESETS = [
    { key: "oral", label: "Oral, hands or sex", note: "The default. Kissing, tease and other foreplay don't count yet.", acts: LATER_ACTS },
    { key: "kissing", label: "Kissing or later", note: "Kissing counts too; other foreplay and tease don't.", acts: ["kissing", ...LATER_ACTS] },
    { key: "sex", label: "Sex positions only", note: "Skips oral and hands as well.", acts: groupActs("Sex") },
    { key: "foreplay", label: "Foreplay or later", note: "Massage, worship, masturbation and kissing count; tease doesn't.", experimental: true, acts: [...FOREPLAY_ACTS, ...LATER_ACTS] },
    { key: "anything", label: "Anything, tease included", note: "Even a striptease counts as the start.", experimental: true, acts: ["striptease / tease", ...FOREPLAY_ACTS, ...LATER_ACTS] },
  ];
  const DEFAULT_PRESET = "oral";

  const sameActs = (a, b) => a.length === b.length && a.every((name) => b.includes(name));

  // The Start at setting as the backend reads it (auto_seek.py stage_of): a
  // stage's name, written leniently, or "acts: a, b" for a pick of acts.
  // Returns the preset it matches (null for a pick of its own) and its acts.
  function readStart(value) {
    const text = String(value || "").trim().toLowerCase();
    if (text.startsWith("acts:")) {
      const names = text.slice(5).split(",").map((name) => name.trim());
      const acts = ALL_ACTS.filter((name) => names.includes(name));
      if (acts.length) {
        const preset = PRESETS.find((candidate) => sameActs(candidate.acts, acts));
        return { preset: preset ? preset.key : null, acts: preset ? preset.acts : acts };
      }
    } else {
      const words = text.split(/\s+/);
      for (const key of ["anything", "foreplay", "kissing", "oral", "sex", "position"]) {
        if (text.startsWith(key) || words.includes(key)) {
          const preset = PRESETS.find((candidate) => candidate.key === (key === "position" ? "sex" : key));
          return { preset: preset.key, acts: preset.acts };
        }
      }
    }
    const preset = PRESETS.find((candidate) => candidate.key === DEFAULT_PRESET);
    return { preset: preset.key, acts: preset.acts };
  }

  // What to save for a set of acts: a stage's name when it matches one.
  function writeStart(acts) {
    const preset = PRESETS.find((candidate) => sameActs(candidate.acts, acts));
    return preset ? preset.key : `acts: ${ALL_ACTS.filter((name) => acts.includes(name)).join(", ")}`;
  }

  // Search: every word typed starts a word of the act's label, name, other
  // words or group ("cum", "dog", "oral"; "bj" isn't found in "boobjob").
  function actMatches(act, group, query) {
    const words = `${act[1]} ${act[0]} ${act[2]} ${group}`.toLowerCase().split(/[\s/&-]+/);
    return String(query || "").toLowerCase().split(/\s+/).filter(Boolean)
      .every((typed) => words.some((word) => word.startsWith(typed)));
  }

  // The timeline shows the four finishes as one act (auto_seek.py CUMSHOT).
  const ACT_LABELS = new Map([...ACT_GROUPS.flatMap((group) => group.acts.map(([name, label]) => [name, label])), ["cumshot", "Cumshot"]]);
  const actLabel = (name) => ACT_INFO.get(name)?.label || ACT_LABELS.get(name) || name;

  // The timeline's rows from the backend's answer (op "timeline"): every act
  // that first shows somewhere, in the order it does, then acts the model
  // was fairly sure of somewhere without a clear start. Frames are
  // [time, [percent per act] or null]; each row gets its [time, score] pairs.
  // Given the lanes' `threshold` (and spacing, duration), a start the lane
  // shows no block near becomes its first block's start (see clearFirst).
  function timelineRows({ acts = [], frames = [], firsts = {}, refined = [], grid_only = [] }, floor = 0.5, threshold = null, spacing = 10, duration = Infinity) {
    const sorted = frames.filter(([, scores]) => scores).sort((a, b) => a[0] - b[0]);
    const onGrid = sorted.filter(([time]) => Math.abs(time / spacing - Math.round(time / spacing)) < 1e-6);
    const gridOnly = new Set(grid_only);
    const rows = [];
    acts.forEach((name, j) => {
      if (j === 0) return; // "nothing yet"
      // Acts only the timeline head scores read 0 on the frames a start search
      // added between grid points: those frames are left out of their lanes.
      const points = (gridOnly.has(name) ? onGrid : sorted).map(([time, scores]) => [time, scores[j] / 100]);
      const top = points.reduce((best, point) => (!best || point[1] > best[1] ? point : best), null);
      const peak = top ? top[1] : 0;
      const first = threshold == null ? firsts[name] : clearFirst(points, firsts[name], threshold, floor, spacing, duration, refined, name);
      if (first == null && peak < floor) return;
      rows.push({ name, label: actLabel(name), first: first ?? null, peak, peakAt: top ? top[0] : null, points });
    });
    return rows.sort((a, b) => (a.first ?? Infinity) - (b.first ?? Infinity) || b.peak - a.peak);
  }

  // Where the search found an act starting (`first`), as the lane shows it:
  // a start inside a block or up to a minute (less in a short scene) before
  // one stands; one nowhere near a block is a brief spike the lane doesn't
  // show, so the first block after it (or else the first block) starts the
  // act instead. An act with no block keeps the search's start.
  function clearFirst(points, first, threshold = 0.8, floor = 0.5, spacing = 10, duration = Infinity, refined = [], act = null) {
    if (first == null) return first;
    const stretches = actStretches(points, threshold, floor, spacing, duration);
    if (!stretches.length) return first;
    const near = Math.min(60, duration / 10);
    if (stretches.some((stretch) => stretch.to - spacing >= first && stretch.from - near <= first)) return first;
    return refinedAt(refined, act, (stretches.find((stretch) => stretch.from >= first) || stretches[0]).from);
  }

  // Where an act clearly is: stretches of frames ([time, score], in time
  // order) that reach `enter` and carry on while the score stays at or above
  // `stay`, so a score wobbling round the line doesn't split one. Stretches
  // of the same act up to a minute apart are joined (a cut-away doesn't end
  // an act), and those under 30 s are dropped (one sure frame alone isn't a
  // stretch), or none when `brief`. A scene under 10 minutes `duration`
  // scales both down. Each is {from, to, peak}, `to` being the end of its
  // last frame, in seconds.
  function actStretches(points, enter = 0.8, stay = 0.5, spacing = 10, duration = Infinity, brief = false) {
    const bridge = Math.min(60, duration / 10);
    const least = brief ? 0 : Math.min(30, duration / 20);
    const found = [];
    let open = null;
    for (const [time, score] of points) {
      if (open && score >= stay && time <= open.to + spacing / 2) {
        open.to = time + spacing;
        if (score > open.peak[1]) open.peak = [time, score];
        continue;
      }
      open = null;
      if (score < enter) continue;
      const last = found[found.length - 1];
      if (last && time - last.to <= bridge) {
        open = last;
        open.to = time + spacing;
        if (score > open.peak[1]) open.peak = [time, score];
      } else {
        found.push((open = { from: time, to: time + spacing, peak: [time, score] }));
      }
    }
    return found.filter((stretch) => stretch.to - stretch.from >= least);
  }

  // Where tapping an act's name steps to: one stop per stretch where the
  // act clearly is (see actStretches; it reaches `threshold`, the lane's
  // hit colour), at its peak, except the stretch where the act clearly
  // starts (`first`), which stops there; a start more than a minute (less in
  // a short scene) before every stretch is a brief spike the lane doesn't
  // show, and is left out. An act with only brief sure moments steps
  // through those (and its start), and one never that sure through its
  // stretches at or above `floor`. Sorted, in seconds.
  function actStops(points, first = null, floor = 0.5, threshold = null, spacing = 10, duration = Infinity) {
    const sure = threshold ?? floor;
    let stretches = actStretches(points, sure, floor, spacing, duration);
    const shown = stretches.length > 0;
    if (!stretches.length) stretches = actStretches(points, sure, floor, spacing, duration, true);
    if (!stretches.length) stretches = actStretches(points, floor, floor, spacing, duration, true);
    const stops = stretches.map((stretch) => stretch.peak[0]);
    if (first != null) {
      const near = Math.min(60, duration / 10);
      const holds = stretches.findIndex((stretch) => stretch.to - spacing >= first && stretch.from - near <= first);
      if (holds >= 0 && stretches[holds].peak[0] >= first - 15) stops[holds] = first;
      else if (holds >= 0 || !shown) stops.push(first);
    }
    return [...new Set(stops)].sort((a, b) => a - b);
  }

  // The stop after `after` seconds; after the last, back to the first.
  function nextStop(stops, after) {
    const index = stops.findIndex((time) => time > after + 0.5);
    if (index >= 0) return { time: stops[index], index, wrapped: false };
    return stops.length ? { time: stops[0], index: 0, wrapped: true } : null;
  }

  // A scan-strip bar's colour by how sure its frame is: grey well below the
  // threshold, warming to amber at it, then orange and white-hot as it gets
  // certain.
  function heatColor(score, threshold = 0.7) {
    const s = Math.min(1, Math.max(0, score));
    const stops = [
      [0, [75, 80, 90]],
      [threshold * 0.7, [120, 96, 50]],
      [threshold, [255, 184, 31]],
      [threshold + (1 - threshold) * 0.6, [255, 138, 31]],
      [1, [255, 241, 194]],
    ];
    for (let k = 1; k < stops.length; k++) {
      if (s > stops[k][0]) continue;
      const [a, from] = stops[k - 1];
      const [b, to] = stops[k];
      const f = b > a ? (s - a) / (b - a) : 1;
      return `rgb(${from.map((c, j) => Math.round(c + (to[j] - c) * f)).join(", ")})`;
    }
    return "rgb(255, 241, 194)";
  }

  // How the search closed in on `start`, replayed from the frames it scored
  // (in the order it scored them): the last miss before the start and the
  // first hit at or after it, each time either moves.
  function lockSteps(samples, start, threshold) {
    let low = null;
    let high = null;
    const steps = [];
    for (const [time, score] of samples) {
      if (time < start && score < threshold && (low == null || time > low)) low = time;
      else if (time >= start && score >= threshold && (high == null || time < high)) high = time;
      else continue;
      const last = steps[steps.length - 1];
      if (low != null && high != null && !(last && last[0] === low && last[1] === high)) steps.push([low, high]);
    }
    return steps;
  }

  // The top-act strip (not chapters yet): which act is on at each frame,
  // among those whose stretch (actStretches) covers it. It keeps the act it
  // shows while that act's stretch lasts, and switches to another only once
  // that one has been surer for 30 s (less in a short scene), from where its
  // lead began, so two acts at once don't make it flicker. Frames no
  // stretch covers leave a gap.
  function chapters(frames, acts, threshold = 0.8, spacing = 10, duration = Infinity, stay = 0.5, extra = []) {
    const sorted = frames.filter(([, scores]) => scores).sort((a, b) => a[0] - b[0]);
    const cover = acts.map((name, j) => (j === 0 ? [] : [
      ...actStretches(sorted.map(([time, scores]) => [time, (scores[j] ?? 0) / 100]), threshold, stay, spacing, duration),
      ...extra.filter(([act]) => act === name).map(([, from, to]) => ({ from, to, peak: [from, 1] })),
    ]));
    const covers = (j, time) => cover[j].some((stretch) => time >= stretch.from && time < stretch.to);
    const need = Math.max(1, Math.round(Math.min(30, duration / 20) / spacing));
    const out = [];
    let current = -1;
    let rival = -1;
    let since = 0;
    let lead = 0;
    sorted.forEach(([time, scores], k) => {
      let best = -1;
      scores.forEach((percent, j) => {
        if (j > 0 && covers(j, time) && (best < 0 || percent > scores[best])) best = j;
      });
      if (best < 0) {
        current = rival = -1;
        return;
      }
      let from = time;
      if (current < 0 || !covers(current, time)) {
        current = best;
        rival = -1;
      } else if (best !== current) {
        if (best !== rival) [rival, since, lead] = [best, time, 0];
        if (++lead >= need) {
          [current, rival, from] = [best, -1, since];
          const last = out[out.length - 1];
          if (last) last.to = Math.min(last.to, from);
          if (last && last.to <= last.from) out.pop();
        }
      } else {
        rival = -1;
      }
      const end = k + 1 < sorted.length ? sorted[k + 1][0] : time + spacing;
      const last = out[out.length - 1];
      if (last && last.act === acts[current] && last.to >= from) last.to = end;
      else out.push({ act: acts[current], from, to: end });
    });
    return out;
  }

  // Each act's label and colour, from the act table the backend sends with
  // every reply (auto_seek.py MODEL_ACT_TABLE / EXTRA_ACT_TABLE): a new act
  // needs no change here. Before the first reply, labels fall back to the
  // settings page's and colours to amber.
  const ACT_INFO = new Map();
  function actColour(name) {
    return ACT_INFO.get(name)?.colour || "#f5b400";
  }

  // A running total in words: "2 h 14 m", "14 m", "40 s".
  function spanText(seconds) {
    const s = Math.max(0, Math.round(seconds));
    if (s < 60) return `${s} s`;
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    return h ? `${h} h ${m} m` : `${m} m`;
  }

  // The lanes' overview blocks: actStretches as [from, to) pairs.
  function hitRuns(points, threshold = 0.8, spacing = 10, duration = Infinity, stay = 0.5) {
    return actStretches(points, threshold, stay, spacing, duration).map((stretch) => [stretch.from, stretch.to]);
  }

  // Blocks the server's finish fallback found for `act` (short finishes
  // below the line), as [from, to) pairs, added to the lane's own.
  function extraRuns(view, act) {
    return (view.timelineExtra || []).filter(([name]) => name === act).map(([, from, to]) => [from, to]);
  }

  // The part of the scene the lanes show, [from, to): at least `least`
  // seconds (or the whole scene, if shorter), kept inside the scene.
  function zoomWindow(from, to, duration, least) {
    const span = Math.min(duration, Math.max(least, to - from));
    const start = Math.min(Math.max(0, from), duration - span);
    return [start, start + span];
  }

  // The ruler's ticks for `span` seconds across `width` pixels: labelled
  // ones at least 56 px apart, and the next smaller step between them.
  const RULER_STEPS = [5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600];
  function rulerSteps(span, width) {
    const found = RULER_STEPS.findIndex((step) => (step / span) * width >= 56);
    const k = found < 0 ? RULER_STEPS.length - 1 : found;
    return [RULER_STEPS[k], RULER_STEPS[Math.max(0, k - 1)]];
  }

  // ── markers ──
  // Where the model narrowed a block's start down to (op "markers" keeps
  // them on the server): `refined` is [act, grid_s, start_s].
  function refinedAt(refined, act, from) {
    const found = (refined || []).find(([name, grid]) => name === act && Math.abs(grid - from) < 0.01);
    return found ? found[2] : from;
  }

  // A seen-here strip's lit stretches, [from, to): grid frames at or above
  // the tag's bar, a frame's stretch running to the next grid point.
  function seenRuns(answer, j) {
    const seen = answer.seen;
    const spacing = answer.spacing || 10;
    const runs = [];
    for (const [time, scores] of seen.frames) {
      if (scores[j] == null || scores[j] < seen.bars[j]) continue;
      const last = runs[runs.length - 1];
      if (last && time - last[1] <= spacing * 0.5 + 0.01) last[1] = time + spacing;
      else runs.push([time, time + spacing]);
    }
    return runs;
  }

  // ── end pure helpers ───────────────────────────────────────────────────

  async function graphql(query, variables) {
    const response = await fetch("/graphql", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query, variables }),
    });
    const payload = await response.json();
    if (!response.ok || payload.errors) throw new Error(payload.errors?.[0]?.message || `HTTP ${response.status}`);
    return payload.data;
  }

  function operation(args) {
    return graphql(
      `mutation AutoSeekOperation($args: Map!) { runPluginOperation(plugin_id: "${PLUGIN_ID}", args: $args) }`,
      { args },
    ).then((data) => {
      const answer = data.runPluginOperation;
      if (answer && answer.act_info) for (const [name, info] of Object.entries(answer.act_info)) ACT_INFO.set(name, info);
      return answer;
    });
  }

  let settingsPromise = null;
  function settings() {
    settingsPromise ||= graphql(`query AutoSeekSettings { configuration { plugins(include: ["${PLUGIN_ID}"]) } }`)
      .then((data) => ({ plugin: data.configuration.plugins[PLUGIN_ID] || {} }))
      .catch(() => ({ plugin: {} }));
    return settingsPromise;
  }

  // ── server-side files ──────────────────────────────────────────────────

  // Ask the backend once per tab to fetch the model if it hasn't yet; the
  // operation returns immediately and the download continues on the server.
  async function ensureServerFiles() {
    try {
      if (sessionStorage.getItem(ENSURED_KEY)) return;
      sessionStorage.setItem(ENSURED_KEY, "1");
    } catch (error) { /* storage blocked: ask anyway */ }
    const { plugin } = await settings();
    if (plugin.disableDownload === true) return;
    const current = await operation({ op: "status" });
    if (!current.ready && !current.downloading) await operation({ op: "ensure" });
  }

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  // ── start points ───────────────────────────────────────────────────────

  // The server's answer: the cached start, or one worked out now. Fails after
  // a while rather than keeping the viewer waiting for ever.
  function withTimeout(promise, ms) {
    let timer;
    return Promise.race([
      promise,
      new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error("Finding the start took too long; the server may be busy")), ms);
      }),
    ]).finally(() => clearTimeout(timer));
  }

  // While the model is still downloading on first use, keep waiting (the
  // strip shows the download) instead of failing. `peek`: only a start
  // already worked out (Analyse only when I ask); none fails as `missing`.
  async function analyseOnServer(id, peek) {
    for (;;) {
      const hit = await withTimeout(operation({ op: "analyse", scene_id: id, ...(peek && { peek: true }) }), ANALYSIS_TIMEOUT_MS);
      if (hit.missing) throw Object.assign(new Error("This scene isn't analysed yet"), { missing: true });
      if (!hit.downloading) return hit;
      await sleep(2000);
    }
  }

  // One analysis at a time, remembered per scene for this tab. A peek needs
  // no turn: it only looks the answer up.
  const known = new Map();
  // Scenes the viewer asked to analyse (Analyse only when I ask), this tab.
  const asked = new Set();
  let queue = Promise.resolve();
  function startPoint(id, peek = false) {
    if (!known.has(id)) {
      const ask = () => analyseOnServer(id, peek);
      const run = (peek ? ask() : queue.then(ask)).then((hit) => ({
        start: hit.start,
        duration: hit.duration,
        marked: hit.model === "user",
        samples: hit.samples || [],
        threshold: hit.threshold,
      }));
      if (!peek) queue = run.catch(() => {});
      known.set(id, run);
      run.catch(() => known.delete(id));
    }
    return known.get(id);
  }

  // Where to jump: just before the detected start, for a smoother way in.
  // The search lands within seconds, so a short lead-in is enough.
  async function leadIn() {
    const value = Number((await settings()).plugin.leadIn);
    return Number.isFinite(value) && value >= 0 ? Math.min(value, 60) : 3;
  }

  // ── player ─────────────────────────────────────────────────────────────

  function sceneIdFrom(pathname) {
    const match = /^\/scenes\/(\d+)\/?$/.exec(pathname);
    return match ? match[1] : null;
  }

  const TARGET_ICON =
    '<svg class="auto-seek-icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" stroke-width="2"/>' +
    '<circle cx="12" cy="12" r="4.5" fill="none" stroke="currentColor" stroke-width="2"/><circle cx="12" cy="12" r="1.5" fill="currentColor"/></svg>';

  const FLAG_ICON =
    '<svg class="auto-seek-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 21V4" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>' +
    '<path d="M6 4h11l-2.5 4L17 12H6" fill="currentColor"/></svg>';

  // The viewer's own answer: the action starts where the player is now. It
  // replaces the computed start for this scene from now on (the backend
  // keeps it apart from the cache, so a new model doesn't undo it), and,
  // next to the computed start, is a label for training a better model.
  async function markStart(view) {
    const start = timeOf(view);
    const duration = Math.max(durationOf(view) || 0, start);
    const before = { marked: view.marked, start: view.start };
    // Answer the tap at once; the save follows (a busy server can take seconds).
    known.set(view.id, Promise.resolve({ start, duration, cached: true, marked: true, samples: view.samples, threshold: view.threshold }));
    view.promise = null;
    view.dismissed = true; // already there; no "Skip intro" now
    resolve(view).catch(() => {});
    operation({ op: "mark", scene_id: view.id, start, duration }).catch((error) => {
      known.delete(view.id);
      view.promise = null;
      resolve(view).catch(() => {});
      toast(view, `Couldn't save the start: ${error.message}`);
    });
    // Undo puts back an earlier mark, or else the computed start.
    toast(view, `Start set to ${formatTime(start)}`, async () => {
      const restore = before.marked
        ? { op: "mark", scene_id: view.id, start: before.start, duration }
        : { op: "unmark", scene_id: view.id };
      await operation(restore).catch(() => {});
      known.delete(view.id);
      view.promise = null;
      resolve(view).catch(() => {});
    });
  }

  // The scene page's state: its player, our controls, and what is known.
  let current = null;

  function render() {
    const view = current;
    if (!view) return;
    const label = {
      busy: "Finding where the action starts…",
      ready: view.target == null ? "Skip intro" : `Skip intro (to ${formatTime(view.target)}${view.marked ? ", your mark" : ""})`,
      error: `Auto Seek: ${view.error}`,
      idle: "Find where the action starts",
    }[view.state];
    view.button.dataset.state = view.state;
    view.button.title = label;
    view.button.querySelector(".vjs-control-text").textContent = label;
    // The pill only offers itself while there is still an intro to skip, or
    // while it is holding playback for the start point.
    const before = view.target == null ? timeOf(view) < 120 : timeOf(view) < view.target - 2;
    // Hidden by the setting, it still appears while it holds playback for an
    // automatic skip, since only it can say so.
    const show = view.holding || view.needsTap || (!view.hideButton && view.state !== "error" && view.state !== "idle" && !view.dismissed && before);
    view.pill.hidden = !show;
    // While the server works the start out the pill shimmers; once it shows
    // its arrow, a tap jumps straight there.
    view.pill.dataset.state = view.state;
    view.pill.title = label;
    view.pill.querySelector(".auto-seek-pill-text").textContent = view.holding
      ? "Starting…"
      : view.needsTap ? `Play from ${formatTime(view.target)}` : "Skip intro";
    view.pill.querySelector(".auto-seek-pill-arrow").hidden = view.state !== "ready";
  }

  // Stash's player is video.js. Seeking and playing through it, rather than
  // on the bare <video>, keeps its own state (and its handling of
  // transcoded streams) in step; the element is the fallback.
  function playerOf(view) {
    return view.video.closest(".video-js")?.player ?? null;
  }

  // Where the video is, and how long, in the scene's time. Ask Stash's
  // player: a file it converts on the fly (one the browser can't play as it
  // is) restarts the stream at each seek, and the <video> element's own clock
  // and duration count from that restart.
  function timeOf(view) {
    const time = playerOf(view)?.currentTime();
    return Number.isFinite(time) ? time : view.video.currentTime;
  }

  function durationOf(view) {
    const duration = playerOf(view)?.duration();
    return Number.isFinite(duration) && duration > 0 ? duration : view.video.duration;
  }

  function setTime(view, time) {
    view.ourSeek = true;
    const player = playerOf(view);
    if (player) player.currentTime(time); else view.video.currentTime = time;
  }

  function playVideo(view) {
    const player = playerOf(view);
    return Promise.resolve(player ? player.play() : view.video.play());
  }

  function pauseVideo(view) {
    const player = playerOf(view);
    if (player) player.pause(); else view.video.pause();
  }

  // `intro`: a Skip intro jump (the pill, the button or the automatic one),
  // which counts up what it skipped; other jumps just say where they went.
  function seekPlayer(view, time, intro = false) {
    const before = timeOf(view);
    setTime(view, time);
    view.dismissed = true;
    render();
    const skipped = time - before;
    if (!intro || skipped < 5) {
      toast(view, `Skipped to ${formatTime(time)}`, () => setTime(view, before));
      return;
    }
    rippleSeekBar(view, before, time);
    const month = addSkipped(skipped);
    const box = toast(view, "", () => { setTime(view, before); addSkipped(-skipped); });
    if (!box) return;
    const words = document.createElement("span");
    box.prepend(words);
    const extra = month > skipped + 1 ? ` · ${spanText(month)} this month` : "";
    const started = performance.now();
    const count = (now) => {
      const f = reducedMotion() ? 1 : Math.min(1, (now - started) / 700);
      words.textContent = `Skipped ${formatTime(skipped * (1 - (1 - f) ** 3))} of intro${f < 1 ? "" : extra}`;
      if (f < 1 && box.isConnected) requestAnimationFrame(count);
    };
    count(started);
  }

  const reducedMotion = () => window.matchMedia?.("(prefers-reduced-motion: reduce)").matches === true;

  // Intro time skipped this month, kept in this browser.
  function addSkipped(seconds) {
    const now = new Date();
    const key = `auto-seek:skipped:${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}`;
    try {
      const total = Math.max(0, (Number(localStorage.getItem(key)) || 0) + seconds);
      localStorage.setItem(key, String(Math.round(total)));
      return total;
    } catch (error) {
      return Math.max(0, seconds);
    }
  }

  // The jump on Stash's own seek bar: a streak from where the video was to
  // where it lands, and a ripple there.
  function rippleSeekBar(view, from, to) {
    const holder = view.video.closest(".video-js")?.querySelector(".vjs-progress-holder");
    const duration = view.duration || durationOf(view);
    if (!holder || !(duration > 0) || reducedMotion()) return;
    const at = (time) => `${Math.min(100, Math.max(0, (100 * time) / duration))}%`;
    const streak = document.createElement("span");
    streak.className = "auto-seek-jump-streak";
    streak.style.left = at(Math.min(from, to));
    streak.style.width = `calc(${at(Math.abs(to - from))})`;
    const ripple = document.createElement("span");
    ripple.className = "auto-seek-jump-ripple";
    ripple.style.left = at(to);
    holder.append(streak, ripple);
    setTimeout(() => { streak.remove(); ripple.remove(); }, 1000);
  }

  function toast(view, text, undo) {
    const host = view.video.closest(".video-js");
    if (!host) return;
    host.querySelector(".auto-seek-toast")?.remove();
    const box = document.createElement("div");
    box.className = "auto-seek-toast";
    box.textContent = text;
    if (undo) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "Undo";
      button.onclick = () => { undo(); box.remove(); };
      box.append(" ", button);
    }
    host.appendChild(box);
    setTimeout(() => box.remove(), 6000);
    return box;
  }

  // ── scan strip ─────────────────────────────────────────────────────────

  // A thin strip under the video showing the frames the server scored: one
  // bar each, as tall as the model was sure the action had started, orange
  // past the threshold and grey before it. It fills in live while a scene is
  // being worked out and flashes a line at the start once it is found. The
  // × hides it for this tab; Settings → "Hide the scan chart" for good.
  const STRIP_HIDDEN_KEY = "auto-seek:strip-hidden";
  // Auto Seek's logo (docs/assets/auto-seek.svg) as a self-contained image:
  // inline, its gradient, clip and glow references (url(#id)) resolve
  // against Stash's <base href> in some browsers and break.
  const STRIP_ICON = `<img class="auto-seek-strip-icon" alt="" src="data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 128 128%22%3E %3Cdefs%3E%3ClinearGradient id=%22g%22 x1=%2214%22 y1=%2210%22 x2=%22114%22 y2=%22118%22 gradientUnits=%22userSpaceOnUse%22%3E%3Cstop stop-color=%22%23ffcf3f%22/%3E%3Cstop offset=%22.55%22 stop-color=%22%23ff9a1f%22/%3E%3Cstop offset=%221%22 stop-color=%22%23ff5c39%22/%3E%3C/linearGradient%3E %3Cfilter id=%22glow%22 filterUnits=%22userSpaceOnUse%22 x=%220%22 y=%220%22 width=%22128%22 height=%22128%22%3E%3CfeGaussianBlur stdDeviation=%222.6%22 result=%22b%22/%3E%3CfeMerge%3E%3CfeMergeNode in=%22b%22/%3E%3CfeMergeNode in=%22SourceGraphic%22/%3E%3C/feMerge%3E%3C/filter%3E%3CclipPath id=%22k%22%3E%3Crect x=%2220%22 y=%2224%22 width=%2288%22 height=%2264%22 rx=%2213%22/%3E%3C/clipPath%3E%3CclipPath id=%22behind%22%3E%3Crect width=%2272%22 height=%22128%22/%3E%3C/clipPath%3E%3CclipPath id=%22ahead%22%3E%3Crect x=%2272%22 width=%2256%22 height=%22128%22/%3E%3C/clipPath%3E%3ClinearGradient id=%22t%22 x1=%2222%22 x2=%2272%22 gradientUnits=%22userSpaceOnUse%22%3E%3Cstop stop-color=%22%23ffb81f%22 stop-opacity=%220%22/%3E%3Cstop offset=%221%22 stop-color=%22%23ffb81f%22 stop-opacity=%22.42%22/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width=%22128%22 height=%22128%22 rx=%2234%22 fill=%22url(%23g)%22/%3E%3Crect x=%2220%22 y=%2224%22 width=%2288%22 height=%2264%22 rx=%2213%22 fill=%22%231b1208%22/%3E%3Cg clip-path=%22url(%23k)%22%3E%3Crect x=%2222%22 y=%2224%22 width=%2250%22 height=%2264%22 fill=%22url(%23t)%22/%3E%3Cg clip-path=%22url(%23ahead)%22%3E%3Cpath d=%22M44 38l18 18-18 18M64 38l18 18-18 18%22 fill=%22none%22 stroke=%22%23ffb81f%22 stroke-width=%228%22 stroke-linecap=%22round%22 stroke-linejoin=%22round%22 opacity=%22.3%22/%3E%3C/g%3E%3Cg clip-path=%22url(%23behind)%22%3E%3Cpath d=%22M44 38l18 18-18 18M64 38l18 18-18 18%22 fill=%22none%22 stroke=%22%23fff%22 stroke-width=%228%22 stroke-linecap=%22round%22 stroke-linejoin=%22round%22/%3E%3C/g%3E%3Cpath d=%22M72 24V88%22 stroke=%22%23ffd25a%22 stroke-width=%223.5%22 filter=%22url(%23glow)%22/%3E%3C/g%3E%3Crect x=%2224.0%22 y=%22108.5%22 width=%224%22 height=%223.5%22 rx=%222%22 fill=%22%231b1208%22 opacity=%220.42%22/%3E%3Crect x=%2231.6%22 y=%22108.5%22 width=%224%22 height=%223.5%22 rx=%222%22 fill=%22%231b1208%22 opacity=%220.42%22/%3E%3Crect x=%2239.2%22 y=%22108.5%22 width=%224%22 height=%223.5%22 rx=%222%22 fill=%22%231b1208%22 opacity=%220.42%22/%3E%3Crect x=%2246.8%22 y=%22108.5%22 width=%224%22 height=%223.5%22 rx=%222%22 fill=%22%231b1208%22 opacity=%220.42%22/%3E%3Crect x=%2254.4%22 y=%22107.6%22 width=%224%22 height=%224.4%22 rx=%222%22 fill=%22%231b1208%22 opacity=%220.46%22/%3E%3Crect x=%2262.0%22 y=%22103.0%22 width=%224%22 height=%229.0%22 rx=%222%22 fill=%22%231b1208%22 opacity=%220.63%22/%3E%3Crect x=%2269.6%22 y=%2298.0%22 width=%224%22 height=%2214.0%22 rx=%222%22 fill=%22%23fff%22 opacity=%221.00%22/%3E%3Crect x=%2277.2%22 y=%22102.2%22 width=%224%22 height=%229.8%22 rx=%222%22 fill=%22%231b1208%22 opacity=%220.66%22/%3E%3Crect x=%2284.8%22 y=%22107.3%22 width=%224%22 height=%224.7%22 rx=%222%22 fill=%22%231b1208%22 opacity=%220.46%22/%3E%3Crect x=%2292.4%22 y=%22108.4%22 width=%224%22 height=%223.6%22 rx=%222%22 fill=%22%231b1208%22 opacity=%220.42%22/%3E%3Crect x=%22100.0%22 y=%22108.5%22 width=%224%22 height=%223.5%22 rx=%222%22 fill=%22%231b1208%22 opacity=%220.42%22/%3E%3C/svg%3E">`;

  function stripDismissed() {
    try { return sessionStorage.getItem(STRIP_HIDDEN_KEY) === "1"; } catch (error) { return false; }
  }

  async function ensureStrip(view) {
    if (view.strip?.isConnected) return view.strip;
    if (stripDismissed() || (await settings()).plugin.hideScanChart === true || current !== view) return null;
    const wrapper = view.video.closest(".video-wrapper");
    if (!wrapper?.parentElement || view.strip?.isConnected) return view.strip?.isConnected ? view.strip : null;
    document.querySelectorAll(".auto-seek-strip").forEach((old) => old.remove());
    const strip = document.createElement("div");
    strip.className = "auto-seek-strip";
    strip.innerHTML =
      '<div class="auto-seek-strip-bars"><span class="auto-seek-strip-line"></span><b class="auto-seek-strip-flag" hidden></b>' +
      '<b class="auto-seek-strip-bracket is-low" hidden></b><b class="auto-seek-strip-bracket is-high" hidden></b>' +
      '<em class="auto-seek-strip-edge is-low" hidden></em><em class="auto-seek-strip-edge is-high" hidden></em></div>' +
      `<span class="auto-seek-strip-label">${STRIP_ICON}<i class="auto-seek-strip-thumb" hidden><b></b></i><span class="auto-seek-strip-text"></span></span>` +
      '<div class="auto-seek-strip-peek" hidden><span class="auto-seek-strip-peek-image"></span><span class="auto-seek-strip-peek-text"></span></div>' +
      '<button type="button" class="auto-seek-strip-close" aria-label="Hide the scan chart" title="Hide (Settings → Plugins → Auto Seek hides it for good)">×</button>';
    strip.querySelector(".auto-seek-strip-label").addEventListener("click", () => strip.classList.toggle("is-quiet"));
    strip.querySelector(".auto-seek-strip-close").addEventListener("click", () => {
      try { sessionStorage.setItem(STRIP_HIDDEN_KEY, "1"); } catch (error) { /* hidden on this page only */ }
      strip.remove();
    });
    wrapper.after(strip);
    view.strip = strip;
    view.stripDrawn = 0;
    attachPeek(view, strip);
    alignStrip(view);
    // Keep the bars over the matching spot of the seek bar as the page resizes.
    view.stripResize?.disconnect();
    view.stripResize = new ResizeObserver(() => alignStrip(view));
    view.stripResize.observe(strip);
    return strip;
  }

  // Line the bars up with Stash's seek bar, so a bar sits over the moment it
  // was taken from (the seek bar is inset by the player's buttons).
  function alignStrip(view) {
    const bars = view.strip?.querySelector(".auto-seek-strip-bars");
    const holder = view.video.closest(".video-js")?.querySelector(".vjs-progress-holder");
    if (!bars || !holder) return;
    const seek = holder.getBoundingClientRect();
    const strip = view.strip.getBoundingClientRect();
    if (!seek.width || !strip.width) return;
    bars.style.marginLeft = `${seek.left - strip.left}px`;
    bars.style.width = `${seek.width}px`;
  }

  // Add the frames not drawn yet; `samples` only ever grows.
  function paintStrip(view, { samples = [], duration, threshold }, pace = 90) {
    const bars = view.strip?.querySelector(".auto-seek-strip-bars");
    if (!bars || !(duration > 0)) return;
    if (threshold != null) bars.querySelector(".auto-seek-strip-line").style.bottom = `${22 + 78 * threshold}%`; // where a bar of that score ends
    view.stripPending ||= [];
    if (samples.length < view.stripDrawn) {
      bars.querySelectorAll("i").forEach((bar) => bar.remove());
      view.stripPending = [];
      view.stripDrawn = 0;
    }
    // Frames arrive in clumps (they are cut in parallel); they join a queue
    // that adds one bar at a steady pace, so the strip visibly works through
    // the scene frame by frame.
    view.stripPending.push(...samples.slice(view.stripDrawn).map(([time, score]) => ({ time, score, duration, threshold })));
    view.stripDrawn = samples.length;
    if (!view.stripTimer) drainStrip(view, bars, pace);
  }

  function drainStrip(view, bars, pace) {
    const next = view.stripPending.shift();
    if (!next) {
      view.stripTimer = null;
      view.stripIdle?.();
      return;
    }
    const { time, score, duration, threshold } = next;
    const bar = document.createElement("i");
    const hit = threshold != null && score >= threshold;
    if (hit) bar.className = "hit";
    bar.style.left = stripX(view, time, duration);
    bar.style.height = `${22 + 78 * score}%`; // a visible stub even at 0
    bar.style.background = heatColor(score, threshold ?? 0.7);
    bar.dataset.time = time;
    bar.dataset.score = score;
    bars.appendChild(bar);
    // Live, the label shows the frame being looked at, and the first frame
    // past the threshold throws a spark and lights the threshold line.
    if (pace >= 60) {
      showThumb(view, time);
      if (hit && !bars.classList.contains("is-lit")) {
        bars.classList.add("is-lit");
        if (!reducedMotion()) {
          const spark = document.createElement("b");
          spark.className = "auto-seek-strip-spark";
          spark.style.left = bar.style.left;
          spark.style.bottom = bar.style.height;
          bars.appendChild(spark);
          setTimeout(() => spark.remove(), 800);
        }
      }
    }
    view.stripTimer = setTimeout(() => drainStrip(view, bars, pace), pace);
  }

  // Where `time` sits across the strip: the whole scene, or while the
  // lock-on zooms in, the window it shows (view.stripView).
  function stripX(view, time, duration = view.duration) {
    const [low, high] = view.stripView || [0, duration];
    return `${((100 * (time - low)) / Math.max(1e-6, high - low)).toFixed(3)}%`;
  }

  // Show [low, high] of the scene across the strip (null: all of it); the
  // bars glide to their new places (auto-seek.css).
  function zoomStrip(view, low, high) {
    const strip = view.strip;
    if (!strip) return;
    view.stripView = low == null ? null : [low, high];
    strip.classList.toggle("is-zoomed", low != null);
    for (const bar of strip.querySelectorAll(".auto-seek-strip-bars i")) {
      const t = Number(bar.dataset.time);
      bar.style.left = stripX(view, t);
    }
    const [lowEdge, highEdge] = strip.querySelectorAll(".auto-seek-strip-edge");
    lowEdge.hidden = highEdge.hidden = low == null;
    if (low != null) { lowEdge.textContent = formatTime(low); highEdge.textContent = formatTime(high); }
  }

  function placeBrackets(view, low, high) {
    const [left, right] = view.strip?.querySelectorAll(".auto-seek-strip-bracket") || [];
    if (!left) return;
    left.hidden = right.hidden = low == null;
    if (low == null) return;
    left.style.left = stripX(view, low);
    right.style.left = stripX(view, high);
  }

  // The frame at `time` beside the strip's words, from Stash's seek-bar
  // sprite (no frames are cut for it). null hides it.
  async function showThumb(view, time, held = false) {
    const thumb = view.strip?.querySelector(".auto-seek-strip-thumb");
    if (!thumb) return;
    thumb.classList.toggle("is-held", held);
    spriteThumb(view, thumb, time, 22); // auto-seek.css: the thumbnail is 22 px tall
  }

  // Shows the sprite thumbnail nearest `time` in `thumb` (an <i> holding a
  // <b>), `height` px tall; null, or a scene without a sprite, hides it.
  // Only touches the page when the thumbnail changes.
  async function spriteThumb(view, thumb, time, height) {
    if (time == null) { thumb.hidden = true; delete thumb.dataset.time; return; }
    thumb.dataset.time = String(time);
    const sprite = await sceneSprite(view.id);
    const cue = sprite && spriteCue(sprite.cues, time);
    if (thumb.dataset.time !== String(time)) return;
    if (!cue) { thumb.hidden = true; return; }
    const key = `${cue.x},${cue.y}`;
    if (thumb.dataset.cue === key && !thumb.hidden) return;
    thumb.dataset.cue = key;
    const image = thumb.firstElementChild;
    showImage(image, { url: sprite.sprite, cue });
    const scale = height / cue.h;
    image.style.transform = `scale(${scale})`;
    thumb.style.width = `${Math.round(cue.w * scale)}px`;
    thumb.hidden = false;
  }

  // Once a live search has found the start: the strip zooms into where the
  // search closed in, brackets narrow onto the start as each frame it
  // checked did, lock, and the strip zooms back out for the flag to drop.
  async function lockOn(view) {
    const duration = view.duration;
    const steps = lockSteps(view.samples || [], view.start, view.threshold ?? 0.7);
    const first = steps.findIndex(([a, b]) => b - a <= Math.max(120, duration / 8));
    if (first < 0 || reducedMotion() || !view.strip) return;
    const [a0, b0] = steps[first];
    const pad = Math.max(4, (b0 - a0) * 0.3);
    view.strip.classList.add("is-quiet", "is-locking"); // is-locking clips the bars to the strip
    zoomStrip(view, Math.max(0, a0 - pad), Math.min(duration, b0 + pad));
    labelStrip(view, "Closing in on the start…");
    showThumb(view, a0);
    await sleep(650);
    for (const [a, b] of steps.slice(first)) {
      if (current !== view || !view.strip) return;
      placeBrackets(view, a, b);
      showThumb(view, b);
      await sleep(240);
    }
    if (current !== view || !view.strip) return;
    placeBrackets(view, view.start, view.start);
    view.strip.classList.add("is-locked");
    labelStrip(view, `Found it · ${formatTime(view.start)}`);
    showThumb(view, view.start, true);
    await sleep(550);
    if (current !== view || !view.strip) return;
    placeBrackets(view, null);
    view.strip.classList.remove("is-locked");
    zoomStrip(view, null);
    await sleep(650);
    view.strip?.classList.remove("is-locking");
  }

  // Resolves once every queued bar is on the strip.
  function stripSettled(view) {
    if (!view.stripTimer && !view.stripPending?.length) return Promise.resolve();
    return new Promise((resolve) => {
      const previous = view.stripIdle;
      view.stripIdle = () => { view.stripIdle = null; previous?.(); resolve(); };
    });
  }

  // ── strip preview: Stash's own seek-bar sprite, when the scene has one ──

  const spriteCache = new Map();
  function sceneSprite(id) {
    if (!spriteCache.has(id)) {
      spriteCache.set(id, (async () => {
        const data = await graphql(
          "query AutoSeekSprite($id: ID!) { autoSeekSprite: findScene(id: $id) { paths { vtt sprite } } }",
          { id },
        );
        const paths = data.autoSeekSprite?.paths;
        if (!paths?.vtt || !paths?.sprite) return null;
        const response = await fetch(paths.vtt, { credentials: "same-origin" });
        if (!response.ok) return null;
        return { sprite: paths.sprite, cues: parseVtt(await response.text()) };
      })().catch(() => null));
    }
    return spriteCache.get(id);
  }

  // Exact frames for the preview, cut by the server once per bar and kept.
  const frameCache = new Map();
  let peekTimer = null;
  async function exactFrame(id, time) {
    const key = `${id}:${time}`;
    if (!frameCache.has(key)) {
      frameCache.set(key, operation({ op: "frame", scene_id: id, time })
        .then((frame) => (frame.jpeg ? `data:image/jpeg;base64,${frame.jpeg}` : null))
        .catch(() => null));
    }
    const url = await frameCache.get(key);
    if (url) frameCache.set(key, url); // later hovers read the URL at once
    return url;
  }

  function showImage(image, source) {
    image.hidden = !source;
    if (!source) return;
    const { url, cue } = source;
    image.style.backgroundImage = `url("${url}")`;
    if (cue) {
      image.style.width = `${cue.w}px`;
      image.style.height = `${cue.h}px`;
      image.style.backgroundSize = "";
      image.style.backgroundPosition = `-${cue.x}px -${cue.y}px`;
    } else {
      image.style.width = "160px";
      image.style.height = "90px";
      image.style.backgroundSize = "cover";
      image.style.backgroundPosition = "center";
    }
  }

  function attachPeek(view, strip) {
    const bars = strip.querySelector(".auto-seek-strip-bars");
    const peek = strip.querySelector(".auto-seek-strip-peek");
    const image = peek.querySelector(".auto-seek-strip-peek-image");
    const text = peek.querySelector(".auto-seek-strip-peek-text");
    const barAt = (event) => {
      let nearest = null;
      let distance = 10; // px: a bar is only a few pixels wide
      for (const bar of bars.querySelectorAll("i")) {
        const x = bar.getBoundingClientRect().left + bar.offsetWidth / 2;
        if (Math.abs(x - event.clientX) < distance) { nearest = bar; distance = Math.abs(x - event.clientX); }
      }
      return nearest;
    };
    const show = async (event) => {
      const box = bars.getBoundingClientRect();
      const nearest = barAt(event);
      if (!nearest) { peek.hidden = true; return; }
      const time = Number(nearest.dataset.time);
      const score = Number(nearest.dataset.score);
      text.textContent = `${formatTime(time)} · ${Math.round(100 * score)}%`;
      peek.style.left = `${Math.min(Math.max(nearest.getBoundingClientRect().left - box.left, 60), box.width - 60)}px`;
      peek.hidden = false;
      peek.dataset.time = String(time);
      // The seek-bar sprite first (instant, but its nearest thumbnail can be
      // tens of seconds away), then the exact frame from the server.
      const exact = frameCache.get(`${view.id}:${time}`);
      if (typeof exact === "string") { showImage(image, { url: exact }); return; }
      const sprite = await sceneSprite(view.id);
      const cue = sprite && spriteCue(sprite.cues, time);
      if (peek.dataset.time !== String(time)) return;
      showImage(image, cue ? { url: sprite.sprite, cue } : null);
      clearTimeout(peekTimer);
      peekTimer = setTimeout(async () => {
        const url = await exactFrame(view.id, time);
        if (url && peek.dataset.time === String(time) && !peek.hidden) showImage(image, { url });
      }, 120);
    };
    bars.addEventListener("pointermove", show);
    bars.addEventListener("pointerdown", show);
    bars.addEventListener("pointerleave", () => { peek.hidden = true; });
    // Letting go on a bar plays from that frame, as Skip intro does; sliding
    // off the strip first only looks.
    bars.addEventListener("pointerup", (event) => {
      const bar = barAt(event);
      if (!bar || current !== view) return;
      event.stopPropagation();
      peek.hidden = true;
      seekPlayer(view, Number(bar.dataset.time));
      view.userSeeked = true;
      if (view.video.paused) playVideo(view).catch(() => {});
    });
    bars.addEventListener("click", (event) => event.stopPropagation());
  }

  function labelStrip(view, text) {
    const label = view.strip?.querySelector(".auto-seek-strip-text");
    if (label) label.textContent = text;
  }

  async function showStart(view, flash) {
    if (!view.samples?.length || !(await ensureStrip(view))) return;
    // A cached answer fills in quickly; a live one keeps its pace.
    paintStrip(view, { samples: view.samples, duration: view.duration, threshold: view.threshold }, view.stripDrawn ? 90 : 25);
    await stripSettled(view);
    // The full lock-on only for a search this page watched; an answer known
    // before the page opened just drops its flag.
    if (flash && view.watched && !view.marked) await lockOn(view);
    if (current !== view || !view.strip?.isConnected) return;
    const flag = view.strip.querySelector(".auto-seek-strip-flag");
    flag.hidden = false;
    flag.classList.toggle("marked", Boolean(view.marked));
    flag.style.left = `${Math.min(100, Math.max(0, (100 * view.start) / view.duration))}%`;
    labelStrip(view, view.marked ? `Your start · ${formatTime(view.start)}` : `Starts at ${formatTime(view.start)}`);
    view.strip.classList.remove("is-busy");
    // Once found, the words step aside after a moment so they don't cover
    // the bars; hovering the strip (or tapping the logo) brings them back.
    view.strip.classList.remove("is-quiet");
    clearTimeout(view.quietTimer);
    view.quietTimer = setTimeout(() => { view.strip?.classList.add("is-quiet"); showThumb(view, null); }, 4000);
    if (flash) {
      view.strip.classList.remove("is-found");
      void view.strip.offsetWidth; // restart the animation
      view.strip.classList.add("is-found");
    }
  }

  // While the server works, poll what it has scored so far.
  // What the server is doing, in words.
  function phaseText(progress) {
    const mb = (bytes) => Math.round((bytes || 0) / 1e6);
    switch (progress.phase) {
      case "downloading":
        return `Downloading the model, ${mb(progress.received)} of ${mb(progress.total)} MB (first time only)…`;
      case "waiting-download":
        return progress.error || "Preparing to download the model (first time only)…";
      case "loading": return "Loading the model…";
      case "sampling": return "Looking through the scene…";
      case "zooming": return "Zooming in…";
      case "pinpointing": return "Pinpointing the start…";
      default: return "Finding where the action starts…";
    }
  }

  function watchProgress(view) {
    let stopped = false;
    (async () => {
      await sleep(250);
      while (!stopped && current === view && view.state === "busy") {
        try {
          const progress = await operation({ op: "progress", scene_id: view.id });
          if (!stopped && progress.phase && (await ensureStrip(view))) {
            view.strip.classList.add("is-busy");
            labelStrip(view, phaseText(progress));
            if (progress.samples?.length) { view.watched = true; paintStrip(view, progress); }
          }
        } catch (error) { /* the result itself will arrive or fail */ }
        await sleep(200);
      }
    })();
    return () => { stopped = true; };
  }

  // Look the start point up (or work it out) and keep the view in step.
  // With Analyse only when I ask, only look it up until the viewer asks.
  function resolve(view) {
    if (view.promise) return view.promise;
    const stopWatching = view.state === "busy" ? watchProgress(view) : () => {};
    view.promise = settings().then(({ plugin }) => {
      view.manual = plugin.manualAnalysis === true;
      return startPoint(view.id, view.manual && !asked.has(view.id));
    }).then(
      async (result) => {
        stopWatching();
        view.target = Math.max(0, result.start - (await leadIn()));
        view.marked = Boolean(result.marked);
        view.start = result.start;
        view.duration = result.duration;
        view.samples = result.samples || [];
        view.threshold = result.threshold;
        view.state = "ready";
        render();
        showStart(view, true).catch(() => {}).finally(() => watchTimeline(view));
        return view.target;
      },
      (error) => {
        stopWatching();
        if (error.missing) {
          view.state = "idle";
          view.promise = null;
          render();
          showAsk(view, "start");
          throw error;
        }
        view.state = "error";
        view.error = error.message;
        view.promise = null;
        render();
        // The strip stops saying it is working and says why instead.
        if (view.strip) {
          view.strip.classList.remove("is-busy");
          labelStrip(view, `Auto Seek: ${error.message}`);
        }
        throw error;
      },
    );
    return view.promise;
  }

  // Hold playback until the start point is known, then jump there and play,
  // so the intro never plays while the analysis runs. Browsers only allow
  // audible playback straight after a tap, so a paused player is started and
  // stopped at once while the tap still counts; that lets the later play()
  // through. Gives up after `maxWaitMs` and plays from where it is.
  async function playFromStart(view, maxWaitMs) {
    const { video } = view;
    view.holding = true;
    view.tookOver = false;
    view.userSeeked = false;
    render();
    if (video.paused) await Promise.race([playVideo(view).catch(() => {}), sleep(1000)]);
    pauseVideo(view);
    // Stash's player may jump to the scene's resume point when playback
    // first starts; that is not the viewer moving.
    view.userSeeked = false;
    const target = await Promise.race([resolve(view).catch(() => null), sleep(maxWaitMs).then(() => null)]);
    view.holding = false;
    if (current !== view) return;
    // Jump unless the viewer moved on their own meanwhile, or is already past
    // the start (a resume point beyond the intro wins).
    if (target != null && !view.userSeeked && timeOf(view) < target) seekPlayer(view, target, true);
    // Playing, or the viewer pressed play or pause themselves while it waited:
    // leave play and pause alone.
    if (!video.paused || view.tookOver) {
      render();
      return;
    }
    try {
      await playVideo(view);
    } catch (error) {
      view.needsTap = target != null;
    }
    render();
  }

  function onSkip(event) {
    event.stopPropagation();
    const view = current;
    if (!view || view.holding) return;
    const { video } = view;
    if (view.needsTap) {
      view.needsTap = false;
      playVideo(view).catch(() => {});
      render();
      return;
    }
    if (view.state === "idle") { analyseNow(view); return; }
    if (view.state === "error") { view.state = "busy"; render(); }
    if (view.target != null) {
      seekPlayer(view, view.target, true);
      if (video.paused) playVideo(view).catch(() => {});
      return;
    }
    if (video.paused) {
      playFromStart(view, 60000);
      return;
    }
    // Already playing: keep going and jump once the start is known.
    view.userSeeked = false;
    resolve(view).then((target) => {
      if (current === view && !view.userSeeked && timeOf(view) < target) seekPlayer(view, target, true);
    }, () => {});
  }

  async function onFirstPlay(view) {
    if (view.autoDone || view.holding) return;
    view.autoDone = true;
    const { plugin } = await settings();
    if (plugin.autoSkip !== true || timeOf(view) > 15) return;
    // Analyse only when I ask: skip to a start already known, never wait for one.
    const manual = plugin.manualAnalysis === true && !asked.has(view.id);
    if (manual) await resolve(view).catch(() => {});
    if (view.target != null) {
      if (!view.userSeeked && timeOf(view) < view.target - 2) seekPlayer(view, view.target, true);
      return;
    }
    if (!manual) playFromStart(view, 30000);
  }

  function attach(id, video, bar) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "vjs-control vjs-button auto-seek-button";
    button.innerHTML = `${TARGET_ICON}<span class="vjs-control-text"></span>`;
    bar.insertBefore(button, bar.querySelector(".vjs-fullscreen-control"));
    const marker = document.createElement("button");
    marker.type = "button";
    marker.className = "vjs-control vjs-button auto-seek-mark";
    marker.title = "The action starts here: skip to this point from now on";
    marker.innerHTML = `${FLAG_ICON}<span class="vjs-control-text">${marker.title}</span>`;
    bar.insertBefore(marker, button);
    const pill = document.createElement("button");
    pill.type = "button";
    pill.className = "auto-seek-pill";
    pill.innerHTML = '<span class="auto-seek-pill-text">Skip intro</span> <span class="auto-seek-pill-arrow" aria-hidden="true">›</span>';
    video.closest(".video-js").appendChild(pill);
    clearBar(video);
    const view = { id, video, button, marker, pill, state: "busy", target: null, error: null, promise: null, autoDone: false, ourSeek: false, userSeeked: false, holding: false, needsTap: false, dismissed: false };
    current = view;
    settings().then(({ plugin }) => {
      view.hideButton = plugin.hideSkipButton === true;
      button.style.display = view.hideButton ? "none" : "";
      render();
    });
    button.addEventListener("click", onSkip);
    marker.addEventListener("click", (event) => { event.stopPropagation(); markStart(view); });
    pill.addEventListener("click", onSkip);
    video.addEventListener("seeking", () => {
      if (view.ourSeek) view.ourSeek = false; else if (timeOf(view) > 1) view.userSeeked = true;
    });
    video.addEventListener("timeupdate", render);
    // The viewer pressing play or pause (a control, a tap on the picture, or
    // the keyboard) while playback is held ends the hold.
    const host = video.closest(".video-js");
    const takeOver = () => {
      if (!view.holding || view.tookOver) return;
      view.tookOver = true;
      view.holding = false;
      render();
    };
    // A tap on the picture only shows the controls on touch screens; with a
    // mouse, a click there toggles playback.
    const toggles = window.matchMedia?.("(pointer: fine)").matches
      ? ".vjs-play-control, .vjs-big-play-button, .vjs-tech, video"
      : ".vjs-play-control, .vjs-big-play-button";
    host.addEventListener("click", (event) => { if (event.target.closest(toggles)) takeOver(); }, true);
    host.addEventListener("keydown", (event) => { if (event.key === " " || event.key === "k") takeOver(); }, true);
    video.addEventListener("playing", () => onFirstPlay(view));
    render();
    // The strip shows at once, saying it is working, until bars arrive (with
    // Analyse only when I ask, once the viewer asks).
    settings().then(({ plugin }) => { if (plugin.manualAnalysis !== true) showBusy(view); });
    // Work it out right away, so a click finds the answer ready.
    resolve(view).catch(() => {});
  }

  function showBusy(view) {
    ensureStrip(view).then((strip) => {
      if (strip && view.state === "busy") {
        strip.classList.add("is-busy");
        labelStrip(view, "Finding where the action starts…");
      } else if (strip && view.state === "error") {
        labelStrip(view, `Auto Seek: ${view.error}`);
      }
    }).catch(() => {});
  }

  // Analyse only when I ask: under the player, what isn't worked out yet and
  // a button that starts it (`what`: the start, or the whole-scene scan).
  function showAsk(view, what) {
    if (current !== view) return;
    const wrapper = view.video.closest(".video-wrapper");
    if (!wrapper?.parentElement) return;
    document.querySelectorAll(".auto-seek-ask").forEach((old) => old.remove());
    const ask = document.createElement("div");
    ask.className = "auto-seek-ask";
    ask.innerHTML = `<span class="auto-seek-ask-text">${what === "start"
      ? "Auto Seek hasn't analysed this scene yet."
      : "Auto Seek hasn't scanned the acts in this scene yet."}</span>` +
      `<button type="button" class="btn btn-secondary btn-sm auto-seek-ask-button">${what === "start" ? "Analyse scene" : "Scan acts"}</button>`;
    ask.querySelector("button").addEventListener("click", () => analyseNow(view));
    const host = wrapper.closest(".scene-player-container");
    if (host) host.appendChild(ask); else (view.strip?.isConnected ? view.strip : wrapper).after(ask);
    view.ask = ask;
  }

  function analyseNow(view) {
    asked.add(view.id);
    view.ask?.remove();
    if (view.target != null) { watchTimeline(view); return; }
    view.state = "busy";
    view.promise = null;
    render();
    showBusy(view);
    resolve(view).catch(() => {});
  }

  // A development install (+dev version): a Re-analyse button under the
  // player that forgets this scene's start and timeline and works them out
  // again with the current model, whatever "Analyse only when I ask" says.
  let devMode = null;
  function devRescan(id, video) {
    devMode ??= operation({ op: "status" }).then((answer) => answer.dev === true).catch(() => false);
    devMode.then((dev) => {
      if (!dev || current?.id !== id) return;
      const wrapper = video.closest(".video-wrapper");
      if (!wrapper?.parentElement) return;
      document.querySelectorAll(".auto-seek-dev").forEach((old) => old.remove());
      const box = document.createElement("div");
      box.className = "auto-seek-dev";
      box.innerHTML = '<button type="button" class="btn btn-secondary btn-sm">Re-analyse (dev)</button><span class="auto-seek-dev-text"></span>';
      const button = box.querySelector("button");
      const text = box.querySelector(".auto-seek-dev-text");
      button.addEventListener("click", async () => {
        button.disabled = true;
        text.textContent = "Analysing again with the current model…";
        try {
          const answer = await operation({ op: "rescan", scene_id: id });
          if (answer.downloading) throw new Error("The model is still downloading");
          location.reload();
        } catch (error) {
          text.textContent = error.message || String(error);
          button.disabled = false;
        }
      });
      const host = wrapper.closest(".scene-player-container");
      if (host) host.appendChild(box); else wrapper.after(box);
    });
  }

  let observer = null;
  function onLocation(pathname) {
    observer?.disconnect();
    observer = null;
    const id = sceneIdFrom(pathname);
    if (!id) {
      current = null;
      document.querySelectorAll(".auto-seek-strip, .auto-seek-timeline, .auto-seek-ask, .auto-seek-dev").forEach((element) => element.remove());
      return;
    }
    // Start right away; the player mounts a moment later and finds it running.
    settings().then(({ plugin }) => startPoint(id, plugin.manualAnalysis === true && !asked.has(id))).catch(() => {});
    const tryAttach = () => {
      const bar = document.querySelector(".video-js .vjs-control-bar");
      const video = document.querySelector(".video-js video");
      if (!bar || !video) return false;
      if (current?.id === id && current.button.isConnected && current.video === video) return true;
      bar.querySelector(".auto-seek-button")?.remove();
      bar.querySelector(".auto-seek-mark")?.remove();
      video.closest(".video-js").querySelector(".auto-seek-pill")?.remove();
      attach(id, video, bar);
      devRescan(id, video);
      return true;
    };
    if (tryAttach()) return;
    observer = new MutationObserver(() => { if (tryAttach()) { observer.disconnect(); observer = null; } });
    observer.observe(document.body, { childList: true, subtree: true });
    setTimeout(() => { observer?.disconnect(); observer = null; }, 30000);
  }

  // ── act timeline ───────────────────────────────────────────────────────

  // Under the player once the start is known: every act the model sees,
  // its score across the scene and where it first shows. The server scans
  // the whole scene in the background, left to right, and the timeline
  // fills in live (with a line where the scan is) while this page is open.
  // The lanes line up with the seek bar, as the scan chart's bars do.
  const TIMELINE_COLLAPSED_KEY = "auto-seek:timeline-collapsed";
  const TIMELINE_MORE_KEY = "auto-seek:timeline-more";
  const TIMELINE_POLL_MS = 1000;

  function stored(key) {
    try { return localStorage.getItem(key) === "1"; } catch (error) { return false; }
  }
  function store(key, on) {
    try { localStorage.setItem(key, on ? "1" : "0"); } catch (error) { /* this page only */ }
  }

  // ── Add markers / Tag scene ──
  // What the server proposes for a scanned scene (op "markers"), to untick
  // and save (op "save_markers"); it keeps what it added, for Undo and so a
  // scene gets its markers once. What it writes stays recognisable, to
  // remove it or keep it out of training: each marker carries the tag
  // AUTO_TAG, and the scene's custom field AUTO_FIELD lists the scene tags
  // it added (Stash v0.28+).
  const AUTO_TAG = "Auto Seek";
  const AUTO_FIELD = "auto_seek_tags";
  const escapeHtml = (text) => String(text).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

  // ── markers and scene tags (the server proposes and saves them) ────────

  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

  // A panel under the timeline's header, loading at first. One at a time.
  function markBox(view, kind, loading) {
    const panel = view.timeline;
    if (!panel) return null;
    panel.querySelector(".auto-seek-mk")?.remove();
    const box = document.createElement("div");
    box.className = `auto-seek-mk is-${kind} is-loading`;
    box.innerHTML = `<p class="auto-seek-mk-note"><span class="auto-seek-mk-spin" aria-hidden="true"></span>${loading}</p>`;
    panel.querySelector(".auto-seek-tl-top").after(box);
    box.close = () => {
      box.dispatchEvent(new Event("auto-seek-close"));
      if (reducedMotion()) { box.remove(); return; }
      box.classList.add("is-closing");
      box.addEventListener("animationend", () => box.remove(), { once: true });
    };
    return box;
  }

  function laneTrack(view, act) {
    return view.timeline?.querySelector(`.auto-seek-tl-row[data-act="${CSS.escape(act)}"] .auto-seek-tl-track`) || null;
  }

  // A bracket that locks onto a marker's start on its lane.
  function lockOn(view, act, time, duration) {
    const track = laneTrack(view, act);
    if (!track || !(duration > 0) || reducedMotion()) return;
    const lock = document.createElement("i");
    lock.className = "auto-seek-mk-lock";
    lock.style.left = `${((100 * time) / duration).toFixed(2)}%`;
    lock.style.setProperty("--as-c", actColour(act));
    track.appendChild(lock);
    lock.addEventListener("animationend", () => lock.remove(), { once: true });
  }

  // Pins on Stash's seek bar where markers were just added (Stash draws its
  // own once the page reloads); they belong to one scene.
  function seekHolder(view) {
    return view.video?.closest(".video-js")?.querySelector(".vjs-progress-holder") || null;
  }
  function dropPin(view, id, act, time, duration, drop = true) {
    const holder = seekHolder(view);
    if (!holder || !(duration > 0)) return null;
    holder.querySelectorAll(".auto-seek-mk-barpin").forEach((old) => { if (old.dataset.scene !== String(view.id)) old.remove(); });
    const pin = document.createElement("i");
    pin.className = `auto-seek-mk-barpin${drop && !reducedMotion() ? " is-dropping" : ""}`;
    pin.dataset.scene = String(view.id);
    if (id) pin.dataset.marker = String(id);
    pin.style.left = `${((100 * time) / duration).toFixed(2)}%`;
    pin.style.setProperty("--as-c", actColour(act));
    pin.title = `${actLabel(act)} · ${formatTime(time)}`;
    holder.appendChild(pin);
    return pin;
  }
  function liftPins(view, ids = null) {
    seekHolder(view)?.querySelectorAll(".auto-seek-mk-barpin").forEach((pin) => {
      if (ids && !ids.includes(pin.dataset.marker)) return;
      if (reducedMotion()) { pin.remove(); return; }
      pin.classList.add("is-lifting");
      pin.addEventListener("animationend", () => pin.remove(), { once: true });
    });
  }

  // A dot from a row to the seek bar, where its pin drops.
  function flyToBar(view, from, id, act, time, duration) {
    const holder = seekHolder(view);
    if (!holder || !from || reducedMotion() || !(duration > 0)) { dropPin(view, id, act, time, duration, false); return; }
    const a = from.getBoundingClientRect();
    const b = holder.getBoundingClientRect();
    const x0 = a.left + a.width / 2;
    const y0 = a.top + a.height / 2;
    const x1 = b.left + (b.width * time) / duration;
    const y1 = b.top + b.height / 2;
    const dot = document.createElement("i");
    dot.className = "auto-seek-mk-flyer";
    dot.style.setProperty("--as-c", actColour(act));
    dot.style.left = `${x0}px`;
    dot.style.top = `${y0}px`;
    document.body.appendChild(dot);
    dot.animate([
      { transform: "translate(-50%, -50%)" },
      { transform: `translate(calc(${(x1 - x0) / 2}px - 50%), calc(${Math.min(y0, y1) - y0 - 60}px - 50%))`, offset: 0.45 },
      { transform: `translate(calc(${x1 - x0}px - 50%), calc(${y1 - y0}px - 50%)) scale(0.6)` },
    ], { duration: 520, easing: "cubic-bezier(0.4, 0, 0.2, 1)" }).onfinish = () => { dot.remove(); dropPin(view, id, act, time, duration); };
  }

  // A short burst of act-coloured sparks from an element.
  function burst(element, colours) {
    if (!element || reducedMotion()) return;
    const box = element.getBoundingClientRect();
    for (let k = 0; k < 14; k++) {
      const spark = document.createElement("i");
      spark.className = "auto-seek-mk-spark";
      const angle = (k / 14) * Math.PI * 2;
      const reach = 26 + Math.random() * 26;
      spark.style.left = `${box.left + box.width / 2}px`;
      spark.style.top = `${box.top + box.height / 2}px`;
      spark.style.setProperty("--as-c", colours[k % colours.length] || "#ffb81f");
      spark.style.setProperty("--as-dx", `${Math.cos(angle) * reach}px`);
      spark.style.setProperty("--as-dy", `${Math.sin(angle) * reach}px`);
      document.body.appendChild(spark);
      spark.addEventListener("animationend", () => spark.remove(), { once: true });
    }
  }

  function bump(element) {
    if (!element || reducedMotion()) return;
    element.classList.remove("is-bumped");
    void element.offsetWidth; // restart the bump
    element.classList.add("is-bumped");
  }

  // Add markers…: the server's list (it narrows each start with the model
  // first), ticked as an unreviewed run would add them. Markers Auto Seek
  // added before show as added, each with Remove.
  async function openMarkers(view) {
    const box = markBox(view, "markers", "Finding where each act starts, to the second…");
    if (!box) return;
    let answer;
    try {
      answer = await operation({ op: "markers", scene_id: view.id });
    } catch (error) {
      answer = { error: error.message };
    }
    if (!box.isConnected) return;
    box.classList.remove("is-loading");
    const markers = answer.markers || [];
    if (answer.error || !markers.length) {
      box.innerHTML = `<p class="auto-seek-mk-note">${escapeHtml(answer.error || "Nothing clear enough to mark in this scene.")}</p>` +
        '<div class="auto-seek-mk-foot"><button type="button" class="auto-seek-mk-cancel">Close</button></div>';
      box.querySelector(".auto-seek-mk-cancel").addEventListener("click", box.close);
      return;
    }
    const duration = answer.duration || view.timelineDuration || 0;
    const pct = (time) => ((100 * time) / (duration || 1)).toFixed(2);
    const newTag = (tag) => (tag.id ? "" : ' <span class="auto-seek-mk-new">new tag</span>');
    const off = (marker) => marker.added || marker.there || marker.doubt;
    const why = (marker) => marker.added ? '<span class="auto-seek-mk-there is-added">added by Auto Seek</span>'
      : marker.there ? '<span class="auto-seek-mk-there">already marked</span>'
      : marker.doubt ? '<span class="auto-seek-mk-there" title="The model also found a finish near the end of the scene, which is the likelier one">mid-scene: the later finish is likelier</span>' : "";
    box.innerHTML =
      `<p class="auto-seek-mk-note">Untick any that are wrong. Slide over a picture to look through the marker; tap it to play from there. Saved markers carry the tag ${escapeHtml(AUTO_TAG)}.</p>` +
      '<ul class="auto-seek-mk-list">' + markers.map((marker, k) =>
        `<li class="auto-seek-mk-item${off(marker) ? " is-off" : ""}${marker.added ? " is-added" : ""}" data-k="${k}" style="--as-c:${actColour(marker.act)};--as-i:${Math.min(k, 14)}">` +
        (marker.added
          ? `<button type="button" class="auto-seek-mk-remove" data-k="${k}" title="Remove this marker" aria-label="Remove ${escapeHtml(actLabel(marker.act))} at ${formatTime(marker.from)}">×</button>`
          : `<label class="auto-seek-mk-check"><input type="checkbox" data-k="${k}"${off(marker) ? "" : " checked"} aria-label="${escapeHtml(actLabel(marker.act))} at ${formatTime(marker.from)}"><span aria-hidden="true"></span></label>`) +
        `<button type="button" class="auto-seek-mk-thumb" data-time="${marker.from}" title="Play from ${formatTime(marker.from)}"><i hidden><b></b></i><span class="auto-seek-mk-scrub"></span></button>` +
        `<span class="auto-seek-mk-text"><span class="auto-seek-mk-act"><i></i>${escapeHtml(actLabel(marker.act))}</span>` +
        `<span class="auto-seek-mk-sub"><span class="auto-seek-mk-time">${formatTime(marker.was ?? marker.from)}</span> · ${spanText(marker.to - marker.from)} · ` +
        `<span class="auto-seek-mk-tag">${escapeHtml(marker.tag.name)}</span>${newTag(marker.tag)}` +
        (marker.kind_tag ? ` + <span class="auto-seek-mk-tag">${escapeHtml(marker.kind_tag.name)}</span>${newTag(marker.kind_tag)}` : "") + ` ${why(marker)}</span></span>` +
        `<span class="auto-seek-mk-where" aria-hidden="true"><i style="left:${pct(marker.from)}%;width:${Math.max(0.8, pct(marker.to - marker.from))}%"></i></span></li>`).join("") + "</ul>" +
      '<div class="auto-seek-mk-foot"><button type="button" class="auto-seek-mk-save"><span class="auto-seek-mk-fill"></span><span class="auto-seek-mk-label"></span></button>' +
      '<button type="button" class="auto-seek-mk-cancel">Cancel</button><span class="auto-seek-mk-result" aria-live="polite"></span></div>';
    const items = [...box.querySelectorAll(".auto-seek-mk-item")];

    // Lock on: each start on its lane in turn; a start the model moved
    // ticks over to it.
    (async () => {
      for (const [k, marker] of markers.entries()) {
        if (!box.isConnected) return;
        lockOn(view, marker.act, marker.from, duration);
        const moved = Math.round(marker.from - (marker.was ?? marker.from));
        const time = items[k].querySelector(".auto-seek-mk-time");
        if (moved) {
          time.textContent = formatTime(marker.from);
          if (!reducedMotion()) {
            const nudge = document.createElement("span");
            nudge.className = "auto-seek-mk-nudge";
            nudge.textContent = `${moved > 0 ? "+" : "−"}${Math.abs(moved)} s`;
            nudge.title = "Where the model narrowed the start down to";
            time.after(nudge);
            nudge.addEventListener("animationend", () => nudge.remove(), { once: true });
          }
        }
        if (!reducedMotion()) await sleep(70);
      }
    })();

    // The pictures: the exact frame a second in, cut by the server (top rows
    // first; a sheen as each arrives); sliding over one looks through the
    // marker on Stash's seek-bar sprite.
    const THUMB = 40; // auto-seek.css: .auto-seek-mk-thumb height
    const exact = new Map();
    const showExact = (button) => {
      const url = exact.get(button);
      const thumb = button.firstElementChild;
      if (!url || button.classList.contains("is-scrubbing")) return;
      delete thumb.dataset.time;
      delete thumb.dataset.cue;
      showImage(thumb.firstElementChild, { url });
      thumb.firstElementChild.style.transform = `scale(${THUMB / 90})`; // showImage draws it 160 × 90
      thumb.style.width = `${Math.round((160 * THUMB) / 90)}px`;
      thumb.hidden = false;
      button.classList.add("has-image");
    };
    (async () => {
      for (const [k, button] of [...box.querySelectorAll(".auto-seek-mk-thumb")].entries()) {
        if (!box.isConnected) return;
        const marker = markers[k];
        const url = await exactFrame(view.id, Math.min(marker.from + 1, marker.to));
        if (url) { exact.set(button, url); showExact(button); bump(button); }
      }
    })();
    box.querySelectorAll(".auto-seek-mk-thumb").forEach((button, k) => {
      const marker = markers[k];
      const thumb = button.firstElementChild;
      button.addEventListener("pointerdown", (event) => { button.dataset.downX = String(event.clientX); delete button.dataset.dragged; });
      button.addEventListener("pointermove", (event) => {
        if (button.dataset.downX && Math.abs(event.clientX - Number(button.dataset.downX)) > 6) button.dataset.dragged = "1";
        const rect = button.getBoundingClientRect();
        const f = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
        button.style.setProperty("--as-f", f.toFixed(3));
        button.classList.add("is-scrubbing");
        spriteThumb(view, thumb, marker.from + f * (marker.to - marker.from), THUMB);
      });
      button.addEventListener("pointerleave", () => {
        delete button.dataset.downX;
        button.classList.remove("is-scrubbing");
        if (exact.has(button)) showExact(button);
        else spriteThumb(view, thumb, marker.from, THUMB);
      });
    });

    // A row under the pointer (or focused) lights its stretch on the act's lane.
    let ghost = null;
    const clearGhost = () => { ghost?.remove(); ghost = null; };
    box.addEventListener("auto-seek-close", clearGhost);
    function showGhost(k) {
      clearGhost();
      const marker = markers[k];
      const track = laneTrack(view, marker.act);
      if (!track || !(duration > 0)) return;
      ghost = document.createElement("i");
      ghost.className = "auto-seek-mk-ghost";
      ghost.style.setProperty("--as-c", actColour(marker.act));
      ghost.style.left = `${pct(marker.from)}%`;
      ghost.style.width = `${pct(Math.min(marker.to, duration) - marker.from)}%`;
      track.appendChild(ghost);
    }
    const ghostFor = (event) => { const item = event.target.closest(".auto-seek-mk-item"); if (item) showGhost(Number(item.dataset.k)); };
    box.addEventListener("pointerover", ghostFor);
    box.addEventListener("focusin", ghostFor);
    box.querySelector(".auto-seek-mk-list").addEventListener("pointerleave", clearGhost);

    const save = box.querySelector(".auto-seek-mk-save");
    const saveLabel = save.querySelector(".auto-seek-mk-label");
    const result = box.querySelector(".auto-seek-mk-result");
    const picked = () => markers.filter((_, k) => box.querySelector(`input[data-k="${k}"]`)?.checked);
    let lastLabel = "";
    const label = () => {
      const n = picked().length;
      const text = n ? `Add ${plural(n, "marker")}` : "Add markers";
      if (text !== lastLabel && lastLabel) bump(save);
      lastLabel = saveLabel.textContent = text;
      save.disabled = !n;
    };
    label();
    box.addEventListener("change", (event) => {
      event.target.closest(".auto-seek-mk-item")?.classList.toggle("is-off", !event.target.checked);
      label();
    });
    box.addEventListener("click", async (event) => {
      const remove = event.target.closest(".auto-seek-mk-remove");
      if (remove) {
        const k = Number(remove.dataset.k);
        remove.disabled = true;
        try {
          await operation({ op: "undo_markers", scene_id: view.id, marker_ids: [markers[k].added] });
          liftPins(view, [String(markers[k].added)]);
          const item = items[k];
          item.classList.add("is-removed");
          item.querySelector(".is-added").textContent = "removed; it won't come back";
        } catch (error) {
          remove.disabled = false;
          result.textContent = `Couldn't remove it: ${error.message}`;
        }
        return;
      }
      const thumb = event.target.closest(".auto-seek-mk-thumb");
      if (!thumb) return;
      delete thumb.dataset.downX;
      if (thumb.dataset.dragged) { delete thumb.dataset.dragged; return; } // that was a slide through it, not a tap
      const time = Number(thumb.dataset.time);
      seekPlayer(view, time);
      view.userSeeked = true;
      if (view.video.paused && !view.keepPaused) playVideo(view).catch(() => {});
      followZoom(view, time);
      glidePlayhead(view, time);
    });
    box.querySelector(".auto-seek-mk-cancel").addEventListener("click", box.close);

    save.addEventListener("click", async () => {
      const chosen = picked();
      save.disabled = true;
      box.classList.add("is-saving");
      box.querySelectorAll("input").forEach((input) => { input.disabled = true; });
      save.style.setProperty("--as-p", "0");
      saveLabel.textContent = "Adding…";
      let out;
      try {
        out = await operation({ op: "save_markers", scene_id: view.id, markers: chosen.map(({ act, from, to, kind }) => ({ act, from, to, kind })) });
      } catch (error) {
        box.classList.remove("is-saving");
        box.classList.add("is-failed");
        saveLabel.textContent = "Stopped";
        result.textContent = `Couldn't add them: ${error.message}`;
        return;
      }
      // Then the show: each row sends its marker to the seek bar.
      const ids = out.markers || [];
      for (const [n, marker] of chosen.entries()) {
        if (!box.isConnected) break;
        const item = items[markers.indexOf(marker)];
        item.classList.add("is-saved");
        flyToBar(view, item.querySelector(".auto-seek-mk-act i"), ids[n]?.[0], marker.act, marker.from, duration);
        save.style.setProperty("--as-p", String((n + 1) / chosen.length));
        saveLabel.textContent = `Adding… ${n + 1} / ${chosen.length}`;
        if (!reducedMotion()) await sleep(120);
      }
      if (!reducedMotion()) await sleep(450);
      box.classList.remove("is-saving");
      box.classList.add("is-done");
      saveLabel.textContent = `${plural(ids.length, "marker")} added`;
      burst(save, [...new Set(chosen.map((marker) => actColour(marker.act)))]);
      box.querySelector(".auto-seek-mk-cancel").textContent = "Close";
      result.innerHTML = '<button type="button" class="auto-seek-mk-undo">Undo</button>';
      result.querySelector(".auto-seek-mk-undo").addEventListener("click", async (event) => {
        event.target.disabled = true;
        try {
          await operation({ op: "undo_markers", scene_id: view.id, marker_ids: ids.map(([id]) => id) });
          liftPins(view, ids.map(([id]) => String(id)));
          result.textContent = "Removed them. They won't come back.";
          saveLabel.textContent = "Undone";
        } catch (error) {
          event.target.disabled = false;
          result.textContent = `Couldn't undo: ${error.message}`;
        }
      });
    });
  }

  // Tag scene…: a scene tag for each act with a marker, with how much of the
  // scene its markers cover; saved tags stamp into the scene's row.
  async function openTags(view) {
    const box = markBox(view, "tags", "Looking at the acts…");
    if (!box) return;
    let answer;
    try {
      answer = await operation({ op: "markers", scene_id: view.id, narrow: false });
    } catch (error) {
      answer = { error: error.message };
    }
    if (!box.isConnected) return;
    box.classList.remove("is-loading");
    const tags = answer.tags || [];
    if (answer.error || !tags.length) {
      box.innerHTML = `<p class="auto-seek-mk-note">${escapeHtml(answer.error || "No act clear enough to tag this scene with.")}</p>` +
        '<div class="auto-seek-mk-foot"><button type="button" class="auto-seek-mk-cancel">Close</button></div>';
      box.querySelector(".auto-seek-mk-cancel").addEventListener("click", box.close);
      return;
    }
    const duration = answer.duration || view.timelineDuration || 1;
    box.innerHTML =
      `<p class="auto-seek-mk-note">A tag for each act the scene clearly has; the bar is how much of the scene it fills. Tags added here are named in the scene's ${AUTO_FIELD} field.</p>` +
      '<div class="auto-seek-mk-chips">' + tags.map((tag, k) =>
        `<label class="auto-seek-mk-chip${tag.has ? " is-has" : ""}" style="--as-c:${actColour(tag.act)};--as-i:${Math.min(k, 14)}">` +
        `<input type="checkbox" data-t="${k}"${tag.has ? " disabled" : tag.maybe ? "" : " checked"}><span><b>${escapeHtml(tag.tag.name)}</b>` +
        `${tag.tag.id ? "" : ' <span class="auto-seek-mk-new">new tag</span>'}<small>${tag.has ? "on the scene" : tag.scene ? `${tag.maybe ? "maybe" : "seen in the scene"} · ${Math.round((tag.score || 0) * 100)}%` : spanText(tag.cover)}</small>` +
        `<span class="auto-seek-mk-cover"><i style="--as-w:${Math.max(4, Math.min(100, 100 * Math.sqrt(tag.cover / duration))).toFixed(1)}%"></i></span></span></label>`).join("") + "</div>" +
      '<div class="auto-seek-mk-stamps"><span>On this scene</span></div>' +
      '<div class="auto-seek-mk-foot"><button type="button" class="auto-seek-mk-save"><span class="auto-seek-mk-fill"></span><span class="auto-seek-mk-label"></span></button>' +
      '<button type="button" class="auto-seek-mk-cancel">Cancel</button><span class="auto-seek-mk-result" aria-live="polite"></span></div>';
    const stamps = box.querySelector(".auto-seek-mk-stamps");
    for (const name of answer.scene_tags || []) {
      const pill = document.createElement("span");
      pill.className = "auto-seek-mk-stamp";
      pill.textContent = name;
      stamps.appendChild(pill);
    }
    requestAnimationFrame(() => box.classList.add("is-filled")); // the cover bars fill
    const save = box.querySelector(".auto-seek-mk-save");
    const saveLabel = save.querySelector(".auto-seek-mk-label");
    const result = box.querySelector(".auto-seek-mk-result");
    const picked = () => tags.filter((_, k) => box.querySelector(`input[data-t="${k}"]`).checked && !tags[k].has);
    let lastLabel = "";
    const label = () => {
      const n = picked().length;
      const text = n ? `Add ${plural(n, "tag")}` : "Add tags";
      if (text !== lastLabel && lastLabel) bump(save);
      lastLabel = saveLabel.textContent = text;
      save.disabled = !n;
    };
    label();
    box.addEventListener("change", label);
    box.querySelector(".auto-seek-mk-cancel").addEventListener("click", box.close);
    save.addEventListener("click", async () => {
      const chosen = picked();
      save.disabled = true;
      box.querySelectorAll("input").forEach((input) => { input.disabled = true; });
      saveLabel.textContent = "Adding…";
      let out;
      try {
        out = await operation({ op: "save_markers", scene_id: view.id, tags: chosen.map((tag) => tag.act) });
      } catch (error) {
        saveLabel.textContent = "Stopped";
        result.textContent = `Couldn't add them: ${error.message}`;
        return;
      }
      const added = out.tags || [];
      for (const tag of chosen) {
        if (!box.isConnected) break;
        const pill = document.createElement("span");
        pill.className = `auto-seek-mk-stamp is-new${reducedMotion() ? "" : " is-stamping"}`;
        pill.style.setProperty("--as-c", actColour(tag.act));
        pill.textContent = tag.tag.name;
        stamps.appendChild(pill);
        box.querySelector(`input[data-t="${tags.indexOf(tag)}"]`).closest(".auto-seek-mk-chip").classList.add("is-has");
        if (!reducedMotion()) await sleep(150);
      }
      box.classList.add("is-done");
      saveLabel.textContent = `${plural(added.length, "tag")} added`;
      box.querySelector(".auto-seek-mk-cancel").textContent = "Close";
      result.innerHTML = '<button type="button" class="auto-seek-mk-undo">Undo</button>';
      result.querySelector(".auto-seek-mk-undo").addEventListener("click", async (event) => {
        event.target.disabled = true;
        try {
          await operation({ op: "undo_markers", scene_id: view.id, tags_only: true });
          stamps.querySelectorAll(".is-new").forEach((pill) => pill.remove());
          result.textContent = "Removed them. They won't come back.";
          saveLabel.textContent = "Undone";
        } catch (error) {
          event.target.disabled = false;
          result.textContent = `Couldn't undo: ${error.message}`;
        }
      });
    });
  }

  // After a scan this page watched, when a setting or the Scenes page had
  // Auto Seek add markers: they drop onto the seek bar left to right, and a
  // note says what was added, with Review and Undo.
  function showMarking(view, on) {
    const top = view.timeline?.querySelector(".auto-seek-tl-top");
    if (!top) return;
    let note = top.querySelector(".auto-seek-mk-marking");
    if (!on) { note?.remove(); return; }
    if (note) return;
    note = document.createElement("span");
    note.className = "auto-seek-mk-marking";
    note.innerHTML = '<span class="auto-seek-mk-spin" aria-hidden="true"></span>Adding markers…';
    top.querySelector(".auto-seek-tl-head").after(note);
  }

  async function celebrateMarks(view, marks) {
    showMarking(view, false);
    const panel = view.timeline;
    const markers = (marks?.markers || []).slice().sort((a, b) => a[2] - b[2]);
    const tags = marks?.tags || [];
    if (!panel || (!markers.length && !tags.length)) return;
    const duration = view.timelineDuration || 0;
    for (const [id, act, time] of markers) {
      if (current !== view) return;
      dropPin(view, id, act, time, duration);
      lockOn(view, act, time, duration);
      if (!reducedMotion()) await sleep(110);
    }
    panel.querySelector(".auto-seek-mk-toast")?.remove();
    const toast = document.createElement("div");
    toast.className = "auto-seek-mk-toast";
    toast.setAttribute("role", "status");
    const what = [markers.length ? plural(markers.length, "marker") : "", tags.length ? plural(tags.length, "scene tag") : ""].filter(Boolean).join(" and ");
    toast.innerHTML = `<span>Auto Seek added <b>${escapeHtml(what)}</b></span>` +
      (markers.length ? '<button type="button" class="auto-seek-mk-review">Review</button>' : "") +
      '<button type="button" class="auto-seek-mk-undo">Undo</button><button type="button" class="auto-seek-mk-dismiss" aria-label="Dismiss">×</button>';
    panel.querySelector(".auto-seek-tl-top").after(toast);
    burst(toast.querySelector("b"), [...new Set(markers.map(([, act]) => actColour(act)))]);
    toast.querySelector(".auto-seek-mk-review")?.addEventListener("click", () => { toast.remove(); openMarkers(view); });
    toast.querySelector(".auto-seek-mk-dismiss").addEventListener("click", () => toast.remove());
    toast.querySelector(".auto-seek-mk-undo").addEventListener("click", async (event) => {
      event.target.disabled = true;
      try {
        await operation({ op: "undo_markers", scene_id: view.id });
        liftPins(view);
        toast.innerHTML = "<span>Removed them. This scene won't get them again.</span>";
        setTimeout(() => toast.remove(), 4000);
      } catch (error) {
        event.target.disabled = false;
      }
    });
  }

  // ── Scenes page: mark the selected scenes ──────────────────────────────

  // The scene list's selection, from its props (Stash's SceneList), for the
  // ⋯ menu's Auto Seek items. Arguments pass through untouched.
  let listSelection = null;
  let listFilter = null;
  window.PluginApi?.patch?.before?.("SceneList", function (...args) {
    if (args[0]?.selectedIds instanceof Set) listSelection = args[0].selectedIds;
    if (typeof args[0]?.filter?.makeFilter === "function") listFilter = args[0].filter;
    return args;
  });

  // What a run over the list's current filter asks the backend for: Stash's
  // own scene filter and search text, in the list's order.
  function filterLook(filter) {
    const find = typeof filter.makeFindFilter === "function" ? filter.makeFindFilter() : {};
    return { scene_filter: filter.makeFilter(), q: find.q || undefined, sort: find.sort || undefined, direction: find.direction || undefined };
  }

  // The ⋯ menu of a scene list: two items while scenes are selected.
  document.addEventListener?.("click", (event) => {
    if (!event.target.closest?.(".dropdown-toggle")) return;
    setTimeout(() => {
      const menu = document.querySelector(".scene-list-operations-dropdown.show");
      if (!menu || menu.querySelector(".auto-seek-bulk-item") || (!listSelection?.size && !listFilter)) return;
      const item = (text, action) => {
        const link = document.createElement("a");
        link.href = "#";
        link.className = "dropdown-item bg-secondary text-white auto-seek-bulk-item";
        link.textContent = text;
        link.addEventListener("click", (click) => {
          click.preventDefault();
          menu.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
          document.body.click();
          action(listSelection ? [...listSelection] : []);
        });
        return link;
      };
      if (listSelection?.size) {
        menu.appendChild(item("Auto Seek: add markers…", (ids) => bulkSheet(ids)));
        menu.appendChild(item("Auto Seek: remove its markers", (ids) => bulkRemove(ids)));
      }
      if (listFilter) {
        const filter = listFilter;
        menu.appendChild(item("Auto Seek: add markers to this filter…", () => filterSheet(filterLook(filter))));
      }
      menu.appendChild(item("Auto Seek: runs", () => goToRuns()));
    }, 0);
  }, true);

  // The Runs page.
  function goToRuns() {
    window.location.assign(RUNS_PATH);
  }

  // Every scene the list's filter matches (not only the page shown), as one
  // run the background worker goes through; its progress is one count.
  async function filterSheet(look) {
    const bar = bulkBar();
    bar.innerHTML = '<p><span class="auto-seek-mk-spin" aria-hidden="true"></span>Counting the scenes in this filter…</p>';
    let check;
    try {
      check = await operation({ op: "filter_check", ...look });
    } catch (error) {
      bar.innerHTML = `<p>Couldn't read the filter: ${escapeHtml(error.message)}</p><div class="auto-seek-bulk-foot"><button type="button" class="btn btn-secondary auto-seek-bulk-close">Close</button></div>`;
      bar.querySelector(".auto-seek-bulk-close").addEventListener("click", () => bar.remove());
      return;
    }
    const unscanned = check.total - check.scanned;
    const minutes = Math.round(unscanned * 2);
    bar.innerHTML =
      `<h3>Add Auto Seek markers to all ${plural(check.total, "scene")} in this filter</h3>` +
      (check.timeline === false ? '<p>The whole-scene scan is off ("Don\'t scan whole scenes"); markers come from it.</p>' :
        `<p>${check.scanned} scanned already.${unscanned ? ` ${unscanned} ${unscanned === 1 ? "needs" : "need"} a whole-scene scan first, in the background (roughly ${minutes < 90 ? `${minutes} min` : `${Math.round(minutes / 60)} h`} with the accurate model).` : ""}` +
        `${check.marked ? ` ${check.marked} ${check.marked === 1 ? "was" : "were"} marked before and ${check.marked === 1 ? "gets" : "get"} no more.` : ""}</p>`) +
      '<div class="auto-seek-bulk-opts"><label><input type="checkbox" class="auto-seek-bulk-m" checked> Markers</label><label><input type="checkbox" class="auto-seek-bulk-t"> Scene tags</label></div>' +
      '<div class="auto-seek-bulk-foot"><button type="button" class="btn btn-primary auto-seek-bulk-go">Start</button><button type="button" class="btn btn-secondary auto-seek-bulk-close">Cancel</button></div>';
    bar.querySelector(".auto-seek-bulk-close").addEventListener("click", () => bar.remove());
    const go = bar.querySelector(".auto-seek-bulk-go");
    go.disabled = check.timeline === false || check.total === 0;
    bar.addEventListener("change", () => { go.disabled = check.timeline === false || check.total === 0 || !bar.querySelector(".auto-seek-bulk-m").checked && !bar.querySelector(".auto-seek-bulk-t").checked; });
    go.addEventListener("click", () => followRun(bar, { op: "start_run", ...look, name: `${look.q ? `“${look.q}”` : "Filter"} · ${plural(check.total, "scene")}`,
      markers: bar.querySelector(".auto-seek-bulk-m").checked, tags: bar.querySelector(".auto-seek-bulk-t").checked }));
  }

  // A run's progress: queued scenes left, markers added so far.
  async function followRun(bar, start) {
    bar.innerHTML = '<p class="auto-seek-bulk-tally">Added <b class="auto-seek-bulk-n">0</b> markers · <span class="auto-seek-bulk-d">0</span> of ' +
      '<span class="auto-seek-bulk-t2">…</span> scenes</p><div class="auto-seek-bulk-track"><i></i></div><p class="auto-seek-bulk-note">It goes on in the background; you can leave this page.</p>' +
      '<div class="auto-seek-bulk-foot"><button type="button" class="btn btn-secondary auto-seek-bulk-close">Hide</button></div>';
    bar.querySelector(".auto-seek-bulk-close").addEventListener("click", () => bar.remove());
    let run;
    try {
      run = await operation(start);
    } catch (error) {
      bar.querySelector("p").textContent = `Couldn't start: ${error.message}`;
      return;
    }
    let shown = -1;
    while (bar.isConnected) {
      const finished = run.done + run.failed;
      bar.querySelector(".auto-seek-bulk-t2").textContent = String(run.total);
      bar.querySelector(".auto-seek-bulk-d").textContent = String(finished);
      const n = bar.querySelector(".auto-seek-bulk-n");
      if (n && run.added.markers !== shown) { n.textContent = String(run.added.markers); if (shown >= 0) bump(n); shown = run.added.markers; }
      bar.querySelector(".auto-seek-bulk-track i")?.style.setProperty("--as-p", String(finished / Math.max(1, run.total)));
      if (run.finished) break;
      await sleep(5000);
      try {
        run = await operation({ op: "run_status", run_id: run.run_id });
      } catch {
        await sleep(5000);
      }
    }
    if (!bar.isConnected) return;
    bar.classList.add("is-done");
    bar.innerHTML = `<p class="auto-seek-bulk-tally">Added <b>${plural(run.added.markers, "marker")}</b>${run.added.tags ? ` and ${plural(run.added.tags, "scene tag")}` : ""} to ${plural(run.total, "scene")}` +
      `${run.failed ? ` · ${run.failed} couldn't be scanned` : ""}.</p><div class="auto-seek-bulk-foot"><button type="button" class="btn btn-secondary auto-seek-bulk-runs">All runs</button><button type="button" class="btn btn-secondary auto-seek-bulk-close">Close</button></div>`;
    bar.querySelector(".auto-seek-bulk-runs").addEventListener("click", () => { bar.remove(); goToRuns(); });
    burst(bar.querySelector("b"), ["#ffb81f", "#5b9dff", "#ff5fa2", "#b98cff", "#2dd4bf"]);
    bar.querySelector(".auto-seek-bulk-close").addEventListener("click", () => bar.remove());
  }

  function sceneCards(ids) {
    const cards = new Map();
    for (const card of document.querySelectorAll(".scene-card")) {
      const id = card.querySelector('a[href^="/scenes/"]')?.getAttribute("href").match(/^\/scenes\/(\d+)/)?.[1];
      if (id && ids.includes(id)) cards.set(id, card);
    }
    return cards;
  }

  function bulkBar() {
    document.querySelector(".auto-seek-bulk")?.remove();
    const bar = document.createElement("div");
    bar.className = "auto-seek-bulk";
    bar.setAttribute("role", "dialog");
    bar.setAttribute("aria-label", "Auto Seek markers");
    document.body.appendChild(bar);
    return bar;
  }

  async function bulkSheet(ids) {
    const bar = bulkBar();
    bar.innerHTML = '<p><span class="auto-seek-mk-spin" aria-hidden="true"></span>Checking the selected scenes…</p>';
    let check;
    try {
      check = await operation({ op: "bulk_check", ids });
    } catch (error) {
      bar.innerHTML = `<p>Couldn't check them: ${escapeHtml(error.message)}</p><div class="auto-seek-bulk-foot"><button type="button" class="btn btn-secondary auto-seek-bulk-close">Close</button></div>`;
      bar.querySelector(".auto-seek-bulk-close").addEventListener("click", () => bar.remove());
      return;
    }
    const unscanned = check.total - check.scanned;
    bar.innerHTML =
      `<h3>Add Auto Seek markers to ${plural(check.total, "scene")}</h3>` +
      (check.timeline === false ? '<p>The whole-scene scan is off ("Don\'t scan whole scenes"); markers come from it.</p>' :
        `<p>${check.scanned} scanned already.${unscanned ? ` ${unscanned} ${unscanned === 1 ? "needs" : "need"} a whole-scene scan first, a few minutes each in the background.` : ""}` +
        `${check.marked ? ` ${check.marked} ${check.marked === 1 ? "was" : "were"} marked before and ${check.marked === 1 ? "gets" : "get"} no more.` : ""} Acts already marked, and a mid-scene finish when there is one near the end, are skipped.</p>`) +
      '<div class="auto-seek-bulk-opts"><label><input type="checkbox" class="auto-seek-bulk-m" checked> Markers</label><label><input type="checkbox" class="auto-seek-bulk-t"> Scene tags</label></div>' +
      '<div class="auto-seek-bulk-foot"><button type="button" class="btn btn-primary auto-seek-bulk-go">Start</button><button type="button" class="btn btn-secondary auto-seek-bulk-close">Cancel</button></div>';
    bar.querySelector(".auto-seek-bulk-close").addEventListener("click", () => bar.remove());
    const go = bar.querySelector(".auto-seek-bulk-go");
    go.disabled = check.timeline === false;
    bar.addEventListener("change", () => { go.disabled = check.timeline === false || !bar.querySelector(".auto-seek-bulk-m").checked && !bar.querySelector(".auto-seek-bulk-t").checked; });
    go.addEventListener("click", () => runBulk(bar, ids, bar.querySelector(".auto-seek-bulk-m").checked, bar.querySelector(".auto-seek-bulk-t").checked));
  }

  async function runBulk(bar, ids, markers, tags) {
    bar.innerHTML = '<p class="auto-seek-bulk-tally">Added <b class="auto-seek-bulk-n">0</b> markers · <span class="auto-seek-bulk-d">0</span> of ' +
      `${ids.length} scenes</p><div class="auto-seek-bulk-track"><i></i></div><div class="auto-seek-bulk-foot"><button type="button" class="btn btn-secondary auto-seek-bulk-close">Hide</button></div>`;
    bar.querySelector(".auto-seek-bulk-close").addEventListener("click", () => bar.remove());
    try {
      await operation({ op: "bulk_markers", ids, markers, tags });
    } catch (error) {
      bar.querySelector("p").textContent = `Couldn't start: ${error.message}`;
      return;
    }
    const seen = new Map();
    let total = 0;
    let tagTotal = 0;
    while (true) {
      let status;
      try {
        status = (await operation({ op: "bulk_status", ids })).scenes || {};
      } catch (error) {
        await sleep(5000);
        continue;
      }
      const cards = sceneCards(ids);
      let finished = 0;
      for (const id of ids) {
        const state = status[id] || { state: "none" };
        const ended = state.state === "done" || state.state === "failed" || state.state === "none";
        finished += ended;
        const card = cards.get(id);
        if (card) decorateCard(card, state, seen.get(id) !== state.state);
        if (ended && !seen.has(`${id}:counted`)) {
          seen.set(`${id}:counted`, true);
          total += state.markers || 0;
          tagTotal += state.tags || 0;
          const n = bar.querySelector(".auto-seek-bulk-n");
          if (n) { n.textContent = String(total); bump(n); }
        }
        seen.set(id, state.state);
      }
      const d = bar.querySelector(".auto-seek-bulk-d");
      if (d) d.textContent = String(finished);
      bar.querySelector(".auto-seek-bulk-track i")?.style.setProperty("--as-p", String(finished / ids.length));
      if (finished >= ids.length) break;
      await sleep(2500);
    }
    if (!bar.isConnected) return;
    bar.classList.add("is-done");
    bar.innerHTML = `<p class="auto-seek-bulk-tally">Added <b>${plural(total, "marker")}</b>${tagTotal ? ` and ${plural(tagTotal, "scene tag")}` : ""} to ${plural(ids.length, "scene")}.</p>` +
      '<div class="auto-seek-bulk-foot"><button type="button" class="btn btn-secondary auto-seek-bulk-undo">Undo all</button><button type="button" class="btn btn-secondary auto-seek-bulk-close">Close</button></div>';
    burst(bar.querySelector("b"), ["#ffb81f", "#5b9dff", "#ff5fa2", "#b98cff", "#2dd4bf"]);
    bar.querySelector(".auto-seek-bulk-close").addEventListener("click", () => bar.remove());
    bar.querySelector(".auto-seek-bulk-undo").addEventListener("click", () => bulkRemove(ids, bar));
  }

  // A card's state while its scene is worked on: a ring while it scans, then
  // its markers as ticks along the picture's bottom edge and a +N badge.
  function decorateCard(card, state, changed) {
    const preview = card.querySelector(".scene-card-preview") || card;
    let layer = preview.querySelector(":scope > .auto-seek-bulk-card");
    if (!layer) {
      layer = document.createElement("div");
      layer.className = "auto-seek-bulk-card";
      preview.appendChild(layer);
    }
    if (state.state === "queued" || state.state === "marking") {
      if (changed) layer.innerHTML = `<span class="auto-seek-bulk-state">${state.state === "queued" ? "queued" : '<span class="auto-seek-mk-spin" aria-hidden="true"></span>marking'}</span>`;
    } else if (state.state === "scanning") {
      const ring = layer.querySelector(".auto-seek-bulk-ring") || (() => {
        layer.innerHTML = '<span class="auto-seek-bulk-state"><svg class="auto-seek-bulk-ring" viewBox="0 0 34 34" aria-hidden="true"><circle cx="17" cy="17" r="13"/><circle cx="17" cy="17" r="13" class="is-done-part"/></svg></span>';
        return layer.querySelector(".auto-seek-bulk-ring");
      })();
      ring.querySelector(".is-done-part").style.strokeDashoffset = String(82 * (1 - (state.done || 0)));
    } else if (changed && (state.state === "done" || state.state === "failed")) {
      const duration = state.duration || 1;
      layer.innerHTML = `<span class="auto-seek-bulk-strip">${(state.marks || []).map(([act, time], k) =>
        `<i style="left:${((100 * time) / duration).toFixed(2)}%;--as-c:${actColour(act)};--as-i:${k}"></i>`).join("")}</span>` +
        (state.state === "failed" ? `<span class="auto-seek-bulk-badge is-failed" title="${escapeHtml(state.error || "")}">!</span>`
          : state.markers || state.tags ? `<span class="auto-seek-bulk-badge">+${state.markers || 0}</span>`
          : `<span class="auto-seek-bulk-badge is-none" title="${escapeHtml(state.skipped || "nothing clear enough")}">0</span>`);
    }
  }

  async function bulkRemove(ids, bar = bulkBar()) {
    bar.innerHTML = `<p><span class="auto-seek-mk-spin" aria-hidden="true"></span>Removing Auto Seek's markers from ${plural(ids.length, "scene")}…</p>`;
    try {
      const out = await operation({ op: "undo_markers", ids });
      bar.innerHTML = `<p>Removed ${plural(out.markers, "marker")} and ${plural(out.tags, "scene tag")}. These scenes won't get them again.</p>` +
        '<div class="auto-seek-bulk-foot"><button type="button" class="btn btn-secondary auto-seek-bulk-close">Close</button></div>';
      sceneCards(ids).forEach((card) => card.querySelector(".auto-seek-bulk-card")?.remove());
    } catch (error) {
      bar.innerHTML = `<p>Couldn't remove them: ${escapeHtml(error.message)}</p><div class="auto-seek-bulk-foot"><button type="button" class="btn btn-secondary auto-seek-bulk-close">Close</button></div>`;
    }
    bar.querySelector(".auto-seek-bulk-close").addEventListener("click", () => bar.remove());
  }

  function ensureTimeline(view) {
    if (view.timeline?.isConnected) return view.timeline;
    const wrapper = view.video.closest(".video-wrapper");
    if (!wrapper?.parentElement) return null;
    document.querySelectorAll(".auto-seek-timeline").forEach((old) => old.remove());
    const panel = document.createElement("section");
    panel.className = "auto-seek-timeline";
    panel.classList.toggle("is-collapsed", stored(TIMELINE_COLLAPSED_KEY));
    panel.classList.toggle("shows-more", stored(TIMELINE_MORE_KEY));
    panel.innerHTML =
      '<div class="auto-seek-tl-top"><button type="button" class="auto-seek-tl-head">' +
      '<span class="auto-seek-tl-title">Acts</span> <span class="auto-seek-tl-status"></span>' +
      '<span class="auto-seek-tl-found" hidden></span><span class="auto-seek-tl-now" hidden>Now: <b></b></span>' +
      '<span class="auto-seek-tl-chevron" aria-hidden="true">▾</span></button>' + ZOOM_HTML +
      '<button type="button" class="auto-seek-tl-addmk" hidden>Add markers…</button>' +
      '<button type="button" class="auto-seek-tl-addmk auto-seek-tl-addtag" hidden>Tag scene…</button></div>' +
      '<div class="auto-seek-tl-body"><div class="auto-seek-tl-rows"></div>' +
      '<button type="button" class="auto-seek-tl-more" hidden></button>' +
      '<span class="auto-seek-tl-scanline" hidden><i class="auto-seek-tl-scanthumb" hidden><b></b></i></span><span class="auto-seek-tl-playhead" hidden></span><span class="auto-seek-tl-cross" hidden></span>' +
      '<div class="auto-seek-tl-peek" hidden><span class="auto-seek-strip-peek-image"></span><span class="auto-seek-tl-peek-text"></span>' +
      '<span class="auto-seek-tl-peek-acts"></span></div>' +
      '<span class="auto-seek-tl-hint" hidden>Ctrl + scroll (or pinch) to zoom</span></div>';
    const head = panel.querySelector(".auto-seek-tl-head");
    head.setAttribute("aria-expanded", String(!panel.classList.contains("is-collapsed")));
    head.addEventListener("click", () => {
      const collapsed = panel.classList.toggle("is-collapsed");
      head.setAttribute("aria-expanded", String(!collapsed));
      store(TIMELINE_COLLAPSED_KEY, collapsed);
      if (!collapsed) alignTimeline(view);
    });
    panel.querySelector(".auto-seek-tl-more").addEventListener("click", () => {
      store(TIMELINE_MORE_KEY, panel.classList.toggle("shows-more"));
      if (view.tl) revealUpTo(view, view.tl.shown);
      else if (view.timelineAnswer) paintTimeline(view, view.timelineAnswer);
    });
    panel.querySelector(".auto-seek-tl-addmk:not(.auto-seek-tl-addtag)").addEventListener("click", () => openMarkers(view));
    panel.querySelector(".auto-seek-tl-addtag").addEventListener("click", () => openTags(view));
    const rows = panel.querySelector(".auto-seek-tl-rows");
    attachZoom(view, panel);
    // A tap on a lane plays from there; on an act's name, from the act's next
    // stop (where it starts, then each later peak, then round again). When an
    // extension asks for it (see keepPaused), a paused video stays paused.
    // One-shot animations end for good: a row moved in the page would
    // otherwise replay them.
    rows.addEventListener("animationend", (event) => {
      const target = event.target;
      if (target.classList?.contains("pop")) target.classList.remove("pop");
      if (target.classList?.contains("ring")) target.classList.remove("ring");
      if (event.animationName === "auto-seek-tl-enter") target.closest(".auto-seek-tl-row")?.classList.remove("is-new");
    });
    rows.addEventListener("click", (event) => {
      if (current !== view) return;
      if (view.zoomDragged) { view.zoomDragged = false; return; } // that was a drag, not a tap
      if (event.target.closest(".auto-seek-tl-frame")) {
        seekPlayer(view, Number(event.target.closest(".auto-seek-tl-frame").dataset.time));
        view.userSeeked = true;
        if (view.video.paused && !view.keepPaused) playVideo(view).catch(() => {});
        return;
      }
      const chapter = event.target.closest(".auto-seek-tl-chapter");
      if (chapter) {
        seekPlayer(view, Number(chapter.dataset.from));
        view.userSeeked = true;
        if (view.video.paused && !view.keepPaused) playVideo(view).catch(() => {});
        return;
      }
      const name = event.target.closest(".auto-seek-tl-name");
      const lane = event.target.closest(".auto-seek-tl-lane");
      let time = null;
      const seenRow = name?.closest(".auto-seek-tl-row.is-seen");
      if (seenRow) {
        const stops = seenRow.dataset.seenStops.split(",").map(Number);
        const stop = nextStop(stops, timeOf(view));
        if (!stop) return;
        const before = timeOf(view);
        seekPlayer(view, stop.time);
        view.userSeeked = true;
        if (view.video.paused && !view.keepPaused) playVideo(view).catch(() => {});
        followZoom(view, stop.time);
        glidePlayhead(view, stop.time);
        toast(view, `${seenRow.dataset.seen} seen${stops.length > 1 ? ` ${stop.index + 1}/${stops.length}` : ""} · ${formatTime(stop.time)}${stop.wrapped && stops.length > 1 ? " (back to the first)" : ""}`,
          () => setTime(view, before));
        return;
      }
      if (name) {
        const act = name.closest(".auto-seek-tl-row").dataset.act;
        const stops = stopsOf(view, act);
        const stop = nextStop(stops, timeOf(view));
        if (!stop) return;
        const before = timeOf(view);
        seekPlayer(view, stop.time);
        view.userSeeked = true;
        if (view.video.paused && !view.keepPaused) playVideo(view).catch(() => {});
        followZoom(view, stop.time);
        glidePlayhead(view, stop.time);
        lightStretch(view, act, stop.time);
        const where = stops.length > 1 ? ` ${stop.index + 1}/${stops.length}` : "";
        const kind = act === "cumshot" ? finishAt(view, stop.time) : null;
        toast(view, `${actLabel(kind || act)}${where} · ${formatTime(stop.time)}${stop.wrapped && stops.length > 1 ? " (back to the first)" : ""}`,
          () => setTime(view, before));
        return;
      }
      if (lane && view.timelineDuration) time = laneTime(view, lane, event.clientX);
      if (time == null) return;
      seekPlayer(view, time);
      glidePlayhead(view, time);
      view.userSeeked = true;
      if (view.video.paused && !view.keepPaused) playVideo(view).catch(() => {});
    });
    attachTimelinePeek(view, panel);
    // Below the player and its scrubber, not inside the player: Stash sizes
    // the player to the window, so rows added inside would shrink the video.
    const host = wrapper.closest(".scene-player-container");
    if (host) host.appendChild(panel); else (view.strip?.isConnected ? view.strip : wrapper).after(panel);
    // Where the details column sits below the navigation bar, for keeping it
    // pinned there while the page scrolls (see auto-seek.css).
    const tabs = host?.parentElement?.querySelector(":scope > .scene-tabs");
    if (tabs) document.documentElement.style.setProperty("--auto-seek-tabs-top", `${Math.max(0, tabs.getBoundingClientRect().top + window.scrollY)}px`);
    view.timeline = panel;
    view.video.addEventListener("timeupdate", () => movePlayhead(view));
    const playing = () => panel.classList.toggle("is-playing", !view.video.paused);
    for (const type of ["play", "pause", "ended"]) view.video.addEventListener(type, playing);
    playing();
    view.timelineResize?.disconnect();
    view.timelineResize = new ResizeObserver(() => { alignTimeline(view); scrollIfClipped(host, panel); });
    view.timelineResize.observe(panel);
    alignTimeline(view);
    scrollIfClipped(host, panel);
    emit(view, "panel");
    return panel;
  }

  // ── extensions ──
  // Another plugin can add to the timeline (the development tools in this
  // repository's auto-seek-dev/, which releases don't include) by pushing a
  // function onto window.AutoSeekExtensions, before or after this script
  // loads. It is called once per scene page with the API below and returns
  // handlers: panel() when the timeline panel is (re)built, rows() when rows
  // were added or redrawn.
  const extensions = (window.AutoSeekExtensions ||= []);

  function extensionApi(view) {
    return {
      sceneId: view.id,
      video: view.video,
      // The scene time from Stash's player: a converted stream restarts the
      // <video> element's own clock at every seek.
      get time() { return timeOf(view); },
      get panel() { return view.timeline; },
      get active() { return current === view; },
      get duration() { return view.timelineDuration; },
      get acts() { return view.timelineActs || []; },
      get frames() { return view.timelineFrames || []; },
      // While on, taps that move the video leave a paused video paused.
      keepPaused(on) { view.keepPaused = Boolean(on); },
      // To `time`, with the usual "Skipped to" toast (and Undo) unless quiet.
      seek(time, quiet = false) {
        if (quiet) setTime(view, time); else seekPlayer(view, time);
        view.userSeeked = true;
      },
      pause: () => pauseVideo(view),
      toast: (text, undo) => toast(view, text, undo),
      nearestFrame: (time) => nearestFrame(view, time),
      exactFrame: (time) => exactFrame(view.id, time),
      graphql,
      formatTime,
      actLabel,
    };
  }

  function emit(view, type) {
    if (!extensions.length || !view.timeline) return;
    view.extensions ||= new Map();
    for (const extension of extensions) {
      try {
        if (!view.extensions.has(extension)) view.extensions.set(extension, extension(extensionApi(view)) || {});
        const handlers = view.extensions.get(extension);
        if (type !== "panel" && !handlers.attached) { handlers.attached = true; handlers.panel?.(); }
        if (type === "panel") handlers.attached = true;
        handlers[type]?.();
      } catch (error) {
        console.error("Auto Seek extension:", error);
      }
    }
  }

  // Some themes (Refract, for one) lock the player column to the window's
  // height and clip what's below it, so the panel would be cut off with no
  // way to scroll to it. There the column scrolls on its own (see
  // auto-seek.css).
  function scrollIfClipped(host, panel) {
    if (!host || host.classList.contains("auto-seek-scrolls") || !panel.isConnected) return;
    if (panel.getBoundingClientRect().bottom > host.getBoundingClientRect().bottom + 1) host.classList.add("auto-seek-scrolls");
  }

  function alignTimeline(view) {
    applyZoom(view);
  }

  // A line across the lanes at `time` (the playhead, or where the scan is).
  function placeLine(view, line, time) {
    if (!line || !view.timelineDuration || time == null) { if (line) line.hidden = true; return; }
    const lane = shownLane(view.timeline);
    if (!lane) { line.hidden = true; return; }
    const body = line.parentElement.getBoundingClientRect();
    const box = lane.getBoundingClientRect();
    const [from, to] = zoomOf(view);
    line.hidden = time < from - 0.01 || time > to + 0.01; // off to a side of the zoomed part
    line.style.left = `${box.left - body.left + (box.width * (Math.min(to, Math.max(from, time)) - from)) / (to - from)}px`;
  }

  function movePlayhead(view) {
    const time = timeOf(view);
    placeLine(view, view.timeline?.querySelector(".auto-seek-tl-playhead"), time);
    showNow(view, time);
  }

  // A tap that moves the video: the playhead glides there instead of
  // jumping (the video itself jumps at once).
  function glidePlayhead(view, time) {
    const head = view.timeline?.querySelector(".auto-seek-tl-playhead");
    if (!head || reducedMotion()) return;
    head.classList.add("is-gliding");
    placeLine(view, head, time);
    clearTimeout(view.glideTimer);
    view.glideTimer = setTimeout(() => head.classList.remove("is-gliding"), 260);
  }

  // The stretch of `act` a step landed on lights up once.
  function lightStretch(view, act, time) {
    const row = view.timeline?.querySelector(`.auto-seek-tl-row[data-act="${CSS.escape(act)}"]`);
    const track = row?.querySelector(".auto-seek-tl-track");
    const j = view.timelineActs?.indexOf(act) ?? -1;
    const duration = view.timelineDuration;
    if (!track || j < 0 || !(duration > 0) || reducedMotion()) return;
    const spacing = view.timelineAnswer?.spacing || view.tl?.spacing || 10;
    const limit = view.tl?.cursor ?? Infinity;
    const points = (view.timelineFrames || []).filter(([at]) => at <= limit).map(([at, scores]) => [at, scores[j] / 100]);
    const run = [...hitRuns(points, view.timelineThreshold ?? 0.8, spacing, duration), ...extraRuns(view, act)].find(([from, to]) => time >= from - spacing && time < to);
    const [from, to] = run || [time, time + spacing];
    track.querySelector(".auto-seek-tl-lit")?.remove();
    const lit = document.createElement("i");
    lit.className = "auto-seek-tl-lit";
    lit.style.left = `${((100 * from) / duration).toFixed(2)}%`;
    lit.style.width = `${((100 * (Math.min(to, duration) - from)) / duration).toFixed(2)}%`;
    lit.addEventListener("animationend", () => lit.remove());
    track.appendChild(lit);
  }

  // What is on screen at `time`: the acts the model is sure of there light up
  // (the surest one named in the header), with the chapter it falls in and
  // how far each act's stops have got.
  function showNow(view, time) {
    const panel = view.timeline;
    if (!panel || !view.timelineActs) return;
    const spacing = view.timelineAnswer?.spacing || view.tl?.spacing || 10;
    const threshold = 100 * (view.timelineAnswer?.threshold ?? view.tl?.threshold ?? 0.8);
    const near = nearestFrame(view, time);
    const scores = near && Math.abs(near[0] - time) <= spacing ? near[1] : null;
    let best = null;
    for (const row of panel.querySelectorAll(".auto-seek-tl-row")) {
      const j = view.timelineActs.indexOf(row.dataset.act);
      const on = Boolean(scores) && j > 0 && scores[j] >= threshold;
      row.classList.toggle("is-now", on);
      if (on && !row.classList.contains("is-unsure") && (!best || scores[j] > best.score)) best = { act: row.dataset.act, score: scores[j] };
    }
    const chip = panel.querySelector(".auto-seek-tl-now");
    if (chip && chip.dataset.act !== (best?.act || "")) {
      chip.dataset.act = best?.act || "";
      chip.hidden = !best;
      if (best) {
        chip.style.setProperty("--as-c", actColour(best.act));
        const name = chip.querySelector("b");
        name.textContent = actLabel(best.act);
        name.classList.remove("is-new");
        void name.offsetWidth; // restart the animation
        name.classList.add("is-new");
      }
    }
    for (const chapter of panel.querySelectorAll(".auto-seek-tl-chapter")) {
      chapter.classList.toggle("is-now", time >= Number(chapter.dataset.from) && time < Number(chapter.dataset.to));
    }
    for (const row of panel.querySelectorAll(".auto-seek-tl-row[data-stops]")) {
      const passed = row.dataset.stops.split(",").filter((stop) => Number(stop) <= time + 0.5).length;
      row.querySelectorAll(".auto-seek-tl-dots i").forEach((dot, k) => dot.classList.toggle("on", k === passed - 1));
    }
  }

  // The top-act strip above the lanes, from the frames shown so far.
  function paintChapters(view, frames) {
    const box = view.timeline?.querySelector(".auto-seek-tl-chapters");
    const duration = view.timelineDuration;
    if (!box || !(duration > 0)) return;
    const answer = view.timelineAnswer || view.tl || {};
    const segments = chapters(frames, view.timelineActs || [], answer.threshold ?? 0.8, answer.spacing || 10, duration, 0.5, view.timelineExtra || []);
    box.innerHTML = segments.map(({ act, from, to }) => {
      const width = (100 * (Math.min(to, duration) - from)) / duration;
      return `<button type="button" class="auto-seek-tl-chapter" data-act="${act}" data-from="${from}" data-to="${to}" ` +
        `style="left:${((100 * from) / duration).toFixed(2)}%;width:${width.toFixed(2)}%;--as-c:${actColour(act)}" ` +
        `title="${actLabel(act)} · ${formatTime(from)}">${width > 9 ? `<span>${actLabel(act)}</span>` : ""}</button>`;
    }).join("");
    box.hidden = box.previousElementSibling.hidden = !segments.length;
    box.insertAdjacentHTML("beforeend", ZOOM_WINDOW_HTML);
    paintBar(view, segments);
    placeZoomWindow(view);
  }

  // ── the seek bar ──
  // Stash's own seek bar carries the top-act strip: in full colour where the
  // video has played (a copy inside the played part, so it keeps step with
  // the player), dimmed ahead of it, and dotted past the scan while one runs.
  // Hovering it names the act under the pointer.
  function holderOf(video) {
    return video.closest(".video-js")?.querySelector(".vjs-progress-holder") || null;
  }

  function clearBar(video) {
    const holder = holderOf(video);
    if (!holder) return;
    holder.classList.remove("auto-seek-banded", "auto-seek-bar-scanning");
    holder.querySelectorAll(".auto-seek-bar-acts").forEach((acts) => { acts.autoSeekHtml = ""; acts.innerHTML = ""; });
  }

  function ensureBar(view) {
    const holder = holderOf(view.video);
    if (!holder) return null;
    const played = holder.querySelector(":scope > .vjs-play-progress");
    let bar = holder.querySelector(":scope > .auto-seek-bar");
    if (!bar) {
      bar = document.createElement("div");
      bar.className = "auto-seek-bar";
      bar.setAttribute("aria-hidden", "true");
      bar.innerHTML = '<span class="auto-seek-bar-acts"></span><span class="auto-seek-bar-unscanned"></span><i class="auto-seek-bar-tick"></i><span class="auto-seek-bar-sheen"></span>';
      // Over the buffered part, under the played one.
      const loaded = holder.querySelector(":scope > .vjs-load-progress");
      if (loaded) loaded.after(bar); else holder.prepend(bar);
    }
    if (played && !played.querySelector(":scope > .auto-seek-bar-played")) {
      played.insertAdjacentHTML("afterbegin", '<span class="auto-seek-bar-played" aria-hidden="true"><span class="auto-seek-bar-acts"></span></span>');
    }
    if (view.barHolder !== holder) {
      view.barHolder = holder;
      view.barResize?.disconnect();
      view.barResize = new ResizeObserver(() => holder.style.setProperty("--as-bar-w", `${holder.clientWidth}px`));
      view.barResize.observe(holder);
      attachBarTip(view, holder);
    }
    return bar;
  }

  function paintBar(view, segments) {
    if (current !== view) return;
    const bar = ensureBar(view);
    const duration = view.timelineDuration;
    if (!bar || !(duration > 0)) return;
    const holder = bar.parentElement;
    const html = segments.map(({ act, from, to }) =>
      `<i style="left:${((100 * from) / duration).toFixed(2)}%;width:${((100 * (Math.min(to, duration) - from)) / duration).toFixed(2)}%;background:${actColour(act)}"></i>`).join("");
    holder.querySelectorAll(".auto-seek-bar-acts").forEach((acts) => {
      if (acts.autoSeekHtml !== html) { acts.autoSeekHtml = html; acts.innerHTML = html; }
    });
    holder.classList.toggle("auto-seek-banded", segments.length > 0);
    view.barSegments = segments;
  }

  // How far the scan has got, on the seek bar (null: not scanning).
  function scanBar(view, time) {
    const holder = view.barHolder;
    if (!holder?.isConnected || !(view.timelineDuration > 0)) return;
    holder.classList.toggle("auto-seek-bar-scanning", time != null);
    if (time != null) holder.style.setProperty("--as-scan", `${Math.min(100, (100 * time) / view.timelineDuration).toFixed(2)}%`);
  }

  function sheenBar(view) {
    const holder = view.barHolder;
    if (!holder?.isConnected || reducedMotion()) return;
    holder.classList.remove("auto-seek-bar-shine");
    void holder.offsetWidth; // restart the animation
    holder.classList.add("auto-seek-bar-shine");
    setTimeout(() => holder.classList.remove("auto-seek-bar-shine"), 1200);
  }

  // The act under the pointer, in a tab just above Stash's time tooltip.
  function attachBarTip(view, holder) {
    const control = holder.closest(".vjs-progress-control") || holder;
    control.querySelector(":scope > .auto-seek-bar-tip")?.remove();
    const tip = document.createElement("span");
    tip.className = "auto-seek-bar-tip";
    tip.hidden = true;
    control.append(tip);
    const hide = () => { tip.hidden = true; };
    control.addEventListener("pointermove", (event) => {
      const box = holder.getBoundingClientRect();
      const duration = view.timelineDuration;
      if (current !== view || !(duration > 0) || !box.width) { hide(); return; }
      const time = (duration * Math.min(box.width, Math.max(0, event.clientX - box.left))) / box.width;
      const limit = view.tl?.cursor ?? Infinity;
      const segment = time <= limit ? (view.barSegments || []).find(({ from, to }) => time >= from && time < to) : null;
      if (!segment) { hide(); return; }
      tip.textContent = actLabel(segment.act);
      tip.style.setProperty("--as-c", actColour(segment.act));
      tip.hidden = false;
      const x = event.clientX;
      // Above the player's own time tooltip, once it has moved for this
      // pointer (about 54 px above the bar until it has shown).
      requestAnimationFrame(() => requestAnimationFrame(() => {
        const area = control.getBoundingClientRect();
        const time = control.querySelector(".vjs-mouse-display .vjs-time-tooltip")?.getBoundingClientRect();
        const above = time?.height && time.bottom <= box.top ? time.top : box.top - 54;
        tip.style.left = `${x - area.left}px`;
        tip.style.top = `${above - area.top - 2}px`;
      }));
    });
    control.addEventListener("pointerleave", hide);
  }

  const CHAPTERS_HTML = '<span class="auto-seek-tl-chapters-label" hidden>Top act</span><div class="auto-seek-tl-chapters" hidden></div>' +
    '<span class="auto-seek-tl-ruler-label"></span><div class="auto-seek-tl-ruler" aria-hidden="true"></div>' +
    '<span class="auto-seek-tl-frames-label" hidden>Frames</span><div class="auto-seek-tl-frames" hidden></div>';

  // An act's stops (see actStops) over the frames scanned so far (while a
  // scan runs, only those its line has revealed).
  function stopsOf(view, act) {
    const j = view.timelineActs?.indexOf(act) ?? -1;
    if (j < 0) return [];
    const limit = view.tl?.cursor ?? Infinity;
    const points = (view.timelineFrames || []).filter(([time]) => time <= limit).map(([time, scores]) => [time, scores[j] / 100]);
    const row = view.timeline?.querySelector(`.auto-seek-tl-row[data-act="${CSS.escape(act)}"]`);
    const first = row?.dataset.first ? Number(row.dataset.first) : null;
    const stops = actStops(points, first, TL_FLOOR, view.timelineThreshold, view.timelineAnswer?.spacing || view.tl?.spacing || 10, view.timelineDuration || Infinity);
    return stops.length || first == null ? stops : [first];
  }

  // Hovering a lane shows that moment: Stash's seek-bar thumbnail at once,
  // then the exact frame the scan scored nearest to it.
  function attachTimelinePeek(view, panel) {
    const rows = panel.querySelector(".auto-seek-tl-rows");
    const peek = panel.querySelector(".auto-seek-tl-peek");
    const image = peek.querySelector(".auto-seek-strip-peek-image");
    const text = peek.querySelector(".auto-seek-tl-peek-text");
    const others = peek.querySelector(".auto-seek-tl-peek-acts");
    const cross = panel.querySelector(".auto-seek-tl-cross");
    const hide = () => { peek.hidden = true; cross.hidden = true; };
    const show = async (event) => {
      const lane = event.target.closest(".auto-seek-tl-lane");
      const duration = view.timelineDuration;
      if (!lane || !duration) { hide(); return; }
      if (view.pinch || panel.classList.contains("is-panning")) { hide(); return; }
      const box = lane.getBoundingClientRect();
      const time = laneTime(view, lane, event.clientX);
      if (lane.dataset.seen) {
        const near = nearestFrame(view, time);
        if (!near) { hide(); return; }
        text.textContent = `${lane.dataset.seen} · ${formatTime(near[0])}`;
        others.innerHTML = "";
        placeLine(view, cross, near[0]);
        const body = peek.parentElement.getBoundingClientRect();
        const [from, to] = zoomOf(view);
        const x = box.left - body.left + (box.width * (near[0] - from)) / (to - from);
        peek.style.left = `${Math.min(Math.max(x, 85), body.width - 85)}px`;
        peek.style.top = `${box.top - body.top}px`;
        peek.hidden = false;
        peek.dataset.time = String(near[0]);
        const sprite = await sceneSprite(view.id);
        const cue = sprite && spriteCue(sprite.cues, near[0]);
        if (peek.dataset.time === String(near[0])) showImage(image, cue ? { url: sprite.sprite, cue } : null);
        return;
      }
      const j = view.timelineActs?.indexOf(lane.dataset.act) ?? -1;
      const near = nearestFrame(view, time); // nothing the scan line hasn't revealed yet
      if (!near || j < 0) { hide(); return; }
      const [at, scores] = near;
      text.textContent = `${actLabel(lane.dataset.act)} · ${formatTime(at)} · ${scores[j]}%`;
      // A line through every lane at that moment, and the other acts the
      // model saw there.
      placeLine(view, cross, at);
      const shown = new Set([...rows.querySelectorAll(".auto-seek-tl-lane")].filter((other) => other.offsetParent).map((other) => other.dataset.act));
      others.innerHTML = scores.map((percent, k) => [percent, view.timelineActs[k]])
        .filter(([percent, act], k) => k > 0 && k !== j && percent >= 100 * (view.timelineThreshold ?? 0.8) && shown.has(act))
        .sort((a, b) => b[0] - a[0]).slice(0, 3)
        .map(([percent, act]) => `<span style="--as-c:${actColour(act)}">${actLabel(act)} ${percent}%</span>`).join("");
      const body = peek.parentElement.getBoundingClientRect();
      const [from, to] = zoomOf(view);
      const x = box.left - body.left + (box.width * (at - from)) / (to - from);
      peek.style.left = `${Math.min(Math.max(x, 85), body.width - 85)}px`;
      peek.style.top = `${box.top - body.top}px`;
      peek.hidden = false;
      peek.dataset.time = String(at);
      const exact = frameCache.get(`${view.id}:${at}`);
      if (typeof exact === "string") { showImage(image, { url: exact }); return; }
      const sprite = await sceneSprite(view.id);
      const cue = sprite && spriteCue(sprite.cues, at);
      if (peek.dataset.time !== String(at)) return;
      showImage(image, cue ? { url: sprite.sprite, cue } : null);
      clearTimeout(peekTimer);
      peekTimer = setTimeout(async () => {
        const url = await exactFrame(view.id, at);
        if (url && peek.dataset.time === String(at) && !peek.hidden) showImage(image, { url });
      }, 120);
    };
    rows.addEventListener("pointermove", show);
    rows.addEventListener("pointerdown", show);
    rows.addEventListener("pointerleave", hide);
  }

  // ── zoom ──
  // The lanes show view.zoom, [from, to) of the scene. Each lane clips a
  // track (its bars and marks, placed in % of the scene) that two variables
  // on the panel widen and shift, so zooming moves no element by itself.
  // Ctrl + scroll or a pinch zooms where it points, a drag or a sideways
  // scroll pans, a double-click fits the stretch under it, and the window
  // on the top-act strip (always the whole scene) shows and moves the part.
  const ZOOM_HTML = '<span class="auto-seek-tl-zoom" hidden>' +
    '<button type="button" data-zoom="out" aria-label="Zoom out" title="Zoom out">−</button>' +
    '<span class="auto-seek-tl-zoom-label"></span>' +
    '<button type="button" data-zoom="in" aria-label="Zoom in" title="Zoom in (or Ctrl + scroll, or pinch, over the lanes)">+</button>' +
    '<button type="button" data-zoom="fit" title="Show the whole scene">Fit</button></span>';
  const ZOOM_WINDOW_HTML = '<i class="auto-seek-tl-shade is-before"></i><i class="auto-seek-tl-shade is-after"></i>' +
    '<i class="auto-seek-tl-window" title="Drag to move along the scene"></i>';
  const FRAMES_UNDER = 300; // a row of frames above the lanes when this little (s) or less shows

  function zoomOf(view) {
    const duration = view.timelineDuration || 0;
    if (!view.zoom) return [0, duration];
    return zoomWindow(view.zoom[0], view.zoom[1], duration, leastSpan(view));
  }

  // Never under six frames across (a minute, at the usual spacing), nor
  // more than about 120×.
  function leastSpan(view) {
    const spacing = view.timelineAnswer?.spacing || view.tl?.spacing || 10;
    return Math.max(6 * spacing, (view.timelineDuration || 0) / 120);
  }

  // A lane on screen to place lines by, or the ruler (same column) while
  // no act has a sure start yet and every lane is folded away.
  function shownLane(panel) {
    return [...(panel?.querySelectorAll(".auto-seek-tl-lane, .auto-seek-tl-ruler") || [])].find((lane) => lane.offsetParent && lane.clientWidth);
  }

  // The scene time under clientX on a lane, zoomed or not.
  function laneTime(view, lane, clientX) {
    const box = lane.getBoundingClientRect();
    const [from, to] = zoomOf(view);
    return from + (Math.min(Math.max(clientX - box.left, 0), box.width) / box.width) * (to - from);
  }

  function setZoom(view, from, to) {
    const duration = view.timelineDuration;
    if (!(duration > 0)) return;
    view.zoom = zoomWindow(from, to, duration, leastSpan(view));
    if (view.zoomQueued) return;
    view.zoomQueued = true;
    requestAnimationFrame(() => { view.zoomQueued = false; applyZoom(view); });
  }

  function animateZoom(view, from, to) {
    const duration = view.timelineDuration;
    if (!(duration > 0)) return;
    [from, to] = zoomWindow(from, to, duration, leastSpan(view));
    cancelAnimationFrame(view.zoomAnimation);
    if (reducedMotion()) { setZoom(view, from, to); return; }
    const [a, b] = zoomOf(view);
    const start = performance.now();
    const tick = (now) => {
      const k = Math.min(1, (now - start) / 280);
      const eased = 1 - (1 - k) ** 3;
      setZoom(view, a + (from - a) * eased, b + (to - b) * eased);
      if (k < 1) view.zoomAnimation = requestAnimationFrame(tick);
    };
    view.zoomAnimation = requestAnimationFrame(tick);
  }

  // Zoom by `factor` (under 1 is in) keeping `time` where it is on screen.
  function zoomAround(view, time, factor, animate = false) {
    const [a, b] = zoomOf(view);
    const span = Math.min(view.timelineDuration, Math.max(leastSpan(view), (b - a) * factor));
    const k = (time - a) / (b - a);
    (animate ? animateZoom : setZoom)(view, time - k * span, time - k * span + span);
  }

  // Stepping to a moment outside the zoomed part brings it into view.
  function followZoom(view, time) {
    const [a, b] = zoomOf(view);
    const span = b - a;
    if (span >= view.timelineDuration - 0.5 || (time > a + span * 0.1 && time < b - span * 0.1)) return;
    animateZoom(view, time - span * 0.3, time + span * 0.7);
  }

  // A double-click fits the stretch where the act clearly is around `time`,
  // or zooms in three times there.
  function zoomToStretch(view, act, time) {
    const j = view.timelineActs?.indexOf(act) ?? -1;
    const spacing = view.timelineAnswer?.spacing || view.tl?.spacing || 10;
    const points = j > 0 ? (view.timelineFrames || []).map(([at, scores]) => [at, scores[j] / 100]) : [];
    const run = [...hitRuns(points, view.timelineThreshold ?? 0.8, spacing, view.timelineDuration || Infinity), ...extraRuns(view, act)].find(([from, to]) => time >= from - spacing && time <= to + spacing);
    if (run) {
      const pad = Math.max(2 * spacing, (run[1] - run[0]) * 0.25);
      animateZoom(view, run[0] - pad, run[1] + pad);
    } else {
      zoomAround(view, time, 1 / 3, true);
    }
  }

  function placeZoomWindow(view) {
    const strip = view.timeline?.querySelector(".auto-seek-tl-chapters");
    const duration = view.timelineDuration;
    if (!strip || !(duration > 0)) return;
    const [a, b] = zoomOf(view);
    const zoomed = b - a < duration - 0.5;
    const percent = (time) => `${((100 * time) / duration).toFixed(3)}%`;
    strip.querySelectorAll(".auto-seek-tl-shade, .auto-seek-tl-window").forEach((element) => { element.hidden = !zoomed; });
    const window_ = strip.querySelector(".auto-seek-tl-window");
    if (!window_ || !zoomed) return;
    window_.style.left = percent(a);
    window_.style.width = percent(b - a);
    strip.querySelector(".is-before").style.width = percent(a);
    strip.querySelector(".is-after").style.width = percent(duration - b);
  }

  // Everything that follows the zoomed part: the lanes' scale, how they are
  // drawn, the window, the ruler, the frames and the lines.
  function applyZoom(view) {
    const panel = view.timeline;
    const duration = view.timelineDuration;
    if (!panel || !(duration > 0)) { movePlayhead(view); return; }
    const [a, b] = zoomOf(view);
    const zoomed = b - a < duration - 0.5;
    panel.style.setProperty("--as-zoom", (duration / (b - a)).toFixed(5));
    panel.style.setProperty("--as-shift", (a / duration).toFixed(6));
    panel.classList.toggle("is-zoomed", zoomed);
    const ruler = panel.querySelector(".auto-seek-tl-ruler");
    const width = ruler?.clientWidth || 0;
    const spacing = view.timelineAnswer?.spacing || view.tl?.spacing || 10;
    // Bars once frames are about 5 px apart (and always while scanning).
    panel.classList.toggle("is-overview", !view.tl && (spacing / (b - a)) * width < 5);
    const controls = panel.querySelector(".auto-seek-tl-zoom");
    controls.hidden = !panel.querySelector(".auto-seek-tl-row");
    controls.querySelector(".auto-seek-tl-zoom-label").textContent = zoomed ? `${formatTime(a)}–${formatTime(b)}` : "Whole scene";
    placeZoomWindow(view);
    paintRuler(view, a, b, width);
    paintFrames(view);
    movePlayhead(view);
    if (view.tl) placeLine(view, panel.querySelector(".auto-seek-tl-scanline"), view.tl.cursor);
    if (panel.querySelector(".auto-seek-tl-cross:not([hidden])")) panel.querySelector(".auto-seek-tl-cross").hidden = true;
  }

  function paintRuler(view, a, b, width) {
    const ruler = view.timeline.querySelector(".auto-seek-tl-ruler");
    if (!ruler) return;
    if (!width) { ruler.innerHTML = ""; return; }
    const [major, minor] = rulerSteps(b - a, width);
    let html = "";
    for (let t = Math.ceil(a / minor) * minor; t <= b; t += minor) {
      const left = (100 * (t - a)) / (b - a);
      const big = t % major === 0;
      html += `<i${big ? ' class="is-major"' : ""} style="left:${left.toFixed(2)}%"></i>`;
      if (big && (left / 100) * width < width - 34) html += `<span style="left:${left.toFixed(2)}%">${formatTime(t)}</span>`;
    }
    ruler.innerHTML = html;
  }

  // Close in, Stash's seek-bar thumbnails along the top, as many as fit
  // side by side; a tap plays from one.
  async function paintFrames(view) {
    const panel = view.timeline;
    const row = panel?.querySelector(".auto-seek-tl-frames");
    if (!row) return;
    const [a0, b0] = zoomOf(view);
    const sprite = b0 - a0 <= FRAMES_UNDER ? await sceneSprite(view.id) : null;
    const [a, b] = zoomOf(view); // it may have moved meanwhile
    const width = panel.querySelector(".auto-seek-tl-ruler")?.clientWidth || 0;
    const show = Boolean(sprite?.cues?.length) && b - a <= FRAMES_UNDER && width > 0;
    if (!show) { row.innerHTML = ""; row.hidden = row.previousElementSibling.hidden = true; return; }
    const height = 40; // auto-seek.css: .auto-seek-tl-frames
    const url = String(sprite.sprite).replace(/"/g, "%22");
    let html = "";
    let right = -Infinity;
    for (const cue of sprite.cues) {
      if (cue.end < a || cue.start > b) continue;
      const scale = height / cue.h;
      const x = ((cue.start - a) / (b - a)) * width;
      if (x < right + 2) continue;
      right = x + cue.w * scale;
      html += `<button type="button" class="auto-seek-tl-frame" data-time="${cue.start}" title="Play from ${formatTime(cue.start)}" ` +
        `style="left:${x.toFixed(1)}px;width:${(cue.w * scale).toFixed(1)}px">` +
        `<b style="width:${cue.w}px;height:${cue.h}px;background-image:url(&quot;${url}&quot;);background-position:-${cue.x}px -${cue.y}px;transform:scale(${scale.toFixed(4)})"></b>` +
        `<span>${formatTime(cue.start)}</span></button>`;
    }
    row.innerHTML = html;
    row.hidden = row.previousElementSibling.hidden = !html;
  }

  function attachZoom(view, panel) {
    const rows = panel.querySelector(".auto-seek-tl-rows");
    const hint = panel.querySelector(".auto-seek-tl-hint");
    const zoomable = (target) => target.closest?.(".auto-seek-tl-lane, .auto-seek-tl-ruler, .auto-seek-tl-frames");
    const centre = () => {
      const [a, b] = zoomOf(view);
      const time = timeOf(view);
      return time >= a && time <= b ? time : (a + b) / 2;
    };
    panel.querySelector(".auto-seek-tl-zoom").addEventListener("click", (event) => {
      const action = event.target.closest("[data-zoom]")?.dataset.zoom;
      if (action === "in") zoomAround(view, centre(), 0.5, true);
      else if (action === "out") zoomAround(view, centre(), 2, true);
      else if (action === "fit") animateZoom(view, 0, view.timelineDuration);
    });
    let hintTimer;
    rows.addEventListener("wheel", (event) => {
      const lane = zoomable(event.target);
      if (!lane || !view.timelineDuration) return;
      const ruler = panel.querySelector(".auto-seek-tl-ruler");
      const time = laneTime(view, ruler || lane, event.clientX);
      if (event.ctrlKey || event.metaKey) { // a trackpad pinch arrives as Ctrl + scroll
        event.preventDefault();
        zoomAround(view, time, Math.exp(Math.max(-50, Math.min(50, event.deltaY)) * 0.01));
        return;
      }
      const sideways = event.shiftKey ? event.deltaY : event.deltaX;
      if (Math.abs(sideways) > Math.abs(event.shiftKey ? 0 : event.deltaY)) {
        if (!panel.classList.contains("is-zoomed")) return;
        event.preventDefault();
        const [a, b] = zoomOf(view);
        const shift = (sideways / (ruler?.clientWidth || 600)) * (b - a);
        setZoom(view, a + shift, b + shift);
        return;
      }
      hint.hidden = false; // a plain scroll still scrolls the page
      clearTimeout(hintTimer);
      hintTimer = setTimeout(() => { hint.hidden = true; }, 1200);
    }, { passive: false });
    rows.addEventListener("dblclick", (event) => {
      const lane = event.target.closest(".auto-seek-tl-lane");
      if (!lane || !view.timelineDuration) return;
      zoomToStretch(view, lane.dataset.act, laneTime(view, lane, event.clientX));
    });
    // Drags: a mouse pans the zoomed lanes (a finger keeps scrubbing the
    // preview); two fingers pinch; the window on the top-act strip moves.
    const pointers = new Map();
    let drag = null;
    rows.addEventListener("pointerdown", (event) => {
      const onWindow = event.target.closest(".auto-seek-tl-window");
      const onStrip = event.target.closest(".auto-seek-tl-chapters");
      if (!onWindow && !zoomable(event.target)) return;
      pointers.set(event.pointerId, event.clientX);
      if (pointers.size === 2 && event.pointerType === "touch" && !onStrip) {
        const [x1, x2] = [...pointers.values()];
        const ruler = panel.querySelector(".auto-seek-tl-ruler").getBoundingClientRect();
        const [a, b] = zoomOf(view);
        view.pinch = { distance: Math.abs(x1 - x2) || 1, middle: (x1 + x2) / 2, a, b, left: ruler.left, width: ruler.width };
        drag = null;
        return;
      }
      const strip = panel.querySelector(".auto-seek-tl-chapters");
      const [a, b] = zoomOf(view);
      if (onWindow) drag = { x: event.clientX, a, b, per: view.timelineDuration / strip.clientWidth, moved: false };
      else if (event.pointerType === "mouse" && panel.classList.contains("is-zoomed")) {
        drag = { x: event.clientX, a, b, per: -(b - a) / (panel.querySelector(".auto-seek-tl-ruler").clientWidth || 1), moved: false };
      }
    });
    rows.addEventListener("pointermove", (event) => {
      if (!pointers.has(event.pointerId)) return;
      pointers.set(event.pointerId, event.clientX);
      const pinch = view.pinch;
      if (pinch && pointers.size === 2) {
        const [x1, x2] = [...pointers.values()];
        const distance = Math.abs(x1 - x2) || 1;
        const middle = (x1 + x2) / 2;
        const span0 = pinch.b - pinch.a;
        const span = Math.min(view.timelineDuration, Math.max(leastSpan(view), (span0 * pinch.distance) / distance));
        // The moment under the fingers stays under them.
        const anchor = pinch.a + ((pinch.middle - pinch.left) / pinch.width) * span0;
        const from = anchor - ((middle - pinch.left) / pinch.width) * span;
        setZoom(view, from, from + span);
        return;
      }
      if (!drag) return;
      if (!drag.moved && Math.abs(event.clientX - drag.x) > 4) {
        drag.moved = true;
        // Only now: captured from the press, the click after a tap would land on the rows, not the lane.
        rows.setPointerCapture?.(event.pointerId);
      }
      if (!drag.moved) return;
      panel.classList.add("is-panning");
      const shift = (event.clientX - drag.x) * drag.per;
      setZoom(view, drag.a + shift, drag.b + shift);
    });
    const end = (event) => {
      pointers.delete(event.pointerId);
      if (pointers.size < 2) view.pinch = null;
      if (drag?.moved) view.zoomDragged = true; // the click that follows isn't a tap
      if (pointers.size === 0) { drag = null; panel.classList.remove("is-panning"); }
    };
    rows.addEventListener("pointerup", end);
    rows.addEventListener("pointercancel", end);
    // A click lands right after pointerup; one that never comes (a drag that
    // ended off the panel) mustn't eat the next tap.
    rows.addEventListener("pointerdown", () => { view.zoomDragged = false; }, true);
  }

  // ── the scan, played back smoothly ──
  // The page stays one server update behind: a red line glides towards the
  // newest position at the pace the updates arrive, and the bars pop up as
  // it passes them; an act's row (and its first mark) appears once the line
  // reaches it. When the scan is done the line runs out to the end and the
  // final timeline (with its narrowed-down first marks) takes over.
  const TL_FLOOR = 0.5;

  function rowElement(view, name) {
    const row = document.createElement("div");
    row.className = "auto-seek-tl-row is-unsure is-new";
    row.dataset.act = name;
    row.style.setProperty("--as-c", actColour(name));
    row.innerHTML = nameButton(actLabel(name), null, false, 0) +
      `<div class="auto-seek-tl-lane" data-act="${name}"><div class="auto-seek-tl-track"><svg viewBox="0 0 1000 10" preserveAspectRatio="none" aria-hidden="true"></svg></div></div>`;
    return row;
  }

  // An act's name, with where it first shows, or, for an act without a
  // clear start, where it looked most likely ("~" and in italics); a tap
  // steps through its stops (see actStops).
  function nameButton(label, time, sure, peak, stops = 0, note = "") {
    const when = time == null ? "" : `${sure ? "" : "~"}${formatTime(time)}`;
    const title = time == null ? "" : note + (sure
      ? `Tap to step through it: ${formatTime(time)}, where it first shows, then each later peak`
      : `No clear start (most likely at ${formatTime(time)}, ${Math.round(100 * peak)}%): tap to step through where it looked likely`);
    return `<button type="button" class="auto-seek-tl-name"${time == null ? "" : ` data-jump="${time}" title="${title}"`}>` +
      `<span class="auto-seek-tl-label">${label}</span><span class="auto-seek-tl-first">${when}</span>` +
      `${stops > 1 ? `<span class="auto-seek-tl-dots" aria-hidden="true">${"<i></i>".repeat(stops)}</span>` : ""}</button>`;
  }

  function setNameButton(row, label, time, sure, peak) {
    const holder = document.createElement("div");
    holder.innerHTML = nameButton(label, time, sure, peak);
    row.querySelector(".auto-seek-tl-name").replaceWith(holder.firstChild);
  }

  function addBar(svg, time, score, tl, pop) {
    const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    rect.setAttribute("x", ((1000 * time) / tl.duration).toFixed(1));
    rect.setAttribute("y", (10 * (1 - score)).toFixed(2));
    rect.setAttribute("width", Math.max(1, (1000 * tl.spacing) / tl.duration).toFixed(1));
    rect.setAttribute("height", (10 * score).toFixed(2));
    if (score >= tl.threshold) rect.classList.add("hit");
    if (pop) rect.classList.add("pop");
    svg.appendChild(rect);
  }

  // Put a row where it belongs: acts with a start in the order they start,
  // then the unsure ones.
  function placeRow(list, row) {
    const key = (element) => (element.dataset.first ? Number(element.dataset.first) : Infinity);
    const before = [...list.querySelectorAll(":scope > .auto-seek-tl-row")].find((other) => other !== row && key(other) > key(row));
    if (before === row.nextElementSibling && row.parentElement === list) return;
    list.insertBefore(row, before || null);
  }

  // Move a row that is already showing to its new place, the rows between
  // sliding over (the rows are "display: contents", so their cells move).
  function slideRow(list, row) {
    const cells = [...list.querySelectorAll(":scope > .auto-seek-tl-row > *")];
    const tops = new Map(cells.map((cell) => [cell, cell.getBoundingClientRect().top]));
    placeRow(list, row);
    if (reducedMotion()) return;
    for (const cell of cells) {
      const shift = tops.get(cell) - cell.getBoundingClientRect().top;
      if (!shift) continue;
      cell.style.transition = "none";
      cell.style.transform = `translateY(${shift}px)`;
      requestAnimationFrame(() => {
        cell.style.transition = "transform 0.35s cubic-bezier(0.25, 0.8, 0.3, 1)";
        cell.style.transform = "";
      });
    }
  }

  function revealUpTo(view, upto, live = false) {
    const tl = view.tl;
    const list = view.timeline?.querySelector(".auto-seek-tl-rows");
    if (!tl || !list) return;
    list.querySelector(".auto-seek-tl-empty")?.remove();
    const revealed = tl.revealed.length;
    for (const [time, scores] of tl.frames) {
      if (time <= tl.shown || time > upto) continue;
      tl.revealed.push([time, scores]);
      scores.forEach((percent, j) => {
        if (j === 0) return;
        const name = tl.acts[j];
        const score = percent / 100;
        let row = tl.rows.get(name);
        if (!row && score < TL_FLOOR && !(tl.firsts[name] <= upto)) return;
        if (!row) {
          row = rowElement(view, name);
          tl.rows.set(name, row);
          const svg = row.querySelector("svg");
          for (const [past, pastScores] of tl.revealed) {
            addBar(svg, past, pastScores[j] / 100, tl, past === time);
            if (pastScores[j] / 100 > (Number(row.dataset.peak) || 0)) {
              row.dataset.peak = String(pastScores[j] / 100);
              setNameButton(row, actLabel(name), past, false, pastScores[j] / 100);
            }
          }
          placeRow(list, row);
        } else {
          addBar(row.querySelector("svg"), time, score, tl, true);
        }
        if (!row.dataset.first && score > (Number(row.dataset.peak) || 0)) {
          row.dataset.peak = String(score);
          setNameButton(row, actLabel(name), time, false, score);
        }
      });
    }
    // Starts the line has reached: the row moves up among the sure ones,
    // its start mark rings, and the count of acts found goes up.
    const showsMore = view.timeline.classList.contains("shows-more");
    for (const [name, row] of tl.rows) {
      const first = tl.firsts[name];
      if (first == null || first > upto || row.dataset.first) continue;
      const wasShown = showsMore || !row.classList.contains("is-unsure");
      row.dataset.first = String(first);
      row.classList.remove("is-unsure");
      setNameButton(row, actLabel(name), first, true, 0);
      const mark = document.createElement("i");
      mark.className = "auto-seek-tl-mark pop ring";
      mark.style.left = `${((100 * first) / tl.duration).toFixed(2)}%`;
      row.querySelector(".auto-seek-tl-track").appendChild(mark);
      if (wasShown) slideRow(list, row);
      else { row.classList.add("is-new"); placeRow(list, row); } // it opens up in its place
      if (live) flyChip(view, row, name);
      tl.found = (tl.found || 0) + 1;
      const badge = view.timeline.querySelector(".auto-seek-tl-found");
      badge.hidden = false;
      badge.textContent = `${tl.found} found`;
      badge.classList.remove("bump");
      void badge.offsetWidth; // restart the animation
      badge.classList.add("bump");
    }
    if (tl.revealed.length !== revealed) paintChapters(view, tl.revealed);
    if (tl.rows.size !== tl.paintedRows) {
      tl.paintedRows = tl.rows.size;
      emit(view, "rows");
    }
    tl.shown = upto;
    const unsure = [...tl.rows.values()].filter((row) => !row.dataset.first).length;
    const more = view.timeline.querySelector(".auto-seek-tl-more");
    more.hidden = !unsure;
    more.textContent = view.timeline.classList.contains("shows-more") ? "Show fewer" : `Show ${unsure} more (no clear start)`;
  }

  function animateScan(view) {
    const tl = view.tl;
    if (!tl || tl.raf) return;
    let last = performance.now();
    const step = (now) => {
      tl.raf = null;
      if (current !== view || view.tl !== tl) return;
      const dt = now - last;
      last = now;
      tl.cursor = Math.min(tl.target, tl.cursor + tl.speed * dt);
      if (dt > 0 && tl.speed > 0) tl.live = true;
      revealUpTo(view, tl.cursor, tl.live);
      placeLine(view, view.timeline.querySelector(".auto-seek-tl-scanline"), tl.cursor);
      scanThumb(view, tl.cursor);
      scanBar(view, tl.cursor);
      view.timeline.querySelector(".auto-seek-tl-status").textContent =
        `· scanning… ${Math.min(99, Math.round((100 * tl.cursor) / tl.duration))}%`;
      if (tl.cursor >= tl.target && tl.final) { finishScan(view); return; }
      tl.raf = requestAnimationFrame(step);
    };
    tl.raf = requestAnimationFrame(step);
  }

  // The frame under the scan line, riding on it: right of the line at the
  // start, left of it at the end, so it never leaves the panel.
  function scanThumb(view, time) {
    const thumb = view.timeline?.querySelector(".auto-seek-tl-scanthumb");
    if (!thumb || !view.timelineDuration) return;
    const [from, to] = zoomOf(view);
    thumb.style.transform = `translateX(${(-100 * Math.min(1, Math.max(0, (time - from) / (to - from)))).toFixed(1)}%)`;
    spriteThumb(view, thumb, time, 40); // auto-seek.css: 40 px tall
  }

  // A new act's name drops from the frame on the scan line into its row,
  // the frame flashing in the act's colour.
  function flyChip(view, row, act) {
    const panel = view.timeline;
    if (!panel || reducedMotion() || panel.classList.contains("is-collapsed") || document.hidden) return;
    const thumb = panel.querySelector(".auto-seek-tl-scanthumb");
    const line = panel.querySelector(".auto-seek-tl-scanline");
    const source = thumb && !thumb.hidden && thumb.offsetParent ? thumb : line;
    if (!source || source.hidden || !source.offsetParent) return;
    const colour = actColour(act);
    if (source === thumb) {
      thumb.animate([{ boxShadow: `0 0 0 2px ${colour}, 0 0 14px ${colour}` }, { boxShadow: "0 0 0 1px #ff3b30, 0 2px 10px rgba(0, 0, 0, 0.6)" }], { duration: 700, easing: "ease-out" });
    }
    const from = source.getBoundingClientRect();
    const x = from.left + from.width / 2;
    const y = from.bottom - 10;
    const chip = document.createElement("span");
    chip.className = "auto-seek-tl-chip";
    chip.textContent = actLabel(act);
    chip.style.setProperty("--as-c", colour);
    chip.style.left = `${x}px`;
    chip.style.top = `${y}px`;
    document.body.appendChild(chip);
    row.classList.add("is-awaiting");
    const land = () => {
      row.classList.remove("is-awaiting");
      chip.animate([{ opacity: 1 }, { opacity: 0 }], { duration: 160, fill: "forwards" }).onfinish = () => chip.remove();
    };
    // Once the row has opened (or started sliding to its place), to where
    // its name ends up.
    setTimeout(() => {
      const label = row.querySelector(".auto-seek-tl-label");
      if (!label?.offsetParent || !chip.isConnected) { chip.remove(); row.classList.remove("is-awaiting"); return; }
      const to = label.getBoundingClientRect();
      const moving = new DOMMatrixReadOnly(getComputedStyle(label.closest(".auto-seek-tl-name")).transform).m42 || 0;
      const dx = to.left - x;
      const dy = to.top - moving - y;
      chip.animate([
        { transform: "translate(-50%, 0) scale(0.6)", opacity: 0 },
        { transform: "translate(-50%, -6px) scale(1)", opacity: 1, offset: 0.25 },
        { transform: `translate(${dx}px, ${dy}px) scale(0.92)`, opacity: 1 },
      ], { duration: 650, easing: "cubic-bezier(0.3, 0.7, 0.2, 1)", fill: "forwards" }).onfinish = land;
    }, 60);
  }

  // The scan done: the line runs off the end, each lane's solid blocks draw
  // in from the left one row after another, the header says what it found,
  // and the panel and the seek bar shine once. Without having watched it
  // (or with reduced motion), the finished timeline just shows.
  function finishScan(view) {
    const tl = view.tl;
    const answer = tl.final;
    const panel = view.timeline;
    view.tl = null;
    scanBar(view, null);
    const live = tl.live && answer.state === "done" && panel && !panel.classList.contains("is-collapsed") && !document.hidden && !reducedMotion();
    if (!live) { paintTimeline(view, answer); return; }
    const took = tl.startedAt == null ? null : (performance.now() - tl.startedAt) / 1000;
    const line = panel.querySelector(".auto-seek-tl-scanline");
    const lane = shownLane(panel);
    if (line && !line.hidden && lane) {
      const body = line.parentElement.getBoundingClientRect();
      const box = lane.getBoundingClientRect();
      line.classList.add("is-leaving");
      line.style.left = `${box.right - body.left + 40}px`;
    }
    setTimeout(() => {
      line?.classList.remove("is-leaving");
      if (current !== view || view.tl) return;
      paintTimeline(view, answer);
      const found = (view.timelineRows || []).filter((row) => row.first != null).length;
      if (!found) return;
      panel.querySelector(".auto-seek-tl-status").textContent =
        `· ${found} act${found === 1 ? "" : "s"}${took > 30 ? ` · scanned in ${formatTime(took)}` : ""}`;
      panel.classList.remove("is-finishing", "is-glowing");
      void panel.offsetWidth; // restart the animations
      panel.classList.add("is-finishing", "is-glowing");
      sheenBar(view);
      clearTimeout(view.finishTimer);
      view.finishTimer = setTimeout(() => panel.classList.remove("is-finishing", "is-glowing"), 1800);
    }, 380);
  }

  // A new answer from the server while it scans: aim the line at its
  // position, to arrive about when the next update is due.
  function followScan(view, answer) {
    const panel = ensureTimeline(view);
    if (!panel) return;
    const duration = answer.duration || view.duration || durationOf(view);
    if (!(duration > 0)) return;
    view.timelineDuration = duration;
    view.timelineActs = answer.acts;
    view.timelineThreshold = answer.threshold ?? 0.8;
    view.timelineFrames = (answer.frames || []).filter(([, scores]) => scores).sort((a, b) => a[0] - b[0]);
    view.timelineExtra = answer.extra || [];
    const spacing = answer.spacing || 10;
    const now = performance.now();
    const done = answer.state === "done" || answer.state === "failed";
    const position = done ? duration : Math.min(duration, (answer.position || 0) + spacing);
    let tl = view.tl;
    if (!tl) {
      // What was scanned before this page opened shows at once.
      panel.querySelector(".auto-seek-tl-rows").innerHTML = CHAPTERS_HTML;
      requestAnimationFrame(() => applyZoom(view));
      tl = view.tl = {
        acts: answer.acts, duration, spacing, threshold: answer.threshold ?? 0.8,
        rows: new Map(), revealed: [], shown: -1, cursor: position, target: position, speed: 0, at: now, final: null,
        startedAt: position <= 2 * spacing ? now : null, // for "scanned in", when this page saw it start
      };
      tl.frames = view.timelineFrames;
      tl.firsts = answer.firsts || {};
      revealUpTo(view, position);
      if (done) { tl.final = answer; finishScan(view); return; }
    } else {
      tl.frames = view.timelineFrames;
      tl.firsts = { ...(answer.firsts || {}) };
      if (position > tl.target || done) {
        // Paced on the last few gaps between updates, with some slack, so
        // the line rarely catches up and stops before the next one arrives.
        tl.gaps = [...(tl.gaps || []), Math.min(15000, Math.max(500, now - tl.at))].slice(-3);
        const expected = 1.25 * (tl.gaps.reduce((sum, gap) => sum + gap, 0) / tl.gaps.length);
        tl.target = Math.max(tl.target, position);
        tl.speed = Math.max(0, tl.target - tl.cursor) / (done ? 700 : expected);
        tl.at = now;
      }
      if (done) tl.final = answer;
    }
    panel.classList.add("is-scanning");
    animateScan(view);
  }

  // The scanned frame nearest to `time` (only those the scan line has revealed).
  function nearestFrame(view, time) {
    const limit = view.tl?.cursor ?? Infinity;
    let near = null;
    for (const frame of view.timelineFrames || []) {
      if (frame[0] <= limit && (!near || Math.abs(frame[0] - time) < Math.abs(near[0] - time))) near = frame;
    }
    return near;
  }

  // A lane drawn twice: one bar per frame, a frame step wide, at its score
  // (shown zoomed in, and while scanning), and for the whole scene a faint
  // curve of the scores below the line with a solid block wherever the act
  // clearly is (see hitRuns), so a row reads at a glance, and a thin tick
  // for each sure frame no block covers (too brief for one, but there).
  function laneSvg(points, duration, threshold, spacing, extra = []) {
    const x = (time) => ((1000 * time) / duration).toFixed(1);
    const width = Math.max(0.2, (1000 * spacing) / duration);
    const bars = points.map(([time, score]) => {
      const cls = score >= threshold ? ' class="hit"' : "";
      return `<rect${cls} x="${x(time)}" y="${(10 * (1 - score)).toFixed(2)}" width="${width.toFixed(2)}" height="${(10 * score).toFixed(2)}"/>`;
    });
    const curve = points.length
      ? `<path d="M${x(points[0][0])} 10${points.map(([time, score]) => `L${x(time + spacing / 2)} ${(10 - 9.4 * Math.min(score, threshold)).toFixed(2)}`).join("")}L${x(points[points.length - 1][0] + spacing)} 10Z"/>`
      : "";
    const runs = [...hitRuns(points, threshold, spacing, duration), ...extra];
    const blocks = runs
      .map(([from, to]) => `<rect class="block" x="${x(from)}" y="1" width="${Math.max(1.5, (1000 * (to - from)) / duration).toFixed(1)}" height="8"/>`);
    const ticks = points.filter(([time, score]) => score >= threshold && !runs.some(([from, to]) => time >= from && time < to))
      .map(([time]) => `<rect class="tick" x="${x(time)}" y="2" width="${Math.max(1, width).toFixed(2)}" height="6"/>`);
    return `<svg viewBox="0 0 1000 10" preserveAspectRatio="none" aria-hidden="true">` +
      `<g class="auto-seek-tl-bars">${bars.join("")}</g><g class="auto-seek-tl-overview">${curve}${ticks.join("")}${blocks.join("")}</g></svg>`;
  }

  // Which finish each cum shot block most likely is: the one scoring most
  // over its frames, as its marker's second tag.
  function finishKinds(view, points, duration, threshold, spacing) {
    const finish = view.timelineAnswer?.finish;
    if (!finish?.frames?.length) return [];
    const runs = [...hitRuns(points, threshold, spacing, duration), ...extraRuns(view, "cumshot")];
    return runs.map(([from, to]) => {
      const inside = finish.frames.filter(([time]) => time >= from && time < to);
      const sums = finish.acts.map((_, j) => (inside.length ? inside : finish.frames).reduce((sum, [, s]) => sum + s[j], 0));
      return { from, to, kind: finish.acts[sums.indexOf(Math.max(...sums))] };
    });
  }

  // The likeliest finish at a time on the cum shot lane (its block, or the
  // nearest one).
  function finishAt(view, time) {
    const kinds = view.finishKinds || [];
    const gap = ({ from, to }) => (time < from ? from - time : time > to ? time - to : 0);
    return kinds.reduce((best, k) => (!best || gap(k) < gap(best) ? k : best), null)?.kind || null;
  }

  // "Seen here" strips under the acts: one row per worn item (or POV) the
  // model saw, lit where it saw it. Only lit parts mean something: the model
  // misses many frames where it is there, so dark is never "not there".
  const SEEN_COLOUR = "#a78bfa";

  function seenHtml(answer, duration) {
    const seen = answer.seen;
    if (!seen || seen.state !== "done" || !(duration > 0)) return "";
    const x = (time) => ((1000 * Math.min(time, duration)) / duration).toFixed(1);
    const rows = seen.tags.map((tag, j) => ({ tag, runs: seenRuns(answer, j) })).filter((row) => row.runs.length);
    if (!rows.length) return "";
    return '<p class="auto-seek-tl-seen-head">Seen here <span>· lit where the model saw it; elsewhere it may still be there</span></p>' +
      rows.map(({ tag, runs }) => {
        const label = escapeHtml(tag);
        const stops = runs.map(([from]) => from);
        return `<div class="auto-seek-tl-row is-seen" data-seen="${label}" data-seen-stops="${stops.join(",")}" style="--as-c:${SEEN_COLOUR}">` +
          `<button type="button" class="auto-seek-tl-name" title="Tap to step through where it's seen">` +
          `<span class="auto-seek-tl-label">${label}</span><span class="auto-seek-tl-first">${formatTime(stops[0])}</span></button>` +
          `<div class="auto-seek-tl-lane is-seen" data-seen="${label}"><div class="auto-seek-tl-track"><svg viewBox="0 0 1000 10" preserveAspectRatio="none" aria-hidden="true">` +
          runs.map(([from, to]) => `<rect class="seen" x="${x(from)}" y="1" width="${Math.max(1.5, (1000 * (Math.min(to, duration) - from)) / duration).toFixed(1)}" height="8"/>`).join("") +
          "</svg></div></div></div>";
      }).join("");
  }

  function paintTimeline(view, answer) {
    const panel = ensureTimeline(view);
    if (!panel) return;
    view.timelineAnswer = answer;
    view.timelineActs = answer.acts;
    view.timelineThreshold = answer.threshold ?? 0.8;
    view.timelineFrames = (answer.frames || []).filter(([, scores]) => scores).sort((a, b) => a[0] - b[0]);
    view.timelineExtra = answer.extra || [];
    // The scene's length from the player when the server has none yet, so
    // the lanes keep one scale from the first frame on.
    view.timelineDuration = answer.duration || view.duration || durationOf(view);
    const rows = timelineRows(answer, TL_FLOOR, answer.threshold ?? 0.8, answer.spacing || 10, view.timelineDuration || Infinity);
    view.timelineRows = rows;
    const found = rows.filter((row) => row.first != null);
    const unsure = rows.length - found.length;
    const scanning = answer.state === "scanning" || answer.state === "queued";
    panel.querySelector(".auto-seek-tl-status").textContent = {
      queued: "· waiting to scan the whole scene…",
      scanning: `· scanning… ${Math.min(99, Math.round((100 * (answer.scanned || 0)) / (answer.planned || 1)))}%`,
      failed: `· the scan failed: ${answer.error || "unknown error"}`,
      idle: "· partly scanned",
      done: found.length ? `· ${found.length} found` : "· none found",
    }[answer.state] || "";
    panel.classList.toggle("is-scanning", scanning);
    panel.querySelector(".auto-seek-tl-found").hidden = true;
    panel.querySelectorAll(".auto-seek-tl-addmk").forEach((button) => { button.hidden = answer.state !== "done" || !rows.length; });
    const more = panel.querySelector(".auto-seek-tl-more");
    more.hidden = !unsure;
    more.textContent = panel.classList.contains("shows-more") ? "Show fewer" : `Show ${unsure} more (no clear start)`;
    const duration = view.timelineDuration;
    const list = panel.querySelector(".auto-seek-tl-rows");
    if (!rows.length || !(duration > 0)) {
      list.innerHTML = answer.state === "done" ? '<p class="auto-seek-tl-empty">The model didn\'t see any act clearly in this scene.</p>' : "";
    } else {
      const cumshot = rows.find((row) => row.name === "cumshot");
      view.finishKinds = cumshot ? finishKinds(view, cumshot.points, duration, answer.threshold ?? 0.8, answer.spacing || 10) : [];
      // When every finish looks like the same kind, the lane says which.
      const kinds = [...new Set(view.finishKinds.map((k) => k.kind))];
      list.innerHTML = CHAPTERS_HTML + rows.map((row, k) => {
        const sure = row.first != null;
        const label = row.name === "cumshot" && kinds.length === 1 ? actLabel(kinds[0]) : row.label;
        const mark = sure ? `<i class="auto-seek-tl-mark" style="left:${((100 * row.first) / duration).toFixed(2)}%"></i>` : "";
        const stops = sure ? actStops(row.points, row.first, TL_FLOOR, answer.threshold ?? 0.8, answer.spacing || 10, duration) : [];
        return `<div class="auto-seek-tl-row${sure ? "" : " is-unsure"}" data-act="${row.name}"${sure ? ` data-first="${row.first}"` : ""}` +
          `${stops.length > 1 ? ` data-stops="${stops.join(",")}"` : ""} style="--as-c:${actColour(row.name)};--as-i:${k}">` +
          nameButton(label, sure ? row.first : row.peakAt, sure, row.peak, stops.length,
            row.name === "cumshot" && kinds.length ? `Cum shot, most likely ${view.finishKinds.map((k) => actLabel(k.kind).toLowerCase()).join(", then ")}. ` : "") +
          `<div class="auto-seek-tl-lane" data-act="${row.name}"><div class="auto-seek-tl-track">${laneSvg(row.points, duration, answer.threshold ?? 0.8, answer.spacing || 10, extraRuns(view, row.name))}${mark}</div></div></div>`;
      }).join("") + seenHtml(answer, duration);
    }
    view.seenState = answer.seen?.state || null;
    paintChapters(view, view.timelineFrames);
    placeLine(view, panel.querySelector(".auto-seek-tl-scanline"), null);
    emit(view, "rows");
    applyZoom(view);
  }

  function watchTimeline(view) {
    if (view.timelineWatching) return;
    view.timelineWatching = true;
    (async () => {
      while (current === view) {
        let answer;
        try {
          answer = await operation({ op: "timeline", scene_id: view.id, queue: !view.manual || asked.has(view.id) });
        } catch (error) {
          await sleep(5 * TIMELINE_POLL_MS);
          continue;
        }
        if (current !== view) break;
        if (answer.state === "off") { view.timeline?.remove(); break; }
        if (answer.state === "idle") {
          if (answer.frames?.length) paintTimeline(view, answer);
          showAsk(view, "timeline");
          break;
        }
        // Done, but Auto Seek is about to add markers: wait for them
        // without painting the timeline again.
        const shown = answer.state === "done" && view.timelineAnswer?.state === "done" && !view.tl &&
          (answer.seen?.state || null) === (view.seenState || null);
        if (!shown) {
          if (answer.state === "scanning" || view.tl) followScan(view, answer);
          else paintTimeline(view, answer);
        }
        if (answer.marking) { view.sawMarking = true; showMarking(view, true); }
        if (answer.state === "failed" || (answer.state === "done" && !answer.marking && answer.seen?.state !== "pending")) {
          if (view.sawMarking) { view.sawMarking = false; celebrateMarks(view, answer.marks); }
          break;
        }
        await sleep(TIMELINE_POLL_MS);
      }
      view.timelineWatching = false;
    })();
  }

  // ── Runs page (/plugins/auto-seek) ──────────────────────────────────────

  // Every run (a Scenes page filter or selection marked in one go): its
  // progress, and Pause / Resume / Cancel / Undo. Runs start on the Scenes
  // page, where Stash's own filter picks the scenes.
  const RUNS_PATH = "/plugins/auto-seek";

  function runState(run) {
    if (run.paused) return { key: "paused", label: "Paused" };
    if (!run.finished) return { key: "running", label: "Running" };
    if (run.cancelled) return { key: "cancelled", label: "Cancelled" };
    return { key: "done", label: "Done" };
  }

  function runWhen(iso) {
    const at = new Date(iso);
    if (Number.isNaN(at.getTime())) return "";
    const today = new Date();
    const day = at.toDateString() === today.toDateString() ? "today" :
      at.toDateString() === new Date(today.getTime() - 864e5).toDateString() ? "yesterday" : at.toLocaleDateString();
    return `${day} ${at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
  }

  function RunCard({ run, onAction }) {
    const { React } = window.PluginApi;
    const h = React.createElement;
    const [asking, setAsking] = React.useState(null);
    const [busy, setBusy] = React.useState(false);
    const state = runState(run);
    const finished = run.done + run.failed + run.cancelled;
    const pct = Math.round((run.done + run.failed) / Math.max(1, run.total) * 100);
    const act = async (action) => {
      setBusy(true);
      try { await onAction(run.run_id, action); } finally { setBusy(false); setAsking(null); }
    };
    const button = (label, action, danger, confirm) => h("button", {
      type: "button", disabled: busy, className: `btn btn-sm ${danger ? "auto-seek-runs-danger" : "btn-secondary"}`,
      onClick: () => (confirm && asking !== action ? setAsking(action) : act(action)),
    }, asking === action ? confirm : label);
    const pills = [
      `${run.done + run.failed} of ${plural(run.total, "scene")}`,
      run.added.markers ? plural(run.added.markers, "marker") : null,
      run.added.tags ? plural(run.added.tags, "scene tag") : null,
      run.failed ? `${run.failed} failed` : null,
      run.cancelled ? `${run.cancelled} not done` : null,
      run.marked ? `${run.checked} of ${run.marked} checked` : null,
    ].filter(Boolean);
    return h("article", { className: `auto-seek-runs-card is-${state.key}` },
      h("span", { className: "auto-seek-runs-icon", "aria-hidden": "true" },
        state.key === "running" ? h("svg", { viewBox: "0 0 40 40" },
          h("circle", { cx: 20, cy: 20, r: 16, className: "track" }),
          h("circle", { cx: 20, cy: 20, r: 16, className: "fill", strokeDasharray: `${(pct / 100) * 100.5} 100.5`, transform: "rotate(-90 20 20)" })) :
          state.key === "done" ? "✓" : state.key === "paused" ? "❚❚" : "–"),
      h("div", { className: "auto-seek-runs-main" },
        h("div", { className: "auto-seek-runs-title" }, h("b", null, run.name), h("span", null, `${state.label} · ${runWhen(run.created_at)}`)),
        h("div", { className: "auto-seek-runs-pills" }, pills.map((text) => h("span", { key: text }, text)))),
      h("div", { className: "auto-seek-runs-actions" },
        state.key === "running" && button("Pause", "pause"),
        state.key === "paused" && button("Resume", "resume"),
        (state.key === "running" || state.key === "paused") && button("Cancel", "cancel", true, "Cancel the rest?"),
        run.marked ? h("a", { className: "btn btn-sm btn-primary", href: `${RUNS_PATH}/check?run=${run.run_id}` }, "Check markers") : null,
        (run.added.markers || run.added.tags) ? button("Undo run", "undo", true,
          `Remove ${[run.added.markers && plural(run.added.markers, "marker"), run.added.tags && plural(run.added.tags, "tag")].filter(Boolean).join(" and ")}?`) : null));
  }

  // Stash renders plugin routes outside its route switch, so this one (a
  // prefix of the Check page's) would show under it too: exact path only.
  function RunsPage(props) {
    const path = (props?.location?.pathname || window.location.pathname).replace(/\/+$/, "");
    return path === RUNS_PATH ? window.PluginApi.React.createElement(RunsList) : null;
  }

  function RunsList() {
    const { React, libraries } = window.PluginApi;
    const h = React.createElement;
    const Link = libraries.ReactRouterDOM?.Link;
    const [runs, setRuns] = React.useState(null);
    const [error, setError] = React.useState(null);
    const load = React.useCallback(async () => {
      try { setRuns((await operation({ op: "runs", limit: 30 })).runs); setError(null); } catch (e) { setError(e.message); }
    }, []);
    React.useEffect(() => { load(); }, [load]);
    const live = (runs || []).some((run) => !run.finished);
    React.useEffect(() => {
      if (!live) return undefined;
      const timer = setInterval(load, 5000);
      return () => clearInterval(timer);
    }, [live, load]);
    const onAction = async (run_id, action) => { await operation({ op: "run_action", run_id, action }); await load(); };
    const toScenes = Link ? h(Link, { to: "/scenes", className: "btn btn-primary" }, "Open Scenes") : h("a", { href: "/scenes", className: "btn btn-primary" }, "Open Scenes");
    return h("div", { className: "auto-seek-runs" },
      h("header", { className: "auto-seek-runs-head" },
        h("span", { className: "auto-seek-runs-logo", "aria-hidden": "true" }, "◎"),
        h("div", null, h("h1", null, "Auto Seek"), h("p", null, "Runs mark many scenes in the background. Settings are under Settings › Plugins."))),
      h("section", { className: "auto-seek-runs-start" },
        h("div", null, h("h2", null, "Start a run"),
          h("p", null, "Filter scenes in Stash (or load a saved filter), then open the ⋯ menu and pick ", h("b", null, "Auto Seek: add markers to this filter"), ". Select scenes first to mark only those.")),
        toScenes),
      h("section", { className: "auto-seek-runs-list" },
        h("h2", null, "Runs"),
        error && h("p", { className: "auto-seek-runs-empty" }, `Couldn't load runs: ${error}`),
        runs && !runs.length && h("p", { className: "auto-seek-runs-empty" }, "No runs yet."),
        (runs || []).map((run) => h(RunCard, { key: run.run_id, run, onAction }))));
  }

  window.PluginApi?.register?.route?.(RUNS_PATH, RunsPage);

  // ── Check page (/plugins/auto-seek/check?run=N) ─────────────────────────

  // A run's scenes one at a time: every marker with play, its act, its
  // start (±5 s, or where the player is) and remove. An Auto Seek marker
  // changed here becomes the viewer's own; one removed doesn't come back.
  const CHECK_PATH = `${RUNS_PATH}/check`;
  const FIND_TITLES = "query AutoSeekTitles($ids: [Int!]) { findScenes(scene_ids: $ids, filter: { per_page: -1 }) { scenes { id title files { basename duration } } } }";

  function CheckPage() {
    const { React, libraries } = window.PluginApi;
    const h = React.createElement;
    const Link = libraries.ReactRouterDOM?.Link;
    const runId = Number(new URLSearchParams(window.location.search).get("run"));
    const [scenes, setScenes] = React.useState(null);
    const [titles, setTitles] = React.useState({});
    const [at, setAt] = React.useState(0);
    const [view, setView] = React.useState(null);
    const [busy, setBusy] = React.useState(false);
    const [asking, setAsking] = React.useState(null);
    const [error, setError] = React.useState(null);
    const video = React.useRef(null);
    React.useEffect(() => {
      (async () => {
        try {
          const list = (await operation({ op: "run_scenes", run_id: runId })).scenes;
          setScenes(list);
          const first = list.findIndex((scene) => !scene.checked);
          setAt(first < 0 ? 0 : first);
          const found = await graphql(FIND_TITLES, { ids: list.map((scene) => Number(scene.scene_id)) });
          setTitles(Object.fromEntries((found?.findScenes?.scenes || []).map((scene) => [scene.id, scene])));
        } catch (e) { setError(e.message); }
      })();
    }, [runId]);
    const current = scenes?.[at];
    React.useEffect(() => {
      if (!current) return;
      setView(null); setAsking(null);
      operation({ op: "check_markers", scene_id: current.scene_id }).then(setView, (e) => setError(e.message));
    }, [current?.scene_id]);
    const edit = async (change) => {
      setBusy(true);
      try { setView(await operation({ op: "edit_marker", scene_id: current.scene_id, ...change })); setError(null); }
      catch (e) { setError(e.message); }
      finally { setBusy(false); setAsking(null); }
    };
    const play = (time) => { const v = video.current; if (v) { v.currentTime = time; v.play?.().catch(() => {}); } };
    const next = async () => {
      if (!current) return;
      await operation({ op: "check_scene", scene_id: current.scene_id, checked: true });
      const list = scenes.map((scene, i) => (i === at ? { ...scene, checked: true } : scene));
      setScenes(list);
      const after = list.findIndex((scene, i) => i > at && !scene.checked);
      if (after >= 0) setAt(after);
    };
    React.useEffect(() => {
      const key = (event) => {
        if (event.key !== "j" || event.ctrlKey || event.metaKey || event.altKey) return;
        if (event.target.closest?.("input, select, textarea, [contenteditable]")) return;
        event.preventDefault();
        next();
      };
      document.addEventListener("keydown", key);
      return () => document.removeEventListener("keydown", key);
    });
    const name = (scene) => titles[scene.scene_id]?.title || titles[scene.scene_id]?.files?.[0]?.basename || `Scene ${scene.scene_id}`;
    const duration = titles[current?.scene_id]?.files?.[0]?.duration || Math.max(1, ...(view?.markers || []).map((m) => m.to || m.from + 30));
    const back = Link ? h(Link, { to: RUNS_PATH, className: "auto-seek-check-back" }, "← Runs") : h("a", { href: RUNS_PATH, className: "auto-seek-check-back" }, "← Runs");
    if (!runId) return h("div", { className: "auto-seek-runs" }, back, h("p", null, "Open this page from a run."));
    const checkedCount = (scenes || []).filter((scene) => scene.checked).length;
    return h("div", { className: "auto-seek-runs auto-seek-check" },
      h("header", { className: "auto-seek-check-head" }, back,
        h("div", null, h("h1", null, "Check markers"),
          h("p", null, scenes ? `${plural(scenes.length, "scene")} · ${checkedCount} checked · changes go to Stash right away` : "Loading…"))),
      error && h("p", { className: "auto-seek-runs-empty" }, error),
      scenes && !scenes.length && h("p", { className: "auto-seek-runs-empty" }, "This run didn't add markers to any scene."),
      current && h("div", { className: "auto-seek-check-body" },
        h("nav", { className: "auto-seek-check-list", "aria-label": "Scenes in this run" },
          scenes.map((scene, i) => h("button", { type: "button", key: scene.scene_id, onClick: () => setAt(i), "aria-current": i === at ? "true" : undefined,
            className: `auto-seek-check-item${i === at ? " is-on" : ""}${scene.checked ? " is-checked" : ""}` },
            h("span", { className: "auto-seek-check-dot", "aria-hidden": "true" }, scene.checked ? "✓" : ""),
            h("span", { className: "auto-seek-check-name" }, name(scene)),
            h("span", { className: "auto-seek-check-n" }, String(scene.markers))))),
        h("section", { className: "auto-seek-check-main" },
          h("div", { className: "auto-seek-check-player" },
            h("video", { ref: video, src: `/scene/${current.scene_id}/stream`, controls: true, preload: "metadata", key: current.scene_id })),
          h("div", { className: "auto-seek-check-strip", "aria-hidden": "true" },
            (view?.markers || []).map((m) => h("span", { key: m.id, title: m.tag,
              style: { left: `${(m.from / duration) * 100}%`, width: `${Math.max(0.6, (((m.to ?? m.from + 20) - m.from) / duration) * 100)}%`,
                background: m.act ? actColour(m.act) : "#8899a6" } }))),
          h("div", { className: "auto-seek-check-rows" },
            !view ? h("p", { className: "auto-seek-runs-empty" }, "Loading markers…") :
            !view.markers.length ? h("p", { className: "auto-seek-runs-empty" }, "No markers left on this scene.") :
            view.markers.map((m) => h("div", { key: m.id, className: "auto-seek-check-row" },
              h("button", { type: "button", className: "auto-seek-check-play", "aria-label": `Play from ${formatTime(m.from)}`, onClick: () => play(m.from) },
                h("svg", { viewBox: "0 0 24 24", width: 12, height: 12, "aria-hidden": "true" }, h("path", { d: "M7 4l13 8-13 8z", fill: "currentColor" }))),
              h("span", { className: "auto-seek-check-swatch", style: { background: m.act ? actColour(m.act) : "#8899a6" } }),
              h("select", { "aria-label": "Act", value: m.act || "", disabled: busy, onChange: (e) => e.target.value && edit({ marker_id: m.id, act: e.target.value }) },
                !m.act && h("option", { value: "" }, m.tag),
                view.acts.map(([act, label]) => h("option", { key: act, value: act }, label))),
              h("div", { className: "auto-seek-check-time", role: "group", "aria-label": "Start" },
                h("button", { type: "button", disabled: busy, onClick: () => edit({ marker_id: m.id, from: m.from - 5 }) }, "−5 s"),
                h("span", null, formatTime(m.from)),
                h("button", { type: "button", disabled: busy, onClick: () => edit({ marker_id: m.id, from: m.from + 5 }) }, "+5 s"),
                h("button", { type: "button", disabled: busy, onClick: () => edit({ marker_id: m.id, from: video.current?.currentTime ?? m.from }) }, "At playhead")),
              h("span", { className: `auto-seek-check-who${m.auto ? " is-auto" : ""}` }, m.auto ? "Auto Seek" : "yours"),
              h("button", { type: "button", disabled: busy, className: "auto-seek-check-remove",
                "aria-label": asking === m.id ? `Confirm removing ${m.tag}` : `Remove ${m.tag}`,
                onClick: () => (asking === m.id ? edit({ marker_id: m.id, remove: true }) : setAsking(m.id)) }, asking === m.id ? "Remove?" : "✕")))),
          h("div", { className: "auto-seek-check-foot" },
            h("span", null, "Changed markers become yours: Auto Seek won't touch them again. Removed ones won't come back."),
            h("button", { type: "button", className: "btn btn-primary", onClick: next }, current.checked ? "Checked · next" : "Looks good · next scene", h("kbd", null, "J"))))));
  }

  window.PluginApi?.register?.route?.(CHECK_PATH, CheckPage);


  // ── settings page ──────────────────────────────────────────────────────

  // Auto Seek's group under Settings → Plugins: the start and the model get
  // a dropdown and a searchable grid of acts in place of the plain text and
  // on/off fields; the other settings stay Stash's own.
  const OWN_SETTINGS = new Set(["startStage", "accurateModel", "largeModel"]);
  const MODEL_OPTIONS = [
    { value: "fast", label: "Fast (ViT-B/32)", note: "The default and the quickest: about 0.02 s of model time a frame on two CPU threads." },
    { value: "accurate", label: "Accurate (PE-Core ViT-B/16)", note: "Tells acts apart more reliably, finds starts more accurately (most of all where sex positions begin) and draws a steadier act timeline (each frame read with the frames 10 s either side); about four times as long per frame, a 150 MB download in place of the fast model." },
    { value: "large", label: "Large (PE-Core ViT-L/14, experimental)", note: "Tells acts apart more reliably than the accurate model, but takes about four times as long per frame and is a 400 MB download." },
  ];

  function StartSettings({ pluginID }) {
    const { React, libraries } = window.PluginApi;
    const h = React.createElement;
    const Select = libraries.ReactSelect.default;
    const { plugins, savePluginSettings } = window.PluginApi.hooks.useSettings();
    const values = plugins?.[pluginID] || {};
    const [query, setQuery] = React.useState("");
    const start = readStart(values.startStage);
    const preset = PRESETS.find((candidate) => candidate.key === start.preset);

    function save(change) {
      savePluginSettings(pluginID, { ...values, ...change });
      known.clear(); // starts this tab remembered may be for the old choice
    }
    const saveActs = (acts) => save({ startStage: writeStart(acts) });
    function toggle(name) {
      const on = start.acts.includes(name);
      if (on && start.acts.length === 1) return; // something has to count
      saveActs(on ? start.acts.filter((act) => act !== name) : [...start.acts, name]);
    }

    const optionLabel = (option, { context }) => context === "value"
      ? option.label
      : h("div", { className: "auto-seek-option" },
        h("div", null, option.label, option.experimental ? h("span", { className: "auto-seek-badge" }, "Experimental") : null),
        option.note ? h("div", { className: "auto-seek-option-note" }, option.note) : null);
    const selectProps = {
      classNamePrefix: "react-select",
      className: "auto-seek-select",
      menuPortalTarget: document.body,
      formatOptionLabel: optionLabel,
      components: { IndicatorSeparator: () => null },
    };
    const startOptions = PRESETS.map((candidate) => ({ value: candidate.key, ...candidate }));
    const ownPick = { value: "", label: `Your own pick · ${start.acts.length} ${start.acts.length === 1 ? "act" : "acts"}`, note: "Tap acts below to change it.", experimental: true };
    if (!preset) startOptions.push(ownPick);

    const groups = ACT_GROUPS.map((group) => ({ ...group, shown: group.acts.filter((act) => actMatches(act, group.name, query)) }))
      .filter((group) => group.shown.length);
    const shown = groups.flatMap((group) => group.shown);
    const note = preset
      ? (preset.experimental ? "Experimental: foreplay and tease are the hardest to tell apart from an intro." : null)
      : "Experimental: the start is the first frame that shows one of your acts. Short or rare acts (69, titjob, fingering, tease) are found less reliably.";

    return h("div", { className: "auto-seek-settings" },
      h("div", { className: "setting auto-seek-start" },
        h("div", null,
          h("h3", null, "Start at"),
          h("div", { className: "sub-heading" },
            "Auto Seek skips to the first moment that shows one of the highlighted acts. Pick a stage, or tap acts to make your own pick. Changing it works out start points again; starts you marked stay.")),
        h("div", null, h(Select, {
          ...selectProps,
          inputId: "auto-seek-start-select",
          options: startOptions,
          value: preset ? startOptions.find((option) => option.value === preset.key) : ownPick,
          onChange: (option) => option?.value && save({ startStage: option.value }),
        }))),
      h("div", { className: "auto-seek-acts" },
        h("div", { className: "auto-seek-acts-bar" },
          h("input", {
            type: "search",
            className: "form-control auto-seek-search",
            placeholder: "Search acts: doggy, cum, kissing…",
            "aria-label": "Search acts",
            value: query,
            onChange: (event) => setQuery(event.target.value),
            onKeyDown: (event) => {
              if (event.key === "Enter" && shown.length === 1) { event.preventDefault(); toggle(shown[0][0]); }
              if (event.key === "Escape") setQuery("");
            },
          }),
          h("span", { className: "auto-seek-count" }, `${start.acts.length} of ${ALL_ACTS.length} acts count`)),
        note ? h("div", { className: "auto-seek-note" }, note) : null,
        groups.length ? null : h("div", { className: "auto-seek-empty" }, `No act matches “${query}”.`),
        ...groups.map((group) => {
          const names = group.acts.map(([name]) => name);
          const all = names.every((name) => start.acts.includes(name));
          return h("div", { className: "auto-seek-group", key: group.name },
            h("button", {
              type: "button",
              className: "auto-seek-group-name",
              title: all ? `Don't count ${group.name.toLowerCase()}` : `Count all ${group.name.toLowerCase()}`,
              onClick: () => {
                const rest = start.acts.filter((name) => !names.includes(name));
                if (!all) saveActs([...rest, ...names]);
                else if (rest.length) saveActs(rest);
              },
            }, group.name),
            h("div", { className: "auto-seek-chips" }, ...group.shown.map(([name, label]) => {
              const on = start.acts.includes(name);
              return h("button", {
                type: "button",
                key: name,
                className: `auto-seek-chip${on ? " is-on" : ""}`,
                "aria-pressed": on,
                title: on && start.acts.length === 1 ? "At least one act has to count" : undefined,
                onClick: () => toggle(name),
              }, label);
            })));
        })),
      h("div", { className: "setting auto-seek-model" },
        h("div", null,
          h("h3", null, "Model"),
          h("div", { className: "sub-heading" }, "Only the chosen model is downloaded (120 MB for the fast one, up to 0.5 GB for the large one). Changing it works out start points again.")),
        h("div", null, h(Select, {
          ...selectProps,
          inputId: "auto-seek-model-select",
          isSearchable: false,
          options: MODEL_OPTIONS,
          value: MODEL_OPTIONS.find((option) => option.value === (values.largeModel === true ? "large" : values.accurateModel === true ? "accurate" : "fast")),
          onChange: (option) => option && save({ accurateModel: option.value === "accurate", largeModel: option.value === "large" }),
        }))));
  }

  // Stash's PluginSettings (v0.27+): Auto Seek's own panel, then Stash's
  // fields for the remaining settings. Other plugins' settings, extra
  // arguments and other patches pass through untouched.
  window.PluginApi?.patch?.instead?.("PluginSettings", function (...args) {
    const next = args.pop();
    const [props, ...rest] = args;
    if (props?.pluginID !== PLUGIN_ID || !window.PluginApi.hooks?.useSettings || !window.PluginApi.libraries?.ReactSelect) {
      return next.apply(this, args);
    }
    const { React } = window.PluginApi;
    const native = next.apply(this, [{ ...props, settings: (props.settings || []).filter((setting) => !OWN_SETTINGS.has(setting.name)) }, ...rest]);
    return React.createElement(React.Fragment, null, React.createElement(StartSettings, { pluginID: props.pluginID }), native);
  });

  window.PluginApi?.Event?.addEventListener("stash:location", (event) => onLocation(event.detail.data.location.pathname));
  onLocation(location.pathname);
  setTimeout(() => ensureServerFiles().catch((error) => console.warn("Auto Seek:", error.message)), 3000);
})();
