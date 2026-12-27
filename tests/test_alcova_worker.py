"""The Alcova worker: its messages, and that it hands over the plugin's own markers."""

import importlib.util
import json
import shutil
import subprocess
import sys
import tomllib
import zipfile
from hashlib import sha256
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("alcova_worker", ROOT / "auto-seek" / "alcova" / "worker.py")
worker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)


@pytest.fixture
def seek(tmp_path):
    kept = sys.modules.pop("auto_seek", None)
    try:
        module = worker.load(str(tmp_path / "store"))
        assert str(tmp_path / "store") in module.DATA_DIR, "its files belong in the plugin's store"
        yield module
    finally:
        sys.modules.pop("auto_seek", None)
        if kept is not None:
            sys.modules["auto_seek"] = kept


def frames(seek, act, start, end, length, score=95):
    out = []
    for t in seek.timeline_grid(length, worker.SPACING_S):
        row = [0] * len(seek.ACTS)
        if start <= t < end:
            row[seek.ACTS.index(act)] = score
        out.append([t, row])
    return out


def test_a_marker_becomes_a_moment_with_the_tag_name_as_its_label(seek):
    rows = frames(seek, "cowgirl", 100, 300, 600)
    (plan,) = seek.propose_markers(rows, 600, 10, {}, 0.8)
    assert (plan["lo"], plan["grid"]) == (90, 100)
    (found,) = worker.moments(seek, rows, 600, {("cowgirl", 100): 93.75})
    assert found == {"label": seek.tag_names("cowgirl")[0], "start": 93.75, "end": 300, "sure": 0.95}


def test_a_likely_build_up_is_shown_but_not_sure(seek):
    rows = frames(seek, "facial", 200, 240, 600)
    for t, row in rows:
        if t >= 560:
            row[seek.ACTS.index("facial")] = 95
    found = worker.moments(seek, rows, 600, {})
    assert [m["sure"] < 0.5 for m in found] == [True, False]


def test_tracks_show_each_act_once_with_its_scores_and_start(seek):
    rows = frames(seek, "cowgirl", 100, 300, 596.4)
    for t, row in rows:
        if t < 60:
            row[seek.ACTS.index("kissing")] = 90
    del rows[5]  # a blank frame
    got = worker.tracks(seek, rows, 596.4, {("cowgirl", 100): 93.75})
    by = {r["label"]: r for r in got["rows"]}
    kissing, cowgirl = by[seek.tag_names("kissing")[0]], by[seek.tag_names("cowgirl")[0]]
    assert (got["spacing"], len(by)) == (10, 2), "acts that never show have no row"
    assert (cowgirl["blocks"], cowgirl["first"], cowgirl["start"]) == ([[100, 300]], 93.75, True)
    assert (kissing["first"], kissing["start"], kissing["scores"][4:7]) == (0, False, [90, -1, 0])
    assert len(cowgirl["scores"]) == len(seek.timeline_grid(596.4, 10))


def test_the_scan_shows_what_it_has_and_ends_the_same(seek, monkeypatch):
    """Scored as it goes, a frame waits for the one after it. The result is the
    same as when all are scored at the end."""

    class Session:
        def score_embedding(self, pixels, extra):
            return None, None, [float(pixels[0]), 1.0]

    class Head:
        def scores(self, rows):
            return [[row[0] / 1000, row[2] / 1000] for row in rows]

    monkeypatch.setattr(worker, "cut", lambda seek, ffmpeg, path, times, check: ((t, None if t == 50 else bytes([int(t / 10) + 1])) for t in times))
    monkeypatch.setattr(seek, "blank", lambda pixels: False)
    monkeypatch.setattr(seek, "head_scorer", lambda: Head())
    monkeypatch.setattr(seek, "head_classes", lambda: ["a", "b"])
    monkeypatch.setattr(seek, "all_acts", lambda acts, names: [acts[0]] * len(seek.ACTS))
    ends = []
    for every in (0, 1e9):
        monkeypatch.setattr(worker, "LIVE_S", every)
        heard = []
        ends.append(worker.scan(seek, Session(), "", "", 300, lambda: None, lambda done, frames: heard.append((done, len(frames)))))
        assert heard[-1][0] == 1 and [n for _, n in heard] == sorted(n for _, n in heard)
        assert (heard[10][1] > 5) == (every == 0)
    assert ends[0] == ends[1] and ends[0][1] == 1


