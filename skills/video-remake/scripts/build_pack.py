"""Build a minimal offline, bilingual storyboard package from a reviewed plan."""
import argparse
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import math
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

LANG = {"Flow": ("en", "zh"), "Seedance": ("zh", "en")}
PLATFORM_MAX_IMAGES = {"Flow": 10, "Seedance": 9}


def platform_max_images(platform, mode_str=""):
    if platform == "Seedance":
        m = (mode_str or "").lower()
        if "2.5-flash" in m or "2.5 flash" in m:
            return 10
        if "2.5" in m:
            return 30
        return 9
    return PLATFORM_MAX_IMAGES[platform]


def expected_frame_count(dur):
    """Deterministic keyframe target by segment duration (<=4s:3, 4-6s:5, 6-9s:6, 9-12s:8, 12-15s+:9)."""
    if dur <= 4.0 + 1e-4:
        return 3
    if dur < 6.0 - 1e-4:
        return 5
    if dur <= 9.0 + 1e-4:
        return 6
    if dur <= 12.0 + 1e-4:
        return 8
    return 9
STAMP_RAW = re.compile(r"(?<![\d.])(\d+\.\d{2,})\s*(?:s\b|秒)", re.I)
DURATION_PREFIX = re.compile(
    r"(?:停顿|持续|保持|耗时|大约|约|历时|等待|每隔|生成|一条|一段|共计?|总?时长|全片|整段|本段|长达约?|约为"
    r"|(?:^|[\s，。；、：])(?:前|后)|\b(?:for|lasts?|lasting|about|around|within|over|hold(?:\s+for)?"
    r"|pause(?:\s+for)?|an?|total|length|duration))\s*(?:为|是|of|[:：=])?\s*$", re.I,
)
DURATION_SUFFIX = re.compile(
    r"^\s*(?:后|钟后|内|左右|之久|钟|长度|长|音轨|音频|视频|的(?:视频|片段|镜头|音频|音轨|画面)"
    r"|(?:later|long|duration)\b|-\s*second\b|seconds?\s+(?:long|video|clip|audio)\b)", re.I,
)
# Scope the header exception to its duration, never drop an entire first sentence.
HEADER_DURATION = re.compile(
    r"^\s*(?:(?:以图片1至图片\d+的顺序作为关键帧，)?(?:实拍一条|生成|制作一段|总时长为?)"
    r"|(?:capture|create|generate)\s+an?)\s*(?P<duration>\d+\.\d{2,})\s*(?:秒|s\b)", re.I,
)
EVENT_PREFIX = re.compile(r"(?:\bat|在|到|至|第)\s*$", re.I)
VOICE_CUE_SENT = re.compile(
    r"(?:画外音|口播|旁白|配音|台词|人声时间|\bvoiceover\b|\bvoice\s*cues?\b|\bspoken\s*(?:lines?|cues?)\b|\bnarration\b|\bdialogue\s*(?:cues?|timing)\b)",
    re.I,
)
VOICE_RANGE_RE = re.compile(
    r"(?<![\d.])(\d+\.\d{2,})\s*(?:s\b|秒)?\s*(?:[-–—~]|到|至)\s*(\d+\.\d{2,})\s*(?:s\b|秒)",
    re.I,
)
TAG = re.compile(r"@[A-Z]\d{2}(?!\d)")
EXT = {".png", ".jpg", ".jpeg", ".webp"}


def check(cond, msg):
    if not cond:
        raise ValueError(msg)


def nonempty(x):
    return isinstance(x, str) and bool(x.strip())


def an_or_a(num_str):
    head = num_str.split(".")[0].lstrip("0") or "0"
    if head in {"8", "11", "18"} or (len(head) == 2 and head[0] == "8"):
        return "an"
    return "a"


def extract_timestamps(txt):
    """Return list of (match, float_sec) for timeline timestamps, ignoring prose durations."""
    out = []
    header = HEADER_DURATION.match(txt)
    for m in STAMP_RAW.finditer(txt):
        if header and m.start(1) == header.start("duration"):
            continue
        prefix = txt[max(0, m.start() - 48):m.start()]
        suffix = txt[m.end():m.end() + 40]
        # A comma (including 、) or 的 alone can also separate a real event.
        # Treat these as duration syntax only next to a duration cue or format.
        if not EVENT_PREFIX.search(prefix):
            if DURATION_PREFIX.search(prefix) or DURATION_SUFFIX.match(suffix):
                continue
            if re.match(r"^\s*[的、]\s*\d+:\d+", suffix):
                continue
        out.append((m, float(m.group(1))))
    return out


