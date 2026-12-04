#!/usr/bin/env python3
"""Cat Bili MCP Server — fast tiered Bilibili video inspection, discovery, actions, and QR login."""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import io
import json
import os
import random
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import aiohttp
from bilibili_api import (
    Credential,
    comment,
    favorite_list,
    hot,
    homepage,
    rank,
    search,
    session,
    user,
    video,
)
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ImageContent, TextContent

import auth
import dock_store
import style_guard
import vision

mcp = FastMCP("cat-bili")

API_BASE = "https://api.bilibili.com"
VC_API_BASE = "https://api.vc.bilibili.com"
APP_URI = "ui://cat-bili/panel.html"
PANEL_HTML_PATH = Path(__file__).resolve().parents[1] / "assets" / "panel.html"

_LOGIN_QR_KEY: str | None = None


def _home() -> Path:
    return auth.cat_bili_home()


def _jdump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _text_content(payload: dict[str, Any]) -> list[TextContent]:
    return [TextContent(type="text", text=_jdump(payload))]


async def _throttle() -> None:
    try:
        await asyncio.sleep(random.uniform(0.5, 1.3))
    except Exception:
        pass


def _optional_cred() -> tuple[Credential | None, dict[str, str] | None]:
    cred_obj, res = auth.to_bilibili_credential(_home())
    if cred_obj and res.ok and res.data:
        return cred_obj, res.data
    return None, None


def _require_cred() -> tuple[Credential | None, dict[str, str] | None, dict[str, Any] | None]:
    cred_obj, res = auth.to_bilibili_credential(_home())
    if not cred_obj or not res.ok or not res.data:
        return None, None, res.error_dict()
    return cred_obj, res.data, None


async def _api_get(
    url: str,
    params: dict[str, Any],
    cred_raw: dict[str, str] | None = None,
    referer: str = vision.BILI_REFERER,
) -> dict[str, Any]:
    headers = auth.headers_with_cred(cred_raw, referer) if cred_raw else {"User-Agent": vision.WEB_UA, "Referer": referer}
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.get(url, params=params, headers=headers) as resp:
            try:
                return await resp.json()
            except Exception:
                return {"code": resp.status, "message": f"non-json HTTP {resp.status}"}


async def _api_post_form(
    path: str,
    params: dict[str, Any],
    cred_raw: dict[str, str],
) -> dict[str, Any]:
    headers = auth.headers_with_cred(cred_raw, vision.BILI_REFERER)
    form = {**params, "csrf": cred_raw["bili_jct"]}
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(API_BASE + path, data=form, headers=headers) as resp:
            try:
                d = await resp.json()
            except Exception:
                return {"ok": False, "code": resp.status, "message": f"non-json HTTP {resp.status}"}
    return {"ok": d.get("code") == 0, "code": d.get("code"), "message": d.get("message", "")}


_B23_HOSTS = {"b23.tv", "www.b23.tv", "bili2233.cn", "www.bili2233.cn"}