def test_what_it_has_so_far_ends_where_it_looked(seek):
    rows = [f for f in frames(seek, "cowgirl", 100, 300, 600) if f[0] < 200]
    got = worker.tracks(seek, rows, 600, {}, 200)
    (row,) = got["rows"]
    assert got["upto"] == 200 and len(row["scores"]) == 20 and row["blocks"] == [[100, 200]]
    assert row["color"] == seek.ACT_INFO["cowgirl"]["colour"]
    assert "upto" not in worker.tracks(seek, rows, 600, {})


def test_every_row_has_a_name_of_its_own(seek):
    names = [seek.tag_names(a)[0] for a in seek.SHOWN_ACTS[1:] if a not in seek.DROPPED]
    assert len(names) == len(set(names)) <= 60


def test_nothing_ends_after_the_video(seek):
    found = worker.moments(seek, frames(seek, "missionary", 500, 700, 596.4), 596.4, {})
    assert all(0 <= m["start"] <= 596.4 and m.get("end", 0) <= 596.4 for m in found) and found


def test_frames_come_in_order_and_a_cancel_stops_cutting(seek, monkeypatch):
    asked = []
    monkeypatch.setattr(seek, "grab_frames", lambda ffmpeg, path, times: asked.append(times) or [str(t).encode() for t in times])
    times = [float(t) for t in range(0, 1000, 10)]
    assert [t for t, _ in worker.cut(seek, "ffmpeg", "v", times, lambda: None)] == times
    asked.clear()

    def stop():
        raise worker.Cancelled

    with pytest.raises(worker.Cancelled):
        list(worker.cut(seek, "ffmpeg", "v", times, stop))
    assert len(asked) <= 2 * seek.FFMPEG_SLOTS + 1, "it cuts only a little ahead"


def test_narrowing_halves_the_gap_twice_and_skips_blank_frames(seek, monkeypatch):
    monkeypatch.setattr(seek, "grab_frames", lambda ffmpeg, path, times: [None if t == 95 else str(t).encode() for t in times])
    monkeypatch.setattr(seek, "blank", lambda pixels: False)

    class Session:
        def score(self, pixels, features):
            row = [0.0] * len(seek.MODEL_ACTS)
            row[seek.MODEL_ACTS.index("cowgirl")] = 1.0 if float(pixels) >= 193 else 0.0
            return 0, row

    got = worker.narrow(seek, Session(), "ffmpeg", "v", 600, [("cowgirl", 190, 200), ("cowgirl", 90, 100)], lambda: None)
    assert got == {("cowgirl", 200): 195.0, ("cowgirl", 100): 100}


def talk(*messages):
    text = "".join(json.dumps(m) + "\n" for m in messages)
    run = subprocess.run([sys.executable, str(ROOT / "auto-seek" / "alcova" / "worker.py")], input=text, capture_output=True, text=True, timeout=30, check=True)
    return [json.loads(line) for line in run.stdout.splitlines()]


def test_it_says_it_is_ready_and_answers_every_job(tmp_path):
    job = {"type": "start", "job": "a", "input": {"kind": "moments", "video": "/none.mp4", "length": 1.5, "store": str(tmp_path), "out": str(tmp_path)}, "settings": {}}
    broken = {"type": "start", "job": "b", "input": {}, "settings": {}}
    said = talk(job, broken)
    assert said[0] == {"type": "ready", "protocol": 1}
    assert said[1] == {"type": "result", "job": "a", "moments": []}
    assert (said[2]["type"], said[2]["job"]) == ("error", "b")


