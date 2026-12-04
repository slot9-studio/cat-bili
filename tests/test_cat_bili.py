"""Offline unit tests and live MCP stdio smoke verification for cat-bili."""
from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from PIL import Image

import auth
import dock_store
import style_guard
import vision


class VisionUnitTests(unittest.TestCase):
    def test_parse_video_ref(self) -> None:
        r1 = vision.parse_video_ref("BV1rpWjevEip")
        self.assertEqual(r1.bvid, "BV1rpWjevEip")
        self.assertIsNone(r1.page)

        r2 = vision.parse_video_ref("https://www.bilibili.com/video/BV1uNk1YxEJQ/?p=3&t=1m35s&vd_source=abc")
        self.assertEqual(r2.bvid, "BV1uNk1YxEJQ")
        self.assertEqual(r2.page, 3)
        self.assertEqual(r2.time_sec, 95.0)

        r3 = vision.parse_video_ref("av170001?t=42")
        self.assertEqual(r3.aid, 170001)
        self.assertEqual(r3.time_sec, 42.0)

        r4 = vision.parse_video_ref("【教程分享】 https://www.bilibili.com/video/BV1uNk1YxEJQ/?p=2&t=1m20s 快看")
        self.assertEqual(r4.bvid, "BV1uNk1YxEJQ")
        self.assertEqual(r4.page, 2)
        self.assertEqual(r4.time_sec, 80.0)

    def test_extract_b23_url(self) -> None:
        self.assertEqual(
            vision.extract_b23_url("【标题测试】 https://b23.tv/AbC123x 推荐看"),
            "https://b23.tv/AbC123x",
        )
        self.assertEqual(
            vision.extract_b23_url("b23.tv/XyZ987"),
            "https://b23.tv/XyZ987",
        )
        self.assertEqual(
            vision.extract_b23_url("http://bili2233.cn/demo_1"),
            "http://bili2233.cn/demo_1",
        )
        self.assertEqual(vision.extract_b23_url("https://example.com/abc"), "")

        import server

        self.assertTrue(server._is_allowed_short_hop("https://b23.tv/AbC123x"))
        self.assertTrue(server._is_allowed_short_hop("https://www.bilibili.com/video/BV1rpWjevEip"))
        self.assertFalse(server._is_allowed_short_hop("https://b23.tv.evil.com/abc"))
        self.assertFalse(server._is_allowed_short_hop("http://127.0.0.1:8080/secret"))

    def test_https_and_cover(self) -> None:
        self.assertEqual(vision.ensure_https("//i0.hdslb.com/a.jpg"), "https://i0.hdslb.com/a.jpg")
        self.assertEqual(vision.ensure_https("http://i0.hdslb.com/a.jpg"), "https://i0.hdslb.com/a.jpg")
        self.assertEqual(vision.cover_url("http://i0.hdslb.com/a.jpg@100w.webp", 512), "https://i0.hdslb.com/a.jpg@512w.jpg")
        self.assertNotIn("Cookie", vision.image_headers())
        self.assertEqual(
            vision.pick_cdn_url([
                "https://upos-hz-mirrorakam.akamaized.net/test.m4s",
                "https://upos-sz-mirrorcosov.bilivideo.com/test.m4s",
            ]),
            "https://upos-sz-mirrorcosov.bilivideo.com/test.m4s",
        )

    def test_snapshot_entries_scale(self) -> None:
        # 6-hour video seconds must not be misread as milliseconds
        entries = vision.snapshot_entries({"index": [0, 120, 22163]}, duration=22200)
        self.assertEqual(entries, [(0.0, 0), (120.0, 1), (22163.0, 2)])

        # Millisecond timestamps should scale by 1/1000
        ms_entries = vision.snapshot_entries({"index": [0, 5000, 120000]}, duration=130)
        self.assertEqual(ms_entries, [(0.0, 0), (5.0, 1), (120.0, 2)])

        raw_pv = struct.pack(">3H", 0, 8, 16)
        self.assertEqual(vision.parse_pvdata(raw_pv), [(0.0, 0), (8.0, 1), (16.0, 2)])

    def test_crop_and_contact_sheet(self) -> None:
        sheet = Image.new("RGB", (200, 100), (20, 40, 80))
        buf = io.BytesIO()
        sheet.save(buf, format="JPEG")
        tile0 = vision.crop_tile(buf.getvalue(), 0, 100, 100)
        tile1 = vision.crop_tile(buf.getvalue(), 1, 100, 100)
        png = vision.build_contact_sheet([(5.0, tile0), (125.0, tile1)], cols=2, cell_w=240, cell_h=135, header="BV1test")
        im = Image.open(io.BytesIO(png))
        self.assertEqual(im.format, "PNG")
        self.assertGreater(im.width, 400)
        self.assertGreater(im.height, 140)

    def test_subtitle_and_danmaku_peaks(self) -> None:
        body = [
            {"from": 1.0, "to": 2.5, "content": "大家好"},
            {"from": 3.0, "to": 5.0, "content": "今天测试"},
            {"from": 15.0, "to": 18.0, "content": "关键转折点"},
        ]
        lines = vision.format_subtitle_lines(body, with_timestamps=True)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("[00:01] 大家好 今天测试"))
        self.assertTrue(lines[1].startswith("[00:15] 关键转折点"))

        dm = [(0.0, ""), (5.0, "   "), (12.0, "高能"), (13.0, "高能"), (14.0, "哇"), (85.0, "路过")]
        res = vision.analyze_danmaku_peaks(dm, duration=120, bucket_sec=10, top_k=2)
        self.assertEqual(res["total"], 4)
        self.assertEqual(res["peaks"][0]["start_sec"], 10)
        self.assertEqual(res["peaks"][0]["count"], 3)


class AuthAndStyleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="cat_bili_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cred_states_and_atomic_save(self) -> None:
        r0 = auth.read_cred_raw(self.tmp)
        self.assertFalse(r0.ok)
        self.assertEqual(r0.code, "no-file")

        auth.cred_file(self.tmp).write_text("{bad", encoding="utf-8")
        self.assertEqual(auth.read_cred_raw(self.tmp).code, "bad-json")

        auth.cred_file(self.tmp).write_text('{"sessdata":"abc"}', encoding="utf-8")
        self.assertEqual(auth.read_cred_raw(self.tmp).code, "missing-keys")

        auth.save_credential({"sessdata": "s1", "bili_jct": "j1", "buvid3": "b1", "dedeuserid": "42"}, self.tmp)
        r_ok = auth.read_cred_raw(self.tmp)
        self.assertTrue(r_ok.ok)
        self.assertEqual(r_ok.data["dedeuserid"], "42")

    def test_cookie_picker(self) -> None:
        jar = auth._pick_cookies([
            "SESSDATA=val1; Path=/; HttpOnly",
            "bili_jct=csrf2; Domain=.bilibili.com",
            "DedeUserID=9999; Path=/",
        ])
        self.assertEqual(jar, {"sessdata": "val1", "bili_jct": "csrf2", "dedeuserid": "9999"})

    def test_style_guard(self) -> None:
        self.assertEqual(style_guard.normalize_mention("@ 小明 你好 @ 小红"), "@小明 你好 @小红")
        self.assertTrue(style_guard.check_comment_style(self.tmp, "这条我认，讲得太好了"))
        self.assertEqual(style_guard.check_comment_style(self.tmp, "03:15 那段把 ffmpeg seek 参数放到了 -i 前面，确实省了大半流量"), "")

        style_guard.ledger_append(self.tmp, "03:15 那段把 ffmpeg seek 参数放到了 -i 前面，确实省了大半流量", "BV1abc", 101)
        dup = style_guard.check_comment_style(self.tmp, "03:15 那段把 ffmpeg seek 参数放到了 -i 前面，确实省了很多流量")
        self.assertTrue(bool(dup))

        hot = style_guard.check_comment_style(self.tmp, "作者已经在置顶里补了新版链接", hot_comments=["作者已经在置顶里补了新版链接呀"])
        self.assertTrue(bool(hot))


class NewToolsAndDockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="cat_bili_dock_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _solid_jpeg(self, rgb: tuple[int, int, int], pattern: str = "solid") -> bytes:
        im = Image.new("RGB", (160, 90), rgb)
        if pattern == "split":
            for x in range(80, 160):
                for y in range(90):
                    im.putpixel((x, y), (255 - rgb[0], 255 - rgb[1], 255 - rgb[2]))
        elif pattern == "checker":
            for x in range(0, 160, 20):
                for y in range(0, 90, 20):
                    if ((x // 20) + (y // 20)) % 2 == 0:
                        for dx in range(20):
                            for dy in range(min(20, 90 - y)):
                                im.putpixel((x + dx, y + dy), (240, 240, 240))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=85)
        return buf.getvalue()

    def test_select_visual_keyframes(self) -> None:
        slide_a = self._solid_jpeg((20, 25, 40), "solid")
        slide_b = self._solid_jpeg((220, 225, 235), "split")
        slide_c = self._solid_jpeg((30, 80, 180), "checker")
        tiles = [
            (0.0, slide_a),
            (5.0, slide_a),   # static repeat -> skipped
            (10.0, slide_a),  # static repeat -> skipped
            (18.0, slide_b),  # big change -> kept
            (25.0, slide_b),  # static repeat -> skipped
            (40.0, slide_c),  # big change -> kept
        ]
        picked = vision.select_visual_keyframes(tiles, max_frames=8, threshold=14.0, min_gap_sec=3.0)
        self.assertEqual([round(p["time_sec"]) for p in picked], [0, 18, 40])

    def test_digest_markdown_and_up_analysis(self) -> None:
        self.assertEqual(vision.extract_uid("123456"), 123456)
        self.assertEqual(vision.extract_uid("https://space.bilibili.com/987654/video"), 987654)
        self.assertEqual(vision.bili_timestamp_url("BV1rpWjevEip", 75, 2), "https://www.bilibili.com/video/BV1rpWjevEip?p=2&t=75")

        md = vision.render_digest_markdown({
            "bvid": "BV1rpWjevEip",
            "page": 1,
            "title": "测试干货视频",
            "author": "测试UP",
            "duration": 300,
            "stat": {"view": 10000, "like": 500, "coin": 120, "favorite": 300, "danmaku": 80},
            "view_points": [{"from": 65, "content": "核心架构图"}],
            "danmaku": {"peaks": [{"start_sec": 120, "range": "02:00-02:10", "count": 42, "samples": ["太强了"]}]},
            "comments": {"top": [{"user": "观众A", "likes": 88, "text": "置顶有代码仓库"}]},
            "subtitle": {"text": "[00:01] 大家好"},
        })
        self.assertIn("https://www.bilibili.com/video/BV1rpWjevEip?t=65", md)
        self.assertIn("https://www.bilibili.com/video/BV1rpWjevEip?t=120", md)
        self.assertIn("置顶有代码仓库", md)

        metrics = vision.analyze_up_videos([
            {"bvid": "BV1aaaaaaaa1", "title": "Python Agent 实战第一期", "play": 50000, "comment": 200, "length": "12:30", "created": 1700500000},
            {"bvid": "BV1aaaaaaaa2", "title": "Python Agent 实战第二期", "play": 10000, "comment": 40, "length": "08:00", "created": 1700000000},
            {"bvid": "BV1aaaaaaaa3", "title": "Rust 工具链体验", "play": 30000, "comment": 90, "length": "10:00", "created": 1699500000},
        ])
        self.assertEqual(metrics["sample_count"], 3)
        self.assertEqual(metrics["median_play"], 30000)
        self.assertEqual(metrics["top_videos"][0]["bvid"], "BV1aaaaaaaa1")
        kws = {k["keyword"] for k in metrics["top_keywords"]}
        self.assertIn("Python", kws)
        self.assertIn("Agent", kws)

    def test_dock_store_and_preinvocation_hook(self) -> None:
        import subprocess

        # Default presets + custom preset CRUD
        presets = dock_store.load_presets(self.tmp)
        self.assertGreaterEqual(len(presets), 6)
        saved = dock_store.save_preset(self.tmp, label="每日追更", prompt="看看科技区热门", icon="🔥")
        self.assertTrue(any(p["id"] == saved["id"] for p in dock_store.load_presets(self.tmp)))
        self.assertTrue(dock_store.delete_preset(self.tmp, saved["id"]))

        # Hook fast-path on empty queue
        hook_script = ROOT / "scripts" / "hook_queue.py"
        env = {**os.environ, "CAT_BILI_HOME": str(self.tmp), "PYTHONUTF8": "1"}
        p0 = subprocess.run([sys.executable, str(hook_script)], input="{}", text=True, capture_output=True, env=env, check=True)
        self.assertEqual(json.loads(p0.stdout), {})

        # Enqueue -> hook dispatches once -> second hook returns {}
        t = dock_store.enqueue_task(self.tmp, title="去找视频看", prompt="帮我挑 5 条热门好视频", target="", source="floating_dock")
        p1 = subprocess.run(
            [sys.executable, str(hook_script)],
            input=json.dumps({"conversationId": "conv-1", "lastUserInput": "."}),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        out1 = json.loads(p1.stdout)
        steps = out1.get("injectSteps") or []
        self.assertEqual(len(steps), 1)
        sys_msg = steps[0]["systemMessage"]
        self.assertIn(t["id"], sys_msg["systemMessage"])
        self.assertIn("去找视频看", sys_msg["metadata"]["user_markdown"])

        p2 = subprocess.run([sys.executable, str(hook_script)], input="{}", text=True, capture_output=True, env=env, check=True)
        self.assertEqual(json.loads(p2.stdout), {})

        # Report marks task done and adds to results
        res = dock_store.add_result(
            self.tmp,
            title="今日推荐 5 条",
            summary="1. 某教程视频",
            task_id=t["id"],
            links=[{"label": "打开视频", "url": "https://www.bilibili.com/video/BV1rpWjevEip"}],
        )
        self.assertEqual(res["taskId"], t["id"])
        st = dock_store.get_full_state(self.tmp)
        self.assertEqual(st["pendingCount"], 0)
        self.assertEqual(st["queue"][0]["status"], "done")
        self.assertEqual(len(st["results"]), 1)
        self.assertEqual(dock_store.clear_finished_tasks(self.tmp), 1)
        self.assertEqual(len(dock_store.load_queue(self.tmp)), 0)

    def test_mcp_app_panel_html_present(self) -> None:
        import server

        html = server.cat_bili_panel_html()
        self.assertIn("Cat Bili 控制台", html)
        self.assertIn("new App(", html)
        self.assertIn("常用收藏夹绑定", html)

    def test_config_favorites_watched_and_queue_edit(self) -> None:
        import subprocess

        # Default config has watchCount=10 & starter topics
        cfg0 = dock_store.load_config(self.tmp)
        self.assertEqual(cfg0["watchCount"], 10)
        self.assertGreaterEqual(len(cfg0["topics"]), 3)

        # Save watch preferences
        cfg1 = dock_store.save_config(
            self.tmp,
            {"watchCount": 12, "entertainmentRatio": 0.25, "customKeywords": "大肥鱼, Gemini CLI, 猫片", "extraNote": "少推标题党"},
        )
        self.assertEqual(cfg1["watchCount"], 12)
        self.assertIn("Gemini CLI", cfg1["customKeywords"])
        self.assertEqual(cfg1["extraNote"], "少推标题党")

        # Favorite URL parsing, alias resolution, default fallback, delete
        self.assertEqual(dock_store.extract_fav_media_id("https://space.bilibili.com/12345/favlist?fid=987654321&ftype=create"), "987654321")
        self.assertEqual(dock_store.extract_fav_media_id("https://www.bilibili.com/medialist/detail/ml555666777"), "555666777")
        dock_store.upsert_favorite(self.tmp, alias="AI灵感库", raw_url_or_id="https://space.bilibili.com/1/favlist?fid=111222333", is_default=True)
        dock_store.upsert_favorite(self.tmp, alias="摸鱼精选", raw_url_or_id="444555666", is_default=False)

        mid_def, fav_def = dock_store.resolve_favorite_media_id(self.tmp, "")
        self.assertEqual(mid_def, "111222333")
        self.assertEqual(fav_def["alias"], "AI灵感库")
        mid_alias, _ = dock_store.resolve_favorite_media_id(self.tmp, "摸鱼")
        self.assertEqual(mid_alias, "444555666")
        self.assertTrue(dock_store.delete_favorite(self.tmp, "111222333"))
        mid_after, _ = dock_store.resolve_favorite_media_id(self.tmp, "")
        self.assertEqual(mid_after, "444555666")

        # Watched history dedupe
        self.assertEqual(dock_store.mark_watched(self.tmp, [{"bvid": "BV1rpWjevEip", "title": "测试1"}, {"bvid": "BV1rpWjevEip", "title": "测试1"}]), 1)
        self.assertEqual(len(dock_store.load_watched(self.tmp)), 1)
        self.assertEqual(dock_store.clear_watched(self.tmp), 1)

        # In-place queue editing -> Hook injects both per-task note and user profile
        task = dock_store.enqueue_task(self.tmp, title="去找视频看", prompt="按SOP逛B站", source="side_pane")
        updated = dock_store.update_task(self.tmp, task["id"], note="今天多看 AI 晚报和 2 条猫片，看 10 条")
        self.assertIsNotNone(updated)
        self.assertIn("AI 晚报", updated["note"])

        hook_script = ROOT / "scripts" / "hook_queue.py"
        env = {**os.environ, "CAT_BILI_HOME": str(self.tmp), "PYTHONUTF8": "1"}
        proc = subprocess.run([sys.executable, str(hook_script)], input="{}", text=True, capture_output=True, env=env, check=True)
        out = json.loads(proc.stdout)
        sys_text = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("今天多看 AI 晚报和 2 条猫片", sys_text)
        self.assertIn("Gemini CLI", sys_text)
        self.assertIn("摸鱼精选", sys_text)

    def test_maimai_up_radar_and_rainbow_tier(self) -> None:
        # Tier colors (non-clashing silver/amber/crimson/gold/rainbow)
        self.assertEqual(vision.radar_tier_info(40)["tier"], "silver")
        self.assertEqual(vision.radar_tier_info(62)["tier"], "amber")
        self.assertEqual(vision.radar_tier_info(76)["tier"], "crimson")
        self.assertEqual(vision.radar_tier_info(86)["tier"], "gold")
        self.assertEqual(vision.radar_tier_info(92)["tier"], "rainbow")

        vids = [
            {"bvid": "BV1aaaaaaaa1", "title": "芙兰新画风测试", "play": 40000, "comment": 120, "length": "00:12", "created": 1700050000},
            {"bvid": "BV1aaaaaaaa2", "title": "东方幻想乡小动画", "play": 4500, "comment": 45, "length": "00:15", "created": 1700010000},
            {"bvid": "BV1aaaaaaaa3", "title": "芙兰中世纪风格", "play": 3200, "comment": 38, "length": "00:13", "created": 1699970000},
        ]
        metrics = vision.analyze_up_videos(vids)
        radar = vision.compute_up_radar(
            {"name": "测试UP", "sign": "车万画风小up", "follower": 2500},
            metrics,
            vids,
            custom_axes="东方属性, 画风=142",
        )
        self.assertEqual(len(radar["axes"]), 8)
        self.assertEqual(radar["axes"][-2]["name"], "东方属性")
        self.assertEqual(radar["axes"][-1]["score"], 142)

        # Render normal + forced rainbow 8-axis PNGs
        png1 = vision.render_radar_png(radar, title="测试 · 谱面雷达", size=420)
        im1 = Image.open(io.BytesIO(png1))
        self.assertEqual(im1.format, "PNG")
        self.assertEqual(im1.size, (420, 420))

        rb_radar = {**radar, "overall": 94.5, **vision.radar_tier_info(94.5)}
        png2 = vision.render_radar_png(rb_radar, title="虹彩测试", size=420)
        im2 = Image.open(io.BytesIO(png2))
        self.assertEqual(im2.format, "PNG")

        # Unclamped fitted score past 100+ -> EX rainbow tier
        mega_radar = vision.compute_up_radar(
            {"follower": 20000000, "sign": "官方账号"},
            {"sample_count": 30, "avg_play": 4000000, "median_play": 3500000, "max_play": 9000000, "min_play": 1800000, "avg_cadence_days": 1.5, "top_keywords": [{"keyword": "PV", "count": 28}]},
            [{"title": "PV 测试", "description": "PV", "play": 3000000, "comment": 25000, "video_review": 15000}] * 10,
            custom_axes="二次元=175",
        )
        self.assertGreater(mega_radar["overall"], 100.0)
        self.assertEqual(mega_radar["ratingLabel"], "拟合定数")
        self.assertEqual(mega_radar["tier"], "rainbow")
        self.assertEqual(mega_radar["grade"], "EX")

        # Round-trip through dock_store.add_result
        entry = dock_store.add_result(self.tmp, title="雷达测试", summary="摘要", radar=rb_radar)
        self.assertEqual(entry["radar"]["tier"], "rainbow")
        self.assertEqual(len(entry["radar"]["axes"]), 8)

    def test_p0_user_match_item_aliases_and_portable_config(self) -> None:
        import server

        # 1. Exact case-insensitive nickname match beats higher-ranked partial match
        cands = [
            {"uid": 111, "name": "DemoUser_Official", "fans": 50000},
            {"uid": 222, "name": "demouser", "fans": 300},
        ]
        self.assertEqual(server._pick_best_user_match("DemoUser", cands)["uid"], 222)
        self.assertEqual(server._pick_best_user_match("Other", cands)["uid"], 111)
        self.assertIsNone(server._pick_best_user_match("Anyone", []))

        # 2. Forgiving dock_store item aliases
        entry = dock_store.add_result(
            self.tmp,
            title="字段别名测试",
            summary="测试 DIY 调用兼容性",
            items=[
                {
                    "title": "经典视频",
                    "bvid": "BV1rpWjevEip",
                    "duration": "02:39",
                    "meta": "Tester · 02:39 · 16,497 播",
                    "badge": "爆款 #1",
                    "highlight": "超中位播 48 倍",
                    "summary": "详细说明文案不丢失",
                },
                {
                    "name": "仅链接视频",
                    "upper": "某UP",
                    "link": "https://www.bilibili.com/video/BV1uNk1YxEJQ?p=1",
                    "desc": "一句亮点理由",
                },
            ],
        )
        it0, it1 = entry["items"][0], entry["items"][1]
        self.assertEqual(it0["url"], "https://www.bilibili.com/video/BV1rpWjevEip")
        self.assertEqual(it0["stat"], "Tester · 02:39 · 16,497 播")
        self.assertEqual(it0["duration"], "")  # already included in meta
        self.assertEqual(it0["tag"], "爆款 #1")
        self.assertEqual(it0["highlight"], "超中位播 48 倍")
        self.assertEqual(it0["extra"], "详细说明文案不丢失")

        self.assertEqual(it1["title"], "仅链接视频")
        self.assertEqual(it1["author"], "某UP")
        self.assertEqual(it1["bvid"], "BV1uNk1YxEJQ")
        self.assertEqual(it1["highlight"], "一句亮点理由")

        # 3. Portable mcp_config.json uses ${PLUGIN_ROOT} and ${PLUGIN_DATA}
        cfg = json.loads((ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        srv = cfg["mcpServers"]["cat-bili"]
        self.assertEqual(srv["args"][0], "${PLUGIN_ROOT}/scripts/server.py")
        self.assertEqual(srv["env"]["CAT_BILI_HOME"], "${PLUGIN_DATA}")


async def mcp_stdio_smoke() -> dict:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    tmp_home = Path(tempfile.mkdtemp(prefix="cat_bili_mcp_"))
    try:
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(ROOT / "scripts" / "server.py")],
            env={**os.environ, "CAT_BILI_HOME": str(tmp_home), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as sess:
                await sess.initialize()
                tools = (await sess.list_tools()).tools
                names = [t.name for t in tools]
                assert "bili_storyboard" in names
                assert "bili_hd_frames" in names
                assert "bili_clip" in names
                assert "bili_audio" in names
                assert "bili_user_fav" in names

                # Live search + full tiered test on BV1rpWjevEip
                vi = await sess.call_tool("bili_video_info", {"target": "https://www.bilibili.com/video/BV1rpWjevEip?p=1"})
                vi_data = json.loads(vi.content[0].text)
                assert vi_data["ok"] is True and vi_data["pages_count"] >= 1, vi_data

                sb = await sess.call_tool("bili_storyboard", {"target": "BV1rpWjevEip", "cols": 4, "rows": 2})
                sb_data = json.loads(sb.content[0].text)
                assert sb_data["ok"] is True and Path(sb_data["file"]).exists(), sb_data
                shutil.copy2(sb_data["file"], tmp_home / "sample_storyboard.png")

                hd = await sess.call_tool("bili_hd_frames", {"target": "BV1rpWjevEip", "at": [30.0], "width": 960})
                hd_data = json.loads(hd.content[0].text)
                assert hd_data["ok"] is True and Path(hd_data["files"][0]["file"]).exists(), hd_data

                dm = await sess.call_tool("bili_danmaku", {"target": "BV1rpWjevEip", "num": 20, "peak_windows": 3})
                dm_data = json.loads(dm.content[0].text)
                assert dm_data["ok"] is True, dm_data

                cl = await sess.call_tool("bili_clip", {"target": "BV1rpWjevEip", "start_sec": 30, "duration": 3})
                cl_data = json.loads(cl.content[0].text)
                assert cl_data["ok"] is True and Path(cl_data["file"]).exists(), cl_data

                au = await sess.call_tool("bili_audio", {"target": "BV1rpWjevEip", "start_sec": 0, "duration": 10})
                au_data = json.loads(au.content[0].text)
                assert au_data["ok"] is True and Path(au_data["file"]).exists(), au_data

                return {
                    "tools_count": len(names),
                    "video_title": vi_data["title"][:40],
                    "storyboard_kb": sb_data["kb"],
                    "storyboard_frames": len(sb_data["frames"]),
                    "hd_frame_kb": hd_data["files"][0]["kb"],
                    "danmaku_total": dm_data["total_danmakus"],
                    "danmaku_peaks": dm_data["peaks"][:2],
                    "clip_mb": cl_data["mb"],
                    "audio_kb": au_data["kb"],
                }
    finally:
        shutil.rmtree(tmp_home, ignore_errors=True)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(VisionUnitTests)
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(AuthAndStyleTests))
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    if not res.wasSuccessful():
        sys.exit(1)
    print("\n--- LIVE MCP STDIO SMOKE ---")
    smoke = asyncio.run(mcp_stdio_smoke())
    print(json.dumps(smoke, ensure_ascii=False, indent=2))