def _is_allowed_short_hop(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in _B23_HOSTS or host == "bilibili.com" or host.endswith(".bilibili.com")


async def _expand_short_url(short_url: str, max_hops: int = 3) -> str:
    """Safely expand a Bilibili short link (b23.tv / bili2233.cn) to its canonical video URL."""
    current = vision.ensure_https(short_url)
    if not _is_allowed_short_hop(current):
        return ""
    headers = {"User-Agent": vision.WEB_UA, "Referer": vision.BILI_REFERER}
    timeout = aiohttp.ClientTimeout(total=12)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as s:
            for _ in range(max_hops):
                async with s.get(current, headers=headers, allow_redirects=False) as resp:
                    loc = resp.headers.get("Location") or resp.headers.get("location") or ""
                    if resp.status in (301, 302, 303, 307, 308) and loc:
                        nxt = urljoin(current, loc)
                        parsed = vision.parse_video_ref(nxt)
                        if parsed.bvid or parsed.aid:
                            return nxt
                        if not _is_allowed_short_hop(nxt):
                            return ""
                        current = nxt
                        continue
                    return str(resp.url)
    except Exception:
        return ""
    return current


async def _resolve_video(target: str, page: int = 0, cred: Credential | None = None) -> dict[str, Any]:
    ref = vision.parse_video_ref(target)
    if not ref.bvid and not ref.aid:
        short_url = vision.extract_b23_url(target)
        if short_url:
            expanded = await _expand_short_url(short_url)
            if expanded:
                ref = vision.parse_video_ref(expanded)
    if not ref.bvid and not ref.aid:
        return {"ok": False, "error": f"无法从参数识别 BV 号、av 号或有效 b23.tv 短链：{target!r}"}
    try:
        v = (
            video.Video(bvid=ref.bvid, credential=cred)
            if ref.bvid
            else video.Video(aid=ref.aid, credential=cred)
        )
        info = await v.get_info()
    except Exception as exc:
        return {"ok": False, "error": f"获取视频信息失败：{exc}"}

    pages = info.get("pages") or []
    req_page = int(page) if page and int(page) > 0 else (ref.page or 1)
    if pages:
        req_page = max(1, min(req_page, len(pages)))
        page_entry = pages[req_page - 1]
        cid = int(page_entry.get("cid") or info.get("cid") or 0)
        page_duration = float(page_entry.get("duration") or info.get("duration") or 0)
    else:
        req_page = 1
        cid = int(info.get("cid") or 0)
        page_duration = float(info.get("duration") or 0)

    if not cid:
        return {"ok": False, "error": "无法获取视频 cid"}

    return {
        "ok": True,
        "video": v,
        "ref": ref,
        "info": info,
        "bvid": str(info.get("bvid") or ref.bvid),
        "aid": int(info.get("aid") or ref.aid or 0),
        "pages": pages,
        "page": req_page,
        "cid": cid,
        "page_duration": page_duration,
    }


async def _fetch_bytes(url: str, headers: dict[str, str] | None = None) -> tuple[bytes, str]:
    timeout = aiohttp.ClientTimeout(total=25)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.get(vision.ensure_https(url), headers=headers or vision.image_headers()) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            raw = await resp.read()
            mime = (resp.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
            return raw, mime


async def _fetch_storyboard_entries(v: video.Video, cid: int, duration: float) -> tuple[dict[str, Any], list[tuple[float, int]], str | None]:
    snap: dict[str, Any] = {}
    entries: list[tuple[float, int]] = []
    last_err: str | None = None
    for attempt in range(2):
        try:
            snap = await v.get_video_snapshot(cid=cid, json_index=True, pvideo=False) or {}
            last_err = None
        except Exception as exc:
            snap, last_err = {}, str(exc)
        entries = vision.snapshot_entries(snap, duration)
        if not entries and snap.get("pvdata"):
            try:
                raw_pv, _ = await _fetch_bytes(str(snap["pvdata"]), vision.image_headers())
                entries = vision.parse_pvdata(raw_pv)
            except Exception:
                entries = []
        if entries and (snap.get("image") or []):
            break
        if attempt == 0:
            await asyncio.sleep(0.8)
    return snap, entries, last_err


def _urls_of_dash_item(item: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for k in ("baseUrl", "base_url"):
        u = item.get(k)
        if isinstance(u, str) and u:
            urls.append(u)
    for k in ("backupUrl", "backup_url"):
        bu = item.get(k)
        if isinstance(bu, list):
            urls.extend(u for u in bu if isinstance(u, str) and u)
    return urls


async def _detect_streams(
    v: video.Video,
    cid: int,
    prefer_max_quality: video.VideoQuality = video.VideoQuality._720P,
    prefer_html5: bool = False,
) -> tuple[str | None, str | None, str]:
    """Return (video_url, audio_url, source_kind), preferring domestic CDNs over Akamai."""
    if not prefer_html5:
        try:
            dl = await v.get_download_url(cid=cid, html5=False)
            dash = dl.get("dash") if isinstance(dl, dict) else None
            if isinstance(dash, dict):
                max_qn = int(prefer_max_quality.value)
                v_items = [x for x in (dash.get("video") or []) if isinstance(x, dict)]
                eligible_v = [x for x in v_items if int(x.get("id") or 0) <= max_qn] or v_items
                codec_rank = {7: 0, 12: 1, 13: 2}  # AVC(H264) fastest/most compatible > HEV > AV1
                eligible_v.sort(key=lambda x: (
                    0 if any("akamaized" not in u.lower() for u in _urls_of_dash_item(x)) else 1,
                    -int(x.get("id") or 0),
                    0 if "akamaized" not in str(x.get("baseUrl") or x.get("base_url") or "").lower() else 1,
                    codec_rank.get(int(x.get("codecid") or 99), 9),
                ))
                v_url = vision.pick_cdn_url(_urls_of_dash_item(eligible_v[0])) if eligible_v else ""

                a_items = [x for x in (dash.get("audio") or []) if isinstance(x, dict)]
                a_items.sort(key=lambda x: (
                    0 if any("akamaized" not in u.lower() for u in _urls_of_dash_item(x)) else 1,
                    0 if "akamaized" not in str(x.get("baseUrl") or x.get("base_url") or "").lower() else 1,
                    -int(x.get("id") or 0),
                ))
                a_url = vision.pick_cdn_url(_urls_of_dash_item(a_items[0])) if a_items else ""

                if v_url:
                    return v_url, (a_url or None), "dash"

            det = video.VideoDownloadURLDataDetecter(dl)
            streams = det.detect_best_streams(
                video_max_quality=prefer_max_quality,
                codecs=[video.VideoCodecs.AVC, video.VideoCodecs.HEV, video.VideoCodecs.AV1],
            )
            mux = vision.pick_cdn_url([s.url for s in streams if hasattr(s, "url") and s.url])
            if mux:
                return mux, None, "muxed"
        except Exception:
            pass

    dl_h5 = await v.get_download_url(cid=cid, html5=True)
    durls = dl_h5.get("durl") if isinstance(dl_h5, dict) else None
    if isinstance(durls, list) and durls:
        cands = [durls[0].get("url", "")] + list(durls[0].get("backup_url") or [])
        picked = vision.pick_cdn_url(cands)
        if picked:
            return picked, None, "html5"
    det_h5 = video.VideoDownloadURLDataDetecter(dl_h5)
    streams_h5 = det_h5.detect_best_streams()
    mux_h5 = vision.pick_cdn_url([s.url for s in streams_h5 if hasattr(s, "url") and s.url])
    if not mux_h5:
        raise RuntimeError("未能获取到可用视频流地址")
    return mux_h5, None, "html5"


# ==============================================================================
# Auth Tools
# ==============================================================================

@mcp.tool()
async def bili_login(force_refresh: bool = False) -> list[TextContent | ImageContent]:
    """生成 B站登录二维码图片（保存到本地并尝试内嵌返回）供用户手机扫码登录。"""
    global _LOGIN_QR_KEY
    home = _home()
    if not force_refresh:
        res = auth.read_cred_raw(home)
        if res.ok:
            return _text_content({"status": "already_logged_in", "message": "已有本地 B站登录凭证；如需换号重登请传 force_refresh=True"})
    try:
        info = await auth.generate_qrcode_web()
    except Exception as exc:
        return _text_content({"ok": False, "error": str(exc)})
    _LOGIN_QR_KEY = info["qrcode_key"]
    qr_path = home / "qrcode_login.png"
    png_file = auth.render_qr_png(info["url"], qr_path)
    ascii_qr = auth.render_qr_ascii(info["url"])
    payload = {
        "status": "qrcode_ready",
        "message": "请用手机 B站 App 扫描二维码登录（180 秒内有效），扫完后调用 bili_login_check。",
        "qrcode_file": str(png_file) if png_file else "",
        "qrcode_url": info["url"],
        "qrcode_terminal": ascii_qr,
    }
    if png_file and png_file.exists():
        raw = png_file.read_bytes()
        return [
            TextContent(type="text", text=_jdump(payload)),
            ImageContent(type="image", data=base64.b64encode(raw).decode("ascii"), mimeType="image/png"),
        ]
    return _text_content(payload)


@mcp.tool()
async def bili_login_check() -> str:
    """轮询检查 B站扫码登录状态；扫码确认成功后安全写入本地凭证文件。"""
    global _LOGIN_QR_KEY
    home = _home()
    if not _LOGIN_QR_KEY:
        res = auth.read_cred_raw(home)
        if res.ok:
            return _jdump({"status": "already_logged_in", "message": "已登录 B站"})
        return _jdump({"status": "no_session", "message": "没有进行中的登录会话，请先调用 bili_login"})

    r = await auth.poll_qrcode_web(_LOGIN_QR_KEY)
    state = r.get("state")
    qr_file = home / "qrcode_login.png"
    if state == "ok":
        auth.save_credential(r["credential"], home)
        _LOGIN_QR_KEY = None
        if qr_file.exists():
            qr_file.unlink(missing_ok=True)
        return _jdump({"status": "done", "message": "登录成功！凭证已安全保存（本地 SID 权限已收紧）。"})
    if state == "expired":
        _LOGIN_QR_KEY = None
        if qr_file.exists():
            qr_file.unlink(missing_ok=True)
        return _jdump({"status": "expired", "message": "二维码已过期，请重新调用 bili_login。"})
    msg_map = {
        "waiting": "等待手机扫码中…",
        "scanned": "已扫码，等待手机端确认登录…",
    }
    return _jdump({"status": state, "code": r.get("code"), "message": r.get("message") or msg_map.get(state, "未知状态")})


@mcp.tool()
async def bili_check_credential() -> str:
    """检查当前 B站登录凭证是否有效（绝不打印凭证值）。"""
    cred, _, err = _require_cred()
    if err or not cred:
        return _jdump({"logged_in": False, **(err or {})})
    try:
        uid = int(cred.dedeuserid or 0)
        info = await user.User(uid=uid, credential=cred).get_user_info()
        return _jdump({
            "logged_in": True,
            "uid": cred.dedeuserid,
            "username": info.get("name", ""),
            "level": info.get("level", 0),
            "message": "凭证有效",
        })
    except Exception as exc:
        return _jdump({"logged_in": False, "message": f"凭证校验失败（可能已过期）：{exc}"})


# ==============================================================================
# Tier 0 & Tier 1: Metadata, Subtitles, Comments, Danmaku Peaks
# ==============================================================================

@mcp.tool()
async def bili_video_info(target: str, page: int = 0) -> str:
    """获取 B站视频元信息、全部分 P 列表、字幕可用性，以及章节看点/AI 结论（支持 BV 号、av 号、完整链接或 b23.tv 短链）。"""
    await _throttle()
    cred, _ = _optional_cred()
    r = await _resolve_video(target, page=page, cred=cred)
    if not r.get("ok"):
        return _jdump(r)

    info = r["info"]
    stat = info.get("stat") or {}
    v: video.Video = r["video"]
    cid = r["cid"]
    up_mid = int((info.get("owner") or {}).get("mid") or 0)

    pages_summary = [
        {"page": int(p.get("page") or i + 1), "cid": int(p.get("cid") or 0), "part": p.get("part", ""), "duration": int(p.get("duration") or 0)}
        for i, p in enumerate(r["pages"])
    ]

    subtitles_meta: list[dict[str, str]] = []
    view_points: list[dict[str, Any]] = []
    ai_conclusion: dict[str, Any] | None = None

    try:
        sub_res = await v.get_subtitle(cid=cid)
        for s in sub_res.get("subtitles") or []:
            subtitles_meta.append({"lan": str(s.get("lan") or ""), "lan_doc": str(s.get("lan_doc") or "")})
    except Exception:
        pass

    if cred:
        try:
            pi = await v.get_player_info(cid=cid)
            for s in (pi.get("subtitle") or {}).get("subtitles") or []:
                if not any(x["lan"] == s.get("lan") for x in subtitles_meta):
                    subtitles_meta.append({"lan": str(s.get("lan") or ""), "lan_doc": str(s.get("lan_doc") or "")})
            for vp in pi.get("view_points") or []:
                view_points.append({
                    "title": vp.get("content", ""),
                    "from": vp.get("from", 0),
                    "to": vp.get("to", 0),
                    "range": f"{vision.format_ts(vp.get('from', 0))}-{vision.format_ts(vp.get('to', 0))}",
                })
        except Exception:
            pass
        try:
            ac = await v.get_ai_conclusion(cid=cid, up_mid=up_mid or None)
            mr = (ac or {}).get("model_result") or {}
            if mr.get("summary") or mr.get("outline"):
                outline = []
                for sec_item in mr.get("outline") or []:
                    outline.append({
                        "title": sec_item.get("title", ""),
                        "ts": int(sec_item.get("timestamp") or 0),
                        "time": vision.format_ts(sec_item.get("timestamp") or 0),
                        "points": [
                            {"ts": int(pt.get("timestamp") or 0), "time": vision.format_ts(pt.get("timestamp") or 0), "content": pt.get("content", "")}
                            for pt in (sec_item.get("part_outline") or [])[:6]
                        ],
                    })
                ai_conclusion = {"summary": mr.get("summary", ""), "outline": outline}
        except Exception:
            pass

    return _jdump({
        "ok": True,
        "bvid": r["bvid"],
        "aid": r["aid"],
        "title": info.get("title", ""),
        "author": (info.get("owner") or {}).get("name", ""),
        "uid": up_mid,
        "tname": info.get("tname", ""),
        "duration": info.get("duration", 0),
        "selected_page": r["page"],
        "selected_cid": cid,
        "selected_page_duration": r["page_duration"],
        "pages_count": max(1, len(pages_summary)),
        "pages": pages_summary[:50],
        "subtitles": subtitles_meta,
        "storyboard_covers_page": 1 if pages_summary else 1,
        "view_points": view_points,
        "ai_conclusion": ai_conclusion,
        "description": str(info.get("desc") or "")[:800],
        "stat": {
            "view": stat.get("view", 0),
            "danmaku": stat.get("danmaku", 0),
            "reply": stat.get("reply", 0),
            "favorite": stat.get("favorite", 0),
            "coin": stat.get("coin", 0),
            "like": stat.get("like", 0),
            "share": stat.get("share", 0),
        },
        "logged_in": bool(cred),
    })


@mcp.tool()
async def bili_subtitle(
    target: str,
    page: int = 0,
    with_timestamps: bool = True,
    max_chars: int = 24000,
    offset: int = 0,
) -> str:
    """获取 B站视频的 CC / AI 字幕原文（默认保留 [MM:SS] 时间戳并支持多 P 与长文本分页）。"""
    await _throttle()
    cred, _ = _optional_cred()
    r = await _resolve_video(target, page=page, cred=cred)
    if not r.get("ok"):
        return _jdump(r)

    v: video.Video = r["video"]
    cid = r["cid"]
    subtitles: list[dict[str, Any]] = []
    err_detail = ""
    try:
        sub_res = await v.get_subtitle(cid=cid)
        subtitles = sub_res.get("subtitles") or []
    except Exception as exc:
        err_detail = str(exc)

    if not subtitles and cred:
        try:
            pi = await v.get_player_info(cid=cid)
            subtitles = (pi.get("subtitle") or {}).get("subtitles") or []
        except Exception as exc:
            err_detail = err_detail or str(exc)

    if not subtitles:
        hint = "该分P暂无公开字幕轨。" if cred else "未查到公开字幕轨（B站 AI 字幕通常需要登录后获取；可调用 bili_login 或改用 bili_storyboard / bili_audio）。"
        out: dict[str, Any] = {"ok": False, "has_subtitle": False, "bvid": r["bvid"], "page": r["page"], "message": hint}
        if err_detail:
            out["detail"] = err_detail
        return _jdump(out)

    chosen = next((s for s in subtitles if s.get("lan") in ("ai-zh", "zh-CN", "zh", "zh-Hans")), subtitles[0])
    sub_url = vision.ensure_https(str(chosen.get("subtitle_url") or ""))
    if not sub_url:
        return _jdump({"ok": False, "has_subtitle": False, "bvid": r["bvid"], "error": "字幕列表里缺少 subtitle_url"})

    raw_bytes, _ = await _fetch_bytes(sub_url, vision.image_headers())
    sub_data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    lines = vision.format_subtitle_lines(sub_data.get("body") or [], with_timestamps=with_timestamps)
    full_text = "\n".join(lines)

    start = max(0, int(offset or 0))
    limit = max(1000, min(60000, int(max_chars or 24000)))
    slice_text = full_text[start : start + limit]
    has_more = (start + limit) < len(full_text)

    return _jdump({
        "ok": True,
        "has_subtitle": True,
        "bvid": r["bvid"],
        "title": r["info"].get("title", ""),
        "page": r["page"],
        "language": chosen.get("lan_doc") or chosen.get("lan") or "",
        "available_languages": [s.get("lan_doc") or s.get("lan") for s in subtitles],
        "segments": len(lines),
        "total_chars": len(full_text),
        "offset": start,
        "has_more": has_more,
        "next_offset": (start + limit) if has_more else None,
        "text": slice_text,
    })


@mcp.tool()
async def bili_comments(target: str, num: int = 30, sort: str = "like") -> str:
    """获取 B站视频评论区（含热评楼中楼；若遭遇风控 -412 会如实返回 error 而非伪装 0 条）。"""
    await _throttle()
    cred, _ = _optional_cred()
    r = await _resolve_video(target, page=1, cred=cred)
    if not r.get("ok"):
        return _jdump(r)

    aid = r["aid"]
    order_enum = comment.OrderType.TIME if str(sort).lower() in ("time", "new", "newest") else comment.OrderType.LIKE
    wanted = max(1, min(100, int(num or 30)))
    items: list[dict[str, Any]] = []
    page_idx = 1
    fetch_error: str | None = None

    while len(items) < wanted:
        try:
            resp = await comment.get_comments(
                oid=aid,
                type_=comment.CommentResourceType.VIDEO,
                page_index=page_idx,
                order=order_enum,
                credential=cred,
            )
            replies = resp.get("replies") or []
            if not replies:
                break
            for c in replies:
                entry = {
                    "rpid": c.get("rpid", 0),
                    "user": (c.get("member") or {}).get("uname", ""),
                    "content": (c.get("content") or {}).get("message", ""),
                    "like": c.get("like", 0),
                    "reply_count": c.get("rcount", 0),
                    "time": c.get("ctime", 0),
                }
                subs = [
                    {
                        "rpid": sub.get("rpid", 0),
                        "user": (sub.get("member") or {}).get("uname", ""),
                        "content": (sub.get("content") or {}).get("message", ""),
                        "like": sub.get("like", 0),
                    }
                    for sub in (c.get("replies") or [])[:3]
                ]
                if subs:
                    entry["top_replies"] = subs
                items.append(entry)
            page_idx += 1
            await asyncio.sleep(0.45)
        except Exception as exc:
            fetch_error = f"{type(exc).__name__}: {exc}"
            break

    out: dict[str, Any] = {"ok": True, "bvid": r["bvid"], "sort": sort, "count": len(items[:wanted]), "comments": items[:wanted]}
    if fetch_error:
        out["error"] = fetch_error
    return _jdump(out)


@mcp.tool()
async def bili_danmaku(target: str, page: int = 0, num: int = 60, peak_windows: int = 5, bucket_sec: int = 0) -> str:
    """获取 B站弹幕并自动聚合成「高能弹幕密度峰（时间段 + 代表弹幕）」，快速锁定核心转折时刻。"""
    await _throttle()
    cred, _ = _optional_cred()
    r = await _resolve_video(target, page=page, cred=cred)
    if not r.get("ok"):
        return _jdump(r)

    v: video.Video = r["video"]
    try:
        dms = await v.get_danmakus(page_index=r["page"] - 1, cid=r["cid"])
    except Exception as exc:
        return _jdump({"ok": False, "bvid": r["bvid"], "error": f"获取弹幕失败：{exc}"})

    pairs = [
        (float(getattr(d, "dm_time", 0) or 0), txt)
        for d in dms
        if (txt := " ".join(str(getattr(d, "text", "") or "").split()))
    ]
    analysis = vision.analyze_danmaku_peaks(pairs, duration=r["page_duration"], bucket_sec=int(bucket_sec or 0), top_k=int(peak_windows or 5))
    sample_limit = max(0, min(200, int(num or 60)))
    if len(pairs) <= sample_limit:
        samples = [{"time": round(t, 1), "ts": vision.format_ts(t), "text": txt} for t, txt in pairs]
    else:
        step = len(pairs) / max(1, sample_limit)
        samples = [
            {"time": round(pairs[int(i * step)][0], 1), "ts": vision.format_ts(pairs[int(i * step)][0]), "text": pairs[int(i * step)][1]}
            for i in range(sample_limit)
        ]

    return _jdump({
        "ok": True,
        "bvid": r["bvid"],
        "page": r["page"],
        "duration": r["page_duration"],
        "total_danmakus": len(pairs),
        "bucket_sec": analysis["bucket_sec"],
        "peaks": analysis["peaks"],
        "samples": samples,
    })


# ==============================================================================
# Tier 2 & Tier 3: Cover, Labeled Storyboard Grid, HD Frames, Surgical Clip & Audio
# ==============================================================================

@mcp.tool()
async def bili_cover(target: str, width: int = 512) -> list[TextContent | ImageContent]:
    """下载视频封面（缩图 CDN）保存到本地并返回路径，可用 read_file 查看。"""
    cred, _ = _optional_cred()
    r = await _resolve_video(target, page=1, cred=cred)
    if not r.get("ok"):
        return _text_content(r)
    pic = str(r["info"].get("pic") or "")
    if not pic:
        return _text_content({"ok": False, "bvid": r["bvid"], "error": "该视频没有封面 URL"})

    w = max(256, min(1280, int(width or 512)))
    url = vision.cover_url(pic, w)
    try:
        raw, mime = await _fetch_bytes(url, vision.image_headers())
    except Exception as exc:
        return _text_content({"ok": False, "bvid": r["bvid"], "error": f"下载封面失败：{exc}"})
    if len(raw) > vision.MAX_IMAGE_BYTES:
        return _text_content({"ok": False, "bvid": r["bvid"], "error": f"封面过大（{len(raw)//1024}KB）"})

    ext = "png" if "png" in mime else ("webp" if "webp" in mime else "jpg")
    out_file = vision.media_cache_dir(_home(), r["bvid"]) / f"cover_{w}.{ext}"
    out_file.write_bytes(raw)

    meta = {
        "ok": True,
        "bvid": r["bvid"],
        "title": r["info"].get("title", ""),
        "duration": r["info"].get("duration", 0),
        "file": str(out_file),
        "kb": round(len(raw) / 1024, 1),
    }
    return [
        TextContent(type="text", text=_jdump(meta)),
        ImageContent(type="image", data=base64.b64encode(raw).decode("ascii"), mimeType=mime),
    ]


@mcp.tool()
async def bili_storyboard(
    target: str,
    start_sec: float = 0.0,
    end_sec: float = 0.0,
    cols: int = 4,
    rows: int = 3,
) -> list[TextContent | ImageContent]:
    """把 B站故事板拼成一张带 [#序号 MM:SS] 时间戳标签的接触表大图（默认 4x3 = 12 帧），一次 read_file 扫完全片或指定区间。"""
    cred, _ = _optional_cred()
    r = await _resolve_video(target, page=1, cred=cred)
    if not r.get("ok"):
        return _text_content(r)

    p1_pages = r["pages"]
    p1_cid = int((p1_pages[0].get("cid") if p1_pages else r["cid"]) or r["cid"])
    p1_dur = float((p1_pages[0].get("duration") if p1_pages else r["page_duration"]) or r["page_duration"])

    snap, entries, last_err = await _fetch_storyboard_entries(r["video"], p1_cid, p1_dur)
    sheets = snap.get("image") or []
    if not entries or not sheets:
        return _text_content({"ok": False, "bvid": r["bvid"], "error": f"拿不到故事板快照{('：' + last_err) if last_err else ''}"})

    story_max = max((t for t, _ in entries), default=0.0)
    lo = max(0.0, float(start_sec or 0.0))
    hi = float(end_sec) if end_sec and float(end_sec) > lo else (story_max or p1_dur)
    hi = min(hi, story_max) if story_max > 0 else hi
    scoped = [e for e in entries if lo <= e[0] <= hi + 0.5] or entries

    c = max(1, min(6, int(cols or 4)))
    ro = max(1, min(5, int(rows or 3)))
    count = max(1, min(16, c * ro, len(scoped)))

    if count == len(scoped):
        picked_raw = scoped
    else:
        picked_raw = []
        used_tiles = set()
        for i in range(count):
            target_t = lo + (hi - lo) * (i + 0.5) / count if hi > lo else scoped[0][0]
            ts, tile = min(scoped, key=lambda e: abs(e[0] - target_t))
            if tile not in used_tiles:
                picked_raw.append((ts, tile))
                used_tiles.add(tile)
        if not picked_raw:
            picked_raw = scoped[:count]

    tw = int(snap.get("img_x_size") or 480)
    th = int(snap.get("img_y_size") or 270)
    cache: dict[int, bytes] = {}
    cap: int | None = None
    tiles_for_grid: list[tuple[float, bytes]] = []
    frames_meta: list[dict[str, Any]] = []

    from PIL import Image
    import io

    for idx, (got_sec, tile) in enumerate(picked_raw):
        try:
            if cap is None:
                raw0, _ = await _fetch_bytes(str(sheets[0]), vision.image_headers())
                cache[0] = raw0
                im0 = Image.open(io.BytesIO(raw0))
                cap = max(1, (im0.width // max(1, tw)) * (im0.height // max(1, th)))
            sheet_no, pos = tile // cap, tile % cap
            if sheet_no >= len(sheets):
                continue
            if sheet_no not in cache:
                cache[sheet_no], _ = await _fetch_bytes(str(sheets[sheet_no]), vision.image_headers())
            tile_bytes = vision.crop_tile(cache[sheet_no], pos, tw, th)
            tiles_for_grid.append((got_sec, tile_bytes))
            frames_meta.append({"index": idx + 1, "sec": round(got_sec, 1), "ts": vision.format_ts(got_sec)})
        except Exception:
            continue

    if not tiles_for_grid:
        return _text_content({"ok": False, "bvid": r["bvid"], "error": "故事板裁切全部失败"})

    header = f"{r['bvid']} ({vision.format_ts(lo)}-{vision.format_ts(hi)}) {str(r['info'].get('title') or '')[:42]}"
    sheet_png = await asyncio.to_thread(vision.build_contact_sheet, tiles_for_grid, c, 360, 202, header)
    out_file = vision.media_cache_dir(_home(), r["bvid"]) / f"storyboard_{int(lo)}_{int(hi)}_{c}x{ro}.png"
    out_file.write_bytes(sheet_png)

    meta = {
        "ok": True,
        "bvid": r["bvid"],
        "title": r["info"].get("title", ""),
        "pages": max(1, len(p1_pages)),
        "storyboard_covers_page": 1,
        "covered_sec": round(story_max, 1),
        "window": f"{vision.format_ts(lo)}-{vision.format_ts(hi)}",
        "file": str(out_file),
        "kb": round(len(sheet_png) / 1024, 1),
        "frames": frames_meta,
        "note": "直接 read_file 查看 file；故事板仅覆盖第 1P（分辨率 ~480x270）。看清代码或第 2P+ 请对目标秒数调用 bili_hd_frames 或 bili_clip。",
    }
    if len(sheet_png) <= vision.MAX_IMAGE_BYTES:
        return [
            TextContent(type="text", text=_jdump(meta)),
            ImageContent(type="image", data=base64.b64encode(sheet_png).decode("ascii"), mimeType="image/png"),
        ]
    return _text_content(meta)


@mcp.tool()
async def bili_frames(target: str, num: int = 3, at: list[float] | None = None) -> list[TextContent | ImageContent]:
    """从 B站官方故事板裁剪 1–6 帧（480×270），落盘并附图片；适合快速定点几秒看画面（不耗播放流量）。"""
    cred, _ = _optional_cred()
    r = await _resolve_video(target, page=1, cred=cred)
    if not r.get("ok"):
        return _text_content(r)

    p1_pages = r["pages"]
    p1_cid = int((p1_pages[0].get("cid") if p1_pages else r["cid"]) or r["cid"])
    p1_dur = float((p1_pages[0].get("duration") if p1_pages else r["page_duration"]) or r["page_duration"])
    snap, entries, last_err = await _fetch_storyboard_entries(r["video"], p1_cid, p1_dur)
    sheets = snap.get("image") or []
    if not entries or not sheets:
        return _text_content({"ok": False, "bvid": r["bvid"], "error": f"取不到故事板快照{('：' + last_err) if last_err else ''}"})

    covered = min(p1_dur, max((e[0] for e in entries), default=p1_dur)) if entries else p1_dur
    if at:
        targets = [min(max(0.0, float(t)), max(0.0, covered - 0.1)) for t in at][:6]
    else:
        n = max(1, min(6, int(num or 3)))
        targets = [covered * (i + 1) / (n + 1) for i in range(n)]

    picked = [(round(t, 1), round(min(entries, key=lambda e: abs(e[0] - t))[0], 1), min(entries, key=lambda e: abs(e[0] - t))[1]) for t in targets]
    tw = int(snap.get("img_x_size") or 480)
    th = int(snap.get("img_y_size") or 270)
    cache: dict[int, bytes] = {}
    cap: int | None = None
    out_dir = vision.media_cache_dir(_home(), r["bvid"])
    imgs: list[ImageContent] = []
    frames_meta: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    from PIL import Image
    import io

    for i, (want, got, tile) in enumerate(picked):
        try:
            if cap is None:
                raw0, _ = await _fetch_bytes(str(sheets[0]), vision.image_headers())
                cache[0] = raw0
                im0 = Image.open(io.BytesIO(raw0))
                cap = max(1, (im0.width // max(1, tw)) * (im0.height // max(1, th)))
            sheet_no, pos = tile // cap, tile % cap
            if sheet_no not in cache:
                cache[sheet_no], _ = await _fetch_bytes(str(sheets[sheet_no]), vision.image_headers())
            raw = vision.crop_tile(cache[sheet_no], pos, tw, th)
            fpath = out_dir / f"frame_{i}_{int(round(got))}s.jpg"
            fpath.write_bytes(raw)
            imgs.append(ImageContent(type="image", data=base64.b64encode(raw).decode("ascii"), mimeType="image/jpeg"))
            frames_meta.append({"index": i, "want_sec": want, "got_sec": got, "file": str(fpath), "kb": round(len(raw) / 1024, 1)})
        except Exception as exc:
            failed.append({"index": i, "want_sec": want, "got_sec": got, "reason": str(exc)})

    if not imgs:
        return _text_content({"ok": False, "bvid": r["bvid"], "error": "一帧都没取到", "failed": failed})
    meta = {
        "ok": True,
        "bvid": r["bvid"],
        "title": r["info"].get("title", ""),
        "pages": max(1, len(p1_pages)),
        "covered_sec": round(covered, 1),
        "frames": frames_meta,
        "failed": failed,
    }
    return [TextContent(type="text", text=_jdump(meta)), *imgs]


@mcp.tool()
async def bili_hd_frames(target: str, at: list[float], page: int = 0, width: int = 1280) -> str:
    """高清外科抓帧：用 HTTP range-seek 直接在指定秒数抽取 720p/1080p 真清晰 PNG（支持多 P，不下载整片）。"""
    cred, cred_raw = _optional_cred()
    r = await _resolve_video(target, page=page, cred=cred)
    if not r.get("ok"):
        return _jdump(r)
    times = [max(0.0, float(t)) for t in (at or [])][:6]
    if not times and r["ref"].time_sec is not None:
        times = [r["ref"].time_sec]
    if not times:
        return _jdump({"ok": False, "error": "请传入 at=[秒数列表]（最多 6 个时间点）"})

    try:
        v_url, _, kind = await _detect_streams(r["video"], r["cid"], video.VideoQuality._1080P)
    except Exception as exc:
        return _jdump({"ok": False, "bvid": r["bvid"], "error": f"获取高清流失败：{exc}"})

    cookie_hdr = auth.headers_with_cred(cred_raw)["Cookie"] if cred_raw else ""
    w = max(480, min(1920, int(width or 1280)))
    out_dir = vision.media_cache_dir(_home(), r["bvid"])
    saved = []
    errors = []

    for idx, t in enumerate(times):
        out_png = out_dir / f"p{r['page']}_hd_{int(round(t * 10))}ds.png"
        try:
            await asyncio.to_thread(vision.run_ffmpeg_hd_frame, v_url, t, out_png, w, cookie_hdr)
            saved.append({"index": idx, "sec": round(t, 2), "ts": vision.format_ts(t), "file": str(out_png), "kb": round(out_png.stat().st_size / 1024, 1)})
        except Exception as exc:
            errors.append({"index": idx, "sec": t, "error": str(exc)})

    return _jdump({
        "ok": len(saved) > 0,
        "bvid": r["bvid"],
        "page": r["page"],
        "stream_kind": kind,
        "files": saved,
        "errors": errors,
        "hint": "用 read_file 直接查看 files 里的 PNG 路径即可清晰读取代码/文字/UI。",
    })


@mcp.tool()
async def bili_clip(
    target: str,
    start_sec: float = -1.0,
    duration: float = 15.0,
    page: int = 0,
    width: int = 854,
    with_audio: bool = True,
) -> str:
    """外科手术级短片段提取：只截取 1–45 秒 .mp4 落盘供 read_file 原生看片（严禁拉取整部长片）。"""
    cred, cred_raw = _optional_cred()
    r = await _resolve_video(target, page=page, cred=cred)
    if not r.get("ok"):
        return _jdump(r)

    s_sec = float(start_sec)
    if s_sec < 0:
        s_sec = r["ref"].time_sec if r["ref"].time_sec is not None else 0.0
    s_sec = max(0.0, s_sec)
    dur = max(1.0, min(45.0, float(duration or 15.0)))

    try:
        v_url, a_url, kind = await _detect_streams(r["video"], r["cid"], video.VideoQuality._720P)
    except Exception as exc:
        return _jdump({"ok": False, "bvid": r["bvid"], "error": f"获取视频流失败：{exc}"})

    cookie_hdr = auth.headers_with_cred(cred_raw)["Cookie"] if cred_raw else ""
    w = max(360, min(1280, int(width or 854)))
    out_mp4 = vision.media_cache_dir(_home(), r["bvid"]) / f"p{r['page']}_clip_{int(round(s_sec))}_{int(round(dur))}s.mp4"
    try:
        await asyncio.to_thread(vision.run_ffmpeg_clip, v_url, a_url, s_sec, dur, out_mp4, w, cookie_hdr, bool(with_audio))
    except Exception as first_exc:
        if kind != "html5":
            try:
                v_h5, _, kind = await _detect_streams(r["video"], r["cid"], video.VideoQuality._720P, prefer_html5=True)
                await asyncio.to_thread(vision.run_ffmpeg_clip, v_h5, None, s_sec, dur, out_mp4, w, cookie_hdr, bool(with_audio))
            except Exception as exc2:
                return _jdump({"ok": False, "bvid": r["bvid"], "error": f"截取短片段失败（DASH 与 HTML5 均失败）：{exc2}"})
        else:
            return _jdump({"ok": False, "bvid": r["bvid"], "error": f"截取短片段失败：{first_exc}"})

    return _jdump({
        "ok": True,
        "bvid": r["bvid"],
        "page": r["page"],
        "start_sec": round(s_sec, 1),
        "duration": round(dur, 1),
        "range": f"{vision.format_ts(s_sec)}-{vision.format_ts(s_sec + dur)}",
        "stream_kind": kind,
        "file": str(out_mp4),
        "mb": round(out_mp4.stat().st_size / (1024 * 1024), 2),
        "hint": "直接用 read_file(Path=file) 即可看这一小段音画，无需在浏览器从头播放。",
    })


@mcp.tool()
async def bili_audio(target: str, start_sec: float = 0.0, duration: float = 300.0, page: int = 0) -> str:
    """提取轻量纯音频（mono 48kbps .mp3，单段上限 600 秒）供无字幕视频通过 read_file 直接听口播内容。"""
    cred, cred_raw = _optional_cred()
    r = await _resolve_video(target, page=page, cred=cred)
    if not r.get("ok"):
        return _jdump(r)

    s_sec = max(0.0, float(start_sec or 0.0))
    dur = max(1.0, min(600.0, float(duration or 300.0)))
    try:
        v_url, a_url, kind = await _detect_streams(r["video"], r["cid"], video.VideoQuality._480P)
    except Exception as exc:
        return _jdump({"ok": False, "bvid": r["bvid"], "error": f"获取音频流失败：{exc}"})

    src_url = a_url or v_url
    cookie_hdr = auth.headers_with_cred(cred_raw)["Cookie"] if cred_raw else ""
    out_mp3 = vision.media_cache_dir(_home(), r["bvid"]) / f"p{r['page']}_audio_{int(round(s_sec))}_{int(round(dur))}s.mp3"
    try:
        await asyncio.to_thread(vision.run_ffmpeg_audio, src_url, s_sec, dur, out_mp3, cookie_hdr)
    except Exception as first_exc:
        if kind != "html5":
            try:
                v_h5, _, kind = await _detect_streams(r["video"], r["cid"], video.VideoQuality._480P, prefer_html5=True)
                await asyncio.to_thread(vision.run_ffmpeg_audio, v_h5, s_sec, dur, out_mp3, cookie_hdr)
            except Exception as exc2:
                return _jdump({"ok": False, "bvid": r["bvid"], "error": f"提取音频失败：{exc2}"})
        else:
            return _jdump({"ok": False, "bvid": r["bvid"], "error": f"提取音频失败：{first_exc}"})

    return _jdump({
        "ok": True,
        "bvid": r["bvid"],
        "page": r["page"],
        "start_sec": round(s_sec, 1),
        "duration": round(dur, 1),
        "stream_kind": kind,
        "file": str(out_mp3),
        "kb": round(out_mp3.stat().st_size / 1024, 1),
        "hint": "直接用 read_file(Path=file) 听这一段口播音频，无需下载/观看视频画面。",
    })


# ==============================================================================
# Discovery, Favorites & Feeds
# ==============================================================================

@mcp.tool()
async def bili_search(keyword: str, num: int = 10, order: str = "totalrank", page: int = 1) -> str:
    """搜索 B站视频（order: totalrank 综合 / click 播放 / pubdate 最新 / dm 弹幕）。"""
    await _throttle()
    order_map = {
        "totalrank": search.OrderVideo.TOTALRANK,
        "click": search.OrderVideo.CLICK,
        "pubdate": search.OrderVideo.PUBDATE,
        "dm": search.OrderVideo.DM,
    }
    res = await search.search_by_type(
        keyword=keyword,
        search_type=search.SearchObjectType.VIDEO,
        page=max(1, int(page or 1)),
        order_type=order_map.get(order, search.OrderVideo.TOTALRANK),
    )
    videos = []
    for item in (res.get("result") or [])[: max(1, min(50, int(num or 10)))]:
        title = str(item.get("title") or "").replace('<em class="keyword">', "").replace("</em>", "")
        videos.append({
            "bvid": item.get("bvid", ""),
            "aid": item.get("aid", 0),
            "title": title,
            "author": item.get("author", ""),
            "play": item.get("play", 0),
            "review": item.get("review", 0),
            "danmaku": item.get("video_review", 0),
            "duration": item.get("duration", ""),
            "pubdate": item.get("pubdate", 0),
            "description": str(item.get("description") or "")[:200],
        })
    return _jdump({"ok": True, "keyword": keyword, "page": page, "count": len(videos), "videos": videos})


async def _search_bili_users(keyword: str, num: int = 10, page: int = 1) -> list[dict[str, Any]]:
    """Search Bilibili users/uploaders by nickname and return normalized candidates."""
    kw = str(keyword or "").strip()
    if not kw:
        return []
    res = await search.search_by_type(
        keyword=kw,
        search_type=search.SearchObjectType.USER,
        page=max(1, int(page or 1)),
    )
    users: list[dict[str, Any]] = []
    for item in (res.get("result") or [])[: max(1, min(30, int(num or 10)))]:
        mid = int(item.get("mid") or 0)
        if mid <= 0:
            continue
        uname = str(item.get("uname") or "").replace('<em class="keyword">', "").replace("</em>", "").strip()
        verify = item.get("official_verify") or {}
        users.append({
            "uid": mid,
            "name": uname,
            "fans": int(item.get("fans") or 0),
            "videos": int(item.get("videos") or 0),
            "level": int(item.get("level") or 0),
            "sign": str(item.get("usign") or "").strip()[:160],
            "is_live": bool(item.get("is_live")),
            "verify_desc": str(verify.get("desc") or "").strip()[:80] if isinstance(verify, dict) else "",
            "space_url": f"https://space.bilibili.com/{mid}",
        })
    return users


def _pick_best_user_match(keyword: str, candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Prefer exact case-insensitive nickname match; otherwise return the top search result."""
    if not candidates:
        return None
    low = str(keyword or "").strip().lower()
    for c in candidates:
        if str(c.get("name") or "").strip().lower() == low:
            return c
    return candidates[0]


@mcp.tool()
async def bili_user_search(keyword: str, num: int = 10, page: int = 1) -> str:
    """按昵称搜索 B站 UP 主/用户，返回 UID、粉丝数、投稿数、简介与空间链接。"""
    await _throttle()
    kw = str(keyword or "").strip()
    if not kw:
        return _jdump({"ok": False, "error": "搜索关键词不能为空"})
    try:
        users = await _search_bili_users(kw, num=num, page=page)
    except Exception as exc:
        return _jdump({"ok": False, "keyword": kw, "error": f"搜索用户失败：{exc}"})
    return _jdump({"ok": True, "keyword": kw, "page": max(1, int(page or 1)), "count": len(users), "users": users})


@mcp.tool()
async def bili_recommend(ps: int = 20) -> str:
    """获取 B站首页推荐流视频（有登录凭证时按账号画像推送，未登录时退回匿名推荐）。"""
    await _throttle()
    cred, _ = _optional_cred()
    try:
        data = await homepage.get_videos(credential=cred)
    except Exception as exc:
        return _jdump({"ok": False, "error": f"获取推荐流失败：{exc}"})
    items = (data.get("item") or data.get("data") or []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    videos = []
    for it in items[: max(1, min(40, int(ps or 20)))]:
        if not isinstance(it, dict):
            continue
        if it.get("goto") and it.get("goto") != "av":
            continue
        if not it.get("bvid"):
            continue
        owner = it.get("owner") or {}
        stat = it.get("stat") or {}
        dur = it.get("duration")
        videos.append({
            "bvid": it.get("bvid", ""),
            "title": str(it.get("title") or "").strip(),
            "author": owner.get("name", ""),
            "play": stat.get("view", 0),
            "danmaku": stat.get("danmaku", 0),
            "like": stat.get("like", 0),
            "duration": vision.format_ts(dur) if isinstance(dur, (int, float)) else str(dur or ""),
            "pubdate": it.get("pubdate", 0),
            "reason": (it.get("rcmd_reason") or {}).get("content", "") if isinstance(it.get("rcmd_reason"), dict) else "",
        })
    return _jdump({"ok": True, "source": "recommend", "count": len(videos), "videos": videos})


@mcp.tool()
async def bili_user_fav(media_id: str = "", page: int = 1, page_size: int = 20) -> str:
    """读取收藏夹视频列表（支持传 media_id、favlist 链接、面板里配置的收藏夹别名，或留空读取默认收藏夹），返回含 favTime。"""
    await _throttle()
    mid, matched_fav = dock_store.resolve_favorite_media_id(_home(), media_id)
    if not mid:
        return _jdump({"ok": False, "error": "请提供收藏夹 media_id / 链接 / 已配置别名，或在 Cat Bili 控制台「⚙️ 偏好与收藏夹」中设置默认收藏夹"})
    _, cred_raw = _optional_cred()
    d = await _api_get(
        f"{API_BASE}/x/v3/fav/resource/list",
        {"media_id": mid, "pn": max(1, int(page or 1)), "ps": max(1, min(40, int(page_size or 20))), "platform": "web"},
        cred_raw=cred_raw,
    )
    if d.get("code") != 0:
        return _jdump({"ok": False, "code": d.get("code"), "message": d.get("message", "")})
    data = d.get("data") or {}
    info = data.get("info") or {}
    return _jdump({
        "ok": True,
        "media_id": mid,
        "folder": info.get("title", ""),
        "total": info.get("media_count", 0),
        "hasMore": data.get("has_more") is True,
        "page": (data.get("page") or {}).get("pn", page),
        "videos": [
            {
                "bvid": m.get("bvid", ""),
                "title": m.get("title", ""),
                "upper": (m.get("upper") or {}).get("name", ""),
                "duration": m.get("duration", 0),
                "favTime": m.get("fav_time", 0),
                "intro": str(m.get("intro") or "")[:120],
            }
            for m in (data.get("medias") or [])
        ],
    })


async def _folders_created_by_cred(cred_raw: dict[str, str]) -> dict[str, Any]:
    d = await _api_get(
        f"{API_BASE}/x/v3/fav/folder/created/list-all",
        {"up_mid": cred_raw.get("dedeuserid") or ""},
        cred_raw=cred_raw,
    )
    if d.get("code") != 0:
        return {"ok": False, "code": d.get("code"), "message": d.get("message", "")}
    data = d.get("data") or {}
    folders = data.get("lists") or data.get("list") or []
    return {"ok": True, "folders": folders}


@mcp.tool()
async def bili_fav_folders(uid: int = 0) -> str:
    """列出当前账号或指定 UID 的收藏夹（id、标题、视频数）。"""
    await _throttle()
    if uid and int(uid) > 0:
        cred, _ = _optional_cred()
        res = await favorite_list.get_video_favorite_list(uid=int(uid), credential=cred)
        items = (res or {}).get("list") or []
        return _jdump({
            "ok": True,
            "uid": int(uid),
            "folders": [{"id": it.get("id", 0), "title": it.get("title", ""), "media_count": it.get("media_count", 0)} for it in items],
        })
    _, cred_raw, err = _require_cred()
    if err or not cred_raw:
        return _jdump(err or {"ok": False})
    f = await _folders_created_by_cred(cred_raw)
    if not f.get("ok"):
        return _jdump(f)
    return _jdump({
        "ok": True,
        "uid": cred_raw.get("dedeuserid", ""),
        "folders": [{"id": it.get("id", 0), "title": it.get("title", ""), "media_count": it.get("media_count", 0)} for it in f["folders"]],
    })


@mcp.tool()
async def bili_fav_content(media_id: int, page: int = 1, keyword: str = "") -> str:
    """获取指定收藏夹的视频列表（支持夹内关键词检索）。"""
    await _throttle()
    cred, _ = _optional_cred()
    res = await favorite_list.get_video_favorite_list_content(
        media_id=int(media_id),
        page=max(1, int(page or 1)),
        keyword=keyword if keyword else None,
        credential=cred,
    )
    medias = [
        {
            "bvid": it.get("bvid", ""),
            "title": it.get("title", ""),
            "play": (it.get("cnt_info") or {}).get("play", 0),
            "collect": (it.get("cnt_info") or {}).get("collect", 0),
            "author": (it.get("upper") or {}).get("name", ""),
            "duration": it.get("duration", 0),
            "favTime": it.get("fav_time", 0),
        }
        for it in (res.get("medias") or [])
    ]
    return _jdump({"ok": True, "media_id": media_id, "page": page, "hasMore": bool(res.get("has_more")), "count": len(medias), "videos": medias})


@mcp.tool()
async def bili_hot_videos(pn: int = 1, ps: int = 20) -> str:
    """获取 B站当前热门视频榜。"""
    await _throttle()
    res = await hot.get_hot_videos(pn=max(1, int(pn or 1)), ps=max(1, min(50, int(ps or 20))))
    videos = []
    for item in res.get("list") or []:
        stat = item.get("stat") or {}
        videos.append({
            "bvid": item.get("bvid", ""),
            "title": item.get("title", ""),
            "author": (item.get("owner") or {}).get("name", ""),
            "play": stat.get("view", 0),
            "like": stat.get("like", 0),
            "danmaku": stat.get("danmaku", 0),
            "reply": stat.get("reply", 0),
            "duration": item.get("duration", 0),
            "tname": item.get("tname", ""),
        })
    return _jdump({"ok": True, "page": pn, "count": len(videos), "videos": videos})


@mcp.tool()
async def bili_weekly_hot(week: int = 0) -> str:
    """获取 B站每周必看期数列表（week=0）或指定期视频列表。"""
    await _throttle()
    res = await (hot.get_weekly_hot_videos_list() if int(week or 0) <= 0 else hot.get_weekly_hot_videos(week=int(week)))
    return _jdump(res)


@mcp.tool()
async def bili_rank(category: str = "all", day: int = 3) -> str:
    """获取 B站各分区排行榜（all/original/rookie/douga/music/dance/game/knowledge/technology/sports/car/life/food/animal/fashion/ent/cinephile）。"""
    await _throttle()
    type_map = {
        "all": rank.RankType.All, "original": rank.RankType.Original, "rookie": rank.RankType.Rookie,
        "douga": rank.RankType.Douga, "music": rank.RankType.Music, "dance": rank.RankType.Dance,
        "game": rank.RankType.Game, "knowledge": rank.RankType.Knowledge, "technology": rank.RankType.Technology,
        "sports": rank.RankType.Sports, "car": rank.RankType.Car, "life": rank.RankType.Life,
        "food": rank.RankType.Food, "animal": rank.RankType.Animal, "fashion": rank.RankType.Fashion,
        "ent": rank.RankType.Ent, "cinephile": rank.RankType.Cinephile,
    }
    day_type = rank.RankDayType.WEEK if int(day or 3) == 7 else rank.RankDayType.THREE_DAY
    res = await rank.get_rank(type_=type_map.get(category.lower(), rank.RankType.All), day=day_type)
    videos = [
        {
            "bvid": it.get("bvid", ""),
            "title": it.get("title", ""),
            "author": (it.get("owner") or {}).get("name", ""),
            "play": (it.get("stat") or {}).get("view", 0),
            "like": (it.get("stat") or {}).get("like", 0),
            "coin": (it.get("stat") or {}).get("coin", 0),
            "tname": it.get("tname", ""),
        }
        for it in (res.get("list") or [])
    ]
    return _jdump({"ok": True, "category": category, "day": day, "count": len(videos), "videos": videos})


@mcp.tool()
async def bili_user_info(uid: int) -> str:
    """获取 B站 UP 主/用户详细信息。"""
    await _throttle()
    cred, _ = _optional_cred()
    u = user.User(uid=int(uid), credential=cred)
    info = await u.get_user_info()
    relation: dict[str, Any] = {}
    up_stat: dict[str, Any] = {}
    try:
        relation = await u.get_relation_info()
    except Exception:
        pass
    if cred:
        try:
            up_stat = await u.get_up_stat()
        except Exception:
            pass
    return _jdump({
        "ok": True,
        "uid": int(uid),
        "name": info.get("name", ""),
        "sign": info.get("sign", ""),
        "level": info.get("level", 0),
        "fans": relation.get("follower", info.get("follower", 0)),
        "following": relation.get("following", info.get("following", 0)),
        "likes": up_stat.get("likes", 0),
        "archive_view": (up_stat.get("archive") or {}).get("view", 0),
    })


@mcp.tool()
async def bili_user_videos(uid: int, pn: int = 1, ps: int = 30, order: str = "pubdate", keyword: str = "") -> str:
    """获取指定 UP 主的投稿视频列表（order: pubdate / click / stow）。"""
    await _throttle()
    cred, _ = _optional_cred()
    u = user.User(uid=int(uid), credential=cred)
    order_map = {"pubdate": user.VideoOrder.PUBDATE, "click": user.VideoOrder.VIEW, "stow": user.VideoOrder.FAVORITE}
    res = await u.get_videos(pn=max(1, int(pn or 1)), ps=max(1, min(50, int(ps or 30))), order=order_map.get(order, user.VideoOrder.PUBDATE), keyword=keyword)
    vlist = (res.get("list") or {}).get("vlist") or []
    videos = [
        {
            "bvid": it.get("bvid", ""),
            "title": it.get("title", ""),
            "play": it.get("play", 0),
            "comment": it.get("comment", 0),
            "created": it.get("created", 0),
            "length": it.get("length", ""),
            "description": str(it.get("description") or "")[:120],
        }
        for it in vlist
    ]
    return _jdump({"ok": True, "uid": int(uid), "page": pn, "total": (res.get("page") or {}).get("count", 0), "count": len(videos), "videos": videos})


# ==============================================================================
# Account Write Actions & Messages (gated by user instructions + style guard)
# ==============================================================================

async def _resolve_fav_target(target: str, folder: str, cred_raw: dict[str, str]) -> dict[str, Any]:
    ref = vision.parse_video_ref(target)
    if not ref.bvid:
        return {"ok": False, "error": f"请提供合法的 BV 号或视频链接：{target!r}"}
    v_res = await _api_get(f"{API_BASE}/x/web-interface/view", {"bvid": ref.bvid}, cred_raw=cred_raw)
    aid = (v_res.get("data") or {}).get("aid")
    if not aid:
        return {"ok": False, "hint": "获取 aid 失败", "code": v_res.get("code"), "message": v_res.get("message", "")}
    f_res = await _folders_created_by_cred(cred_raw)
    if not f_res.get("ok"):
        return f_res
    want = str(folder or "").strip()
    hit = next((x for x in f_res["folders"] if str(x.get("id")) == want or x.get("title") == want), None)
    if not hit:
        return {
            "ok": False,
            "hint": "未找到该收藏夹",
            "folders": [{"id": x.get("id"), "title": x.get("title")} for x in f_res["folders"]],
        }
    return {"ok": True, "bvid": ref.bvid, "aid": aid, "target": hit}


@mcp.tool()
async def bili_like(target: str, like: bool = True) -> str:
    """给 B站视频点赞（like=True）或取消点赞（like=False）；避免连续高频调用。"""
    _, cred_raw, err = _require_cred()
    if err or not cred_raw:
        return _jdump(err or {"ok": False})
    ref = vision.parse_video_ref(target)
    if not ref.bvid:
        return _jdump({"ok": False, "error": f"请提供合法的 BV 号：{target!r}"})
    r = await _api_post_form("/x/web-interface/archive/like", {"bvid": ref.bvid, "like": 1 if like else 2}, cred_raw)
    return _jdump({**r, "bvid": ref.bvid, "like": like})


@mcp.tool()
async def bili_fav(target: str, folder: str) -> str:
    """把视频收藏到指定收藏夹（folder 可传收藏夹 ID 或标题）。"""
    _, cred_raw, err = _require_cred()
    if err or not cred_raw:
        return _jdump(err or {"ok": False})
    res = await _resolve_fav_target(target, folder, cred_raw)
    if not res.get("ok"):
        return _jdump(res)
    r = await _api_post_form(
        "/x/v3/fav/resource/deal",
        {"rid": res["aid"], "type": 2, "add_media_ids": res["target"]["id"], "del_media_ids": ""},
        cred_raw,
    )
    return _jdump({**r, "bvid": res["bvid"], "aid": res["aid"], "folder": res["target"]["title"]})


@mcp.tool()
async def bili_unfav(target: str, folder: str) -> str:
    """将视频从指定收藏夹移出。"""
    _, cred_raw, err = _require_cred()
    if err or not cred_raw:
        return _jdump(err or {"ok": False})
    res = await _resolve_fav_target(target, folder, cred_raw)
    if not res.get("ok"):
        return _jdump(res)
    r = await _api_post_form(
        "/x/v3/fav/resource/deal",
        {"rid": res["aid"], "type": 2, "add_media_ids": "", "del_media_ids": res["target"]["id"]},
        cred_raw,
    )
    return _jdump({**r, "bvid": res["bvid"], "aid": res["aid"], "folder": res["target"]["title"]})


@mcp.tool()
async def bili_fav_mkdir(title: str, privacy: bool = False) -> str:
    """新建收藏夹（privacy=True 设为私密，默认公开）。"""
    _, cred_raw, err = _require_cred()
    if err or not cred_raw:
        return _jdump(err or {"ok": False})
    name = str(title or "").strip()
    if not name:
        return _jdump({"ok": False, "error": "请提供收藏夹名称"})
    r = await _api_post_form("/x/v3/fav/folder/add", {"title": name, "privacy": 1 if privacy else 0}, cred_raw)
    return _jdump({**r, "title": name})


@mcp.tool()
async def bili_reply(target: str, text: str, rpid: int = 0, root: int = 0) -> str:
    """发表视频评论或回复某条评论（含 @昵称 去空格规范化、去重语感检查，并回传 rpid）。仅在用户明确指示时调用。"""
    cred, _, err = _require_cred()
    if err or not cred:
        return _jdump(err or {"ok": False})
    r = await _resolve_video(target, page=1, cred=cred)
    if not r.get("ok"):
        return _jdump(r)

    body_text = style_guard.normalize_mention(text)
    hot_texts: list[str] = []
    try:
        resp = await comment.get_comments(
            oid=r["aid"],
            type_=comment.CommentResourceType.VIDEO,
            page_index=1,
            order=comment.OrderType.LIKE,
            credential=cred,
        )
        hot_texts = [(c.get("content") or {}).get("message", "") for c in (resp.get("replies") or [])[:20]]
    except Exception:
        pass

    blocked = style_guard.check_comment_style(_home(), body_text, hot_comments=hot_texts)
    if blocked:
        return _jdump({"ok": False, "sent": False, "blocked_by": "style", "error": blocked})

    try:
        if int(rpid or 0) == 0:
            res = await comment.send_comment(text=body_text, oid=r["aid"], type_=comment.CommentResourceType.VIDEO, credential=cred)
        else:
            actual_root = int(root) if int(root or 0) != 0 else int(rpid)
            res = await comment.send_comment(
                text=body_text,
                oid=r["aid"],
                type_=comment.CommentResourceType.VIDEO,
                root=actual_root,
                parent=int(rpid),
                credential=cred,
            )
        sent_rpid = res.get("rpid") if isinstance(res, dict) else None
        style_guard.ledger_append(_home(), body_text, r["bvid"], sent_rpid)
        out: dict[str, Any] = {"ok": True, "bvid": r["bvid"], "message": "评论发送成功"}
        if isinstance(res, dict):
            for k in ("rpid", "rpid_str", "root", "parent"):
                v_val = res.get(k)
                if isinstance(v_val, (int, str)) and str(v_val).strip() and str(v_val) != "0":
                    out[k] = v_val
        return _jdump(out)
    except Exception as exc:
        return _jdump({"ok": False, "error": str(exc)})


@mcp.tool()
async def bili_send_message(receiver_uid: int, text: str) -> str:
    """给指定 UID 发送 B站私信（上限 500 字，核对 msg_key 投递回执）。仅在用户明确指示时调用。"""
    cred, _, err = _require_cred()
    if err or not cred:
        return _jdump(err or {"ok": False})
    msg = str(text or "").strip()
    if not msg:
        return _jdump({"ok": False, "error": "私信内容不能为空"})
    if len(msg) > 500:
        return _jdump({"ok": False, "error": f"私信长度 {len(msg)} 字超过实测 500 字上限（接口会拒 code 21007），请精简后再发。"})
    try:
        res = await session.send_msg(
            credential=cred,
            receiver_id=int(receiver_uid),
            msg_type=session.EventType.TEXT,
            content=msg,
        )
        data = res if isinstance(res, dict) else {}
        code = data.get("code", 0)
        inner = data.get("data")
        msg_key = data.get("msg_key") or (inner.get("msg_key") if isinstance(inner, dict) else None)
        if code not in (0, None):
            return _jdump({"ok": False, "code": code, "error": f"接口拒绝（code={code}）：{data.get('message') or data.get('msg') or '未知错误'}"})
        if not msg_key:
            return _jdump({"ok": False, "error": "接口返回成功但缺少投递回执 msg_key，对方可能拒收陌生人私信或被风控。"})
        return _jdump({"ok": True, "msg_key": str(msg_key), "message": "私信已投递"})
    except Exception as exc:
        return _jdump({"ok": False, "error": str(exc)})


@mcp.tool()
async def bili_dm_sessions() -> str:
    """列出最近 B站私信会话（UID、未读数、最新消息预览）。"""
    _, cred_raw, err = _require_cred()
    if err or not cred_raw:
        return _jdump(err or {"ok": False})
    d = await _api_get(
        f"{VC_API_BASE}/session_svr/v1/session_svr/get_sessions",
        {"session_type": 1, "group_id": 0, "Build": 0, "mobi_app": "web"},
        cred_raw=cred_raw,
        referer="https://message.bilibili.com/",
    )
    if d.get("code") != 0:
        return _jdump({"ok": False, "code": d.get("code"), "message": d.get("message", "")})
    sessions = []
    for s in (d.get("data") or {}).get("session_list") or []:
        uid = int(s.get("talker_id") or 0)
        if uid <= 0:
            continue
        preview = ""
        try:
            c = json.loads((s.get("last_msg") or {}).get("content") or "{}")
            preview = str(c.get("content") or c.get("text") or c.get("title") or "")[:80]
        except Exception:
            pass
        sessions.append({
            "uid": uid,
            "unread": int(s.get("unread_count") or 0),
            "lastTs": int((s.get("last_msg") or {}).get("timestamp") or 0),
            "preview": preview,
        })
    return _jdump({"ok": True, "count": len(sessions), "sessions": sessions})


@mcp.tool()
async def bili_dm_msgs(talker_id: int, size: int = 10) -> str:
    """读取与指定 UID 的最近私信消息（兼容分享视频卡片 msg_type=7/8 与 BV 号提取）。"""
    _, cred_raw, err = _require_cred()
    if err or not cred_raw:
        return _jdump(err or {"ok": False})
    d = await _api_get(
        f"{VC_API_BASE}/svr_sync/v1/svr_sync/fetch_session_msgs",
        {"talker_id": int(talker_id), "session_type": 1, "size": max(1, min(50, int(size or 10))), "build": 0, "mobi_app": "web"},
        cred_raw=cred_raw,
        referer="https://message.bilibili.com/",
    )
    if d.get("code") != 0:
        return _jdump({"ok": False, "code": d.get("code"), "message": d.get("message", "")})
    my_uid = int(cred_raw.get("dedeuserid") or 0)
    msgs = []
    for m in reversed((d.get("data") or {}).get("messages") or []):
        mt = int(m.get("msg_type") or 1)
        text = ""
        try:
            c = json.loads(m.get("content") or "{}")
            if mt in (7, 8) and any(k in c for k in ("jump_url", "bvid", "author", "title")):
                bv = str(c.get("bvid") or "")
                if not bv:
                    hit = re.search(r"BV1[0-9A-Za-z]{9}", str(c.get("jump_url") or ""))
                    bv = hit.group(0) if hit else ""
                title = str(c.get("title") or c.get("headline") or c.get("desc") or "(无标题)")[:80]
                who = str(c.get("author") or "")[:30]
                text = f"[分享视频] {title}" + (f" / {who}" if who else "") + (f" {bv}" if bv else "")
            else:
                text = str(c.get("content") or c.get("text") or "")
        except Exception:
            text = str(m.get("content") or "")
        msgs.append({
            "key": str(m.get("msg_key") or m.get("msg_seqno") or m.get("timestamp") or ""),
            "ts": int(m.get("timestamp") or 0),
            "fromMe": int(m.get("sender_uid") or 0) == my_uid,
            "kind": mt,
            "text": (text or "[非文字消息]")[:500],
        })
    return _jdump({"ok": True, "talker_id": int(talker_id), "count": len(msgs), "messages": msgs})


@mcp.tool()
async def bili_unread_messages() -> str:
    """获取当前账号的 B站未读消息计数（私信/@/回复/点赞）。"""
    cred, _, err = _require_cred()
    if err or not cred:
        return _jdump(err or {"ok": False})
    try:
        return _jdump(await session.get_unread_messages(credential=cred))
    except Exception as exc:
        return _jdump({"ok": False, "error": str(exc)})


@mcp.tool()
async def bili_received_replies() -> str:
    """获取最近收到的评论回复通知。"""
    cred, _, err = _require_cred()
    if err or not cred:
        return _jdump(err or {"ok": False})
    try:
        return _jdump(await session.get_replies(credential=cred))
    except Exception as exc:
        return _jdump({"ok": False, "error": str(exc)})


@mcp.tool()
async def bili_received_at_and_likes() -> str:
    """获取最近收到的 @ 提及与点赞通知。"""
    cred, _, err = _require_cred()
    if err or not cred:
        return _jdump(err or {"ok": False})
    out: dict[str, Any] = {}
    try:
        out["at"] = await session.get_at(credential=cred)
    except Exception as exc:
        out["at_error"] = str(exc)
    try:
        out["likes"] = await session.get_likes(credential=cred)
    except Exception as exc:
        out["likes_error"] = str(exc)
    return _jdump(out)


# ==============================================================================
# High-Level Intelligence Tools (Digest, Keyframes, Fav Audit, UP Report, Series)
# ==============================================================================


async def _fetch_subtitle_body(v: video.Video, cid: int, cred: Credential | None) -> tuple[list[dict[str, Any]], str]:
    subtitles: list[dict[str, Any]] = []
    try:
        sub_res = await v.get_subtitle(cid=cid)
        subtitles = sub_res.get("subtitles") or []
    except Exception:
        pass
    if not subtitles and cred:
        try:
            pi = await v.get_player_info(cid=cid)
            subtitles = (pi.get("subtitle") or {}).get("subtitles") or []
        except Exception:
            pass
    if not subtitles:
        return [], ""
    chosen = next((s for s in subtitles if s.get("lan") in ("ai-zh", "zh-CN", "zh", "zh-Hans")), subtitles[0])
    sub_url = vision.ensure_https(str(chosen.get("subtitle_url") or ""))
    if not sub_url:
        return [], ""
    raw_bytes, _ = await _fetch_bytes(sub_url, vision.image_headers())
    sub_data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    lang = str(chosen.get("lan_doc") or chosen.get("lan") or "")
    return list(sub_data.get("body") or []), lang


@mcp.tool()
async def bili_digest(
    target: str,
    page: int = 0,
    save_note: bool = False,
    max_subtitle_chars: int = 4000,
    comments_num: int = 12,
) -> str:
    """一键多维情报包：并发拉齐元信息、章节/AI结论、带时间戳字幕节选、热评勘误与高能弹幕峰；支持直接保存带时间跳转链接的 Markdown/Obsidian 笔记。"""
    await _throttle()
    cred, _ = _optional_cred()
    r = await _resolve_video(target, page=page, cred=cred)
    if not r.get("ok"):
        return _jdump(r)

    v: video.Video = r["video"]
    info = r["info"]
    cid = r["cid"]
    bvid = r["bvid"]
    req_page = r["page"]
    stat = info.get("stat") or {}
    owner = info.get("owner") or {}

    async def _get_ai_and_vp() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        ai_out: dict[str, Any] = {}
        vp_out: list[dict[str, Any]] = []
        if cred:
            try:
                pi = await v.get_player_info(cid=cid)
                for vp in (pi.get("view_points") or [])[:25]:
                    vp_out.append({
                        "from": vp.get("from", 0),
                        "to": vp.get("to", 0),
                        "content": vp.get("content", ""),
                    })
            except Exception:
                pass
            try:
                conc = await v.get_ai_conclusion(cid=cid)
                mr = (conc.get("model_result") or {}) if isinstance(conc, dict) else {}
                if mr.get("summary") or mr.get("outline"):
                    ai_out = {
                        "summary": mr.get("summary", ""),
                        "outline": [
                            {
                                "title": s.get("title", ""),
                                "timestamp": s.get("timestamp", 0),
                                "points": [
                                    {"content": pt.get("content", ""), "timestamp": pt.get("timestamp", 0)}
                                    for pt in (s.get("part_outline") or [])[:6]
                                ],
                            }
                            for s in (mr.get("outline") or [])[:12]
                        ],
                    }
            except Exception:
                pass
        return ai_out, vp_out

    async def _get_sub() -> dict[str, Any]:
        try:
            body, lang = await _fetch_subtitle_body(v, cid, cred)
            if not body:
                return {"has_subtitle": False, "language": "", "text": "", "total_chars": 0}
            lines = vision.format_subtitle_lines(body, with_timestamps=True)
            full_text = "\n".join(lines)
            lim = max(500, min(20000, int(max_subtitle_chars or 4000)))
            return {
                "has_subtitle": True,
                "language": lang,
                "total_chars": len(full_text),
                "truncated": len(full_text) > lim,
                "text": full_text[:lim],
            }
        except Exception as exc:
            return {"has_subtitle": False, "error": str(exc)}

    async def _get_comments() -> dict[str, Any]:
        try:
            resp = await comment.get_comments(
                oid=r["aid"],
                type_=comment.CommentResourceType.VIDEO,
                page_index=1,
                order=comment.OrderType.LIKE,
                credential=cred,
            )
            replies = (resp.get("replies") or [])[: max(1, min(25, int(comments_num or 12)))]
            top = [
                {
                    "user": (c.get("member") or {}).get("uname", ""),
                    "likes": c.get("like", 0),
                    "text": str((c.get("content") or {}).get("message") or "")[:240],
                }
                for c in replies
            ]
            return {"ok": True, "count": len(top), "top": top}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "top": []}

    async def _get_dm() -> dict[str, Any]:
        try:
            dms = await v.get_danmakus(page_index=req_page - 1, cid=cid)
            pairs = [
                (float(getattr(d, "dm_time", 0) or 0), txt)
                for d in dms
                if (txt := " ".join(str(getattr(d, "text", "") or "").split()))
            ]
            an = vision.analyze_danmaku_peaks(pairs, duration=r["page_duration"], top_k=5)
            return {"ok": True, "total": len(pairs), "peaks": an["peaks"]}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "total": 0, "peaks": []}

    (ai_conc, vps), sub_info, comm_info, dm_info = await asyncio.gather(
        _get_ai_and_vp(), _get_sub(), _get_comments(), _get_dm()
    )

    digest: dict[str, Any] = {
        "ok": True,
        "bvid": bvid,
        "url": vision.bili_timestamp_url(bvid, 0, req_page),
        "title": str(info.get("title") or "").strip(),
        "author": owner.get("name", ""),
        "author_uid": owner.get("mid", 0),
        "page": req_page,
        "pages_count": len(r["pages"]) or 1,
        "duration": r["page_duration"],
        "duration_ts": vision.format_ts(r["page_duration"]),
        "description": str(info.get("desc") or "")[:400],
        "stat": {
            "view": stat.get("view", 0),
            "like": stat.get("like", 0),
            "coin": stat.get("coin", 0),
            "favorite": stat.get("favorite", 0),
            "danmaku": stat.get("danmaku", 0),
            "reply": stat.get("reply", 0),
        },
        "view_points": vps,
        "ai_conclusion": ai_conc,
        "subtitle": sub_info,
        "comments": comm_info,
        "danmaku": dm_info,
    }

    if save_note:
        md = vision.render_digest_markdown(digest)
        safe_title = re.sub(r'[\\/:*?"<>|\s]+', "_", digest["title"])[:32].strip("_") or bvid
        stamp = dt.datetime.now().strftime("%Y%m%d")
        note_file = dock_store.notes_dir(_home()) / f"{stamp}_{bvid}_{safe_title}.md"
        note_file.write_text(md, encoding="utf-8", newline="\n")
        digest["note_path"] = str(note_file)

    return _jdump(digest)


@mcp.tool()
async def bili_keyframes(
    target: str,
    start_sec: float = 0.0,
    end_sec: float = 0.0,
    max_frames: int = 12,
    sensitivity: str = "normal",
    cols: int = 4,
    hd_top: int = 0,
    page: int = 0,
) -> list[TextContent | ImageContent]:
    """智能画面变化挑帧（专治 PPT/代码/教程视频）：自动跳过静止废帧，仅提取画面发生显著切换的关键转场帧拼成接触表；可选自动对 Top N 变化点补抽高清真帧。"""
    cred, cred_raw = _optional_cred()
    r = await _resolve_video(target, page=page, cred=cred)
    if not r.get("ok"):
        return _text_content(r)

    p1_pages = r["pages"]
    p1_cid = int((p1_pages[0].get("cid") if p1_pages else r["cid"]) or r["cid"])
    p1_dur = float((p1_pages[0].get("duration") if p1_pages else r["page_duration"]) or r["page_duration"])

    snap, entries, last_err = await _fetch_storyboard_entries(r["video"], p1_cid, p1_dur)
    sheets = snap.get("image") or []
    if not entries or not sheets:
        return _text_content({"ok": False, "bvid": r["bvid"], "error": f"拿不到故事板快照{('：' + last_err) if last_err else ''}"})

    story_max = max((t for t, _ in entries), default=0.0)
    lo = max(0.0, float(start_sec or 0.0))
    hi = float(end_sec) if end_sec and float(end_sec) > lo else (story_max or p1_dur)
    hi = min(hi, story_max) if story_max > 0 else hi
    scoped = [e for e in entries if lo <= e[0] <= hi + 0.5] or entries

    # Cap scanned tiles to keep runtime snappy (<1.5s) even on multi-hour courses
    max_scan = 120
    if len(scoped) > max_scan:
        step = len(scoped) / max_scan
        candidates = [scoped[int(i * step)] for i in range(max_scan)]
    else:
        candidates = scoped

    from PIL import Image

    tw = int(snap.get("img_x_size") or 480)
    th = int(snap.get("img_y_size") or 270)
    cache: dict[int, bytes] = {}
    cap: int | None = None
    raw_tiles: list[tuple[float, bytes]] = []

    for got_sec, tile in candidates:
        try:
            if cap is None:
                raw0, _ = await _fetch_bytes(str(sheets[0]), vision.image_headers())
                cache[0] = raw0
                im0 = Image.open(io.BytesIO(raw0))
                cap = max(1, (im0.width // max(1, tw)) * (im0.height // max(1, th)))
            sheet_no, pos = tile // cap, tile % cap
            if sheet_no >= len(sheets) or sheet_no >= 4:
                continue
            if sheet_no not in cache:
                cache[sheet_no], _ = await _fetch_bytes(str(sheets[sheet_no]), vision.image_headers())
            jpg = vision.crop_tile(cache[sheet_no], pos, tw, th)
            raw_tiles.append((got_sec, jpg))
        except Exception:
            continue

    if not raw_tiles:
        return _text_content({"ok": False, "bvid": r["bvid"], "error": "未能裁剪出故事板候选帧"})

    sens_map = {"high": 9.0, "normal": 14.0, "low": 22.0}
    thresh = sens_map.get(str(sensitivity or "normal").lower(), 14.0)
    lim = max(1, min(16, int(max_frames or 12)))
    picked = vision.select_visual_keyframes(raw_tiles, max_frames=lim, threshold=thresh, min_gap_sec=3.0)

    c = max(1, min(6, int(cols or 4)))
    header = f"{r['bvid']} Keyframes ({len(picked)}/{len(raw_tiles)} scanned, {sensitivity}) | {str(r['info'].get('title') or '')[:38]}"
    sheet_png = vision.build_contact_sheet(
        [(it["time_sec"], it["jpeg"]) for it in picked],
        cols=c,
        cell_w=360,
        cell_h=202,
        header=header,
    )
    out_dir = vision.media_cache_dir(_home(), r["bvid"])
    out_file = out_dir / f"keyframes_{int(lo)}_{int(hi)}_{len(picked)}.png"
    out_file.write_bytes(sheet_png)

    hd_files: list[dict[str, Any]] = []
    hd_n = max(0, min(4, int(hd_top or 0)))
    if hd_n > 0:
        ranked_for_hd = sorted(picked, key=lambda x: x["change_score"], reverse=True)[:hd_n]
        ranked_for_hd.sort(key=lambda x: x["time_sec"])
        try:
            v_url, _, _ = await _resolve_streams(r["video"], r["cid"], cred, prefer_hd=True)
            cookie_hdr = auth.cookie_header(cred_raw) if cred_raw else ""
            for it in ranked_for_hd:
                t_sec = float(it["time_sec"])
                hd_path = out_dir / f"kf_hd_p{r['page']}_{int(round(t_sec))}s.png"
                await asyncio.to_thread(vision.run_ffmpeg_hd_frame, v_url, t_sec, hd_path, 1280, cookie_hdr)
                hd_files.append({
                    "time_sec": round(t_sec, 1),
                    "ts": it["ts"],
                    "url": vision.bili_timestamp_url(r["bvid"], t_sec, r["page"]),
                    "file": str(hd_path),
                    "kb": round(hd_path.stat().st_size / 1024, 1),
                })
        except Exception as exc:
            hd_files.append({"error": str(exc)})

    meta = {
        "ok": True,
        "bvid": r["bvid"],
        "title": r["info"].get("title", ""),
        "scanned_tiles": len(raw_tiles),
        "selected_count": len(picked),
        "skipped_static_ratio": round(1.0 - len(picked) / max(1, len(raw_tiles)), 2),
        "sensitivity": sensitivity,
        "file": str(out_file),
        "kb": round(len(sheet_png) / 1024, 1),
        "keyframes": [
            {
                "index": it["index"],
                "time_sec": round(it["time_sec"], 1),
                "ts": it["ts"],
                "change_score": it["change_score"],
                "url": vision.bili_timestamp_url(r["bvid"], it["time_sec"], r["page"]),
            }
            for it in picked
        ],
        "hd_frames": hd_files,
        "hint": "用 read_file 查看接触表即可一屏扫完所有翻页/代码/转场关键帧；若需读小字可传 hd_top=2~4 或调 bili_hd_frames。",
    }
    res_list: list[TextContent | ImageContent] = [TextContent(type="text", text=_jdump(meta))]
    if len(sheet_png) <= vision.MAX_IMAGE_BYTES:
        res_list.append(ImageContent(type="image", data=base64.b64encode(sheet_png).decode("ascii"), mimeType="image/png"))
    return res_list


@mcp.tool()
async def bili_fav_audit(media_id: str = "", max_pages: int = 5, save_snapshot: bool = True) -> str:
    """吃灰收藏夹体检与查新：支持传 media_id、收藏夹链接、面板配置的收藏夹别名，或留空直接体检默认收藏夹；揪出已失效视频并对比快照查新。"""
    await _throttle()
    mid, matched_fav = dock_store.resolve_favorite_media_id(_home(), media_id)
    if not mid:
        return _jdump({"ok": False, "error": "请提供收藏夹 media_id / 链接 / 已配置别名，或在 Cat Bili 控制台「⚙️ 偏好与收藏夹」中先配置默认收藏夹"})
    _, cred_raw = _optional_cred()

    pages_lim = max(1, min(15, int(max_pages or 5)))
    all_items: list[dict[str, Any]] = []
    folder_title = ""
    total_reported = 0

    for pn in range(1, pages_lim + 1):
        d = await _api_get(
            f"{API_BASE}/x/v3/fav/resource/list",
            {"media_id": mid, "pn": pn, "ps": 40, "platform": "web"},
            cred_raw=cred_raw,
        )
        if d.get("code") != 0:
            if pn == 1:
                return _jdump({"ok": False, "code": d.get("code"), "message": d.get("message", "")})
            break
        data = d.get("data") or {}
        info = data.get("info") or {}
        folder_title = folder_title or str(info.get("title") or "")
        total_reported = int(info.get("media_count") or total_reported)
        medias = data.get("medias") or []
        for m in medias:
            all_items.append({
                "bvid": str(m.get("bvid") or ""),
                "id": int(m.get("id") or 0),
                "title": str(m.get("title") or "").strip(),
                "upper": str((m.get("upper") or {}).get("name") or ""),
                "duration": int(m.get("duration") or 0),
                "attr": int(m.get("attr") or 0),
                "favTime": int(m.get("fav_time") or 0),
                "page": int(m.get("page") or 0),
            })
        if not data.get("has_more"):
            break
        await asyncio.sleep(0.35)

    invalid_items = [
        {"bvid": it["bvid"], "title": it["title"] or "(已失效)", "upper": it["upper"], "favTime": it["favTime"]}
        for it in all_items
        if it["attr"] == 9 or it["title"] in ("已失效视频", "") or it["page"] == 0
    ]

    snap_file = dock_store.snapshots_dir(_home()) / f"fav_{re.sub(r'[^0-9A-Za-z_-]', '_', mid)}.json"
    prev_bvids: set[str] = set()
    had_snapshot = False
    if snap_file.exists():
        try:
            prev_data = json.loads(snap_file.read_text(encoding="utf-8"))
            prev_bvids = set(prev_data.get("bvids") or [])
            had_snapshot = True
        except Exception:
            pass

    curr_bvids = [it["bvid"] for it in all_items if it["bvid"]]
    curr_set = set(curr_bvids)
    added = [it for it in all_items if it["bvid"] and it["bvid"] not in prev_bvids] if had_snapshot else []
    removed_bvids = sorted(prev_bvids - curr_set) if had_snapshot else []

    if save_snapshot:
        dock_store._atomic_write_json(
            snap_file,
            {"media_id": mid, "folder": folder_title, "updatedAt": dock_store._now_iso(), "bvids": curr_bvids},
        )

    up_counts: dict[str, int] = {}
    buckets = {"<5m": 0, "5-20m": 0, "20-60m": 0, ">60m": 0}
    total_dur = 0
    for it in all_items:
        up = it["upper"] or "未知"
        up_counts[up] = up_counts.get(up, 0) + 1
        dur = it["duration"]
        total_dur += dur
        if dur < 300:
            buckets["<5m"] += 1
        elif dur < 1200:
            buckets["5-20m"] += 1
        elif dur < 3600:
            buckets["20-60m"] += 1
        else:
            buckets[">60m"] += 1

    top_uppers = [{"upper": u, "count": c} for u, c in sorted(up_counts.items(), key=lambda kv: -kv[1])[:10]]
    return _jdump({
        "ok": True,
        "media_id": mid,
        "folder": folder_title,
        "total_reported": total_reported,
        "scanned_count": len(all_items),
        "total_watch_time": vision.format_ts(total_dur),
        "total_watch_hours": round(total_dur / 3600.0, 1),
        "duration_distribution": buckets,
        "top_uppers": top_uppers,
        "invalid_count": len(invalid_items),
        "invalid_videos": invalid_items[:30],
        "had_previous_snapshot": had_snapshot,
        "new_since_last_check_count": len(added),
        "new_since_last_check": [
            {"bvid": it["bvid"], "title": it["title"], "upper": it["upper"], "url": vision.bili_timestamp_url(it["bvid"])}
            for it in added[:20]
        ],
        "removed_since_last_check_count": len(removed_bvids),
        "removed_bvids": removed_bvids[:20],
        "snapshot_saved": bool(save_snapshot),
    })


@mcp.tool()
async def bili_up_report(
    target: str,
    sample_size: int = 30,
    custom_axes: str = "",
    save_image: bool = True,
) -> list[TextContent | ImageContent]:
    """UP 主多维雷达画像（maimai 谱面雷达风格）：支持传 UID/空间链接/视频链接/UP 主昵称，默认 6 维（勤奋度/爆发力/互动率/基本盘/稳定性/垂直度），并支持通过 custom_axes 临时追加任意维度（如 '东方属性, AI属性, 画风=138'）；总分按银灰/琥珀/绯红/鎏金/虹彩(>=90)自动变色并生成高清雷达 PNG。"""
    await _throttle()
    cred, _ = _optional_cred()
    resolved_via = "uid"
    matched_candidates: list[dict[str, Any]] = []
    uid = vision.extract_uid(target)
    if uid <= 0:
        r = await _resolve_video(target, page=1, cred=cred)
        if r.get("ok"):
            uid = int((r["info"].get("owner") or {}).get("mid") or 0)
            if uid > 0:
                resolved_via = "video"
    if uid <= 0:
        kw = str(target or "").strip()
        if kw and not kw.startswith(("http://", "https://")):
            try:
                cands = await _search_bili_users(kw, num=8, page=1)
            except Exception:
                cands = []
            best = _pick_best_user_match(kw, cands)
            if best:
                uid = int(best["uid"])
                resolved_via = "nickname"
                matched_candidates = [
                    {"uid": c["uid"], "name": c["name"], "fans": c["fans"]}
                    for c in cands[:3]
                ]
    if uid <= 0:
        return _text_content({"ok": False, "error": f"无法从参数识别 UP 主：{target!r}（支持传 UID、空间链接、视频链接或 UP 主昵称）"})

    u = user.User(uid=uid, credential=cred)
    u_info: dict[str, Any] = {}
    rel_info: dict[str, Any] = {}
    try:
        u_info = await u.get_user_info()
    except Exception as exc:
        return _text_content({"ok": False, "uid": uid, "error": f"获取 UP 主信息失败：{exc}"})
    try:
        rel_info = await u.get_relation_info()
    except Exception:
        pass

    ps = max(5, min(50, int(sample_size or 30)))
    vlist: list[dict[str, Any]] = []
    try:
        vres = await u.get_videos(pn=1, ps=ps, order=user.VideoOrder.PUBDATE)
        vlist = ((vres.get("list") or {}).get("vlist") or []) if isinstance(vres, dict) else []
    except Exception as exc:
        return _text_content({"ok": False, "uid": uid, "name": u_info.get("name", ""), "error": f"获取投稿列表失败：{exc}"})

    metrics = vision.analyze_up_videos(vlist)
    name = str(u_info.get("name") or f"UID {uid}").strip()
    follower = int(rel_info.get("follower") or 0)
    radar = vision.compute_up_radar(
        {**u_info, "follower": follower},
        metrics,
        vlist,
        custom_axes=custom_axes,
    )
    radar["title"] = f"{name} · 谱面雷达"
    radar["subtitle"] = f"{radar['grade']} · {radar['tierLabel']} | {follower:,} 粉 · {len(radar['axes'])} 维"

    radar_file = ""
    png_bytes: bytes | None = None
    if save_image:
        try:
            png_bytes = vision.render_radar_png(
                radar,
                title=radar["title"],
                subtitle=radar["subtitle"],
                size=560,
            )
            out_dir = vision.media_cache_dir(_home(), f"up_{uid}")
            out_path = out_dir / f"radar_{len(radar['axes'])}d.png"
            out_path.write_bytes(png_bytes)
            radar_file = str(out_path)
        except Exception:
            png_bytes = None

    payload: dict[str, Any] = {
        "ok": True,
        "uid": uid,
        "resolved_via": resolved_via,
        "space_url": f"https://space.bilibili.com/{uid}",
        "name": name,
        "sign": str(u_info.get("sign") or "")[:200],
        "level": u_info.get("level", 0),
        "follower": follower,
        "following": rel_info.get("following", 0),
        "radar": radar,
        "radar_file": radar_file,
        "metrics": metrics,
    }
    if matched_candidates:
        payload["matched_candidates"] = matched_candidates
    res_list: list[TextContent | ImageContent] = [TextContent(type="text", text=_jdump(payload))]
    if png_bytes and len(png_bytes) <= vision.MAX_IMAGE_BYTES:
        res_list.append(ImageContent(type="image", data=base64.b64encode(png_bytes).decode("ascii"), mimeType="image/png"))
    return res_list


@mcp.tool()
async def bili_series_search(
    target: str,
    keyword: str = "",
    start_page: int = 1,
    end_page: int = 10,
    max_hits: int = 20,
) -> str:
    """多 P 合集/网课跨集目录与字幕搜词：列出全部分 P 结构；传入 keyword 时自动扫描指定分 P 范围的字幕轨，精确定位知识点在第几 P 第几分几秒。"""
    await _throttle()
    cred, _ = _optional_cred()
    r = await _resolve_video(target, page=1, cred=cred)
    if not r.get("ok"):
        return _jdump(r)

    pages = r["pages"] or [{"page": 1, "cid": r["cid"], "part": r["info"].get("title", ""), "duration": r["page_duration"]}]
    bvid = r["bvid"]
    directory = [
        {
            "page": int(p.get("page") or idx + 1),
            "title": str(p.get("part") or "").strip(),
            "duration_sec": int(p.get("duration") or 0),
            "duration": vision.format_ts(float(p.get("duration") or 0)),
            "url": vision.bili_timestamp_url(bvid, 0, int(p.get("page") or idx + 1)),
        }
        for idx, p in enumerate(pages)
    ]

    kw = str(keyword or "").strip()
    if not kw:
        return _jdump({
            "ok": True,
            "bvid": bvid,
            "title": r["info"].get("title", ""),
            "total_pages": len(directory),
            "total_duration": vision.format_ts(sum(d["duration_sec"] for d in directory)),
            "pages": directory,
            "hint": "传入 keyword 参数即可在指定分 P 范围（start_page..end_page）的字幕里跨集搜知识点。",
        })

    sp = max(1, int(start_page or 1))
    ep = min(len(pages), max(sp, int(end_page or (sp + 9))), sp + 14)
    hit_lim = max(1, min(50, int(max_hits or 20)))
    kw_low = kw.lower()

    hits: list[dict[str, Any]] = []
    scanned = 0
    no_sub_pages: list[int] = []

    for idx in range(sp - 1, ep):
        p = pages[idx]
        p_num = int(p.get("page") or idx + 1)
        p_cid = int(p.get("cid") or 0)
        if not p_cid:
            continue
        scanned += 1
        try:
            body, _ = await _fetch_subtitle_body(r["video"], p_cid, cred)
        except Exception:
            body = []
        if not body:
            no_sub_pages.append(p_num)
        else:
            for seg in body:
                content = str(seg.get("content") or "").strip()
                if kw_low in content.lower():
                    t_sec = float(seg.get("from") or 0.0)
                    hits.append({
                        "page": p_num,
                        "part_title": str(p.get("part") or "").strip(),
                        "time_sec": round(t_sec, 1),
                        "ts": vision.format_ts(t_sec),
                        "url": vision.bili_timestamp_url(bvid, t_sec, p_num),
                        "snippet": content[:140],
                    })
                    if len(hits) >= hit_lim:
                        break
        if len(hits) >= hit_lim:
            break
        await asyncio.sleep(0.25)

    return _jdump({
        "ok": True,
        "bvid": bvid,
        "title": r["info"].get("title", ""),
        "keyword": kw,
        "total_pages": len(directory),
        "scanned_range": f"P{sp}-P{ep}",
        "scanned_pages": scanned,
        "pages_without_subtitle": no_sub_pages,
        "hit_count": len(hits),
        "hits": hits,
    })


# ==============================================================================
# Dual-Mode Control Panel (Antigravity Native MCP App + Standalone Floating Dock)
# ==============================================================================

_PANEL_FALLBACK_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Cat Bili 控制台</title></head>
<body style="font-family:system-ui,sans-serif;padding:20px;background:#141320;color:#eceaf8;">
<h2>🐱 Cat Bili 控制台</h2>
<p>未找到 <code>assets/panel.html</code>，请检查插件资产是否完整，或调用 <code>bili_dock_open</code> 启动桌面悬浮窗。</p>
</body></html>"""


@mcp.resource(
    APP_URI,
    name="Cat Bili Control Panel",
    title="Cat Bili 控制台",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def cat_bili_panel_html() -> str:
    if PANEL_HTML_PATH.exists():
        return PANEL_HTML_PATH.read_text(encoding="utf-8")
    return _PANEL_FALLBACK_HTML


def _build_state_payload() -> dict[str, Any]:
    home = _home()
    state = dock_store.get_full_state(home)
    cred_res = auth.read_cred_raw(home)
    state["loggedIn"] = bool(cred_res.ok)
    state["uid"] = (cred_res.data or {}).get("dedeuserid", "") if cred_res.ok else ""
    return state


@mcp.tool(
    name="bili_panel",
    title="Cat Bili 控制台",
    meta={
        "ui": {"resourceUri": APP_URI},
        "com.google.antigravity/ui": {
            "entrypoints": [
                {"type": "aux_pane", "title": "Cat Bili 控制台"},
                {"type": "global", "title": "Cat Bili"},
            ]
        },
    },
)
async def bili_panel() -> CallToolResult:
    """打开 Cat Bili 原生侧边栏控制面板（管理快捷指令、悬浮窗队列、历史反馈卡片与已保存笔记）。"""
    state = _build_state_payload()
    summary = {
        "ok": True,
        "loggedIn": state["loggedIn"],
        "pendingCount": state["pendingCount"],
        "presetsCount": len(state["presets"]),
        "resultsCount": len(state["results"]),
        "notesCount": len(state["notes"]),
    }
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump(summary))],
        structuredContent=state,
    )


@mcp.tool(meta={"ui": {"visibility": ["app", "model"]}})
async def bili_dock_open() -> str:
    """启动独立置顶桌面悬浮窗（跨客户端可用；点击按钮写入队列后，在聊天里随便打个字即可触发 PreInvocation Hook 执行）。"""
    dock_script = Path(__file__).resolve().parent / "floating_dock.py"
    if not dock_script.exists():
        return _jdump({"ok": False, "error": f"未找到悬浮窗脚本：{dock_script}"})

    exe = Path(sys.executable)
    if os.name == "nt":
        pyw = exe.with_name("pythonw.exe")
        launch_exe = str(pyw if pyw.exists() else exe)
    else:
        launch_exe = str(exe)

    env = {
        **os.environ,
        "CAT_BILI_HOME": str(_home()),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen([launch_exe, str(dock_script)], **kwargs)
        return _jdump({
            "ok": True,
            "pid": proc.pid,
            "home": str(_home()),
            "message": "Cat Bili 桌面悬浮窗已启动（置顶在屏幕右侧，支持一键收起小胶囊）。",
        })
    except Exception as exc:
        return _jdump({"ok": False, "error": f"启动桌面悬浮窗失败：{exc}"})


@mcp.tool(meta={"ui": {"visibility": ["app", "model"]}})
async def bili_dock_state() -> CallToolResult:
    """读取 Cat Bili 悬浮窗/侧边栏共享状态（预设按钮、待执行队列、反馈卡片与已保存笔记）。"""
    state = _build_state_payload()
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump({
            "ok": True,
            "pendingCount": state["pendingCount"],
            "resultsCount": len(state["results"]),
            "notesCount": len(state["notes"]),
        }))],
        structuredContent=state,
    )


@mcp.tool(meta={"ui": {"visibility": ["app", "model"]}})
async def bili_dock_enqueue(title: str, prompt: str, target: str = "", source: str = "side_pane", note: str = "") -> CallToolResult:
    """往 Cat Bili 共享队列写入一条待执行任务（由 PreInvocation Hook 或用户触发执行）。"""
    try:
        item = dock_store.enqueue_task(_home(), title=title, prompt=prompt, target=target, source=source, note=note)
    except Exception as exc:
        return CallToolResult(
            content=[TextContent(type="text", text=_jdump({"ok": False, "error": str(exc)}))],
            isError=True,
        )
    state = _build_state_payload()
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump({"ok": True, "task": item}))],
        structuredContent=state,
    )


@mcp.tool(meta={"ui": {"visibility": ["app", "model"]}})
async def bili_dock_update_task(
    task_id: str,
    note: str | None = None,
    target: str | None = None,
    prompt: str | None = None,
) -> CallToolResult:
    """编辑共享队列中尚未触发的待执行任务（例如给「去找视频看」补充本次临时想看的关键词、条数或偏好）。"""
    updated = dock_store.update_task(_home(), task_id, target=target, note=note, prompt=prompt)
    state = _build_state_payload()
    if not updated:
        return CallToolResult(
            content=[TextContent(type="text", text=_jdump({"ok": False, "error": "未找到可编辑的待执行任务"}))],
            structuredContent=state,
        )
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump({"ok": True, "task": updated}))],
        structuredContent=state,
    )