def test_the_package_holds_all_it_needs(tmp_path):
    subprocess.run([sys.executable, str(ROOT / "scripts" / "build_alcova.py"), str(tmp_path)], check=True)
    out = tmp_path / "auto-seek-alcova.zip"
    with zipfile.ZipFile(out) as z:
        assert sorted(z.namelist()) == ["auto-seek/" + n for n in ("LICENSE", "auto_seek.py", "gpu.py", "ort_api.py", "plugin.toml", "run", "run.py", "setup.py", "setup.sh", "worker.py")]
        assert all(z.getinfo(f"auto-seek/{n}").external_attr >> 16 & 0o111 for n in ("run", "setup.sh")), "both can be started"
        manifest = tomllib.loads(z.read("auto-seek/plugin.toml").decode())
    assert (manifest["adds"], manifest["reads"], manifest["command"]) == (["moments"], ["scene.video"], "run")
    assert manifest["help"].keys() == manifest["settings"].keys()
    # The list says what the package says, and names this release's own file.
    listed = tomllib.loads((tmp_path / "auto-seek-alcova.toml").read_text("utf-8"))
    (entry,) = listed["plugin"]
    assert listed["source"] == 1 and entry["needs"] == manifest["protocol"]
    assert {k: v for k, v in entry.items() if k in manifest} == {k: manifest[k] for k in ("id", "name", "version", "adds", "reads", "store", "sites", "gpu")}
    assert entry["sha256"] == sha256(out.read_bytes()).hexdigest()
    assert entry["file"].endswith(f"/releases/download/auto-seek-v{manifest['version']}/auto-seek-alcova.zip")


def test_both_plugins_are_released_with_one_version():
    released = json.loads((ROOT / ".release-please-manifest.json").read_text("utf-8"))["auto-seek"]
    config = json.loads((ROOT / "release-please-config.json").read_text("utf-8"))["packages"]["auto-seek"]
    for file in ("auto-seek.yml", "alcova/plugin.toml"):
        assert file in [f["path"] for f in config["extra-files"]]
        (line,) = [x for x in (ROOT / "auto-seek" / file).read_text("utf-8").splitlines() if "x-release-please-version" in x]
        assert released in line, f"{file} has another version than the last release"


@pytest.mark.skipif(sys.platform == "win32", reason="run is a shell script")
def test_without_an_environment_it_still_knows_its_python(tmp_path):
    """Alcova clears the environment, and the model is fetched by a second Python."""
    run = tmp_path / "run"
    run.write_bytes((ROOT / "auto-seek" / "alcova" / "run").read_bytes())
    run.chmod(0o755)
    (tmp_path / "worker.py").write_text("import sys\nprint(sys.executable)\n")
    said = subprocess.run([str(run)], env={}, capture_output=True, text=True, timeout=30, check=True).stdout.strip()
    assert Path(said).is_file()


def test_the_start_for_windows_runs_the_same_program(tmp_path):
    (tmp_path / "run.py").write_bytes((ROOT / "auto-seek" / "alcova" / "run.py").read_bytes())
    (tmp_path / "worker.py").write_text("import os\nprint(__name__, os.path.basename(__file__))\n")
    said = subprocess.run([sys.executable, str(tmp_path / "run.py")], capture_output=True, text=True, timeout=30, check=True).stdout
    assert said.split() == ["__main__", "worker.py"]


