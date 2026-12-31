import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1] / "auto-seek" / "auto_seek.py"


@pytest.fixture
def backend(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["auto_seek.py", str(tmp_path)])
    spec = importlib.util.spec_from_file_location("auto_seek_under_test", BACKEND)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # The plugin's settings, as Stash would return them: the defaults.
    module.settings_now = lambda server: {}
    return module


def default_id(backend):
    return backend.model_id("fast", "oral")


def stash_segments(backend):
    """The rule with Stash's preview segments only (none added for length)."""
    return {**backend.RULE, "segment_s": 0}


@pytest.fixture
def server():
    files: dict[str, bytes] = {}
    ranges: list[str | None] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in files:
                self.send_error(404)
                return
            body = files[self.path]
            ranges.append(self.headers.get("Range"))
            start = (
                int(self.headers["Range"].split("=")[1].rstrip("-"))
                if self.headers.get("Range")
                else 0
            )
            self.send_response(206 if start else 200)
            self.send_header("Content-Length", str(len(body) - start))
            self.end_headers()
            self.wfile.write(body[start:])

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}", files, ranges
    httpd.shutdown()


def entry(base, files, name, body, *, sha=None):
    files[f"/{name}"] = body
    return {
        "path": f"sub/{name}",
        "url": f"{base}/{name}",
        "sha256": sha or hashlib.sha256(body).hexdigest(),
        "size": len(body),
    }


def test_download_resumes_and_verifies(backend, server):
    base, files, ranges = server
    big = os.urandom(300_000)
    backend.FILES = (
        entry(base, files, "a.bin", big),
        entry(base, files, "b.js", b"console.log(1)"),
    )
    partial = Path(backend.FILES_DIR, "sub", "a.bin.part")
    partial.parent.mkdir(parents=True)
    partial.write_bytes(big[:100_000])
    Path(backend.LOCK_PATH).write_text("1")

    backend.download()

    assert Path(backend.FILES_DIR, "sub", "a.bin").read_bytes() == big
    assert ranges[0] == "bytes=100000-"
    assert not partial.exists() and not Path(backend.LOCK_PATH).exists()
    status = backend.status()
    assert status["ready"] and not status["downloading"] and status["received"] == status["total"]


def test_download_removes_files_an_earlier_version_pinned(backend, server):
    base, files, _ = server
    backend.FILES = (entry(base, files, "new.bin", b"new model"),)
    old = Path(backend.FILES_DIR, "sub", "old.bin")
    old.parent.mkdir(parents=True)
    old.write_bytes(b"old model")
    outside = Path(backend.DATA_DIR, "cache.sqlite3")
    outside.write_bytes(b"keep")
    Path(backend.VERIFIED_PATH).write_text(
        json.dumps({"sub/old.bin": "x", "../cache.sqlite3": "y"})
    )
    Path(backend.LOCK_PATH).write_text("1")

    backend.download()

    assert not old.exists() and outside.read_bytes() == b"keep"
    assert Path(backend.FILES_DIR, "sub", "new.bin").read_bytes() == b"new model"
    assert set(json.loads(Path(backend.VERIFIED_PATH).read_text())) == {"sub/new.bin"}
    assert backend.status()["ready"]


def test_checksum_failure_is_reported_and_not_marked_ready(backend, server):
    base, files, _ = server
    backend.FILES = (entry(base, files, "a.bin", b"tampered", sha="0" * 64),)
    Path(backend.DATA_DIR).mkdir()
    Path(backend.LOCK_PATH).write_text("1")

    backend.download()

    status = backend.status()
    assert not status["ready"] and not status["downloading"]
    assert "checksum" in status["error"]
    assert not Path(backend.FILES_DIR, "sub", "a.bin").exists()
    assert not Path(backend.FILES_DIR, "sub", "a.bin.part").exists()


def test_ensure_starts_one_detached_download(backend, server, monkeypatch):
    base, files, _ = server
    backend.FILES = (entry(base, files, "a.bin", b"x" * 10),)
    started = []
    monkeypatch.setattr(
        backend.subprocess,
        "Popen",
        lambda args, **options: started.append((args, options)),
    )

    first = backend.ensure()
    second = backend.ensure()

    assert first["downloading"] and second["downloading"]
    assert len(started) == 1
    args, options = started[0]
    assert args[-2:] == [backend.PLUGIN_DIR, "download"]
    assert options.get("start_new_session") or options.get("creationflags")


def test_abandoned_lock_allows_a_new_download(backend, server, monkeypatch):
    base, files, _ = server
    backend.FILES = (entry(base, files, "a.bin", b"x" * 10),)
    Path(backend.DATA_DIR).mkdir()
    Path(backend.LOCK_PATH).write_text("1")
    old = os.path.getmtime(backend.LOCK_PATH) - backend.LOCK_STALE_SECONDS - 5
    os.utime(backend.LOCK_PATH, (old, old))
    started = []
    monkeypatch.setattr(backend.subprocess, "Popen", lambda args, **options: started.append(args))

    assert backend.ensure()["downloading"]
    assert len(started) == 1


def test_a_host_that_is_down_falls_back_to_the_next(backend, server):
    base, files, _ = server
    item = entry(base, files, "a.bin", b"runtime bytes")
    item["mirrors"] = [item["url"]]
    item["url"] = f"{base}/gone/a.bin"  # 404, as Microsoft's releases are now
    backend.FILES = (item,)
    Path(backend.DATA_DIR).mkdir()
    Path(backend.LOCK_PATH).write_text("1")

    backend.download()

    assert Path(backend.FILES_DIR, "sub", "a.bin").read_bytes() == b"runtime bytes"
    assert backend.status()["ready"]


def test_every_host_down_names_each_and_is_remembered(backend, server):
    base, files, _ = server
    item = entry(base, files, "a.bin", b"x")
    item["url"], item["mirrors"] = f"{base}/one/a.bin", [f"{base}/two/a.bin"]
    backend.FILES = (item,)
    Path(backend.DATA_DIR).mkdir()
    Path(backend.LOCK_PATH).write_text("1")

    backend.download()

    status = backend.status()
    assert not status["ready"] and not status["downloading"]
    assert status["error"].startswith("Couldn't download the model (")
    assert status["error"].count("404") == 2
    assert json.loads(Path(backend.STATE_PATH).read_text())["files"] == ["sub/a.bin"]


def test_a_failed_download_waits_before_trying_again(backend, server, monkeypatch):
    base, files, _ = server
    backend.FILES = (entry(base, files, "a.bin", b"x"),)
    started = []
    monkeypatch.setattr(backend.subprocess, "Popen", lambda args, **options: started.append(args))
    failed = {"state": "error", "error": "HTTP Error 404", "files": ["sub/a.bin"]}
    Path(backend.DATA_DIR).mkdir()

    backend.write_json(backend.STATE_PATH, {**failed, "updated_at": backend.now()})
    assert backend.ensure()["error"] == "HTTP Error 404" and started == []

    # Another model size needs other files: no reason to wait.
    backend.write_json(backend.STATE_PATH, {**failed, "files": ["other"], "updated_at": backend.now()})
    assert backend.ensure()["downloading"] and len(started) == 1
    os.remove(backend.LOCK_PATH)

    long_ago = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - backend.RETRY_SECONDS - 5))
    backend.write_json(backend.STATE_PATH, {**failed, "updated_at": long_ago})
    assert backend.ensure()["downloading"] and len(started) == 2


def test_a_failed_download_stops_the_player_waiting(backend, monkeypatch):
    monkeypatch.setattr(backend, "platform_key", lambda: next(iter(backend.RUNTIMES)))
    monkeypatch.setattr(
        backend, "ensure", lambda: {"error": "Couldn't download ONNX Runtime (404)", "downloading": False}
    )
    with pytest.raises(backend.FilesMissing) as raised:
        backend.scorer(2)
    # Only StillDownloading keeps the player waiting.
    assert not isinstance(raised.value, backend.StillDownloading)
    assert "Couldn't download ONNX Runtime (404)" in str(raised.value)


def test_a_runtime_from_the_archive_it_replaces_still_counts(backend):
    runtime = {**next(iter(backend.RUNTIMES.values())), "path": "runtime/x"}
    library = Path(backend.target_of(runtime))
    library.parent.mkdir(parents=True)
    library.write_bytes(b"lib")
    assert backend.file_ready(runtime, {"runtime/x": runtime["replaces"]})
    assert not backend.file_ready(runtime, {"runtime/x": "0" * 64})


def test_every_runtime_has_a_pinned_primary_and_a_fallback(backend):
    for key, runtime in backend.RUNTIMES.items():
        hosts = backend.sources(runtime)
        assert len(hosts) >= 2, key
        assert all(url.startswith("https://") for url in hosts), key
        assert "github.com/microsoft/" not in " ".join(hosts), key
        assert "/resolve/main/" not in hosts[0], key  # pinned to a commit


def test_start_point_cache_round_trip(backend):
    assert backend.get_points({"scene_ids": ["7"]}) == {}
    backend.put_point(
        {
            "scene_id": 7,
            "start": 312.5,
            "duration": 1800,
            "model": "m1",
            "scores": [(150, 0.1), (312.5, 0.9)],
        }
    )
    # The frames behind the start come back for the player's chart.
    first = backend.get_points({"scene_ids": ["7"]})["7"]
    assert first["samples"] == [[150, 0.1], [312.5, 0.9]]
    assert first["threshold"] == backend.RULE["threshold"]
    backend.put_point({"scene_id": 7, "start": 300, "duration": 1800, "model": "m2"})

    point = backend.get_points({"scene_ids": [7, 8]})
    assert list(point) == ["7"]
    assert point["7"]["start"] == 300 and point["7"]["model"] == "m2"
    with pytest.raises(ValueError):
        backend.put_point({"scene_id": 7, "start": 2000, "duration": 1800})


def test_progress_shows_frames_scored_so_far(backend, monkeypatch):
    monkeypatch.setattr(backend, "status", lambda: {"ready": True, "supported": True})
    assert backend.scan_progress({"scene_id": 7}) == {}
    backend.write_progress("7", 1800.0, [[150, 0.1], [300, 0.9]])
    progress = backend.scan_progress({"scene_id": "7"})
    assert progress["samples"] == [[150, 0.1], [300, 0.9]] and progress["duration"] == 1800.0
    with pytest.raises(ValueError):
        backend.progress_path("../x")  # scene ids only


def test_results_saved_before_frame_times_have_no_chart(backend):
    assert backend.chart("[0.1, 0.9]") == {}
    assert backend.chart("") == {} and backend.chart("not json") == {}


def test_marked_start_wins_and_survives_recomputation(backend):
    backend.put_point({"scene_id": 7, "start": 300, "duration": 1800, "model": "m1"})
    backend.mark_point({"scene_id": 7, "start": 284, "duration": 1800})
    # A new model recomputes the scene; the viewer's mark still wins.
    backend.put_point({"scene_id": 7, "start": 320, "duration": 1800, "model": "m2"})
    point = backend.get_points({"scene_ids": ["7"]})["7"]
    assert (point["start"], point["model"]) == (284, "user")
    # The computed start at marking time is kept beside the mark, as a label.
    with backend.cache() as connection:
        row = connection.execute(
            "SELECT start_s, computed_start_s, computed_model FROM user_start"
        ).fetchone()
    assert row == (284, 300, "m1")
    backend.unmark_point({"scene_id": 7})
    assert backend.get_points({"scene_ids": ["7"]})["7"]["model"] == "m2"


def test_cache_from_version_1_gains_the_marks_table(backend):
    import sqlite3

    os.makedirs(backend.DATA_DIR, exist_ok=True)
    with sqlite3.connect(backend.CACHE_PATH) as connection:
        connection.executescript(
            "CREATE TABLE start_point (scene_id TEXT PRIMARY KEY, start_s REAL NOT NULL, "
            "duration_s REAL NOT NULL, model TEXT NOT NULL, scores TEXT NOT NULL DEFAULT '[]', "
            "computed_at TEXT NOT NULL);"
            "INSERT INTO start_point VALUES ('7', 300, 1800, 'm1', '[]', 'then');"
            "PRAGMA user_version = 1;"
        )
    assert backend.get_points({"scene_ids": ["7"]})["7"]["start"] == 300
    backend.mark_point({"scene_id": 7, "start": 290, "duration": 1800})
    assert backend.get_points({"scene_ids": ["7"]})["7"]["model"] == "user"


