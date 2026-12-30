"""Export a sanitized weekly audit ZIP of video-remake projects and matching Codex sessions.

Zero third-party dependencies (Python 3.9+ stdlib; transparently reads .jsonl and .jsonl.zst when
Python 3.14 compression.zstd or third-party zstandard is available). Never includes raw videos,
images, base64 payloads, account IDs, or unrelated chats from other workspaces.
"""
import argparse
import collections
import csv
from datetime import datetime, timedelta, timezone
import getpass
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import sys
import zipfile

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

IMG_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
PROJ_DIR_RE = re.compile(r"^\d{4}-.+-\d{2,}$")
UUID_RE = re.compile(r"(?i)\b[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}\b")
USER_PATH_RE = re.compile(r"(?i)[A-Z]:[/\\]Users[/\\][^/\\'\"]+")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
TRUNC_MARKERS = (
    "output limit reached",
    "output truncated",
    "output (original token count",
    "warning: truncated",
    "omitted ...",
    "tokens truncated",
)
SHEET_NAME_RE = re.compile(r"(?:overview|zoom_|extract_sheet|qa_edit|grid|compare_grid)", re.I)


def expected_frame_count(dur):
    if dur <= 4.0 + 1e-4:
        return 3
    if dur < 6.0 - 1e-4:
        return 5
    if dur <= 9.0 + 1e-4:
        return 6
    if dur <= 12.0 + 1e-4:
        return 8
    return 9


def norm_path_str(p):
    try:
        s = str(Path(p).resolve())
    except Exception:
        s = str(p)
    s = s.replace("/", "\\").rstrip("\\")
    return s.lower() if os.name == "nt" else s


def is_same_or_subpath(child_str, parent_norm):
    if not child_str:
        return False
    c = norm_path_str(child_str)
    if c == parent_norm:
        return True
    return c.startswith(parent_norm + ("\\" if os.name == "nt" else "/"))


def discover_codex_home(explicit=None):
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    env_home = os.environ.get("CODEX_HOME", "").strip()
    if env_home:
        candidates.append(Path(env_home))
    # If script lives inside <CODEX_HOME>/skills/video-remake/scripts/export_weekly_audit.py
    here = Path(__file__).resolve()
    if len(here.parents) >= 4:
        candidates.append(here.parents[3])
    candidates.append(Path.home() / ".codex")
    for cand in candidates:
        try:
            if (cand / "sessions").is_dir():
                return cand.resolve()
        except OSError:
            continue
    return None