def test_the_scene_gets_the_tags_that_reach_their_bar(seek, monkeypatch):
    masks, given = [], []

    class Frames:
        def __init__(self, session, ffmpeg, path, length, embed, mask):
            masks.append((embed, mask))

    class Head:
        def scores(self, rows):
            return [[0.4, 0.9, 0.99]]

    info = {"tags": ["Office", "Classroom", "Unchecked"], "bars": {"Office": {"bar": 0.5}, "Classroom": {"bar": 0.5}}, "mask": {"top": 0.1}}
    monkeypatch.setattr(seek, "scene_info", lambda: info)
    monkeypatch.setattr(seek, "Frames", Frames)
    monkeypatch.setattr(seek, "scene_features", lambda frames, length, first: given.append((length, first)) or [0.0])
    monkeypatch.setattr(seek, "scene_scorer", lambda: Head())
    look = lambda check=lambda: None: worker.scene_tags(seek, None, "ffmpeg", "v.mp4", 600.0, 90.0, check)
    assert look() == [{"label": "Classroom"}]
    assert (masks, given) == ([(True, {"top": 0.1})], [(600.0, 90.0)])

    # They are extra: without them the job goes on. A cancel still ends it.
    monkeypatch.setattr(seek, "scene_scorer", lambda: 1 / 0)
    assert look() == []

    def stop():
        raise worker.Cancelled

    with pytest.raises(worker.Cancelled):
        look(stop)


def test_where_clothes_are_seen_becomes_rows_of_the_timeline(seek, monkeypatch):
    monkeypatch.setitem(seek.MODEL, "strip", {"path": "s", "classes": {"path": "c"}})
    monkeypatch.setattr(seek, "strip_ready", lambda: True)
    monkeypatch.setattr(seek, "strip_info", lambda: {"tags": ["Hat", "Boots", "Kissing"], "bars": {"Hat": {"bar": 0.5}, "Boots": {"bar": 0.8}, "Kissing": {"bar": 0.1}}})
    monkeypatch.setattr(seek, "strip_scores", lambda rows: [[row[0], row[1], 99] for row in rows])
    # Unread frames, and one below the bar, leave a gap. The last ends with the video.
    seen = {0.0: [50, 79], 10.0: [90, 80], 20.0: None, 30.0: [60, 0], 40.0: [49, 0], 50.0: [70, 0]}
    rows = worker.seen_here(seek, seen, 55.0, {"Kissing"}, 9)
    assert rows == [
        {"label": "Hat", "blocks": [[0.0, 20.0], [30.0, 40.0], [50.0, 55.0]], "detail": True},
        {"label": "Boots", "blocks": [[10.0, 20.0]], "detail": True},
    ]
    assert [r["label"] for r in worker.seen_here(seek, seen, 55.0, {"Kissing"}, 1)] == ["Hat"], "the ones seen longest"
    monkeypatch.setattr(seek, "strip_scores", lambda rows: 1 / 0)
    assert worker.seen_here(seek, seen, 55.0, set(), 9) == [], "they are extra"
    monkeypatch.setattr(seek, "strip_ready", lambda: False)
    assert worker.seen_here(seek, seen, 55.0, set(), 9) == []


def test_a_moment_says_what_kind_it_is_only_if_asked(seek):
    kid, parent = next((k, p) for p, kids in seek.SUBACTS.items() for k in kids if seek.ACT_INFO[k]["use"] == "marker" and not seek.ACT_INFO[k].get("split"))
    rows = frames(seek, parent, 100, 300, 600)
    for t, row in rows:
        if 100 <= t < 300:
            row[seek.ACTS.index(kid)] = 95
    (plain,) = worker.moments(seek, rows, 600, {})
    (told,) = worker.moments(seek, rows, 600, {}, True)
    assert "more" not in plain and told == {**plain, "more": [seek.tag_names(kid)[0]]}


def test_threads_follow_the_processor_unless_someone_chose():
    assert [worker.threads({}, n) for n in (1, 4, 8, 16, 64)] == [1, 1, 2, 4, 4]
    assert [worker.threads({"threads": n}, 8) for n in (0, 3, 99, "x")] == [2, 3, 16, 2]


