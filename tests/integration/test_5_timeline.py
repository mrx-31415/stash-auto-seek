"""The act timeline's controls on Stash's own player (review mode comes from
the development plugin, installed beside Auto Seek here), with a fixed timeline
answer in place of a scan (the page's "timeline" request is answered here),
so the rows don't depend on what the model sees in the synthetic clip."""

from __future__ import annotations

import json
import re

import pytest
from playwright.sync_api import Page, Route, expect
from test_2_player import current_time, marked, open_scene  # noqa: F401 (fixture)

ACTS = ["nothing yet", "kissing", "oral on him"]
# Kissing peaks at 10 s and again at 30 s; a one-frame dip at 20 s.
FRAMES = [
    [0, [90, 10, 0]],
    [5, [20, 60, 0]],
    [10, [10, 95, 0]],
    [15, [40, 30, 0]],
    [20, [80, 5, 0]],
    [25, [70, 6, 0]],
    [30, [10, 85, 0]],
    [35, [50, 40, 0]],
]


def answer(duration: float) -> dict:
    return {
        "state": "done", "acts": ACTS, "frames": FRAMES, "firsts": {"kissing": 5},
        "duration": duration, "threshold": 0.8, "spacing": 5, "scanned": 8, "planned": 8,
    }  # fmt: skip


@pytest.fixture
def timeline(page: Page, marked):  # noqa: F811
    """Answer the page's timeline requests with the fixed answer."""

    def handle(route: Route) -> None:
        body = route.request.post_data or ""
        if '"op":"timeline"' in body.replace(" ", ""):
            data = {"data": {"runPluginOperation": answer(marked["duration"])}}
            route.fulfill(
                status=200, content_type="application/json", body=json.dumps(data)
            )
        else:
            route.continue_()

    page.route("**/graphql", handle)
    return marked


def open_timeline(page: Page, base_url: str, scene) -> None:
    open_scene(page, base_url, scene)
    page.locator(".video-js video").evaluate(
        "video => { video.muted = true; video.pause(); }"
    )
    expect(page.locator(".auto-seek-tl-row[data-act='kissing']")).to_be_visible(
        timeout=30_000
    )


def test_the_playhead_is_a_line_that_brightens_while_playing(
    page, base_url, timeline, errors
) -> None:
    open_timeline(page, base_url, timeline)
    panel = page.locator(".auto-seek-timeline")
    expect(panel.locator(".auto-seek-tl-playhead")).to_be_visible()
    expect(panel).not_to_have_class("auto-seek-timeline is-playing")
    page.locator(".video-js video").evaluate("video => video.play()")
    page.wait_for_function(
        "() => document.querySelector('.auto-seek-timeline').classList.contains('is-playing')"
    )
    page.locator(".video-js video").evaluate("video => video.pause()")
    page.wait_for_function(
        "() => !document.querySelector('.auto-seek-timeline').classList.contains('is-playing')"
    )
    assert errors == []


def test_the_name_steps_through_the_act(page, base_url, timeline, errors) -> None:
    open_timeline(page, base_url, timeline)
    video = page.locator(".video-js video")
    name = page.locator(".auto-seek-tl-row[data-act='kissing'] .auto-seek-tl-name")
    # Where it starts (10 s, the first sure frame of the first stretch), the
    # next stretch's peak (30 s), then round to the start again.
    for expected, text in (
        (10, "Kissing 1/2 · 0:10"),
        (30, "Kissing 2/2 · 0:30"),
        (10, "(back to the first)"),
    ):
        name.click()
        expect(page.locator(".auto-seek-toast").first).to_contain_text(text)
        assert current_time(page) == pytest.approx(expected, abs=0.5)
        video.evaluate("video => video.pause()")
    assert errors == []


