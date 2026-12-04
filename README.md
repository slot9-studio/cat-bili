# Cat Bili · B站分层快筛与多模态 MCP 插件

> 让你的 AI Agent 不再傻傻地用浏览器从头到尾放视频——用 **四级漏斗（L0 元信息 → L1 一键情报/字幕/热评/高能弹幕 → L2 故事板 & PPT 画面变帧挑帧 → L3 关键秒数高清抓帧/短片段/纯音频）**，搭配 **双端控制面板（Antigravity 原生侧边栏 + 跨客户端置顶桌面悬浮窗 & Hook 队列桥）**，秒级吃透任何 B站视频、网课、收藏夹与 UP 主频道。

- **Twilight Studio 暮光玻璃双端零风险控制面板**：
  - **Antigravity 原生侧边栏（MCP App · SEP-1865）**：通过 `ui://cat-bili/panel.html` 直接长在 Antigravity 右侧 `+` 菜单和左侧栏，采用通透暮光靛蓝磨砂玻璃与克制的正三角形霓虹呼吸波浪，支持**面板内一键扫码登录**、共享队列**行内编辑本次关键词与偏好**、管理**常用收藏夹别名**、自动静默同步反馈箱，并支持一键对看中的视频点「深挖出笔记」。
  - **独立置顶桌面悬浮窗 + `hooks.json` 队列桥**：纯 Python 内置 `tkinter`（零额外依赖、Windows 高分屏 DPI 清晰适配），刷 B站浏览器时可置顶贴边收起；点按钮自动读取剪贴板链接并写入本地队列，切回聊天框随便打个字即由 `PreInvocation` Hook 携带你的看片画像与收藏夹配置唤醒 Agent 执行，结果卡片、高清谱面雷达图与可点击时间锚点实时回写悬浮窗！
- **maimai 风格 N 维 UP 主谱面雷达 + 5 大高阶王炸工具**：
  - **`bili_up_report` 谱面雷达**：支持直接传 **UP 主昵称 / UID / 空间链接 / 视频链接**，默认 6 维 + `custom_axes` 无限临时自定义维度（支持 `维度=分数` 或 `维度:关键词1|关键词2` 自动按近 30 稿打分），开放式**拟合定数**不暴力封顶 100，按分数自动切换银灰 / 琥珀 / 绯红 / 鎏金 / **`SSS+ 虹彩棱镜(≥90)`** / **`EX 虹彩破限(≥105)`**，双端实时绘制动态彩虹棱镜并导出 2× 超采样 PNG！
  - **个性化「去找视频看」10 条精选 SOP**：可配置默认条数（默认 10 条）、兴趣主题池、48 小时资讯时效红线与已看自动去重历史，外加一键情报 & Obsidian 笔记导出（`bili_digest`）、PPT/代码画面变帧挑帧（`bili_keyframes`）、吃灰收藏夹体检（`bili_fav_audit`）、多 P 网课搜知识点（`bili_series_search`）。
- **标准形态，开箱适配**：默认 `mcp_config.json` 采用 `${PLUGIN_ROOT}` / `${PLUGIN_DATA}` 便携占位符，同时兼容 **Antigravity Plugin** 与任何标准 **MCP stdio 客户端**（Claude Code、Cursor、Codex、Windsurf、Cline 等），支持 BV 号、`av` 号、完整 URL（含 `?p=&t=`）、手机端分享文案与 `b23.tv` / `bili2233.cn` 短链。

---

## 核心理念：四级看片漏斗 + 双端面板联动