def test_it_uses_its_own_ffmpeg_only_where_there_is_no_other(seek, tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "HERE", str(tmp_path))
    monkeypatch.setattr(seek.shutil, "which", lambda name: None)
    with pytest.raises(ValueError, match="ffmpeg was not found"):
        worker.find_ffmpeg(seek, {})
    own = tmp_path.joinpath("venv", *(("Scripts", "ffmpeg.exe") if sys.platform == "win32" else ("bin", "ffmpeg")))
    own.parent.mkdir(parents=True)
    own.write_text("")
    assert worker.find_ffmpeg(seek, {}) == str(own)
    monkeypatch.setattr(seek.shutil, "which", lambda name: sys.executable)
    assert worker.find_ffmpeg(seek, {}) == sys.executable
    assert worker.find_ffmpeg(seek, {"ffmpeg": "/chosen/ffmpeg"}) == "/chosen/ffmpeg"


class Scores:
    def __init__(self, name, fails_after=None):
        self.name, self.left = name, fails_after

    def score(self, *_):
        if self.left == 0:
            raise RuntimeError("out of memory")
        self.left = None if self.left is None else self.left - 1
        return self.name

    score_embedding = score


@pytest.fixture
def gpu(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "auto-seek" / "alcova"))
    monkeypatch.setattr(worker, "_card", {})
    monkeypatch.setattr(worker.importlib.util, "find_spec", lambda name: name == "onnxruntime")
    import gpu

    return gpu


def test_a_card_that_fills_up_leaves_the_rest_to_the_processor(seek, gpu, monkeypatch):
    fetched, loaded = [], []
    monkeypatch.setattr(seek, "file_ready", lambda entry, verified: verified.get(entry["path"]) == entry["sha256"])
    monkeypatch.setattr(seek, "fetch", lambda entry, progress: fetched.append(entry["path"]))
    monkeypatch.setattr(seek, "write_json", lambda path, value: None)
    monkeypatch.setattr(gpu, "Session", lambda path: loaded.append(path) or Scores("card", fails_after=2))
    first = worker.on_card(seek, {"model": "Accurate"}, Scores("processor"), lambda *_: None)
    assert [first.score_embedding(), first.score(), first.score(), first.score()] == ["card", "card", "processor", "processor"]
    assert fetched == [gpu.MODELS["accurate"]["path"]]
    # The next video tries the card again.
    assert worker.on_card(seek, {"model": "Accurate"}, Scores("processor"), lambda *_: None).score() == "card"
    assert len(loaded) == 2


def test_no_card_or_no_file_never_fails_a_job(seek, gpu, monkeypatch):
    processor = Scores("processor")

    def missing(*_):
        raise OSError("404")

    monkeypatch.setattr(seek, "fetch", missing)
    assert worker.on_card(seek, {}, processor, lambda *_: None) is processor
    assert worker.on_card(seek, {"graphics_card": False}, processor, lambda *_: None) is processor
    monkeypatch.setattr(worker.importlib.util, "find_spec", lambda name: None)
    assert worker.on_card(seek, {}, processor, lambda *_: None) is processor


def test_every_model_on_offer_is_known(seek, gpu):
    manifest = tomllib.loads((ROOT / "auto-seek" / "alcova" / "plugin.toml").read_text(encoding="utf-8"))
    offered = [worker.size_of({"model": name}) for name in manifest["choices"]["model"]]
    assert offered == ["fast", "accurate", "large"] and set(offered) == seek.MODELS.keys() == gpu.MODELS.keys()
    assert manifest["settings"]["model"] in manifest["choices"]["model"]
    assert worker.size_of({}) == "fast"


def test_how_closely_it_looks_is_a_choice_the_head_can_use(seek):
    manifest = tomllib.loads((ROOT / "auto-seek" / "alcova" / "plugin.toml").read_text())
    offered = [worker.spacing_of({"look_every": choice}) for choice in manifest["choices"]["look_every"]]
    assert offered == [10, 5, 2, 1] and all(seek.HEAD_S % s == 0 for s in offered)
    assert [worker.spacing_of({"look_every": v}) for v in (None, "", "3 seconds", "often", manifest["settings"]["look_every"])] == [10] * 5