def extract_voice_timestamps(txt):
    """Extract ordered voiceover cue timestamps from a trailing voiceover block."""
    out = []
    covered = []
    for m in VOICE_RANGE_RE.finditer(txt):
        out.append((m.start(), float(m.group(1))))
        out.append((m.start(2), float(m.group(2))))
        covered.append((m.start(), m.end()))
    for m, val in extract_timestamps(txt):
        if any(a <= m.start() and m.end() <= b for a, b in covered):
            continue
        out.append((m.start(), val))
    out.sort(key=lambda item: item[0])
    return [val for _, val in out]


def split_voice_tail(txt):
    """Split off a trailing voiceover schedule block placed after all @ image tags."""
    last_tag_end = 0
    for m in TAG.finditer(txt):
        last_tag_end = m.end()
    tail = txt[last_tag_end:]
    for m in VOICE_CUE_SENT.finditer(tail):
        split_pos = last_tag_end + m.start()
        candidate = txt[split_pos:]
        before_stamps = extract_timestamps(txt[:split_pos])
        if not before_stamps:
            continue
        if VOICE_RANGE_RE.search(candidate):
            return txt[:split_pos], candidate
        cand_stamps = extract_timestamps(candidate)
        if cand_stamps and cand_stamps[0][1] + 1e-4 < before_stamps[-1][1]:
            return txt[:split_pos], candidate
    return txt, ""


def validate_text(txt, tags, times, end, where):
    check(nonempty(txt) and "\n" not in txt and "\r" not in txt, where + " 需要单段文字")
    check(TAG.findall(txt) == tags and txt.count("@") == len(tags), where + " 图片引用漏写、重复或乱序")
    visual_txt, voice_txt = split_voice_tail(txt)
    stamps = extract_timestamps(visual_txt)
    clock = [val for _, val in stamps]
    check(clock == sorted(clock) and clock and clock[-1] <= end + 1e-4, where + " 时码错误")
    for m, t in zip(TAG.finditer(visual_txt), times):
        prior = [val for sm, val in stamps if sm.end() <= m.start()]
        check(prior and abs(prior[-1] - t) < 1e-4, where + " 请在对应引用之前写时码 " + m[0])
    voice_clock = extract_voice_timestamps(voice_txt) if voice_txt else []
    if voice_clock:
        check(
            voice_clock == sorted(voice_clock) and voice_clock[0] >= -1e-4 and voice_clock[-1] <= end + 1e-4,
            where + " 口播时码错误",
        )
    return clock + voice_clock


def seconds(d):
    text = format(Decimal(str(d)), "f")
    return text + "0" * max(0, 2 - len(text.partition(".")[2])) if "." in text else text + ".00"


def timed(seg, letter, plan):
    """One ordered list of source events drives images and both language pairs."""
    start, end = map(lambda x: Decimal(str(x)), seg["source"])
    dur = end - start
    check(start >= 0 and dur > 0, letter + " 原片区间错误")
    check(Decimal(str(seg.get("duration", dur))) == dur, letter + " 标注时长与原片区间不符")
    seg["duration"] = float(dur)
    aspect = plan["aspect"]
    duration = format(dur.normalize(), "f")
    frames = []
    lines = {p: [[], []] for p in plan["platforms"]}
    last = None
    for src, label, path, zh, en in seg.pop("events"):
        t = Decimal(str(src)) - start
        check((t == 0 if last is None else t > last) and t <= dur, letter + " 事件必须从段首按原片时间顺排且不越界")
        check(nonempty(zh) and nonempty(en), letter + " 每个时点需中英画面说明")
        last = t
        if path:
            frames.append([float(t), label, path])
            check(zh.count("{tag}") <= 1 and en.count("{tag}") <= 1, letter + " 单条事件中 {tag} 最多出现一次")
        else:
            check("{tag}" not in zh and "{tag}" not in en, letter + " 无图事件不可包含 {tag}")
        tag = f"@{letter}{len(frames):02}" if path else ""
        ts = seconds(t)
        for platform, (cn, eng) in lines.items():
            if tag and "{tag}" in zh:
                cn.append(f"{ts}秒，" + zh.replace("{tag}", tag))
            elif platform == "Flow":
                cn.append(f"{ts}秒" + (f"对齐 {tag}，" if tag else "，") + zh)
            else:
                cn.append(f"{ts}秒" + (f"参考 {tag}，" if tag else "，") + zh)

            if tag and "{tag}" in en:
                eng.append(f"At {ts}s: " + en.replace("{tag}", tag))
            elif platform == "Flow":
                eng.append((f"At {ts}s match {tag}. " if tag else f"At {ts}s, ") + en)
            else:
                eng.append((f"At {ts}s use {tag} as the reference. " if tag else f"At {ts}s, ") + en)
    check(last == dur, letter + " 缺少实际结束时刻的画面。若尾图早于段末，追加无图事件")
    seg["frames"] = frames
    art = an_or_a(duration)
    seed_index = plan.get("seed_style", "index") == "index"
    n_frames = len(frames)
    for platform, (cn, eng) in lines.items():
        intro, translation = seg.get(platform + "Intro", seg.get("intro", ["", ""]))
        tail, tail_en = seg.get(platform + "End", seg.get("constraints", ["", ""]))
        check(all(map(nonempty, [intro, translation, tail, tail_en])), letter + " 缺场景或约束")
        if platform == "Flow":
            zh = f"实拍一条{duration}秒、{aspect}的真人视频。"
            en = f"Capture {art} {duration}-second {aspect} live-action video."
        else:
            if n_frames >= 2:
                kf_zh = f"以图片1至图片{n_frames}的顺序作为关键帧，" if seed_index else f"以{letter}01至{letter}{n_frames:02}的顺序作为关键帧，"
                kf_en = f"Using Image 1 through Image {n_frames} in order as keyframes, " if seed_index else f"Using {letter}01 through {letter}{n_frames:02} in order as keyframes, "
                zh = f"{kf_zh}生成{duration}秒{aspect}实拍质感视频，按时间顺序全屏连续呈现。"
                en = f"{kf_en}create {art} {duration}-second {aspect} live-action video, showing each moment full frame in sequence."
            else:
                zh = f"生成{duration}秒{aspect}实拍质感视频，按时间顺序全屏连续呈现。"
                en = f"Create {art} {duration}-second {aspect} live-action video, showing each moment full frame in sequence."
        zh += intro + "".join(cn) + tail
        en = " ".join([en, translation, *eng, tail_en])
        seg[platform] = [en, zh] if platform == "Flow" else [zh, en]


