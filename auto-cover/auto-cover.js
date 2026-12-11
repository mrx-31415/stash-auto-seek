(function () {
  "use strict";

  if (window.__autoCoverLoaded) return;
  window.__autoCoverLoaded = true;

  // The server picks the frames (auto_cover.py); this script adds "Suggest
  // covers" to the scene page's toolbar and shows the five best frames, live
  // while the scene is scanned, one of which the viewer can make the cover
  // (the old one is kept for Restore).
  const PLUGIN_ID = "auto-cover";
  const PICK_TIMEOUT_MS = 15 * 60 * 1000;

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
      `mutation AutoCoverOperation($args: Map!) { runPluginOperation(plugin_id: "${PLUGIN_ID}", args: $args) }`,
      { args },
    ).then((data) => data.runPluginOperation);
  }

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function formatTime(seconds) {
    const s = Math.max(0, Math.round(seconds));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const ss = String(s % 60).padStart(2, "0");
    return h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
  }

  function sceneIdFrom(pathname) {
    const match = /^\/scenes\/(\d+)\/?$/.exec(pathname);
    return match ? match[1] : null;
  }

  const ICON =
    '<svg class="auto-cover-icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2" fill="none" stroke="currentColor" stroke-width="2"/>' +
    '<path d="M7 16l3.5-4 2.5 3 2-2 2 3z" fill="currentColor"/><circle cx="16.5" cy="9" r="1.5" fill="currentColor"/></svg>';

  // ── panel ──────────────────────────────────────────────────────────────
  //
  // While the server scans the scene, the panel shows a progress bar, five
  // numbered rows holding the running top five, and below them a strip of the
  // frames scored so far (with their scores, which shift a little as the
  // scene's statistics fill in). Frames slide up from the strip into the rows
  // and back down when pushed out. When the scan ends, each row's preview is
  // wiped over by the cover as it would look.

  const SLOTS = 5;
  const POLL_MS = 800;
  const reducedMotion = () => window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

  function closePanel() {
    const panel = document.querySelector(".auto-cover-panel");
    if (panel?.autoCoverChanged) flashCover();
    panel?.autoCoverView?.ro?.disconnect();
    panel?.remove();
    document.removeEventListener("keydown", onKey);
  }

  function onKey(event) {
    if (event.key === "Escape") closePanel();
  }

  const ENHANCE_KEY = "auto-cover-enhance";

  function openPanel(id) {
    closePanel();
    const panel = document.createElement("div");
    panel.className = "auto-cover-panel";
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-label", "Suggested covers");
    panel.innerHTML =
      '<div class="auto-cover-box"><div class="auto-cover-head"><h5>Suggested covers</h5>' +
      '<button type="button" class="btn btn-secondary auto-cover-close" aria-label="Close">×</button></div>' +
      '<div class="auto-cover-progress" hidden><div class="auto-cover-bar"><span></span></div>' +
      '<div class="auto-cover-progress-text" aria-live="polite"></div></div>' +
      '<p class="auto-cover-status" aria-live="polite"></p><div class="auto-cover-grid"></div>' +
      '<div class="auto-cover-strip" hidden></div>' +
      '<div class="auto-cover-foot"><label class="auto-cover-enhance" title="Runs a clean-up model on the frame before the grade: it mostly removes compression blocking. Takes about half a minute.">' +
      '<input type="checkbox"> Enhance (slower)</label>' +
      '<button type="button" class="btn btn-secondary auto-cover-restore" hidden>Restore previous cover</button>' +
      '<button type="button" class="btn btn-secondary auto-cover-again" hidden>Pick again</button>' +
      `<a class="btn btn-link auto-cover-review-link" href="${REVIEW_PATH}">Review all covers</a></div></div>`;
    panel.addEventListener("click", (event) => { if (event.target === panel) closePanel(); });
    panel.querySelector(".auto-cover-close").addEventListener("click", closePanel);
    document.addEventListener("keydown", onKey);
    document.body.appendChild(panel);
    const view = {
      id,
      panel,
      status: panel.querySelector(".auto-cover-status"),
      grid: panel.querySelector(".auto-cover-grid"),
      strip: panel.querySelector(".auto-cover-strip"),
      progress: panel.querySelector(".auto-cover-progress"),
      bar: panel.querySelector(".auto-cover-bar span"),
      progressText: panel.querySelector(".auto-cover-progress-text"),
      restore: panel.querySelector(".auto-cover-restore"),
      again: panel.querySelector(".auto-cover-again"),
      enhance: panel.querySelector(".auto-cover-enhance input"),
    };
    panel.autoCoverView = view;
    view.enhance.checked = localStorage.getItem(ENHANCE_KEY) === "1";
    view.enhance.addEventListener("change", () => localStorage.setItem(ENHANCE_KEY, view.enhance.checked ? "1" : "0"));
    view.again.addEventListener("click", () => load(view, true));
    view.restore.addEventListener("click", () => restore(view));
    watchStrip(view);
    load(view, false);
    refreshHistory(view);
  }

  const say = (view, text) => { view.status.textContent = text; };

  async function refreshHistory(view) {
    try {
      const h = await operation({ op: "history", scene_id: view.id });
      view.restore.hidden = !(h.changed && h.restorable);
    } catch (error) { view.restore.hidden = true; }
  }

  // ── the ranked stack ──
  //
  // Five numbered rows hold the running top five. Cards float above the rows
  // (absolutely positioned) and move with CSS transitions, which retarget
  // smoothly when the ranking changes mid-move: a frame that makes the top
  // five lifts out of its tile in the strip below and slides up into its row;
  // one that is pushed out slides back down into its tile.

  const tkey = (t) => Number(t).toFixed(2);

  function scoreLevel(score) {
    return Math.max(0, Math.min(1, (score + 1.5) / 4)); // about -1.5 .. 2.5
  }

  function scoreColour(score) {
    return `hsl(${Math.round(scoreLevel(score) * 130)}, 70%, 42%)`;
  }

  function makeCard(view, t) {
    const card = document.createElement("button");
    card.type = "button";
    card.className = "auto-cover-card";
    card.dataset.t = String(t);
    card.innerHTML =
      '<span class="auto-cover-thumb"><span class="auto-cover-spinner"></span>' +
      '<span class="auto-cover-overlay" aria-hidden="true"></span></span>' +
      '<span class="auto-cover-meta"><span class="auto-cover-time"></span>' +
      '<span class="auto-cover-scoreline"><span class="auto-cover-meter"><span></span></span>' +
      '<span class="auto-cover-score"></span></span></span>';
    card.addEventListener("click", () => choose(view, card));
    return card;
  }

  // Show ``src`` in a card's thumbnail. Previews cross-fade; the graded cover
  // is wiped in over the preview behind a glowing edge.
  function setThumb(card, src, kind) {
    const thumb = card.querySelector(".auto-cover-thumb");
    if (thumb.dataset.kind === "cover" || thumb.dataset.src === src) return;
    const img = document.createElement("img");
    img.alt = "";
    img.className = `is-${kind}`;
    const wipe = kind === "cover" && !!thumb.querySelector("img") && !reducedMotion();
    img.addEventListener("load", () => {
      img.classList.add("is-in");
      if (wipe) {
        img.classList.add("is-wiping");
        const edge = document.createElement("span");
        edge.className = "auto-cover-wipe";
        thumb.appendChild(edge);
        thumb.classList.add("is-revealed");
        setTimeout(() => { edge.remove(); thumb.classList.remove("is-revealed"); }, 1300);
      }
      setTimeout(() => thumb.querySelectorAll("img, .auto-cover-spinner").forEach((old) => { if (old !== img) old.remove(); }), wipe ? 1150 : 650);
    }, { once: true });
    img.src = src;
    thumb.dataset.src = src;
    thumb.dataset.kind = kind;
    thumb.insertBefore(img, thumb.querySelector(".auto-cover-overlay"));
  }

  function makeSlots(view) {
    view.grid.innerHTML = "";
    for (let i = 0; i < SLOTS; i++) {
      const slot = document.createElement("div");
      slot.className = "auto-cover-slot";
      slot.innerHTML =
        `<span class="auto-cover-rank">${i + 1}</span>` +
        '<span class="auto-cover-slot-body"><span class="auto-cover-thumb"></span><span class="auto-cover-meta"></span></span>';
      view.grid.appendChild(slot);
    }
    view.holds = [];
    view.ro?.disconnect();
    view.ro = new ResizeObserver(() => placeCards(view, false));
    view.ro.observe(view.grid);
  }

  const liveCards = (view) => [...view.grid.querySelectorAll(".auto-cover-card:not(.is-leaving)")];
  const thumbWidth = (card) => card.querySelector(".auto-cover-thumb").offsetWidth || 1;

  function slotPlace(view, i) {
    const body = view.grid.querySelectorAll(".auto-cover-slot-body")[i];
    return { x: body.offsetLeft, y: body.offsetTop, w: body.offsetWidth };
  }

  // The transform that lays a card's thumbnail over a strip tile's picture,
  // and whether that tile is in view; one scrolled out of view gives a place
  // just past the strip's edge, where it went. Null without a tile.
  function tilePlace(view, key, width) {
    const img = view.tiles.get(key)?.querySelector("img");
    if (!img || view.strip.hidden || view.strip.classList.contains("is-done")) return null;
    const s = view.strip.getBoundingClientRect();
    const r = img.getBoundingClientRect();
    const visible = r.right > s.left + 24 && r.left < s.right;
    const x = visible ? r.left : Math.min(Math.max(r.left, s.left - r.width / 2), s.right);
    const g = view.grid.getBoundingClientRect();
    return { visible, transform: `translate(${x - g.left}px, ${r.top - g.top}px) scale(${r.width / width})` };
  }

  function placeCards(view, animate) {
    const cards = liveCards(view);
    cards.forEach((card) => {
      const { x, y, w } = slotPlace(view, card.slot);
      if (!animate) card.style.transition = "none";
      card.style.width = `${w}px`;
      card.style.transform = `translate(${x}px, ${y}px)`;
      if (!animate) {
        void card.offsetWidth;
        card.style.transition = "";
      }
    });
    view.grid.querySelectorAll(".auto-cover-slot").forEach((slot, i) =>
      slot.classList.toggle("is-filled", cards.some((c) => c.slot === i)));
  }

  function fillMeta(card, entry) {
    card.querySelector(".auto-cover-time").textContent = formatTime(entry.t);
    const chip = card.querySelector(".auto-cover-score");
    const line = card.querySelector(".auto-cover-scoreline");
    line.hidden = entry.score === undefined;
    if (entry.score === undefined) return;
    chip.textContent = entry.score.toFixed(1);
    chip.style.background = scoreColour(entry.score);
    const meter = card.querySelector(".auto-cover-meter span");
    meter.style.width = `${Math.round(8 + 92 * scoreLevel(entry.score))}%`;
    meter.style.background = scoreColour(entry.score);
  }

  // Put the cards for ``entries`` ([{t, score}], best first) in the rows.
  function renderSlots(view, entries, { stagger = false } = {}) {
    const motion = !reducedMotion();
    const keep = new Set(entries.map((e) => String(e.t)));
    liveCards(view).forEach((card) => {
      if (keep.has(card.dataset.t)) return;
      const key = tkey(card.dataset.t);
      card.classList.add("is-leaving", "is-flying");
      const back = motion && tilePlace(view, key, thumbWidth(card));
      card.style.transform = back ? back.transform : `${card.style.transform} translateY(24px) scale(.92)`;
      card.style.opacity = "0";
      const settle = () => {
        if (!liveCards(view).some((c) => tkey(c.dataset.t) === key)) view.tiles.get(key)?.classList.remove("is-lifted");
      };
      setTimeout(settle, motion ? 560 : 0); // the tile reappears as the card lands in it
      setTimeout(() => card.remove(), motion ? 800 : 0);
    });
    entries.forEach((entry, rank) => {
      const key = tkey(entry.t);
      let card = view.grid.querySelector(`.auto-cover-card:not(.is-leaving)[data-t="${entry.t}"]`);
      const fresh = !card;
      if (fresh) {
        card = makeCard(view, entry.t);
        view.grid.appendChild(card);
      }
      card.pick = entry;
      card.slot = rank;
      fillMeta(card, entry);
      const preview = view.previews.get(key);
      if (preview) setThumb(card, preview, "preview");
      if (fresh) {
        const { x, y, w } = slotPlace(view, rank);
        card.style.width = `${w}px`;
        card.style.transition = "none";
        card.classList.add("is-flying");
        const from = motion && tilePlace(view, key, thumbWidth(card));
        card.style.transform = from ? from.transform : `translate(${x}px, ${y + 24}px) scale(.96)`;
        card.style.opacity = from?.visible ? "1" : "0";
        void card.offsetWidth;
        card.style.transition = "";
        if (stagger && motion) card.style.transitionDelay = `${rank * 90}ms`;
        card.style.opacity = "";
        requestAnimationFrame(() => card.classList.remove("is-flying"));
        setTimeout(() => { card.style.transitionDelay = ""; }, 850 + rank * 90);
        view.tiles.get(key)?.classList.add("is-lifted");
      }
      if (view.holds[rank] !== String(entry.t)) {
        view.holds[rank] = String(entry.t);
        const number = view.grid.querySelectorAll(".auto-cover-rank")[rank];
        if (motion) number.animate([{ transform: "scale(1.45)", color: "#fff" }, { transform: "none" }], { duration: 550, delay: 350, easing: "cubic-bezier(0.2, 1.4, 0.4, 1)", fill: "backwards" });
      }
    });
    for (let i = entries.length; i < SLOTS; i++) view.holds[i] = undefined;
    placeCards(view, motion);
  }

  // The cover uses a sharper frame of the same moment, a moment from the pick.
  function markSharper(card, used) {
    card.querySelector(".auto-cover-time").textContent = formatTime(used);
    if (!card.querySelector(".auto-cover-sharper")) {
      const tag = document.createElement("span");
      tag.className = "auto-cover-sharper";
      tag.textContent = "sharper";
      tag.title = "A sharper frame from the same moment";
      card.querySelector(".auto-cover-time").after(tag);
    }
    card.setAttribute("aria-label", `Use the frame at ${formatTime(used)} as the cover`);
  }

  // ── live view ──
  //
  // Frames reach the strip one at a time (a reply can bring a dozen), so the
  // strip runs like a conveyor; it keeps scrolling to the newest frame unless
  // the viewer scrolls it back, and picks up again once they return to the end.

  function addTile(view, frame, animate = true) {
    const key = tkey(frame.t);
    if (view.tiles.has(key)) return;
    const tile = document.createElement("span");
    tile.className = "auto-cover-tile";
    tile.innerHTML = `<img alt="" src="${view.previews.get(key)}"><span class="auto-cover-tile-score"></span><span class="auto-cover-tile-time">${formatTime(frame.t)}</span>`;
    tile.title = `Frame at ${formatTime(frame.t)}`;
    view.strip.appendChild(tile);
    view.tiles.set(key, tile);
    setBadge(view, key);
    if (animate && !reducedMotion()) tile.animate([{ transform: "translateX(40px) scale(.8)", opacity: 0 }, { transform: "none", opacity: 1 }], { duration: 380, easing: "cubic-bezier(0.2, 0.8, 0.2, 1)" });
  }

  function setBadge(view, key) {
    const score = view.scores.get(key);
    const badge = view.tiles.get(key)?.querySelector(".auto-cover-tile-score");
    if (!badge || score === undefined) return;
    badge.textContent = score.toFixed(1);
    badge.style.background = scoreColour(score);
  }

  function enqueue(view, frames) {
    for (const frame of frames) {
      const key = tkey(frame.t);
      if (view.tiles.has(key) || view.queued.has(key) || !view.previews.has(key)) continue;
      view.queued.add(key);
      view.queue.push(frame);
    }
    if (!view.dripping) drip(view, view.loadToken);
  }

  function drip(view, token) {
    const frame = view.loadToken === token && view.panel.isConnected && view.queue.shift();
    view.dripping = !!frame;
    if (!frame) return;
    addTile(view, frame);
    refreshTop(view);
    setTimeout(() => drip(view, token), Math.min(400, Math.max(60, POLL_MS / Math.max(1, view.queue.length))));
  }

  // The running top five, among the frames already in the strip.
  function refreshTop(view) {
    if (!view.scanning || !view.latest) return;
    const top = (view.latest.top || []).filter((t) => view.tiles.has(tkey(t)));
    renderSlots(view, top.map((t) => ({ t, score: view.scores.get(tkey(t)) })));
  }

  function followStrip(view, token) {
    const strip = view.strip;
    const step = () => {
      if (view.loadToken !== token || !view.panel.isConnected) return;
      const end = strip.scrollWidth - strip.clientWidth;
      const gap = end - strip.scrollLeft;
      if (view.follow && gap >= 1) strip.scrollLeft = Math.min(end, strip.scrollLeft + Math.max(1, gap * 0.09));
      requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }

  function watchStrip(view) {
    const strip = view.strip;
    const hold = () => { view.follow = false; };
    ["wheel", "pointerdown", "touchstart"].forEach((type) => strip.addEventListener(type, hold, { passive: true }));
    strip.addEventListener("scroll", () => {
      if (!view.follow && strip.scrollWidth - strip.clientWidth - strip.scrollLeft < 8) view.follow = true;
    }, { passive: true });
  }

  function showProgress(view, state) {
    view.progress.hidden = false;
    const fraction = state.total ? state.done / state.total : 0;
    view.bar.style.width = `${(fraction * 100).toFixed(1)}%`;
    let text = state.total ? `Scanned ${state.done} of ${state.total} frames` : "Starting…";
    if (state.done > 3 && state.done < state.total) {
      view.rateStart ??= { at: Date.now(), done: state.done };
      const doneSince = state.done - view.rateStart.done;
      if (doneSince > 2) {
        const left = ((Date.now() - view.rateStart.at) / doneSince) * (state.total - state.done) / 1000;
        text += ` · about ${left < 60 ? `${Math.max(5, Math.round(left / 5) * 5)} s` : `${Math.round(left / 60)} min`} left`;
      }
    }
    view.progressText.textContent = text;
  }

  async function poll(view, token) {
    while (view.token === token && view.panel.isConnected) {
      try {
        const state = await operation({ op: "progress", scene_id: view.id, since: view.received });
        if (view.token !== token) return;
        if (state.total) {
          const images = Object.entries(state.images || {});
          images.forEach(([key, src]) => view.previews.set(key, src));
          view.received += images.length;
          showProgress(view, state);
          view.strip.hidden = false;
          view.latest = state;
          (state.frames || []).forEach((f) => view.scores.set(tkey(f.t), f.score));
          view.tiles.forEach((_, key) => setBadge(view, key));
          enqueue(view, state.frames || []);
          refreshTop(view);
          say(view, "Looking for the best frames…");
          if (images.length) continue; // more previews waiting: ask again right away
        }
      } catch (error) { /* keep waiting */ }
      await sleep(POLL_MS);
    }
  }

  // Ask for the picks; while they are being worked out, show the live view.
  // A first use waits for the model download.
  async function load(view, force) {
    const token = Symbol("load");
    Object.assign(view, {
      token, loadToken: token, scanning: true, live: true, received: 0, rateStart: undefined,
      previews: new Map(), tiles: new Map(), scores: new Map(), queue: [], queued: new Set(), dripping: false, latest: null, follow: true,
    });
    makeSlots(view);
    view.strip.innerHTML = "";
    view.strip.hidden = true;
    view.strip.classList.remove("is-done");
    view.progress.hidden = true;
    view.progress.classList.remove("is-done");
    view.again.hidden = true;
    say(view, "Looking for the best frames…");
    followStrip(view, token);
    poll(view, token);
    const started = Date.now();
    try {
      for (;;) {
        const answer = await operation({ op: "suggest", scene_id: view.id, ...(force && { force: true }) });
        if (view.token !== token) return;
        if (answer.downloading) {
          const mb = (bytes) => Math.round((bytes || 0) / 1e6);
          view.progress.hidden = false;
          view.bar.style.width = `${answer.total ? (100 * answer.received) / answer.total : 0}%`;
          view.progressText.textContent = `Downloading the models to the server… ${mb(answer.received)} of ${mb(answer.total)} MB`;
          if (Date.now() - started > PICK_TIMEOUT_MS) throw new Error("The download is taking too long");
          await sleep(2000);
          continue;
        }
        view.token = Symbol("shown"); // stops the poller
        view.scanning = false;
        show(view, answer);
        return;
      }
    } catch (error) {
      if (view.token !== token) return;
      view.token = Symbol("failed");
      view.scanning = false;
      view.progress.hidden = true;
      say(view, `Couldn't pick frames: ${error.message}`);
      view.again.hidden = false;
    }
  }

  function show(view, { picks = [] }) {
    if (!view.panel.isConnected) return;
    const wasLive = view.tiles.size > 0 || view.queue.length > 0;
    view.live = wasLive;
    view.queue.splice(0).forEach((frame) => addTile(view, frame, false)); // the strip catches up at once
    if (wasLive) {
      view.bar.style.width = "100%";
      view.progressText.textContent = "Done";
      setTimeout(() => {
        view.progress.classList.add("is-done");
        view.strip.classList.add("is-done");
      }, 1000); // after the cards have slid into their final places
    } else view.progress.hidden = true;
    say(view, picks.length ? "Each frame is shown as the cover would look. Choose one; your current cover is kept, so you can restore it." : "No usable frames found.");
    view.again.hidden = false;
    renderSlots(view, picks.slice(0, SLOTS).map((p) => ({ t: p.t, score: p.score + p.face })), { stagger: !wasLive });
    liveCards(view).forEach((card, i) => {
      const t = card.pick.t;
      card.setAttribute("aria-label", `Use the frame at ${formatTime(t)} as the cover`);
      const thumb = card.querySelector(".auto-cover-thumb");
      thumb.classList.add("is-grading");
      operation({ op: "frame", scene_id: view.id, t, cover: true })
        .then((answer) => new Promise((resolve) => setTimeout(() => resolve(answer), wasLive ? 0 : 500 + i * 90))) // let a cached card land first
        .then(({ image, t_used: used }) => {
          setThumb(card, image, "cover");
          if (typeof used === "number" && Math.abs(used - t) > 0.05) markSharper(card, used);
        })
        .catch(() => { if (!thumb.querySelector("img")) thumb.querySelector(".auto-cover-spinner")?.replaceWith("—"); })
        .finally(() => thumb.classList.remove("is-grading"));
    });
  }

  // ── choosing ──

  async function choose(view, card) {
    if (view.busy || view.scanning || !card.pick) return; // live cards only preview the ranking
    view.busy = true;
    const t = card.pick.t;
    view.grid.querySelectorAll(".auto-cover-card").forEach((c) => {
      c.classList.toggle("is-dimmed", c !== card);
      c.classList.remove("is-chosen", "is-done");
    });
    card.classList.add("is-setting");
    const enhance = view.enhance.checked;
    say(view, enhance ? "Enhancing and setting the cover… (about half a minute)" : "Setting the cover…");
    try {
      const started = Date.now();
      for (;;) {
        const answer = await operation({ op: "set", scene_id: view.id, t, ...(enhance && { enhance: true }) });
        if (!answer?.downloading) break;
        const mb = (bytes) => Math.round((bytes || 0) / 1e6);
        say(view, `Downloading the enhance model to the server… ${mb(answer.received)} of ${mb(answer.total)} MB`);
        if (Date.now() - started > PICK_TIMEOUT_MS) throw new Error("The download is taking too long");
        await sleep(2000);
      }
      card.classList.remove("is-setting");
      card.classList.add("is-chosen", "is-done");
      view.panel.autoCoverChanged = true;
      say(view, `Cover set to the frame at ${formatTime(t)}${enhance ? ", enhanced" : ""}.`);
      refreshSceneCover(view.id);
      refreshHistory(view);
      setTimeout(() => card.classList.remove("is-done"), 1600);
    } catch (error) {
      card.classList.remove("is-setting");
      if (!reducedMotion()) card.animate([{ transform: "translateX(0)" }, { transform: "translateX(-6px)" }, { transform: "translateX(6px)" }, { transform: "translateX(0)" }], { duration: 300 });
      say(view, `Couldn't set the cover: ${error.message}`);
    } finally {
      view.grid.querySelectorAll(".is-dimmed").forEach((c) => c.classList.remove("is-dimmed"));
      view.busy = false;
    }
  }

  async function restore(view) {
    if (view.busy) return;
    view.busy = true;
    view.restore.disabled = true;
    say(view, "Restoring the previous cover…");
    try {
      await operation({ op: "restore", scene_id: view.id });
      say(view, "The previous cover is back.");
      view.grid.querySelectorAll(".is-chosen").forEach((c) => c.classList.remove("is-chosen"));
      view.panel.autoCoverChanged = true;
      refreshSceneCover(view.id);
      refreshHistory(view);
    } catch (error) {
      say(view, `Couldn't restore: ${error.message}`);
    } finally {
      view.restore.disabled = false;
      view.busy = false;
    }
  }

  // ── the page's own cover ──

  // Stash's pages get the cover URL (with a cache-busting stamp) from their
  // GraphQL data: refetch the active queries so the page re-renders with the
  // new one, forget cached scene lists, and bump any cover URL already in the
  // page (the player's poster) in case the stamp didn't change.
  async function refreshSceneCover(id) {
    try {
      const client = window.PluginApi?.utils?.StashService?.getClient?.();
      if (client) {
        client.cache.evict({ id: "ROOT_QUERY", fieldName: "findScenes" });
        client.cache.gc();
        await client.refetchQueries({ include: "active" });
      }
    } catch (error) { /* the URL bump below still works */ }
    const stamp = Date.now();
    const bump = (url) => {
      const u = new URL(url, location.href);
      u.searchParams.set("t", String(stamp));
      return u.toString();
    };
    const needle = `/scene/${id}/screenshot`;
    document.querySelectorAll(`img[src*="${needle}"]`).forEach((img) => { img.src = bump(img.src); });
    document.querySelectorAll(`video[poster*="${needle}"]`).forEach((v) => { v.poster = bump(v.poster); });
    document.querySelectorAll(`[style*="${needle}"]`).forEach((el) => {
      el.style.backgroundImage = el.style.backgroundImage.replace(/url\("?([^")]+)"?\)/, (_, url) => `url("${bump(url)}")`);
    });
  }

  function flashCover() {
    if (reducedMotion()) return;
    document.querySelectorAll(".vjs-poster, .scene-cover, .scene-card-preview-image").forEach((el) =>
      el.animate([{ filter: "brightness(1.6)" }, { filter: "none" }], { duration: 700, easing: "ease-out" }));
  }

  // ── preview ────────────────────────────────────────────────────────────
  //
  // "Improve preview" makes a new preview from the scene's best moments as a
  // draft beside the current one (a minute or three on the server). While it
  // works, a strip along the scene shows each frame's score as it comes in,
  // then the clips chosen (above) against Stash's evenly spaced ones (below)
  // and any cuts found. When it's done both previews play side by side, and
  // nothing changes until "Use the new preview". The work goes on if the
  // panel is closed; opening it again picks up the progress.

  const PREVIEW_ICON =
    '<svg class="auto-cover-icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2" fill="none" stroke="currentColor" stroke-width="2"/>' +
    '<path d="M10 9.2v5.6l4.6-2.8z" fill="currentColor"/><path d="M19.5 1.5l.7 1.6 1.6.7-1.6.7-.7 1.6-.7-1.6-1.6-.7 1.6-.7z" fill="currentColor"/></svg>';
  const STAGES = {
    starting: "Starting…",
    scoring: "Scoring frames across the scene",
    refining: "Looking closer around the best moments",
    choosing: "Choosing the clips",
    cuts: "Checking the clips for cuts",
    encoding: "Cutting the clips",
    animating: "Making the animated preview",
  };
  const drafting = new Map(); // scene id -> promise of the draft request

  function openPreviewPanel(id) {
    closePanel();
    const panel = document.createElement("div");
    panel.className = "auto-cover-panel";
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-label", "Preview");
    panel.innerHTML =
      '<div class="auto-cover-box auto-cover-preview-box"><div class="auto-cover-head"><h5>Preview</h5>' +
      '<button type="button" class="btn btn-secondary auto-cover-close" aria-label="Close">×</button></div>' +
      '<p class="auto-cover-status" aria-live="polite"></p>' +
      '<div class="auto-cover-progress" hidden><div class="auto-cover-bar"><span></span></div>' +
      '<div class="auto-cover-progress-text" aria-live="polite"></div></div>' +
      '<div class="auto-cover-timeline" hidden><canvas></canvas><div class="auto-cover-timeline-key">' +
      '<span class="is-new">Auto Cover\'s clips</span><span class="is-stash">Stash\'s clips</span><span class="is-cut">cuts</span></div></div>' +
      '<div class="auto-cover-previews"></div>' +
      '<div class="auto-cover-foot"><button type="button" class="btn btn-secondary auto-cover-preview-restore" hidden>Put Stash\'s preview back</button>' +
      '<button type="button" class="btn btn-secondary auto-cover-preview-discard" hidden>Keep the current one</button>' +
      '<button type="button" class="btn btn-primary auto-cover-preview-go" hidden>Make a new preview</button>' +
      '<button type="button" class="btn btn-primary auto-cover-preview-apply" hidden>Use the new preview</button></div></div>';
    panel.addEventListener("click", (event) => { if (event.target === panel) closePanel(); });
    panel.querySelector(".auto-cover-close").addEventListener("click", closePanel);
    document.addEventListener("keydown", onKey);
    document.body.appendChild(panel);
    const $ = (s) => panel.querySelector(s);
    const view = {
      id, panel, status: $(".auto-cover-status"), progress: $(".auto-cover-progress"), bar: $(".auto-cover-bar"),
      fill: $(".auto-cover-bar span"), progressText: $(".auto-cover-progress-text"), timeline: $(".auto-cover-timeline"),
      canvas: $(".auto-cover-timeline canvas"), previews: $(".auto-cover-previews"), restore: $(".auto-cover-preview-restore"),
      discard: $(".auto-cover-preview-discard"), go: $(".auto-cover-preview-go"), apply: $(".auto-cover-preview-apply"), plan: null,
    };
    view.go.addEventListener("click", () => startDraft(view));
    view.apply.addEventListener("click", () => applyDraft(view));
    view.discard.addEventListener("click", () => discardDraft(view));
    view.restore.addEventListener("click", () => restorePreview(view));
    view.ro = new ResizeObserver(() => drawTimeline(view));
    view.ro.observe(view.timeline);
    panel.autoCoverView = view;
    showPreviewState(view);
  }

  const previewOpen = (view) => view.panel.isConnected;
  const buttons = (view, shown) => ["go", "apply", "discard", "restore"].forEach((k) => { view[k].hidden = !shown.includes(k); });

  function videoBox(label, src) {
    const box = document.createElement("figure");
    box.className = "auto-cover-preview-item";
    box.innerHTML = `<figcaption>${label}</figcaption><video muted loop playsinline></video>`;
    const video = box.querySelector("video");
    video.src = src;
    return { box, video };
  }

  function showVideos(view, items) {
    view.previews.replaceChildren(...items.map((item) => item.box));
    view.previews.classList.toggle("is-pair", items.length > 1);
    const videos = items.map((item) => item.video);
    let ready = 0;
    videos.forEach((video) => video.addEventListener("canplay", () => {
      ready += 1;
      if (ready === videos.length) videos.forEach((v) => { v.currentTime = 0; v.play().catch(() => {}); });
    }, { once: true }));
    if (videos.length > 1) { // keep the pair in step: restart together each loop of the first
      let last = 0;
      videos[0].addEventListener("timeupdate", () => {
        if (videos[0].currentTime < last) videos.slice(1).forEach((v) => { v.currentTime = 0; });
        last = videos[0].currentTime;
      });
    }
  }

  const currentPreview = (view) => `/scene/${view.id}/preview?t=${Date.now()}`;

  function blobUrl(dataUrl) { // Stash's content policy plays blob: video, not data:
    const [head, body] = dataUrl.split(",", 2);
    const bytes = Uint8Array.from(atob(body), (c) => c.charCodeAt(0));
    return URL.createObjectURL(new Blob([bytes], { type: head.slice(5).split(";")[0] }));
  }

  function drawTimeline(view) {
    const plan = view.plan;
    if (!plan || view.timeline.hidden) return;
    const canvas = view.canvas, ratio = window.devicePixelRatio || 1;
    const width = canvas.clientWidth, height = 72;
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    const ctx = canvas.getContext("2d");
    ctx.scale(ratio, ratio);
    ctx.clearRect(0, 0, width, height);
    const x = (t) => (t / plan.duration) * width;
    const clipW = Math.max(3, x(plan.clip));
    ctx.fillStyle = "rgba(255,255,255,0.07)";
    ctx.fillRect(0, 14, width, 36);
    for (const [t, score] of plan.scores || []) { // each scored frame, taller and greener when better
      const h = 6 + scoreLevel(score) * 30;
      ctx.fillStyle = scoreColour(score);
      ctx.fillRect(x(t) - 1, 50 - h, 2, h);
    }
    ctx.fillStyle = "#e5534b";
    for (const t of plan.cuts || []) ctx.fillRect(x(t), 14, 1, 36);
    ctx.fillStyle = "#48aff0";
    for (const t of plan.starts || []) ctx.fillRect(x(t), 2, clipW, 9);
    ctx.fillStyle = "rgba(255,255,255,0.45)";
    for (const t of plan.stash || []) ctx.fillRect(x(t), 54, clipW, 9);
  }

  function showPlanProgress(view, state) {
    view.plan = state;
    view.timeline.hidden = false;
    view.progress.hidden = false;
    view.progress.classList.remove("is-done");
    const counted = state.total > 0;
    view.bar.classList.toggle("is-busy", !counted);
    view.fill.style.width = counted ? `${Math.round((100 * state.done) / state.total)}%` : "";
    const label = STAGES[state.stage] || "Working…";
    const count = counted ? ` · ${state.done} of ${state.total}` : state.stage === "cuts" ? ` · ${state.done} looked at` : "";
    const elapsed = state.started_at ? ` · ${formatTime(Date.now() / 1000 - state.started_at)}` : "";
    view.progressText.textContent = `${label}${count}${elapsed}`;
    drawTimeline(view);
  }

  async function watchDraft(view) {
    buttons(view, []);
    say(view, "Making a new preview from the scene's best moments. The current one stays until you choose.");
    showVideos(view, [videoBox("Now", currentPreview(view))]);
    const request = drafting.get(view.id);
    let finished = false;
    request?.then(() => { finished = true; }, () => { finished = true; });
    while (previewOpen(view)) {
      let state = null;
      try { state = await operation({ op: "preview_progress", scene_id: view.id }); } catch (error) { /* keep polling */ }
      if (!previewOpen(view)) return;
      if (state?.running) showPlanProgress(view, state);
      else if (finished || !request) break;
      await sleep(POLL_MS);
    }
    if (!previewOpen(view)) return;
    try {
      const result = request ? await request : null;
      if (result && result.did !== "drafted") {
        view.progress.hidden = true;
        showState(view, result);
        if (result.did === "left to Stash") say(view, "This scene is too short to choose moments; Stash's preview stays.");
        return;
      }
    } catch (error) {
      view.progress.hidden = true;
      say(view, `Couldn't make the preview: ${error.message}`);
      buttons(view, ["go"]);
      return;
    }
    view.progress.classList.add("is-done");
    showPreviewState(view);
  }

  function startDraft(view) {
    if (!drafting.has(view.id)) {
      const request = operation({ op: "preview_draft", scene_id: view.id }).finally(() => drafting.delete(view.id));
      drafting.set(view.id, request);
    }
    watchDraft(view);
  }

  async function showCompare(view, state) {
    say(view, "Loading the new preview…");
    try {
      const draft = await operation({ op: "preview_draft_video", scene_id: view.id });
      if (!previewOpen(view)) return;
      view.plan = draft;
      view.timeline.hidden = false;
      drawTimeline(view);
      if (view.draftUrl) URL.revokeObjectURL(view.draftUrl);
      view.draftUrl = blobUrl(draft.video);
      const items = state.exists ? [videoBox("Now", currentPreview(view)), videoBox("New", view.draftUrl)] : [videoBox("New", view.draftUrl)];
      showVideos(view, items);
      const took = state.draft_seconds ? ` (made in ${formatTime(state.draft_seconds)})` : "";
      say(view, state.exists
        ? `The new preview${took} beside the current one. Nothing changes until you choose.`
        : `The new preview${took}. This scene had none.`);
      view.apply.textContent = state.exists ? "Use the new preview" : "Use it";
      view.discard.textContent = state.exists ? "Keep the current one" : "Discard it";
      buttons(view, ["apply", "discard"]);
    } catch (error) {
      say(view, `Couldn't load the new preview: ${error.message}`);
      buttons(view, ["discard"]);
    }
  }

  function showState(view, state) {
    view.timeline.hidden = !view.plan;
    if (!state.available) {
      say(view, state.reason === "not ready" ? "This scene isn't ready yet; try again after its scan." : "This scene has no video file.");
      buttons(view, []);
      view.previews.replaceChildren();
      return;
    }
    if (state.running) { watchDraft(view); return; }
    if (state.draft) { showCompare(view, state); return; }
    say(view, state.ours
      ? "This preview is Auto Cover's, made from the scene's best moments."
      : state.exists
        ? "This is Stash's preview. Auto Cover can make a new one from the scene's best moments to compare with it (a minute or three)."
        : "This scene has no preview yet. Auto Cover can make one from its best moments (a minute or three).");
    view.go.textContent = state.exists ? "Make a new preview" : "Make a preview";
    buttons(view, [...(state.ours ? [] : ["go"]), ...(state.restorable ? ["restore"] : [])]);
    view.previews.replaceChildren();
    if (state.exists) showVideos(view, [videoBox(state.ours ? "Auto Cover's" : "Now", currentPreview(view))]);
  }

  async function showPreviewState(view) {
    say(view, "Checking…");
    try {
      const state = await operation({ op: "preview_state", scene_id: view.id });
      if (previewOpen(view)) showState(view, drafting.has(view.id) ? { ...state, running: true } : state);
    } catch (error) {
      say(view, `Couldn't check the preview: ${error.message}`);
    }
  }

  async function applyDraft(view) {
    buttons(view, []);
    try {
      const state = await operation({ op: "preview_apply", scene_id: view.id });
      view.plan = null;
      showState(view, state);
      say(view, "The new preview is in place. Stash's is kept, so you can put it back.");
    } catch (error) {
      say(view, `Couldn't use it: ${error.message}`);
      buttons(view, ["apply", "discard"]);
    }
  }

  async function discardDraft(view) {
    buttons(view, []);
    try {
      view.plan = null;
      showState(view, await operation({ op: "preview_discard", scene_id: view.id }));
    } catch (error) {
      say(view, `Couldn't discard it: ${error.message}`);
    }
  }

  async function restorePreview(view) {
    buttons(view, []);
    try {
      view.plan = null;
      showState(view, await operation({ op: "preview_restore", scene_id: view.id }));
      say(view, "Stash's preview is back. Auto Cover leaves it be unless you make a new one here.");
    } catch (error) {
      say(view, `Couldn't put it back: ${error.message}`);
    }
  }

  // ── toolbar button ─────────────────────────────────────────────────────

  let observer = null;
  function onLocation(pathname) {
    observer?.disconnect();
    observer = null;
    const id = sceneIdFrom(pathname);
    if (!id) {
      closePanel();
      return;
    }
    const tryAttach = () => {
      const groups = document.querySelectorAll(".scene-toolbar .scene-toolbar-group");
      const group = groups[groups.length - 1];
      if (!group) return false;
      const old = group.querySelector(".auto-cover-button");
      if (old?.dataset.scene === id) return true;
      old?.closest(".auto-cover-tools")?.remove();
      const slot = document.createElement("span");
      slot.className = "auto-cover-tools";
      slot.innerHTML =
        `<button type="button" class="btn btn-secondary minimal auto-cover-button" title="Suggest covers" aria-label="Suggest covers">${ICON}</button>` +
        `<button type="button" class="btn btn-secondary minimal auto-cover-preview-button" title="Improve preview" aria-label="Improve preview">${PREVIEW_ICON}</button>`;
      const button = slot.querySelector(".auto-cover-button");
      button.dataset.scene = id;
      button.addEventListener("click", () => openPanel(id));
      slot.querySelector(".auto-cover-preview-button").addEventListener("click", () => openPreviewPanel(id));
      group.insertBefore(slot, group.lastElementChild);
      if (new URLSearchParams(location.search).get("auto-cover") === "suggest") openPanel(id); // from the review page
      return true;
    };
    if (tryAttach()) return;
    observer = new MutationObserver(() => { if (tryAttach()) { observer.disconnect(); observer = null; } });
    observer.observe(document.body, { childList: true, subtree: true });
    setTimeout(() => { observer?.disconnect(); observer = null; }, 30000);
  }

  // ── review page ────────────────────────────────────────────────────────
  // /plugins/auto-cover: every scene whose cover Auto Cover set, newest
  // first, the old cover beside the new one, with Restore.

  const REVIEW_PATH = "/plugins/auto-cover";
  const HOW = { missing: "Had no cover", default: "Replaced Stash's cover", chosen: "Chosen on the scene page" };
  const KINDS = [["bulk", "Set automatically"], ["chosen", "Chosen by you"], ["all", "All"]];

  function registerReview() {
    const api = window.PluginApi;
    if (!api?.register?.route || !api.React) return;
    const React = api.React;
    const h = React.createElement;
    const { useState, useEffect } = React;
    const Link = api.libraries?.ReactRouterDOM?.Link;
    const link = (to, text, className) => (Link ? h(Link, { to, className }, text) : h("a", { href: to, className }, text));

    function OldCover({ item }) {
      const [src, setSrc] = useState(undefined);
      useEffect(() => {
        let live = true;
        setSrc(undefined);
        if (!item.restorable) { setSrc(null); return undefined; }
        operation({ op: "old_cover", scene_id: item.scene_id })
          .then((answer) => live && setSrc(answer.image || null))
          .catch(() => live && setSrc(null));
        return () => { live = false; };
      }, [item.scene_id]);
      if (src === undefined) return h("div", { className: "auto-cover-review-empty" }, "Loading…");
      if (!src) return h("div", { className: "auto-cover-review-empty" }, (item.origin || item.how) === "missing" ? "No cover before" : "No copy kept");
      return h("img", { src, alt: "Cover before", loading: "lazy" });
    }

    const VERDICTS = { kept: "Looks good", picked: "Picked another", restored: "Restored" };

    // The other suggestions, as plain frames (cheap); choosing one makes the
    // finished cover the same way the scene page does, and logs the choice.
    function Alternatives({ item, onPicked }) {
      const [picks, setPicks] = useState(undefined);
      const [images, setImages] = useState({});
      const [busy, setBusy] = useState(null);
      const [error, setError] = useState("");
      useEffect(() => {
        let live = true;
        operation({ op: "suggest", scene_id: item.scene_id, peek: true })
          .then(async (answer) => {
            if (!live) return;
            const found = answer.picks || [];
            setPicks(found);
            for (const pick of found) {
              const shot = await operation({ op: "frame", scene_id: item.scene_id, t: pick.t, width: 360 }).catch(() => null);
              if (!live) return;
              if (shot) setImages((now) => ({ ...now, [pick.t]: shot.image }));
            }
          })
          .catch((e) => live && setError(e.message));
        return () => { live = false; };
      }, [item.scene_id]);
      const choose = async (t) => {
        setBusy(t);
        setError("");
        try {
          await operation({ op: "set", scene_id: item.scene_id, t, review: true });
          onPicked(t);
        } catch (e) {
          setError(`Couldn't set it: ${e.message}`);
        }
        setBusy(null);
      };
      if (error) return h("p", { className: "auto-cover-review-note" }, error);
      if (picks === undefined) return h("p", { className: "auto-cover-review-note" }, "Loading suggestions…");
      if (!picks.length) return h("p", { className: "auto-cover-review-note" }, "No suggestions kept for this scene; ", link(`/scenes/${item.scene_id}?auto-cover=suggest`, "open it"), " to pick one.");
      return h("div", { className: "auto-cover-review-alts" }, picks.map((pick, i) => {
        const current = Math.abs(pick.t - item.t) < 1.5 || (i === 0 && item.verdict !== "picked" && item.how !== "chosen");
        return h("button", {
          key: pick.t, type: "button", disabled: busy !== null || current,
          className: `auto-cover-review-alt${current ? " is-current" : ""}`,
          title: current ? "The cover now" : `Use the frame at ${formatTime(pick.t)}`,
          onClick: () => choose(pick.t),
        },
          images[pick.t] ? h("img", { src: images[pick.t], alt: `Suggestion ${i + 1}` }) : h("div", { className: "auto-cover-review-empty" }, "…"),
          h("span", null, busy === pick.t ? "Setting…" : `#${i + 1} · ${formatTime(pick.t)}${current ? " · now" : ""}`));
      }));
    }

    function Card({ item: given, scene }) {
      const [item, setItem] = useState(given);
      const [state, setState] = useState("");
      const [version, setVersion] = useState(0);
      const [open, setOpen] = useState(false);
      const act = async (label, request, verdict) => {
        setState(label);
        try {
          await operation(request);
          setItem((now) => ({ ...now, verdict }));
          setState("");
          setVersion((v) => v + 1);
        } catch (error) {
          setState(`Couldn't: ${error.message}`);
        }
      };
      const picked = (t) => {
        setItem((now) => ({ ...now, t, verdict: "picked" }));
        setVersion((v) => v + 1);
        setOpen(false);
      };
      const title = scene?.title || scene?.files?.[0]?.basename || `Scene ${item.scene_id}`;
      const now = scene?.paths?.screenshot ? `${scene.paths.screenshot}${scene.paths.screenshot.includes("?") ? "&" : "?"}v=${version}` : null;
      const restored = item.verdict === "restored";
      const working = state.endsWith("…");
      return h("div", { className: `auto-cover-review-card${item.verdict ? " is-reviewed" : ""}${open ? " is-open" : ""}` },
        h("div", { className: "auto-cover-review-title" }, link(`/scenes/${item.scene_id}`, title),
          item.verdict ? h("span", { className: `auto-cover-review-verdict is-${item.verdict}` }, VERDICTS[item.verdict]) : null),
        h("div", { className: "auto-cover-review-pair" },
          h("figure", null, h(OldCover, { item: given }), h("figcaption", null, "Before")),
          h("figure", null, now ? h("img", { src: now, alt: "Cover now", loading: "lazy" }) : h("div", { className: "auto-cover-review-empty" }, "…"),
            h("figcaption", null, restored ? "Now (restored)" : `Auto Cover · ${formatTime(item.t)}`))),
        h("div", { className: "auto-cover-review-foot" },
          h("span", { className: "auto-cover-review-how" }, `${HOW[given.origin || given.how] || given.origin || given.how} · ${new Date(given.set_at).toLocaleDateString()}${given.changes > 1 ? ` · changed ${given.changes} times` : ""}`),
          state && !working ? h("span", { className: "auto-cover-review-state" }, state) : null,
          restored ? null : h("button", { type: "button", className: "btn btn-success btn-sm", disabled: working || item.verdict === "kept",
            onClick: () => act("Saving…", { op: "keep", scene_id: item.scene_id }, "kept") }, "Looks good"),
          restored ? null : h("button", { type: "button", className: `btn btn-sm ${open ? "btn-primary" : "btn-secondary"}`, disabled: working,
            onClick: () => setOpen(!open) }, "Alternatives"),
          given.restorable && !restored
            ? h("button", { type: "button", className: "btn btn-secondary btn-sm", disabled: working,
              onClick: () => act("Restoring…", { op: "restore", scene_id: item.scene_id, original: true }, "restored") }, "Restore")
            : null),
        open && !restored ? h(Alternatives, { item, onPicked: picked }) : null);
    }

    function ReviewPage() {
      const [kind, setKind] = useState("bulk");
      const [todo, setTodo] = useState(true);
      const [page, setPage] = useState(1);
      const [data, setData] = useState(null);
      const [scenes, setScenes] = useState({});
      const [error, setError] = useState("");
      const [tick, setTick] = useState(0);
      useEffect(() => {
        let live = true;
        setError("");
        operation({ op: "changes", kind, page, todo })
          .then(async (answer) => {
            if (!live) return;
            setData(answer);
            const ids = answer.items.map((i) => i.scene_id);
            if (!ids.length) return;
            const found = await graphql(
              "query AutoCoverReview($ids: [ID!]) { findScenes(ids: $ids) { scenes { id title files { basename } paths { screenshot } } } }",
              { ids },
            );
            if (live) setScenes(Object.fromEntries(found.findScenes.scenes.map((s) => [s.id, s])));
          })
          .catch((e) => live && setError(e.message));
        return () => { live = false; };
      }, [kind, page, todo, tick]);
      const pages = data ? Math.max(1, Math.ceil(data.total / data.per_page)) : 1;
      return h("div", { className: "auto-cover-review" },
        h("h2", null, "Auto Cover: review covers"),
        h("p", { className: "auto-cover-review-intro" }, "Each scene whose cover Auto Cover set, newest first: the cover it had before, and the one now. Looks good keeps it; Alternatives shows the other suggestions to pick from; Restore puts the old cover back. Each choice is kept to teach the picker your taste."),
        h("div", { className: "auto-cover-review-tabs" }, KINDS.map(([key, label]) =>
          h("button", { key, type: "button", className: `btn btn-sm ${kind === key ? "btn-primary" : "btn-secondary"}`, onClick: () => { setKind(key); setPage(1); } }, label)),
          h("label", { className: "auto-cover-review-todo" },
            h("input", { type: "checkbox", checked: todo, onChange: (e) => { setTodo(e.target.checked); setPage(1); } }), " Only not reviewed"),
          data ? h("span", { className: "auto-cover-review-count" }, `${data.total} scene${data.total === 1 ? "" : "s"}${todo ? " to review" : ""}`) : null),
        error ? h("p", null, `Couldn't load: ${error}`) : null,
        data && !data.items.length && todo && kind !== "chosen" ? h("p", null, "All reviewed. Untick “Only not reviewed” to see them again.") : null,
        data && !data.items.length && !todo ? h("p", null, kind === "chosen" ? "Nothing here yet." :
          "Nothing here yet. Run Settings → Tasks → Auto Cover → Replace default covers (or Generate missing covers, for scenes with none); the covers it sets show up here.") : null,
        h("div", { className: "auto-cover-review-grid" }, (data?.items || []).map((item) =>
          h(Card, { key: `${item.scene_id}-${item.set_at}`, item, scene: scenes[item.scene_id] }))),
        pages > 1 ? h("div", { className: "auto-cover-review-pages" },
          h("button", { type: "button", className: "btn btn-secondary btn-sm", disabled: page <= 1, onClick: () => setPage(page - 1) }, "Previous"),
          h("span", null, `Page ${page} of ${pages}`),
          h("button", { type: "button", className: "btn btn-secondary btn-sm", disabled: page >= pages, onClick: () => setPage(page + 1) }, "Next"),
          h("button", { type: "button", className: "btn btn-link btn-sm", onClick: () => setTick(tick + 1) }, "Refresh")) : null);
    }

    api.register.route(REVIEW_PATH, ReviewPage);
  }
  registerReview();

  window.PluginApi?.Event?.addEventListener("stash:location", (event) => onLocation(event.detail.data.location.pathname));
  onLocation(location.pathname);
})();