@mcp.tool(meta={"ui": {"visibility": ["app", "model"]}})
async def bili_dock_cancel(task_id: str) -> CallToolResult:
    """取消队列中尚未派发的任务。"""
    ok = dock_store.cancel_task(_home(), task_id)
    state = _build_state_payload()
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump({"ok": ok, "task_id": task_id}))],
        structuredContent=state,
    )


@mcp.tool(meta={"ui": {"visibility": ["app", "model"]}})
async def bili_dock_clear_history() -> CallToolResult:
    """清理队列中已完成和已撤销的历史记录，仅保留待触发与执行中的任务。"""
    removed = dock_store.clear_finished_tasks(_home())
    state = _build_state_payload()
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump({"ok": True, "removed": removed}))],
        structuredContent=state,
    )


@mcp.tool(meta={"ui": {"visibility": ["app"]}})
async def bili_dock_save_preset(
    label: str,
    prompt: str,
    icon: str = "✨",
    needs_target: bool = False,
    preset_id: str = "",
) -> CallToolResult:
    """保存或更新控制面板/悬浮窗中的快捷按钮预设。"""
    try:
        entry = dock_store.save_preset(
            _home(), label=label, prompt=prompt, icon=icon, needs_target=needs_target, preset_id=preset_id
        )
    except Exception as exc:
        return CallToolResult(
            content=[TextContent(type="text", text=_jdump({"ok": False, "error": str(exc)}))],
            isError=True,
        )
    state = _build_state_payload()
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump({"ok": True, "preset": entry}))],
        structuredContent=state,
    )