def load_backend(plugin_dir, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["auto_seek.py", str(plugin_dir)])
    spec = importlib.util.spec_from_file_location("auto_seek_install", BACKEND)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_switching_plugin_source_keeps_start_points_and_marks(tmp_path, monkeypatch):
    # Stash installs into <plugins>/<source folder>/auto-seek; uninstalling leaves data/.
    old = load_backend(tmp_path / "plugins" / "curator" / "auto-seek", monkeypatch)
    old.put_point({"scene_id": 7, "start": 300, "duration": 1800, "model": "m1"})
    old.put_point({"scene_id": 8, "start": 100, "duration": 900, "model": "m1"})
    old.mark_point({"scene_id": 7, "start": 284, "duration": 1800})
    old.mark_point({"scene_id": 9, "start": 50, "duration": 600})

    new = load_backend(tmp_path / "plugins" / "hub" / "auto-seek", monkeypatch)
    # The new install had already analysed scene 8 itself: its own result stays.
    new.put_point({"scene_id": 8, "start": 120, "duration": 900, "model": "m2"})
    new.adopt_earlier_install()
    points = new.get_points({"scene_ids": ["7", "8", "9"]})
    assert (points["7"]["start"], points["7"]["model"]) == (284, "user")
    assert (points["8"]["start"], points["8"]["model"]) == (120, "m2")
    assert points["9"]["start"] == 50
    # Once only: later changes in the old folder aren't pulled in again.
    old.mark_point({"scene_id": 8, "start": 10, "duration": 900})
    new.adopt_earlier_install()
    assert new.get_points({"scene_ids": ["8"]})["8"]["model"] == "m2"


def test_a_source_without_a_folder_finds_the_earlier_install_too(tmp_path, monkeypatch):
    old = load_backend(tmp_path / "plugins" / "curator" / "auto-seek", monkeypatch)
    old.mark_point({"scene_id": 7, "start": 284, "duration": 1800})
    new = load_backend(tmp_path / "plugins" / "auto-seek", monkeypatch)
    new.adopt_earlier_install()
    assert new.get_points({"scene_ids": ["7"]})["7"]["start"] == 284


def test_a_fresh_install_with_nothing_to_adopt(backend):
    backend.adopt_earlier_install()
    assert backend.get_points({"scene_ids": ["7"]}) == {}
    assert os.path.exists(backend.ADOPTED_PATH)


def test_raw_interface_replies_with_output_or_error(backend, monkeypatch, capsys):
    for request, key in (
        ({"args": {"op": "status"}}, "output"),
        ({"args": {"op": "nope"}}, "error"),
    ):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
        backend.main()
        reply = json.loads(capsys.readouterr().out)
        assert key in reply
    # Every reply carries the act table: the page's labels and colours come from it.
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"args": {"op": "status"}})))
    backend.main()
    info = json.loads(capsys.readouterr().out)["output"]["act_info"]
    assert info["fingers during sex"] == {"label": "Fingers during sex", "colour": "#0e9aa7"}
    assert set(info) == {*backend.ACTS, backend.CUMSHOT}


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_frames_are_cut_as_raw_model_input(backend, tmp_path):
    video = tmp_path / "scene.mp4"
    source = "testsrc=duration=4:size=640x360:rate=10"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", source, str(video)],
        check=True,
    )
    frames = backend.grab_frames(shutil.which("ffmpeg"), str(video), [1.5, 60, 3, 0.5])
    # Short side scaled to 224 and the centre square kept, as raw RGB.
    assert len(frames[0]) == 224 * 224 * 3
    assert frames[1] is None  # past the end: no frame there
    # ...without costing the other frames of the same ffmpeg run.
    assert frames[2] and frames[3] and frames[2] != frames[3]
    assert not backend.blank(frames[0])
    assert backend.blank(bytes(224 * 224 * 3)) and backend.blank(b"\x80" * (224 * 224 * 3))


def test_search_without_a_confident_frame_does_not_skip(backend):
    # The model never sure the action started (e.g. it runs from the first
    # frame, at an angle it is unsure of): stay at the start, not near the end.
    config = {"previewSegments": 12}
    for score in (0.6, 0.3):
        start, seen = backend.search(lambda times, s=score: [s] * len(times), 1800, config)
        assert start == 0 and seen
    config = {"previewSegments": 12, "previewExcludeStart": "30"}
    assert backend.search(lambda times: [0.5] * len(times), 1800, config)[0] == 30
    # A sure start is still found as before.
    hit = backend.search(lambda times: [0.9 if t >= 600 else 0.1 for t in times], 1800, config)[0]
    assert hit == pytest.approx(600, abs=10)


def test_search_helpers(backend):
    rule = backend.RULE
    assert backend.parse_exclude("5%", 200) == 10 and backend.parse_exclude("12", 200) == 12
    assert backend.parse_exclude(None, 200) == 0 and backend.parse_exclude("x", 200) == 0
    times = backend.coarse_times(1200, {"previewSegments": 12}, stash_segments(backend))
    assert len(times) == 12 and times[1] == 100
    # A long scene gets a coarse frame at least every 90 s.
    assert len(backend.coarse_times(1200, {"previewSegments": 12})) == 14
    assert backend.coarse_times(
        1200,
        {"previewSegments": 12, "previewExcludeStart": "10%"},
        stash_segments(backend),
    )[:2] == [
        120,
        210,
    ]
    assert backend.change_point([0.1, 0.1, 0.9, 0.95]) == 2
    assert backend.change_point([0.9, 0.9, 0.9]) == 0
    assert backend.change_point([0.1, 0.2, 0.1]) == 2
    assert backend.scan_window([0, 100, 200, 300], [0.1, 0.6, 0.7, 0.9], rule) == (
        0,
        300,
    )
    window = backend.scan_window([0, 100, 200, 300, 400], [0.1, 0.2, 0.95, 0.95, 0.95], rule)
    assert window == (100, 200)
    # A "maybe" frame before the jump moves the scan one sample back: the
    # start can lie before a frame the model was unsure about.
    window = backend.scan_window([0, 100, 200, 300, 400], [0.02, 0.04, 0.44, 0.99, 1.0], rule)
    assert window == (100, 300)
    # The jump at the very first frame scored (here 0:00 came out blank):
    # the start may lie before it, so the scan begins where sampling began.
    window = backend.scan_window([116, 232, 348], [0.98, 0.04, 0.92], rule, origin=0)
    assert window == (0, 116)
    assert backend.scan_times(0, 300, rule) == [
        0,
        37.5,
        75,
        112.5,
        150,
        187.5,
        225,
        262.5,
        300,
    ]
    assert backend.scan_times(100, 130, rule) == [100, 115, 130]
    assert backend.scan_times(200, 200, rule) == [200]
    assert backend.bisect_times(268, 289, 2) == [273.25, 278.5, 283.75]
    assert backend.bisect_times(100, 105, 3) == []


def test_search_finds_the_start_and_stops_early(backend):
    calls = []

    def score_at(times):
        calls.append(list(times))
        return [0.97 if t >= 437 else 0.05 for t in times]

    start, scores = backend.search(score_at, 1200, {"previewSegments": 12}, stash_segments(backend))
    # Coarse frames every 100 s, cut three at a time; the first one that looks
    # started (500) ends that pass: nothing after its batch is cut.
    assert calls[:2] == [[0, 100, 200], [300, 400, 500]]
    # Scan 400..500, then bisection narrows the gap to within a few seconds.
    assert 437 <= start <= 437 + 15 / 8 + 1e-6
    assert all(400 <= t <= 500 for batch in calls[2:] for t in batch)
    # Bisection asks for one frame at a time.
    assert all(len(batch) == 1 for batch in calls[4:])
    # Cut but not needed: 460 and 475 after the first hit at 445.
    assert len(scores) == sum(len(batch) for batch in calls) - 2


def test_search_bisects_up_to_a_coarse_hit_the_scan_steps_stop_short_of(backend):
    # Coarse frames ~86.8 s apart: 15 s scan steps from 260.3 end at 335.3,
    # short of the coarse hit at 347. The start used to stay on 347, never
    # bisected, whenever the jump lay in that last stretch.
    calls = []

    def score_at(times):
        calls.append(list(times))
        return [0.96 if t >= 340 else 0.02 for t in times]

    start, _ = backend.search(score_at, 1041.6, {"previewSegments": 12})
    assert 340 <= start < 342
    assert backend.scan_times(260.3, 347, backend.RULE)[-2:] == [pytest.approx(335.3), 347]


def test_eager_search_asks_for_bigger_batches_with_the_same_answer(backend):
    def scorer(calls):
        def score_at(times):
            calls.append(list(times))
            return [0.97 if t >= 437 else 0.05 for t in times]

        return score_at

    lazy, eager = [], []
    rule = stash_segments(backend)
    expected = backend.search(scorer(lazy), 1200, {"previewSegments": 12}, rule)[0]
    assert backend.search(scorer(eager), 1200, {"previewSegments": 12}, rule, eager=True)[0] == (
        expected
    )
    # Four coarse frames per batch, still stopping at the first hit (500).
    assert eager[:2] == [[0, 100, 200, 300], [400, 500, 600, 700]]
    assert len(lazy) > len(eager)


def test_search_reports_its_passes_in_order(backend):
    phases = []
    backend.search(
        lambda times: [0.97 if t >= 437 else 0.05 for t in times],
        1200,
        {"previewSegments": 12},
        on_phase=phases.append,
    )
    assert phases == ["sampling", "zooming", "pinpointing"]


def test_progress_reports_the_first_download(backend, monkeypatch):
    monkeypatch.setattr(
        backend,
        "status",
        lambda: {
            "ready": False,
            "supported": True,
            "downloading": True,
            "received": 5,
            "total": 10,
            "error": None,
        },
    )
    assert backend.scan_progress({"scene_id": 7}) == {
        "phase": "downloading",
        "received": 5,
        "total": 10,
        "error": None,
    }


def test_search_gives_up_on_blank_frames(backend):
    with pytest.raises(ValueError, match="blank"):
        backend.search(lambda times: [None] * len(times), 1200, {})