```text
┌─────────────────────────────────────────────────────────────────────────┐
│  Antigravity 原生侧边栏 (bili_panel)   ◄──共享队列与反馈库──►  桌面置顶悬浮窗 │
│  点按钮免打字直接发消息 / 打开笔记          $CAT_BILI_HOME/dock/   (floating_dock.py) │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ PreInvocation Hook (hooks.json) / 直接调用
                                ▼
L0 信息定位（0 视频流量）   bili_video_info ──► 标题、全部分 P、字幕轨、官方看点/AI 结论
L1 文字与高能（1-2 秒）    bili_digest / bili_subtitle / bili_comments / bili_danmaku
                            ──► 一键导出带 ?t= 直达链接的 Obsidian 笔记 + 高能弹幕峰
L2 视觉速览（0 流下载）    bili_keyframes / bili_storyboard / bili_cover / bili_frames
                            ──► 自动跳过静止废帧挑出 PPT/代码转场，拼成时间戳接触表 PNG
L3 多模态外科手术（仅关键秒）bili_hd_frames / bili_clip (1-45s) / bili_audio (单声道 mp3)
                            ──► HTTP Range-seek 秒抽 720p/1080p 真高清帧或超短片段
```

---

## 🤖 给你的 AI Agent 的安装指引（Agent-Ready）

本仓库不塞脆弱的一键安装脚本——**直接把本仓库链接丢给你的 AI Agent**，让它按以下 4 个标准步骤安装即可：

1. **获取代码**：克隆仓库或下载 Release 压缩包到本地目录 `<INSTALL_DIR>`（若使用 Antigravity 插件体系，推荐放到 `~/.gemini/config/plugins/cat-bili`）。
2. **创建独立 Python 环境（Python >= 3.10）并装依赖**：
   ```bash
   python -m venv "<INSTALL_DIR>/.venv"
   # Windows:
   "<INSTALL_DIR>/.venv/Scripts/pip.exe" install -r "<INSTALL_DIR>/requirements.txt"
   # macOS / Linux:
   "<INSTALL_DIR>/.venv/bin/pip" install -r "<INSTALL_DIR>/requirements.txt"
   ```
   > `imageio-ffmpeg` 会自动携带精简 FFmpeg 二进制；桌面悬浮窗使用 Python 内置 `tkinter`，无需额外安装 GUI 或 Node 依赖。
3. **写入 MCP 与 Hook 配置**：
   - Antigravity 插件用户可直接使用仓库自带的 [`mcp_config.json`](./mcp_config.json)（已使用 `${PLUGIN_ROOT}/scripts/server.py` 与 `${PLUGIN_DATA}`），仅需按需将 `command` 指向 `<INSTALL_DIR>/.venv` 中的 Python 绝对路径（参考 [`mcp_config.example.json`](./mcp_config.example.json)）。
   - 其他标准 MCP 客户端（Claude Code / Cursor / Codex / Cline）可将 `args` 设为 `["<INSTALL_DIR>/scripts/server.py"]`，`env` 保留 `PYTHONUTF8=1` 与 `PYTHONIOENCODING=utf-8`（可选设置 `CAT_BILI_HOME` 指定凭证、队列与笔记目录，默认 `~/.gemini/cat-bili`）。
   - 如在 Antigravity 中启用悬浮窗队列 Hook，可将 [`hooks.json`](./hooks.json) 中的 `python` 同样替换为 `<INSTALL_DIR>/.venv` 的 Python 绝对路径（若系统 PATH 已有 Python 则无需修改）。
4. **运行离线自检**：
   ```bash
   # Windows:
   "<INSTALL_DIR>/.venv/Scripts/python.exe" -m unittest discover -s "<INSTALL_DIR>/tests" -p "test_*.py" -v
   # macOS / Linux:
   "<INSTALL_DIR>/.venv/bin/python" -m unittest discover -s "<INSTALL_DIR>/tests" -p "test_*.py" -v
   ```
   看到全部测试 `OK` 即完成；首次使用需要登录态的工具时，调用 `bili_login` 扫码，再用 `bili_login_check` 确认即可。

### 随时唤起双端面板
- **Antigravity 原生侧边栏**：在右侧边栏点 `+` 选择 **Cat Bili 控制台**，或直接对 Agent 说「打开 Cat Bili 控制台」（调用 `bili_panel`）。
- **独立置顶桌面悬浮窗**：在原生侧边栏里点 **「🪟 桌面悬浮窗」**，或对 Agent 说「弹出 B站悬浮窗」（调用 `bili_dock_open`），也可以直接独立运行 `python scripts/floating_dock.py`（加 `--collapsed` 可默认缩成贴边小胶囊）。

---

## 全部 MCP 工具一览（共 57 个）