def test_the_top_act_strip_and_the_act_on_now(page, base_url, timeline, errors) -> None:
    open_timeline(page, base_url, timeline)
    video = page.locator(".video-js video")
    # Kissing is sure at 10 s and again at 30 s: two spans on the top-act strip.
    chapters = page.locator(".auto-seek-tl-chapter")
    expect(chapters).to_have_count(2)
    expect(page.locator(".auto-seek-tl-now")).to_be_hidden()  # 0 s: nothing sure yet
    chapters.nth(1).click()
    assert current_time(page) == pytest.approx(30, abs=0.5)
    video.evaluate("video => video.pause()")
    # The act on screen is named in the header and its row lights up.
    expect(page.locator(".auto-seek-tl-now")).to_contain_text("Kissing")
    row = page.locator(".auto-seek-tl-row[data-act='kissing']")
    expect(row).to_have_class(re.compile(r"\bis-now\b"))
    expect(chapters.nth(1)).to_have_class(re.compile(r"\bis-now\b"))
    # Two stops, the second (30 s) passed.
    dots = row.locator(".auto-seek-tl-dots i")
    expect(dots).to_have_count(2)
    expect(dots.nth(1)).to_have_class("on")
    assert errors == []


# What some themes (Refract, for one) do to the scene page: the row is one
# window tall and clips, and the player column fills it.
LOCKED_COLUMN = """
.main.container-fluid > .row:has(> .scene-player-container) {
  height: 400px !important; overflow: clip !important;
}
.scene-player-container { height: 100% !important; overflow: visible !important; }
"""


def test_a_column_locked_to_the_window_scrolls_to_the_lanes(
    page, base_url, timeline, errors
) -> None:
    page.add_init_script(
        "document.addEventListener('DOMContentLoaded', () => {"
        f" const style = document.createElement('style'); style.textContent = {json.dumps(LOCKED_COLUMN)};"
        " document.head.appendChild(style); });"
    )
    open_timeline(page, base_url, timeline)
    column = page.locator(".scene-player-container")
    expect(column).to_have_class(re.compile(r"\bauto-seek-scrolls\b"))
    lane = page.locator(".auto-seek-tl-row[data-act='kissing'] .auto-seek-tl-lane")
    column.evaluate("column => { column.scrollTop = column.scrollHeight; }")
    lane_box, column_box = lane.bounding_box(), column.bounding_box()
    assert lane_box["y"] + lane_box["height"] <= column_box["y"] + column_box["height"] + 1
    assert errors == []


def test_the_default_layout_leaves_the_column_alone(page, base_url, timeline, errors) -> None:
    open_timeline(page, base_url, timeline)
    expect(page.locator(".auto-seek-tl-row[data-act='kissing'] .auto-seek-tl-lane")).to_be_visible()
    expect(page.locator(".scene-player-container")).not_to_have_class(
        re.compile(r"\bauto-seek-scrolls\b")
    )
    assert errors == []


def test_the_seek_bar_carries_the_top_act_strip(page, base_url, timeline, errors) -> None:
    open_timeline(page, base_url, timeline)
    holder = page.locator(".vjs-progress-holder")
    expect(holder).to_have_class(re.compile(r"\bauto-seek-banded\b"))
    # The two Kissing spans, dimmed on the bar and again in full colour
    # inside the played part.
    expect(holder.locator(".auto-seek-bar > .auto-seek-bar-acts i")).to_have_count(2)
    expect(holder.locator(".auto-seek-bar-played .auto-seek-bar-acts i")).to_have_count(2)
    # Hovering the bar over the second span names the act.
    box = holder.bounding_box()
    page.locator(".video-js").hover()
    page.mouse.move(box["x"] + box["width"] * 31 / timeline["duration"], box["y"] + box["height"] / 2)
    expect(page.locator(".auto-seek-bar-tip")).to_have_text("Kissing")
    page.mouse.move(box["x"] + 2, box["y"] + box["height"] / 2)  # 0 s: no act
    expect(page.locator(".auto-seek-bar-tip")).to_be_hidden()
    assert errors == []