def test_platform_choice(backend, monkeypatch):
    monkeypatch.setattr(backend.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(backend.glob, "glob", lambda pattern: ["/lib/ld-musl-x86_64.so.1"])
    assert backend.platform_key() == "linux-x64-musl"
    monkeypatch.setattr(backend.glob, "glob", lambda pattern: [])
    monkeypatch.setattr(backend.platform, "libc_ver", lambda: ("glibc", "2.39"))
    assert backend.platform_key() == "linux-x64-glibc"
    monkeypatch.setattr(backend.sys, "platform", "win32")
    monkeypatch.setattr(backend.platform, "machine", lambda: "AMD64")
    assert backend.platform_key() == "windows-x64"
    monkeypatch.setattr(backend.sys, "platform", "darwin")
    monkeypatch.setattr(backend.platform, "machine", lambda: "x86_64")
    assert backend.platform_key() == "macos-x64"
    monkeypatch.setattr(backend.sys, "platform", "win32")
    monkeypatch.setattr(backend.platform, "machine", lambda: "ARM64")
    assert backend.platform_key() == "windows-arm64"
    monkeypatch.setattr(backend.sys, "platform", "linux")
    monkeypatch.setattr(backend.platform, "machine", lambda: "armv7l")
    assert backend.platform_key() is None  # 32-bit ARM: only Alpine has a build
    monkeypatch.setattr(backend.glob, "glob", lambda pattern: ["/lib/ld-musl-armhf.so.1"])
    assert backend.platform_key() == "linux-armv7-musl"
    assert all(key in backend.RUNTIMES for key in ("linux-arm64-musl", "macos-arm64"))


def test_unsupported_server_never_downloads(backend, monkeypatch):
    monkeypatch.setattr(backend, "platform_key", lambda: None)
    started = []
    monkeypatch.setattr(backend.subprocess, "Popen", lambda *a, **k: started.append(a))
    status = backend.ensure()
    assert not status["supported"] and not status["ready"] and not started


@pytest.mark.parametrize("kind", ["tgz", "zip"])
def test_runtime_archives_keep_only_the_named_members(backend, server, kind, tmp_path):
    import tarfile
    import zipfile

    base, files, _ = server
    members = {
        "ort/lib/libonnxruntime.so.1.2.3": b"LIB",
        "ort/LICENSE": b"MIT",
        "ort/x.h": b"h",
    }
    archive = tmp_path / f"ort.{kind}"
    if kind == "zip":
        with zipfile.ZipFile(archive, "w") as bundle:
            for name, body in members.items():
                bundle.writestr(name, body)
    else:
        with tarfile.open(archive, "w:gz") as bundle:
            for name, body in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(body)
                bundle.addfile(info, io.BytesIO(body))
    runtime = entry(base, files, f"ort.{kind}", archive.read_bytes())
    runtime |= {
        "path": "runtime/ort",
        "members": {
            "ort/lib/libonnxruntime.so.1.2.3": "libonnxruntime.so",
            "ort/LICENSE": "LICENSE",
        },
        "library": "libonnxruntime.so",
    }
    backend.FILES = (runtime,)
    backend.download()
    folder = Path(backend.FILES_DIR, "runtime", "ort")
    assert sorted(p.name for p in folder.iterdir()) == ["LICENSE", "libonnxruntime.so"]
    assert (folder / "libonnxruntime.so").read_bytes() == b"LIB"
    assert backend.status()["received"] == backend.status()["total"]
    assert not Path(backend.FILES_DIR, "downloads", f"ort.{kind}.part").exists()


def test_model_is_read_from_a_local_copy_once_made(backend, monkeypatch, tmp_path):
    body = b"model bytes"
    monkeypatch.setattr(backend.tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    monkeypatch.setitem(backend.MODEL, "size", len(body))
    shared = Path(backend.target_of(backend.MODEL))
    shared.parent.mkdir(parents=True)
    shared.write_bytes(body)
    assert backend.model_bytes() == body
    shared.write_bytes(b"x" * len(body))  # the share is not read again
    assert backend.model_bytes() == body
    copies = list((tmp_path / "tmp" / "auto-seek").iterdir())
    assert [p.name for p in copies] == [backend.MODEL["sha256"][:16] + ".onnx"]


def test_missing_files_start_the_download_only_when_allowed(backend, monkeypatch):
    monkeypatch.setattr(backend, "platform_key", lambda: next(iter(backend.RUNTIMES)))
    started = []
    monkeypatch.setattr(backend, "ensure", lambda: started.append(1) or {})
    with pytest.raises(backend.FilesMissing, match="turned off"):
        backend.scorer(2, download=False)
    assert started == []  # "Don't download the model" is respected
    with pytest.raises(backend.StillDownloading, match="still downloading"):
        backend.scorer(2)
    assert started == [1]


def test_analyse_replies_while_the_first_download_runs(backend, monkeypatch):
    """Not an error (Stash would log each one while the player waits), but
    a reply the player waits on; other missing files stay errors."""
    monkeypatch.setattr(backend, "get_points", lambda args: {})

    def downloading(*args, **kwargs):
        raise backend.StillDownloading("The model is still downloading on the server")

    monkeypatch.setattr(backend, "analyse_scene", downloading)
    assert backend.analyse({"scene_id": "7"}, {}) == {"downloading": True}

    def turned_off(*args, **kwargs):
        raise backend.FilesMissing("downloads are turned off")

    monkeypatch.setattr(backend, "analyse_scene", turned_off)
    with pytest.raises(backend.FilesMissing, match="turned off"):
        backend.analyse({"scene_id": "7"}, {})


def test_analyse_answers_from_the_cache(backend, monkeypatch):
    backend.put_point(
        {
            "scene_id": 7,
            "start": 300,
            "duration": 1800,
            "model": default_id(backend),
            "scores": [(300, 0.9)],
        }
    )
    backend.put_point({"scene_id": 8, "start": 300, "duration": 1800, "model": "older"})
    worked = []
    monkeypatch.setattr(
        backend,
        "analyse_scene",
        lambda scene_id, server, eager=False: worked.append(scene_id) or {},
    )
    assert backend.analyse({"scene_id": 7}, {})["start"] == 300
    backend.analyse({"scene_id": 8}, {})
    assert worked == ["8"]  # a result from an older model is worked out again
    # So is one saved before frame times were kept, once, for the player's chart.
    with backend.cache() as connection:
        connection.execute("UPDATE start_point SET scores = '[0.1, 0.9]' WHERE scene_id = '7'")
    backend.analyse({"scene_id": 7}, {})
    assert worked == ["8", "7"]


def test_rescan_forgets_the_scene_and_works_it_out_again(backend, monkeypatch):
    backend.put_point({"scene_id": 7, "start": 300, "duration": 1800, "model": default_id(backend), "scores": [(300, 0.9)]})
    backend.put_point({"scene_id": 9, "start": 60, "duration": 900, "model": default_id(backend), "scores": [(60, 0.9)]})
    with backend.cache() as connection:
        connection.execute("INSERT INTO refined_start (scene_id, model, act, grid_s, start_s) VALUES ('7', 'm', 'facial', 10, 8)")
    worked, lined_up = [], []
    def analyse_scene(scene_id, server, eager=False):
        worked.append((scene_id, eager, backend.get_points({"scene_ids": [scene_id]}).get(scene_id)))
        return {"start": 120, "model": "now"}
    monkeypatch.setattr(backend, "analyse_scene", analyse_scene)
    monkeypatch.setattr(backend, "queue_scene", lambda scene_id, server, priority=0: lined_up.append(scene_id))
    assert backend.rescan({"scene_id": "7"}, {}) == {"start": 120, "model": "now", "queued": True, "remark": False}
    assert worked == [("7", True, None)]  # the cached start was gone before it was worked out again
    assert lined_up == ["7"]  # and the whole-scene scan goes first in line
    with backend.cache() as connection:
        assert connection.execute("SELECT count(*) FROM refined_start WHERE scene_id = '7'").fetchone()[0] == 0
    assert backend.get_points({"scene_ids": ["9"]})["9"]["start"] == 60  # other scenes keep theirs
    assert backend.OPERATIONS["rescan"] is backend.rescan
    with backend.cache() as connection:  # a scene Auto Seek marked: its markers are redone after the scan
        connection.execute("INSERT INTO marker_run (scene_id, markers, tags, markers_at, made_by) VALUES ('9', '[]', '[]', 'x', 'old')")
    assert backend.rescan({"scene_id": "9"}, {})["remark"] is True
    with backend.cache() as connection:
        assert connection.execute("SELECT markers, tags, state, refresh FROM marker_queue WHERE scene_id = '9'").fetchone() == (1, 0, "queued", 1)


def test_a_peek_never_starts_an_analysis(backend, monkeypatch):
    backend.put_point(
        {"scene_id": 7, "start": 300, "duration": 1800, "model": default_id(backend), "scores": [(300, 0.9)]}
    )
    monkeypatch.setattr(backend, "analyse_scene", lambda *args, **kwargs: pytest.fail("analysed"))
    assert backend.analyse({"scene_id": 7, "peek": True}, {})["start"] == 300
    assert backend.analyse({"scene_id": 8, "peek": True}, {}) == {"missing": True}


def test_timeline_view_without_queueing_stays_idle(backend, monkeypatch):
    fake_scene(backend, monkeypatch, lambda t: [0.0] * len(backend.ACTS))
    monkeypatch.setattr(backend, "start_worker", lambda server: pytest.fail("worker started"))
    assert backend.timeline_view({"scene_id": "5", "queue": False}, {})["state"] == "idle"
    with backend.cache() as connection:
        connection.execute("INSERT INTO pending (scene_id, added_at) VALUES ('5', 'a')")
    assert backend.timeline_view({"scene_id": "5", "queue": False}, {})["state"] == "queued"


def test_library_task_skips_answered_scenes_and_records_failures(backend, monkeypatch):
    monkeypatch.setattr(backend, "settings_now", lambda server: {"disableTimeline": True})
    backend.put_point({"scene_id": 1, "start": 30, "duration": 900, "model": default_id(backend)})
    backend.mark_point({"scene_id": 2, "start": 40, "duration": 900})
    pages = {1: ["1", "2", "3"], 2: ["4"]}
    monkeypatch.setattr(
        backend,
        "stash_query",
        lambda server, query, variables: {
            "findScenes": {
                "count": 4,
                "scenes": [{"id": i} for i in pages.get(variables["page"], [])],
            }
        },
    )
    monkeypatch.setattr(backend, "lower_priority", lambda: None)
    seen = []

    def analyse_scene(scene_id, server):
        seen.append(scene_id)
        if scene_id == "4":
            raise ValueError("broken file")
        backend.put_point(
            {
                "scene_id": scene_id,
                "start": 1,
                "duration": 9,
                "model": default_id(backend),
            }
        )

    monkeypatch.setattr(backend, "analyse_scene", analyse_scene)
    assert backend.library_task({}, {}) == {"analysed": 1, "failed": 1, "skipped": 2}
    assert seen == ["3", "4"]
    # The next run neither retries the failure nor redoes the rest.
    seen.clear()
    assert backend.library_task({}, {})["skipped"] == 4 and not seen


def test_new_scenes_queue_for_one_worker(backend, monkeypatch):
    monkeypatch.setattr(
        backend,
        "stash_query",
        lambda *args: {"configuration": {"plugins": {"auto-seek": {}}}},
    )
    monkeypatch.setattr(backend, "status", lambda: {"ready": True})
    spawned = []

    class Child:
        def __init__(self, args, **options):
            spawned.append((args, options))
            self.stdin = io.BytesIO()
            self.stdin.close = lambda: spawned.append(("stdin", self.stdin.getvalue()))

    monkeypatch.setattr(backend.subprocess, "Popen", Child)
    server = {"Port": 9999, "SessionCookie": {"Name": "session", "Value": "secret"}}
    assert backend.hook({"hookContext": {"id": 5, "type": "Scene.Create.Post"}}, server)["queued"]
    args, options = spawned[0]
    assert args[-1] == "worker" and (
        options.get("start_new_session") or options.get("creationflags")
    )
    # The connection goes to the worker over stdin, not into a file.
    assert json.loads(spawned[1][1]) == server
    assert not any(
        "secret" in p.read_text(errors="ignore") for p in Path(backend.DATA_DIR).glob("*.json")
    )
    # A running worker (holding the lock) is left to pick the next one up.
    with open(backend.WORKER_LOCK_PATH, "a+b") as held:
        assert backend.try_lock(held)
        backend.hook({"hookContext": {"id": 6}}, server)
    assert len([s for s in spawned if s[0] != "stdin"]) == 1
    with backend.cache() as connection:
        assert [
            r[0] for r in connection.execute("SELECT scene_id FROM pending ORDER BY scene_id")
        ] == ["5", "6"]


def test_worker_drains_the_queue(backend, monkeypatch):
    monkeypatch.setattr(backend, "settings_now", lambda server: {"disableTimeline": True})
    with backend.cache() as connection:
        connection.executemany(
            "INSERT INTO pending (scene_id, added_at) VALUES (?, ?)",
            [("5", "a"), ("6", "b"), ("7", "c")],
        )
    backend.put_point({"scene_id": 6, "start": 1, "duration": 9, "model": default_id(backend)})
    seen = []

    def analyse_scene(scene_id, server):
        seen.append((scene_id, server))
        if scene_id == "7":
            raise ValueError("broken file")

    monkeypatch.setattr(backend, "analyse_scene", analyse_scene)
    monkeypatch.setattr(backend, "lower_priority", lambda: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"Port": 1})))
    backend.worker()
    assert seen == [("5", {"Port": 1}), ("7", {"Port": 1})]
    assert backend.done_ids(["7"], default_id(backend)) == {
        "7"
    }  # failed with this model: not retried
    with backend.cache() as connection:
        assert connection.execute("SELECT COUNT(*) FROM pending").fetchone()[0] == 0


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_frame_preview_is_a_small_jpeg_of_that_moment(backend, tmp_path, monkeypatch):
    import base64

    video = tmp_path / "scene.mp4"
    source = "testsrc=duration=4:size=640x360:rate=10"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", source, str(video)],
        check=True,
    )
    monkeypatch.setattr(
        backend,
        "stash_query",
        lambda *a: {
            "findScene": {"files": [{"path": str(video), "duration": 4}]},
            "configuration": {"general": {"ffmpegPath": shutil.which("ffmpeg")}},
        },
    )
    frame = backend.frame_preview({"scene_id": 7, "time": 1.5}, {})
    assert base64.b64decode(frame["jpeg"])[:2] == b"\xff\xd8"
    assert backend.frame_preview({"scene_id": 7, "time": 60}, {})["jpeg"] is None


