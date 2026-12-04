"""Video triage, storyboard contact sheets, danmaku peaks, and surgical FFmpeg helpers."""
from __future__ import annotations

import colorsys
import io
import json
import math
import os
import re
import shutil
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

WEB_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
BILI_REFERER = "https://www.bilibili.com/"
MAX_IMAGE_BYTES = 2_500_000
CACHE_MAX_BYTES = 250 * 1024 * 1024


@dataclass
class VideoRef:
    bvid: str = ""
    aid: int = 0
    page: int | None = None
    time_sec: float | None = None
    raw: str = ""


_BV_RE = re.compile(r"(?<![0-9A-Za-z])(BV1[0-9A-Za-z]{9})(?![0-9A-Za-z])")
_AV_RE = re.compile(r"(?<![0-9A-Za-z])av(\d{1,12})(?![0-9A-Za-z])", re.IGNORECASE)
_B23_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:b23\.tv|bili2233\.cn)/[0-9A-Za-z_-]+", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"'\]）】]+", re.IGNORECASE)


def extract_b23_url(target: str) -> str:
    """Extract a Bilibili short link (b23.tv / bili2233.cn) from a URL or mobile share text."""
    raw = str(target or "").strip()
    if not raw:
        return ""
    m = _B23_RE.search(raw)
    if not m:
        return ""
    found = m.group(0)
    if not found.lower().startswith(("http://", "https://")):
        found = "https://" + found
    return found


def _parse_time_param(raw: str) -> float | None:
    if not raw:
        return None
    s = raw.strip().lower()
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return float(s)
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?", s)
    if m and any(m.groups()):
        h, mi, se = (int(x or 0) for x in m.groups())
        return float(h * 3600 + mi * 60 + se)
    return None


def parse_video_ref(target: str) -> VideoRef:
    raw = str(target or "").strip()
    ref = VideoRef(raw=raw)
    if not raw:
        return ref
    m_bv = _BV_RE.search(raw)
    if m_bv:
        ref.bvid = m_bv.group(1)
    else:
        m_av = _AV_RE.search(raw)
        if m_av:
            ref.aid = int(m_av.group(1))
    url_candidate = ""
    m_url = _URL_RE.search(raw)
    if m_url:
        url_candidate = m_url.group(0)
    elif "?" in raw:
        url_candidate = "https://" + raw.lstrip("/")
    if url_candidate:
        try:
            u = urlparse(url_candidate)
            qs = parse_qs(u.query)
            if "p" in qs and qs["p"]:
                try:
                    p = int(qs["p"][0])
                    if p >= 1:
                        ref.page = p
                except ValueError:
                    pass
            for k in ("t", "start_progress"):
                if k in qs and qs[k]:
                    t = _parse_time_param(qs[k][0])
                    if t is not None and t >= 0:
                        ref.time_sec = t / 1000.0 if k == "start_progress" and t > 36000 else t
                        break
        except Exception:
            pass
    return ref