def open_jsonl_lines(path):
    """Yield decoded text lines from .jsonl or .jsonl.zst (returns None if .zst unsupported)."""
    if path.suffix.lower() == ".jsonl":
        def _iter_plain():
            with path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    yield line
        return _iter_plain(), None

    if path.name.lower().endswith(".jsonl.zst"):
        # Python 3.14+ stdlib compression.zstd
        try:
            from compression import zstd as std_zstd  # type: ignore

            def _iter_std_zstd():
                with std_zstd.open(path, "rt", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        yield line
            return _iter_std_zstd(), None
        except Exception:
            pass
        # Optional third-party zstandard
        try:
            import zstandard  # type: ignore

            def _iter_pkg_zstd():
                dctx = zstandard.ZstdDecompressor()
                with path.open("rb") as fh, dctx.stream_reader(fh) as reader:
                    text_stream = io.TextIOWrapper(reader, encoding="utf-8", errors="replace")
                    for line in text_stream:
                        yield line
            return _iter_pkg_zstd(), None
        except Exception:
            return None, "zst_unsupported_on_python_" + ".".join(map(str, sys.version_info[:2]))

    return None, "unsupported_extension"


def make_sanitizer(workspace, codex_home):
    replacements = []
    if workspace:
        replacements.append((str(workspace.resolve()).replace("\\", "/"), "<WORKSPACE>"))
    if codex_home:
        replacements.append((str(codex_home.resolve()).replace("\\", "/"), "<CODEX_HOME>"))
    home = str(Path.home().resolve()).replace("\\", "/")
    replacements.append((home, "<USER_HOME>"))
    replacements.sort(key=lambda x: -len(x[0]))

    def sanitize(text):
        if not text:
            return ""
        s = str(text).replace("\\", "/").replace("\r", "")
        for src, dst in replacements:
            if src:
                s = re.sub(re.escape(src), dst, s, flags=re.I)
        s = USER_PATH_RE.sub("<USER_HOME>", s)
        s = EMAIL_RE.sub("<EMAIL>", s)
        s = UUID_RE.sub("<UUID>", s)
        s = re.sub(r"user-[A-Za-z0-9_-]{8,}", "<USER_ID>", s)
        s = re.sub(r"data:image/[^;]+;base64,[A-Za-z0-9+/=]{32,}", "<IMAGE_BASE64_OMITTED>", s)
        s = re.sub(r"data:audio/[^;]+;base64,[A-Za-z0-9+/=]{32,}", "<AUDIO_BASE64_OMITTED>", s)
        return s

    return sanitize


def parse_iso_utc(ts_str):
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        return datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
    except Exception:
        return None


def fmt_local_dt(dt_obj):
    if not dt_obj:
        return ""
    try:
        return dt_obj.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return dt_obj.strftime("%Y-%m-%d %H:%M:%S")


def peek_session_meta(path):
    """Fast line-1 read to check cwd/timestamp without scanning multi-hundred-MB base64 payloads."""
    gen, err = open_jsonl_lines(path)
    if err or gen is None:
        return None, err
    try:
        for line in gen:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if isinstance(obj, dict) and obj.get("type") == "session_meta":
                return obj, None
            # Some builds may emit another header first; check up to 10 lines
            break
    except Exception as exc:
        return None, f"peek_error:{type(exc).__name__}"
    return None, None


def inspect_codex_session(path, workspace_norm, sanitize, include_all_cwds=False):
    """Stream-parse a Codex rollout JSONL/ZST and return compact sanitized telemetry or None if skipped."""
    meta_obj, err = peek_session_meta(path)
    if err:
        return None, err
    if meta_obj:
        meta_pay = meta_obj.get("payload") if isinstance(meta_obj.get("payload"), dict) else {}
        meta_cwd = meta_pay.get("cwd", "")
        if not include_all_cwds and meta_cwd and not is_same_or_subpath(meta_cwd, workspace_norm):
            return None, None

    gen, err = open_jsonl_lines(path)
    if err or gen is None:
        return None, err

    session_cwd = ""
    session_id = path.stem[-12:]
    first_dt = None
    last_dt = None
    models = collections.Counter()
    efforts = collections.Counter()
    plan_type = ""
    user_turns = 0
    task_complete_count = 0
    task_durations_ms = []
    first_user_request = ""
    used_video_remake = False
    only_audit_export = True
    mentioned_projects = set()

    # Step-level accounting
    tool_calls = {}  # call_id -> {name, args_hint}
    tool_outputs_by_seq = []  # list of (line_no, kind, img_cnt, audio_cnt, chars, trunc)
    steps = []
    seen_response_ids = set()
    latest_token_count_usage = None
    quota_5h_samples = []
    quota_7d_samples = []
    turn1_quota_5h_samples = []
    first_turn_done = False

    image_gen_calls = 0
    image_gen_completed = 0
    image_gen_failed = 0
    image_gen_stems = collections.Counter()
    view_image_total = 0
    view_image_sheet_grid = 0
    view_image_full = 0
    cmd_total = 0
    cmd_failed = 0
    cmd_error_samples = []
    mcp_calls = collections.Counter()
    assistant_final_snippet = ""

    pending_tool_summary = None  # latest tool return observed before the next token_usage_record

    def _classify_tool_return(call_name, img_cnt, audio_cnt, text_sample):
        cname = (call_name or "").lower()
        if "image" in cname and ("gen" in cname or "edit" in cname):
            return "image_gen_return"
        if audio_cnt > 0:
            return "audio_video"
        if img_cnt > 0:
            if SHEET_NAME_RE.search(text_sample or ""):
                return "image_sheet_or_grid"
            if "view_image" in cname or "image" in cname:
                return "image_view_full"
            return "image_other"
        return "text_or_shell"

    for line_no, raw in enumerate(gen, 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue

        dt = parse_iso_utc(obj.get("timestamp"))
        if dt:
            if first_dt is None:
                first_dt = dt
            last_dt = dt

        otype = obj.get("type")
        pay = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
        ptype = pay.get("type")

        if otype == "session_meta":
            session_cwd = pay.get("cwd") or session_cwd
            sid = pay.get("session_id") or pay.get("id")
            if sid:
                session_id = str(sid)[-8:]
            continue

        if otype == "turn_context":
            if pay.get("cwd"):
                session_cwd = pay["cwd"]
            if pay.get("effort"):
                efforts[str(pay["effort"])] += 1
            if pay.get("model"):
                models[str(pay["model"])] += 1
            continue

        if otype == "event_msg":
            if ptype == "task_started":
                user_turns += 1
            elif ptype == "task_complete":
                task_complete_count += 1
                if task_complete_count == 1:
                    first_turn_done = True
                if isinstance(pay.get("duration_ms"), (int, float)):
                    task_durations_ms.append(int(pay["duration_ms"]))
                if pay.get("last_agent_message"):
                    assistant_final_snippet = sanitize(pay["last_agent_message"])[:280]
            elif ptype == "token_count":
                rl = pay.get("rate_limits") if isinstance(pay.get("rate_limits"), dict) else {}
                if rl.get("plan_type"):
                    plan_type = str(rl["plan_type"])
                prim = rl.get("primary") if isinstance(rl.get("primary"), dict) else {}
                sec = rl.get("secondary") if isinstance(rl.get("secondary"), dict) else {}
                if isinstance(prim.get("used_percent"), (int, float)):
                    quota_5h_samples.append(float(prim["used_percent"]))
                    if not first_turn_done:
                        turn1_quota_5h_samples.append(float(prim["used_percent"]))
                if isinstance(sec.get("used_percent"), (int, float)):
                    quota_7d_samples.append(float(sec["used_percent"]))
                info = pay.get("info") if isinstance(pay.get("info"), dict) else {}
                if isinstance(info.get("total_token_usage"), dict):
                    latest_token_count_usage = info["total_token_usage"]
            elif ptype == "item_completed":
                it = pay.get("item") if isinstance(pay.get("item"), dict) else {}
                itype = it.get("type")
                if itype == "UserMessage":
                    content = it.get("content") or []
                    txt = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
                    if "video-remake" in txt.lower() or "复刻" in txt:
                        used_video_remake = True
                    if "export_weekly_audit.py" not in txt:
                        only_audit_export = False
                    if not first_user_request and txt.strip():
                        cleaned_req = txt.split("SKILL.md)")[-1] if "SKILL.md)" in txt else txt
                        first_user_request = sanitize(cleaned_req.strip())[:320]
                    for m in re.finditer(r"\b(\d{4}-复刻[^\s\\/'\"，。；）\)]+-\d{2,})\b", txt):
                        mentioned_projects.add(m.group(1))
                elif itype == "ImageView":
                    view_image_total += 1
                    ipath = str(it.get("path", ""))
                    if SHEET_NAME_RE.search(ipath):
                        view_image_sheet_grid += 1
                    else:
                        view_image_full += 1
                    if "export_weekly_audit" not in ipath:
                        only_audit_export = False
                elif itype == "Extension":
                    kind = str(it.get("kind", ""))
                    if "image_gen" in kind.lower() or "imagegen" in kind.lower():
                        image_gen_calls += 1
                        only_audit_export = False
                        st = str(it.get("status", "")).lower()
                        if st in ("completed", "ok", "succeeded", "success"):
                            image_gen_completed += 1
                        elif st:
                            image_gen_failed += 1
                        inp_imgs = it.get("inputImages") or []
                        if isinstance(inp_imgs, list) and inp_imgs:
                            first_img = inp_imgs[0]
                            p0 = first_img.get("path", "") if isinstance(first_img, dict) else str(first_img)
                            if p0:
                                image_gen_stems[Path(p0).stem.upper()] += 1
                elif itype == "CommandExecution":
                    cmd_total += 1
                    cmd_list = it.get("command") or []
                    cmd_str = " ".join(str(x) for x in cmd_list) if isinstance(cmd_list, list) else str(cmd_list)
                    if "video-remake" in cmd_str.lower() or "probe_video.py" in cmd_str or "build_pack.py" in cmd_str:
                        used_video_remake = True
                    if "export_weekly_audit.py" not in cmd_str:
                        only_audit_export = False
                    for m in re.finditer(r"(\d{4}-复刻[^\\/'\"\s]+-\d{2,})", cmd_str):
                        mentioned_projects.add(m.group(1))
                    ec = it.get("exit_code")
                    if isinstance(ec, int) and ec != 0:
                        cmd_failed += 1
                        if len(cmd_error_samples) < 6:
                            tail = str(it.get("aggregated_output", "")).strip().splitlines()
                            cmd_error_samples.append({
                                "exit_code": ec,
                                "tail": sanitize(tail[-1])[:180] if tail else "",
                            })
                elif itype == "McpToolCall":
                    tname = str(it.get("tool", "unknown"))
                    mcp_calls[tname] += 1
                    only_audit_export = False
            continue

        if otype == "response_item":
            if ptype in ("custom_tool_call", "function_call"):
                cid = pay.get("call_id")
                cname = str(pay.get("name", ""))
                args_str = str(pay.get("arguments") or pay.get("input") or "")
                if cid:
                    tool_calls[cid] = {"name": cname, "hint": args_str[:240]}
                if "video-remake" in args_str.lower() or "probe_video.py" in args_str or "build_pack.py" in args_str:
                    used_video_remake = True
                if "export_weekly_audit.py" not in args_str:
                    only_audit_export = False
                for m in re.finditer(r"(\d{4}-复刻[^\\/'\"\s]+-\d{2,})", args_str):
                    mentioned_projects.add(m.group(1))
            elif ptype in ("custom_tool_call_output", "function_call_output"):
                cid = pay.get("call_id")
                call_info = tool_calls.get(cid, {"name": "", "hint": ""})
                out_val = pay.get("output")
                img_cnt = 0
                audio_cnt = 0
                text_parts = []
                if isinstance(out_val, list):
                    for item in out_val:
                        if not isinstance(item, dict):
                            continue
                        it_t = item.get("type", "")
                        if it_t == "input_image":
                            img_cnt += 1
                        elif it_t == "input_audio":
                            audio_cnt += 1
                        elif it_t in ("input_text", "text", "output_text"):
                            text_parts.append(str(item.get("text", "")))
                elif isinstance(out_val, str):
                    text_parts.append(out_val)
                joined_txt = "\n".join(text_parts)
                trunc = any(m in joined_txt.lower() for m in TRUNC_MARKERS)
                sample_hint = (call_info.get("hint", "") + " " + joined_txt[:300])
                cat = _classify_tool_return(call_info.get("name", ""), img_cnt, audio_cnt, sample_hint)
                pending_tool_summary = {
                    "tool": call_info.get("name", ""),
                    "category": cat,
                    "images": img_cnt,
                    "audio": audio_cnt,
                    "text_chars": len(joined_txt),
                    "truncated": trunc,
                }
                tool_outputs_by_seq.append(pending_tool_summary)
            elif ptype == "message" and pay.get("role") == "user":
                content = pay.get("content") or []
                txt = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
                if "video-remake" in txt.lower() or "复刻" in txt:
                    used_video_remake = True
            continue

        if otype == "token_usage_record":
            rid = pay.get("response_id")
            if rid and rid in seen_response_ids:
                continue
            if rid:
                seen_response_ids.add(rid)
            if pay.get("model"):
                models[str(pay["model"])] += 1
            usage = pay.get("usage") if isinstance(pay.get("usage"), dict) else {}
            inp = int(usage.get("input_tokens", 0) or 0)
            cached = int(usage.get("cached_input_tokens", 0) or 0)
            out_tok = int(usage.get("output_tokens", 0) or 0)
            reason_tok = int(usage.get("reasoning_output_tokens", 0) or 0)
            tot = int(usage.get("total_tokens", inp + out_tok) or 0)
            fresh = max(0, inp - cached)
            prev_cat = "first_request" if not steps else (pending_tool_summary["category"] if pending_tool_summary else "other")
            steps.append({
                "step": len(steps) + 1,
                "turn": max(1, user_turns),
                "time": fmt_local_dt(dt),
                "input": inp,
                "cached": cached,
                "uncached": fresh,
                "output": out_tok,
                "reasoning": reason_tok,
                "total": tot,
                "prev_category": prev_cat,
                "prev_tool": pending_tool_summary["tool"] if pending_tool_summary else "",
                "prev_images": pending_tool_summary["images"] if pending_tool_summary else 0,
                "prev_audio": pending_tool_summary["audio"] if pending_tool_summary else 0,
                "prev_truncated": pending_tool_summary["truncated"] if pending_tool_summary else False,
            })
            pending_tool_summary = None

    if not include_all_cwds and session_cwd and not is_same_or_subpath(session_cwd, workspace_norm):
        return None, None
    if only_audit_export and not used_video_remake and not steps:
        return None, None
    if only_audit_export and cmd_total <= 2 and image_gen_calls == 0 and not used_video_remake:
        return None, None

    # Aggregate step metrics
    total_input = sum(s["input"] for s in steps)
    total_cached = sum(s["cached"] for s in steps)
    total_uncached = sum(s["uncached"] for s in steps)
    total_output = sum(s["output"] for s in steps)
    total_reasoning = sum(s["reasoning"] for s in steps)
    total_tokens = sum(s["total"] for s in steps)
    peak_context = max((s["input"] for s in steps), default=0)

    # Fallback if an older Codex log only emitted token_count without token_usage_record
    if total_tokens == 0 and latest_token_count_usage:
        total_input = int(latest_token_count_usage.get("input_tokens", 0) or 0)
        total_cached = int(latest_token_count_usage.get("cached_input_tokens", 0) or 0)
        total_uncached = max(0, total_input - total_cached)
        total_output = int(latest_token_count_usage.get("output_tokens", 0) or 0)
        total_reasoning = int(latest_token_count_usage.get("reasoning_output_tokens", 0) or 0)
        total_tokens = int(latest_token_count_usage.get("total_tokens", total_input + total_output) or 0)

    if total_tokens == 0 and image_gen_calls == 0 and not used_video_remake:
        return None, None

    cache_hit_pct = round(100.0 * total_cached / total_input, 2) if total_input > 0 else 0.0

    # Image-related uncached token share & breakdown
    cat_uncached = collections.Counter()
    for s in steps:
        cat_uncached[s["prev_category"]] += s["uncached"]
    image_uncached = (
        cat_uncached["image_gen_return"]
        + cat_uncached["image_view_full"]
        + cat_uncached["image_sheet_or_grid"]
        + cat_uncached["image_other"]
    )
    image_uncached_pct = round(100.0 * image_uncached / total_uncached, 2) if total_uncached > 0 else 0.0
    total_img_blocks = sum(o["images"] for o in tool_outputs_by_seq)
    total_audio_blocks = sum(o["audio"] for o in tool_outputs_by_seq)
    trunc_count = sum(1 for o in tool_outputs_by_seq if o["truncated"])

    # Detect prompt cache expiration drops mid-session (e.g., idle >5-10 min)
    cache_drop_events = 0
    for a, b in zip(steps, steps[1:]):
        if a["cached"] >= 15000 and b["cached"] < a["cached"] * 0.70 and b["uncached"] >= 10000:
            cache_drop_events += 1

    # Second-half snowball share
    half = len(steps) // 2
    late_half_pct = (
        round(100.0 * sum(s["total"] for s in steps[half:]) / total_tokens, 2)
        if steps and total_tokens > 0
        else 0.0
    )

    rework_calls = sum(max(0, c - 1) for c in image_gen_stems.values())
    wall_sec = round(sum(task_durations_ms) / 1000.0, 1) if task_durations_ms else (
        round((last_dt - first_dt).total_seconds(), 1) if (first_dt and last_dt) else 0.0
    )

    q5_start = quota_5h_samples[0] if quota_5h_samples else None
    q5_end = quota_5h_samples[-1] if quota_5h_samples else None
    q5_delta = round(q5_end - q5_start, 2) if (q5_start is not None and q5_end is not None) else None
    t1_steps = [s for s in steps if s.get("turn", 1) == 1]
    t1_responses = len(t1_steps)
    t1_tokens = sum(s["total"] for s in t1_steps)
    t1_q5_delta = (
        round(turn1_quota_5h_samples[-1] - turn1_quota_5h_samples[0], 2)
        if len(turn1_quota_5h_samples) >= 2
        else (0.0 if len(turn1_quota_5h_samples) == 1 else None)
    )
    q7_start = quota_7d_samples[0] if quota_7d_samples else None
    q7_end = quota_7d_samples[-1] if quota_7d_samples else None
    q7_delta = round(q7_end - q7_start, 2) if (q7_start is not None and q7_end is not None) else None

    primary_model = models.most_common(1)[0][0] if models else "unknown"
    primary_effort = efforts.most_common(1)[0][0] if efforts else "default"

    summary = {
        "session_tag": session_id,
        "date": fmt_local_dt(first_dt)[:10] if first_dt else "",
        "start_time": fmt_local_dt(first_dt),
        "end_time": fmt_local_dt(last_dt),
        "wall_seconds": wall_sec,
        "used_video_remake": used_video_remake,
        "projects": sorted(mentioned_projects),
        "model": primary_model,
        "effort": primary_effort,
        "plan_type": plan_type,
        "user_turns": user_turns,
        "responses": len(steps),
        "first_turn_responses": t1_responses,
        "first_turn_tokens": t1_tokens,
        "first_turn_5h_delta": t1_q5_delta,
        "total_tokens": total_tokens,
        "input_tokens": total_input,
        "cached_input_tokens": total_cached,
        "uncached_input_tokens": total_uncached,
        "cache_hit_pct": cache_hit_pct,
        "output_tokens": total_output,
        "reasoning_output_tokens": total_reasoning,
        "peak_context_tokens": peak_context,
        "late_half_tokens_pct": late_half_pct,
        "cache_drop_events": cache_drop_events,
        "image_uncached_tokens": image_uncached,
        "image_uncached_pct": image_uncached_pct,
        "image_uncached_breakdown": {
            "sheet_or_grid": cat_uncached["image_sheet_or_grid"],
            "gen_return": cat_uncached["image_gen_return"],
            "full_view": cat_uncached["image_view_full"],
            "other": cat_uncached["image_other"],
        },
        "image_blocks_in_context": total_img_blocks,
        "audio_blocks_in_context": total_audio_blocks,
        "image_gen_calls": image_gen_calls,
        "image_gen_completed": image_gen_completed,
        "image_gen_failed": image_gen_failed,
        "image_gen_rework_calls": rework_calls,
        "view_image_total": view_image_total,
        "view_image_sheet_grid": view_image_sheet_grid,
        "view_image_full": view_image_full,
        "command_total": cmd_total,
        "command_failed": cmd_failed,
        "truncation_events": trunc_count,
        "quota_5h_start": q5_start,
        "quota_5h_end": q5_end,
        "quota_5h_delta": q5_delta,
        "quota_7d_start": q7_start,
        "quota_7d_end": q7_end,
        "quota_7d_delta": q7_delta,
        "first_request_sanitized": first_user_request,
        "final_answer_snippet": assistant_final_snippet,
        "command_error_samples": cmd_error_samples,
        "mcp_calls": dict(mcp_calls),
        "steps": steps,
    }
    return summary, None


def sha256_file(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def audit_project_dirs(workspace, cutoff_dt=None):
    """Inspect MMDD-复刻*-NN project folders inside workspace (text metadata + raw-frame hash check only)."""
    records = []
    for item in sorted(workspace.iterdir()):
        if not item.is_dir():
            continue
        is_proj = bool(PROJ_DIR_RE.match(item.name)) or (item / "交付").is_dir() or (item / "拆解分析报告.md").is_file()
        if not is_proj:
            continue
        mtime = datetime.fromtimestamp(item.stat().st_mtime, tz=timezone.utc)
        if cutoff_dt and mtime < cutoff_dt:
            continue

        work_dir = item / "_work"
        deliv_dir = item / "交付"
        prep_json = work_dir / "prep" / "prep.json"
        plan_json = work_dir / "plan.json"

        src_dur = None
        src_res = ""
        asr_ok = ""
        if prep_json.is_file():
            try:
                pj = json.loads(prep_json.read_text(encoding="utf-8-sig"))
                info = pj.get("info") or {}
                src_dur = info.get("duration")
                if info.get("width") and info.get("height"):
                    src_res = f"{info['width']}x{info['height']}"
                if isinstance(pj.get("asr"), dict):
                    asr_ok = str(bool(pj["asr"].get("ok")))
            except Exception:
                pass

        seg_count = 0
        seg_durs = []
        plan_expected = 0
        if plan_json.is_file():
            try:
                pl = json.loads(plan_json.read_text(encoding="utf-8-sig"))
                segs = pl.get("segments") or []
                seg_count = len(segs)
                for s in segs:
                    if "source" in s and len(s["source"]) == 2:
                        d = round(float(s["source"][1]) - float(s["source"][0]), 3)
                    else:
                        d = float(s.get("duration", 0) or 0)
                    if d > 0:
                        seg_durs.append(d)
                        plan_expected += expected_frame_count(d)
            except Exception:
                pass

        # Compare delivery images against _work/frames_* SHA-256 to measure raw-screenshot leaks
        raw_hashes = set()
        if work_dir.is_dir():
            for sub in work_dir.iterdir():
                if sub.is_dir() and re.fullmatch(r"frames(?:_[a-z0-9]+)?", sub.name, re.I):
                    for fp in sub.iterdir():
                        if fp.is_file() and fp.suffix.lower() in IMG_EXTS:
                            raw_hashes.add(sha256_file(fp))

        deliv_imgs = []
        raw_identical = []
        if deliv_dir.is_dir():
            for p in sorted(deliv_dir.rglob("*")):
                if p.is_file() and p.suffix.lower() in IMG_EXTS:
                    deliv_imgs.append(p)
                    if raw_hashes and sha256_file(p) in raw_hashes:
                        raw_identical.append(p.stem)

        records.append({
            "project_name": item.name,
            "modified_time": fmt_local_dt(mtime),
            "source_duration_s": src_dur if src_dur is not None else "",
            "source_resolution": src_res,
            "asr_ok": asr_ok,
            "segment_count": seg_count,
            "segment_durations": "+".join(f"{d:g}s" for d in seg_durs),
            "tier_expected_images": plan_expected if plan_expected else "",
            "delivery_images": len(deliv_imgs),
            "raw_screenshot_identical_count": len(raw_identical),
            "raw_screenshot_identical_names": ",".join(raw_identical),
            "has_report_md": (item / "拆解分析报告.md").is_file(),
            "has_prompts_txt": (deliv_dir / "提示词.txt").is_file(),
            "has_plan_json": plan_json.is_file(),
        })
    return records


def write_csv_bytes(headers, rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    writer.writerows(rows)
    # UTF-8 with BOM so Windows Excel/WPS opens Chinese cleanly without mojibake
    return buf.getvalue().encode("utf-8-sig")


def build_summary_md(label, days_desc, sessions, projects, warnings):
    lines = [
        f"# video-remake 复刻用量周报摘要（{label}）",
        "",
        f"- **统计范围**：{days_desc}",
        f"- **匹配复刻对话数**：{len(sessions)} 条",
        f"- **扫描到复刻工程数**：{len(projects)} 个",
        "",
    ]
    if sessions:
        tot_toks = [s["total_tokens"] for s in sessions]
        unc_toks = [s["uncached_input_tokens"] for s in sessions]
        img_pcts = [s["image_uncached_pct"] for s in sessions if s["uncached_input_tokens"] > 0]
        gens = [s["image_gen_calls"] for s in sessions]
        reworks = [s["image_gen_rework_calls"] for s in sessions]
        cache_drops = sum(s["cache_drop_events"] for s in sessions)
        multi_turn = sum(1 for s in sessions if s["user_turns"] > 1)
        cmd_fails = sum(s["command_failed"] for s in sessions)
        lines.extend([
            "## 一、会话级用量总览",
            f"- **单条平均累计 Token**：{int(sum(tot_toks)/len(tot_toks)):,}（最小 {min(tot_toks):,} / 最大 {max(tot_toks):,}）",
            f"- **单条平均未缓存输入**：{int(sum(unc_toks)/len(unc_toks)):,}",
            f"- **图片类平均占未缓存输入**：{round(sum(img_pcts)/len(img_pcts), 1) if img_pcts else 0}%",
            f"- **生图总调用次数**：{sum(gens)} 次（其中同帧返工 {sum(reworks)} 次）",
            f"- **异常方差风险信号**：多轮追问/复开旧会话 {multi_turn} 次 ｜ 缓存中途过期 {cache_drops} 次 ｜ 脚本报错 {cmd_fails} 次",
            "",
        ])
    if projects:
        leaked_projs = [p for p in projects if p["raw_screenshot_identical_count"] > 0]
        lines.extend([
            "## 二、工程交付核查总览",
            f"- **累计交付图片数**：{sum(p['delivery_images'] for p in projects)} 张",
            f"- **存在原视频截图同哈希交付的工程**：{len(leaked_projs)} / {len(projects)} 个",
            "",
        ])
    if warnings:
        lines.append("## 三、采集备注")
        for w in warnings[:20]:
            lines.append(f"- {w}")
        lines.append("")
    return "\n".join(lines)


def sanitize_filename_token(text):
    clean = re.sub(r'[\\/:*?"<>|\r\n\t\s]+', "", (text or "").strip())
    return clean[:24] or "member"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--workspace", type=Path, default=Path("."), help="AI video-remake project folder (default: current directory)")
    ap.add_argument("--days", type=int, default=6, help="Lookback window in days (default: 6, covers Mon-Fri & Mon-Sat)")
    ap.add_argument("--all", action="store_true", help="Include all historical records matching this workspace (overrides --days)")
    ap.add_argument("--name", type=str, default=None, help="Employee name or tag for the ZIP filename")
    ap.add_argument("--codex-home", type=Path, default=None, help="Explicit CODEX_HOME directory override")
    ap.add_argument("--out", type=Path, default=None, help="Explicit output ZIP file path")
    ap.add_argument("--include-all-cwds", action="store_true", help="Scan all video-remake sessions regardless of cwd")
    args = ap.parse_args()

    workspace = args.workspace.resolve()
    if not workspace.is_dir():
        raise FileNotFoundError(f"Workspace directory not found: {workspace}")
    workspace_norm = norm_path_str(workspace)

    now_utc = datetime.now(timezone.utc)
    cutoff_dt = None if args.all else (now_utc - timedelta(days=max(1, args.days)))
    days_desc = "全部历史" if args.all else f"近 {max(1, args.days)} 天（自 {fmt_local_dt(cutoff_dt)} 起）"

    codex_home = discover_codex_home(args.codex_home)
    sanitize = make_sanitizer(workspace, codex_home)
    warnings = []

    sessions = []
    if codex_home is None:
        warnings.append("未自动找到本机 Codex sessions 目录（可传 --codex-home 指定），本次仅导出项目文件夹统计。")
    else:
        sessions_root = codex_home / "sessions"
        candidates = []
        for p in sessions_root.rglob("*"):
            if not p.is_file():
                continue
            low = p.name.lower()
            if not (low.endswith(".jsonl") or low.endswith(".jsonl.zst")):
                continue
            if cutoff_dt:
                mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
                if mtime < cutoff_dt:
                    continue
            candidates.append(p)
        candidates.sort(key=lambda p: p.stat().st_mtime)

        zst_skipped = 0
        for p in candidates:
            rec, err = inspect_codex_session(p, workspace_norm, sanitize, include_all_cwds=args.include_all_cwds)
            if err:
                if err.startswith("zst_unsupported"):
                    zst_skipped += 1
                else:
                    warnings.append(f"跳过异常日志 {p.name}: {err}")
                continue
            if rec is not None:
                sessions.append(rec)
        if zst_skipped:
            warnings.append(f"跳过 {zst_skipped} 个 .jsonl.zst 压缩日志（当前 Python 缺少 zstd 模块，可升级 Python 3.14 或 pip install zstandard）")

    projects = audit_project_dirs(workspace, cutoff_dt=cutoff_dt)

    default_tag = args.name or platform.node() or getpass.getuser() or "member"
    label = sanitize_filename_token(default_tag)
    today_str = datetime.now().strftime("%Y%m%d")
    out_zip = args.out.resolve() if args.out else (workspace / f"周报_{label}_{today_str}.zip")
    out_zip.parent.mkdir(parents=True, exist_ok=True)

    # Build 00_本周复刻用量汇总表.csv
    sess_headers = [
        "日期", "开始时间", "会话标识", "命中video-remake", "涉及工程", "模型", "推理档位", "订阅类型",
        "用户轮数", "首轮响应数", "首轮累计Token", "首轮5h增量_%", "全会话响应数", "总耗时_秒", "累计总Token", "累计输入", "已缓存输入", "未缓存输入",
        "缓存命中率_%", "输出Token", "其中推理Token", "峰值上下文", "后半程累计占比_%", "缓存过期次数",
        "图片未缓存Token", "图片未缓存占比_%", "上下文图像块数", "上下文音频块数",
        "生图总次数", "生图成功", "生图失败", "同帧返工次数",
        "看图总次数", "看拼图次数", "看全幅图次数", "命令总数", "命令报错数", "输出截断次数",
        "5h起始_%", "5h结束_%", "5h增量_%", "7d起始_%", "7d结束_%", "7d增量_%", "首轮需求摘要(脱敏)",
    ]
    sess_rows = [
        [
            s["date"], s["start_time"], s["session_tag"], "是" if s["used_video_remake"] else "否",
            ";".join(s["projects"]), s["model"], s["effort"], s["plan_type"],
            s["user_turns"], s["first_turn_responses"], s["first_turn_tokens"],
            "" if s["first_turn_5h_delta"] is None else s["first_turn_5h_delta"],
            s["responses"], s["wall_seconds"], s["total_tokens"], s["input_tokens"],
            s["cached_input_tokens"], s["uncached_input_tokens"], s["cache_hit_pct"],
            s["output_tokens"], s["reasoning_output_tokens"], s["peak_context_tokens"],
            s["late_half_tokens_pct"], s["cache_drop_events"],
            s["image_uncached_tokens"], s["image_uncached_pct"],
            s["image_blocks_in_context"], s["audio_blocks_in_context"],
            s["image_gen_calls"], s["image_gen_completed"], s["image_gen_failed"], s["image_gen_rework_calls"],
            s["view_image_total"], s["view_image_sheet_grid"], s["view_image_full"],
            s["command_total"], s["command_failed"], s["truncation_events"],
            "" if s["quota_5h_start"] is None else s["quota_5h_start"],
            "" if s["quota_5h_end"] is None else s["quota_5h_end"],
            "" if s["quota_5h_delta"] is None else s["quota_5h_delta"],
            "" if s["quota_7d_start"] is None else s["quota_7d_start"],
            "" if s["quota_7d_end"] is None else s["quota_7d_end"],
            "" if s["quota_7d_delta"] is None else s["quota_7d_delta"],
            s["first_request_sanitized"],
        ]
        for s in sessions
    ]

    # Build 01_工程目录核查表.csv
    proj_headers = [
        "工程名称", "最后修改时间", "原片时长_秒", "原片分辨率", "本地ASR",
        "分段数", "各段时长", "分档应有图数", "实际交付图数",
        "原截图同哈希数", "原截图同哈希图号", "含拆解报告", "含提示词", "含plan_json",
    ]
    proj_rows = [
        [
            p["project_name"], p["modified_time"], p["source_duration_s"], p["source_resolution"], p["asr_ok"],
            p["segment_count"], p["segment_durations"], p["tier_expected_images"], p["delivery_images"],
            p["raw_screenshot_identical_count"], p["raw_screenshot_identical_names"],
            "是" if p["has_report_md"] else "否",
            "是" if p["has_prompts_txt"] else "否",
            "是" if p["has_plan_json"] else "否",
        ]
        for p in projects
    ]

    summary_md = build_summary_md(label, days_desc, sessions, projects, warnings)

    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("00_本周复刻用量汇总表.csv", write_csv_bytes(sess_headers, sess_rows))
        zf.writestr("01_工程目录核查表.csv", write_csv_bytes(proj_headers, proj_rows))
        zf.writestr("02_周报摘要.md", summary_md.encode("utf-8"))
        for idx, s in enumerate(sessions, 1):
            fname = f"sessions/{idx:02d}_{s['date'] or 'nodate'}_{s['session_tag']}.json"
            zf.writestr(fname, json.dumps(s, ensure_ascii=False, indent=2).encode("utf-8"))
        for p in projects:
            pdir = workspace / p["project_name"]
            rep = pdir / "拆解分析报告.md"
            if rep.is_file() and rep.stat().st_size <= 200_000:
                zf.writestr(f"projects/{p['project_name']}/拆解分析报告.md", sanitize(rep.read_text(encoding="utf-8-sig", errors="replace")).encode("utf-8"))

    result = {
        "ok": True,
        "zip_path": str(out_zip),
        "zip_size_kb": round(out_zip.stat().st_size / 1024.0, 1),
        "range": days_desc,
        "sessions_exported": len(sessions),
        "projects_audited": len(projects),
        "warnings": warnings,
    }
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