def test_looking_closely_scores_each_frame_with_those_ten_seconds_away(seek, monkeypatch):
    class Session:
        def score_embedding(self, pixels, extra):
            return None, None, [float(int.from_bytes(pixels, "big"))]

    seen = []

    class Head:
        def scores(self, rows):
            seen.extend(rows)
            return [[0.5]] * len(rows)

    monkeypatch.setattr(worker, "read", lambda seek, ffmpeg, path, times, spacing, check: ((t, int(t).to_bytes(2, "big")) for t in times))
    monkeypatch.setattr(seek, "blank", lambda pixels: False)
    monkeypatch.setattr(seek, "head_scorer", lambda: Head())
    monkeypatch.setattr(seek, "head_classes", lambda: ["a"])
    monkeypatch.setattr(seek, "all_acts", lambda acts, names: [acts[0]] * len(seek.ACTS))
    for every in (0, 1e9):  # shown as it goes, or only at the end
        seen.clear()
        monkeypatch.setattr(worker, "LIVE_S", every)
        frames, _ = worker.scan(seek, Session(), "", "", 61, lambda: None, lambda done, frames: None, None, 2.0)
        assert [t for t, _ in frames] == [float(t) for t in range(0, 60, 2)]
        assert [row[0] for row in seen] == [t for t, _ in frames]
        for t, mean in seen:
            before, after = t - 10 if t >= 10 else t, t + 10 if t + 10 < 60 else t
            assert mean == pytest.approx((before + t + after) / 3)


@pytest.fixture
def video(tmp_path):
    """Three seconds more than a minute, each frame of its own brightness,
    with key frames far apart."""
    path = tmp_path / "v.mp4"
    if not (ffmpeg := shutil.which("ffmpeg")):
        pytest.skip("needs ffmpeg")
    source = "testsrc2=size=320x240:rate=24000/1001:duration=63"
    subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", source, "-c:v", "mpeg4", "-g", "120", str(path)], check=True)
    return ffmpeg, str(path)


@pytest.mark.parametrize(("spacing", "card"), [(1.0, False), (2.0, False), (2.0, True)])
def test_reading_on_gives_the_very_same_frames(seek, video, spacing, card):
    """`card`: where there is none the reader for it goes on without."""
    ffmpeg, path = video
    times = seek.timeline_grid(66, spacing)  # the last ones are after the end
    one_by_one = [f for t in times for f in seek.grab_frames(ffmpeg, path, [t])]
    got = list(worker.Pieces(seek, ffmpeg, path, times, spacing, 2, card).read(lambda: None))
    assert [t for t, _ in got] == times
    assert [f for _, f in got] == one_by_one
    assert len({f for f in one_by_one if f}) > 60 / spacing and one_by_one[-1] is None


def test_a_stop_ends_the_readers(seek, video):
    ffmpeg, path = video
    pieces = worker.Pieces(seek, ffmpeg, path, seek.timeline_grid(63, 1.0), 1.0, 2, False)

    def stop():
        raise worker.Cancelled

    with pytest.raises(worker.Cancelled):
        list(pieces.read(stop))
    for thread in pieces._threads:
        thread.join(10)
    assert not any(t.is_alive() for t in pieces._threads) and not pieces._running


def test_a_long_timeline_keeps_to_what_alcova_takes(seek, monkeypatch):
    rows = frames(seek, "cowgirl", 100, 300, 600)
    monkeypatch.setattr(worker, "MOST_SCORES", 30)
    got = worker.tracks(seek, rows, 600, {})
    (row,) = got["rows"]
    assert (got["spacing"], len(row["scores"])) == (20, 30) and row["scores"][4:7] == [0, 95, 95]


