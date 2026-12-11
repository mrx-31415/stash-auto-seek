"""Auto Cover's server side: the pure parts (ranking, resize weights, the
sharpest-moment rule, frame parsing) and which scenes the tasks touch. The
models themselves are checked against their references outside this suite."""

import importlib.util
import math
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "auto-cover"


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["auto_cover.py", str(tmp_path)])
    monkeypatch.syspath_prepend(str(PLUGIN))
    for name in ("cover_engine", "cover_grade", "ort_session"):
        sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location("auto_cover_under_test", PLUGIN / "auto_cover.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── picking ──


def test_grid_stops_a_second_before_the_end(backend):
    times = backend.cover_engine.grid_times(31.5)
    assert times[0] == 0 and times[-1] <= 30.5
    assert times == sorted(set(times))


def test_candidates_are_spaced_apart(backend):
    engine = backend.cover_engine
    frames = [{"t": t} for t in (0, 5, 10, 30, 35, 60)]
    values = [1, 5, 4, 3, 6, 2]
    picked = [frames[i]["t"] for i in engine.candidates(frames, values)]
    assert picked[0] == 35 and 5 in picked
    assert all(abs(a - b) >= engine.GAP for i, a in enumerate(picked) for b in picked[i + 1 :])


def test_faces_reorder_the_candidates(backend):
    frames = [{"t": t, "value": v, "face": f} for t, v, f in ((0, 1.0, 0.0), (100, 0.8, 0.5), (200, 0.9, 0.0))]
    assert [f["t"] for f in backend.cover_engine.ranked(frames, count=3)] == [100, 0, 200]


# ── resize weights (OpenCV's, as matrices) ──


def rows(m, src, dst):
    return [list(m[r * src : (r + 1) * src]) for r in range(dst)]


def test_area_shrink_averages_cells(backend):
    assert rows(backend.cover_grade.resize_weights(4, 2, True), 4, 2) == [[0.5, 0.5, 0, 0], [0, 0, 0.5, 0.5]]


def test_linear_enlarge_matches_opencv(backend):
    got = rows(backend.cover_grade.resize_weights(2, 4, False), 2, 4)
    assert got == [[1, 0], [0.75, 0.25], [0.25, 0.75], [0, 1]]


@pytest.mark.parametrize(("src", "dst", "area"), [(720, 448, True), (1280, 923, True), (520, 720, False), (360, 520, None)])
def test_weight_rows_sum_to_one(backend, src, dst, area):
    m = backend.cover_grade.resize_weights(src, dst, area)
    for r in range(dst):
        assert math.isclose(sum(m[r * src : (r + 1) * src]), 1.0, abs_tol=1e-5)


def test_gauss_kernel_is_centred_and_normalised(backend):
    k = list(backend.cover_grade.gauss_kernel(3.0, 255))
    assert math.isclose(sum(k), 1.0, abs_tol=1e-5)
    assert k == k[::-1] and max(k) == k[127]


def test_inputs_have_the_shapes_the_models_expect(backend):
    grade = backend.cover_grade
    for h, w in ((720, 1280), (480, 854), (720, 406)):
        for data, shape in (*grade.grade_inputs(h, w).values(), *grade.person_inputs(h, w).values()):
            assert len(data) == math.prod(shape)
        assert grade.person_inputs(h, w)["grid_x"][1] == (640, w)


# ── the sharpest same moment ──


def unit(values):
    norm = math.sqrt(sum(v * v for v in values))
    return [v / norm for v in values]


SAME, OTHER = unit([1, 2, 3, 4]), unit([4, -3, 2, -1])


def test_sharper_frame_of_the_same_moment_replaces_the_pick(backend):
    assert backend.cover_grade.sharpest([10, 12, 20, 30], [SAME, SAME, SAME, SAME], 1) == 3


def test_a_different_moment_never_replaces_the_pick(backend):
    assert backend.cover_grade.sharpest([10, 10, 50], [SAME, SAME, OTHER], 1) == 1


def test_a_little_sharper_is_not_enough(backend):
    assert backend.cover_grade.sharpest([10, 11.4, 9], [SAME, SAME, SAME], 0) == 0


# ── frames from ffmpeg ──


def ppm(w, h, fill):
    return f"P6\n{w} {h}\n255\n".encode() + bytes([fill]) * (w * h * 3)


def test_ppm_stream_gives_every_frame(backend):
    w, h, frames = backend.ppm_frames(ppm(3, 2, 1) + ppm(3, 2, 2) + ppm(3, 2, 3))
    assert (w, h) == (3, 2) and [f[0] for f in frames] == [1, 2, 3] and all(len(f) == 18 for f in frames)


def test_ppm_stream_stops_at_a_truncated_or_resized_frame(backend):
    assert len(backend.ppm_frames(ppm(3, 2, 1) + ppm(3, 2, 2)[:-1])[2]) == 1
    assert len(backend.ppm_frames(ppm(3, 2, 1) + ppm(2, 2, 2))[2]) == 1
    assert backend.ppm_frames(b"")[2] == []


# ── Stash's own covers ──


@pytest.fixture
def library(backend, monkeypatch):
    """Scene 1 has no cover, 2 Stash's own, 3 a scraped one."""
    covers = {"1": None, "2": b"stash-cover", "3": b"scraped-cover"}
    thumbs = {b"stash-cover": SAME, b"scraped-cover": OTHER}
    calls = {"set": [], "thumbs": 0}

    def grey_thumb(ffmpeg, source, data=None):
        calls["thumbs"] += 1
        return thumbs[data] if data is not None else SAME  # the video's frame at 20 %

    monkeypatch.setattr(backend, "current_cover", lambda scene_id, server: covers[scene_id])
    monkeypatch.setattr(backend, "scene_info", lambda scene_id, server: ("/v.mp4", 100.0, "ffmpeg", {}))
    monkeypatch.setattr(backend, "grey_thumb", grey_thumb)
    monkeypatch.setattr(backend, "cached_picks", lambda scene_id: {"picks": [{"t": 42.0}]})
    monkeypatch.setattr(backend, "set_cover_at", lambda scene_id, t, server, how: calls["set"].append((scene_id, how)))
    return calls


def test_only_stash_covers_count_as_default(backend, library):
    assert backend.is_default_cover("2", b"stash-cover", {})
    assert not backend.is_default_cover("3", b"scraped-cover", {})


def test_the_verdict_is_kept_until_the_cover_changes(backend, library):
    backend.is_default_cover("2", b"stash-cover", {})
    before = library["thumbs"]
    assert backend.is_default_cover("2", b"stash-cover", {})
    assert library["thumbs"] == before


def test_missing_covers_task_covers_only_scenes_without_one(backend, library):
    assert [backend.cover_scene(s, {}, False) for s in ("1", "2", "3")] == ["covered", "has cover", "has cover"]
    assert library["set"] == [("1", "missing")]


def test_default_covers_task_keeps_scraped_covers(backend, library):
    assert [backend.cover_scene(s, {}, True) for s in ("1", "2", "3")] == ["covered", "covered", "has cover"]
    assert library["set"] == [("1", "missing"), ("2", "default")]


def test_the_default_task_walks_every_scene(backend, monkeypatch):
    queries = []
    monkeypatch.setattr(backend, "scene_ids", lambda server, query: queries.append(query) or [])
    monkeypatch.setattr(backend, "lower_priority", lambda: None)
    monkeypatch.setattr(backend, "progress", lambda *args: None)
    backend.library_task({"op": "defaults"}, {})
    backend.library_task({"op": "library"}, {})
    assert queries == [backend.ALL_QUERY, backend.MISSING_QUERY]


def test_burst_is_measured_one_frame_at_a_time_with_the_same_choice(backend, monkeypatch):
    sharp = [10, 12, 20, 30, 40]
    small = [SAME, SAME, SAME, SAME, OTHER]
    sizes = []

    def measure(session, frame, w, h):
        sizes.append(len(frame))
        i = frame[0]
        return bytes([i]) * 4, sharp[i], small[i]

    monkeypatch.setattr(backend.cover_grade, "measure", measure)
    frames = [bytes([i]) * 12 for i in range(5)]
    best, gain, person = backend.cover_grade.sharpest_frame(None, frames, 2, 2, 1)
    assert best == backend.cover_grade.sharpest(sharp, small, 1) == 3
    assert gain == 30 / 12 and person == bytes([3]) * 4
    assert sizes == [12] * 5  # one frame per run


# ── previews ──

def test_preview_windows_follow_stash_settings(backend):
    media = backend.cover_media
    settings = {"previewSegments": 4, "previewSegmentDuration": 1, "previewExcludeStart": "10%", "previewExcludeEnd": "20"}
    assert media.preview_windows(200, settings) == [(20, 60), (60, 100), (100, 140), (140, 180)]


def test_preview_clips_centre_on_the_best_moment_that_fits(backend):
    media = backend.cover_media
    settings = {"previewSegments": 2, "previewSegmentDuration": 1}
    scores = {0.2: 9, 30.0: 2, 40.0: 5, 70.0: 1}
    starts = media.preview_starts(100, settings, sorted(scores), scores)
    assert starts == [39.5, 69.5]  # 0.2 s doesn't fit its window (the clip would start before 0)


def test_short_scenes_keep_stash_whole_scene_preview(backend):
    media = backend.cover_media
    settings = {"previewSegments": 12, "previewSegmentDuration": 0.75}
    assert not media.previews_apply(15, settings) and not media.previews_apply(8.9, settings)
    assert media.previews_apply(600, settings)
    assert media.whole_scene(8.9, settings) and not media.whole_scene(15, settings)  # 12 x 0.75 = 9 s
    assert media.stash_starts(15, settings)[:2] == [0, 1.25]


def test_exclusions_longer_than_the_scene_count_for_nothing(backend):
    media = backend.cover_media
    settings = {"previewSegments": 2, "previewExcludeStart": "60%", "previewExcludeEnd": "50%"}
    assert media.preview_windows(100, settings) == [(0, 50), (50, 100)]


def test_coarse_grid_stays_between_the_exclusions(backend):
    media = backend.cover_media
    settings = {"previewSegments": 12, "previewSegmentDuration": 1, "previewExcludeStart": "10"}
    grid = backend.cover_engine.grid_times(110)
    assert media.coarse_times(grid, 110, settings) == [20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0]


def test_refining_looks_around_the_promising_moments_only(backend):
    media = backend.cover_media
    settings = {"previewSegments": 2, "previewSegmentDuration": 1}
    scores = {float(t): 0.0 for t in range(10, 200, 10)}
    scores[50.0], scores[150.0] = 5.0, 4.0
    fine = media.refine_times(200, settings, scores, True)
    assert {43.33, 46.67, 53.33, 56.67, 143.33, 146.67, 153.33, 156.67} <= set(fine)
    assert not set(fine) & set(scores) and all(0.5 <= t <= 199.5 for t in fine)
    assert len(fine) <= 4 * (2 + media.REFINE_BEST)

def test_free_preview_clips_go_to_the_best_moments_in_order(backend):
    media = backend.cover_media
    settings = {"previewSegments": 3, "previewSegmentDuration": 1}
    scores = {5.0: 1, 40.0: 9, 45.0: 8, 50.0: 7, 52.0: 9, 90.0: 0}
    starts = media.preview_starts(120, settings, sorted(scores), scores, free=True)  # gap: half of a 40 s step
    picked = [s + 0.5 for s in starts]
    assert picked == sorted(picked) and all(b - a >= 20 for a, b in zip(picked, picked[1:]))
    assert sum(scores[t] for t in picked) == max(sum(scores[t] for t in c) for c in __import__("itertools").combinations(sorted(scores), 3)
                                                 if all(b - a >= 20 for a, b in zip(c, c[1:])))


def test_clips_shift_inside_their_shot(backend):
    media = backend.cover_media
    assert media.fit_between_cuts(10.0, 0.75, []) == 9.625
    assert media.fit_between_cuts(10.0, 0.75, [10.2]) == 10.2 - 0.1 - 0.75  # cut just after the moment: clip ends before it
    assert media.fit_between_cuts(10.0, 0.75, [9.9]) == 10.0  # cut just before: clip starts after it
    assert media.fit_between_cuts(10.0, 0.75, [9.7, 10.3]) is None  # shot shorter than the clip


def test_a_moment_in_a_short_shot_gives_way_to_the_next_best(backend):
    media = backend.cover_media
    settings = {"previewSegments": 2, "previewSegmentDuration": 1}
    scores = {20.0: 9, 30.0: 5, 70.0: 1}
    cuts = {20.0: [19.8, 20.4], 30.0: [30.3], 70.0: []}
    looked = []
    starts = media.preview_plan(100, settings, scores, False, lambda t: looked.append(t) or cuts[t])
    assert starts == [30.3 - 0.1 - 1, 69.5]
    assert sorted(set(looked)) == [20.0, 30.0, 70.0] and len(looked) == 3  # each moment looked at once
    assert media.preview_plan(100, settings, scores, False) == [19.5, 69.5]  # without looking: as before


def test_cut_search_reads_only_the_stretch_around_the_moment(backend, monkeypatch):
    media = backend.cover_media
    seen = {}

    def run(command, **_):
        seen["command"] = command
        return __import__("types").SimpleNamespace(stderr=b"[Parsed_showinfo_2] n:0 pts:9 pts_time:2.5 duration:1\n", returncode=0)

    monkeypatch.setattr(media.subprocess, "run", run)
    assert media.cuts_near("ffmpeg", "v.mp4", 100.0) == [100.5]
    command = seen["command"]
    assert command.index("-t") < command.index("-i")  # an output limit never ends when no frame is a cut


def test_scored_frames_are_kept_and_not_scored_again(backend, monkeypatch):
    engine = backend.cover_engine
    scored = []

    def score(session, pixels, t, duration):
        scored.append(t)
        return {"t": t, "scores": [t / 100] * engine.SEEDS, "stats": [0.0] * engine.STATS, "range": 20.0, "face": 0.25, "pref": t / 10}

    monkeypatch.setattr(engine, "score_frame", score)
    known = {}
    engine.analyse(None, lambda t: b"x", 100, times=[10.0, 20.0], known=known)
    backend.store_frames("7", 100, known)
    stored = backend.stored_frames("7", 100)
    assert sorted(stored) == [10.0, 20.0] and abs(stored[20.0]["scores"][0] - 0.2) < 1e-6 and stored[10.0]["face"] == 0.25
    assert abs(stored[20.0]["pref"] - 2.0) < 1e-6
    assert backend.stored_frames("7", 130) == {}  # another file under the same scene
    frames = engine.analyse(None, lambda t: b"x", 100, times=[10.0, 20.0, 30.0], known=stored)
    assert scored == [10.0, 20.0, 30.0] and [f["t"] for f in frames] == [10.0, 20.0, 30.0]
    assert frames[2]["value"] > frames[0]["value"]


def test_a_choice_is_logged_with_what_was_shown(backend, monkeypatch):
    picks = [{"t": 10.0, "score": 1.0, "face": 0.1, "stats": []}, {"t": 20.0, "score": 0.9, "face": 0.2, "stats": []}]
    monkeypatch.setattr(backend, "cached_picks", lambda scene_id: {"duration": 100.0, "picks": picks})
    monkeypatch.setattr(backend, "stored_frames", lambda scene_id, duration: {20.0: {"pref": 0.5}})
    monkeypatch.setattr(backend, "set_cover_at", lambda scene_id, t, server, how, enhance=False: {"t": t})
    assert backend.set_cover({"scene_id": "7", "t": 20.0}, {}) == {"t": 20.0}
    with backend.contextlib.closing(backend.cache()) as connection:
        (shown, rank, model), = connection.execute("SELECT shown, chosen_rank, model FROM choices").fetchall()
    shown = backend.json.loads(shown)
    assert rank == 2 and model == backend.PICKS_KEY
    assert [s["t"] for s in shown] == [10.0, 20.0] and shown[0]["pref"] is None and shown[1]["pref"] == 0.5


def test_a_failing_log_still_sets_the_cover(backend, monkeypatch):
    monkeypatch.setattr(backend, "cached_picks", lambda scene_id: 1 / 0)
    monkeypatch.setattr(backend, "set_cover_at", lambda scene_id, t, server, how, enhance=False: {"t": t})
    assert backend.set_cover({"scene_id": "7", "t": 20.0}, {}) == {"t": 20.0}


def test_review_lists_each_scene_once_newest_first(backend):
    with backend.contextlib.closing(backend.cache()) as connection, connection:
        for scene, t, backup, how in (("1", 10, None, "missing"), ("2", 20, "2.jpg", "default"), ("1", 30, "1.jpg", "chosen")):
            connection.execute("INSERT INTO covers (scene_id, time_s, backup, how, set_at) VALUES (?, ?, ?, ?, ?)", (scene, t, backup, how, "2026-12-07T00:00:00Z"))
    everything = backend.changes({"kind": "all"})
    assert everything["total"] == 2 and [(i["scene_id"], i["t"], i["how"]) for i in everything["items"]] == [("1", 30, "chosen"), ("2", 20, "default")]
    assert [(i["restorable"], i["changes"]) for i in everything["items"]] == [(False, 2), (True, 1)]  # scene 1 had no cover before Auto Cover
    # by how Auto Cover first changed it: scene 1 was a missing cover, re-picked later
    assert [i["scene_id"] for i in backend.changes({"kind": "bulk"})["items"]] == ["1", "2"]
    assert backend.changes({"kind": "chosen"})["items"] == []


def test_the_review_restores_the_cover_from_before_auto_cover(backend, monkeypatch):
    import os
    os.makedirs(backend.BACKUP_DIR, exist_ok=True)
    for name in ("first.jpg", "second.jpg"):
        with open(os.path.join(backend.BACKUP_DIR, name), "wb") as out:
            out.write(name.encode())
    with backend.contextlib.closing(backend.cache()) as connection, connection:
        for backup in ("first.jpg", "second.jpg"):
            connection.execute("INSERT INTO covers (scene_id, time_s, backup, how, set_at) VALUES ('5', 1, ?, 'chosen', 'x')", (backup,))
    put = []
    monkeypatch.setattr(backend, "put_cover", lambda scene_id, image, server: put.append(image))
    assert backend.old_cover({"scene_id": "5"})["image"].endswith("Zmlyc3QuanBn")  # base64 of first.jpg
    backend.restore({"scene_id": "5", "original": True}, {})
    assert put == [b"first.jpg"] and backend.changes({})["total"] == 0


def test_looks_good_logs_the_first_suggestion_and_leaves_the_to_review_list(backend, monkeypatch):
    picks = [{"t": 10.0, "score": 1.0, "face": 0.1, "stats": []}, {"t": 20.0, "score": 0.9, "face": 0.2, "stats": []}]
    monkeypatch.setattr(backend, "cached_picks", lambda scene_id: {"duration": 100.0, "picks": picks})
    monkeypatch.setattr(backend, "stored_frames", lambda scene_id, duration: {})
    with backend.contextlib.closing(backend.cache()) as connection, connection:
        for scene in ("1", "2"):
            connection.execute("INSERT INTO covers (scene_id, time_s, backup, how, set_at) VALUES (?, 10, 'b', 'default', '2026-12-07T00:00:00Z')", (scene,))
    assert backend.OPERATIONS["keep"]({"scene_id": "1"}, {})["verdict"] == "kept"
    with backend.contextlib.closing(backend.cache()) as connection:
        assert connection.execute("SELECT scene_id, chosen_rank, source FROM choices").fetchall() == [("1", 1, "kept")]
    assert [i["scene_id"] for i in backend.changes({"kind": "bulk", "todo": True})["items"]] == ["2"]
    # a cover chosen since (the second suggestion, finished 0.5 s away) is the one kept
    with backend.contextlib.closing(backend.cache()) as connection, connection:
        connection.execute("INSERT INTO covers (scene_id, time_s, backup, how, set_at) VALUES ('2', 19.5, 'c', 'chosen', '2026-12-07T00:00:01Z')")
    backend.keep({"scene_id": "2"})
    with backend.contextlib.closing(backend.cache()) as connection:
        assert connection.execute("SELECT chosen_t, chosen_rank FROM choices WHERE scene_id = '2'").fetchall() == [(20.0, 2)]
    assert {i["scene_id"]: i["verdict"] for i in backend.changes({"kind": "bulk"})["items"]} == {"1": "kept", "2": "kept"}


def test_picking_on_the_review_page_logs_it_and_keeps_it_under_set_automatically(backend, monkeypatch):
    picks = [{"t": 10.0, "score": 1.0, "face": 0.1, "stats": []}, {"t": 20.0, "score": 0.9, "face": 0.2, "stats": []}]
    monkeypatch.setattr(backend, "cached_picks", lambda scene_id: {"duration": 100.0, "picks": picks})
    monkeypatch.setattr(backend, "stored_frames", lambda scene_id, duration: {})
    monkeypatch.setattr(backend, "cover_image", lambda scene_id, t, server, keep=False, enhance=False: (b"jpg", t))
    monkeypatch.setattr(backend, "backup_cover", lambda scene_id, server: "old.jpg")
    monkeypatch.setattr(backend, "put_cover", lambda scene_id, image, server: None)
    with backend.contextlib.closing(backend.cache()) as connection, connection:
        connection.execute("INSERT INTO covers (scene_id, time_s, backup, how, set_at) VALUES ('3', 10, 'b', 'default', '2026-12-07T00:00:00Z')")
    backend.set_cover({"scene_id": "3", "t": 20.0, "review": True}, {})
    with backend.contextlib.closing(backend.cache()) as connection:
        assert connection.execute("SELECT chosen_rank, source FROM choices").fetchall() == [(2, "review")]
    (item,) = backend.changes({"kind": "bulk"})["items"]
    assert (item["t"], item["verdict"], item["changes"], item["how"], item["origin"]) == (20.0, "picked", 2, "chosen", "default")
    assert backend.changes({"kind": "bulk", "todo": True})["total"] == 0
    # a cover set again after the review needs reviewing again
    with backend.contextlib.closing(backend.cache()) as connection, connection:
        connection.execute("INSERT INTO covers (scene_id, time_s, backup, how, set_at) VALUES ('3', 30, 'c', 'default', '2999-01-01T00:00:00Z')")
    assert backend.changes({"kind": "bulk", "todo": True})["total"] == 1


def test_a_restore_from_the_review_page_is_kept_as_its_verdict(backend, monkeypatch):
    import os
    os.makedirs(backend.BACKUP_DIR, exist_ok=True)
    with open(os.path.join(backend.BACKUP_DIR, "b.jpg"), "wb") as out:
        out.write(b"jpeg")
    monkeypatch.setattr(backend, "put_cover", lambda scene_id, image, server: None)
    with backend.contextlib.closing(backend.cache()) as connection, connection:
        connection.execute("INSERT INTO covers (scene_id, time_s, backup, how, set_at) VALUES ('5', 1, 'b.jpg', 'default', 'x')")
    backend.restore({"scene_id": "5", "original": True}, {})
    with backend.contextlib.closing(backend.cache()) as connection:
        assert connection.execute("SELECT scene_id, verdict FROM reviews").fetchall() == [("5", "restored")]


def test_choices_logged_before_the_source_column_still_load(backend):
    import os
    import sqlite3
    os.makedirs(backend.DATA_DIR, exist_ok=True)
    with backend.contextlib.closing(sqlite3.connect(backend.CACHE_PATH)) as connection, connection:
        connection.execute(
            "CREATE TABLE choices (id INTEGER PRIMARY KEY AUTOINCREMENT, scene_id TEXT NOT NULL, model TEXT NOT NULL,"
            " shown TEXT NOT NULL, chosen_t REAL NOT NULL, chosen_rank INTEGER, chosen_at TEXT NOT NULL)"
        )
        connection.execute("INSERT INTO choices (scene_id, model, shown, chosen_t, chosen_rank, chosen_at) VALUES ('1', 'm', '[]', 1, 2, 'x')")
    with backend.contextlib.closing(backend.cache()) as connection:
        assert connection.execute("SELECT chosen_rank, source FROM choices").fetchall() == [(2, None)]


def test_the_old_cover_comes_from_the_first_backup(backend):
    import os
    os.makedirs(backend.BACKUP_DIR, exist_ok=True)
    with open(os.path.join(backend.BACKUP_DIR, "b.jpg"), "wb") as out:
        out.write(b"jpeg")
    with backend.contextlib.closing(backend.cache()) as connection, connection:
        connection.execute("INSERT INTO covers (scene_id, time_s, backup, how, set_at) VALUES ('5', 1, 'b.jpg', 'default', 'x')")
        connection.execute("INSERT INTO covers (scene_id, time_s, backup, how, set_at) VALUES ('6', 1, NULL, 'missing', 'x')")
    assert backend.old_cover({"scene_id": "5"})["image"] == "data:image/jpeg;base64,anBlZw=="
    assert backend.old_cover({"scene_id": "6"})["image"] is None


# ── enhance ──


def test_enhance_is_not_part_of_the_main_download(backend):
    assert backend.ENHANCE not in backend.FILES
    files, state, lock = backend.kit("enhance")
    assert files == (backend.ENHANCE,) and state != backend.STATE_PATH and lock != backend.LOCK_PATH


def test_enhance_starts_its_own_download_and_set_waits(backend, monkeypatch):
    started = []
    monkeypatch.setattr(backend, "detached", lambda arguments, stdin=None: started.append(arguments))
    monkeypatch.setattr(backend, "platform_key", lambda: "linux-x64-glibc")
    monkeypatch.setattr(backend, "scene_info", lambda scene_id, server: ("/v.mp4", 100.0, "ffmpeg", {}))
    answer = backend.set_cover({"scene_id": "7", "t": 12.0, "enhance": True}, {})
    assert answer["downloading"] and answer["total"] == backend.ENHANCE["size"]
    assert started == [["download", "enhance"]]
    assert not backend.status()["downloading"]  # the main kit is untouched


def test_enhanced_covers_are_kept_apart(backend):
    assert backend.graded_path("7", 12.0) != backend.graded_path("7", 12.0, enhance=True)


def test_enhance_feeds_half_size_and_back(backend):
    seen = {}

    class Session:
        def run(self, feed, outputs):
            seen.update({name: shape for name, (_, shape, _) in feed.items()})
            return {"image": b"\0" * outputs["image"][0]}

    out = backend.cover_grade.enhance(Session(), b"\0" * (721 * 1280 * 3), 1280, 721)
    assert len(out) == 721 * 1280 * 3
    assert seen == {"frame": (721, 1280, 3), "half_y": (360, 721), "half_x": (640, 1280), "down_y": (721, 1440), "down_x": (1280, 2560)}


# ── spread suggestions ──


def test_suggestions_after_the_first_are_spread_over_the_scene(backend):
    engine = backend.cover_engine
    # a strong cluster around 15 min of a 30-min scene, weaker frames elsewhere
    frames = [{"t": float(t), "value": 0.0, "face": 0.0} for t in range(0, 1800, 10)]
    for f in frames:
        if 900 <= f["t"] <= 1020:
            f["value"] = 2.0 - abs(f["t"] - 950) / 100
        elif f["t"] in (100.0, 400.0, 1300.0, 1600.0):
            f["value"] = 1.0
    picks = engine.ranked(frames)
    assert picks[0]["t"] == 950.0  # the pick itself is unchanged
    times = [p["t"] for p in picks]
    assert len(picks) == 5
    assert all(abs(a - b) >= 179 for i, a in enumerate(times) for b in times[i + 1 :])


def test_without_preference_the_first_suggestion_is_the_face_rule(backend):
    engine = backend.cover_engine
    frames = [{"t": float(t), "value": (t % 70) / 70, "face": (t % 30) / 30} for t in range(0, 600, 10)]
    values = [f["value"] for f in frames]
    old = sorted((frames[i] for i in engine.candidates(frames, values)), key=lambda f: -(f["value"] + f["face"]))
    assert engine.ranked(frames)[0] is old[0]


def test_the_pick_is_the_most_preferred_of_the_top_candidates(backend):
    engine = backend.cover_engine
    # cover score falls with t; candidates (20 s apart) by cover score: 0, 20, 40, 60, 80, ...
    frames = [{"t": float(t), "value": 1 - t / 1000, "face": 0.0, "pref": 0.0} for t in range(0, 600, 10)]
    by_t = {f["t"]: f for f in frames}
    by_t[60.0]["pref"] = 5.0  # 4th candidate: within RERANK, so it wins
    by_t[80.0]["pref"] = 50.0  # 5th candidate: outside RERANK, ignored
    picks = engine.ranked(frames)
    assert picks[0]["t"] == 60.0 and 80.0 != picks[0]["t"]
    assert picks[1]["t"] != 60.0 and len(picks) == 5  # the rest still follow the old order, without repeating the pick
    by_t[60.0]["pref"] = 0.0  # equal preference: the cover score decides
    assert engine.ranked(frames)[0]["t"] == 0.0


def test_a_pick_without_a_face_gives_way_to_a_top_candidate_with_one(backend):
    engine = backend.cover_engine
    # candidates by cover score: 0, 20, 40, 60, 80, 100, 120, ...
    frames = [{"t": float(t), "value": 1 - t / 1000, "face": 0.0, "pref": 0.0} for t in range(0, 600, 10)]
    by_t = {f["t"]: f for f in frames}
    by_t[0.0]["pref"] = 5.0  # the preferred pick, but its face is cut off
    by_t[100.0]["face"] = 0.5  # 6th candidate, a clear face: it takes over
    by_t[120.0]["face"] = 0.9  # 7th: outside the pool
    assert engine.ranked(frames)[0]["t"] == 100.0
    by_t[100.0]["face"] = 0.3  # not clear enough: the pick stays
    assert engine.ranked(frames)[0]["t"] == 0.0
    by_t[100.0]["face"] = 0.5
    by_t[0.0]["face"] = 0.1  # the pick has a face after all: it stays
    assert engine.ranked(frames)[0]["t"] == 0.0


def test_short_scenes_still_get_five(backend):
    frames = [{"t": float(t), "value": t / 100, "face": 0.0} for t in range(0, 130, 10)]
    picks = backend.cover_engine.ranked(frames)
    assert len(picks) == 5 and len({p["t"] for p in picks}) == 5


def test_the_cover_is_finished_from_the_frame_that_was_scored(backend, monkeypatch):
    # a file whose seek to t lands on a later keyframe: the burst around the
    # true t shows another shot, so the scored frame itself is the centre
    monkeypatch.setattr(backend, "rgb_at", lambda ffmpeg, path, t, height: (2, 1, b"scored"))
    monkeypatch.setattr(backend, "burst_at", lambda ffmpeg, path, t, height: (t - 1.5, 2, 1, [b"other"] * 13))
    monkeypatch.setattr(backend, "session", lambda settings, entry=None: None)
    seen = {}

    def sharpest(session, frames, w, h, centre):
        seen.update(frames=frames, centre=centre)
        return centre, 1.0, b"person"

    monkeypatch.setattr(backend.cover_grade, "sharpest_frame", sharpest)
    used, gain, w, h, rgb, person = backend.finish_frame("9", 440.0, "x", "ffmpeg", {})
    assert seen["frames"][seen["centre"]] == b"scored" and len(seen["frames"]) == 14
    assert (used, rgb) == (440.0, b"scored")
