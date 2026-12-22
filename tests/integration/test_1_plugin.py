"""Stash loads the packaged plugin: its task, hook, settings and backend."""

from __future__ import annotations

from conftest import PLUGIN_ID


def test_stash_lists_the_plugin_with_its_task_hook_and_settings(gql) -> None:
    plugins = gql(
        "{ plugins { id version enabled tasks { name } hooks { hooks } settings { name } } }"
    )
    plugin = next(p for p in plugins["plugins"] if p["id"] == PLUGIN_ID)
    assert plugin["enabled"]
    assert [task["name"] for task in plugin["tasks"]] == [
        "Find start points", "Add markers to scanned scenes", "Refresh Auto Seek markers", "Remove Auto Seek markers",
    ]  # fmt: skip
    assert plugin["hooks"] == [{"hooks": ["Scene.Create.Post"]}]
    assert {s["name"] for s in plugin["settings"]} == {
        "startStage", "accurateModel", "autoSkip", "leadIn", "hideSkipButton", "hideScanChart",
        "disableNewScenes", "threads", "disableDownload", "disableTimeline", "timelineSpacing",
        "manualAnalysis", "largeModel", "autoMarkers", "autoTags", "onlyTag",
    }  # fmt: skip


def test_the_backend_runs_on_stashs_python(operation) -> None:
    status = operation(op="status")
    # Stash's Docker image is Alpine: the musl runtime build.
    assert status["supported"], status
    assert status["platform"].startswith("linux-") and status["platform"].endswith("-musl")
    files = sorted(status["files"])
    m = "models/auto-seek-"
    assert files[:-1] == [f"{m}acts-b32-jtf-head.json", f"{m}acts-b32-jtf-head.onnx", f"{m}acts-b32-jtf.onnx",
                          f"{m}scene-b32-jtf.json", f"{m}scene-b32-jtf.onnx", f"{m}strip-b32-jtf.json",
                          f"{m}strip-b32-jtf.onnx"]  # fmt: skip
    assert files[-1].startswith("runtime/ort-alpine-")
