"""Shared local queue, presets, results feed, and notes index for Cat Bili Dock & Side Pane."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import secrets
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

DEFAULT_PRESETS: list[dict[str, Any]] = [
    {
        "id": "discover",
        "icon": "🔍",
        "label": "去找视频看",
        "prompt": (
            "按「逛 B站精选 SOP」帮我找视频看：先读 bili_user_config 获取我的默认条数（默认 10 条）、兴趣主题、自定义关键词和已看去重历史；"
            "多路组合搜索（最新/高播）+ 首页推荐 + 热门娱乐，过滤已看过视频后挑出目标条数（按硬核干货/AI资讯 + 轻松娱乐配比），"
            "逐条真正用字幕/热评/高能弹幕或故事板看进去（绝不看标题瞎猜），输出标准化《逛 B站精选日报》，"
            "把看过的 BV 号记入已看历史（bili_watched_mark），并调用 bili_dock_report 把带直达链接的卡片回传到悬浮窗。"
        ),
        "needsTarget": False,
        "builtin": True,
    },
    {
        "id": "digest",
        "icon": "⚡",
        "label": "一键速读+笔记",
        "prompt": "请调用 bili_digest(save_note=True) 一键速读目标视频，按标准速读模板输出核心结论、带 [MM:SS](url) 锚点的要点、热评勘误与高能弹幕时刻，并调用 bili_dock_report 把结论和笔记路径回传到悬浮窗。",
        "needsTarget": True,
        "builtin": True,
    },
    {
        "id": "keyframes",
        "icon": "🖼️",
        "label": "抓 PPT/代码关键帧",
        "prompt": "请调用 bili_keyframes 自动跳过静态画面，提取目标视频的画面变化关键帧（PPT/代码/演示转场），用 read_file 查看接触表并按逐帧编号提炼要点，最后调用 bili_dock_report 回传到悬浮窗。",
        "needsTarget": True,
        "builtin": True,
    },
    {
        "id": "fav_audit",
        "icon": "🧹",
        "label": "体检吃灰收藏夹",
        "prompt": "请先读取 bili_user_config 查看我配置的收藏夹（若有目标别名或默认收藏夹直接使用，否则列举 bili_fav_folders），调用 bili_fav_audit 检查已失效视频、自上次快照以来的新收藏与 UP/时长分布，按标准体检报告格式输出并调用 bili_dock_report 回传到悬浮窗。",
        "needsTarget": False,
        "builtin": True,
    },
    {
        "id": "up_report",
        "icon": "📊",
        "label": "UP 主雷达画像",
        "prompt": "请调用 bili_up_report(custom_axes=...) 为目标 UP 主生成 maimai 风格多维雷达画像（除默认 6 维外，可按该 UP 特色临时追加如「东方属性」「AI属性」「整活属性」等自定义维度），分析数据表现与爆款 Top 5，并调用 bili_dock_report(..., radar=..., image_path=..., items=...) 把雷达图与代表作卡片回传到面板。",
        "needsTarget": True,
        "builtin": True,
    },
    {
        "id": "series_search",
        "icon": "🔎",
        "label": "多 P 课程搜知识点",
        "prompt": "请调用 bili_series_search 梳理该多 P 视频的章节结构，并按我附带的关键词定位知识点所在的分 P 与 [MM:SS] 时间戳，按标准课程定位模板输出并调用 bili_dock_report 回传到悬浮窗。",
        "needsTarget": True,
        "builtin": True,
    },
]

DEFAULT_CONFIG: dict[str, Any] = {
    "watchCount": 10,
    "entertainmentRatio": 0.3,
    "topics": [
        {
            "id": "ai_tools",
            "name": "Gemini / Antigravity / AI工具与插件",
            "keywords": ["Gemini", "Antigravity", "Gemini CLI", "AI Agent", "MCP插件", "大肥鱼"],
            "enabled": True,
        },
        {
            "id": "ai_news",
            "name": "AI 前沿资讯与大赛",
            "keywords": ["AI新闻", "AI晚报", "AI十项全能", "大模型评测"],
            "enabled": True,
        },
        {
            "id": "fun_share",
            "name": "轻松娱乐 & 分享视频",
            "keywords": ["热门精选", "搞笑", "猫猫视频"],
            "enabled": True,
        },
    ],
    "customKeywords": [],
    "extraNote": "",
    "favorites": [],
}

MAX_QUEUE_ITEMS = 80
MAX_RESULT_ITEMS = 60
MAX_WATCHED_ITEMS = 300
_FAV_ID_RE = re.compile(r"(?:[?&](?:fid|media_id)=|/ml)(\d{4,16})", re.IGNORECASE)


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def dock_dir(home: Path) -> Path:
    d = home / "dock"
    d.mkdir(parents=True, exist_ok=True)
    return d


def notes_dir(home: Path) -> Path:
    d = home / "notes"
    d.mkdir(parents=True, exist_ok=True)
    return d


def snapshots_dir(home: Path) -> Path:
    d = home / "snapshots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_json_list(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.stem + "_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------

def load_presets(home: Path) -> list[dict[str, Any]]:
    path = dock_dir(home) / "presets.json"
    items = _read_json_list(path)
    if not items:
        return [dict(p) for p in DEFAULT_PRESETS]
    return items


def save_preset(
    home: Path,
    label: str,
    prompt: str,
    icon: str = "✨",
    needs_target: bool = False,
    preset_id: str = "",
) -> dict[str, Any]:
    clean_label = str(label or "").strip()[:36]
    clean_prompt = str(prompt or "").strip()[:1000]
    if not clean_label or not clean_prompt:
        raise ValueError("预设名称和指令内容不能为空")
    items = load_presets(home)
    pid = str(preset_id or "").strip() or f"custom_{secrets.token_hex(4)}"
    entry = {
        "id": pid,
        "icon": str(icon or "✨").strip()[:4] or "✨",
        "label": clean_label,
        "prompt": clean_prompt,
        "needsTarget": bool(needs_target),
        "builtin": False,
    }
    replaced = False
    for idx, it in enumerate(items):
        if it.get("id") == pid:
            entry["builtin"] = bool(it.get("builtin", False))
            items[idx] = entry
            replaced = True
            break
    if not replaced:
        items.append(entry)
    _atomic_write_json(dock_dir(home) / "presets.json", items)
    return entry


def delete_preset(home: Path, preset_id: str) -> bool:
    pid = str(preset_id or "").strip()
    items = load_presets(home)
    kept = [it for it in items if it.get("id") != pid]
    if len(kept) == len(items):
        return False
    _atomic_write_json(dock_dir(home) / "presets.json", kept)
    return True


# ---------------------------------------------------------------------------
# Task Queue (shared between Floating Dock, Side Pane, and PreInvocation Hook)
# ---------------------------------------------------------------------------

def load_queue(home: Path) -> list[dict[str, Any]]:
    return _read_json_list(dock_dir(home) / "queue.json")


def enqueue_task(
    home: Path,
    title: str,
    prompt: str,
    target: str = "",
    source: str = "floating_dock",
    note: str = "",
) -> dict[str, Any]:
    clean_prompt = str(prompt or "").strip()[:2000]
    if not clean_prompt:
        raise ValueError("任务指令不能为空")
    clean_title = str(title or "").strip()[:80] or clean_prompt[:32]
    clean_target = str(target or "").strip()[:400]
    clean_note = str(note or "").strip()[:600]
    item = {
        "id": f"task_{secrets.token_hex(4)}",
        "title": clean_title,
        "prompt": clean_prompt,
        "target": clean_target,
        "note": clean_note,
        "source": str(source or "floating_dock"),
        "status": "pending",
        "createdAt": _now_iso(),
        "dispatchedAt": "",
        "doneAt": "",
    }
    items = load_queue(home)
    items.insert(0, item)
    items = items[:MAX_QUEUE_ITEMS]
    _atomic_write_json(dock_dir(home) / "queue.json", items)
    return item


def update_task(
    home: Path,
    task_id: str,
    *,
    target: str | None = None,
    note: str | None = None,
    prompt: str | None = None,
) -> dict[str, Any] | None:
    """Edit a pending task in-place (e.g. adding this-run watch keywords/preferences)."""
    tid = str(task_id or "").strip()
    path = dock_dir(home) / "queue.json"
    items = _read_json_list(path)
    updated: dict[str, Any] | None = None
    for it in items:
        if it.get("id") == tid and it.get("status") == "pending":
            if target is not None:
                it["target"] = str(target).strip()[:400]
            if note is not None:
                it["note"] = str(note).strip()[:600]
            if prompt is not None and str(prompt).strip():
                it["prompt"] = str(prompt).strip()[:2000]
            it["updatedAt"] = _now_iso()
            updated = dict(it)
            break
    if updated is not None:
        _atomic_write_json(path, items)
    return updated


def cancel_task(home: Path, task_id: str) -> bool:
    tid = str(task_id or "").strip()
    items = load_queue(home)
    changed = False
    for it in items:
        if it.get("id") == tid and it.get("status") == "pending":
            it["status"] = "cancelled"
            it["doneAt"] = _now_iso()
            changed = True
            break
    if changed:
        _atomic_write_json(dock_dir(home) / "queue.json", items)
    return changed


def pop_pending_tasks(home: Path, conversation_id: str = "") -> list[dict[str, Any]]:
    """Atomically mark all pending tasks as dispatched and return them oldest-first."""
    path = dock_dir(home) / "queue.json"
    items = _read_json_list(path)
    pending: list[dict[str, Any]] = []
    now = _now_iso()
    for it in items:
        if it.get("status") == "pending":
            it["status"] = "dispatched"
            it["dispatchedAt"] = now
            if conversation_id:
                it["conversationId"] = conversation_id
            pending.append(dict(it))
    if pending:
        _atomic_write_json(path, items)
    pending.reverse()
    return pending


def mark_task_done(home: Path, task_id: str) -> bool:
    tid = str(task_id or "").strip()
    if not tid:
        return False
    path = dock_dir(home) / "queue.json"
    items = _read_json_list(path)
    changed = False
    for it in items:
        if it.get("id") == tid:
            it["status"] = "done"
            it["doneAt"] = _now_iso()
            changed = True
            break
    if changed:
        _atomic_write_json(path, items)
    return changed


def clear_finished_tasks(home: Path) -> int:
    """Remove done and cancelled items from queue.json, keeping pending/dispatched ones."""
    path = dock_dir(home) / "queue.json"
    items = _read_json_list(path)
    kept = [it for it in items if it.get("status") in ("pending", "dispatched")]
    removed = len(items) - len(kept)
    if removed > 0:
        _atomic_write_json(path, kept)
    return removed


# ---------------------------------------------------------------------------
# Feedback Results & Notes
# ---------------------------------------------------------------------------

def load_results(home: Path) -> list[dict[str, Any]]:
    return _read_json_list(dock_dir(home) / "results.json")


def _first_nonempty(d: dict[str, Any], keys: tuple[str, ...]) -> str:
    for k in keys:
        v = d.get(k)
        if v is not None:
            s = str(v).strip()
            if s:
                return s
    return ""


def _normalize_result_item(it: dict[str, Any]) -> dict[str, str] | None:
    """Normalize structured feedback card item with forgiving field aliases for DIY callers."""
    it_title = _first_nonempty(it, ("title", "name"))[:120]
    it_bvid = _first_nonempty(it, ("bvid",))[:24]
    it_url = _first_nonempty(it, ("url", "link"))
    if it_url and not it_url.startswith(("http://", "https://")):
        it_url = ""
    if not it_bvid and it_url:
        m = re.search(r"\b(BV[0-9A-Za-z]{10})\b", it_url)
        if m:
            it_bvid = m.group(1)
    if not it_url and it_bvid and re.fullmatch(r"BV[0-9A-Za-z]{10}", it_bvid):
        it_url = f"https://www.bilibili.com/video/{it_bvid}"
    if not it_title and not it_url:
        return None

    author = _first_nonempty(it, ("author", "upper", "uploader", "owner", "up"))[:40]
    duration = _first_nonempty(it, ("duration", "length", "time"))[:20]
    stat = _first_nonempty(it, ("stat", "stats", "metrics"))[:96]
    meta = _first_nonempty(it, ("meta",))[:96]
    if meta and not stat:
        stat = meta
        if duration and duration in meta:
            duration = ""
        if author and author in meta:
            author = ""

    tag = _first_nonempty(it, ("tag", "badge", "label", "category"))[:24]
    raw_highlight = _first_nonempty(it, ("highlight",))
    raw_summary = _first_nonempty(it, ("summary", "reason", "desc", "description"))
    raw_extra = _first_nonempty(it, ("extra", "note", "detail"))

    if raw_highlight and raw_summary and raw_summary != raw_highlight:
        highlight = raw_highlight[:360]
        extra = (raw_extra or raw_summary)[:240]
    else:
        highlight = (raw_highlight or raw_summary)[:360]
        extra = raw_extra[:240]

    return {
        "title": it_title or it_url,
        "author": author,
        "duration": duration,
        "stat": stat,
        "tag": tag,
        "highlight": highlight,
        "extra": extra,
        "url": it_url,
        "bvid": it_bvid,
    }


def add_result(
    home: Path,
    title: str,
    summary: str,
    *,
    task_id: str = "",
    bvid: str = "",
    links: list[dict[str, str]] | None = None,
    items: list[dict[str, Any]] | None = None,
    radar: dict[str, Any] | None = None,
    note_path: str = "",
    image_path: str = "",
) -> dict[str, Any]:
    clean_links: list[dict[str, str]] = []
    for lk in links or []:
        if isinstance(lk, dict):
            url = str(lk.get("url") or "").strip()
            lbl = str(lk.get("label") or url).strip()[:80]
            if url.startswith(("http://", "https://")):
                clean_links.append({"label": lbl, "url": url})
    clean_items: list[dict[str, str]] = []
    for it in (items or [])[:30]:
        if not isinstance(it, dict):
            continue
        norm = _normalize_result_item(it)
        if norm:
            clean_items.append(norm)
    clean_radar: dict[str, Any] | None = None
    if isinstance(radar, dict) and isinstance(radar.get("axes"), list) and len(radar["axes"]) >= 3:
        clean_axes = []
        for ax in radar["axes"][:14]:
            if isinstance(ax, dict) and str(ax.get("name") or "").strip():
                try:
                    sc = int(round(max(0.0, min(300.0, float(ax.get("score") or 0)))))
                except (TypeError, ValueError):
                    sc = 0
                clean_axes.append({
                    "name": str(ax["name"]).strip()[:14],
                    "score": sc,
                    "custom": bool(ax.get("custom", False)),
                })
        if len(clean_axes) >= 3:
            try:
                ov = round(float(radar.get("overall") or 0.0), 2)
            except (TypeError, ValueError):
                ov = 0.0
            clean_radar = {
                "overall": ov,
                "ratingLabel": str(radar.get("ratingLabel") or "拟合定数")[:16],
                "tier": str(radar.get("tier") or "crimson")[:16],
                "grade": str(radar.get("grade") or "")[:8],
                "tierLabel": str(radar.get("tierLabel") or "")[:16],
                "fill": str(radar.get("fill") or "#D9534F")[:16],
                "stroke": str(radar.get("stroke") or "#FF6B5B")[:16],
                "badgeColor": str(radar.get("badgeColor") or "#FDE68A")[:16],
                "title": str(radar.get("title") or "")[:40],
                "subtitle": str(radar.get("subtitle") or "")[:48],
                "axes": clean_axes,
            }
    entry = {
        "id": f"res_{secrets.token_hex(4)}",
        "taskId": str(task_id or "").strip(),
        "title": str(title or "Cat Bili 反馈").strip()[:120],
        "summary": str(summary or "").strip()[:3000],
        "bvid": str(bvid or "").strip()[:24],
        "links": clean_links[:12],
        "items": clean_items,
        "radar": clean_radar,
        "notePath": str(note_path or "").strip(),
        "imagePath": str(image_path or "").strip(),
        "createdAt": _now_iso(),
    }
    items = load_results(home)
    items.insert(0, entry)
    items = items[:MAX_RESULT_ITEMS]
    _atomic_write_json(dock_dir(home) / "results.json", items)
    if entry["taskId"]:
        mark_task_done(home, entry["taskId"])
    return entry


def list_notes(home: Path, limit: int = 20) -> list[dict[str, Any]]:
    nd = notes_dir(home)
    files = sorted(nd.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)[: max(1, limit)]
    out: list[dict[str, Any]] = []
    for p in files:
        try:
            st = p.stat()
            first_line = ""
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    s = line.strip().lstrip("#").strip()
                    if s:
                        first_line = s[:90]
                        break
            out.append({
                "name": p.name,
                "title": first_line or p.stem,
                "path": str(p),
                "kb": round(st.st_size / 1024, 1),
                "mtime": dt.datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds"),
            })
        except OSError:
            continue
    return out


# ---------------------------------------------------------------------------
# User Watch Profile, Configured Favorites & Watched Dedupe History
# ---------------------------------------------------------------------------

def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def extract_fav_media_id(raw: str) -> str:
    """Extract Bilibili favorite media_id (fid) from a URL or plain numeric ID."""
    s = str(raw or "").strip()
    if not s:
        return ""
    if re.fullmatch(r"\d{4,16}", s):
        return s
    m = _FAV_ID_RE.search(s)
    if m:
        return m.group(1)
    if "://" in s or "?" in s:
        try:
            u = urlparse(s if "://" in s else "https://" + s)
            qs = parse_qs(u.query)
            for k in ("fid", "media_id"):
                if qs.get(k) and re.fullmatch(r"\d{4,16}", qs[k][0].strip()):
                    return qs[k][0].strip()
        except Exception:
            pass
    return ""


def _parse_keyword_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        parts = [str(x).strip() for x in raw]
    else:
        parts = re.split(r"[,，、;\n]+", str(raw or ""))
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        c = p.strip()[:40]
        if c and c.lower() not in seen:
            seen.add(c.lower())
            out.append(c)
    return out[:40]


def load_config(home: Path) -> dict[str, Any]:
    path = dock_dir(home) / "config.json"
    saved = _read_json_dict(path)
    cfg = {
        "watchCount": max(1, min(30, int(saved.get("watchCount") or DEFAULT_CONFIG["watchCount"]))),
        "entertainmentRatio": max(0.0, min(1.0, float(saved.get("entertainmentRatio", DEFAULT_CONFIG["entertainmentRatio"])))),
        "topics": saved.get("topics") if isinstance(saved.get("topics"), list) and saved.get("topics") else [dict(t) for t in DEFAULT_CONFIG["topics"]],
        "customKeywords": _parse_keyword_list(saved.get("customKeywords") or []),
        "extraNote": str(saved.get("extraNote") or "").strip()[:500],
        "favorites": saved.get("favorites") if isinstance(saved.get("favorites"), list) else [],
    }
    return cfg


def save_config(home: Path, patch: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config(home)
    if "watchCount" in patch and patch["watchCount"] is not None:
        cfg["watchCount"] = max(1, min(30, int(patch["watchCount"])))
    if "entertainmentRatio" in patch and patch["entertainmentRatio"] is not None:
        cfg["entertainmentRatio"] = round(max(0.0, min(1.0, float(patch["entertainmentRatio"]))), 2)
    if "topics" in patch and isinstance(patch["topics"], list):
        clean_topics: list[dict[str, Any]] = []
        for idx, t in enumerate(patch["topics"][:12]):
            if not isinstance(t, dict):
                continue
            name = str(t.get("name") or "").strip()[:48]
            kws = _parse_keyword_list(t.get("keywords") or [])
            if not name:
                continue
            clean_topics.append({
                "id": str(t.get("id") or f"topic_{idx + 1}").strip()[:32],
                "name": name,
                "keywords": kws,
                "enabled": bool(t.get("enabled", True)),
            })
        if clean_topics:
            cfg["topics"] = clean_topics
    if "customKeywords" in patch and patch["customKeywords"] is not None:
        cfg["customKeywords"] = _parse_keyword_list(patch["customKeywords"])
    if "extraNote" in patch and patch["extraNote"] is not None:
        cfg["extraNote"] = str(patch["extraNote"]).strip()[:500]
    if "favorites" in patch and isinstance(patch["favorites"], list):
        cfg["favorites"] = patch["favorites"][:40]
    _atomic_write_json(dock_dir(home) / "config.json", cfg)
    return cfg


def upsert_favorite(
    home: Path,
    alias: str,
    raw_url_or_id: str,
    *,
    note: str = "",
    is_default: bool = False,
    fav_id: str = "",
) -> dict[str, Any]:
    media_id = extract_fav_media_id(raw_url_or_id)
    if not media_id:
        raise ValueError("无法识别收藏夹 ID，请粘贴含 fid=数字 的 B站收藏夹链接或纯数字 media_id")
    clean_alias = str(alias or "").strip()[:40] or f"收藏夹 {media_id}"
    raw_s = str(raw_url_or_id or "").strip()
    url = raw_s if raw_s.startswith(("http://", "https://")) else f"https://www.bilibili.com/medialist/detail/ml{media_id}"

    cfg = load_config(home)
    favs: list[dict[str, Any]] = list(cfg.get("favorites") or [])
    fid_key = str(fav_id or "").strip() or f"fav_{media_id}"

    if is_default or not favs:
        for f in favs:
            f["isDefault"] = False
        is_default = True

    entry = {
        "id": fid_key,
        "alias": clean_alias,
        "mediaId": media_id,
        "url": url,
        "note": str(note or "").strip()[:120],
        "isDefault": bool(is_default),
    }

    replaced = False
    for idx, f in enumerate(favs):
        if f.get("id") == fid_key or f.get("mediaId") == media_id:
            favs[idx] = entry
            replaced = True
            break
    if not replaced:
        favs.append(entry)
    save_config(home, {"favorites": favs})
    return entry


def delete_favorite(home: Path, fav_id_or_media_id: str) -> bool:
    key = str(fav_id_or_media_id or "").strip()
    cfg = load_config(home)
    favs = list(cfg.get("favorites") or [])
    kept = [f for f in favs if f.get("id") != key and f.get("mediaId") != key]
    if len(kept) == len(favs):
        return False
    if kept and not any(f.get("isDefault") for f in kept):
        kept[0]["isDefault"] = True
    save_config(home, {"favorites": kept})
    return True


def resolve_favorite_media_id(home: Path, query: str) -> tuple[str, dict[str, Any] | None]:
    """Resolve media_id from URL/digits, configured alias, or default favorite when empty."""
    q = str(query or "").strip()
    cfg = load_config(home)
    favs: list[dict[str, Any]] = list(cfg.get("favorites") or [])

    if not q:
        default_fav = next((f for f in favs if f.get("isDefault")), favs[0] if favs else None)
        return (str(default_fav["mediaId"]), default_fav) if default_fav else ("", None)

    direct = extract_fav_media_id(q)
    if direct:
        matched = next((f for f in favs if str(f.get("mediaId")) == direct), None)
        return direct, matched

    q_low = q.lower()
    exact = next((f for f in favs if str(f.get("alias") or "").strip().lower() == q_low), None)
    if exact:
        return str(exact["mediaId"]), exact
    partial = next((f for f in favs if q_low in str(f.get("alias") or "").strip().lower()), None)
    if partial:
        return str(partial["mediaId"]), partial
    return "", None


def load_watched(home: Path) -> list[dict[str, Any]]:
    return _read_json_list(dock_dir(home) / "watched.json")


def mark_watched(home: Path, videos: list[dict[str, Any]]) -> int:
    items = load_watched(home)
    by_bv: dict[str, dict[str, Any]] = {str(it.get("bvid")): it for it in items if it.get("bvid")}
    now = _now_iso()
    added = 0
    for v in videos or []:
        if isinstance(v, str):
            bv, title = v.strip(), ""
        elif isinstance(v, dict):
            bv = str(v.get("bvid") or "").strip()
            title = str(v.get("title") or "").strip()[:100]
        else:
            continue
        if not bv:
            continue
        if bv not in by_bv:
            added += 1
        by_bv[bv] = {"bvid": bv, "title": title or (by_bv.get(bv) or {}).get("title", ""), "watchedAt": now}
    ordered = sorted(by_bv.values(), key=lambda x: str(x.get("watchedAt") or ""), reverse=True)[:MAX_WATCHED_ITEMS]
    _atomic_write_json(dock_dir(home) / "watched.json", ordered)
    return added


def clear_watched(home: Path) -> int:
    path = dock_dir(home) / "watched.json"
    items = _read_json_list(path)
    if items:
        _atomic_write_json(path, [])
    return len(items)


def get_full_state(home: Path) -> dict[str, Any]:
    queue = load_queue(home)
    watched = load_watched(home)
    pending_count = sum(1 for it in queue if it.get("status") == "pending")
    return {
        "home": str(home),
        "pendingCount": pending_count,
        "presets": load_presets(home),
        "queue": queue[:25],
        "results": load_results(home)[:25],
        "notes": list_notes(home, limit=15),
        "config": load_config(home),
        "watchedCount": len(watched),
        "recentWatchedBvids": [w["bvid"] for w in watched[:60] if w.get("bvid")],
    }