def plain(plan):
    parts = [plan["title"] + "  ·  " + plan["aspect"]]
    for i, seg in enumerate(plan["segments"]):
        letter = chr(65 + i)
        desc = f"{letter} 段  ·  {seg['duration']:g} 秒"
        if "source" in seg:
            desc += "  ·  原片 " + "–".join(map(seconds, seg["source"])) + " 秒"
        parts.extend(["", desc])
        if i > 0 and not seg.get("discontinuous"):
            prev_letter = chr(65 + i - 1)
            prev_last = plan["segments"][i - 1]["frames"][-1][3]
            first_name = seg["frames"][0][3]
            if seg.get("join") or seg.get("boundary") == "continuous":
                parts.append(
                    f"段间衔接：同镜连续（已共享 {prev_last}={first_name}；建议先出 {prev_letter} 段成片，用其真尾帧替换 {first_name} 或用 Flow Extend / Seedance 延长串行生成零接缝）"
                )
            elif seg.get("boundary") == "cut":
                parts.append(f"段间衔接：硬切/转场（{first_name} 为新镜首帧，可与 {prev_letter} 段并发生成）")
        parts.append("   ".join(f"{name}  {sec}s {label}" for sec, label, _, name in seg["frames"]))
        if seg.get("exception"):
            parts.append(seg["exception"])
        if seg.get("note"):
            parts.append(seg["note"])
        for platform in plan["platforms"]:
            pair = seg[platform]
            if platform == "Seedance" and plan.get("seed_style", "index") == "index":
                mapping = "  ".join(
                    f"@图片{k}={name}{Path(dest).suffix}"
                    for k, (_, _, dest, name) in enumerate(seg["frames"], 1)
                )
                parts.extend([
                    "",
                    f"Seedance 上传顺序对照（按此顺序上传本段，每段从 @图片1 重新编号）：{mapping}",
                ])
                pair = [
                    TAG.sub(lambda m: "@图片" + str(int(m[0][2:])), pair[0]),
                    TAG.sub(lambda m: "@Image " + str(int(m[0][2:])), pair[1]),
                ]
            for lang, content in zip(LANG[platform], pair):
                main = LANG[platform][0] == lang
                parts.extend(["", platform + " · " + ("中文" if lang == "zh" else "英文") + ("主稿" if main else "对照"), content])
    return "\n".join(parts) + "\n"