def format_ts(sec: float) -> str:
    s = max(0, int(round(sec)))
    h, rem = divmod(s, 3600)
    m, sec_i = divmod(rem, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{sec_i:02d}"
    return f"{m:02d}:{sec_i:02d}"


def ensure_https(url: str) -> str:
    u = str(url or "").strip()
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http://"):
        return "https://" + u[len("http://"):]
    return u


def cover_url(pic: str, width: int = 512) -> str:
    base = ensure_https(str(pic).split("@", 1)[0])
    return f"{base}@{int(width)}w.jpg"


def image_headers() -> dict[str, str]:
    # Never send SESSDATA to image CDN hosts
    return {"User-Agent": WEB_UA, "Referer": BILI_REFERER}


def snapshot_entries(data: dict[str, Any], duration: float = 0.0) -> list[tuple[float, int]]:
    raws: list[tuple[float, int]] = []
    for i, item in enumerate(data.get("index") or []):
        ts = item.get("timestamp") if isinstance(item, dict) else item
        try:
            raws.append((float(ts), i))
        except (TypeError, ValueError):
            continue
    if not raws:
        return []
    biggest = max(v for v, _ in raws)
    looks_ms = duration > 0 and biggest > duration * 1.5
    scale = 1000.0 if looks_ms else 1.0
    return [(v / scale, i) for v, i in raws]


def parse_pvdata(raw: bytes) -> list[tuple[float, int]]:
    if not raw or len(raw) % 2 != 0:
        return []
    count = len(raw) // 2
    if count > 20000:
        return []
    secs = struct.unpack(f">{count}H", raw)
    return [(float(sec), i) for i, sec in enumerate(secs)]


def crop_tile(sheet_bytes: bytes, tile_index: int, tw: int, th: int) -> bytes:
    from PIL import Image

    img = Image.open(io.BytesIO(sheet_bytes))
    cols = max(1, img.width // max(1, tw))
    rows = max(1, img.height // max(1, th))
    if tile_index >= cols * rows or tile_index < 0:
        raise RuntimeError(f"tile index {tile_index} out of range ({cols}x{rows})")
    col, row = tile_index % cols, tile_index // cols
    tile = img.crop((col * tw, row * th, (col + 1) * tw, (row + 1) * th)).convert("RGB")
    buf = io.BytesIO()
    tile.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _pick_font(size: int):
    from PIL import ImageFont

    candidates = [
        # Windows
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\consolab.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        # macOS
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        # Linux
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def build_contact_sheet(
    tiles: list[tuple[float, bytes]],
    cols: int = 4,
    cell_w: int = 360,
    cell_h: int = 202,
    header: str = "",
) -> bytes:
    """Stitch [(timestamp_sec, jpeg_bytes), ...] into one timestamp-badged PNG."""
    from PIL import Image, ImageDraw

    if not tiles:
        raise ValueError("tiles must not be empty")
    cols = max(1, min(cols, len(tiles), 6))
    rows = (len(tiles) + cols - 1) // cols
    pad = 8
    header_h = 34 if header else 0
    canvas_w = pad + cols * (cell_w + pad)
    canvas_h = header_h + pad + rows * (cell_h + pad)

    canvas = Image.new("RGB", (canvas_w, canvas_h), (18, 17, 26))
    draw = ImageDraw.Draw(canvas)
    font = _pick_font(16)
    small_font = _pick_font(14)

    if header:
        draw.text((pad, 7), header[:90], fill=(224, 218, 245), font=font)

    for idx, (sec, raw) in enumerate(tiles):
        r, c = divmod(idx, cols)
        x = pad + c * (cell_w + pad)
        y = header_h + pad + r * (cell_h + pad)
        try:
            tile_im = Image.open(io.BytesIO(raw)).convert("RGB")
            tile_im = tile_im.resize((cell_w, cell_h), Image.Resampling.LANCZOS)
            canvas.paste(tile_im, (x, y))
        except Exception:
            draw.rectangle([x, y, x + cell_w, y + cell_h], fill=(40, 36, 52))
        label = f"#{idx + 1} {format_ts(sec)}"
        bbox = draw.textbbox((0, 0), label, font=small_font)
        tw = max(10, bbox[2] - bbox[0])
        th = max(10, bbox[3] - bbox[1])
        draw.rounded_rectangle(
            [x + 6, y + 6, x + 6 + tw + 12, y + 6 + th + 8],
            radius=5,
            fill=(15, 14, 22),
            outline=(167, 139, 250),
            width=1,
        )
        draw.text((x + 12, y + 9), label, fill=(235, 252, 245), font=small_font)

    out = io.BytesIO()
    canvas.save(out, format="PNG", optimize=True)
    return out.getvalue()


def format_subtitle_lines(
    body: list[dict[str, Any]],
    with_timestamps: bool = True,
    merge_gap_sec: float = 1.5,
    max_segment_sec: float = 20.0,
) -> list[str]:
    """Merge short cue lines cleanly while preserving timestamps."""
    lines: list[str] = []
    cur_start: float | None = None
    cur_end: float = 0.0
    cur_parts: list[str] = []

    def flush() -> None:
        nonlocal cur_start, cur_parts
        if cur_parts:
            text = " ".join(cur_parts).strip()
            if text:
                if with_timestamps and cur_start is not None:
                    lines.append(f"[{format_ts(cur_start)}] {text}")
                else:
                    lines.append(text)
        cur_start = None
        cur_parts = []

    for item in body or []:
        txt = str(item.get("content") or "").strip()
        if not txt:
            continue
        t_from = float(item.get("from") or 0.0)
        t_to = float(item.get("to") or t_from)
        if not with_timestamps:
            lines.append(txt)
            continue
        if cur_start is None:
            cur_start = t_from
            cur_end = t_to
            cur_parts = [txt]
        elif (t_from - cur_end) <= merge_gap_sec and (t_to - cur_start) <= max_segment_sec and sum(len(x) for x in cur_parts) < 120:
            cur_parts.append(txt)
            cur_end = max(cur_end, t_to)
        else:
            flush()
            cur_start = t_from
            cur_end = t_to
            cur_parts = [txt]
    flush()
    return lines


def analyze_danmaku_peaks(
    items: list[tuple[float, str]],
    duration: float = 0.0,
    bucket_sec: int = 0,
    top_k: int = 5,
) -> dict[str, Any]:
    """Find highest-density danmaku intervals and representative messages."""
    if not items:
        return {"bucket_sec": bucket_sec or 15, "total": 0, "peaks": []}
    max_t = max(t for t, _ in items)
    span = max(duration, max_t, 1.0)
    if bucket_sec <= 0:
        if span <= 300:
            bucket_sec = 10
        elif span <= 1200:
            bucket_sec = 20
        elif span <= 3600:
            bucket_sec = 30
        else:
            bucket_sec = 60

    buckets: dict[int, list[str]] = {}
    for t, text in items:
        clean = " ".join(str(text or "").split())
        if not clean:
            continue
        b = max(0, int(t // bucket_sec))
        buckets.setdefault(b, []).append(clean)

    ranked = sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0]))[: max(1, top_k)]
    peaks = []
    for b, msgs in ranked:
        start_s = b * bucket_sec
        end_s = start_s + bucket_sec
        freq: dict[str, int] = {}
        for m in msgs:
            key = m[:40]
            freq[key] = freq.get(key, 0) + 1
        top_samples = [m for m, _ in sorted(freq.items(), key=lambda kv: (-kv[1], len(kv[0])))[:6]]
        peaks.append({
            "start_sec": start_s,
            "end_sec": end_s,
            "range": f"{format_ts(start_s)}-{format_ts(end_s)}",
            "count": len(msgs),
            "samples": top_samples,
        })
    return {"bucket_sec": bucket_sec, "total": sum(len(v) for v in buckets.values()), "peaks": peaks}


def media_cache_dir(home: Path, bvid: str) -> Path:
    safe = re.sub(r"[^0-9A-Za-z_-]", "_", bvid or "misc")[:32]
    d = home / "cache" / safe
    d.mkdir(parents=True, exist_ok=True)
    prune_cache(home / "cache")
    return d


def prune_cache(cache_root: Path, max_bytes: int = CACHE_MAX_BYTES) -> None:
    if not cache_root.exists():
        return
    try:
        entries = []
        total = 0
        for p in cache_root.iterdir():
            if not p.is_dir():
                continue
            size = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            mtime = p.stat().st_mtime
            total += size
            entries.append((mtime, size, p))
        if total <= max_bytes:
            return
        entries.sort(key=lambda x: x[0])
        for _, size, p in entries:
            if total <= max_bytes * 0.7:
                break
            shutil.rmtree(p, ignore_errors=True)
            total -= size
    except Exception:
        pass


def ffmpeg_exe() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def pick_cdn_url(urls: list[str]) -> str:
    """Prefer domestic bilivideo CDNs over overseas akamaized/mirrorakam nodes."""
    cleaned = [u.strip() for u in (urls or []) if isinstance(u, str) and u.strip()]
    if not cleaned:
        return ""
    for u in cleaned:
        low = u.lower()
        if "akamaized.net" not in low and "mirrorakam" not in low:
            return u
    return cleaned[0]


def ffmpeg_headers_arg(cookie_header: str = "") -> str:
    hdr = f"Referer: {BILI_REFERER}\r\nUser-Agent: {WEB_UA}\r\n"
    if cookie_header:
        hdr += f"Cookie: {cookie_header}\r\n"
    return hdr


def _win_no_window() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def run_ffmpeg_hd_frame(
    stream_url: str,
    at_sec: float,
    out_path: Path,
    width: int = 1280,
    cookie_header: str = "",
    timeout_sec: int = 30,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp.png")
    hdr = ffmpeg_headers_arg(cookie_header)
    cmd = [
        ffmpeg_exe(),
        "-y",
        "-nostdin",
        "-loglevel",
        "error",
        "-probesize",
        "500000",
        "-analyzeduration",
        "1000000",
        "-rw_timeout",
        "10000000",
        "-headers",
        hdr,
        "-ss",
        f"{max(0.0, float(at_sec)):.2f}",
        "-i",
        stream_url,
        "-frames:v",
        "1",
        "-vf",
        f"scale='min({max(320, int(width))},iw)':-2",
        str(tmp),
    ]
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_sec, **_win_no_window())
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise RuntimeError((proc.stderr or f"ffmpeg exit {proc.returncode}").strip()[:300])
    os.replace(tmp, out_path)


def run_ffmpeg_clip(
    video_url: str,
    audio_url: str | None,
    start_sec: float,
    duration: float,
    out_path: Path,
    width: int = 854,
    cookie_header: str = "",
    with_audio: bool = True,
    timeout_sec: int = 35,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp.mp4")
    hdr = ffmpeg_headers_arg(cookie_header)
    start_s = f"{max(0.0, float(start_sec)):.2f}"
    dur_s = f"{max(1.0, min(45.0, float(duration))):.2f}"

    cmd = [
        ffmpeg_exe(),
        "-y",
        "-nostdin",
        "-loglevel",
        "error",
        "-probesize",
        "500000",
        "-analyzeduration",
        "1000000",
        "-rw_timeout",
        "10000000",
        "-headers",
        hdr,
        "-ss",
        start_s,
        "-i",
        video_url,
    ]
    if audio_url and with_audio:
        cmd += [
            "-probesize",
            "500000",
            "-analyzeduration",
            "1000000",
            "-rw_timeout",
            "10000000",
            "-headers",
            hdr,
            "-ss",
            start_s,
            "-i",
            audio_url,
            "-map",
            "0:v:0",
            "-map",
            "1:a:0?",
        ]
    elif with_audio:
        cmd += ["-map", "0:v:0", "-map", "0:a?"]
    else:
        cmd += ["-map", "0:v:0", "-an"]
    cmd += [
        "-t",
        dur_s,
        "-vf",
        f"scale='min({max(320, int(width))},iw)':-2",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "28",
        "-pix_fmt",
        "yuv420p",
    ]
    if with_audio:
        cmd += ["-c:a", "aac", "-b:a", "96k"]
    cmd += ["-movflags", "+faststart", "-shortest", str(tmp)]

    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_sec, **_win_no_window())
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise RuntimeError((proc.stderr or f"ffmpeg exit {proc.returncode}").strip()[:300])
    os.replace(tmp, out_path)


def run_ffmpeg_audio(
    audio_url: str,
    start_sec: float,
    duration: float,
    out_path: Path,
    cookie_header: str = "",
    timeout_sec: int = 35,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp.mp3")
    hdr = ffmpeg_headers_arg(cookie_header)
    cmd = [
        ffmpeg_exe(),
        "-y",
        "-nostdin",
        "-loglevel",
        "error",
        "-probesize",
        "500000",
        "-analyzeduration",
        "1000000",
        "-rw_timeout",
        "10000000",
        "-headers",
        hdr,
        "-ss",
        f"{max(0.0, float(start_sec)):.2f}",
        "-i",
        audio_url,
        "-t",
        f"{max(1.0, min(600.0, float(duration))):.2f}",
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "48k",
        str(tmp),
    ]
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_sec, **_win_no_window())
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise RuntimeError((proc.stderr or f"ffmpeg exit {proc.returncode}").strip()[:300])
    os.replace(tmp, out_path)


# ==============================================================================
# High-Level Analysis Helpers (Keyframes, Digest Markdown, UP Profiler)
# ==============================================================================

_SPACE_UID_RE = re.compile(r"space\.bilibili\.com/(\d{1,15})", re.IGNORECASE)
_STOP_WORDS = {
    "的", "了", "是", "在", "我", "你", "他", "她", "它", "们", "这", "那", "和", "与", "或",
    "一个", "怎么", "什么", "为什么", "如何", "可以", "真的", "竟然", "居然", "居然是",
    "合集", "视频", "教程", "分享", "推荐", "必看", "全集", "最新", "完整", "超全",
    "the", "and", "for", "with", "from", "this", "that", "how", "why", "what", "your",
}


def extract_uid(target: str) -> int:
    """Extract numeric Bilibili UID from a plain integer or space.bilibili.com URL."""
    raw = str(target or "").strip()
    if not raw:
        return 0
    if re.fullmatch(r"\d{1,15}", raw):
        return int(raw)
    m = _SPACE_UID_RE.search(raw)
    return int(m.group(1)) if m else 0


def bili_timestamp_url(bvid: str, sec: float = 0.0, page: int = 1) -> str:
    base = f"https://www.bilibili.com/video/{bvid}"
    qs: list[str] = []
    if page and int(page) > 1:
        qs.append(f"p={int(page)}")
    if sec and float(sec) > 0:
        qs.append(f"t={int(round(float(sec)))}")
    return f"{base}?{'&'.join(qs)}" if qs else base


def _tile_signature(jpeg_bytes: bytes) -> tuple[list[int], int]:
    """Compute a compact 32x18 luma vector and 64-bit dHash using pure Pillow."""
    from PIL import Image

    im = Image.open(io.BytesIO(jpeg_bytes)).convert("L")
    small = im.resize((32, 18), Image.Resampling.BILINEAR)
    luma = list(small.tobytes())

    dh_im = im.resize((9, 8), Image.Resampling.BILINEAR)
    px = list(dh_im.tobytes())
    bits = 0
    bit_idx = 0
    for row in range(8):
        off = row * 9
        for col in range(8):
            if px[off + col] > px[off + col + 1]:
                bits |= 1 << bit_idx
            bit_idx += 1
    return luma, bits


def _frame_delta(sig_a: tuple[list[int], int], sig_b: tuple[list[int], int]) -> float:
    luma_a, hash_a = sig_a
    luma_b, hash_b = sig_b
    mad = sum(abs(a - b) for a, b in zip(luma_a, luma_b)) / max(1, len(luma_a))
    hamming = (hash_a ^ hash_b).bit_count()
    # Combine pixel luminance delta (0..255) with structural dHash delta (0..64 -> 0..32)
    return mad + hamming * 0.5


def select_visual_keyframes(
    tiles: list[tuple[float, bytes]],
    *,
    max_frames: int = 12,
    threshold: float = 14.0,
    min_gap_sec: float = 3.0,
) -> list[dict[str, Any]]:
    """Select visually distinct frames (PPT slides / code screens / scene cuts) from storyboard tiles."""
    if not tiles:
        return []
    limit = max(1, min(16, int(max_frames or 12)))
    sigs: list[tuple[float, bytes, tuple[list[int], int]]] = []
    for ts, raw in tiles:
        try:
            sigs.append((float(ts), raw, _tile_signature(raw)))
        except Exception:
            continue
    if not sigs:
        return []

    kept: list[dict[str, Any]] = [
        {
            "time_sec": sigs[0][0],
            "ts": format_ts(sigs[0][0]),
            "change_score": 100.0,
            "jpeg": sigs[0][1],
        }
    ]
    last_sig = sigs[0][2]
    last_ts = sigs[0][0]

    for ts, raw, sig in sigs[1:]:
        score = _frame_delta(last_sig, sig)
        if (ts - last_ts) >= min_gap_sec and score >= threshold:
            kept.append({
                "time_sec": ts,
                "ts": format_ts(ts),
                "change_score": round(score, 1),
                "jpeg": raw,
            })
            last_sig = sig
            last_ts = ts

    if len(kept) > limit:
        first = kept[0]
        rest = sorted(kept[1:], key=lambda x: x["change_score"], reverse=True)[: limit - 1]
        rest.sort(key=lambda x: x["time_sec"])
        kept = [first] + rest

    for idx, item in enumerate(kept, start=1):
        item["index"] = idx
    return kept


def render_digest_markdown(digest: dict[str, Any]) -> str:
    """Render a bili_digest payload into an Obsidian/Notion-ready Markdown note with clickable timestamps."""
    bvid = str(digest.get("bvid") or "")
    page = int(digest.get("page") or 1)
    title = str(digest.get("title") or bvid).strip()
    author = str(digest.get("author") or "").strip()
    duration = float(digest.get("duration") or 0)
    url = bili_timestamp_url(bvid, 0, page)
    stat = digest.get("stat") or {}

    lines = [
        "---",
        f"bvid: {bvid}",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"author: {json.dumps(author, ensure_ascii=False)}",
        f"url: {url}",
        f"duration: {format_ts(duration)}",
        "---",
        "",
        f"# {title}",
        "",
        f"- **UP 主**：{author or '未知'} | **时长**：`{format_ts(duration)}` | **链接**：[{bvid}]({url})",
        f"- **数据**：播放 `{stat.get('view', 0)}` · 点赞 `{stat.get('like', 0)}` · 投币 `{stat.get('coin', 0)}` · 收藏 `{stat.get('favorite', 0)}` · 弹幕 `{stat.get('danmaku', 0)}`",
        "",
    ]

    ai = digest.get("ai_conclusion") or {}
    if isinstance(ai, dict) and (ai.get("summary") or ai.get("outline")):
        lines.append("## B站 AI 摘要与章节")
        if ai.get("summary"):
            lines.append(f"> {ai['summary']}")
            lines.append("")
        for sec_item in ai.get("outline") or []:
            sec_title = str(sec_item.get("title") or "").strip()
            ts = float(sec_item.get("timestamp") or 0)
            if sec_title:
                lines.append(f"- **[{format_ts(ts)}]({bili_timestamp_url(bvid, ts, page)})** {sec_title}")
            for sub in sec_item.get("points") or []:
                pt = str(sub.get("content") or "").strip()
                pts = float(sub.get("timestamp") or ts)
                if pt:
                    lines.append(f"  - [{format_ts(pts)}]({bili_timestamp_url(bvid, pts, page)}) {pt}")
        lines.append("")

    vps = digest.get("view_points") or []
    if vps:
        lines.append("## 章节看点")
        for vp in vps:
            fr = float(vp.get("from") or 0)
            content = str(vp.get("content") or "").strip()
            if content:
                lines.append(f"- [{format_ts(fr)}]({bili_timestamp_url(bvid, fr, page)}) {content}")
        lines.append("")

    peaks = (digest.get("danmaku") or {}).get("peaks") or []
    if peaks:
        lines.append("## 高能弹幕时间窗")
        for pk in peaks:
            st = float(pk.get("start_sec") or 0)
            rng = pk.get("range") or format_ts(st)
            cnt = pk.get("count", 0)
            samples = " / ".join(pk.get("samples") or [])
            lines.append(f"- **[{rng}]({bili_timestamp_url(bvid, st, page)})**（{cnt} 条）：{samples}")
        lines.append("")

    comments = (digest.get("comments") or {}).get("top") or []
    if comments:
        lines.append("## 高赞热评与勘误")
        for c in comments[:8]:
            user_name = str(c.get("user") or "").strip()
            likes = c.get("likes", 0)
            msg = " ".join(str(c.get("text") or "").split())[:220]
            if msg:
                lines.append(f"- **{user_name}**（👍 {likes}）：{msg}")
        lines.append("")

    sub_text = str((digest.get("subtitle") or {}).get("text") or "").strip()
    if sub_text:
        lines.append("## 字幕节选")
        lines.append("")
        lines.append("```text")
        lines.append(sub_text)
        lines.append("```")
        lines.append("")

    return "\n".join(lines)


def _parse_duration_str(raw: Any) -> int:
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    s = str(raw or "").strip()
    if not s:
        return 0
    parts = s.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return nums[0] if nums else 0


def analyze_up_videos(videos: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute channel averages, upload cadence, top hits, and recurring title keywords."""
    if not videos:
        return {
            "sample_count": 0,
            "avg_play": 0,
            "median_play": 0,
            "avg_duration_sec": 0,
            "avg_cadence_days": None,
            "top_videos": [],
            "top_keywords": [],
        }

    plays = sorted(int(v.get("play") or 0) for v in videos)
    n = len(plays)
    median_play = plays[n // 2] if n % 2 == 1 else (plays[n // 2 - 1] + plays[n // 2]) // 2
    durs = [_parse_duration_str(v.get("length") or v.get("duration") or 0) for v in videos]
    created_ts = sorted((int(v.get("created") or 0) for v in videos if int(v.get("created") or 0) > 0), reverse=True)

    gaps_days: list[float] = []
    for i in range(len(created_ts) - 1):
        diff = (created_ts[i] - created_ts[i + 1]) / 86400.0
        if diff >= 0:
            gaps_days.append(diff)
    avg_cadence = round(sum(gaps_days) / len(gaps_days), 1) if gaps_days else None

    kw_freq: dict[str, int] = {}
    token_re = re.compile(r"[A-Za-z][A-Za-z0-9+#._-]{1,18}|[\u4e00-\u9fff]{2,6}")
    for v in videos:
        title = str(v.get("title") or "")
        seen_in_title: set[str] = set()
        for m in token_re.finditer(title):
            tok = m.group(0).strip()
            low = tok.lower()
            if low in _STOP_WORDS or len(tok) < 2:
                continue
            if low not in seen_in_title:
                seen_in_title.add(low)
                kw_freq[tok] = kw_freq.get(tok, 0) + 1

    top_keywords = [
        {"keyword": k, "count": c}
        for k, c in sorted(kw_freq.items(), key=lambda kv: (-kv[1], len(kv[0])))[:12]
        if c >= 2
    ]

    ranked = sorted(videos, key=lambda v: int(v.get("play") or 0), reverse=True)[:5]
    top_videos = [
        {
            "bvid": v.get("bvid", ""),
            "title": str(v.get("title") or "")[:80],
            "play": int(v.get("play") or 0),
            "comment": int(v.get("comment") or 0),
            "length": str(v.get("length") or format_ts(_parse_duration_str(v.get("duration") or 0))),
            "url": bili_timestamp_url(str(v.get("bvid") or "")),
        }
        for v in ranked
    ]

    return {
        "sample_count": n,
        "avg_play": round(sum(plays) / n),
        "median_play": median_play,
        "max_play": plays[-1],
        "min_play": plays[0],
        "avg_duration_sec": round(sum(durs) / max(1, len(durs))),
        "avg_duration": format_ts(sum(durs) / max(1, len(durs))),
        "avg_cadence_days": avg_cadence,
        "top_videos": top_videos,
        "top_keywords": top_keywords,
    }


# ==============================================================================
# Maimai-Style Multi-Axis UP Radar (N>=3 dims, >100 breakout, Rainbow >=90)
# ==============================================================================

_TRAIT_KEYWORDS: dict[str, list[str]] = {
    "东方": ["东方", "東方", "车万", "芙兰", "蕾米", "灵梦", "魔理沙", "幻想乡", "咲夜", "红魔馆", "古明地", "恋恋", "博丽", "雾雨", "妖梦", "幽幽子", "紫妈", "八云", "早苗", "妹红", "辉夜", "琪露诺", "touhou"],
    "车万": ["东方", "東方", "车万", "芙兰", "蕾米", "灵梦", "魔理沙", "幻想乡", "咲夜", "红魔馆", "古明地", "恋恋", "touhou"],
    "ai": ["ai", "大模型", "llm", "agent", "gemini", "gpt", "claude", "deepseek", "mcp", "comfyui", "prompt", "大肥鱼", "反重力", "antigravity", "智能体", "算力", "模型", "生图", "开源"],
    "音游": ["maimai", "舞萌", "arcaea", "phigros", "pjsk", "音游", "谱面", "定数", "理论值", "ap", "fc", "vivid", "stasis", "chunithm", "中二节奏", "邦邦", "osu"],
    "硬核": ["源码", "原理", "拆解", "架构", "实测", "开源", "教程", "手搓", "pcb", "算法", "底层", "评测", "深度", "硬件", "编程", "代码"],
    "整活": ["搞笑", "整活", "抽象", "沙雕", "鬼畜", "离谱", "逆天", "爆笑", "反转", "玩梗", "哈哈", "疯了", "地狱"],
    "二次元": ["二次元", "画风", "动画", "手书", "漫展", "cos", "原神", "崩坏", "琪亚娜", "星铁", "鸣潮", "蔚蓝档案", "初音", "番剧", "同人", "oc"],
    "游戏": ["游戏", "实况", "攻略", "速通", "王者", "cs2", "lol", "gta", "mc", "我的世界", "steam", "独立游戏", "弹幕", "stg"],
    "萌宠": ["猫", "喵", "小猫", "猫咪", "狗", "修勾", "萌宠", "干饭", "橘猫", "布偶", "大肥鱼"],
}


def radar_tier_info(overall: float) -> dict[str, Any]:
    """Score-driven radar color tier designed NEVER to clash with violet/mint dock theme."""
    sc = float(overall or 0.0)
    if sc >= 105.0:
        return {
            "tier": "rainbow",
            "grade": "EX",
            "label": "虹彩破限",
            "fill": "rainbow",
            "stroke": "rainbow",
            "badgeColor": "#FDE68A",
        }
    if sc >= 90.0:
        return {
            "tier": "rainbow",
            "grade": "SSS+",
            "label": "虹彩棱镜",
            "fill": "rainbow",
            "stroke": "rainbow",
            "badgeColor": "#FDE68A",
        }
    if sc >= 82.0:
        return {
            "tier": "gold",
            "grade": "SS",
            "label": "鎏金",
            "fill": "#EAB308",
            "stroke": "#FEF08A",
            "badgeColor": "#FACC15",
        }
    if sc >= 70.0:
        return {
            "tier": "crimson",
            "grade": "S",
            "label": "绯红",
            "fill": "#D9534F",
            "stroke": "#FF6B5B",
            "badgeColor": "#FB7185",
        }
    if sc >= 50.0:
        return {
            "tier": "amber",
            "grade": "A",
            "label": "琥珀",
            "fill": "#F59E0B",
            "stroke": "#FCD34D",
            "badgeColor": "#FBBF24",
        }
    return {
        "tier": "silver",
        "grade": "B",
        "label": "银灰",
        "fill": "#94A3B8",
        "stroke": "#CBD5E1",
        "badgeColor": "#CBD5E1",
    }


def _match_trait_keywords(axis_name: str, explicit_kws: list[str] | None = None) -> list[str]:
    if explicit_kws:
        return [k.strip().lower() for k in explicit_kws if k.strip()]
    low = axis_name.strip().lower()
    for key, kws in _TRAIT_KEYWORDS.items():
        if key in low:
            return kws
    # Fallback: strip trailing "属性/浓度/指数/力/度" and match the stem itself
    stem = re.sub(r"(?:属性|浓度|指数|程度|倾向|力|度)$", "", low).strip()
    return [stem] if stem else [low]


def _score_custom_trait(axis_name: str, sign: str, videos: list[dict[str, Any]], explicit_kws: list[str] | None = None) -> int:
    kws = _match_trait_keywords(axis_name, explicit_kws)
    if not kws:
        return 50
    bio_low = str(sign or "").lower()
    bio_hits = sum(1 for k in kws if k in bio_low)
    total_v = max(1, len(videos))
    vid_hits = 0
    for v in videos:
        blob = f"{v.get('title', '')} {v.get('description', '')}".lower()
        if any(k in blob for k in kws):
            vid_hits += 1
    ratio = vid_hits / total_v
    score = 18.0 + ratio * 118.0 + min(24.0, bio_hits * 12.0)
    return int(round(max(12.0, min(155.0, score))))


def parse_custom_axes(raw: Any) -> list[dict[str, Any]]:
    """Parse flexible custom axes: '东方属性, AI属性, 画风=135, 鬼畜:鬼畜|调音' or list of dicts."""
    out: list[dict[str, Any]] = []
    if not raw:
        return out
    if isinstance(raw, str):
        parts = [p.strip() for p in re.split(r"[,，;\n]+", raw) if p.strip()]
        for part in parts:
            if "=" in part:
                name, val = part.split("=", 1)
                try:
                    sc = float(val.strip())
                    out.append({"name": name.strip()[:12], "score": int(round(max(0.0, min(300.0, sc))))})
                except ValueError:
                    out.append({"name": name.strip()[:12]})
            elif ":" in part or "：" in part:
                sep = ":" if ":" in part else "："
                name, kw_str = part.split(sep, 1)
                kws = [k.strip() for k in re.split(r"[|/、\s]+", kw_str) if k.strip()]
                out.append({"name": name.strip()[:12], "keywords": kws})
            else:
                out.append({"name": part[:12]})
        return out[:8]
    if isinstance(raw, list):
        for item in raw[:8]:
            if isinstance(item, str) and item.strip():
                out.extend(parse_custom_axes(item))
            elif isinstance(item, dict) and str(item.get("name") or "").strip():
                entry: dict[str, Any] = {"name": str(item["name"]).strip()[:12]}
                if item.get("score") is not None:
                    try:
                        entry["score"] = int(round(max(0.0, min(300.0, float(item["score"])))))
                    except (TypeError, ValueError):
                        pass
                if isinstance(item.get("keywords"), list):
                    entry["keywords"] = [str(k).strip() for k in item["keywords"] if str(k).strip()]
                out.append(entry)
    return out[:8]


def _soft_extend(val: float, floor: float = 15.0, knee: float = 135.0, slope: float = 0.55) -> float:
    """Open-ended fitted scale: linear below knee, gentle continuation above (no flat wall)."""
    v = max(floor, float(val))
    return v if v <= knee else (knee + (v - knee) * slope)


def compute_up_radar(
    user_info: dict[str, Any],
    metrics: dict[str, Any],
    videos: list[dict[str, Any]],
    custom_axes: Any = None,
) -> dict[str, Any]:
    """Compute a maimai-style N-axis UP radar (open-ended fitted score, no hard 100 cap)."""
    fans = max(0, int(user_info.get("follower") or user_info.get("fans") or 0))
    avg_play = max(0, int(metrics.get("avg_play") or 0))
    med_play = max(0, int(metrics.get("median_play") or 0))
    max_play = max(0, int(metrics.get("max_play") or 0))
    min_play = max(0, int(metrics.get("min_play") or 0))
    cadence = metrics.get("avg_cadence_days")
    sample_n = max(1, int(metrics.get("sample_count") or len(videos) or 1))

    # 1) 勤奋度 (upload frequency; open-ended above knee for daily multi-post creators)
    if cadence is None:
        diligence = 55.0
    else:
        c = max(0.1, float(cadence))
        diligence = 152.0 - 28.0 * math.log2(c + 0.5)
    diligence = _soft_extend(diligence, floor=20.0, knee=135.0, slope=0.55)

    # 2) 基本盘 (fans + median play log scale; mega-UPs separate cleanly past 140)
    fan_part = math.log10(fans + 10.0) * 18.0
    play_part = math.log10(med_play + 10.0) * 16.0
    foundation = _soft_extend((fan_part + play_part) * 0.85, floor=25.0, knee=135.0, slope=0.55)

    # 3) 爆发力 (hit ceiling + spike ratio vs median)
    spike_ratio = max_play / max(med_play, 1) if max_play > 0 else 1.0
    burst = math.log10(max_play + 10.0) * 19.0 + min(48.0, math.log2(max(1.0, spike_ratio)) * 8.0)
    burst = _soft_extend(burst, floor=25.0, knee=135.0, slope=0.55)

    # 4) 互动率 (comment + danmaku engagement ratio across sampled videos)
    ratios: list[float] = []
    for v in videos:
        pl = max(1, int(v.get("play") or 0))
        cm = max(0, int(v.get("comment") or 0))
        dm = max(0, int(v.get("video_review") or v.get("danmaku") or 0))
        ratios.append((cm * 3.0 + dm) / pl)
    avg_eng = (sum(ratios) / len(ratios)) if ratios else 0.005
    # 0.03 (~1% comment rate) -> ~100, 0.08+ -> 140+
    engagement = _soft_extend(38.0 + math.log10(avg_eng * 1000.0 + 1.0) * 44.0, floor=25.0, knee=135.0, slope=0.55)

    # 5) 稳定性 (consistency of median vs average + floor ratio)
    med_ratio = min(1.0, med_play / max(avg_play, 1)) if avg_play > 0 else 0.5
    floor_ratio = min(1.0, min_play / max(med_play, 1)) if med_play > 0 else 0.3
    stability = _soft_extend(42.0 + med_ratio * 62.0 + floor_ratio * 34.0, floor=25.0, knee=135.0, slope=0.55)

    # 6) 垂直度 (keyword & topic coherence)
    top_kws = metrics.get("top_keywords") or []
    top_hits = sum(int(k.get("count") or 0) for k in top_kws[:3])
    focus = _soft_extend(50.0 + min(110.0, (top_hits / max(1.0, sample_n)) * 88.0), floor=35.0, knee=135.0, slope=0.55)

    axes: list[dict[str, Any]] = [
        {"name": "勤奋度", "score": int(round(diligence)), "custom": False},
        {"name": "爆发力", "score": int(round(burst)), "custom": False},
        {"name": "互动率", "score": int(round(engagement)), "custom": False},
        {"name": "基本盘", "score": int(round(foundation)), "custom": False},
        {"name": "稳定性", "score": int(round(stability)), "custom": False},
        {"name": "垂直度", "score": int(round(focus)), "custom": False},
    ]

    sign = str(user_info.get("sign") or "")
    for spec in parse_custom_axes(custom_axes):
        name = spec["name"]
        if "score" in spec:
            sc = int(spec["score"])
        else:
            sc = _score_custom_trait(name, sign, videos, spec.get("keywords"))
        axes.append({"name": name, "score": sc, "custom": True})

    # Open-ended fitted score (no hard 100 ceiling: true standouts naturally break past 100+)
    vals = [float(a["score"]) for a in axes]
    mean_v = sum(vals) / max(1, len(vals))
    peak_bonus = max(0.0, (max(vals) - 105.0) * 0.16)
    overall = round(max(10.0, mean_v * 0.78 + peak_bonus), 2)
    tier = radar_tier_info(overall)

    return {
        "overall": overall,
        "ratingLabel": "拟合定数",
        "tier": tier["tier"],
        "grade": tier["grade"],
        "tierLabel": tier["label"],
        "fill": tier["fill"],
        "stroke": tier["stroke"],
        "badgeColor": tier["badgeColor"],
        "axes": axes,
    }


def _hex_to_rgb(hex_col: str) -> tuple[int, int, int]:
    h = hex_col.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _make_rainbow_image(width: int, height: int, alpha: int = 178):
    """Generate a smooth diagonal full-spectrum rainbow prism RGBA image (pure Pillow)."""
    from PIL import Image

    im = Image.new("RGBA", (width, height))
    px = im.load()
    span = max(1.0, float(width + height))
    for y in range(height):
        for x in range(width):
            hue = ((x * 0.72 + y * 0.65) / span) % 1.0
            r, g, b = colorsys.hsv_to_rgb(hue, 0.82, 0.98)
            px[x, y] = (int(r * 255), int(g * 255), int(b * 255), alpha)
    return im


def render_radar_png(
    radar: dict[str, Any],
    *,
    title: str = "",
    subtitle: str = "",
    size: int = 560,
) -> bytes:
    """Render a crisp 2x-supersampled maimai-style N-axis radar chart PNG (supports >100 breakout & Rainbow tier)."""
    from PIL import Image, ImageDraw

    axes = list(radar.get("axes") or [])
    if len(axes) < 3:
        raise ValueError("radar requires at least 3 axes")

    ss = 2  # 2x supersampling for silky anti-aliased edges
    base_size = max(260, int(size))
    k = base_size / 560.0  # proportional typography scale so 280px..560px NEVER overlap!
    W = base_size * ss
    H = W
    cx = W / 2.0
    cy = H * 0.565
    max_r = W * 0.252  # corresponds to score=100 ring; >100 bursts cleanly beyond ring without hitting header

    canvas = Image.new("RGBA", (W, H), (16, 18, 31, 255))
    draw = ImageDraw.Draw(canvas, "RGBA")

    n = len(axes)
    angles = [-math.pi / 2.0 + (2.0 * math.pi * i / n) for i in range(n)]

    # 1) Concentric regular N-gon spider web (20, 40, 60, 80, 100)
    for ring in (0.2, 0.4, 0.6, 0.8, 1.0):
        rr = max_r * ring
        pts = [(cx + rr * math.cos(a), cy + rr * math.sin(a)) for a in angles]
        pts.append(pts[0])
        col = (255, 255, 255, 78 if ring == 1.0 else 44)
        draw.line(pts, fill=col, width=max(2, int((2.0 if ring == 1.0 else 1.2) * k * ss)))

    # Radial spokes
    for a in angles:
        draw.line([(cx, cy), (cx + max_r * math.cos(a), cy + max_r * math.sin(a))], fill=(255, 255, 255, 58), width=max(1, int(1.3 * k * ss)))

    # 2) Compute data polygon (score=100 -> 1.0 * max_r; >100 smoothly bursts outside up to ~1.44 * max_r)
    poly_pts: list[tuple[float, float]] = []
    for a, ax in zip(angles, axes):
        sc = max(5.0, float(ax.get("score") or 0.0))
        ratio = (sc / 100.0) if sc <= 100.0 else (1.0 + 0.44 * math.tanh((sc - 100.0) / 68.0))
        rr = max_r * ratio
        poly_pts.append((cx + rr * math.cos(a), cy + rr * math.sin(a)))

    # 3) Fill & stroke polygon (rainbow prism when tier == "rainbow", else non-clashing tier color)
    tier = str(radar.get("tier") or "crimson")
    if tier == "rainbow":
        mask = Image.new("L", (W, H), 0)
        ImageDraw.Draw(mask).polygon(poly_pts, fill=255)
        rb_small = _make_rainbow_image(max(40, W // 4), max(40, H // 4), alpha=176)
        rb_full = rb_small.resize((W, H), Image.Resampling.BILINEAR)
        layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        layer.paste(rb_full, (0, 0), mask)
        canvas = Image.alpha_composite(canvas, layer)
        draw = ImageDraw.Draw(canvas, "RGBA")
        stroke_w = max(3, int(3.2 * k * ss))
        for i in range(n):
            p1 = poly_pts[i]
            p2 = poly_pts[(i + 1) % n]
            segs = 10
            for s_idx in range(segs):
                t0, t1 = s_idx / segs, (s_idx + 1) / segs
                x0 = p1[0] + (p2[0] - p1[0]) * t0
                y0 = p1[1] + (p2[1] - p1[1]) * t0
                x1 = p1[0] + (p2[0] - p1[0]) * t1
                y1 = p1[1] + (p2[1] - p1[1]) * t1
                hue = ((i + t0) / n) % 1.0
                r, g, b = colorsys.hsv_to_rgb(hue, 0.86, 1.0)
                draw.line([(x0, y0), (x1, y1)], fill=(int(r * 255), int(g * 255), int(b * 255), 255), width=stroke_w)
    else:
        fill_rgb = _hex_to_rgb(str(radar.get("fill") or "#D9534F"))
        stroke_rgb = _hex_to_rgb(str(radar.get("stroke") or "#FF6B5B"))
        overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay, "RGBA")
        odraw.polygon(poly_pts, fill=(*fill_rgb, 170))
        closed = poly_pts + [poly_pts[0]]
        odraw.line(closed, fill=(*stroke_rgb, 245), width=max(3, int(3.0 * k * ss)), joint="curve")
        canvas = Image.alpha_composite(canvas, overlay)
        draw = ImageDraw.Draw(canvas, "RGBA")

    # Re-draw faint spider web over fill (authentic maimai translucent spider web look)
    for ring in (0.2, 0.4, 0.6, 0.8, 1.0):
        rr = max_r * ring
        pts = [(cx + rr * math.cos(a), cy + rr * math.sin(a)) for a in angles]
        pts.append(pts[0])
        draw.line(pts, fill=(255, 255, 255, 58 if ring == 1.0 else 36), width=max(1, int(1.2 * k * ss)))
    for a in angles:
        draw.line([(cx, cy), (cx + max_r * math.cos(a), cy + max_r * math.sin(a))], fill=(255, 255, 255, 48), width=max(1, int(1.1 * k * ss)))

    # 4) Top-left title & grade subtitle (proportionally scaled so zero overlap at any size!)
    f_head = _pick_font(max(12, int(round(21 * k))) * ss)
    f_sub = _pick_font(max(9, int(round(13 * k))) * ss)
    f_axis = _pick_font(max(10, int(round(16 * k))) * ss)
    f_val = _pick_font(max(9, int(round(14 * k))) * ss)
    f_center = _pick_font(max(24, int(round(42 * k))) * ss)
    f_clabel = _pick_font(max(10, int(round(14 * k))) * ss)

    head_text = str(title or "UP 主谱面雷达")[:24]
    draw.text((int(18 * k * ss), int(12 * k * ss)), head_text, fill=(245, 243, 255, 255), font=f_head, stroke_width=max(1, int(2 * k * ss)), stroke_fill=(10, 10, 16, 255))
    sub_text = subtitle or f"{radar.get('grade', '')} · {radar.get('tierLabel', '')}"
    badge_rgb = _hex_to_rgb(str(radar.get("badgeColor") or "#FDE68A"))
    draw.text((int(18 * k * ss), int(38 * k * ss)), sub_text[:34], fill=(*badge_rgb, 255), font=f_sub)

    # 5) Vertex labels (dimension name + numeric score directly underneath, dark outlined)
    label_r = max_r * 1.24
    for a, ax in zip(angles, axes):
        lx = cx + label_r * math.cos(a)
        ly = cy + label_r * math.sin(a)
        name = str(ax.get("name") or "")
        val_s = str(ax.get("score") or 0)
        is_custom = bool(ax.get("custom"))
        name_col = (254, 240, 138, 255) if is_custom else (255, 255, 255, 255)
        draw.text((lx, ly - 9 * k * ss), name, fill=name_col, font=f_axis, anchor="mm", stroke_width=max(2, int(3 * k * ss)), stroke_fill=(12, 12, 18, 255))
        draw.text((lx, ly + 10 * k * ss), val_s, fill=(235, 232, 248, 255), font=f_val, anchor="mm", stroke_width=max(1, int(2 * k * ss)), stroke_fill=(12, 12, 18, 255))

    # 6) Big bold center overall score + label (exact maimai centerpiece!)
    overall_s = f"{float(radar.get('overall') or 0.0):.2f}"
    center_col = (255, 250, 210, 255) if tier in ("gold", "rainbow") else (255, 255, 255, 255)
    draw.text((cx, cy - 7 * k * ss), overall_s, fill=center_col, font=f_center, anchor="mm", stroke_width=max(2, int(4 * k * ss)), stroke_fill=(10, 10, 16, 255))
    rating_lbl = f"{radar.get('ratingLabel', '综合定数')} · {radar.get('grade', '')}"
    draw.text((cx, cy + 23 * k * ss), rating_lbl, fill=(230, 226, 245, 245), font=f_clabel, anchor="mm", stroke_width=max(1, int(2 * k * ss)), stroke_fill=(10, 10, 16, 255))

    final_im = canvas.convert("RGB").resize((W // ss, H // ss), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    final_im.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