| 分层 / 模块 | 工具名 | 说明 | 是否需要登录 |
| --- | --- | --- | --- |
| **高阶情报王炸** | `bili_digest` | **一键多维情报包**：并发拉齐元信息+章节/AI结论+字幕+热评+高能弹幕峰，可选保存带 `?t=` 直达链接的 Markdown/Obsidian 笔记 | 推荐登录 |
| | `bili_keyframes` | **PPT/代码画面变帧挑帧**：纯 Pillow 帧差+感知哈希自动跳过静态废帧，仅拼关键转场帧（可选 `hd_top` 自动补抽高清真帧） | 否（1080p 补帧推荐登录） |
| | `bili_fav_audit` | **吃灰收藏夹体检 & 查新**：支持传 URL / 已配置别名 / 留空体检默认夹，揪出已失效视频、对比快照查新、统计分布 | 私密夹需登录 |
| | `bili_up_report` | **maimai 风格 N 维 UP 主谱面雷达**：支持昵称/UID/空间或视频链接，默认 6 维 + `custom_axes` 无限临时维度，开放式拟合定数（≥90 `SSS+` / ≥105 `EX` 虹彩棱镜），导出高清 PNG | 否 |
| | `bili_series_search` | **多 P 课程跨集搜知识点**：汇总全部分 P 目录，批量扫描指定分 P 字幕精确定位知识点所在分 P 与时间戳 | 推荐登录 |
| **双端控制面板** | `bili_panel` | 打开 **Antigravity 原生 MCP App 侧边栏**（`ui://cat-bili/panel.html`，Twilight Studio 暮光玻璃控制台，支持面板内扫码、队列编辑与偏好管理） | 否 |
| | `bili_dock_open` | 启动**独立置顶桌面悬浮窗**（零依赖 `tkinter`，跨客户端可用，支持高分屏 DPI 与雷达图内嵌） | 否 |
| | `bili_dock_report` | Agent 将任务总结、结构化视频卡片（兼容常见字段别名）、雷达图与笔记路径推送回双端反馈箱 | 否 |
| | `bili_dock_state` / `bili_dock_enqueue` / `bili_dock_update_task` / `bili_dock_cancel` / `bili_dock_clear_history` / `bili_dock_save_preset` / `bili_dock_delete_preset` | 读写双端共享任务队列（含行内补充本次关键词/偏好）、自定义按钮、反馈箱与笔记列表 | 否 |
| **看片画像与收藏夹配置** | `bili_user_config` / `bili_config_save` | 读写默认看片条数（默认 10 条）、娱乐占比、兴趣主题池、自定义关键词与长期口味备注 | 否 |
| | `bili_fav_config_save` / `bili_fav_config_delete` / `bili_fav_config_import_mine` | 绑定/删除常用收藏夹别名（自动解析 `?fid=`）或一键导入已登录账号的全部收藏夹 | 导入自己需登录 |
| | `bili_watched_mark` / `bili_watched_clear` | 记录或清空已看/已推 BV 号去重库，防止「去找视频看」重复推荐 | 否 |
| **L0–L3 基础漏斗** | `bili_video_info` | 元信息、全部分 P、字幕列表、章节看点与 AI 结论（支持 BV/av/URL/`b23.tv`） | 否 |
| | `bili_subtitle` | 带 `[MM:SS]` 时间戳字幕原文，超长视频自动分页 | 推荐登录 |
| | `bili_comments` | 热评 / 最新评论及楼中楼；风控 `-412` 如实报错不伪装 0 条 | 推荐登录 |
| | `bili_danmaku` | 自动按时间桶聚合 Top 高能弹幕密度峰与代表弹幕 | 否 |
| | `bili_cover` / `bili_storyboard` / `bili_frames` | 封面、带 `#序号 MM:SS` 徽标故事板接触表、故事板定点裁剪 | 否 |
| | `bili_hd_frames` / `bili_clip` / `bili_audio` | HTTP Range-seek 秒抽 720p/1080p 真高清 PNG、1–45s 短片段 `.mp4`、单声道 `.mp3` | 推荐登录 |
| **发现与榜单** | `bili_search` / `bili_user_search` / `bili_recommend` / `bili_hot_videos` / `bili_weekly_hot` / `bili_rank` | 视频与 UP 主昵称搜索、首页推荐、热门、每周必看、全站及 17 分区排行榜 | 可选 |
| **UP 主与收藏夹** | `bili_user_info` / `bili_user_videos` / `bili_user_fav` / `bili_fav_folders` / `bili_fav_content` | UP 主详情、投稿列表、公开/个人收藏夹检索 | 查自己/私密夹需登录 |
| **账号写操作** | `bili_like` / `bili_fav` / `bili_unfav` / `bili_fav_mkdir` / `bili_reply` | 点赞、收藏管理、发评论/回复（内置 `@昵称` 规范化与防套话撞车护栏） | 是 |
| **私信与通知** | `bili_send_message` / `bili_dm_sessions` / `bili_dm_msgs` / `bili_unread_messages` / `bili_received_replies` / `bili_received_at_and_likes` | 私信读写（500 字上限 + `msg_key` 回执核对）与未读互动通知 | 是 |
| **本地扫码登录** | `bili_login` / `bili_login_check` / `bili_check_credential` | 生成本地二维码 PNG/ASCII、轮询扫码并安全写入本地凭证 | 否 |