def test_ffmpeg_runs_are_limited_across_processes(backend, monkeypatch):
    monkeypatch.setattr(backend, "FFMPEG_SLOTS", 2)
    running = 0
    peak = 0
    lock = threading.Lock()

    def hold():
        nonlocal running, peak
        with backend.ffmpeg_slot():
            with lock:
                running += 1
                peak = max(peak, running)
            time.sleep(0.2)
            with lock:
                running -= 1

    # Threads open the lock files separately, so they contend for them as
    # separate ffmpeg-running processes would.
    threads = [threading.Thread(target=hold) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert peak == 2


def test_start_stage_and_model_settings(backend):
    assert backend.stage_of({}) == "oral"
    assert backend.stage_of({"startStage": "Kissing or later"}) == "kissing"
    assert backend.stage_of({"startStage": "sex positions"}) == "sex"
    assert backend.stage_of({"startStage": "positions"}) == "sex"
    assert backend.stage_of({"startStage": "anything"}) == "anything"
    assert backend.stage_of({"startStage": "nonsense"}) == "oral"
    # The settings page's own pick of acts: unknown names drop out, and a
    # pick that equals a stage is that stage (its cached starts stand).
    picked = backend.stage_of({"startStage": "acts: Cowgirl, kissing, made up"})
    assert picked == "acts:1-14"
    assert backend.stage_acts(picked) == ("kissing", "cowgirl")
    positions = ", ".join(reversed(backend.POSITIONS))
    assert backend.stage_of({"startStage": f"acts: {positions}"}) == "sex"
    assert backend.stage_of({"startStage": "acts: nothing yet"}) == "oral"
    assert backend.model_id("fast", picked) != backend.model_id("fast", "acts:1")
    assert backend.size_of({"accurateModel": True}) == "accurate"
    # The large model wins over the accurate one, and reads its own head.
    assert backend.size_of({"accurateModel": True, "largeModel": True}) == "large"
    assert backend.size_of({"largeModel": False}) == "fast"
    assert backend.MODELS["accurate"]["embedding"] == 1024 and "head" in backend.MODELS["accurate"]
    assert all("head" in model and model["embedding"] for model in backend.MODELS.values())
    assert backend.MODELS["large"]["embedding"] == 1024 and "head" in backend.MODELS["large"]
    # Every stage and size caches under its own id, so a change recomputes.
    ids = {backend.model_id(size, stage) for size in backend.MODELS for stage in backend.STAGES}
    assert len(ids) == len(backend.MODELS) * len(backend.STAGES)
    assert all(act in backend.ACTS for acts in backend.STAGES.values() for act in acts)
    acts = [0.0] * len(backend.ACTS)
    acts[backend.ACTS.index("kissing")] = 0.5
    acts[backend.ACTS.index("cowgirl")] = 0.5
    assert backend.stage_score(acts, "sex") == 0.5
    assert backend.stage_score(acts, "kissing") == 0.75
    assert backend.stage_score(acts, "acts:14") == 0.5
    # Choosing the other size switches the download to that model only.
    backend.choose("accurate")
    assert backend.chosen_size() == "accurate"
    assert backend.MODELS["accurate"] in backend.FILES
    assert backend.MODELS["fast"] not in backend.FILES
    backend.choose("large")
    assert backend.MODELS["large"] in backend.FILES and backend.MODELS["large"]["head"] in backend.FILES
    assert backend.MODELS["accurate"] not in backend.FILES


def test_analysis_scores_the_stage_and_a_frame_ten_seconds_on(backend, monkeypatch):
    # Kissing in a two-second teaser at 360 s (a coarse frame), then from 500 s; oral from 900 s.
    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        if 360 <= t < 362 or t >= 500:
            acts[backend.ACTS.index("kissing")] = 0.99
        if t >= 900:
            acts[backend.ACTS.index("oral on him")] = 0.99
        return acts

    class Session:
        def score(self, pixels, features):
            return 0.5, acts_at(round(features[0] * 1800, 3))

    settings: dict = {}
    monkeypatch.setattr(
        backend,
        "stash_query",
        lambda *args: {
            "findScene": {"files": [{"path": "/v.mp4", "duration": 1800}]},
            "configuration": {
                "general": {"previewSegments": 12},
                "plugins": {"auto-seek": settings},
            },
        },
    )
    monkeypatch.setattr(backend, "scorer", lambda threads, download=True: Session())
    monkeypatch.setattr(backend, "find_ffmpeg", lambda configured, server: "ffmpeg")
    monkeypatch.setattr(
        backend,
        "grab_frames",
        lambda ffmpeg, path, times: [b"\0\xff" * 64] * len(times),
    )
    found = backend.analyse_scene("1", {})
    assert 890 <= found["start"] <= 905 and found["model"] == default_id(backend)
    settings["startStage"] = "kissing"
    found = backend.analyse_scene("1", {})
    # The teaser frame at 360 s is not followed by kissing 10 s later.
    assert 490 <= found["start"] <= 505 and found["model"] == backend.model_id("fast", "kissing")


def test_timeline_grid_runs_left_to_right(backend):
    assert backend.timeline_grid(1000, 10) == [10.0 * k for k in range(100)]


def fake_scene(backend, monkeypatch, acts_at, duration=1800, settings=None, head=False):
    """A scene the backend cuts and scores without ffmpeg or a model: the
    model's act scores come from acts_at(time). Without `head`, no model has a
    timeline head: the timeline reads the model's own scores. A faked head has
    no classes file of its own (a test adds one): its outputs are the model's acts."""
    cut: list[float] = []
    for size in backend.MODELS:
        if not head:
            monkeypatch.delitem(backend.MODELS[size], "head", raising=False)
        elif "head" in backend.MODELS[size]:
            monkeypatch.setitem(backend.MODELS[size], "head", {k: v for k, v in backend.MODELS[size]["head"].items() if k != "classes"})

    class Session:
        def score(self, pixels, features):
            return 0.5, acts_at(round(features[0] * duration, 2))

        def score_embedding(self, pixels, features):
            t = round(features[0] * duration, 2)  # the embedding says when it was cut
            return 0.5, acts_at(t), [t] + [0.0] * (backend.MODEL.get("embedding", 512) - 1)

    settings = {} if settings is None else settings
    monkeypatch.setattr(
        backend,
        "stash_query",
        lambda *args: {
            "findScene": {"files": [{"path": "/v.mp4", "duration": duration}]},
            "configuration": {
                "general": {"previewSegments": 12},
                "plugins": {"auto-seek": settings},
            },
        },
    )
    monkeypatch.setattr(backend, "settings_now", lambda server: settings)
    monkeypatch.setattr(backend, "scorer", lambda threads, download=True: Session())
    monkeypatch.setattr(backend, "find_ffmpeg", lambda configured, server: "ffmpeg")

    def grab(ffmpeg, path, times):
        cut.extend(times)
        return [b"\0\xff" * 64] * len(times)

    monkeypatch.setattr(backend, "grab_frames", grab)
    return cut, settings


def test_timeline_finds_where_each_act_first_shows(backend, monkeypatch):
    # Kissing from 203 s (and a one-frame flash at 100 s); cowgirl from 905 s.
    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        if t >= 203 or t == 100:
            acts[backend.ACTS.index("kissing")] = 0.95
        if t >= 905:
            acts[backend.ACTS.index("cowgirl")] = 0.95
        return acts

    cut, settings = fake_scene(backend, monkeypatch, acts_at)
    saves = []
    save = backend.save_timeline
    monkeypatch.setattr(
        backend, "save_timeline", lambda *a, **k: saves.append(a[5]) or save(*a, **k)
    )
    row = backend.scan_timeline("1", {})
    assert row["state"] == 1 and saves[-1] == 1 and saves.count(0) > 3  # saved as it went
    firsts = row["firsts"]
    assert 203 <= firsts["kissing"] <= 203 + 2.5  # not the flash at 100 s
    assert 905 <= firsts["cowgirl"] <= 905 + 2.5
    assert list(firsts) == ["kissing", "cowgirl"] and "oral on him" not in firsts
    assert len(cut) < 1800 / 10 + 20  # the grid, its last partner and a few to narrow down
    view = backend.timeline_view({"scene_id": "1"}, {})
    assert view["state"] == "done" and view["firsts"] == firsts
    assert view["acts"] == list(backend.SHOWN_ACTS) and view["frames"][0][1][0] == 1  # percent
    assert view["finish"]["acts"] == list(backend.FINISH)  # the lane labels each cum shot block
    # A finer spacing rescans, reusing the frames it has.
    cut.clear()
    settings["timelineSpacing"] = 5
    assert backend.scan_timeline("1", {})["model"].endswith("/x5+t80p10")
    assert 1800 / 10 - 20 < len(cut) < 1800 / 10 + 20  # only the new half of the grid


@pytest.mark.parametrize("extra", [None, (), ("fingers during sex",), ("fingers during sex", "an act from a newer head")])
def test_a_head_names_its_outputs_in_its_classes_file(backend, monkeypatch, extra):
    # A head's outputs are the acts its classes file names, in order (no file:
    # the model's own acts). An act it names lands at its place in ACTS; one
    # it doesn't reads 0; a name this plugin doesn't know is skipped.
    fds = backend.ACTS.index("fingers during sex")
    n = len(backend.MODEL_ACTS)
    assert backend.ACTS[:n] == backend.MODEL_ACTS and fds >= n
    names = list(backend.MODEL_ACTS) + list(extra or ())

    def acts_at(t):
        return [0.01] * n

    class Head:
        def scores(self, rows):
            return [[0.01] * n + [0.9] * len(extra or ()) for _ in rows]

    cut, settings = fake_scene(
        backend, monkeypatch, acts_at, settings={"accurateModel": True}, head=True
    )
    if extra is not None:
        entry = {"path": "models/test-head.json", "url": "u", "sha256": "x", "size": 1}
        backend.write_json(backend.target_of(entry), {"classes": names})
        monkeypatch.setitem(backend.MODELS["accurate"]["head"], "classes", entry)
    monkeypatch.setattr(backend, "_scorer", {})
    monkeypatch.setattr(backend, "head_scorer", lambda: Head())
    row = backend.scan_timeline("1", {})
    scores = [a for t, a in row["frames"] if a is not None and t % 10 == 0]
    assert scores and all(len(a) == len(backend.ACTS) for a in scores)
    assert {a[fds] for a in scores} == ({90} if extra else {0})
    assert "fingers during sex" in backend.SHOWN_ACTS


def test_a_classes_file_must_start_with_the_models_acts(backend, monkeypatch):
    entry = {"path": "models/bad-head.json", "url": "u", "sha256": "x", "size": 1}
    backend.write_json(backend.target_of(entry), {"classes": ["kissing", "nothing yet"]})
    monkeypatch.setitem(backend.MODEL.setdefault("head", {}), "classes", entry)
    monkeypatch.setattr(backend, "_scorer", {})
    with pytest.raises(ValueError, match="model's own acts"):
        backend.head_classes()


def test_every_act_has_a_label_colour_and_use(backend):
    assert len(set(backend.ACTS)) == len(backend.ACTS)
    for act in (*backend.ACTS, backend.CUMSHOT):
        info = backend.ACT_INFO[act]
        assert info["label"] and info["colour"].startswith("#") and info["use"] in ("marker", "timeline", "dropped", "internal")
    shown = [backend.ACT_INFO[a]["colour"] for a in backend.SHOWN_ACTS if a != backend.CUMSHOT and a not in backend.DROPPED]
    assert len(set(shown)) == len(shown)  # a shade of its own for every lane
    assert backend.DROPPED == ("rimming",)
    assert {"handjob", "fingering", "fingers during sex"} <= set(backend.UNMARKED)
    for act in backend.ACTS:   # a subact's parent is an act of its own, never itself a subact
        parent = backend.ACT_INFO[act].get("parent")
        assert parent is None or (parent in backend.MODEL_ACTS and not backend.ACT_INFO[parent].get("parent"))
    assert backend.SUBACTS["cowgirl"] == ("reverse cowgirl",) and backend.tag_names("reverse cowgirl") == ["Reverse Cowgirl"]
    assert backend.tag_names("oral on her")[0] == "Pussy Licking" and backend.tag_names("kissing") == ["Kissing"]


def test_a_timeline_saved_before_new_acts_still_makes_markers(backend):
    # Frames saved with the model's acts only (before EXTRA_ACTS grew) are
    # padded when read: markers, the timeline view and stored scores work.
    n = len(backend.MODEL_ACTS)
    assert len(backend.ACTS) > n
    oral = backend.MODEL_ACTS.index("oral on him")
    frames = [[t, [0.95 if (j == oral and 300 <= t < 700) else 0.01 for j in range(n)]] for t in range(0, 1800, 10)]
    model = backend.timeline_id(backend.size_of({}), 10)
    backend.save_timeline("5", model, 1800, dict(frames), {}, 1)
    row = backend.load_timeline("5")
    assert all(len(a) == len(backend.ACTS) for t, a in row["frames"] if a is not None)
    plan = backend.propose_markers(row["frames"], 1800, 10, {}, 0.8)
    assert [(m["act"], m["from"]) for m in plan] == [("oral on him", 300)]


def test_timeline_head_scores_the_grid(backend, monkeypatch):
    # The model alone sees kissing from 100 s; the head (reading a frame with
    # the ones 10 s either side) only once their mean time is 300 s. The head
    # picks the grid step, the model's own scores narrow the start inside it.
    kiss = backend.ACTS.index("kissing")

    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        acts[kiss] = 0.95 if t >= 100 else 0.01
        return acts

    class Head:
        def scores(self, rows):
            out = []
            for row in rows:
                acts = [0.01] * len(backend.ACTS)
                acts[kiss] = 0.95 if row[backend.MODELS["accurate"]["embedding"]] >= 300 else 0.01  # the mean's time
                out.append(acts)
            return out

    cut, settings = fake_scene(
        backend, monkeypatch, acts_at, settings={"accurateModel": True}, head=True
    )
    monkeypatch.setattr(backend, "head_scorer", lambda: Head())
    backend.analyse_scene("1", {})  # the start search's frames must not seed the grid
    cut.clear()
    row = backend.scan_timeline("1", {})
    assert "+nb/x10" in row["model"]
    assert 290 < row["firsts"]["kissing"] <= 300
    shown = dict((t, a) for t, a in row["frames"])
    assert shown[200][kiss] == 1 and shown[300][kiss] == 95  # the head's, in percent
    assert len(cut) < 1800 / 10 + 20  # the head reads the grid: no extra frames
    # A paused scan resumes with the head's saved frames and finds the same.
    whole = row["firsts"]
    backend.save_timeline("1", row["model"], 1800, {}, {}, 0)
    calls = iter([False] * 10 + [True] + [False] * 1000)
    monkeypatch.setattr(backend, "page_waiting", lambda scene_id: next(calls))
    with pytest.raises(backend.Paused):
        backend.scan_timeline("1", {}, yields=True)
    cut.clear()
    assert backend.scan_timeline("1", {})["firsts"] == whole
    assert len(cut) < 1800 / 10 - 40 + 10  # the rest, and the frames either side again
    # A spacing that doesn't divide 10 s: the model's own scores.
    settings["timelineSpacing"] = 15
    row = backend.scan_timeline("1", {})
    assert "+nb" not in row["model"] and row["firsts"]["kissing"] <= 100


def test_dropped_acts_neither_count_nor_show(backend, monkeypatch):
    # Rimming everywhere: no stage counts it, the timeline finds no start for
    # it, and the view hides it, also from a timeline saved before the drop.
    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        acts[backend.ACTS.index("rimming")] = 0.95
        return acts

    assert all("rimming" not in acts for acts in backend.STAGES.values())
    assert backend.stage_of({"startStage": "acts: rimming"}) == "oral"
    assert backend.stage_score(acts_at(0), "anything") < 0.5
    fake_scene(backend, monkeypatch, acts_at)
    row = backend.scan_timeline("1", {})
    assert "rimming" not in row["firsts"]
    j = backend.ACTS.index("rimming")
    old = dict(row, firsts={"rimming": 0.0})
    monkeypatch.setattr(backend, "load_timeline", lambda scene_id: old)
    view = backend.timeline_view({"scene_id": "1"}, {})
    assert view["state"] == "done" and view["firsts"] == {}
    assert all(a[j] == 0 for _, a in view["frames"] if a is not None)


def test_timeline_view_queues_an_unscanned_scene_first(backend, monkeypatch):
    fake_scene(backend, monkeypatch, lambda t: [0.0] * len(backend.ACTS))
    started = []
    monkeypatch.setattr(backend, "start_worker", lambda server: started.append(server))
    backend.queue_scene("9", {}, priority=0)
    assert backend.timeline_view({"scene_id": "5"}, {"Port": 1})["state"] == "queued"
    with backend.cache() as connection:
        order = connection.execute(
            "SELECT scene_id FROM pending ORDER BY priority DESC, added_at"
        ).fetchall()
    assert [r[0] for r in order] == ["5", "9"] and started[-1] == {"Port": 1}
    monkeypatch.setattr(backend, "settings_now", lambda server: {"disableTimeline": True})
    assert backend.timeline_view({"scene_id": "5"}, {}) == {"state": "off"}


def test_the_worker_finds_the_start_then_the_timeline(backend, monkeypatch):
    fake_scene(backend, monkeypatch, lambda t: [0.0] * len(backend.ACTS))
    done = []
    monkeypatch.setattr(
        backend, "analyse_scene", lambda scene_id, server: done.append(("start", scene_id))
    )
    monkeypatch.setattr(
        backend,
        "scan_timeline",
        lambda scene_id, server, yields=False: done.append(("timeline", scene_id)),
    )
    monkeypatch.setattr(backend, "lower_priority", lambda: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    with backend.cache() as connection:
        connection.execute("INSERT INTO pending (scene_id, added_at) VALUES ('4', 'a')")
    backend.worker()
    assert done == [("start", "4"), ("timeline", "4")]


def test_frames_from_the_start_search_dont_pass_for_a_scan(backend, monkeypatch):
    fake_scene(backend, monkeypatch, lambda t: [0.0] * len(backend.ACTS))
    started = []
    monkeypatch.setattr(backend, "start_worker", lambda server: started.append(1))
    backend.analyse_scene("3", {})  # saves its frames to the timeline, waiting
    assert backend.load_timeline("3")["state"] == 3
    assert backend.timeline_view({"scene_id": "3"}, {})["state"] == "queued" and started


def test_a_page_request_pauses_a_background_scan(backend, monkeypatch):
    cut, _ = fake_scene(backend, monkeypatch, lambda t: [0.0] * len(backend.ACTS))
    monkeypatch.setattr(backend, "lower_priority", lambda: None)
    monkeypatch.setattr(backend, "done_ids", lambda ids, model: set(ids))  # starts known
    monkeypatch.setattr(backend, "start_worker", lambda server: None)
    order, asked = [], []
    scan, save = backend.scan_timeline, backend.save_timeline

    def tracked(scene_id, server, yields=False):
        order.append(scene_id)
        return scan(scene_id, server, yields)

    def saving(*args, **kwargs):
        save(*args, **kwargs)
        if args[0] == "1" and args[5] == 0 and not asked:
            asked.append(1)  # a page opens scene 2 while scene 1 scans in the background
            backend.queue_scene("2", {}, priority=2_000_000_000)

    monkeypatch.setattr(backend, "scan_timeline", tracked)
    monkeypatch.setattr(backend, "save_timeline", saving)
    with backend.cache() as connection:
        connection.execute("INSERT INTO pending (scene_id, added_at) VALUES ('1', 'a')")
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    backend.worker()
    assert order == ["1", "2", "1"]  # paused for scene 2, then resumed
    assert backend.load_timeline("1")["state"] == 1 and backend.load_timeline("2")["state"] == 1
    # Each scene's frames cut once: the resumed scan kept the frames it had.
    assert len(cut) == 2 * len(set(cut))


def test_walk_back_moves_the_start_over_a_fairly_clear_opening(backend):
    # Clear act from 300 s; a fairly clear opening (.6) from 250 s, one dip at 270 s; build-up (.3) before.
    def score_one(t):
        return 0.95 if t >= 300 else 0.6 if t >= 250 and t != 270 else 0.3
    assert backend.walk_back(300, score_one) == 250
    # Two dips in a row end the walk; a blank frame is bridged like a dip.
    assert backend.walk_back(300, lambda t: 0.9 if t in (300, 290) else 0.2) == 290
    assert backend.walk_back(300, lambda t: None if t == 290 else 0.7 if t >= 200 else 0.1) == 200
    # Never before 0, never more than walk_max_s, and off when walk_low is unset.
    assert backend.walk_back(30, lambda t: 0.9) == 0
    assert backend.walk_back(1000, lambda t: 0.9) == 1000 - backend.RULE["walk_max_s"]
    assert backend.walk_back(300, lambda t: 0.9, {**backend.RULE, "walk_low": None}) == 300


def test_refine_narrows_block_starts_and_keeps_them(backend, monkeypatch):
    # Cowgirl from 905 s: the grid sees it first at 910 s, after 900 s below the line.
    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        if t >= 905:
            acts[backend.ACTS.index("cowgirl")] = 0.95
        return acts

    cut, _ = fake_scene(backend, monkeypatch, acts_at, head=False)
    backend.scan_timeline("1", {})
    frames_before = backend.load_timeline("1")["frames"]
    cut.clear()
    spans = [["cowgirl", 900, 910], ["nonsense", 1, 2], ["cowgirl", 5, 1]]
    out = backend.refine_starts({"scene_id": "1", "spans": spans}, {})
    assert cut == [905.0, 902.5]  # two rounds, one middle each; bad spans skipped
    assert out == {"starts": [["cowgirl", 910.0, 905.0]]}
    assert backend.load_timeline("1")["frames"] == frames_before  # the probes don't join the frames
    assert backend.timeline_view({"scene_id": "1"}, {})["refined"] == [["cowgirl", 910.0, 905.0]]
    assert backend.refine_starts({"scene_id": "1", "spans": []}, {}) == {"starts": []}


def test_markers_one_position_at_a_time_from_the_first_sure_frame(backend):
    # The plugin page's old proposeMarkers case: a short dip doesn't split a
    # position, a clear change does; a 10 s facial is no marker.
    A = backend.ACTS

    def frame(**scores):
        row = [0] * len(A)
        for act, v in scores.items():
            row[A.index(act.replace("_", " "))] = v
        return row

    frames = []
    for t in range(0, 300, 10):
        cow = (40 if t == 100 else 92) if 50 <= t < 150 else 5
        mis = 70 if t == 100 else 90 if 160 <= t < 260 else 5
        frames.append([t, frame(kissing=95 if t < 50 else 5, cowgirl=cow, missionary=mis, facial=90 if t == 120 or t >= 260 else 0)])
    frames.append([105, frame(missionary=99)])  # a search frame off the grid
    assert backend.position_stretches(sorted((float(t), a) for t, a in frames), 10) == [
        ("cowgirl", 50.0, 150.0),
        ("missionary", 150.0, 300.0),
    ]
    markers = backend.propose_markers(frames, 300, 10, {}, 0.8)
    assert [(m["act"], m["from"], m["to"], m["lo"]) for m in markers] == [
        ("kissing", 0.0, 50.0, None),
        ("cowgirl", 50.0, 150.0, 40.0),
        ("missionary", 160.0, 300.0, 150.0),  # its stretch holds from 2:30; it shows from 2:40
        ("cumshot", 250.0, 300.0, 250.0),  # 10 s of lead-up before the cum shows at 4:20
    ]
    assert markers[3]["kind"] == "facial"  # the four finishes are one cum shot; its kind a second tag
    again = backend.propose_markers(frames, 295, 10, {("cowgirl", 50.0): 43.75}, 0.8)
    assert [(m["act"], m["from"], m["grid"]) for m in again][1] == ("cowgirl", 43.75, 50.0)
    assert again[-1]["to"] == 295  # no later than the scene's end
    long = backend.propose_markers([[t, frame(facial=95 if t >= 200 else 0)] for t in range(0, 300, 10)], 300, 10, {}, 0.8)
    assert [(m["act"], m["from"], m["doubt"]) for m in long] == [("cumshot", 190.0, False)]  # 100 s: cum stays in view; the start is the finish
    # A finish mid-scene and another near the end: the late one is the likelier, the early one waits for a tick.
    two = backend.propose_markers([[t, frame(facial=95 if 100 <= t < 140 else 60 if t in (270, 280) else 0)] for t in range(0, 300, 10)], 300, 10, {}, 0.8)
    assert [(m["act"], m["from"], m["doubt"]) for m in two] == [("cumshot", 90.0, True), ("cumshot", 260.0, False)]  # the tail one from the fallback, lead included
    short = backend.propose_markers([[t, frame(facial=95 if t >= 260 else 0)] for t in range(0, 300, 10)], 300, 10, {("cumshot", 260.0): 256.0}, 0.8)
    assert [(m["act"], m["from"], m["grid"], m["doubt"]) for m in short] == [("cumshot", 246.0, 260.0, False)]  # lead from the narrowed start; the lead-up is no doubt
    brief = backend.propose_markers([[t, frame(facial=60 if t in (270, 280) else 0, in_mouth=55 if t == 280 else 0)] for t in range(0, 300, 10)], 300, 10, {}, 0.8)
    assert [(m["act"], m["from"], m["to"], m["lo"], m["kind"]) for m in brief] == [("cumshot", 260.0, 290.0, None, "facial")]  # short, below .8: found from the end
    assert backend.propose_markers([[t, frame(facial=60 if t == 100 else 0)] for t in range(0, 300, 10)], 300, 10, {}, 0.8) == []  # not in the last quarter
    rows = sorted((float(t), r) for t, r in [[t, frame(facial=60 if t in (270, 280) else 0)] for t in range(0, 300, 10)])
    assert backend.act_blocks(rows, 300, 10, 0.8) == [("cumshot", 270.0, 290.0, True)]  # flagged, so the timeline shows it as the fallback's
    both = backend.propose_markers([[t, frame(facial=90 if t >= 260 else 60 if t == 200 else 0)] for t in range(0, 300, 10)], 300, 10, {}, 0.8)
    assert [m["from"] for m in both] == [250.0]  # the usual rule found one: no fallback
    early = backend.propose_markers([[t, frame(facial=95 if t < 40 else 0)] for t in range(0, 300, 10)], 300, 10, {}, 0.8)
    assert early[0]["from"] == 0.0  # never before the scene starts
    # Two finishes at once (they look alike as the cum shows): one marker, the likelier kind.
    pair = backend.propose_markers([[t, frame(facial=85 if t >= 260 else 0, in_mouth=92 if t >= 260 else 0)] for t in range(0, 300, 10)], 300, 10, {}, 0.8)
    assert [(m["act"], m["kind"]) for m in pair] == [("cumshot", "in mouth")]
    assert backend.tag_names("oral on her") == ["Pussy Licking", "Cunnilingus"]
    assert backend.tag_names("in mouth") == ["Cum in mouth"]
    tags = [{"id": "1", "name": "cunnilingus", "aliases": []}, {"id": "2", "name": "Licking", "aliases": ["pussy licking"]}]
    assert backend.match_tag(tags, ["Pussy Licking", "Cunnilingus"])["id"] == "2"  # the first name wins, as a name or an alias


class FakeStash:
    """Stash's GraphQL for the marker code: tags, a scene's tags, markers and
    custom fields; records every mutation."""

    def __init__(self, backend, duration, settings):
        self.backend, self.duration, self.settings = backend, duration, settings
        self.tags = [{"id": "7", "name": "Cowgirl", "aliases": []}]
        self.scene_tags: list[str] = []
        self.markers: list[dict] = []
        self.fields: dict = {}
        self.calls: list[str] = []

    def __call__(self, server, query, variables):
        name = query.split("(")[0].split()[-1] if "(" in query.split("{")[0] else ""
        self.calls.append(name)
        v = variables
        if "AutoSeekMarkContext" in query:
            tag = {t["id"]: t for t in self.tags}
            return {"findScene": {"id": v["id"], "tags": [tag[i] for i in self.scene_tags],
                                  "scene_markers": self.markers, "custom_fields": dict(self.fields)},
                    "findTags": {"tags": list(self.tags)}}  # fmt: skip
        if "tagCreate" in query:
            self.tags.append({"id": str(100 + len(self.tags)), "name": v["name"], "aliases": []})
            return {"tagCreate": {"id": self.tags[-1]["id"]}}
        if "sceneMarkerCreate" in query:
            i = v["input"]
            self.markers.append({"id": str(500 + len(self.markers)), "seconds": i["seconds"], "end_seconds": i.get("end_seconds"),
                                 "title": i["title"], "primary_tag": {"id": i["primary_tag_id"]},
                                 "tags": [{"id": t} for t in i["tag_ids"]]})  # fmt: skip
            return {"sceneMarkerCreate": {"id": self.markers[-1]["id"]}}
        if "AutoSeekMarkCheck" in query:
            return {"findScene": {"scene_markers": [dict(m) for m in self.markers]}, "findTags": {"tags": list(self.tags)}}
        if "sceneMarkerUpdate" in query:
            for m in self.markers:
                if m["id"] == v["input"]["id"]:
                    m["tags"] = [{"id": t} for t in v["input"]["tag_ids"]]
                    if "seconds" in v["input"]:
                        m["seconds"] = v["input"]["seconds"]
                    if "primary_tag_id" in v["input"]:
                        m["primary_tag"] = {"id": v["input"]["primary_tag_id"]}
            return {"sceneMarkerUpdate": {"id": v["input"]["id"]}}
        if "sceneMarkerDestroy" in query:
            self.markers = [m for m in self.markers if m["id"] != v["id"]]
            return {"sceneMarkerDestroy": True}
        if "bulkSceneUpdate" in query:
            ids = v["input"]["tag_ids"]["ids"]
            if v["input"]["tag_ids"]["mode"] == "ADD":
                self.scene_tags += [i for i in ids if i not in self.scene_tags]
            else:
                self.scene_tags = [i for i in self.scene_tags if i not in ids]
            return {"bulkSceneUpdate": [{"id": "1"}]}
        if "sceneUpdate" in query:
            cf = v["input"]["custom_fields"]
            self.fields.update(cf.get("partial") or {})
            for key in cf.get("remove") or []:
                self.fields.pop(key, None)
            return {"sceneUpdate": {"id": "1"}}
        if "AutoSeekField" in query:
            return {"findScene": {"custom_fields": dict(self.fields)}}
        return {
            "findScene": {"files": [{"path": "/v.mp4", "duration": self.duration}]},
            "configuration": {"general": {"previewSegments": 12}, "plugins": {"auto-seek": self.settings}},
        }


def test_markers_added_after_a_scan_once_and_taken_back(backend, monkeypatch):
    # Cowgirl from 905 s to 1200 s; a facial mid-scene (doubted) and a 90 s one at the end.
    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        if 905 <= t < 1200:
            acts[backend.ACTS.index("cowgirl")] = 0.95
        if 1250 <= t < 1300 or t >= 1710:
            acts[backend.ACTS.index("facial")] = 0.95
        return acts

    settings = {"autoMarkers": True, "autoTags": True}
    fake_scene(backend, monkeypatch, acts_at, settings=settings)
    stash = FakeStash(backend, 1800, settings)
    monkeypatch.setattr(backend, "stash_query", stash)
    assert backend.work_on("1", {}, settings) == "start+timeline+markers"
    cow = [m for m in stash.markers if m["primary_tag"]["id"] == "7"]
    auto = backend.match_tag(stash.tags, ["Auto Seek"])["id"]
    assert len(stash.markers) == 2 and len(cow) == 1  # the mid-scene facial isn't added
    assert 905 <= cow[0]["seconds"] < 906 and cow[0]["end_seconds"] == 1200.0  # narrowed from 910 s
    assert cow[0]["tags"] == [{"id": auto}]
    facial = backend.match_tag(stash.tags, ["Facial"])["id"]
    cumshot = backend.match_tag(stash.tags, ["Cumshot"])["id"]
    assert stash.scene_tags == ["7", cumshot, facial]  # scene tags: each act with a marker, a cum shot's kind too
    assert stash.fields == {"auto_seek_tags": "Cowgirl, Cumshot, Facial"}
    view = backend.timeline_view({"scene_id": "1"}, {})
    assert [m[:2] for m in view["marks"]["markers"]] == [["500", "cowgirl"], ["501", "cumshot"]] and view["marking"] is False
    # Once per scene: the review list shows it as added, a second run adds nothing.
    proposal = backend.markers_view({"scene_id": "1"}, {})
    assert [(m["act"], m["added"], m["doubt"]) for m in proposal["markers"]] == [("cowgirl", "500", False), ("cumshot", None, True), ("cumshot", "501", False)]
    assert backend.auto_marks("1", {}, settings) == {"markers": 0, "tags": 0}
    # Undo takes back exactly that; the scene doesn't get them again.
    assert backend.undo_view({"scene_id": "1"}, {}) == {"markers": 2, "tags": 3}  # the cum shot with its kind tag is untouched, so it goes too
    assert stash.markers == [] and stash.scene_tags == [] and stash.fields == {}
    assert backend.auto_marks("1", {}, settings) == {"markers": 0, "tags": 0}
    assert stash.markers == []


def test_a_run_marks_every_scene_a_stash_filter_matches(backend, monkeypatch):
    # The Scenes page's filter (Stash's own scene_filter and search text) picks
    # the scenes; the run's progress is one count and its markers remember it.
    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        if 905 <= t < 1200:
            acts[backend.ACTS.index("cowgirl")] = 0.95
        return acts

    settings = {"onlyTag": "Favourite"}
    fake_scene(backend, monkeypatch, acts_at, settings=settings)
    stash = FakeStash(backend, 1800, settings)
    asked = []

    def query(server, q, variables):
        if "AutoSeekFilter" in q:
            asked.append(variables)
            return {"findScenes": {"count": 2, "scenes": [{"id": "1"}, {"id": "2"}]}}
        return stash(server, q, variables)

    monkeypatch.setattr(backend, "stash_query", query)
    monkeypatch.setattr(backend, "start_worker", lambda server: None)
    look = {"scene_filter": {"studios": {"value": ["7"], "modifier": "INCLUDES"}}, "q": "beach"}
    assert backend.filter_check(look, {}) == {"total": 2, "scanned": 0, "marked": 0, "timeline": True}
    assert asked[-1] == {"f": look["scene_filter"], "ff": {"per_page": -1, "q": "beach"}}
    out = backend.start_run({**look, "name": "Beach", "markers": True}, {})
    assert {k: out[k] for k in ("name", "total", "queued", "done", "finished")} == {"name": "Beach", "total": 2, "queued": 2, "done": 0, "finished": False}
    backend.work_on("1", {}, settings)
    backend.finish_queued("2", "failed", {"markers": 0, "tags": 0, "error": "gone"})
    status = backend.run_status({"run_id": out["run_id"]}, {})
    assert {k: status[k] for k in ("queued", "done", "failed", "added", "finished")} == {
        "queued": 0, "done": 1, "failed": 1, "added": {"markers": 1, "tags": 0}, "finished": True}  # fmt: skip
    assert backend.marker_run("1")["markers"] and backend.cache().execute("SELECT run_id FROM marker_run WHERE scene_id = '1'").fetchone()[0] == out["run_id"]
    assert [r["name"] for r in backend.runs_view({}, {})["runs"]] == ["Beach"]
    # A later run over the same scene takes it over; the first still counts it as finished.
    second = backend.start_run({"ids": ["1"]}, {})
    assert second["name"] == "1 scene" and backend.run_status({"run_id": out["run_id"]}, {})["done"] == 1


def test_a_run_pauses_resumes_cancels_and_undoes(backend, monkeypatch):
    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        if 905 <= t < 1200:
            acts[backend.ACTS.index("cowgirl")] = 0.95
        return acts

    settings = {}
    fake_scene(backend, monkeypatch, acts_at, settings=settings)
    stash = FakeStash(backend, 1800, settings)
    monkeypatch.setattr(backend, "stash_query", stash)
    monkeypatch.setattr(backend, "start_worker", lambda server: None)
    run = backend.start_run({"ids": ["1", "2"], "markers": True}, {})["run_id"]
    pending = lambda: sorted(r[0] for r in backend.cache().execute("SELECT scene_id FROM pending"))
    act = lambda action: backend.run_action({"run_id": run, "action": action}, {})
    out = act("pause")
    assert (out["paused"], out["queued"], out["finished"], pending()) == (2, 0, False, [])
    out = act("resume")
    assert (out["paused"], out["queued"], pending()) == (0, 2, ["1", "2"])
    backend.work_on("1", {}, settings)
    assert len(stash.markers) == 1
    out = act("cancel")
    assert (out["done"], out["cancelled"], out["finished"]) == (1, 1, True) and "2" not in pending()  # (the worker loop clears scene 1)
    out = act("undo")  # takes back exactly what this run added
    assert out["undone"] == {"markers": 1, "tags": 0} and stash.markers == []
    with pytest.raises(ValueError):
        act("explode")


def test_the_check_page_changes_moves_and_removes_a_runs_markers(backend, monkeypatch):
    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        if 905 <= t < 1200:
            acts[backend.ACTS.index("cowgirl")] = 0.95
        if 300 <= t < 500:
            acts[backend.ACTS.index("oral on him")] = 0.95
        return acts

    settings = {}
    fake_scene(backend, monkeypatch, acts_at, settings=settings)
    stash = FakeStash(backend, 1800, settings)
    monkeypatch.setattr(backend, "stash_query", stash)
    monkeypatch.setattr(backend, "start_worker", lambda server: None)
    run = backend.start_run({"ids": ["1"], "markers": True}, {})["run_id"]
    backend.work_on("1", {}, settings)
    assert backend.run_scene_list({"run_id": run}, {})["scenes"] == [{"scene_id": "1", "markers": 2, "checked": False}]
    view = backend.check_view({"scene_id": "1"}, {})
    assert [(m["act"], m["auto"]) for m in view["markers"]] == [("oral on him", True), ("cowgirl", True)]
    assert ["reverse cowgirl", "Reverse cowgirl"] in view["acts"] and ["handjob", "Handjob"] not in view["acts"]
    auto = backend.match_tag(stash.tags, [backend.AUTO_TAG])["id"]
    cowgirl = view["markers"][1]["id"]
    # Changed to doggy: the viewer's own now (no Auto Seek tag, out of the record), a Doggy marker.
    view = backend.edit_mark({"scene_id": "1", "marker_id": cowgirl, "act": "doggy style"}, {})
    m = next(m for m in view["markers"] if m["id"] == cowgirl)
    assert (m["act"], m["auto"]) == ("doggy style", False)
    assert auto not in [t["id"] for t in next(x for x in stash.markers if x["id"] == cowgirl)["tags"]]
    # Moved 5 s earlier, still listed.
    view = backend.edit_mark({"scene_id": "1", "marker_id": cowgirl, "from": m["from"] - 5}, {})
    assert next(m for m in view["markers"] if m["id"] == cowgirl)["from"] == m["from"] - 5
    # Removing Auto Seek's own: taken back like Undo, so it won't come back.
    blowjob = view["markers"][0]["id"]
    view = backend.edit_mark({"scene_id": "1", "marker_id": blowjob, "remove": True}, {})
    assert [m["id"] for m in view["markers"]] == [cowgirl] and backend.marker_run("1")["rejected"]
    assert backend.check_scene({"scene_id": "1"}, {})["checked"] and backend.check_view({"scene_id": "1"}, {})["checked"]
    assert backend.run_scene_list({"run_id": run}, {})["scenes"][0]["checked"] is True


def test_scene_windows_are_the_scene_heads_training_windows(backend):
    # As in the training labels: anchored on the first act, else on shares of the scene.
    assert backend.scene_windows(1800, 300) == {"settings": (300, 1795), "pov": (10, 1795), "undress": (150, 420), "before": (15, 270)}
    assert backend.scene_windows(1000, 20) == {"settings": (150, 995), "pov": (10, 995), "undress": (50, 250), "before": (10, 150)}
    times = backend.scene_times(1800, 300)
    assert [len(times[w]) for w in backend.SCENE_WINDOWS] == [4, 4, 4, 4] and times["before"][0] == 46.88


def test_scene_frames_are_masked_and_read_one_by_one(backend, monkeypatch):
    # The top and bottom strips go to the fill colour; the rest is untouched.
    pixels = bytes(range(256)) * (224 * 224 * 3 // 256)
    out = backend.masked(pixels, {"top": 22, "bottom": 36, "fill": [128, 128, 128]})
    row = 224 * 3
    assert len(out) == len(pixels) and set(out[: 22 * row]) == {128} and set(out[188 * row :]) == {128}
    assert out[22 * row : 188 * row] == pixels[22 * row : 188 * row]
    # A head that reads frames gets the 16 embeddings in window order; a blank grab borrows the nearest good frame.
    info = {"input": "frames", "positions": [3 / 16, 7 / 16, 11 / 16, 15 / 16]}
    monkeypatch.setattr(backend, "scene_info", lambda: info)
    times = backend.scene_times(1800, 300)
    assert times["settings"][0] == round(300 + 1495 * 3 / 16, 2)

    class F:
        emb: dict = {}

        def score(self, ts):
            for n, t in enumerate(ts):
                self.emb[t] = None if n == 5 else [float(n), 1.0]

    x = backend.scene_features(F(), 1800, 300)
    assert len(x) == 32 and x[0:2] == [0.0, 1.0] and x[10] != 5.0 and x[11] == 1.0  # frame 5 was blank: another frame stands in


def test_scene_tags_are_written_from_their_bars_and_undone(backend, monkeypatch):
    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        if 905 <= t < 1200:
            acts[backend.ACTS.index("cowgirl")] = 0.95
        return acts

    settings = {"autoTags": True}
    fake_scene(backend, monkeypatch, acts_at, settings=settings)
    stash = FakeStash(backend, 1800, settings)
    stash.tags.append({"id": "40", "name": "bedroom", "aliases": []})
    monkeypatch.setattr(backend, "stash_query", stash)
    monkeypatch.setattr(backend, "scene_info", lambda: {"tags": ["Bedroom", "POV", "Hospital"], "bars": {"Bedroom": {"bar": 0.8}, "POV": {"bar": 0.7}}})
    monkeypatch.setattr(backend, "scene_scores", lambda scene_id, server, settings: {"Bedroom": 0.93, "POV": 0.4, "Hospital": 0.99})
    monkeypatch.setattr(backend, "scene_scores_cached", lambda scene_id: {"Bedroom": 0.93, "POV": 0.4, "Hospital": 0.99})
    monkeypatch.setitem(backend.MODEL, "scene", {"path": "models/scene.onnx", "classes": {"path": "models/scene.json"}})
    monkeypatch.setattr(backend.os.path, "isfile", lambda path: True)
    assert backend.scene_tag_picks({"Bedroom": 0.93, "POV": 0.4, "Hospital": 0.99}) == ["Bedroom"]  # Hospital has no bar: never written
    backend.work_on("1", {}, settings)  # scans, then marks
    assert len(stash.scene_tags) == 2 and "40" in stash.scene_tags  # Cowgirl (the act) and Bedroom (the scene)
    assert "bedroom" in stash.fields["auto_seek_tags"]  # Stash's own tag name
    # The Mark dialog lists it too (as on the scene now), and saving one from there is allowed.
    chips = backend.scene_proposal("1", {}, settings)["tags"]
    scene = [t for t in chips if t.get("scene")]
    assert [(t["tag"]["name"], t["maybe"], t["has"]) for t in scene] == [("bedroom", False, True), ("POV", True, False)]  # POV .4 >= half its bar
    backend.undo_view({"scene_id": "1"}, {})
    assert stash.scene_tags == []


def fake_strips(backend, monkeypatch, size="accurate"):
    """A strip layer that sees a bra from 5:00 to 6:30 (the embedding says when the frame was cut); Bedroom has no bar (never shown)."""
    monkeypatch.setitem(backend.MODELS[size], "strip", {"path": "models/strip.onnx", "classes": {"path": "models/strip.json"}})
    monkeypatch.setattr(backend, "strip_info", lambda: {"tags": ["Bra", "Bedroom", "Heels"], "bars": {"Bra": {"bar": 0.5}, "Heels": {"bar": 0.6}}})
    ready = {"on": True}
    monkeypatch.setattr(backend, "strip_ready", lambda: ready["on"] and "strip" in backend.MODEL)
    calls = []

    class Strip:
        def scores(self, rows):
            calls.append(len(rows))
            return [[0.9 if 300 <= row[0] < 390 else 0.1, 0.99, 0.2] for row in rows]

    monkeypatch.setattr(backend, "strip_scorer", lambda: Strip())
    return ready, calls


def test_seen_strips_come_from_the_timeline_scans_own_frames(backend, monkeypatch):
    n = len(backend.MODEL_ACTS)

    class Head:
        def scores(self, rows):
            return [[0.01] * n for _ in rows]

    cut, settings = fake_scene(backend, monkeypatch, lambda t: [0.01] * len(backend.ACTS), settings={"accurateModel": True}, head=True)
    monkeypatch.setattr(backend, "_scorer", {})
    monkeypatch.setattr(backend, "head_scorer", lambda: Head())
    _, calls = fake_strips(backend, monkeypatch)
    backend.scan_timeline("1", {})
    got = backend.load_strips("1")
    assert got["state"] == 1 and len(got["frames"]) == len(backend.timeline_grid(1800, 10))
    assert got["frames"][300.0] == [90, 20] and got["frames"][0.0] == [10, 20]  # Bra, Heels: the tags with a bar
    cuts = len(cut)
    assert not backend.strips_wanted("1", settings)
    view = backend.timeline_view({"scene_id": "1"}, {})
    seen = view["seen"]
    assert seen["state"] == "done" and seen["tags"] == ["Bra", "Heels"] and seen["bars"] == [50, 60]
    lit = [t for t, s in seen["frames"] if s[0] >= seen["bars"][0]]
    assert lit == [300.0, 310.0, 320.0, 330.0, 340.0, 350.0, 360.0, 370.0, 380.0]
    assert len(cut) == cuts and not backend.queued("1")  # nothing cut again, nothing queued


def test_a_scene_scanned_before_the_strips_gets_them_in_the_background(backend, monkeypatch):
    cut, settings = fake_scene(backend, monkeypatch, lambda t: [0.01] * len(backend.ACTS), settings={"accurateModel": True})
    ready, calls = fake_strips(backend, monkeypatch)
    ready["on"] = False
    backend.scan_timeline("1", {})
    assert backend.load_strips("1") is None
    assert backend.timeline_view({"scene_id": "1"}, {})["seen"] is None  # no strip layer: nothing about strips
    ready["on"] = True
    monkeypatch.setattr(backend, "start_worker", lambda server: None)
    assert backend.strips_wanted("1", settings)
    view = backend.timeline_view({"scene_id": "1"}, {})
    assert view["state"] == "done" and view["seen"]["state"] == "pending" and backend.queued("1")
    assert "+strips" in backend.work_on("1", {}, settings)
    grid = backend.timeline_grid(1800, 10)
    assert sum(calls) == len(grid) and set(grid) <= set(cut)  # each grid frame read once for its strips
    assert backend.timeline_view({"scene_id": "1"}, {})["seen"]["state"] == "done"
    assert not backend.strips_wanted("1", settings)


def test_strips_never_fail_the_timeline_scan(backend, monkeypatch):
    n = len(backend.MODEL_ACTS)

    class Head:
        def scores(self, rows):
            return [[0.01] * n for _ in rows]

    class Broken:
        def scores(self, rows):
            raise RuntimeError("bad strip file")

    fake_scene(backend, monkeypatch, lambda t: [0.01] * len(backend.ACTS), settings={"accurateModel": True}, head=True)
    monkeypatch.setattr(backend, "_scorer", {})
    monkeypatch.setattr(backend, "head_scorer", lambda: Head())
    fake_strips(backend, monkeypatch)
    monkeypatch.setattr(backend, "strip_scorer", lambda: Broken())
    row = backend.scan_timeline("1", {})
    assert row["state"] == 1  # the timeline is done; its strips are left to the background
    assert (backend.load_strips("1") or {"state": 0})["state"] == 0


def test_scenes_page_selection_marks_after_the_scan(backend, monkeypatch):
    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        if 905 <= t < 1200:
            acts[backend.ACTS.index("cowgirl")] = 0.95
        return acts

    settings = {"onlyTag": "Favourite"}  # no automatic runs; the selection still marks
    fake_scene(backend, monkeypatch, acts_at, settings=settings)
    stash = FakeStash(backend, 1800, settings)
    monkeypatch.setattr(backend, "stash_query", stash)
    monkeypatch.setattr(backend, "start_worker", lambda server: None)
    out = backend.bulk_marks({"ids": ["1"], "markers": True, "tags": False}, {})
    assert out == {"scenes": {"1": {"state": "queued"}}}
    backend.work_on("1", {}, settings)
    status = backend.bulk_status({"ids": ["1", "2"]}, {})["scenes"]
    assert status["2"] == {"state": "none"}
    assert {k: status["1"][k] for k in ("state", "markers", "tags", "duration")} == {"state": "done", "markers": 1, "tags": 0, "duration": 1800}
    assert [m[0] for m in status["1"]["marks"]] == ["cowgirl"]  # for the card's marker strip
    assert backend.bulk_check({"ids": ["1", "2"]}, {}) == {"total": 2, "scanned": 1, "marked": 1, "timeline": True}
    assert stash.scene_tags == []
    # The task skips scenes without the "Only scenes tagged" tag.
    backend.undo_view({"ids": ["1"]}, {})
    with backend.cache() as c:
        c.execute("DELETE FROM marker_run")
    assert backend.markers_task({}, {}) == {"markers": 0, "scenes": 0, "failed": 0}
    stash.tags.append({"id": "9", "name": "favourite", "aliases": []})
    stash.scene_tags = ["9"]
    assert backend.markers_task({}, {})["markers"] == 1


def test_refresh_replaces_untouched_markers_and_keeps_the_viewers(backend, monkeypatch):
    # Cowgirl 905-1200 s, doggy 1250-1500 s, missionary 1520-1700 s.
    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        for act, a, b in (("cowgirl", 905, 1200), ("doggy style", 1250, 1500), ("missionary", 1520, 1700)):
            if a <= t < b:
                acts[backend.ACTS.index(act)] = 0.95
        return acts

    settings = {"autoMarkers": True}
    fake_scene(backend, monkeypatch, acts_at, settings=settings)
    stash = FakeStash(backend, 1800, settings)
    monkeypatch.setattr(backend, "stash_query", stash)
    monkeypatch.setattr(backend, "start_worker", lambda server: None)
    backend.work_on("1", {}, settings)
    assert len(stash.markers) == 3
    auto = backend.match_tag(stash.tags, ["Auto Seek"])["id"]
    first = backend.marker_run("1")
    assert first["made_by"] == backend.made_by(settings) and len(first["markers"][0]) == 6  # with the tags given
    # Nothing to refresh while the markers are current.
    assert backend.refresh_task({}, {}) == {"queued": 0}
    # The viewer moves the cowgirl marker and deletes the doggy one.
    cow, doggy, miss = sorted(stash.markers, key=lambda m: m["seconds"])
    cow["seconds"] = 900.0
    stash.markers.remove(doggy)
    # New marker rules: the scene is queued, then re-marked after its scan.
    monkeypatch.setattr(backend, "MARK_RULES", "m-next")
    assert backend.refresh_task({}, {}) == {"queued": 1}
    assert backend.timeline_view({"scene_id": "1"}, {})["marking"] is True
    backend.work_on("1", {}, settings)
    # The moved marker is the viewer's now: kept, without the Auto Seek tag.
    assert cow in stash.markers and cow["tags"] == []
    # The untouched missionary marker, the same in the new plan, was kept as it
    # is (Stash keeps its preview); doggy (deleted) wasn't added back.
    assert miss in stash.markers and len(stash.markers) == 2
    assert miss["tags"] == [{"id": auto}] and 1520 <= miss["seconds"] < 1521
    assert "AutoSeekUnmark" not in stash.calls[-12:]
    run = backend.marker_run("1")
    assert run["made_by"] == backend.made_by(settings) and [m[1] for m in run["markers"]] == ["missionary"]
    assert [act for act, _ in run["rejected"]] == ["doggy style"]
    assert backend.bulk_status({"ids": ["1"]}, {})["scenes"]["1"]["state"] == "done"
    # Undo leaves the viewer's marker alone; an undone scene isn't refreshed again.
    assert backend.undo_view({"scene_id": "1"}, {}) == {"markers": 1, "tags": 0}
    assert stash.markers == [cow]
    monkeypatch.setattr(backend, "MARK_RULES", "m-later")
    assert backend.refresh_task({}, {}) == {"queued": 0}


def test_refresh_replaces_a_marker_whose_plan_changed(backend, monkeypatch):
    # The missionary block moves 60 s later under the new rules: that marker is
    # replaced, the unchanged cowgirl one stays (same Stash id).
    late = {"on": False}

    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        miss_from = 1580 if late["on"] else 1520
        for act, a, b in (("cowgirl", 905, 1200), ("missionary", miss_from, 1700)):
            if a <= t < b:
                acts[backend.ACTS.index(act)] = 0.95
        return acts

    settings = {"autoMarkers": True}
    fake_scene(backend, monkeypatch, acts_at, settings=settings)
    stash = FakeStash(backend, 1800, settings)
    monkeypatch.setattr(backend, "stash_query", stash)
    monkeypatch.setattr(backend, "start_worker", lambda server: None)
    backend.work_on("1", {}, settings)
    cow, miss = sorted(stash.markers, key=lambda m: m["seconds"])
    late["on"] = True
    with backend.cache() as c:
        c.execute("DELETE FROM timeline")  # the new scan sees the later missionary
    monkeypatch.setattr(backend, "MARK_RULES", "m-next")
    assert backend.refresh_task({}, {}) == {"queued": 1}
    backend.work_on("1", {}, settings)
    # (the fake numbers markers by count, so compare the records themselves)
    assert any(m is cow for m in stash.markers) and all(m is not miss for m in stash.markers) and len(stash.markers) == 2
    assert [m["seconds"] for m in sorted(stash.markers, key=lambda m: m["seconds"])][1] >= 1570


def test_refresh_keeps_old_markers_until_the_new_scan_is_there(backend, monkeypatch):
    def acts_at(t):
        acts = [0.01] * len(backend.ACTS)
        if 905 <= t < 1200:
            acts[backend.ACTS.index("cowgirl")] = 0.95
        return acts

    settings = {"autoMarkers": True}
    fake_scene(backend, monkeypatch, acts_at, settings=settings)
    stash = FakeStash(backend, 1800, settings)
    monkeypatch.setattr(backend, "stash_query", stash)
    monkeypatch.setattr(backend, "start_worker", lambda server: None)
    backend.work_on("1", {}, settings)
    before = [dict(m) for m in stash.markers]
    monkeypatch.setattr(backend, "MARK_RULES", "m-next")
    backend.refresh_task({}, {})
    monkeypatch.setattr(backend, "marker_plan", lambda *a, **k: None)  # the new scan failed
    assert backend.auto_marks("1", {}, settings)["error"] == "not scanned"
    assert stash.markers == before


def test_patchy_blocks_are_not_markers(backend):
    # Titjob spikes inside a blowjob: bridged into one block, but only 3 of
    # 7 grid frames show it. A steady titjob later stays.
    hj, oral = backend.ACTS.index("titjob"), backend.ACTS.index("oral on him")
    spikes = {1150: 80, 1160: 42, 1170: 50, 1180: 11, 1190: 37, 1200: 93, 1210: 36}
    frames = []
    for t in range(0, 1800, 10):
        a = [1] * len(backend.ACTS)
        a[oral] = 99 if 900 <= t < 1300 else 1
        a[hj] = spikes.get(t, 90 if 1400 <= t < 1500 else 1)
        frames.append([t, a])
    markers = backend.propose_markers(frames, 1800, 10, {}, 0.8)
    assert [(m["act"], m["from"]) for m in markers] == [("oral on him", 900), ("titjob", 1400)]


@pytest.mark.parametrize("act", ["handjob", "fingering"])
def test_an_unmarked_act_shows_on_the_timeline_but_is_no_marker(backend, act):
    hj, oral = backend.ACTS.index(act), backend.ACTS.index("oral on him")
    frames = []
    for t in range(0, 1800, 10):
        a = [1] * len(backend.ACTS)
        a[hj] = 95 if 300 <= t < 500 else 1
        a[oral] = 95 if 600 <= t < 900 else 1
        frames.append([t, a])
    rows = sorted((float(t), a) for t, a in frames)
    assert (act, 300, 500) in backend.act_blocks(rows, 1800, 10, 0.8)
    markers = backend.propose_markers(frames, 1800, 10, {}, 0.8)
    assert [(m["act"], m["from"]) for m in markers] == [("oral on him", 600)]


@pytest.mark.parametrize(("start", "act_marked"), [((95, 90, 85), True), ((85, 70, 70), False)])
def test_breast_worship_is_a_marker_only_when_it_starts_strongly(backend, start, act_marked):
    bw, oral = backend.ACTS.index("breast worship"), backend.ACTS.index("oral on him")
    frames = []
    for t in range(0, 1800, 10):
        a = [1] * len(backend.ACTS)
        a[bw] = start[(t - 300) // 10] if 300 <= t < 330 else 90 if 330 <= t < 500 else 1
        a[oral] = 95 if 600 <= t < 900 else 1
        frames.append([t, a])
    markers = backend.propose_markers(frames, 1800, 10, {}, 0.8)
    assert [(m["act"], m["from"]) for m in markers] == [("breast worship", 300)] * act_marked + [("oral on him", 600)]


def test_a_subact_with_its_own_bar_needs_that_score(backend, monkeypatch):
    # Standing doggy counts only from .7 (a fresh check: 87% right there, 56% between .5 and .7).
    monkeypatch.setitem(backend.ACT_INFO, "standing doggy", {**backend.ACT_INFO["standing doggy"], "use": "marker"})
    assert backend.ACT_INFO["standing doggy"]["bar"] == 0.7
    dg, sd = backend.ACTS.index("doggy style"), backend.ACTS.index("standing doggy")
    def kind(score):
        rows = [(float(t), [95 if j == dg else score if j == sd else 1 for j in range(len(backend.ACTS))]) for t in range(600, 900, 10)]
        marker = {"act": "doggy style", "from": 600, "to": 900, "grid": 600, "lo": None, "doubt": False}
        assert backend.subact_stretches(rows, "doggy style", 600, 900, 10) == []  # not split out: a second tag (7/15 as its own marker)
        return backend.split_subacts(rows, marker, 10, 0.8)[0].get("kind")
    assert kind(65) is None and kind(75) == "standing doggy"


@pytest.mark.parametrize(("use", "rc", "spans"), [
    ("marker", 80, [("cowgirl", 600), ("reverse cowgirl", 700), ("cowgirl", 800)]),
    ("marker", 20, [("cowgirl", 600)]),
    ("timeline", 80, [("cowgirl", 600)]),
])
def test_a_subact_is_a_marker_of_its_own_inside_its_parents_block(backend, monkeypatch, use, rc, spans):
    # Reverse cowgirl in the middle of a cowgirl block: its own marker over its
    # stretch, the cowgirl marker split around it (a timeline-only subact, or
    # one below its bar, leaves the block whole).
    monkeypatch.setitem(backend.ACT_INFO, "reverse cowgirl", {**backend.ACT_INFO["reverse cowgirl"], "use": use})
    cg, r = backend.ACTS.index("cowgirl"), backend.ACTS.index("reverse cowgirl")
    frames = []
    for t in range(0, 1800, 10):
        a = [1] * len(backend.ACTS)
        a[cg] = 95 if 600 <= t < 900 else 1
        a[r] = rc if 700 <= t < 800 else 1
        frames.append([t, a])
    markers = backend.propose_markers(frames, 1800, 10, {}, 0.8)
    assert [(m["act"], m["from"]) for m in markers] == spans
    assert markers[-1]["to"] == 900


def test_a_subacts_stretches_close_together_are_one(backend, monkeypatch):
    # Two weaker frames in the middle (the head dips, she hasn't turned): one
    # stretch; a single frame at the bar is not enough for a marker.
    monkeypatch.setitem(backend.ACT_INFO, "reverse cowgirl", {**backend.ACT_INFO["reverse cowgirl"], "use": "marker"})
    cg, r = backend.ACTS.index("cowgirl"), backend.ACTS.index("reverse cowgirl")
    def parts(scores):
        rows = []
        for n, t in enumerate(range(1000, 1100, 10)):
            a = [1] * len(backend.ACTS)
            a[cg], a[r] = 95, scores[n] if n < len(scores) else 1
            rows.append((float(t), a))
        return backend.subact_stretches(rows, "cowgirl", 1000, 1100, 10)
    assert parts([80, 82, 24, 17, 80, 89, 82]) == [("reverse cowgirl", 1000.0, 1070.0)]
    assert parts([80, 1, 1, 1, 1, 1, 1]) == []


def looked_at(backend, step, until, **spans):
    """Frames every `step` s, each act at 95 inside its (from, to) spans."""
    frames = []
    for t in range(0, until, step):
        row = [1] * len(backend.ACTS)
        for act, where in spans.items():
            if any(a <= t < b for a, b in where):
                row[backend.ACTS.index(act.replace("_", " "))] = 95
        frames.append([t, row])
    return [(m["act"], m["from"], m["to"]) for m in backend.propose_markers(frames, until, step, {}, 0.8) if m["act"] in ("cowgirl", "reverse cowgirl", "missionary")]


@pytest.mark.parametrize("step", [1, 2, 10])
def test_a_short_break_by_another_act_leaves_a_position_one_marker(backend, step):
    kiss = [(700, 740)]
    assert looked_at(backend, step, 1800, cowgirl=[(600, 700), (740, 900)], kissing=kiss) == [("cowgirl", 600, 900)]
    # A long break is one, and so is another position, however short.
    assert looked_at(backend, step, 1800, cowgirl=[(600, 700), (800, 900)], kissing=[(700, 800)]) == [("cowgirl", 600, 700), ("cowgirl", 800, 900)]
    apart = looked_at(backend, step, 1800, cowgirl=[(600, 700), (740, 900)], missionary=kiss)
    assert apart == [("cowgirl", 600, 700), ("missionary", 700, 740), ("cowgirl", 740, 900)]


@pytest.mark.parametrize("step", [2, 10])
def test_a_subact_goes_on_through_a_break_another_act_covers(backend, step):
    spans = {"cowgirl": [(600, 900)], "reverse_cowgirl": [(600, 700), (740, 900)]}
    assert looked_at(backend, step, 1800, **spans, oral_on_her=[(700, 740)]) == [("reverse cowgirl", 600, 900)]
    # Nothing in the way there: she did turn round.
    assert looked_at(backend, step, 1800, **spans) == [("reverse cowgirl", 600, 700), ("cowgirl", 700, 740), ("reverse cowgirl", 740, 900)]


def test_worker_hands_over_after_an_update(backend, monkeypatch):
    with backend.cache() as c:
        c.execute("INSERT INTO pending (scene_id, added_at, priority) VALUES ('1', 'x', 0), ('2', 'y', 0)")
    stamps = iter([(1, 1), (1, 1), (2, 2)])
    done, started = [], []
    monkeypatch.setattr(backend, "code_stamp", lambda: next(stamps))
    monkeypatch.setattr(backend, "work_on", lambda scene_id, *a, **k: done.append(scene_id))
    monkeypatch.setattr(backend, "start_worker", lambda server: started.append(server))
    monkeypatch.setattr(backend, "settings_now", lambda server: {})
    monkeypatch.setattr(backend.sys, "stdin", __import__("io").StringIO('{"url": "u"}'))
    backend.worker()
    assert done == ["1"] and started == [{"url": "u"}]  # scene 2 waits for the new worker


def test_a_cum_shot_marker_carries_its_kind_as_a_second_tag(backend, monkeypatch):
    # One marker for the four finishes: Cumshot first, the likelier kind as a tag.
    fake_scene(backend, monkeypatch, lambda t: [0.01] * len(backend.ACTS))
    stash = FakeStash(backend, 1800, {})
    monkeypatch.setattr(backend, "stash_query", stash)
    out = backend.save_marks({"scene_id": "1", "markers": [{"act": "cumshot", "from": 1700, "to": 1730, "kind": "facial"},
                                                           {"act": "facial", "from": 10, "to": 5}]}, {})  # fmt: skip
    assert [m[1] for m in out["markers"]] == ["cumshot"]  # the backwards one is dropped
    cumshot, facial = (backend.match_tag(stash.tags, [n])["id"] for n in ("Cumshot", "Facial"))
    auto = backend.match_tag(stash.tags, ["Auto Seek"])["id"]
    assert stash.markers[0]["primary_tag"]["id"] == cumshot
    assert sorted(t["id"] for t in stash.markers[0]["tags"]) == sorted([auto, facial])


def test_a_record_from_before_tags_were_kept_still_knows_its_cum_shot(backend):
    # m3 records have no tag list: a cum shot with the Auto Seek tag and its kind is still Auto Seek's own.
    assert backend.same_tags(["9", "4"], ["500", "cumshot", 10.0, 20.0, "3"], "9")
    assert not backend.same_tags(["9", "4"], ["500", "cowgirl", 10.0, 20.0, "7"], "9")  # a tag added by the viewer
    assert backend.same_tags(["4", "9"], ["500", "cumshot", 10.0, 20.0, "3", ["9", "4"]], "9")
    assert not backend.same_tags(["9"], ["500", "cumshot", 10.0, 20.0, "3", ["9", "4"]], "9")  # the kind taken off