def test_reviewing_keeps_a_paused_video_paused(
    page, base_url, timeline, errors
) -> None:
    open_timeline(page, base_url, timeline)
    video = page.locator(".video-js video")
    name = page.locator(".auto-seek-tl-row[data-act='kissing'] .auto-seek-tl-name")
    # Outside review mode a tap plays from there.
    name.click()
    page.wait_for_function("() => !document.querySelector('.video-js video').paused")
    video.evaluate("video => video.pause()")
    page.locator(".auto-seek-tl-review").click()
    # While reviewing: the act's name and its lane move the video without
    # starting it.
    name.click()
    assert current_time(page) == pytest.approx(30, abs=0.5)
    lane = page.locator(".auto-seek-tl-lane[data-act='kissing']")
    box = lane.bounding_box()
    page.mouse.click(box["x"] + box["width"] * 0.25, box["y"] + box["height"] / 2)
    assert current_time(page) < 20
    page.wait_for_timeout(500)
    assert video.evaluate("video => video.paused")
    assert errors == []


def test_marks_show_as_frames_below_the_timeline(
    page, base_url, timeline, dev_operation, errors
) -> None:
    open_timeline(page, base_url, timeline)
    page.locator(".auto-seek-tl-review").click()
    marks = page.locator(".auto-seek-tl-marks")
    expect(marks).to_be_hidden()  # none yet
    name = page.locator(".auto-seek-tl-row[data-act='kissing'] .auto-seek-tl-name")
    name.click()  # to 10 s
    page.locator(
        ".auto-seek-tl-row[data-act='kissing'] .auto-seek-tl-judge button[data-verdict='1']"
    ).click()
    name.click()  # to 30 s
    page.locator(
        ".auto-seek-tl-row[data-act='kissing'] .auto-seek-tl-judge button[data-verdict='0']"
    ).click()
    expect(marks).to_be_visible()
    expect(marks.locator(".auto-seek-tl-marks-count")).to_have_text("2")
    cards = marks.locator(".auto-seek-mark-card")
    expect(cards).to_have_count(2)
    expect(cards.nth(0).locator("figcaption")).to_have_text("✓ Kissing")
    expect(cards.nth(0).locator(".auto-seek-mark-time")).to_have_text("0:10")
    expect(cards.nth(1)).to_have_class("auto-seek-mark-card no")
    # The exact frame, cut by the server.
    expect(cards.nth(0).locator("img")).to_be_visible(timeout=20_000)
    # A tap on the frame goes there and leaves the video paused.
    cards.nth(0).locator(".auto-seek-mark-shot").click()
    assert current_time(page) == pytest.approx(10, abs=0.5)
    assert page.locator(".video-js video").evaluate("video => video.paused")
    # × takes the mark back, on the server too.
    cards.nth(0).locator(".auto-seek-mark-remove").click()
    expect(cards).to_have_count(1)
    expect(page.locator(".auto-seek-toast").first).to_contain_text(
        "Mark taken back: Kissing at 0:10"
    )
    cards.nth(0).locator(".auto-seek-mark-remove").click()
    expect(marks).to_be_hidden()
    page.wait_for_timeout(500)
    assert dev_operation(op="reviews", scene_id=timeline["id"])["reviews"] == []
    assert errors == []