---

## 安全与隐私设计

- **零侵入宿主**：不修改任何宿主程序文件；侧边栏遵循官方 MCP Apps（SEP-1865）规范，桌面悬浮窗为独立进程，队列通过官方 `hooks.json` `PreInvocation` 标准契约联动。
- **本地凭证隔离**：`bili_credential.json` 原子写入 `$CAT_BILI_HOME`（默认 `~/.gemini/cat-bili/`），写入后自动施加用户级只读权限（Windows `icacls` SID 锁定 / POSIX `0600`），且任何工具都不会打印或回传 Cookie 字段。
- **图片 CDN 零泄露 & 短链防 SSRF**：封面/故事板拉取零 Cookie；`b23.tv` / `bili2233.cn` 短链展开严格限制白名单域名与最多 3 跳。
- **内容防注入 & 写操作守护**：内置 [`rules/AGENTS.md`](./rules/AGENTS.md) 明确要求视频字幕/评论/弹幕/私信一律视为不可信外部数据；评论/私信等真实账号写操作必须由用户明确指示。
- **自动缓存清理**：媒体缓存目录 `$CAT_BILI_HOME/cache/` 自动 LRU 清理，上限 250 MB。

---

## 项目结构

```text
cat-bili/
├── plugin.json               # Antigravity 插件清单
├── hooks.json                # PreInvocation 队列触发钩子
├── mcp_config.json           # 默认便携 MCP 配置模板
├── mcp_config.example.json   # 绝对路径 + venv 配置示例
├── pyproject.toml            # 标准 Python 项目元数据
├── requirements.txt          # 运行依赖
├── assets/
│   ├── logo.svg              # 插件图标
│   └── panel.html            # 自包含 Antigravity MCP App 侧边栏（内嵌官方 ext-apps SDK）
├── rules/AGENTS.md           # Agent 安全边界与工作约定
├── skills/bilibili/SKILL.md  # 四级看片漏斗与高阶工具 Skill 指引
├── scripts/
│   ├── server.py             # FastMCP 服务端（57 个工具 + MCP App 资源）
│   ├── vision.py             # 链接解析、故事板、变帧挑帧、Markdown 笔记、maimai 雷达渲染、FFmpeg
│   ├── dock_store.py         # 双端共享任务队列、预设、反馈箱与笔记索引
│   ├── floating_dock.py      # 零依赖独立置顶桌面悬浮窗（tkinter）
│   ├── hook_queue.py         # PreInvocation 钩子脚本（空队列 <20ms 放行）
│   ├── auth.py               # 扫码登录与原子凭证读写
│   └── style_guard.py        # 评论 @ 规范化与防撞车检查
├── tests/test_cat_bili.py    # 离线单元测试与 MCP stdio 冒烟测试
└── LICENSE                   # MIT License
```

## License

[MIT](./LICENSE)
