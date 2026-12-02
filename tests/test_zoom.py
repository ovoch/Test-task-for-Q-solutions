import json
import os
import subprocess
import time
import pytest
import requests

from apply_zoom import (
    apply_zoom,
    build_filter,
    calc_ramp_frames,
    clamp_crop,
    pair_events,
    parse_sidecar,
)


def test_ramp_frames():
    assert calc_ramp_frames(0.5, 25) == 12
    assert calc_ramp_frames(1.0, 25) == 25
    assert calc_ramp_frames(0.0, 25) == 0


def test_clamp_crop():
    assert clamp_crop(640, 360, 2.0, 1280, 720) == (320.0, 180.0)
    assert clamp_crop(0, 0, 2.0, 1280, 720) == (0.0, 0.0)
    assert clamp_crop(1280, 720, 2.0, 1280, 720) == (640.0, 360.0)


def test_parse_sidecar_and_old_format():
    old_data = {
        "viewport": {"width": 1280, "height": 720},
        "events": [
            {"t": 2.0, "x": 300, "y": 200},
            {"t": 5.0, "x": 300, "y": 200},
        ],
    }
    cfg = parse_sidecar(old_data)
    assert [e["type"] for e in cfg["events"]] == ["in", "out"]

    pairs = pair_events(cfg["events"])
    assert len(pairs) == 1
    assert pairs[0]["t_in"] == 2.0
    assert pairs[0]["t_out"] == 5.0


def test_multiple_pairs_and_open_ended():
    events = [
        {"t": 1.0, "x": 200, "y": 150, "type": "in"},
        {"t": 3.0, "x": 200, "y": 150, "type": "out"},
        {"t": 6.0, "x": 900, "y": 500, "type": "in"},
    ]
    pairs = pair_events(events)
    assert len(pairs) == 2
    assert pairs[0]["t_out"] == 3.0
    assert pairs[1]["t_out"] is None

    cfg = {"width": 1280, "height": 720, "fps": 25, "zoom_factor": 2.0, "ramp_sec": 0.5}
    flt = build_filter(cfg, pairs)
    assert "gte(on,162)" in flt
    assert "clip(" in flt
    assert "cos(" in flt


def test_no_events_copies_unchanged(tmp_path):
    video = tmp_path / "demo.webm"
    video.write_bytes(b"video-bytes")
    sidecar = tmp_path / "demo.webm.zoom.json"
    sidecar.write_text(json.dumps({"events": []}), encoding = "utf-8")

    out_path, cmd = apply_zoom(str(video))
    assert cmd is None
    assert out_path == str(tmp_path / "demo_zoomed.webm")
    assert open(out_path, "rb").read() == b"video-bytes"


def test_dry_run_and_custom_ffmpeg(tmp_path):
    video = tmp_path / "demo.webm"
    video.write_bytes(b"video-bytes")
    sidecar = tmp_path / "demo.webm.zoom.json"
    sidecar.write_text(
        json.dumps({
            "viewport": {"width": 1280, "height": 720},
            "fps": 25,
            "zoom_factor": 2.0,
            "ramp_sec": 0.5,
            "events": [
                {"t": 1.0, "x": 640, "y": 360, "type": "in"},
                {"t": 3.0, "x": 640, "y": 360, "type": "out"},
            ],
        }),
        encoding = "utf-8",
    )

    out_path, cmd = apply_zoom(str(video), ffmpeg_bin = "/my/ffmpeg", dry_run = True)
    assert cmd is not None
    assert cmd[0] == "/my/ffmpeg"
    assert "zoompan=" in cmd[cmd.index("-vf") + 1]
    assert not os.path.exists(out_path)


@pytest.mark.skipif(
    os.getenv("RUN_DOCKER_INTEGRATION") != "1",
    reason = "Запустите docker compose up -d и задайте RUN_DOCKER_INTEGRATION=1",
)
def test_docker_ffmpeg_and_worker():
    res = subprocess.run(
        ["docker", "compose", "exec", "-T", "worker", "ffmpeg", "-version"],
        capture_output = True,
        text = True,
        check = True,
    )
    assert "ffmpeg version" in res.stdout.lower()

    subprocess.run(
        [
            "docker", "compose", "exec", "-T", "worker",
            "ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=1280x720:rate=25",
            "-c:v", "libvpx-vp9", "-cpu-used", "5", "/tmp/test_in.webm",
        ],
        check = True,
        capture_output = True,
    )
    raw = subprocess.run(
        ["docker", "compose", "exec", "-T", "worker", "cat", "/tmp/test_in.webm"],
        check = True,
        capture_output = True,
    ).stdout

    sidecar = json.dumps({
        "viewport": {"width": 1280, "height": 720},
        "fps": 25,
        "zoom_factor": 2.0,
        "ramp_sec": 0.5,
        "events": [
            {"t": 0.3, "x": 640, "y": 360, "type": "in"},
            {"t": 1.2, "x": 640, "y": 360, "type": "out"},
        ],
    })

    r = requests.post(
        "http://localhost:8000/upload",
        files = {
            "file": ("test_in.webm", raw, "video/webm"),
            "sidecar": ("test_in.webm.zoom.json", sidecar.encode("utf-8"), "application/json"),
        },
        data = {"company_name": "Pytest_Co"},
        timeout = 30,
    )
    r.raise_for_status()
    job_id = r.json()["job_id"]
    assert job_id is not None

    job_data = None
    for _ in range(60):
        resp = requests.get(f"http://localhost:8000/jobs/{job_id}", timeout = 10)
        resp.raise_for_status()
        job_data = resp.json()
        if job_data["status"] in ("done", "failed"):
            break
        time.sleep(2)

    assert job_data["status"] == "done", f"Job failed: {job_data}"
    processed_url = job_data["processed_video_url"]
    assert processed_url

    check = requests.head(processed_url, timeout = 10)
    assert check.status_code == 200