def test_a_cum_shot_yes_can_say_which_finish(page, base_url, marked, dev_operation, errors) -> None:
    # The finishes share one Cumshot lane; after a ✓ there, picking a kind is optional.
    def handle(route: Route) -> None:
        if '"op":"timeline"' in (route.request.post_data or "").replace(" ", ""):
            frames = [[t, [80, 0, 95 if t >= 20 else 0]] for t in range(0, 40, 5)]
            body = {"state": "done", "acts": ["nothing yet", "kissing", "cumshot"], "frames": frames,
                    "firsts": {"cumshot": 20}, "duration": marked["duration"], "threshold": 0.8, "spacing": 5,
                    "scanned": 8, "planned": 8}  # fmt: skip
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"data": {"runPluginOperation": body}}))
        else:
            route.continue_()

    page.route("**/graphql", handle)
    open_scene(page, base_url, marked)
    page.locator(".video-js video").evaluate("video => { video.muted = true; video.pause(); }")
    row = page.locator(".auto-seek-tl-row[data-act='cumshot']")
    expect(row).to_be_visible(timeout=30_000)
    page.locator(".auto-seek-tl-review").click()
    page.locator(".video-js video").evaluate("video => { video.currentTime = 25; }")
    page.wait_for_timeout(300)
    yes = row.locator(".auto-seek-tl-judge button[data-verdict='1']")
    yes.click()
    kinds = row.locator(".auto-seek-tl-kinds button")
    expect(kinds).to_have_count(4)
    page.wait_for_timeout(500)
    assert [r[1:3] for r in dev_operation(op="reviews", scene_id=marked["id"])["reviews"]] == [["cumshot", 1]]
    page.keyboard.press("2")  # in mouth
    expect(kinds).to_have_count(0)
    expect(page.locator(".auto-seek-toast").first).to_contain_text("✓ Cum in mouth")
    page.wait_for_timeout(500)
    assert [r[1:3] for r in dev_operation(op="reviews", scene_id=marked["id"])["reviews"]] == [["in mouth", 1]]
    # Left alone, the picker goes and the mark stays a plain cum shot.
    page.locator(".video-js video").evaluate("video => { video.currentTime = 32; }")
    page.wait_for_timeout(300)
    yes.click()
    expect(kinds).to_have_count(4)
    expect(kinds).to_have_count(0, timeout=12_000)
    reviews = dev_operation(op="reviews", scene_id=marked["id"])["reviews"]
    assert sorted(r[1] for r in reviews) == ["cumshot", "in mouth"]
    for t, act, _ in reviews:
        dev_operation(op="review", scene_id=marked["id"], t=t, act=act, verdict=None)
    assert errors == []


def test_the_cum_shot_lane_says_which_finish(page, base_url, marked, errors) -> None:
    # One likely kind names the lane; stepping to it says it too.
    def handle(route: Route) -> None:
        if '"op":"timeline"' in (route.request.post_data or "").replace(" ", ""):
            frames = [[t, [80, 0, 95 if t >= 20 else 0]] for t in range(0, 40, 5)]
            kinds = [[t, [10, 20, 5, 90]] for t in range(20, 40, 5)]
            body = {"state": "done", "acts": ["nothing yet", "kissing", "cumshot"], "frames": frames,
                    "finish": {"acts": ["facial", "in mouth", "on body", "creampie"], "frames": kinds},
                    "firsts": {"cumshot": 20}, "duration": marked["duration"], "threshold": 0.8, "spacing": 5,
                    "scanned": 8, "planned": 8}  # fmt: skip
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"data": {"runPluginOperation": body}}))
        else:
            route.continue_()

    page.route("**/graphql", handle)
    open_scene(page, base_url, marked)
    page.locator(".video-js video").evaluate("video => { video.muted = true; video.pause(); }")
    name = page.locator(".auto-seek-tl-row[data-act='cumshot'] .auto-seek-tl-name")
    expect(name.locator(".auto-seek-tl-label")).to_have_text("Creampie", timeout=30_000)
    expect(name).to_have_attribute("title", re.compile("^Cum shot, most likely creampie"))
    name.click()
    expect(page.locator(".auto-seek-toast").first).to_contain_text("Creampie · 0:20")
    assert errors == []


QUEUE = "/root/.stash/plugins/auto-seek-dev/data/review_queue.json"
# A one-finger swipe of `dx` pixels across `element`, as pointer events.
SWIPE = """(element, dx) => {
  const box = element.getBoundingClientRect();
  const x = box.left + box.width / 2, y = box.top + box.height / 2;
  const send = (type, at, t) => element.dispatchEvent(new PointerEvent(type, {
    bubbles: true, cancelable: true, pointerId: 7, pointerType: "touch", isPrimary: true,
    clientX: at, clientY: y,
  }));
  send("pointerdown", x);
  for (let i = 1; i <= 6; i++) send("pointermove", x + (dx * i) / 6);
  send("pointerup", x + dx);
}"""