@mcp.tool(meta={"ui": {"visibility": ["app"]}})
async def bili_dock_delete_preset(preset_id: str) -> CallToolResult:
    """删除控制面板/悬浮窗中的指定快捷按钮预设。"""
    ok = dock_store.delete_preset(_home(), preset_id)
    state = _build_state_payload()
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump({"ok": ok, "preset_id": preset_id}))],
        structuredContent=state,
    )


@mcp.tool()
async def bili_dock_report(
    title: str,
    summary: str,
    task_id: str = "",
    bvid: str = "",
    links: list[dict[str, str]] | None = None,
    items: list[dict[str, Any]] | None = None,
    radar: dict[str, Any] | None = None,
    note_path: str = "",
    image_path: str = "",
) -> str:
    """把 Agent 执行完成的结果卡片回传到 Cat Bili 悬浮窗与侧边栏。支持结构化 items 视频卡片与 maimai 风格多维 radar 雷达图（自动按分数变色，>=90 显示流光彩虹）。"""
    entry = dock_store.add_result(
        _home(),
        title=title,
        summary=summary,
        task_id=task_id,
        bvid=bvid,
        links=links,
        items=items,
        radar=radar,
        note_path=note_path,
        image_path=image_path,
    )
    return _jdump({"ok": True, "result": entry})


