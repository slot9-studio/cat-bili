"""Credential management and QR login helpers for cat-bili."""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
GEN_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate?source=main-fe-header"
POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll?source=main-fe-header&qrcode_key="
SPI_URL = "https://api.bilibili.com/x/frontend/finger/spi"


def cat_bili_home() -> Path:
    env = os.environ.get("CAT_BILI_HOME", "").strip()
    if env:
        return Path(env)
    # Keep hooks and standalone dock in sync with plugin mcp_config.json if CAT_BILI_HOME is configured there
    roots: list[Path] = []
    pr = os.environ.get("PLUGIN_ROOT", "").strip()
    if pr:
        roots.append(Path(pr))
    roots.append(Path(__file__).resolve().parents[1])
    for root in roots:
        cfg = root / "mcp_config.json"
        if cfg.exists():
            try:
                parsed = json.loads(cfg.read_text(encoding="utf-8"))
                srv = (parsed.get("mcpServers") or {}).get("cat-bili") or {}
                cfg_home = str((srv.get("env") or {}).get("CAT_BILI_HOME") or "").strip()
                if cfg_home and not cfg_home.startswith(("/OPTIONAL", "${")):
                    return Path(cfg_home)
            except Exception:
                pass
    pdata = os.environ.get("PLUGIN_DATA", "").strip()
    if pdata:
        return Path(pdata)
    return Path.home() / ".gemini" / "cat-bili"


def cred_file(home: Path | None = None) -> Path:
    return (home or cat_bili_home()) / "bili_credential.json"


@dataclass
class CredLoadResult:
    ok: bool
    code: str
    path: Path
    data: dict[str, str] | None = None
    detail: str = ""
    missing: list[str] | None = None

    def error_dict(self) -> dict[str, Any]:
        msgs = {
            "no-file": "未找到 B站登录凭证，请先调用 bili_login 生成二维码让用户扫码登录。",
            "unreadable": "凭证文件存在但无法读取，请检查文件权限后重试。",
            "bad-json": "凭证文件不是合法 JSON，请重新调用 bili_login 扫码覆盖。",
            "missing-keys": f"凭证文件缺少必要字段：{self.missing or []}",
        }
        return {
            "ok": False,
            "stage": "credential",
            "code": self.code,
            "path": str(self.path),
            "error": msgs.get(self.code, "凭证读取失败"),
        }


def read_cred_raw(home: Path | None = None) -> CredLoadResult:
    path = cred_file(home)
    if not path.exists():
        return CredLoadResult(ok=False, code="no-file", path=path)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return CredLoadResult(ok=False, code="unreadable", path=path, detail=type(exc).__name__)
    try:
        parsed = json.loads(raw)
    except ValueError:
        return CredLoadResult(ok=False, code="bad-json", path=path)
    if not isinstance(parsed, dict):
        return CredLoadResult(ok=False, code="bad-json", path=path)
    missing = [k for k in ("sessdata", "bili_jct") if not isinstance(parsed.get(k), str) or not parsed[k]]
    if missing:
        return CredLoadResult(ok=False, code="missing-keys", path=path, missing=missing)
    cleaned = {
        "sessdata": str(parsed.get("sessdata", "")),
        "bili_jct": str(parsed.get("bili_jct", "")),
        "buvid3": str(parsed.get("buvid3") or ""),
        "dedeuserid": str(parsed.get("dedeuserid") or ""),
    }
    return CredLoadResult(ok=True, code="ok", path=path, data=cleaned)


def to_bilibili_credential(home: Path | None = None):
    from bilibili_api import Credential

    res = read_cred_raw(home)
    if not res.ok or not res.data:
        return None, res
    c = res.data
    return Credential(
        sessdata=c["sessdata"],
        bili_jct=c["bili_jct"],
        buvid3=c["buvid3"],
        dedeuserid=c["dedeuserid"],
    ), res


def headers_with_cred(cred: dict[str, str], referer: str = "https://www.bilibili.com/") -> dict[str, str]:
    parts = [f"SESSDATA={cred['sessdata']}", f"bili_jct={cred['bili_jct']}"]
    if cred.get("buvid3"):
        parts.append(f"buvid3={cred['buvid3']}")
    if cred.get("dedeuserid"):
        parts.append(f"DedeUserID={cred['dedeuserid']}")
    return {
        "User-Agent": UA,
        "Referer": referer,
        "Cookie": "; ".join(parts),
    }