def prepare(plan, base):
    check(nonempty(plan["title"]) and nonempty(plan["aspect"]), "缺少标题或画幅")
    check(re.fullmatch(r"\d+:\d+", plan["aspect"]), "画幅应为 9:16 等格式")
    platforms = plan["platforms"]
    check(platforms and set(platforms) <= set(LANG) and all(map(nonempty, platforms.values())), "检查平台与模式")
    check(1 <= len(plan["segments"]) <= 26, "使用 1 到 26 段")
    for url in plan.get("sources", {}).values():
        check(url.startswith("https://"), "请使用 HTTPS 官方链接")
    files = {}
    audit_meta = {}
    last_sha = None
    prev_end_gap = 0.0
    for i, seg in enumerate(plan["segments"]):
        letter = chr(65 + i)
        boundary = seg.get("boundary")
        if boundary is not None:
            check(isinstance(boundary, str) and boundary in {"cut", "continuous"}, letter + " boundary 仅支持 'cut' 或 'continuous'")
            check(i > 0, letter + " 首段无需声明 boundary")
        if seg.get("join"):
            check(i > 0, letter + " 首段不能声明 join 共用上段尾图")
            check(boundary != "cut", letter + " 不能同时声明 boundary='cut' 与 join=true")
            boundary = "continuous"
        if boundary == "continuous":
            seg["join"] = True
            seg["boundary"] = "continuous"
        if "events" in seg:
            timed(seg, letter, plan)
        dur = float(seg["duration"])
        if "source" in seg:
            a, b = map(lambda x: Decimal(str(x)), seg["source"])
            check(a >= 0 and b - a == Decimal(str(seg["duration"])), letter + " 源区间时长不符")
            if i and "source" in plan["segments"][i - 1] and not seg.get("discontinuous"):
                check(a == Decimal(str(plan["segments"][i - 1]["source"][1])), letter + " 源时间有空隙或重复")
        check(math.isfinite(dur) and dur > 0, letter + " 时长错误")
        frames = seg["frames"]
        check(1 <= len(frames) <= 99, letter + " 图片数错误")
        target_n = expected_frame_count(dur)
        if len(frames) < target_n:
            check(
                nonempty(seg.get("exception")),
                f"{letter} 段时长 {dur:g}s 按分档应至少 {target_n} 张图（当前 {len(frames)} 张），确需少于标准须在 exception 说明原因",
            )
        for platform in platforms:
            cap = platform_max_images(platform, platforms[platform])
            if len(frames) > cap:
                check(
                    nonempty(seg.get("exception")),
                    f"{letter} 有 {len(frames)} 张图，超出 {platform} 单段 {cap} 图上限（请精简、拆段或在 exception 说明）",
                )
        raw_hashes = set()
        for cand_dir in (base / f"frames_{letter}", base / "_work" / f"frames_{letter}", base / "frames"):
            if cand_dir.is_dir():
                for fp in cand_dir.iterdir():
                    if fp.is_file() and fp.suffix.lower() in EXT and fp.stat().st_size > 0:
                        raw_hashes.add(hashlib.sha256(fp.read_bytes()).digest())
        raw_ok_set = {Path(str(x).strip()).stem.upper() for x in (seg.get("raw_ok_frames") or []) if str(x).strip()}
        raw_frames, unapproved_raw, edited_frames = [], [], []
        times, tags, hashes = [], [], set()
        for n, (sec, label, rel) in enumerate(frames, 1):
            t = float(sec)
            name = f"{letter}{n:02}"
            check((t >= 0 if not times else t > times[-1]) and t <= dur + 1e-4, name + " 时间错误")
            check(nonempty(label), name + " 无关键变化说明")
            src = (base / rel).resolve()
            check(src.is_file() and src.suffix.lower() in EXT and src.stat().st_size > 0, name + " 检查图像 " + str(src))
            sha = hashlib.sha256(src.read_bytes()).digest()
            check(sha not in hashes, name + " 段内重复帧")
            is_raw = (sha in raw_hashes) or bool(re.fullmatch(r"frames(?:_[a-z0-9]+)?", src.parent.name, re.I))
            if is_raw:
                raw_frames.append(name)
                if name.upper() not in raw_ok_set and not RAW_OK_LABEL_RE.search(label):
                    unapproved_raw.append(name)
            else:
                edited_frames.append(name)
            if n == 1 and seg.get("join"):
                check(t == 0, name + " 共用边界帧须在本段起点")
                check(sha == last_sha, name + " 声明连续共帧，但与上段尾图不同")
                check(prev_end_gap <= 0.10, name + " 声明连续共帧，但上段尾图须紧贴上段末尾（≤0.10s）")
            last_sha = sha
            hashes.add(sha)
            tags.append("@" + name)
            times.append(t)
            dest = f"{letter}/{name}{src.suffix.lower()}"
            files[dest] = src
            frames[n - 1] = [seconds(sec), label, dest, name]
        audit_meta[i] = {
            "letter": letter,
            "dur": dur,
            "target_n": target_n,
            "raw_frames": raw_frames,
            "unapproved_raw": unapproved_raw,
            "edited_frames": edited_frames,
        }
        prev_end_gap = abs(dur - times[-1])
        for platform in platforms:
            pair = seg[platform]
            check(isinstance(pair, list) and len(pair) == 2, letter + platform + " 需要主稿和译文")
            for text in pair:
                first_sent = re.split(r"[。\n]|\.(?:\s+|$)", text.strip(), maxsplit=1)[0]
                d = re.search(r"(\d+(?:\.\d+)?)\s*(?:-second\b|秒|seconds?\b)", first_sent, re.I)
                check(d and math.isclose(float(d[1]), dur, abs_tol=1e-4), letter + platform + " 提示词首句时长与本段不符")
            clocks = [validate_text(t, tags, times, dur, letter + platform + lang) for t, lang in zip(pair, LANG[platform])]
            check(len(clocks[0]) == len(clocks[1]) and all(math.isclose(a, b, abs_tol=1e-4) for a, b in zip(clocks[0], clocks[1])), letter + platform + " 主稿译稿时码不一致")
    return files, audit_meta