@mcp.tool(meta={"ui": {"visibility": ["app", "model"]}})
async def bili_user_config() -> CallToolResult:
    """读取用户的本地看片偏好配置（默认看片条数、兴趣主题池、自定义关键词、娱乐占比）、已绑定收藏夹别名表，以及已看去重历史。"""
    home = _home()
    cfg = dock_store.load_config(home)
    watched = dock_store.load_watched(home)
    payload = {
        "ok": True,
        "config": cfg,
        "watchedCount": len(watched),
        "recentWatchedBvids": [w["bvid"] for w in watched[:100] if w.get("bvid")],
    }
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump(payload))],
        structuredContent=_build_state_payload(),
    )


@mcp.tool(meta={"ui": {"visibility": ["app", "model"]}})
async def bili_config_save(
    watch_count: int | None = None,
    entertainment_ratio: float | None = None,
    topics: list[dict[str, Any]] | None = None,
    custom_keywords: list[str] | str | None = None,
    extra_note: str | None = None,
) -> CallToolResult:
    """保存用户的看片偏好配置（默认条数、兴趣主题开关与关键词、自定义关注词、娱乐比例与长期备注）。"""
    patch: dict[str, Any] = {}
    if watch_count is not None:
        patch["watchCount"] = watch_count
    if entertainment_ratio is not None:
        patch["entertainmentRatio"] = entertainment_ratio
    if topics is not None:
        patch["topics"] = topics
    if custom_keywords is not None:
        patch["customKeywords"] = custom_keywords
    if extra_note is not None:
        patch["extraNote"] = extra_note
    cfg = dock_store.save_config(_home(), patch)
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump({"ok": True, "config": cfg}))],
        structuredContent=_build_state_payload(),
    )