def test_the_review_queue_steps_through_its_spots_from_the_keyboard(
    page, base_url, timeline, dev_operation, in_stash, errors
) -> None:
    spots = [
        {"t": 30, "act": "kissing", "yours": 0.1, "teacher": 0.92, "kind": "disagree"},
        {"t": 10, "act": "kissing", "yours": 0.95, "teacher": 0.2, "kind": "disagree"},
    ]
    queue = {
        "models": {"yours": "a", "teacher": "b"},
        "scenes": [{"id": timeline["id"], "spots": spots}],
    }
    in_stash(
        f"mkdir -p $(dirname {QUEUE}) && cat > {QUEUE} <<'EOF'\n{json.dumps(queue)}\nEOF"
    )
    try:
        # The entry point: "Review 1" in Stash's navigation bar opens the scene.
        page.goto(f"{base_url}/scenes", wait_until="domcontentloaded")
        nav = page.locator(".auto-seek-dev-nav")
        expect(nav).to_contain_text("Review 1", timeout=30_000)
        nav.locator("a").click()
        expect(page).to_have_url(re.compile(rf"/scenes/{timeline['id']}"))
        open_timeline(page, base_url, timeline)
        # Opened from the queue, review mode is already on.
        expect(page.locator(".auto-seek-timeline")).to_have_class(
            re.compile(r"\bis-reviewing\b")
        )
        page.locator(".video-js video").evaluate("video => { video.currentTime = 0; }")
        bar = page.locator(".auto-seek-dev-queue")
        expect(bar).to_contain_text("2 of 2 spots left")
        expect(page.locator(".auto-seek-dev-spot")).to_have_count(2)
        # n: the first spot after the playhead, paused on it, its act picked out.
        page.keyboard.press("n")
        assert current_time(page) == pytest.approx(10, abs=0.5)
        expect(page.locator(".auto-seek-tl-row[data-act='kissing']")).to_have_class(
            re.compile(r"\bis-spot\b")
        )
        expect(bar).to_contain_text("this model 95%, stronger 20%")
        # The same question on the video itself, to answer without looking away.
        card = page.locator(".video-js .auto-seek-dev-card")
        expect(card).to_contain_text("Kissing?")
        expect(card).to_contain_text("this model 95% · stronger 20%")
        # x marks its act not there, and goes on to the next spot.
        page.keyboard.press("x")
        expect(bar).to_contain_text("1 of 2 spots left")
        page.wait_for_function(
            "() => Math.abs(document.querySelector('.video-js video').currentTime - 30) < 0.5"
        )
        # On a phone: a swipe right on the video says it's here.
        card.evaluate(SWIPE, 20)  # too short even for a flick: springs back
        expect(bar).to_contain_text("1 of 2 spots left")
        card.evaluate(SWIPE, 160)
        expect(bar).to_contain_text("0 of 2 spots left")
        expect(card).to_be_hidden()
        assert page.locator(".video-js video").evaluate("video => video.paused")
        marks = dev_operation(op="reviews", scene_id=timeline["id"])["reviews"]
        assert [(round(t), act, verdict) for t, act, verdict in marks] == [
            (10, "kissing", 0),
            (30, "kissing", 1),
        ]
        assert errors == []
    finally:
        in_stash(f"rm -f {QUEUE}")
        for t, act, _ in dev_operation(op="reviews", scene_id=timeline["id"])[
            "reviews"
        ]:
            dev_operation(
                op="review", scene_id=timeline["id"], t=t, act=act, verdict=None
            )