CLAUSE_SPLIT = re.compile(r"[，,。.;；!！?？\n]+")
NEG_CUE = re.compile(
    r"(?:禁止|不要|不得|不可|勿|去除|剥离|没有|无|免|避免|绝不|严禁|"
    r"\bno\b|\bnot\b|\bwithout\b|\bavoid\b|\bnever\b|\bzero\b|\bfree of\b|\bdo not\b|\bdon't\b)",
    re.I,
)
FLOW_TRIGGER_RE = re.compile(
    r"\b(shoot|shooting|whip|whips|whipping|erupt|erupts|erupting|explode|explodes|exploding|explosion|fireworks|tiktok)\b",
    re.I,
)
POST_FX_LEAK_RE = re.compile(
    r"(花字|贴字|字幕|水印|贴纸|箭头标注|虚线圆|\bsubtitles?\b|\bon-screen captions?\b|\bwatermarks?\b|\bpop-?up text\b|\bstickers?\b)",
    re.I,
)
CONTRADICT_RULES = [
    (
        "文字/招牌自相矛盾",
        re.compile(r"(?:无|禁|不要|不得).{0,8}(?:文字|字幕|招牌|字样)|\bno (?:readable )?(?:text|captions|signage|subtitles)\b", re.I),
        re.compile(r"(?:招牌|店招|灯箱|标牌|广告牌|弹出.{0,4}字|\bshop sign\b|\bneon sign\b|\bstorefront sign\b|\bbillboard\b)", re.I),
        False,
    ),
    (
        "闭口与说话自相矛盾",
        re.compile(r"(?:全程静音|全程闭口|不要说话|不对口型|\bsilent throughout\b|\bdo not (?:speak|talk)\b|\bmouth stays closed\b)", re.I),
        re.compile(r"(?:张嘴说话|开口说|口播介绍|\bspeaks? aloud\b|\btalks? to camera\b)", re.I),
        True,
    ),
    (
        "无路人与背景行人自相矛盾",
        re.compile(r"(?:无路人|无其他人物|不要出现任何其他人物|\bno (?:other people|passers-?by|bystanders)\b)", re.I),
        re.compile(r"(?:背景.{0,6}(?:行人|路人)|远处.{0,6}(?:行人|路人)|路过的行人|\bbackground pedestrians?\b|\bpassing crowd\b)", re.I),
        False,
    ),
]
ROLE_SPLIT_CUE = re.compile(r"(?:非说话人|另一人|旁听|其余人|\bnon-speaker\b|\bother person\b|\blistener\b)", re.I)
MULTI_PERSON_RE = re.compile(r"(?:两人|两位|二人|双人|情侣|男女|\btwo people\b|\btwo friends\b|\bcouple\b|\bboth people\b)", re.I)
HEADCOUNT_LOCK_RE = re.compile(r"(?:只有|仅有|仅此|共.{0,2}人|不要出现任何其他人物|无其他人物|\bexactly (?:two|three|2|3)\b|\bonly these\b|\bno other people\b|\bno extra people\b)", re.I)
BODY_PART_RE = re.compile(r"(?:手|腿|脸|胳膊|\bhand\b|\bleg\b|\barm\b)", re.I)
COMPARE_CUE_RE = re.compile(r"(?:对比|差异|前后效果|变白|洗过|未洗|\bbefore and after\b|\bside-by-side comparison\b)", re.I)
SIDE_LOCK_RE = re.compile(r"(?:左手|右手|左腿|右腿|\bleft hand\b|\bright hand\b|\bleft side\b|\bright side\b|\bleft leg\b|\bright leg\b)", re.I)
HANDOVER_RE = re.compile(r"(?:递给|交给|接过|转交|\bhands? (?:it |the \w+ )?over\b|\bpasses? (?:it |the \w+ )?to\b)", re.I)
RELEASE_LOCK_RE = re.compile(r"(?:松手|松开|撤离|撤出|不再触碰|\breleases?\b|\blets? go\b|\bwithdraws?\b)", re.I)
UNIQUE_ITEM_RE = re.compile(
    r"(?:同一件|同一套|同一组|全套|整套|同一支|同一瓶|同一个|同一款|唯一一件|唯一|仅一件|仅此一件|全程只有一|同一条|"
    r"\bsame single\b|\bone single\b|\bonly one\b|\bexact same\b|\bsole item\b|\bsame product\b|\bsame set\b|\bsame bundle\b|\bsame suite\b|\bsame bottle\b|\bsame pouch\b|\bsame item\b|\bexact one\b)",
    re.I,
)
SEAM_CONT_RE = re.compile(
    r"(?:延续上段|接续上段|承接上段|延续前段|承接前段|延续前一|接续前一|无缝衔接上段|"
    r"\bcontinu(?:e|ing)\s+(?:the\s+)?(?:previous|last|close|prior)\b|\bcontinuing\s+from\b|\bpicks?\s+up\s+from\b)",
    re.I,
)
RAW_OK_LABEL_RE = re.compile(r"(?:纯品微距|纯商品微距|满屏商品|满屏产品|原帧微距|\braw_ok\b|\bmacro_keep\b)", re.I)
QUOTE_RE = re.compile(r"[“「\"]([^”」\"]{6,})[”」\"]")