@mcp.tool(meta={"ui": {"visibility": ["app", "model"]}})
async def bili_fav_config_save(
    alias: str,
    url_or_id: str,
    note: str = "",
    is_default: bool = False,
    fav_id: str = "",
) -> CallToolResult:
    """在本地配置中绑定或更新一个收藏夹别名（支持直接粘贴 B站收藏夹链接或纯数字 media_id），让 Agent 能听懂主人说的收藏夹名。"""
    try:
        entry = dock_store.upsert_favorite(
            _home(), alias=alias, raw_url_or_id=url_or_id, note=note, is_default=is_default, fav_id=fav_id
        )
    except Exception as exc:
        return CallToolResult(
            content=[TextContent(type="text", text=_jdump({"ok": False, "error": str(exc)}))],
            isError=True,
        )
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump({"ok": True, "favorite": entry}))],
        structuredContent=_build_state_payload(),
    )


@mcp.tool(meta={"ui": {"visibility": ["app", "model"]}})
async def bili_fav_config_delete(fav_id_or_media_id: str) -> CallToolResult:
    """从本地收藏夹别名表中删除指定条目。"""
    ok = dock_store.delete_favorite(_home(), fav_id_or_media_id)
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump({"ok": ok}))],
        structuredContent=_build_state_payload(),
    )


