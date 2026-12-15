"""Local video measurement, cut detection, contact sheets, lossless frame extraction, optional ASR, and side-by-side QA."""
import argparse
from datetime import datetime
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import wave
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def find_ffmpeg():
    exe = os.environ.get("FFMPEG_PATH") or shutil.which("ffmpeg")
    if exe and Path(exe).is_file():
        return str(exe)
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return str(exe)
    except Exception:
        pass
    return None


def find_ffprobe():
    exe = os.environ.get("FFPROBE_PATH") or shutil.which("ffprobe")
    if exe and Path(exe).is_file():
        return str(exe)
    ff = find_ffmpeg()
    if ff:
        cand = Path(ff).with_name("ffprobe" + Path(ff).suffix)
        if cand.is_file():
            return str(cand)
    return None


def detect_rotation_ffmpeg(video_path):
    ff = find_ffmpeg()
    if not ff:
        return 0
    proc = subprocess.run(
        [ff, "-hide_banner", "-i", str(video_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    text = proc.stderr
    m = re.search(r"displaymatrix:\s*rotation of\s*(-?\d+(?:\.\d+)?)\s*degrees", text, re.I)
    if m:
        deg = int(round(float(m.group(1)))) % 360
        return deg
    m = re.search(r"\brotate\s*:\s*(-?\d+)", text, re.I)
    if m:
        return int(m.group(1)) % 360
    return 0


def apply_rotation_pil(img, rot_deg):
    rot = rot_deg % 360
    if rot == 0:
        return img
    from PIL import Image
    # FFmpeg displaymatrix rotation is counterclockwise degrees to apply for display
    if rot == 90:
        return img.transpose(Image.Transpose.ROTATE_90)
    if rot == 180:
        return img.transpose(Image.Transpose.ROTATE_180)
    if rot == 270:
        return img.transpose(Image.Transpose.ROTATE_270)
    return img


def get_stream_rotation(video_path, stream):
    meta_rot = stream.metadata.get("rotate") if getattr(stream, "metadata", None) else None
    if meta_rot is not None:
        try:
            # Older metadata `rotate: 90` means clockwise 90 -> PIL ROTATE_270
            cw = int(round(float(meta_rot))) % 360
            return (360 - cw) % 360
        except ValueError:
            pass
    return detect_rotation_ffmpeg(video_path)


def probe_info_av(video_path):
    import av
    with av.open(str(video_path)) as container:
        vstreams = [s for s in container.streams if s.type == "video"]
        if not vstreams:
            raise RuntimeError("No video stream found")
        vs = vstreams[0]
        astreams = [s for s in container.streams if s.type == "audio"]
        rot = get_stream_rotation(video_path, vs)
        raw_w, raw_h = vs.width, vs.height
        disp_w, disp_h = (raw_h, raw_w) if rot in (90, 270) else (raw_w, raw_h)
        avg_fps = float(vs.average_rate) if vs.average_rate else None
        base_fps = float(vs.base_rate) if getattr(vs, "base_rate", None) else None
        guessed_fps = float(vs.guessed_rate) if getattr(vs, "guessed_rate", None) else None
        tb = float(vs.time_base)

        pts_list = []
        for frame in container.decode(vs):
            t = float(frame.pts * tb) if frame.pts is not None else (len(pts_list) / (avg_fps or 30.0))
            pts_list.append(t)

        frame_count = len(pts_list)
        if frame_count >= 2:
            deltas = [pts_list[i] - pts_list[i - 1] for i in range(1, frame_count) if pts_list[i] > pts_list[i - 1]]
            med_dt = sorted(deltas)[len(deltas) // 2] if deltas else (1.0 / (avg_fps or 30.0))
            max_dev = max(abs(d - med_dt) for d in deltas) if deltas else 0.0
            is_vfr = bool(deltas and (max_dev > max(0.005, med_dt * 0.25)))
            duration = pts_list[-1] + med_dt
        else:
            duration = float(container.duration / av.time_base) if container.duration else 0.0
            is_vfr = False

        audio_info = None
        if astreams:
            a = astreams[0]
            audio_info = {
                "codec": a.codec_context.name,
                "sample_rate": a.rate,
                "channels": a.channels,
            }

        return {
            "path": str(Path(video_path).resolve()),
            "width": disp_w,
            "height": disp_h,
            "encoded_width": raw_w,
            "encoded_height": raw_h,
            "display_rotation_ccw": rot,
            "aspect_approx": f"{disp_w}:{disp_h}",
            "fps": round(avg_fps or guessed_fps or (frame_count / duration if duration > 0 else 0), 4),
            "base_fps": round(base_fps, 4) if base_fps else None,
            "is_vfr": is_vfr,
            "frame_count": frame_count,
            "first_pts": round(pts_list[0], 6) if pts_list else 0.0,
            "last_pts": round(pts_list[-1], 6) if pts_list else 0.0,
            "duration": round(duration, 4),
            "has_audio": bool(astreams),
            "audio": audio_info,
        }


def probe_info_ffprobe(video_path):
    fp = find_ffprobe()
    if not fp:
        raise RuntimeError("Neither PyAV nor ffprobe is available")
    cmd = [fp, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(video_path)]
    data = json.loads(subprocess.check_output(cmd, text=True, encoding="utf-8", errors="replace"))
    vs = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    if not vs:
        raise RuntimeError("No video stream found")
    aus = next((s for s in data.get("streams", []) if s.get("codec_type") == "audio"), None)
    def parse_rate(r):
        if not r or r == "0/0":
            return None
        a, b = r.split("/")
        return float(a) / float(b) if float(b) else None
    avg_fps = parse_rate(vs.get("avg_frame_rate"))
    r_fps = parse_rate(vs.get("r_frame_rate"))
    rot = detect_rotation_ffmpeg(video_path)
    raw_w, raw_h = int(vs["width"]), int(vs["height"])
    disp_w, disp_h = (raw_h, raw_w) if rot in (90, 270) else (raw_w, raw_h)
    dur = float(vs.get("duration") or data.get("format", {}).get("duration") or 0.0)
    nb_frames = int(vs["nb_frames"]) if str(vs.get("nb_frames", "")).isdigit() else None
    return {
        "path": str(Path(video_path).resolve()),
        "width": disp_w,
        "height": disp_h,
        "encoded_width": raw_w,
        "encoded_height": raw_h,
        "display_rotation_ccw": rot,
        "fps": round(avg_fps or r_fps or 0.0, 4),
        "base_fps": round(r_fps, 4) if r_fps else None,
        "is_vfr": bool(avg_fps and r_fps and abs(avg_fps - r_fps) > 0.5),
        "frame_count": nb_frames,
        "duration": round(dur, 4),
        "has_audio": bool(aus),
        "audio": {
            "codec": aus.get("codec_name"),
            "sample_rate": int(aus["sample_rate"]) if aus.get("sample_rate") else None,
            "channels": aus.get("channels"),
        } if aus else None,
    }


def get_info(video_path):
    try:
        import av  # noqa: F401
        return probe_info_av(video_path)
    except ImportError:
        return probe_info_ffprobe(video_path)


def render_contact_sheet(tiles, out_path, cols=5, tile_w=270):
    """tiles: list of (PIL.Image, label_text, highlight_bool)"""
    from PIL import Image, ImageDraw
    if not tiles:
        return
    w0, h0 = tiles[0][0].size
    tile_h = max(60, int(round(tile_w * h0 / w0)))
    header_h = 26
    pad = 6
    rows = math.ceil(len(tiles) / cols)
    canvas_w = cols * tile_w + (cols + 1) * pad
    canvas_h = rows * (tile_h + header_h) + (rows + 1) * pad
    sheet = Image.new("RGB", (canvas_w, canvas_h), (24, 24, 28))
    draw = ImageDraw.Draw(sheet)

    for idx, (img, label, is_cut) in enumerate(tiles):
        r, c = divmod(idx, cols)
        x = pad + c * (tile_w + pad)
        y = pad + r * (tile_h + header_h + pad)
        bar_color = (180, 45, 45) if is_cut else (42, 46, 56)
        draw.rectangle([x, y, x + tile_w, y + header_h], fill=bar_color)
        draw.text((x + 6, y + 6), label, fill=(255, 255, 255))
        resized = img.resize((tile_w, tile_h), Image.Resampling.LANCZOS)
        sheet.paste(resized, (x, y + header_h))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, format="JPEG", quality=88, optimize=True)


def extract_audio_wav(video_path, out_wav):
    ff = find_ffmpeg()
    if not ff:
        return False
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ff, "-y", "-v", "error", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "wav", str(out_wav)]
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return res.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 44


def cmd_info(args):
    info = get_info(args.video)
    print(json.dumps(info, ensure_ascii=False, indent=2))


def run_survey_core(video_path, out_dir, fps_opt=None, max_tiles=36, cols=6, tile_width=260, scene_thresh=0.26, min_cut_gap=0.30):
    import av
    import numpy as np

    video_path = Path(video_path)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    info = get_info(video_path)
    fps = info["fps"] or 30.0
    duration = info["duration"] or 1.0
    rot = info["display_rotation_ccw"]

    target_fps = fps_opt if fps_opt else min(2.0, max(0.5, max_tiles / max(duration, 1.0)))
    step_sec = 1.0 / target_fps

    cuts = []
    diffs = []
    prev_small = None
    prev_hist = None
    prev_meta = None
    next_tile_t = 0.0
    tiles = []

    with av.open(str(video_path)) as container:
        vs = next(s for s in container.streams if s.type == "video")
        tb = float(vs.time_base)
        for idx, frame in enumerate(container.decode(vs)):
            t = float(frame.pts * tb) if frame.pts is not None else (idx / fps)
            arr = frame.to_ndarray(format="rgb24")
            sh = max(1, arr.shape[0] // 72)
            sw = max(1, arr.shape[1] // 72)
            small = arr[::sh, ::sw, :].astype(np.float32)
            h0 = np.histogram(small[:, :, 0], bins=16, range=(0, 256))[0]
            h1 = np.histogram(small[:, :, 1], bins=16, range=(0, 256))[0]
            h2 = np.histogram(small[:, :, 2], bins=16, range=(0, 256))[0]
            hist = np.concatenate([h0, h1, h2]).astype(np.float32)
            hist /= (hist.sum() + 1e-6)

            if prev_small is not None and prev_small.shape == small.shape:
                l1 = float(np.mean(np.abs(small - prev_small)) / 255.0)
                hdiff = float(0.5 * np.sum(np.abs(hist - prev_hist)))
                score = 0.55 * l1 + 0.45 * hdiff
                diffs.append((idx, t, score, prev_meta[0], prev_meta[1]))

            prev_small = small
            prev_hist = hist
            prev_meta = (idx, t)

            if t + 1e-4 >= next_tile_t and len(tiles) < max_tiles:
                img = apply_rotation_pil(frame.to_image(), rot)
                tiles.append((idx, t, img))
                next_tile_t = t + step_sec

    if diffs:
        scores = [d[2] for d in diffs]
        med = float(np.median(scores))
        mad = float(np.median([abs(s - med) for s in scores])) + 1e-4
        thresh = max(scene_thresh, med + 8.0 * mad)
        last_cut_t = -999.0
        for idx, t, score, p_idx, p_t in diffs:
            if score >= thresh and (t - last_cut_t) >= min_cut_gap:
                cuts.append({
                    "frame_index": idx,
                    "pts": round(t, 4),
                    "prev_frame_index": p_idx,
                    "prev_pts": round(p_t, 4),
                    "score": round(score, 4),
                })
                last_cut_t = t

    cut_times = [c["pts"] for c in cuts]
    # Keep the original hard cuts. Fill only unoccupied time windows with softer peaks.
    secondary = []
    occupied = cut_times.copy()
    cut_indices = {c["frame_index"] for c in cuts}
    for idx, t, score, _, _ in sorted(diffs, key=lambda d: -d[2]):
        pts = round(t, 4)
        if idx in cut_indices or score <= 0 or any(abs(pts - x) + 1e-9 < min_cut_gap for x in occupied):
            continue
        secondary.append({"frame_index": idx, "pts": pts, "score": round(score, 4)})
        occupied.append(pts)
        if len(secondary) == 8:
            break
    rendered_tiles = []
    for idx, t, img in tiles:
        near_cut = any(0.0 <= (t - ct) <= step_sec for ct in cut_times)
        label = f"F{idx:05d}  {t:6.2f}s" + ("  [CUT]" if near_cut else "")
        rendered_tiles.append((img, label, near_cut))

    overview_path = out_dir / "overview.jpg"
    render_contact_sheet(rendered_tiles, overview_path, cols=cols, tile_w=tile_width)

    audio_wav = None
    if info["has_audio"]:
        wav_cand = out_dir / "audio.wav"
        if extract_audio_wav(video_path, wav_cand):
            audio_wav = str(wav_cand.resolve())

    result = {
        "info": info,
        "overview_image": str(overview_path.resolve()),
        "overview_tiles": len(rendered_tiles),
        "cut_candidates": cuts,
        "secondary_peaks": secondary,
        "audio_wav": audio_wav,
    }
    (out_dir / "survey.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def cmd_survey(args):
    result = run_survey_core(
        args.video,
        args.out,
        fps_opt=args.fps,
        max_tiles=args.max_tiles,
        cols=args.cols,
        tile_width=args.tile_width,
        scene_thresh=args.scene_thresh,
        min_cut_gap=args.min_cut_gap,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


def sanitize_product_label(product, prefix="复刻"):
    raw = re.sub(r'[\\/:*?"<>|\r\n\t]+', "", (product or "").strip())
    raw = re.sub(r"\s+", "", raw)
    if not raw:
        raw = "视频"
    if prefix and not raw.startswith(prefix):
        return f"{prefix}{raw}"
    return raw


def allocate_project_dir(workspace, product, date_str=None, prefix="复刻"):
    """Allocate <workspace>/<MMDD>-<复刻产品>-<NN> atomically with auto-increment."""
    ws = Path(workspace).resolve()
    ws.mkdir(parents=True, exist_ok=True)
    if date_str:
        mmdd = re.sub(r"\D", "", str(date_str))
        if len(mmdd) == 8:
            mmdd = mmdd[4:]
        if not re.fullmatch(r"\d{4}", mmdd):
            raise ValueError(f"--date must be MMDD or YYYYMMDD, got: {date_str}")
    else:
        mmdd = datetime.now().strftime("%m%d")
    label = sanitize_product_label(product, prefix=prefix)
    pat = re.compile(rf"^{re.escape(mmdd)}-{re.escape(label)}-(\d+)$", re.I)
    max_seq = 0
    for item in ws.iterdir():
        m = pat.match(item.name)
        if m:
            max_seq = max(max_seq, int(m.group(1)))
    seq = max_seq + 1
    while True:
        proj = ws / f"{mmdd}-{label}-{seq:02d}"
        try:
            proj.mkdir(parents=False, exist_ok=False)
            return proj
        except FileExistsError:
            seq += 1


def cmd_init(args):
    proj = allocate_project_dir(args.workspace, args.product, date_str=args.date, prefix=args.prefix)
    work_dir = proj / "_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    result = {
        "project_name": proj.name,
        "project_dir": str(proj.resolve()),
        "work_dir": str(work_dir.resolve()),
        "delivery_dir": str((proj / "交付").resolve()),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_prep(args):
    """One-shot preflight: optional project auto-allocation + info + survey (cuts/overview/audio) + optional ASR."""
    video_path = Path(args.video)
    if not video_path.is_file():
        raise FileNotFoundError(f"Video file not found: {video_path}")
    project_meta = None
    if args.out is not None:
        out_dir = Path(args.out)
    elif args.product:
        proj = allocate_project_dir(args.workspace, args.product, date_str=args.date, prefix=args.prefix)
        work_dir = proj / "_work"
        out_dir = work_dir / "prep"
        project_meta = {
            "project_name": proj.name,
            "project_dir": str(proj.resolve()),
            "work_dir": str(work_dir.resolve()),
            "delivery_dir": str((proj / "交付").resolve()),
        }
    else:
        raise ValueError("Specify --product (auto-creates <workspace>/MMDD-复刻<产品>-NN/_work/prep) or --out")

    result = run_survey_core(
        video_path,
        out_dir,
        fps_opt=args.fps,
        max_tiles=args.max_tiles,
        cols=args.cols,
        tile_width=args.tile_width,
        scene_thresh=args.scene_thresh,
        min_cut_gap=args.min_cut_gap,
    )
    if project_meta:
        result = {**project_meta, **result}
    if args.asr:
        if not result.get("audio_wav"):
            result["asr"] = {"ok": False, "reason": "no audio stream or ffmpeg missing"}
        else:
            asr_payload = run_asr_core(
                video_path,
                out_dir,
                model_name=args.model,
                lang_opt=args.lang,
                device=args.device,
                compute_type=args.compute_type,
                existing_wav=Path(result["audio_wav"]),
            )
            result["asr"] = _asr_summary(asr_payload, out_dir)
    (out_dir / "prep.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))


def cmd_zoom(args):
    import av

    video_path = Path(args.video)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    info = get_info(video_path)
    fps = info["fps"] or 30.0
    rot = info["display_rotation_ccw"]
    start, end = float(args.start), float(args.end)
    if end <= start:
        raise ValueError("--end must be greater than --start")

    step = 0.0 if args.every_frame else (1.0 / float(args.fps))
    next_t = start
    tiles = []
    manifest = []

    with av.open(str(video_path)) as container:
        vs = next(s for s in container.streams if s.type == "video")
        tb = float(vs.time_base)
        for idx, frame in enumerate(container.decode(vs)):
            t = float(frame.pts * tb) if frame.pts is not None else (idx / fps)
            if t < start - 1e-4:
                continue
            if t > end + 1e-4:
                break
            if args.every_frame or (t + 1e-4 >= next_t):
                img = apply_rotation_pil(frame.to_image(), rot)
                tiles.append((img, f"F{idx:05d}  {t:6.3f}s", False))
                manifest.append({"frame_index": idx, "pts": round(t, 4)})
                if not args.every_frame:
                    next_t = t + step
                if len(tiles) >= args.max_tiles:
                    break

    zoom_path = out_dir / f"zoom_{start:.2f}-{end:.2f}.jpg"
    render_contact_sheet(tiles, zoom_path, cols=args.cols, tile_w=args.tile_width)
    out = {
        "zoom_image": str(zoom_path.resolve()),
        "range": [start, end],
        "count": len(tiles),
        "frames": manifest,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


def cmd_extract(args):
    import av

    video_path = Path(args.video)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    info = get_info(video_path)
    fps = info["fps"] or 30.0
    rot = info["display_rotation_ccw"]

    req_times = [float(x.strip()) for x in args.times.split(",") if x.strip()] if args.times else None
    req_frames = [int(x.strip()) for x in args.frames.split(",") if x.strip()] if args.frames else None
    if bool(req_times) == bool(req_frames):
        raise ValueError("Provide exactly one of --times or --frames")

    # Pass 1: collect exact pts list to match nearest frames cleanly
    pts_table = []
    with av.open(str(video_path)) as container:
        vs = next(s for s in container.streams if s.type == "video")
        tb = float(vs.time_base)
        for idx, frame in enumerate(container.decode(vs)):
            t = float(frame.pts * tb) if frame.pts is not None else (idx / fps)
            pts_table.append((idx, t))

    if not pts_table:
        raise RuntimeError("No frames decoded from video")

    chosen = []
    if req_frames is not None:
        for rf in req_frames:
            if rf < 0 or rf >= len(pts_table):
                raise ValueError(f"Frame index {rf} out of range 0..{len(pts_table)-1}")
            chosen.append((rf, pts_table[rf][1], None))
    else:
        for rt in req_times:
            best_idx, best_t = min(pts_table, key=lambda x: abs(x[1] - rt))
            chosen.append((best_idx, best_t, rt))

    needed_indices = {c[0] for c in chosen}
    decoded_images = {}
    with av.open(str(video_path)) as container:
        vs = next(s for s in container.streams if s.type == "video")
        for idx, frame in enumerate(container.decode(vs)):
            if idx in needed_indices:
                decoded_images[idx] = apply_rotation_pil(frame.to_image(), rot)
                if len(decoded_images) == len(needed_indices):
                    break

    records = []
    sheet_tiles = []
    for n, (fidx, actual_pts, req_t) in enumerate(chosen, 1):
        fname = f"{args.prefix}{n:02d}.png"
        fpath = out_dir / fname
        img = decoded_images[fidx]
        img.save(fpath, format="PNG", compress_level=3)
        sheet_tiles.append((img, f"{args.prefix}{n:02d}  F{fidx:05d}  {actual_pts:6.3f}s", False))
        rec = {
            "name": f"{args.prefix}{n:02d}",
            "file": str(fpath.resolve()),
            "frame_index": fidx,
            "pts": round(actual_pts, 4),
            "width": img.width,
            "height": img.height,
        }
        if req_t is not None:
            rec["requested_time"] = req_t
            rec["delta_ms"] = round((actual_pts - req_t) * 1000.0, 2)
        records.append(rec)

    review_sheet = None
    if not args.no_sheet and sheet_tiles:
        sheet_path = Path(args.sheet) if args.sheet else (out_dir.resolve().parent / f"{args.prefix}_extract_sheet.jpg")
        cols = min(len(sheet_tiles), 5 if len(sheet_tiles) > 6 else 6)
        render_contact_sheet(sheet_tiles, sheet_path, cols=max(1, cols), tile_w=args.sheet_tile_width)
        review_sheet = str(sheet_path.resolve())

    manifest_path = out_dir / "extracted.json"
    out = {
        "source": str(video_path.resolve()),
        "count": len(records),
        "review_sheet": review_sheet,
        "frames": records,
    }
    manifest_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))


def _load_wav_float32_16k(wav_path):
    """Read mono PCM directly. Passing a path to Whisper invokes its PyAV decoder."""
    import numpy as np

    with wave.open(str(wav_path), "rb") as wav:
        if (wav.getnchannels(), wav.getframerate(), wav.getsampwidth(), wav.getcomptype()) != (1, 16000, 2, "NONE"):
            raise ValueError("Expected 16 kHz mono PCM16 WAV")
        count = wav.getnframes()
        frames = wav.readframes(count)
    if not count or len(frames) != count * 2:
        raise ValueError("Empty or truncated WAV")
    return np.frombuffer(frames, dtype="<i2").astype(np.float32) / np.float32(32768.0)


def _asr_summary(payload, out_dir):
    if not payload.get("ok"):
        return payload
    return {
        "ok": True, "language": payload["language"],
        "transcript_txt": str((out_dir / "transcript.txt").resolve()),
        "transcript_json": str((out_dir / "transcript.json").resolve()),
        "lines": [f"[{s['start']:06.2f}s->{s['end']:06.2f}s] {s['text']}" for s in payload["segments"]],
    }


def run_asr_core(video_path, out_dir, model_name="small", lang_opt="auto", device="cpu", compute_type="int8", existing_wav=None):
    try:
        from faster_whisper import WhisperModel
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        if existing_wav and Path(existing_wav).is_file():
            try:
                audio = _load_wav_float32_16k(existing_wav)
            except (ValueError, wave.Error, EOFError):
                # Never transcode in place, even if the input is out_dir/audio.wav.
                with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
                    normalized = Path(tmp) / "mono.wav"
                    if not extract_audio_wav(existing_wav, normalized):
                        raise ValueError("Cannot convert existing WAV to 16 kHz mono PCM16")
                    audio = _load_wav_float32_16k(normalized)
        else:
            wav = out_dir / "audio.wav"
            if Path(video_path).resolve() == wav.resolve():
                wav = out_dir / "asr_mono.wav"
            if not extract_audio_wav(video_path, wav):
                raise ValueError("Audio extraction failed. Check the audio stream and ffmpeg.")
            audio = _load_wav_float32_16k(wav)
        model = WhisperModel(model_name, device=device, compute_type=compute_type)
        lang = None if lang_opt in (None, "", "auto") else lang_opt
        segments, info = model.transcribe(audio, language=lang, word_timestamps=True, vad_filter=True)
        # Decoding is lazy. Catch errors during iteration and file export as well.
        return _save_transcript(video_path, out_dir, segments, info)
    except Exception as exc:
        return {"ok": False, "error": f"ASR {type(exc).__name__}: {str(exc)[:400]}"}


def _save_transcript(video_path, out_dir, segments, info):
    seg_list = []
    lines = []
    for seg in segments:
        words = [
            {"start": round(w.start, 3), "end": round(w.end, 3), "word": w.word}
            for w in (seg.words or [])
        ]
        item = {
            "start": round(seg.start, 3),
            "end": round(seg.end, 3),
            "text": seg.text.strip(),
            "words": words,
        }
        seg_list.append(item)
        lines.append(f"[{seg.start:06.2f}s -> {seg.end:06.2f}s] {item['text']}")

    payload = {
        "ok": True,
        "source": str(Path(video_path).resolve()),
        "language": info.language,
        "language_probability": round(info.language_probability, 4),
        "segments": seg_list,
    }
    (out_dir / "transcript.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "transcript.txt").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return payload


def cmd_asr(args):
    payload = run_asr_core(
        args.video,
        args.out,
        model_name=args.model,
        lang_opt=args.lang,
        device=args.device,
        compute_type=args.compute_type,
    )
    print(json.dumps(_asr_summary(payload, args.out), ensure_ascii=False, separators=(",", ":")))
    if not payload.get("ok", True):
        sys.exit(2)


def _blend_jobs(args):
    """Match by stem, rejecting ambiguous pairs and writes to either input."""
    single = (args.orig, args.edit, args.out)
    batch = (args.orig_dir, args.edit_dir, args.out_dir)
    if all(single) and not any(batch):
        if args.out.suffix.lower() != ".png":
            raise ValueError("--out must be a lossless .png")
        jobs = [single]
    elif all(batch) and not any(single):
        def index(folder):
            files = {}
            for path in sorted(folder.iterdir()):
                if path.is_file() and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                    if path.stem in files:
                        raise ValueError(f"Duplicate stem: {path.stem}")
                    files[path.stem] = path
            return files

        originals, edits = index(args.orig_dir), index(args.edit_dir)
        if not edits:
            raise ValueError("No edits found")
        missing = edits.keys() - originals.keys()
        if missing:
            raise ValueError("Missing originals: " + ", ".join(sorted(missing)[:10]))
        if args.out_dir.resolve() in {args.orig_dir.resolve(), args.edit_dir.resolve()}:
            raise ValueError("Use a separate output directory")
        jobs = [(originals[k], v, args.out_dir / (k + ".png")) for k, v in edits.items()]
    else:
        raise ValueError("Use --orig/--edit/--out or --orig-dir/--edit-dir/--out-dir")
    for src, edit, dest in jobs:
        if dest.resolve() in {src.resolve(), edit.resolve()}:
            raise ValueError("Output cannot overwrite the original or edit")
    return jobs


def _protect_mask(size, spec, rows, ratio):
    from PIL import Image, ImageDraw

    w, h = size
    if not isinstance(spec, dict) or set(spec) - {"units", "rects", "polygons"}:
        raise ValueError("Each zone accepts only units, rects and polygons")
    units = spec.get("units", "auto")
    if units not in ("auto", "pixels", "normalized"):
        raise ValueError("units must be auto, pixels or normalized")

    def coords(values):
        if not all(type(v) in (int, float) and math.isfinite(v) for v in values):
            raise ValueError("Coordinates must be finite numbers")
        normalized = units == "normalized" or (units == "auto" and all(0 <= v <= 1 for v in values))
        points = []
        for i, value in enumerate(values):
            limit = (w, h)[i % 2]
            if not 0 <= value <= (1 if normalized else limit):
                raise ValueError("Zone outside original image")
            points.append(round(value * limit if normalized else value))
        return points

    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    if ratio is not None:
        if not 0 < ratio <= 1:
            raise ValueError("--bottom-ratio must be in (0, 1]")
        rows = max(1, round(ratio * h))
    if rows is not None:
        if not 1 <= rows <= h:
            raise ValueError("--bottom-rows must be within image height")
        draw.rectangle((0, h - rows, w - 1, h - 1), fill=255)
    for rect in spec.get("rects", []):
        x0, y0, x1, y1 = coords(rect)
        if x1 <= x0 or y1 <= y0:
            raise ValueError("Rectangle must have positive area")
        draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=255)
    for poly in spec.get("polygons", []):
        if len(poly) < 3 or any(len(p) != 2 for p in poly):
            raise ValueError("A polygon requires at least three [x,y] points")
        xy = coords([value for point in poly for value in point])
        pts = [(min(x, w - 1), min(y, h - 1)) for x, y in zip(xy[::2], xy[1::2])]
        area2 = sum(x * v - u * y for (x, y), (u, v) in zip(pts, pts[1:] + pts[:1]))
        if not area2:
            raise ValueError("Degenerate polygon")
        draw.polygon(pts, fill=255)
    if mask.getbbox() is None:
        raise ValueError("Empty protection mask. Supply bottom rows, ratio or a matching zone.")
    return mask


def _protect_one(src, edit, dest, spec, args):
    import numpy as np
    from PIL import Image, ImageFilter, ImageOps

    with Image.open(src) as im:
        original = im.convert("RGB")
    with Image.open(edit) as im:
        edit_size = im.size
        layer = ImageOps.fit(im.convert("RGB"), original.size, method=Image.Resampling.LANCZOS)
    mask = _protect_mask(original.size, spec, args.bottom_rows, args.bottom_ratio)
    alpha = mask
    if args.feather:
        # Feather only outside the mask. Paste the binary core back before blending.
        alpha = mask.filter(ImageFilter.GaussianBlur(args.feather / 3))
        alpha = alpha.point([min(255, i * 2) for i in range(256)])
        alpha.paste(255, mask=mask)
    result = Image.composite(original, layer, alpha)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        staged = Path(temp) / "result.png"
        result.save(staged, format="PNG")
        with Image.open(staged) as check:
            exact = np.all(np.asarray(check) == np.asarray(original), axis=2)
            core = exact[np.asarray(mask) > 0]
            ok = check.size == original.size and bool(core.all())
            summary = dict(name=dest.name, orig_size=original.size, edit_size=edit_size,
                           out_size=check.size, core_exact_pct=100 * float(core.mean()),
                           whole_exact_pct=round(100 * float(exact.mean()), 4), ok=ok)
        if ok:
            staged.replace(dest)
    return summary


def cmd_protect_blend(args):
    try:
        if args.feather < 0:
            raise ValueError("--feather must be non-negative")
        jobs = _blend_jobs(args)
        zones = json.loads(args.zones.read_text(encoding="utf-8-sig")) if args.zones else {}
        if not isinstance(zones, dict):
            raise ValueError("zones.json must be keyed by image stem")
        results = []
        for src, edit, dest in jobs:
            spec = zones.get(src.stem, zones.get(edit.stem, zones.get(dest.stem, {})))
            try:
                results.append(_protect_one(src, edit, dest, spec, args))
            except (OSError, TypeError, ValueError, OverflowError) as exc:
                results.append({"name": dest.name, "ok": False, "error": str(exc)[:240]})
    except (OSError, ValueError) as exc:
        results = [{"ok": False, "error": str(exc)[:240]}]
    print(json.dumps(results, ensure_ascii=False, separators=(",", ":")))
    if not all(r["ok"] for r in results):
        sys.exit(2)




def _crop_rel(img, crop_box):
    if not crop_box:
        return img
    x, y, w, h = crop_box
    x0 = max(0, min(img.width - 1, int(round(x * img.width))))
    y0 = max(0, min(img.height - 1, int(round(y * img.height))))
    x1 = max(x0 + 1, min(img.width, int(round((x + w) * img.width))))
    y1 = max(y0 + 1, min(img.height, int(round((y + h) * img.height))))
    return img.crop((x0, y0, x1, y1))


def cmd_grid(args):
    """Stitch single folder or side-by-side orig-vs-edit QA sheet with optional product-zone crop & dimension check."""
    from PIL import Image, ImageDraw

    img_exts = {".png", ".jpg", ".jpeg", ".webp"}
    edit_dir = Path(args.edit_dir)
    edit_files = sorted(p for p in edit_dir.iterdir() if p.is_file() and p.suffix.lower() in img_exts)
    if not edit_files:
        raise ValueError(f"No image files found in {edit_dir}")

    crop_box = None
    if args.crop:
        parts = [float(v.strip()) for v in args.crop.split(",")]
        if len(parts) != 4 or not all(0.0 <= v <= 1.0 for v in parts) or parts[2] <= 0 or parts[3] <= 0:
            raise ValueError("--crop must be x,y,w,h in normalized 0..1 coordinates (e.g. 0.2,0.3,0.6,0.5)")
        crop_box = tuple(parts)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    mismatches = []

    if not args.orig_dir:
        tiles = []
        base_size = None
        for p in edit_files:
            with Image.open(p) as im:
                im = im.convert("RGB")
                if base_size is None:
                    base_size = im.size
                bad = im.size != base_size
                if bad:
                    mismatches.append({"file": p.name, "size": list(im.size), "expected": list(base_size)})
                lbl = f"{p.stem}  {im.width}x{im.height}" + ("  [SIZE!]" if bad else "")
                tiles.append((_crop_rel(im, crop_box), lbl, bad))
        cols = args.cols or min(len(tiles), 5 if len(tiles) > 6 else 6)
        render_contact_sheet(tiles, out_path, cols=max(1, cols), tile_w=args.tile_width)
        print(json.dumps({
            "mode": "single",
            "count": len(tiles),
            "grid_image": str(out_path.resolve()),
            "crop": crop_box,
            "size_mismatches": mismatches,
        }, ensure_ascii=False, indent=2))
        return

    orig_dir = Path(args.orig_dir)
    orig_map = {p.stem: p for p in orig_dir.iterdir() if p.is_file() and p.suffix.lower() in img_exts}
    pairs = []
    unmatched = []
    for ep in edit_files:
        op = orig_map.get(ep.stem)
        if not op:
            unmatched.append(ep.name)
            continue
        with Image.open(op) as im_o, Image.open(ep) as im_e:
            im_o = im_o.convert("RGB")
            im_e = im_e.convert("RGB")
            ro = im_o.width / max(1, im_o.height)
            re_ = im_e.width / max(1, im_e.height)
            size_diff = im_o.size != im_e.size
            ratio_diff = abs(ro - re_) > 0.015
            if size_diff or ratio_diff:
                mismatches.append({
                    "name": ep.stem,
                    "orig_size": list(im_o.size),
                    "edit_size": list(im_e.size),
                    "aspect_drift": ratio_diff,
                })
            pairs.append((ep.stem, _crop_rel(im_o, crop_box), _crop_rel(im_e, crop_box), size_diff or ratio_diff))

    if not pairs:
        raise ValueError("No matching filenames between --orig-dir and --edit-dir")

    tile_w = args.tile_width
    w0, h0 = pairs[0][1].size
    tile_h = max(60, int(round(tile_w * h0 / w0)))
    header_h = 26
    pad = 8
    pair_w = tile_w * 2 + 2
    cols = args.cols or min(3, len(pairs))
    rows = math.ceil(len(pairs) / cols)
    canvas = Image.new("RGB", (cols * pair_w + (cols + 1) * pad, rows * (tile_h + header_h) + (rows + 1) * pad), (20, 22, 26))
    draw = ImageDraw.Draw(canvas)

    for idx, (stem, im_o, im_e, warn) in enumerate(pairs):
        r, c = divmod(idx, cols)
        x = pad + c * (pair_w + pad)
        y = pad + r * (tile_h + header_h + pad)
        draw.rectangle([x, y, x + pair_w, y + header_h], fill=(175, 45, 45) if warn else (40, 48, 58))
        tag = f"ORIG {stem}  |  EDIT {stem}" + ("  [SIZE/RATIO!]" if warn else "")
        draw.text((x + 6, y + 6), tag, fill=(255, 255, 255))
        canvas.paste(im_o.resize((tile_w, tile_h), Image.Resampling.LANCZOS), (x, y + header_h))
        canvas.paste(im_e.resize((tile_w, tile_h), Image.Resampling.LANCZOS), (x + tile_w + 2, y + header_h))

    canvas.save(out_path, format="JPEG", quality=92, optimize=True)
    print(json.dumps({
        "mode": "pair",
        "pairs": len(pairs),
        "unmatched_edits": unmatched,
        "size_mismatches": mismatches,
        "crop": crop_box,
        "grid_image": str(out_path.resolve()),
    }, ensure_ascii=False, indent=2))


def grab_frame_at(video_path, target_t, rot_deg):
    import av
    best_img = None
    best_diff = 1e9
    best_t = 0.0
    with av.open(str(video_path)) as container:
        vs = next(s for s in container.streams if s.type == "video")
        tb = float(vs.time_base)
        fps = float(vs.average_rate) if vs.average_rate else 30.0
        for idx, frame in enumerate(container.decode(vs)):
            t = float(frame.pts * tb) if frame.pts is not None else (idx / fps)
            diff = abs(t - target_t)
            if diff < best_diff:
                best_diff = diff
                best_t = t
                best_img = apply_rotation_pil(frame.to_image(), rot_deg)
            elif t > target_t + 0.15:
                break
    return best_t, best_img


def cmd_compare(args):
    from PIL import Image, ImageDraw

    orig = Path(args.orig)
    remake = Path(args.remake)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    info_o = get_info(orig)
    info_r = get_info(remake)
    start = float(args.start)
    end = float(args.end) if args.end is not None else min(info_o["duration"], start + info_r["duration"])
    dur_o = max(0.05, end - start)
    dur_r = max(0.05, info_r["duration"])

    n = args.samples
    ratios = [i / max(1, n - 1) for i in range(n)] if n > 1 else [0.0]
    pairs = []
    for r in ratios:
        to, im_o = grab_frame_at(orig, start + r * dur_o, info_o["display_rotation_ccw"])
        tr, im_r = grab_frame_at(remake, r * dur_r, info_r["display_rotation_ccw"])
        if im_o and im_r:
            pairs.append((to - start, im_o, tr, im_r))

    # Build side-by-side comparison grid
    tile_w = 240
    w0, h0 = pairs[0][1].size
    tile_h = max(60, int(round(tile_w * h0 / w0)))
    header_h = 26
    pad = 8
    pair_w = tile_w * 2 + 2
    cols = min(3, len(pairs))
    rows = math.ceil(len(pairs) / cols)
    canvas = Image.new("RGB", (cols * pair_w + (cols + 1) * pad, rows * (tile_h + header_h) + (rows + 1) * pad), (20, 22, 26))
    draw = ImageDraw.Draw(canvas)

    for idx, (to, im_o, tr, im_r) in enumerate(pairs):
        r, c = divmod(idx, cols)
        x = pad + c * (pair_w + pad)
        y = pad + r * (tile_h + header_h + pad)
        draw.rectangle([x, y, x + pair_w, y + header_h], fill=(40, 48, 58))
        draw.text((x + 6, y + 6), f"ORIG {to:.2f}s   |   REMAKE {tr:.2f}s", fill=(255, 255, 255))
        canvas.paste(im_o.resize((tile_w, tile_h), Image.Resampling.LANCZOS), (x, y + header_h))
        canvas.paste(im_r.resize((tile_w, tile_h), Image.Resampling.LANCZOS), (x + tile_w + 2, y + header_h))

    grid_path = out_dir / "compare_grid.jpg"
    canvas.save(grid_path, format="JPEG", quality=90)

    video_out = None
    if not args.no_video:
        ff = find_ffmpeg()
        if ff:
            mp4_path = out_dir / "compare.mp4"
            h_target = min(info_o["height"], info_r["height"], 1280)
            h_target = h_target - (h_target % 2)
            cmd = [
                ff, "-y", "-v", "error",
                "-ss", f"{start:.4f}", "-t", f"{dur_o:.4f}", "-i", str(orig),
                "-i", str(remake),
                "-filter_complex",
                f"[0:v]scale=-2:{h_target},setsar=1[v0];[1:v]scale=-2:{h_target},setsar=1[v1];[v0][v1]hstack=inputs=2[v]",
                "-map", "[v]", "-map", "1:a?",
                "-c:v", "libx264", "-crf", "20", "-pix_fmt", "yuv420p", "-shortest",
                str(mp4_path),
            ]
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if res.returncode == 0 and mp4_path.is_file():
                video_out = str(mp4_path.resolve())

    result = {
        "orig_segment_duration": round(dur_o, 4),
        "remake_duration": round(dur_r, 4),
        "duration_diff_sec": round(dur_r - dur_o, 4),
        "compare_grid": str(grid_path.resolve()),
        "compare_video": video_out,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_info = sub.add_parser("info", help="Inspect exact video metadata, rotation, VFR, FPS, and frame count")
    p_info.add_argument("video", type=Path)
    p_info.set_defaults(func=cmd_info)

    p_init = sub.add_parser("init", help="Allocate a standardized project folder <workspace>/MMDD-复刻<产品>-NN")
    p_init.add_argument("--product", type=str, required=True, help="Short product name (e.g. 彩带 -> 1216-复刻彩带-01)")
    p_init.add_argument("--workspace", type=Path, default=Path("."), help="Workspace root directory (default: current directory)")
    p_init.add_argument("--date", type=str, default=None, help="Optional MMDD or YYYYMMDD date override")
    p_init.add_argument("--prefix", type=str, default="复刻", help="Prefix before product name (default: 复刻)")
    p_init.set_defaults(func=cmd_init)

    p_prep = sub.add_parser("prep", help="One-shot project init + info + survey (cuts/overview/audio) + optional ASR")
    p_prep.add_argument("video", type=Path)
    p_prep.add_argument("--out", type=Path, default=None, help="Explicit output dir (omit and use --product for auto MMDD-复刻<产品>-NN/_work/prep)")
    p_prep.add_argument("--product", type=str, default=None, help="Short product name for auto-allocated project folder (e.g. 彩带)")
    p_prep.add_argument("--workspace", type=Path, default=Path("."), help="Workspace root for --product auto-allocation (default: current directory)")
    p_prep.add_argument("--date", type=str, default=None, help="Optional MMDD or YYYYMMDD date override")
    p_prep.add_argument("--prefix", type=str, default="复刻", help="Prefix before product name (default: 复刻)")
    p_prep.add_argument("--asr", action="store_true", help="Also run local faster-whisper ASR on extracted audio")
    p_prep.add_argument("--model", type=str, default="small")
    p_prep.add_argument("--lang", type=str, default="auto")
    p_prep.add_argument("--device", type=str, default="cpu")
    p_prep.add_argument("--compute-type", type=str, default="int8")
    p_prep.add_argument("--fps", type=float, default=None)
    p_prep.add_argument("--max-tiles", type=int, default=36)
    p_prep.add_argument("--cols", type=int, default=6)
    p_prep.add_argument("--tile-width", type=int, default=260)
    p_prep.add_argument("--scene-thresh", type=float, default=0.26)
    p_prep.add_argument("--min-cut-gap", type=float, default=0.30)
    p_prep.set_defaults(func=cmd_prep)

    p_surv = sub.add_parser("survey", help="Detect scene cuts, build annotated overview contact sheet, extract audio")
    p_surv.add_argument("video", type=Path)
    p_surv.add_argument("--out", type=Path, required=True)
    p_surv.add_argument("--fps", type=float, default=None, help="Sampling FPS for overview tiles (auto if omitted)")
    p_surv.add_argument("--max-tiles", type=int, default=36)
    p_surv.add_argument("--cols", type=int, default=6)
    p_surv.add_argument("--tile-width", type=int, default=260)
    p_surv.add_argument("--scene-thresh", type=float, default=0.26)
    p_surv.add_argument("--min-cut-gap", type=float, default=0.30)
    p_surv.set_defaults(func=cmd_survey)

    p_zoom = sub.add_parser("zoom", help="Generate high-frequency contact sheet for a narrow time range")
    p_zoom.add_argument("video", type=Path)
    p_zoom.add_argument("--start", type=float, required=True)
    p_zoom.add_argument("--end", type=float, required=True)
    p_zoom.add_argument("--out", type=Path, required=True)
    p_zoom.add_argument("--fps", type=float, default=8.0)
    p_zoom.add_argument("--every-frame", action="store_true")
    p_zoom.add_argument("--max-tiles", type=int, default=48)
    p_zoom.add_argument("--cols", type=int, default=6)
    p_zoom.add_argument("--tile-width", type=int, default=240)
    p_zoom.set_defaults(func=cmd_zoom)

    p_ext = sub.add_parser("extract", help="Export clean, auto-rotated lossless PNG keyframes + isolated review sheet")
    p_ext.add_argument("video", type=Path)
    p_ext.add_argument("--out", type=Path, required=True)
    p_ext.add_argument("--times", type=str, default=None, help="Comma-separated source timestamps in seconds")
    p_ext.add_argument("--frames", type=str, default=None, help="Comma-separated 0-based frame indices")
    p_ext.add_argument("--prefix", type=str, default="A")
    p_ext.add_argument("--sheet", type=Path, default=None, help="Optional custom path for isolated review contact sheet")
    p_ext.add_argument("--sheet-tile-width", type=int, default=360)
    p_ext.add_argument("--no-sheet", action="store_true", help="Skip generating the isolated review contact sheet")
    p_ext.set_defaults(func=cmd_extract)

    blend = sub.add_parser("protect-blend", help="Restore original product pixels and save verified RGB PNGs")
    for flag in ("orig", "edit", "out", "orig-dir", "edit-dir", "out-dir"):
        blend.add_argument("--" + flag, type=Path)
    bottom = blend.add_mutually_exclusive_group()
    bottom.add_argument("--bottom-rows", type=int, help="Exact bottom rows on the original pixel grid")
    bottom.add_argument("--bottom-ratio", type=float, help="Bottom fraction in (0,1]")
    blend.add_argument("--zones", type=Path, help="JSON keyed by stem with rects, polygons and optional units")
    blend.add_argument("--feather", type=int, default=12, help="Outer feather width in pixels (0 for hard edge)")
    blend.set_defaults(func=cmd_protect_blend)


    p_grid = sub.add_parser("grid", help="Build 1-turn QA contact sheet (single dir or side-by-side orig vs edit + optional product crop)")
    p_grid.add_argument("--edit-dir", type=Path, required=True)
    p_grid.add_argument("--orig-dir", type=Path, default=None, help="Optional original frames dir for side-by-side ORIG | EDIT QA")
    p_grid.add_argument("--out", type=Path, required=True)
    p_grid.add_argument("--crop", type=str, default=None, help="Optional normalized crop x,y,w,h (0..1) for zoomed product-zone QA")
    p_grid.add_argument("--cols", type=int, default=None)
    p_grid.add_argument("--tile-width", type=int, default=320)
    p_grid.set_defaults(func=cmd_grid)

    p_asr = sub.add_parser("asr", help="Optional local word-level speech transcription via faster-whisper")
    p_asr.add_argument("video", type=Path)
    p_asr.add_argument("--out", type=Path, required=True)
    p_asr.add_argument("--model", type=str, default="small")
    p_asr.add_argument("--lang", type=str, default="auto")
    p_asr.add_argument("--device", type=str, default="cpu")
    p_asr.add_argument("--compute-type", type=str, default="int8")
    p_asr.set_defaults(func=cmd_asr)

    p_cmp = sub.add_parser("compare", help="Build side-by-side QA keyframe grid and synced comparison video")
    p_cmp.add_argument("orig", type=Path)
    p_cmp.add_argument("remake", type=Path)
    p_cmp.add_argument("--out", type=Path, required=True)
    p_cmp.add_argument("--start", type=float, default=0.0)
    p_cmp.add_argument("--end", type=float, default=None)
    p_cmp.add_argument("--samples", type=int, default=6)
    p_cmp.add_argument("--no-video", action="store_true")
    p_cmp.set_defaults(func=cmd_compare)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