def costs(*seconds):
    names = [(m, f"{s} second{'s' if s > 1 else ''}") for m in ("Fast", "Accurate", "Large") for s in (10, 5, 2, 1)]
    return [{"settings": {"model": m, "look_every": s}, "seconds": n} for (m, s), n in zip(names, seconds, strict=False)]


def test_it_suggests_the_largest_model_that_is_done_soon():
    # A fast card, a slower one, a processor, and one where nothing is soon.
    assert worker.suggested(costs(40, 60, 50, 60, 40, 60, 60, 80, 45, 70, 80, 92)) == 11
    assert worker.suggested(costs(40, 60, 50, 60, 40, 60, 60, 80, 90, 180, 200, 400)) == 8
    assert worker.suggested(costs(60, 119, 300, 500, 200, 400, 900, 1800)) == 1
    assert worker.suggested(costs(1500, 3000, 4000, 8000)) == 0


def test_the_try_measures_every_choice_and_never_goes_back(seek, video, gpu, monkeypatch):
    told, session = [], Scores("any")
    monkeypatch.setattr(worker, "files_ready", lambda seek, settings, check, tell: tell(0.0, "Fetching the model") or session)
    monkeypatch.setattr(worker, "on_card", lambda seek, settings, processor, tell: processor)
    monkeypatch.setattr(worker, "TRY_S", 0.2)
    monkeypatch.setattr(worker, "TRY_CLOSE_S", 0.2)
    given = {"kind": "trial", "video": video[1], "length": 63.0, "store": seek.DATA_DIR}
    got = worker.trial(given, {"model": "Large"}, lambda: None, lambda done, note: told.append((done, note)))
    offered = tomllib.loads((ROOT / "auto-seek/alcova/plugin.toml").read_text())["choices"]
    assert {(o["settings"]["model"], o["settings"]["look_every"]) for o in got["options"]} == {(m, s) for m in offered["model"] for s in offered["look_every"]}
    assert got["with"] == "the processor" and all(o["seconds"] > 0 for o in got["options"])
    assert [d for d, _ in told] == sorted(d for d, _ in told), "Alcova stops a plugin whose progress goes back"
    with pytest.raises(ValueError, match="at least a minute"):
        worker.trial({**given, "length": 30}, {}, lambda: None, lambda *_: None)


def test_a_slow_computer_is_spared_the_larger_models(seek, monkeypatch):
    monkeypatch.setattr(worker, "files_ready", lambda *_: Scores("any"))
    monkeypatch.setattr(worker, "on_card", lambda seek, settings, processor, tell: processor)
    monkeypatch.setattr(worker, "find_ffmpeg", lambda *_: "ffmpeg")
    monkeypatch.setattr(worker, "pace", lambda *a, **k: 0.5)
    got = worker.trial({"video": "x", "length": 600, "store": seek.DATA_DIR}, {}, lambda: None, lambda *_: None)
    assert {o["settings"]["model"] for o in got["options"]} == {"Fast"} and got["suggested"] == 0


def test_a_try_keeps_every_model_until_the_next_scan(seek, monkeypatch):
    monkeypatch.setattr(worker, "_card", {"models/card.onnx": object()})
    models = Path(seek.FILES_DIR) / "models"
    models.mkdir(parents=True)
    used = seek.MODEL["path"]
    for path in (used, "models/card.onnx", "models/other.onnx"):
        (Path(seek.FILES_DIR) / path).write_text("x")
    known = {used: "1", "models/card.onnx": "2", "models/other.onnx": "3"}
    seek.write_json(seek.VERIFIED_PATH, known)
    worker.tidy(seek)
    assert (models / "other.onnx").exists(), "without a try before, nothing is looked at"
    Path(seek.KEEP_PATH).touch()
    worker.tidy(seek)
    assert sorted(p.name for p in models.iterdir()) == sorted([Path(used).name, "card.onnx"])
    assert set(seek.read_json(seek.VERIFIED_PATH, {})) == {used, "models/card.onnx"} and not Path(seek.KEEP_PATH).exists()