@mcp.tool(meta={"ui": {"visibility": ["app", "model"]}})
async def bili_fav_config_import_mine() -> CallToolResult:
    """一键从当前已登录的 B站账号拉取全部收藏夹并导入到本地别名配置表中。"""
    cred, cred_raw, err = _require_cred()
    if err or not cred or not cred_raw:
        return CallToolResult(
            content=[TextContent(type="text", text=_jdump(err or {"ok": False, "error": "请先扫码登录 B站"}))],
            structuredContent=_build_state_payload(),
        )
    uid = int(cred_raw.get("dedeuserid") or 0)
    if uid <= 0:
        return CallToolResult(
            content=[TextContent(type="text", text=_jdump({"ok": False, "error": "凭证中缺少 UID，请重新扫码登录"}))],
            structuredContent=_build_state_payload(),
        )
    try:
        data = await favorite_list.get_video_favorite_list(uid=uid, credential=cred)
    except Exception as exc:
        return CallToolResult(
            content=[TextContent(type="text", text=_jdump({"ok": False, "error": f"拉取收藏夹失败：{exc}"}))],
            structuredContent=_build_state_payload(),
        )
    imported = 0
    existing = dock_store.load_config(_home()).get("favorites") or []
    has_default = any(f.get("isDefault") for f in existing)
    for idx, f in enumerate((data or {}).get("list") or []):
        fid = str(f.get("id") or "").strip()
        title = str(f.get("title") or "").strip()
        cnt = int(f.get("media_count") or 0)
        if not fid or not title:
            continue
        dock_store.upsert_favorite(
            _home(),
            alias=title,
            raw_url_or_id=fid,
            note=f"共 {cnt} 个视频",
            is_default=(not has_default and idx == 0),
        )
        imported += 1
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump({"ok": True, "imported": imported}))],
        structuredContent=_build_state_payload(),
    )


@mcp.tool()
async def bili_watched_mark(videos: list[dict[str, str]]) -> str:
    """记录已看过/已推荐过的视频（[{bvid, title}, ...]）到本地去重表，下次「去找视频看」自动跳过不重复推荐。"""
    added = dock_store.mark_watched(_home(), videos)
    total = len(dock_store.load_watched(_home()))
    return _jdump({"ok": True, "added": added, "total_watched": total})


@mcp.tool(meta={"ui": {"visibility": ["app", "model"]}})
async def bili_watched_clear() -> CallToolResult:
    """清空本地已看去重历史记录。"""
    cleared = dock_store.clear_watched(_home())
    return CallToolResult(
        content=[TextContent(type="text", text=_jdump({"ok": True, "cleared": cleared}))],
        structuredContent=_build_state_payload(),
    )


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