def _win_no_window() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _current_user_sid() -> str | None:
    if os.name != "nt":
        return None
    try:
        whoami = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "whoami.exe"
        proc = subprocess.run(
            [str(whoami), "/user", "/fo", "csv", "/nh"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            **_win_no_window(),
        )
        m = re.search(r'"(S-1-[\d-]+)"', proc.stdout or "")
        return m.group(1) if m else None
    except Exception:
        return None


def harden_perms(path: Path) -> bool:
    try:
        if os.name == "nt":
            sid = _current_user_sid()
            if sid:
                who = f"*{sid}"
            else:
                domain = os.environ.get("USERDOMAIN", "")
                user = os.environ.get("USERNAME", "")
                who = f"{domain}\\{user}" if domain else user
            subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"{who}:F"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
                **_win_no_window(),
            )
            try:
                path.read_text(encoding="utf-8")
                return True
            except OSError:
                subprocess.run(
                    ["icacls", str(path), "/reset"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=5,
                    **_win_no_window(),
                )
                return False
        os.chmod(path, 0o600)
        return True
    except Exception:
        return False


def save_credential(cred: dict[str, Any], home: Path | None = None) -> Path:
    path = cred_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "sessdata": str(cred.get("sessdata") or ""),
        "bili_jct": str(cred.get("bili_jct") or ""),
        "buvid3": str(cred.get("buvid3") or ""),
        "dedeuserid": str(cred.get("dedeuserid") or ""),
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    harden_perms(path)
    return path


def _pick_cookies(set_cookies: list[str]) -> dict[str, str]:
    want = {"SESSDATA": "sessdata", "bili_jct": "bili_jct", "DedeUserID": "dedeuserid", "buvid3": "buvid3"}
    jar: dict[str, str] = {}
    for raw in set_cookies:
        first = str(raw).split(";", 1)[0]
        if "=" not in first:
            continue
        k, v = first.split("=", 1)
        k, v = k.strip(), v.strip()
        if k in want and v:
            jar[want[k]] = v
    return jar


def render_qr_png(url: str, out_path: Path) -> Path | None:
    try:
        import qrcode

        out_path.parent.mkdir(parents=True, exist_ok=True)
        img = qrcode.make(url)
        tmp = out_path.with_name(out_path.name + ".tmp")
        img.save(tmp, format="PNG")
        os.replace(tmp, out_path)
        return out_path
    except Exception:
        return None


def render_qr_ascii(url: str) -> str:
    try:
        import io
        import qrcode

        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.make(fit=True)
        buf = io.StringIO()
        qr.print_ascii(out=buf, invert=True)
        return buf.getvalue()
    except Exception:
        return ""


async def generate_qrcode_web() -> dict[str, str]:
    import aiohttp

    async with aiohttp.ClientSession() as s:
        async with s.get(GEN_URL, headers={"User-Agent": UA}, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            data = await resp.json()
    inner = data.get("data") or {}
    key = inner.get("qrcode_key") or ""
    url = inner.get("url") or ""
    if not key or not url:
        raise RuntimeError(f"生成二维码失败：{data.get('message') or '缺少 qrcode_key'}")
    return {"qrcode_key": key, "url": url}


async def poll_qrcode_web(qrcode_key: str) -> dict[str, Any]:
    import aiohttp
    from urllib.parse import quote

    async with aiohttp.ClientSession() as s:
        async with s.get(
            POLL_URL + quote(qrcode_key, safe=""),
            headers={"User-Agent": UA},
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            set_cookies = resp.headers.getall("Set-Cookie", [])
            try:
                body = await resp.json()
            except Exception:
                body = {}
        inner = body.get("data") or {}
        code = inner.get("code")
        if code == 0:
            jar = _pick_cookies(set_cookies)
            if not jar.get("buvid3"):
                try:
                    async with s.get(SPI_URL, headers={"User-Agent": UA}, timeout=aiohttp.ClientTimeout(total=8)) as sr:
                        sj = await sr.json()
                        b3 = (sj.get("data") or {}).get("b_3")
                        if b3:
                            jar["buvid3"] = b3
                except Exception:
                    pass
            if not jar.get("sessdata") or not jar.get("bili_jct"):
                return {"state": "unknown", "code": code, "message": "扫码成功但响应头缺少 SESSDATA 或 bili_jct"}
            return {"state": "ok", "code": 0, "credential": jar}
        state_map = {86101: "waiting", 86090: "scanned", 86038: "expired"}
        return {"state": state_map.get(code, "unknown"), "code": code, "message": inner.get("message") or body.get("message") or ""}