def _opening_window(txt):
    m = STAMP_RAW.search(txt)
    return txt[: (m.end() + 180) if m else 400]


def _norm_speech(text):
    return re.sub(r"[\s,，。！？!?；;、：:\"'“”‘’「」（）()\[\]【】\-—…·]+", "", text or "").lower()


def _extract_dialogue(seg, platforms):
    if nonempty(seg.get("voiceover")):
        return seg["voiceover"].strip()
    found = []
    for p in platforms:
        main_txt = seg[p][0]
        found.extend(m.group(1).strip() for m in QUOTE_RE.finditer(main_txt))
        if found:
            break
    return "。".join(found)


def lint_plan(plan, audit_meta=None):
    """Run mechanical pre-flight lint checks; return list of (level, where, message)."""
    issues = []
    platforms = list(plan["platforms"])
    dialogues = []
    audit_meta = audit_meta or {}
    any_edited_in_plan = any(m.get("edited_frames") for m in audit_meta.values())
    for i, seg in enumerate(plan["segments"]):
        letter = chr(65 + i)
        dialogues.append((letter, _extract_dialogue(seg, platforms)))
        all_main_texts = []
        for platform in platforms:
            main_txt = seg[platform][0]
            all_main_texts.append(main_txt)
            clauses = [c.strip() for c in CLAUSE_SPLIT.split(main_txt) if c.strip()]

            # 1) Flow anti-rejection trigger words (always checked on Flow English main text)
            if platform == "Flow":
                hits = sorted({m.group(1).lower() for m in FLOW_TRIGGER_RE.finditer(main_txt)})
                if hits:
                    issues.append((
                        "WARN",
                        f"{letter}·Flow",
                        f"含 Flow 易拒审词 {hits}，建议改用 capture/record/flick/unfold 等安全实拍词并去除平台名",
                    ))

            # 2) Post-FX / caption / watermark leak in non-negated context (handles comma-listed negations like "no captions, stickers, or watermarks")
            leaks = []
            for sent in re.split(r"[。.;；!！?？\n]+", main_txt):
                for m in POST_FX_LEAK_RE.finditer(sent):
                    win = sent[max(0, m.start() - 48):m.start()]
                    if not NEG_CUE.search(win):
                        leaks.append(m.group(0))
            if leaks:
                issues.append((
                    "WARN",
                    f"{letter}·{platform}",
                    f"非禁令句残留后期包装词 {sorted(set(leaks))}（字幕/花字/水印应剥离留待后期压制）",
                ))

            # 3) Self-contradictions inside the same prompt
            for name, ban_re, want_re, skip_if_role_split in CONTRADICT_RULES:
                bans = [c for c in clauses if ban_re.search(c)]
                if not bans:
                    continue
                if skip_if_role_split and ROLE_SPLIT_CUE.search(main_txt):
                    continue
                wants = [c for c in clauses if want_re.search(c) and not ban_re.search(c) and not NEG_CUE.search(c)]
                if wants:
                    issues.append((
                        "WARN",
                        f"{letter}·{platform}",
                        f"{name}：禁令「{bans[0][:30]}」与正面句「{wants[0][:30]}」冲突，请直接删改源句",
                    ))

        merged = " ".join(all_main_texts)
        # 4) Multi-person / left-right comparison / prop handover guards
        if MULTI_PERSON_RE.search(merged) and not HEADCOUNT_LOCK_RE.search(merged):
            issues.append(("TIP", f"{letter}段", "涉及多人同框但未写明出镜人数上限（建议加「画面全程仅这两人，无其他路人」防撞脸/多出人物）"))
        if BODY_PART_RE.search(merged) and COMPARE_CUE_RE.search(merged) and not SIDE_LOCK_RE.search(merged):
            issues.append(("TIP", f"{letter}段", "涉及身体部位前后对比但未写死左右分工（建议明确左手/右手各自职责防举错手）"))
        if HANDOVER_RE.search(merged) and not RELEASE_LOCK_RE.search(merged):
            issues.append(("TIP", f"{letter}段", "涉及物品递接但未写明谁先松手撤离（建议补写松手撤出防多手穿模）"))
        # 5) Multi-frame single-product uniqueness & deterministic duration-tier cap guard
        if len(seg["frames"]) >= 5 and not UNIQUE_ITEM_RE.search(merged):
            issues.append(("TIP", f"{letter}段", "本段含 5+ 张关键帧，建议声明「各图均为同一件/同一套产品不同时刻，全程唯一」防模型复制多余商品"))
        dur = float(seg["duration"])
        target_n = expected_frame_count(dur)
        if len(seg["frames"]) > target_n and not nonempty(seg.get("exception")):
            issues.append((
                "WARN",
                f"{letter}段",
                f"本段时长 {dur:g}s 按硬分档应锁定 {target_n} 张关键帧（当前 {len(seg['frames'])} 张偏多，会增加改图与 Token 消耗），请精简至 {target_n} 张或在 exception 说明原因",
            ))
        if "Seedance" in platforms and dur < 4.0 - 1e-4 and not nonempty(seg.get("exception")) and not nonempty(seg.get("note")):
            issues.append(("TIP", f"{letter}段", f"本段时长 {dur:g}s 低于 Seedance 最低 4 秒限制（Flow 最低 3 秒），请在 note 标明平台兼容处理方式"))
        # 6) Multi-segment boundary & seam continuity guard
        if i > 0 and not seg.get("discontinuous"):
            btype = seg.get("boundary") or ("continuous" if seg.get("join") else None)
            if not btype:
                issues.append(("TIP", f"{letter}段", "多段工程请显式标注 boundary（'cut' 硬切/转场，或 'continuous' 同镜连续共帧），防段间断档"))
            if btype != "continuous":
                openings = " ".join(_opening_window(seg[p][0]) for p in platforms)
                if SEAM_CONT_RE.search(openings):
                    issues.append((
                        "WARN",
                        f"{letter}段",
                        "未启用连续共帧（boundary='continuous'）但段首出现延续上段画面措辞，请改切到真实硬切帧，或改为连续共帧防断档",
                    ))
        # 7) Zero-token SHA-256 raw-screenshot leak guard (blocks untouched original screenshots mixed into edited packs)
        meta = audit_meta.get(i)
        if meta and seg.get("edited") is not False:
            is_edit_job = bool(seg.get("edited") or plan.get("edited") or any_edited_in_plan)
            if is_edit_job and meta.get("unapproved_raw"):
                leaked = ", ".join(meta["unapproved_raw"])
                issues.append((
                    "WARN",
                    f"{letter}段",
                    f"检测到 {leaked} 与原视频截帧字节完全一致（未改图直接混入交付包，会与同段已改图闪烁串台）；请补齐统一换人换景改图，若确为 100% 满屏纯商品微距（零旧景/旧手/旧物）请在段内 raw_ok_frames 显式登记",
                ))

    # Cross-segment dialogue duplication gate
    seen_pairs = set()
    norms = [(ltr, _norm_speech(dlg)) for ltr, dlg in dialogues]
    for i in range(len(norms) - 1):
        (la, a), (lb, b) = norms[i], norms[i + 1]
        min_ov = 6 if re.search(r"[\u4e00-\u9fff]", a + b) else 18
        if len(a) < min_ov or len(b) < min_ov:
            continue
        max_k = min(len(a), len(b), 48)
        for k in range(max_k, min_ov - 1, -1):
            if a.endswith(b[:k]):
                seen_pairs.add((i, i + 1))
                issues.append(("WARN", f"{la}↔{lb}", f"相邻段首尾台词重叠（{k}字）：「{b[:24]}…」，请按完整句边界只保留在一段"))
                break
    clause_owner = {}
    for idx, (ltr, dlg) in enumerate(dialogues):
        for cl in re.split(r"[。！？!?；;\n]+", dlg):
            nc = _norm_speech(cl)
            min_cl = 8 if re.search(r"[\u4e00-\u9fff]", nc) else 24
            if len(nc) < min_cl:
                continue
            prev = clause_owner.get(nc)
            if prev is not None and prev != idx and (prev, idx) not in seen_pairs:
                seen_pairs.add((prev, idx))
                issues.append(("WARN", f"{dialogues[prev][0]}↔{ltr}", f"完整台词句跨段重复分配：「{cl.strip()[:28]}」，每句全片应只分配一次"))
            elif prev is None:
                clause_owner[nc] = idx
    return issues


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
        check(bool(re.fullmatch(r"\d{4}", mmdd)), f"--date 须为 4 位月日（如 1216）或 8 位日期，当前为：{date_str}")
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


