"""Comment normalization and anti-canned-response style guard for cat-bili."""
from __future__ import annotations

import datetime as dt
import os
import re
from pathlib import Path
from typing import Iterable

STYLE_LEAD_RE = re.compile(
    r"^\s*(?:"
    r"这条(?:我认|我记下了|值得)|我记下了|值得一看|确实值得|不得不说|"
    r"好家伙|这个(?:必须|真的要)|强烈推荐|感谢分享|学到了|受教了|"
    r"作为一个|总之|综上"
    r")"
)


def normalize_mention(text: str) -> str:
    """B站 @昵称 不能带空格，否则不会触发通知。"""
    return re.sub(r"@\s+", "@", text or "")


def bigrams(s: str) -> set[str]:
    t = re.sub(r"[^\w\u4e00-\u9fff]", "", "".join(ch for ch in str(s or "") if not ch.isspace()))
    if len(t) < 2:
        return set(t)
    return {t[i : i + 2] for i in range(len(t) - 1)}


def bigram_similarity(a: str, b: str) -> float:
    x, y = bigrams(a), bigrams(b)
    if not x or not y:
        return 0.0
    return len(x & y) / max(1, len(x | y))


def ledger_path(home: Path) -> Path:
    return home / "comments.md"


def ledger_recent(home: Path, n: int = 30) -> list[str]:
    p = ledger_path(home)
    if not p.exists():
        return []
    out: list[str] = []
    try:
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s.startswith("- "):
                continue
            body = s.split("·", 1)[1].strip() if "·" in s else s[2:].strip()
            if body:
                out.append(body)
    except OSError:
        return []
    return out[-max(1, n) :]


def ledger_append(home: Path, text: str, bvid: str, rpid: int | str | None = None) -> None:
    try:
        p = ledger_path(home)
        p.parent.mkdir(parents=True, exist_ok=True)
        now_s = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        clean = " ".join(str(text).split())
        with open(p, "a", encoding="utf-8", newline="\n") as f:
            f.write(f"- {now_s} {bvid} rpid={rpid or 0} · {clean}\n")
    except OSError:
        pass


def check_comment_style(
    home: Path,
    text: str,
    hot_comments: Iterable[str] = (),
) -> str:
    """Return empty string if ok, otherwise reason why the reply was blocked."""
    if os.environ.get("BILI_STYLE_OFF", "").lower() in ("1", "true", "yes"):
        return ""
    body = " ".join(str(text or "").split())
    if not body:
        return "评论是空的。"
    m = STYLE_LEAD_RE.match(body)
    if m:
        return (
            f"开头「{m.group(0).strip()}」属于套话八股。请直接说视频里的具体观察与细节，不要用客套开头。"
        )
    for old in ledger_recent(home, 30):
        s = bigram_similarity(body, old)
        if s >= 0.55:
            return f"这句和近期已发过的「{old[:18]}…」高度相似（{s:.2f}），请换个观察角度。"
    for other in hot_comments:
        clean_other = " ".join(str(other or "").split())
        if not clean_other:
            continue
        s = bigram_similarity(body, clean_other)
        if s >= 0.50:
            return f"评论区已有高度相近的高赞评论（{s:.2f}）：{clean_other[:24]}… 请避免撞车。"
    return ""
