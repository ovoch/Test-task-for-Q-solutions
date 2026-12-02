import argparse
import json
import os
import shutil
import subprocess


def find_sidecar(video_path, sidecar_path=None):
    if sidecar_path:
        return sidecar_path if os.path.exists(sidecar_path) else None

    candidates = [
        f"{video_path}.zoom.json",
        os.path.splitext(video_path)[0] + ".zoom.json",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def parse_sidecar(data):
    viewport = data.get("viewport", {})
    width = int(viewport.get("width", 1280))
    height = int(viewport.get("height", 720))
    fps = int(data.get("fps", 25))
    zoom_factor = float(data.get("zoom_factor", data.get("zoom factor", 2.0)))
    ramp_sec = float(data.get("ramp_sec", 0.5))

    raw_events = sorted(data.get("events", []), key=lambda e: float(e["t"]))
    events = []
    toggle = 0

    for raw in raw_events:
        ev_type = raw.get("type")
        if ev_type not in ("in", "out"):
            # старый формат без поля type: чередуем in / out
            ev_type = "in" if toggle % 2 == 0 else "out"
            toggle += 1

        events.append({
            "t": max(0.0, float(raw["t"])),
            "x": float(raw["x"]),
            "y": float(raw["y"]),
            "type": ev_type,
        })

    return {
        "width": width,
        "height": height,
        "fps": max(1, fps),
        "zoom_factor": max(1.0, zoom_factor),
        "ramp_sec": max(0.0, ramp_sec),
        "events": events,
    }


def load_sidecar(sidecar_path):
    with open(sidecar_path, "r", encoding="utf-8") as f:
        return parse_sidecar(json.load(f))


def pair_events(events):
    pairs = []
    current_in = None

    for ev in sorted(events, key=lambda e: e["t"]):
        if ev["type"] == "in" and current_in is None:
            current_in = ev
        elif ev["type"] == "out" and current_in is not None:
            pairs.append({
                "t_in": current_in["t"],
                "t_out": max(ev["t"], current_in["t"]),
                "x": current_in["x"],
                "y": current_in["y"],
            })
            current_in = None

    # если запись закончилась в зуме (in без out) — держим до конца видео
    if current_in is not None:
        pairs.append({
            "t_in": current_in["t"],
            "t_out": None,
            "x": current_in["x"],
            "y": current_in["y"],
        })

    return pairs


def calc_ramp_frames(ramp_sec, fps):
    if ramp_sec <= 0:
        return 0
    return max(1, round(ramp_sec * fps))


def clamp_crop(px, py, zoom, width, height):
    z = max(1.0, zoom)
    x = max(0.0, min(width - width / z, px - width / (2.0 * z)))
    y = max(0.0, min(height - height / z, py - height / (2.0 * z)))
    return x, y


def build_filter(config, pairs):
    width = config["width"]
    height = config["height"]
    fps = config["fps"]
    zoom = config["zoom_factor"]
    ramp = calc_ramp_frames(config["ramp_sec"], fps)
    delta = zoom - 1.0

    z_expr = "1"
    px_expr = "iw/2"
    py_expr = "ih/2"

    for pair in reversed(pairs):
        px = max(0.0, min(float(width), pair["x"]))
        py = max(0.0, min(float(height), pair["y"]))

        f_in = round(pair["t_in"] * fps)
        f_in_end = f_in + ramp

        seg_z = z_expr
        if pair["t_out"] is None:
            seg_z = f"if(gte(on,{f_in_end}),{zoom:.4f},{seg_z})"
            active = f"gte(on,{f_in})"
        else:
            f_out = max(round(pair["t_out"] * fps), f_in_end)
            f_out_end = f_out + ramp

            if ramp > 0:
                ramp_out = f"1+{delta:.4f}*(1+cos(PI*(on-{f_out})/{ramp}))/2"
                seg_z = f"if(between(on,{f_out},{f_out_end - 1}),{ramp_out},{seg_z})"
            if f_out > f_in_end:
                seg_z = f"if(between(on,{f_in_end},{f_out - 1}),{zoom:.4f},{seg_z})"

            last_frame = (f_out_end - 1) if ramp > 0 else (f_out - 1)
            active = f"between(on,{f_in},{max(f_in, last_frame)})"

        if ramp > 0:
            ramp_in = f"1+{delta:.4f}*(1-cos(PI*(on-{f_in})/{ramp}))/2"
            seg_z = f"if(between(on,{f_in},{f_in_end - 1}),{ramp_in},{seg_z})"

        z_expr = seg_z
        px_expr = f"if({active},{px:.2f},{px_expr})"
        py_expr = f"if({active},{py:.2f},{py_expr})"

    x_expr = f"clip(({px_expr})-iw/(2*zoom),0,iw-iw/zoom)"
    y_expr = f"clip(({py_expr})-ih/(2*zoom),0,ih-ih/zoom)"

    return (
        f"fps={fps},"
        f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}'"
        f":d=1:s={width}x{height}:fps={fps}"
    )


def build_ffmpeg_cmd(video_path, output_path, filter_str, ffmpeg_bin="ffmpeg"):
    return [
        ffmpeg_bin,
        "-y",
        "-i", video_path,
        "-vf", filter_str,
        "-c:v", "libvpx-vp9",
        "-crf", "30",
        "-b:v", "0",
        "-cpu-used", "4",
        "-pix_fmt", "yuv420p",
        "-an",
        output_path,
    ]


def make_output_path(video_path):
    base, ext = os.path.splitext(video_path)
    return f"{base}_zoomed{ext}"


def apply_zoom(video_path, output_path=None, sidecar_path=None, ffmpeg_bin="ffmpeg", dry_run=False):
    if not os.path.exists(video_path):
        raise FileNotFoundError(f"Video not found: {video_path}")

    out_path = output_path or make_output_path(video_path)
    sidecar = find_sidecar(video_path, sidecar_path)

    config = load_sidecar(sidecar) if sidecar else None
    pairs = pair_events(config["events"]) if config else []

    if not pairs:
        if not dry_run and os.path.abspath(video_path) != os.path.abspath(out_path):
            shutil.copy2(video_path, out_path)
        return out_path, None

    filter_str = build_filter(config, pairs)
    cmd = build_ffmpeg_cmd(video_path, out_path, filter_str, ffmpeg_bin=ffmpeg_bin)

    if dry_run:
        return out_path, cmd

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg error: {result.stderr}")

    return out_path, cmd


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--video", required=True)
    parser.add_argument("--sidecar", default=None)
    parser.add_argument("--output", default=None)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    out_path, cmd = apply_zoom(
        args.video,
        output_path=args.output,
        sidecar_path=args.sidecar,
        ffmpeg_bin=args.ffmpeg,
        dry_run=args.dry_run,
    )

    if args.dry_run:
        if cmd:
            print(subprocess.list2cmdline(cmd))
        else:
            print(f"[dry-run] No zoom events, would copy {args.video} -> {out_path}")
    else:
        print(f"Saved: {out_path}")


if __name__ == "__main__":
    main()