def test_zooming_into_the_lanes(page, base_url, timeline, errors) -> None:
    open_timeline(page, base_url, timeline)
    panel = page.locator(".auto-seek-timeline")
    label = page.locator(".auto-seek-tl-zoom-label")
    expect(label).to_have_text("Whole scene")
    page.locator('.auto-seek-tl-zoom [data-zoom="in"]').click()
    expect(label).not_to_have_text("Whole scene")
    expect(panel).to_have_class(re.compile(r"\bis-zoomed\b"))
    expect(page.locator(".auto-seek-tl-window")).to_be_visible()
    # A tap on a zoomed lane plays from the time under it, not the whole-scene one.
    page.wait_for_timeout(400)  # the zoom eases in
    span = panel.evaluate(
        """panel => { const d = 40, z = +panel.style.getPropertyValue("--as-zoom"),
           s = +panel.style.getPropertyValue("--as-shift"); return [s * d, d / z]; }"""
    )
    lane = page.locator(".auto-seek-tl-row[data-act='kissing'] .auto-seek-tl-lane")
    box = lane.bounding_box()
    lane.click(position={"x": box["width"] * 0.75, "y": box["height"] / 2})
    page.locator(".video-js video").evaluate("video => video.pause()")
    assert current_time(page) == pytest.approx(span[0] + 0.75 * span[1], abs=1)
    # Ctrl + scroll zooms where it points (out here: one + is as close as a
    # 40 s scene goes); Fit shows the whole scene.
    before = label.text_content()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.keyboard.down("Control")
    page.mouse.wheel(0, 40)
    page.keyboard.up("Control")
    expect(label).not_to_have_text(before or "")
    page.locator('.auto-seek-tl-zoom [data-zoom="fit"]').click()
    expect(label).to_have_text("Whole scene")
    expect(page.locator(".auto-seek-tl-window")).to_be_hidden()
    assert errors == []


def test_the_scan_line_shows_before_any_act_is_sure(
    page, base_url, marked, errors  # noqa: F811
) -> None:
    # Midway through a scan where no act has a sure start yet, so every lane
    # is folded away: the line (and the frame riding on it) runs on the ruler.
    unsure = [[t, [30, 20, 0]] for t, _ in FRAMES[:4]]

    def handle(route: Route) -> None:
        body = (route.request.post_data or "").replace(" ", "")
        if '"op":"timeline"' in body:
            scan = dict(answer(marked["duration"]), state="scanning", position=15,
                        frames=unsure, firsts={}, scanned=4)  # fmt: skip
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"data": {"runPluginOperation": scan}}),
            )
        else:
            route.continue_()

    page.route("**/graphql", handle)
    open_scene(page, base_url, marked)
    panel = page.locator(".auto-seek-timeline.is-scanning")
    expect(panel).to_be_visible(timeout=30_000)
    expect(panel.locator(".auto-seek-tl-row:not(.is-unsure)")).to_have_count(0)
    expect(panel.locator(".auto-seek-tl-scanline")).to_be_visible()
    assert errors == []


def test_analyse_only_when_asked(page, base_url, marked, configure, errors) -> None:  # noqa: F811
    """With the setting on, opening a scene only looks its answers up; the
    Analyse scene button under the player starts the analysis and the scan."""
    configure(manualAnalysis=True)
    asked: list[dict] = []

    def handle(route: Route) -> None:
        body = route.request.post_data or ""
        args = (json.loads(body).get("variables") or {}).get("args") or {}
        if args.get("op") in ("analyse", "timeline"):
            asked.append(args)
        if args.get("op") == "analyse" and args.get("peek"):
            reply = {"missing": True}  # as for a scene not analysed yet
        elif args.get("op") == "timeline":
            reply = answer(marked["duration"]) if args.get("queue") else {"state": "idle", "frames": []}
        else:
            route.continue_()
            return
        data = {"data": {"runPluginOperation": reply}}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(data))

    page.route("**/graphql", handle)
    open_scene(page, base_url, marked)
    ask = page.locator(".auto-seek-ask")
    expect(ask).to_contain_text("hasn't analysed this scene yet", timeout=30_000)
    expect(page.locator(".auto-seek-pill")).to_be_hidden()
    expect(page.locator(".auto-seek-timeline")).to_have_count(0)
    assert asked and all(a.get("peek") for a in asked if a["op"] == "analyse")
    ask.get_by_role("button", name="Analyse scene").click()
    expect(ask).to_have_count(0)
    # The real analysis answers with the marked start, then the scan's rows show.
    expect(page.locator(".auto-seek-button")).to_have_attribute(
        "title", re.compile(r"Skip intro \(to 0:17"), timeout=30_000
    )
    expect(page.locator(".auto-seek-tl-row[data-act='kissing']")).to_be_visible(timeout=30_000)
    assert any(a["op"] == "analyse" and not a.get("peek") for a in asked)
    assert any(a["op"] == "timeline" and a.get("queue") for a in asked)
    assert errors == []