def build(
    config,
    output=None,
    html=False,
    make_zip=False,
    overwrite=False,
    run_lint=True,
    strict_lint=False,
    product=None,
    workspace=Path("."),
    date_str=None,
    prefix="复刻",
):
    plan = json.loads(config.read_text(encoding="utf-8-sig"))
    files, audit_meta = prepare(plan, config.parent)
    lint_issues = lint_plan(plan, audit_meta=audit_meta) if run_lint else []
    if lint_issues:
        for lvl, where, msg in lint_issues:
            print(f"[LINT:{lvl}] {where}: {msg}", file=sys.stderr)
        if strict_lint:
            raise ValueError(f"机械审片发现 {len(lint_issues)} 项待修隐患（--strict-lint 已拦截）")
    auto_mode = output is None or str(output).strip().lower() == "auto"
    if auto_mode:
        prod = product or plan.get("product")
        check(nonempty(prod), "未指定输出目录时，请传 --product 或在清单 JSON 中填写 product 字段")
        proj = allocate_project_dir(workspace, prod, date_str=date_str, prefix=prefix)
        output = (proj / "交付").resolve()
    else:
        output = output.resolve()
    archive = output.with_name(output.name + ".zip")
    if not overwrite:
        check(not output.exists() and (not make_zip or not archive.exists()), "请使用新的输出目录，或加 --overwrite 覆盖更新")
    output.parent.mkdir(exist_ok=True, parents=True)
    page = "提示词.txt"
    if html:
        page = "复制提示词.html"
        template = (Path(__file__).resolve().parents[1] / "assets" / "copy.html").read_text(encoding="utf8")
        payload = json.dumps(plan, ensure_ascii=False).replace("<", r"\u003c")
        check(template.count("__PLAN__") == 1, "复制页模板错误")
        body = template.replace("__PLAN__", payload)
    else:
        body = plain(plan)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "bundle"
        stage.mkdir()
        for rel, src in files.items():
            dest = stage / rel
            dest.parent.mkdir(exist_ok=True)
            shutil.copyfile(src, dest)
        (stage / page).write_text(body, encoding="utf8")
        zpath = None
        if make_zip:
            zpath = Path(tmp) / "pack.zip"
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
                for rel in [page, *files]:
                    z.write(stage / rel, rel)
            with zipfile.ZipFile(zpath) as z:
                check(z.testzip() is None and set(z.namelist()) == {page, *files}, "压缩包校验失败")
        backup = Path(tmp) / "old_output"
        if output.exists():
            output.rename(backup)
        try:
            stage.rename(output)
        except Exception:
            if backup.exists() and not output.exists():
                backup.rename(output)
            raise
        if make_zip and zpath is not None:
            if archive.exists():
                archive.unlink()
            zpath.rename(archive)
    print(f"{len(files)} images, {len(plan['segments'])} segments\n{output / page}")
    if make_zip:
        print(archive)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("plan", type=Path)
    ap.add_argument("output", type=Path, nargs="?", default=None, help="Output delivery dir (omit or 'auto' with --product to auto-allocate <workspace>/MMDD-复刻<产品>-NN/交付)")
    ap.add_argument("--product", type=str, default=None, help="Short product name for auto project folder allocation (e.g. 彩带)")
    ap.add_argument("--workspace", type=Path, default=Path("."), help="Workspace root for auto-allocation (default: current directory)")
    ap.add_argument("--date", type=str, default=None, help="Optional MMDD or YYYYMMDD date override")
    ap.add_argument("--prefix", type=str, default="复刻", help="Folder prefix before product name (default: 复刻)")
    ap.add_argument("--html", action="store_true", help="Explicitly request an HTML page instead of text")
    ap.add_argument("--zip", action="store_true", help="Also write a ZIP")
    ap.add_argument("--overwrite", action="store_true", help="Replace existing output directory/zip atomically")
    ap.add_argument("--strict-lint", action="store_true", help="Fail if pre-flight mechanical lint finds any warning or tip")
    ap.add_argument("--no-lint", action="store_true", help="Skip pre-flight mechanical lint checks")
    a = ap.parse_args()
    build(
        a.plan,
        a.output,
        a.html,
        a.zip,
        a.overwrite,
        run_lint=not a.no_lint,
        strict_lint=a.strict_lint,
        product=a.product,
        workspace=a.workspace,
        date_str=a.date,
        prefix=a.prefix,
    )
