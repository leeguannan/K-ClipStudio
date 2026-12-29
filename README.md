# K-ClipStudio

韩语 / 日语长视频 → **纯中文字幕**二创成片工作台。针对 macOS Apple Silicon（M3 / 16GB / 512GB）调优的
**下载 → 人工剪裁去广告 → 音频 → 转写 → 翻译 → 人工校对 → 渲染** 全链路流水线。

- 后端：FastAPI + SQLite + SSE 实时进度
- 前端：React 19 + Vite + Tailwind（监控与二创控制台）
- 渲染：ffmpeg（`h264_videotoolbox` 硬件编码），1080p 竖屏 / 横屏
- 转写：`mlx_whisper` 端侧（Apple Silicon），跑在隔离子进程，用完即退，归还统一内存
- 翻译：**阿里云百炼（DashScope）看图精翻**，默认视觉模型 `qwen3-vl-flash`；不依赖任何本地 LLM 服务

项目仓库：<https://github.com/leeguannan/K-ClipStudio.git>

---

## 一、环境要求

| 组件 | 版本 | 说明 |
| --- | --- | --- |
| macOS | 13+ | Apple Silicon（M 系列），端侧转写依赖 Metal |
| Python | 3.11+ | 后端虚拟环境在 `backend/.venv` |
| Node.js | 20+ | 前端构建与开发服务器 |
| ffmpeg | **ffmpeg-full** | 必须带 `drawtext` + `ass` 滤镜，否则成片烧不上字幕 |
| 阿里云百炼 | API Key | 云端看图翻译；Key 只写在仓库根 `.env`，不入库、不外泄 |

`brew install ffmpeg-full` 装出的二进制在 `/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg`，
后端会**优先**使用该路径（与状态栏探测同一份逻辑），无需手动配置环境变量。

```bash
brew install ffmpeg-full
```

> 状态栏「字幕滤镜」芯片显示 `drawtext ✓ / ass ✓` 才代表可以出成片；
> 若显示 `✗`，请确认装的是 `ffmpeg-full` 而不是 `ffmpeg`。

### 配置阿里云百炼（翻译必需）

复制仓库根的 `.env.example` 为 `.env`，填入自己的百炼密钥：

```bash
cp .env.example .env
```

```env
# 必填：百炼 API Key（支持 sk-ws- / sk- 两种前缀）
DASHSCOPE_API_KEY=sk-xxxxxxxxxxxxxxxx
# 选填：按 Key 所属地域/业务空间选择端点，默认华北2（北京）
DASHSCOPE_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
# 选填：视觉+翻译主模型 / 纯文本批译模型 / 超时
KCLIP_LLM_MODEL=qwen3-vl-flash
KCLIP_LLM_TEXT_MODEL=
KCLIP_LLM_TIMEOUT=120
# 选填：Pass 1 看片模型（留空沿用 KCLIP_LLM_MODEL；建议 qwen3-vl-plus）
KCLIP_LLM_VISION_MODEL=
# 选填：强噪综艺默认开人声分离（0/1，默认 0）
KCLIP_DEFAULT_DEMUCS=0
# 选填：Pass 1.5 全片剧本通读 & 全局专名/同音纠偏表（0/1，默认 1）
KCLIP_ENABLE_GLOBAL_GLOSSARY=1
```

- `KCLIP_ENABLE_GLOBAL_GLOSSARY`：跨批翻译的专名一致性开关。开启后，在 Pass 1
  视觉摘要之后、Pass 2 分批翻译之前，用 `KCLIP_LLM_TEXT_MODEL` 通读全片精简原文，
  把同一个人名/组合/游戏名的各种 ASR 同音错听写法（`다희`/`다혜`、`뉴진스` 被听成
  `유진스`）全部锁死到同一个中文译名，再注入 Pass 2 全部批次。每集只多一次纯文本
  调用、不抽帧，成本很低；提取失败只降级为不注入并打 warning，绝不阻断翻译。

- 后端启动时自动加载仓库根 `.env`（以及 `backend/.env`）；**终端里显式设置的
  环境变量优先级更高**，`.env` 只做兜底。
- 密钥只存在于进程环境变量里，**不进 Git、不进 SQLite、不进日志、不进 SSE 事件、
  也不回传给前端**（`/api/system/capabilities` 只回报 `configured` 布尔值与域名）。
- 状态栏「百炼翻译」芯片显示绿色即代表已配置；显示「未配置 DASHSCOPE_API_KEY」
  时翻译阶段会直接失败并提示，不会静默产出未翻译的原文字幕。

---

## 二、一键启动

### 1. 后端（端口 8000）

```bash
cd backend
python3 -m venv .venv                 # 首次执行
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

健康检查：`curl http://127.0.0.1:8000/health` → `{"status":"ok"}`

### 2. 前端（端口 5173）

```bash
cd frontend
pnpm install                            # 首次执行
pnpm dev
```

打开 <http://127.0.0.1:5173>。前端所有请求经 Vite 代理转发到 `127.0.0.1:8000`，
**不需要额外配置 CORS**（后端仍为跨域直连场景保留了 CORS 中间件）。

> 端口铁律：开发固定 5173、预览固定 4173（`strictPort`），3000 已被本机其它服务占用。

---

## 三、流水线八阶段

| 阶段 | 做什么 | 关键产物 |
| --- | --- | --- |
| `DOWNLOADING` | yt-dlp 采集源视频 + 生成 480p 代理 | `proxy_480p.mp4` |
| `AWAITING_TRIM` | **待剪裁去广告**：下载完成后停下等人工标记保留区间 `[start, end]`，裁掉片头/片尾广告；**不占用重计算锁** | `trim_plan.json`（剪裁计划） |
| `AUDIO_PROCESSING` | 按剪裁计划物理裁剪源片并重建代理片（幂等，只裁一次）→ ffmpeg 抽 16kHz 单声道音频；`demucs_enabled` 时先分离人声 | `asr_input.wav` |
| `TRANSCRIBING` | 云端走百炼 filetrans（`sentences[]` 单句 ≤5.5s **整句原样保留**，超长句才沿句中停顿切分）、本地走 mlx_whisper 子进程；两条链路共用鬼畜重复/幻觉清洗，**结束后立即删除临时 WAV** | `subtitles`（原片原文） |
| `TRANSLATING` | 百炼看图精翻：Pass 1 抽 36 帧关键帧 + 元数据出背景简报/术语表/画面台账，Pass 1.5 通读全片剧本锁定跨批专名（`KCLIP_ENABLE_GLOBAL_GLOSSARY`），Pass 2 按「前 5 后 3」双向滑窗批译（同音错字先纠偏再意译、`[BGM]` 幻听行自动剔除、禁止跨行偷渡下文） | `subtitles`（中文译文） |
| `AWAITING_REVIEW` | 人工校对字幕与二创配方；**不占用重计算锁**，任务在此挂起 | — |
| `RENDERING` | 生成 ASS 字幕 → ffmpeg 合成 1080p 成片 | `out_1080p.mp4` |
| `COMPLETED` | 落库成片路径，前端可预览 / 下载 | — |

- **进度语义**：任务进度是**当前阶段的相对进度**（0-100），每阶段各自从 0 起算。
- **原片语种**：新建任务时选 `韩语（ko）` / `日语（ja）` / `英语（en）` / `自动检测（auto）`，
  默认 `ko`。语种决定两件事——① whisper 的转写语言与**日文紧凑拼接**（日语没有词间空格）；
  ② 百炼提示词的语境措辞（韩综 / 日综 / 英文 / 原片）。翻译目标恒为简体中文。
- **发布文案（v3.4）**：`TRANSLATING` 出字幕之后自动写一份「标题 ×3 / 简介 / 标签」发布套件，
  落库到 `tasks.publish_meta`；生成失败**不阻断流水线**，只在事件流里挂一条提示，
  导出面板可随时手动重生成。人工校对过字幕、或历史老任务，都能点「重新生成」按
  **当前库内字幕**重算，不必重跑整条流水线。v3.5 起该链路不再发送
  `response_format`，并对「模型输出裸数组」自动复述形状重试一次（见
  [关于 `KCLIP_LLM_JSON_MODE`](#关于-kclip_llm_json_modev35)）。
- **成片只烧录中文**：v3.0 起成片字幕**只有一行中文**（译文优先，缺失时回退原片原文），
  v2.x 的「中 + 外」双语对照已整体退役；历史配方里的旧 `mode` 在读取期归一化为
  `zh_only`，不写回、不删历史数据。
- **人工介入**：默认 `auto_pipeline=false`，流水线在 `AWAITING_REVIEW` 停下；
  校对后点「渲染」即从 `RENDERING` 续跑。`auto_pipeline=true` 时跳过等待直接出片。
- **剪裁关卡**：新建任务默认 `pause_for_trim=true`（下载后停在 `AWAITING_TRIM`），
  在「片头片尾剪裁」标签页拖动保留区间后点「确认剪裁并开始听译」，
  或点「无需剪裁，保留全片继续」秒过。`auto_pipeline=true` 时**自动跳过**剪裁关卡。
  物理裁剪在 `AWAITING_TRIM` 之后、`AUDIO_PROCESSING` 开头执行（精准寻址重编码，
  不用 `-c copy`，避免关键帧偏移导致黑屏/音画不同步），裁完重建代理片保证时间轴对齐；
  `trim_plan.json` 的 `applied` 标记保证重试时**不会重复裁剪**。
- **失败即真失败**：任一阶段异常都会把任务置 `FAILED` 并保留 `current_stage`，
  绝不伪造产物、绝不自动跳过。可用「重试」从失败阶段断点续跑。
- **平台原文轨模式（v3.6 起为平台字幕，v3.8 升级为平台原文轨；`use_platform_subtitles=true`）**：
  新建任务时勾选「平台原文轨」，`DOWNLOADING` 阶段在下载视频的同时抓取 YouTube
  **原文轨**（人工原文字幕 `subtitles` 优先于自动字幕 `automatic_captions`，按原片语种
  查找 `<语种>` / `<语种>-orig`，如 `ko` / `ko-orig` / `ja` / `ja-orig`；不再要求存在
  `zh-Hans` 中文轨）。解析后只把原文落库 `subtitles`（`ko` = 原文，`zh` 留空），
  随后 `AUDIO_PROCESSING` 只做剪裁与代理片重建（不提取 16kHz 音频）、`TRANSCRIBING`
  跳过（不跑 ASR），`TRANSLATING` **正常进入百炼大模型精翻**（看图识别默认开启，
  可用 `KCLIP_PLATFORM_SUBS_VISION=0` 关闭抽帧）补齐 `zh` 并生成发布文案，再进入
  `AWAITING_REVIEW` 交人工校对；`RENDERING` 及之后与普通模式完全一致。
  选轨规则：json3 优先，vtt/srt 兜底；json3 的滚动重叠按「下一条 start」封顶，
  <0.7s 的碎条并入邻条，`>>` 说话人标记清洗；VTT 内嵌标签（`<c>`、`<00:00:01.000>`）
  先剥离再反转义，字面量内容如 `&lt;音乐&gt;` 保留。找不到任何原文轨时**直接失败**
  并给出可执行提示（不回退转写/翻译）；`subtitle` 与 `narration` 两种制作模式均可勾选。
  `KCLIP_PLATFORM_SUBS_VISION=0` 时精翻阶段不传视频路径（纯文本翻译）、不抽帧。
  剪裁（`trim_plan`）后字幕会按保留区间自动平移重映射（`subtitles_remapped` 幂等标记，只做一次）。
  断点续跑时发布文案从本任务 workdir 的 `show_brief.txt` 读取，不依赖单例 translator 内存。
  **v3.9 起支持 TikTok**：TikTok 的字幕不在 yt-dlp 的 `subtitles` 桶里，而是嵌在页面
  `__UNIVERSAL_DATA_FOR_REHYDRATION__` → `__DEFAULT_SCOPE__["webapp.video-detail"]
  .itemInfo.itemStruct.video.subtitleInfos[]`（字段 `Url` / `LanguageCodeName` / `Format` /
  `Source`(ASR|MANUAL) / `Version`(`1:whisper_lid` 表示 ASR)）。由
  `backend/app/workers/tiktok_subs.py` 解析页面 JSON（不依赖 yt-dlp 抽取器），
  抓轨时带浏览器 UA + `Accept-Language`（缺头会被 CDN 挡成 403），落盘为
  `platform_source.<vtt|srt>`，后续与 YouTube 原文轨走同一条精翻链路。
  TikTok 竖屏视频（1080×1920）历史上会被固定选流串 `[height<=1080]` 全部过滤掉，
  yt-dlp 在 `extract_info(download=False)` 阶段就会抛 `ExtractorError: Requested format is
  not available`；v3.9 起改为**构造期注入 callable 选流器**（`_ShortEdgeFormatSelector`），
  按**短边 ≤ 1080** 选流，事后重算 spec 救不回来这件事不再发生。

- **画面硬字幕提取翻译模式（`subtitle_source="ocr"`）**：
  原片没有平台字幕轨、台词已压在画面上的视频，新建任务「字幕来源」选「画面硬字幕识字」，
  并用「字幕位置（`hardsub_roi`）」指明硬字幕所在区域，共五档按画面高度比例裁切：
  `bottom`（底部 72%~98%，默认）、`lower_mid`（偏中下 55%~85%）、`top`（顶部 4%~28%）、
  `bottom_wide`（底部加宽 55%~98%，字幕带背景板/多行/位置浮动时用）、`full`（全画面
  0%~100%，字幕位置完全不固定时用）。`AUDIO_PROCESSING` 只做剪裁与
  代理片重建（跳过 16kHz 音频提取与 Demucs，`demucs_enabled` 被强制置 `false`）；
  `TRANSCRIBING` 不跑 ASR，而是调用 `backend/app/workers/hardsub_ocr.py`。
  **v3.12 方案 B 起默认引擎为 macOS 原生 Apple Vision Framework 本地高召回 OCR**
  （`backend/app/workers/vision_ocr.py`，需 `requirements.txt` 里的
  `pyobjc-framework-Vision` + `pyobjc-framework-Quartz`，macOS 系统自带框架、不联网、不花钱）：
  ① FFmpeg 按 `KCLIP_HARDSUB_VISION_FPS`（默认 2.0）把 ROI 裁条输出为临时 JPEG（宽封顶
  `KCLIP_HARDSUB_MAX_CROP_WIDTH` 默认 1280px）；② 相邻帧 ROI 边缘灰度差低于
  `KCLIP_HARDSUB_STATIC_DIFF`（默认 0.8）且距上次 OCR < 2s 时跳过识别复用上帧结果；
  ③ `VNRecognizeTextRequest`（Accurate 档、语言矫正、minimumTextHeight 0.015）识别全部
  文字，按行聚类 + 行内从左到右合并，识别语种按 `source_language` 自动选
  （ko→ko-KR/en-US，ja→ja-JP/en-US，en→en-US，zh→zh-Hans/zh-Hant/en-US，auto→全语种）；
  ④ 同一文本覆盖超过 `KCLIP_HARDSUB_WATERMARK_RATIO`（默认 0.6）的采样帧判为静态
  台标/水印剔除；⑤ 时序合并：相邻相似（≥0.82）且间隔 ≤0.65s 的帧合并成一条并延长 end，
  只丢弃时长 < 0.25s 且置信度 < 0.70 的噪声；落库为 `SubtitleItem(ko=原文, zh="")`。
  引擎可用 `KCLIP_HARDSUB_ENGINE` 切换：`auto`（默认，优先 Vision，不可用时回退百炼 VL
  并在日志明示）、`vision`（强制 Apple Vision，失败直接报错不静默回落）、`bailian`。
  回退的百炼 VL 链路（`hardsub_ocr.py`）：`ffmpeg rawvideo` 灰度流只解码 ROI 条带
  （宽 320px），numpy 边缘强度图求相邻帧变化，合并稳定区间得到候选时间段（过滤 <0.3s 闪帧，
  候选上限 `MAX_SEGMENTS=80`，可用 `KCLIP_HARDSUB_MAX_SEGMENTS` 覆盖）；每个候选段取中间时刻
  裁一张 ROI 条图（宽封顶 1280px），按每批最多 6 张发给百炼视觉模型
  （`KCLIP_LLM_VISION_MODEL`，留空沿用 `KCLIP_LLM_MODEL`，429/5xx 退避重试 0.5s/1.0s，
  缺编号补发一次），在提示词里按顺序标编号并要求严格返回 `[{"idx":0,"text":"..."}]`，
  原文字种原样抄写、不翻译，仅跳过纯台标/水印/账号 ID，其余台词/解说/花字全部保留；
  再丢弃空文本，合并相似度 ≥0.85、间隔 ≤0.8s 的重复文本。Vision 与百炼两条链路的所有
  临时裁图目录都在 `finally` 中彻底清理（`KCLIP_HARDSUB_DEBUG=1` 时才保留并写
  `debug_report.json`）。
  **未译不再静默兜底**：翻译阶段若仍有字幕行没有获得中文译文，会把原文写回该行、落库
  `translation_warning`（`TaskResponse.translation_warning`）并广播警告日志；
  `auto_pipeline` 遇到警告会停在 `AWAITING_REVIEW` 等人工处理，`_stage_rendering` 在
  警告未清空前直接拒绝渲染（`TaskConflictError`）。审校页顶部会显示该警告条；
  在「字幕」页把译文补齐并保存（每条 `zh` 非空）后警告自动清空，即可正常渲染。
  翻译器不再自动剔除被判为 BGM/噪音的字幕行（保留原 id 不重排，必要时按普通台词强制重译
  一次，仍失败才回退原文并记入未译警告）。识别为空会直接失败并提示切换 ROI 或改用语音转写。
  OCR 在剪裁**之后**执行、天然对齐剪裁后的时间轴，因此**不做** `remap_subtitles_after_trim`；
  随后 `TRANSLATING` / `AWAITING_REVIEW` / `RENDERING` 完全复用现有链路（精翻补 `zh`、
  人工校对、烧录中文字幕），**成片保留原硬字幕，不做任何遮挡处理**。推荐开启
  `recipe.subtitle_style` 的底部留白或把中文字幕放在顶部/上方，避免与底部原硬字幕重叠。
- **二创配方方案（Recipe Presets）**：
  二创配方（画幅/顶部标题/背景装饰/特效/字幕样式）可存为多个具名方案，接口为
  `GET/POST /api/recipe-presets` 与 `PUT/DELETE /api/recipe-presets/{id}`（`name` 去空白后
  1~40 字，空名 422；不存在 404）。`RemixStudio` 顶部「配方方案」栏可下拉选方案并「套用」
  （先经 `normalizeRecipe` 归一化；当前 `recipe.frame.top_title_text` 非空时保留当前标题
  不被覆盖）、「另存为方案」、选中方案的「覆盖更新」与「删除」（全部行内交互 +
  行内二次确认）。新建任务对话框在有已保存方案时可「套用配方方案」（`recipe_preset_id`），
  服务端在创建任务时用该方案的 `recipe` 直接固化为任务初始配方，预设不存在返回 404；
  删除预设不影响已创建任务。旧任务与旧调用零影响：只传 `use_platform_subtitles=true`
  且未显式指定 `subtitle_source` 时归一化为 `platform`，`subtitle_source=="platform"`
  同步 `use_platform_subtitles=true`、其余置 `false`；旧库自动补列
  `subtitle_source`（按旧 `use_platform_subtitles` 回填 `platform`/`asr`）与
  `hardsub_roi`（默认 `bottom`）。

### 清理：清缓存 vs 删任务

两个动作都不可静默，必须在界面上明确点出来：

| 操作 | 入口 | 删什么 | 留什么 |
| --- | --- | --- | --- |
| 清缓存 | 成片导出面板「清理缓存」 | 原始大视频、音频等中间产物 | **保留成片** `out_1080p.mp4` |
| 删任务 | 任务列表卡片右上角垃圾桶 → 二次确认 | 任务记录、全部事件历史、**整个工作目录（含成片）** | 什么都不留 |

- 删任务走 `DELETE /api/tasks/{task_id}`，**连已渲染的成片一起删**，不可撤销。
- 运行中的任务拒绝删除（`409`），避免与正在写入的 ffmpeg 抢文件。
- 后端会校验工作目录必须落在 `data/tasks/` 之内，越界直接拒绝（防路径穿越）。

### 导出字幕（.srt / 对照 .txt）

成片之外，字幕本身也是可交付物，两个入口都能导出：

| 入口 | 按钮 | 导出的内容 |
| --- | --- | --- |
| 字幕校对台工具栏 | 「导出 .srt」 | 纯中文标准外挂字幕，**取当前编辑草稿**——刚改完还没点保存也导得到最新内容 |
| 字幕校对台工具栏 | 「导出对照 .txt」 | 带标题/源链接/源语种/人声分离头信息的 `[id] 起止 / SRC / ZH` 对照稿，便于复盘与分享 |
| 成片导出面板「下载成片」旁 | 「导出 .srt 字幕」 | 与成片同源（已保存字幕表）的外挂字幕，播放器里可直接挂载 |

- 时间轴整形收口后（v3.3）不会再导出 `0.05s` 闪屏碎词，条目严格非重叠、`id` 从 0 连续。
- `.srt` 时间码恒为 `HH:MM:SS,mmm`，写 UTF-8 BOM，Windows 记事本与老播放器都不乱码；
  `zh` 为空时回退原文，不输出空字幕块。字幕为空时导出按钮置灰。

### 字幕样式（色块 / 加粗 / 绝不溢出）

v3.4 起字幕不再可能顶出画面：**折行在前、缩字号在后**，两侧永远留安全边距。

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `font_size` | `52` | 目标字号（20~120） |
| `primary_color` / `outline_color` | `#FFFFFF` / `#000000` | 主色 / 描边色 |
| `margin_v` | `160` | 底部垂直边距；色块模式下额外占位会按字号自动加高 |
| `bg_enabled` | `true` | 是否加高对比度底色块 |
| `bg_color` / `bg_opacity` | `#000000` / `0.72` | 色块颜色与不透明度（ASS 的 alpha 与 CSS opacity 语义相反，内部已换算） |
| `bold` | `true` | 是否加粗 |

- **排版是服务端权威**：`ass_builder` 按「逐字宽度估算 → 子句优先折行 → 行首禁排标点
  修正 → 超 2 行缩字号」四步算，`subtitleFit.ts` 在前端用同一套宽度常量复现，
  预览与成片逐行一致（`smoke_ass.py` 用 node 对拍校验）。
- 色块走 ASS `BorderStyle=3`（`OutlineColour` = `BackColour` = 底色），描边走
  `BorderStyle=1`；内边距与描边宽度都按**实际字号**计算，缩字号后不会白丢可用宽度。
- 前端预览用半透明圆角块而非 `WebkitTextStroke`（它会向内吞笔画）。
- 重混面板提供三档预设：黑底白字（推荐）/ 黑框黄字 / 纯描边。

### 发布文案（标题 / 简介 / 标签）

成片与字幕之外，每片还会自动产出一份可直接发布的文案套件，独立成面板：

| 能力 | 位置 | 行为 |
| --- | --- | --- |
| 自动生成 | 翻译阶段收尾 | 按抽样字幕（上限 120 行）+ 原视频标题/简介/标签 + 全片背景简报生成，落库 `publish_meta` |
| 手动重生成 | 成片导出面板「重新生成」 | 取**当前库内字幕**（含人工校对修改）重算，老任务同样可用；运行中的任务返回 `409` |
| 微调保存 | 面板内就地编辑简介 | `PUT /api/tasks/{id}/publish-meta` 整体覆盖三字段 |
| 一键复制 | 面板顶部 | 复制「标题 + 简介 + #标签行」整段，可直接粘进发布框 |

- 三条标题分别走**反差悬念 / 搞笑吐槽 / 直接高能看点**，去重后最多保留 3 条。
- 标签会剥掉模型多加的 `#` / `＃` 与内部空格，逐条限长 12 字、去重、最多 10 条
  （话题里的空格会被平台断成两个标签，所以统一压成无空格词条）。
- `generated_at` 一律以服务端时间为准，不信任模型返回的任何时间。
- **失败即真失败**：模型返回空文案时抛 `TranslatorError` 而不是写入空的 `PublishMeta`，
  面板会显示失败原因并允许重试；自动生成阶段的失败则降级为一条提示。
- 剪辑器局域网访问时 `navigator.clipboard` 可能不可用（非安全上下文），复制会
  自动降级到 `execCommand`，失败时在面板内留一行提示而不是弹 `alert`。

---

### 背景音乐（内置 BGM 曲库）

成片默认不带 BGM；「二创配方」面板的「背景音乐」下拉可以直接挑一首内置曲目：

| 能力 | 行为 |
| --- | --- |
| 曲库 | 随产品分发的 12 首免版权曲目，位于 `backend/assets/bgm/`，清单文件 `backend/assets/bgm/library.json` 是唯一来源 |
| 选曲 | `GET /api/system/bgm-tracks` 下发曲目元数据（key / 曲名 / 曲风 / 时长 / 许可），前端不写死曲目表 |
| 写入配方 | 选中曲目写进 `recipe.effects.bgm_key`，音量写进 `recipe.effects.bgm_volume`（选中时默认给 10% 垫底音量） |
| 渲染注入 | 渲染前把曲目复制进任务工作目录 `bgm/`，再由 FFmpeg 混音；任务目录自包含，不依赖安装目录 |
| 循环铺满 | 曲库曲目普遍短于成片，BGM 输入以 `-stream_loop -1` 循环，片长由人声（`amix=duration=first`）与 `-t` 决定 |
| 不压人声 | 混音用 `amix=...:normalize=false`：BGM 是叠加层，不会把人声按输入数除 2（否则加了 BGM 反而把人声压低 6dB），峰值由 `alimiter` 兜底 |
| 容错 | 未选曲 / 音量为 0 / 曲目缺失都按「不加 BGM」处理，不会让渲染失败 |
| 试听 | 选曲下拉右侧的「试听」按钮就地播放该曲目，按当前 BGM 音量（10% 时听到的就是成片里的相对关系）；接口 `GET /api/system/bgm-tracks/{key}/audio` 支持 HTTP Range（206 断点续传），浏览器可秒开并拖动进度 |

- 许可：曲目来自 [Mixkit](https://mixkit.co/free-stock-music/)（Mixkit Free License，
  可用于商业项目、无需署名）；`library.json` 里逐首记录了许可名与来源页。
- 新增曲目：把 mp3 放进 `backend/assets/bgm/`，在 `library.json` 登记
  `key` / `title` / `style` / `file` / `duration` 即可，前端下拉自动出现。

---

### 封面图（v3.10，纯本地生成，不调用任何模型）

成片渲染完成后会自动配一张封面图，在「成片导出」面板里直接预览与下载：

| 能力 | 行为 |
| --- | --- |
| 出图时机 | 渲染成片之后立刻生成，落在任务工作目录 `cover.jpg`（与成片一起保留，清理缓存时不删） |
| 选帧 | 本机 FFmpeg 把成片降采样成一串灰度小图，用 numpy 算每帧的**清晰度**（拉普拉斯响应方差）、**亮度**与**位置**（片头片尾降权），综合评分取最高的那一帧 |
| 合成 | 抽出的全分辨率帧叠一层底部暗色带 + 配方里的顶部标题（白字黑边、居中），字体与成片渲染共用同一套解析与转义 |
| 交付 | 落库 `tasks.cover_path`；`GET /api/tasks/{id}/cover` 直接回 jpg（未生成时 404），前端面板可下载 |
| 手填标题 | 面板里有输入框，填字后点「生成带字封面」→ `POST /api/tasks/{id}/cover` 重出图（重新选帧 + 叠新字），标题存 `tasks.cover_title`；留空即得无字封面。改封面**不动**成片配方与已渲染的成片 |

- **零模型调用**：选帧、抽帧、叠字全部是 FFmpeg + numpy + 系统字体，不发任何网络请求，
  也就不会因为模型限流或超时让成片交付受阻。
- **失败不拖累成片**：封面环节的任何异常只记一条告警，成片照常交付；面板在封面缺失时
  显示「渲染完成后会自动生成」，不会报错。
- 旧任务的 `cover_path` 为 `NULL`，面板不显示封面；重跑一次渲染即可补上。

---

### 采集与登录态（YouTube 反爬应对）

YouTube 对匿名或高频请求会返回 `Sign in to confirm you're not a bot`，这是**站点
反爬**，不是网络故障。K-ClipStudio 的处理方式：

| 能力 | 行为 |
| --- | --- |
| 登录态双写法 | `cookies_path` 既接受 cookies.txt 的绝对路径，也接受浏览器规格 `BROWSER[+KEYRING][:PROFILE][::CONTAINER]` |
| 浏览器规格 | 与 yt-dlp CLI 同源解析（浏览器名小写、keyring 大写）；例如 `chrome:/Users/you/Library/Application Support/Google/Chrome Dev` |
| 本机自动发现 | 后端扫描各浏览器的 cookie 库，前端「登录态」下拉直接列出可用规格（`GET /api/system/login-sources`） |
| 前置校验 | yt-dlp 会把 cookie 加载失败吞成 `failed to load cookies`；本项目先自查一遍，直接报「文件不存在 / 浏览器不支持 / 该 profile 下没有 cookie 库」 |
| 退避重试 | 命中反爬特征时按 3s / 9s 退避重试（共 3 次尝试），重试前清理 `.part` / `.ytdl` / `.temp` 残留 |
| 失败可续 | 失败任务的「登录态」面板可补填登录态后「带登录态断点重试」，从失败阶段续跑，已完成阶段复用产物 |
| EJS 开关 | `KCLIP_YTDLP_EJS`（默认开）控制 `remote_components=ejs:github` 与 JS 运行时。**EJS 只解 JS 挑战，不解反爬**，不能替代登录态 |

- **不做的降级**：不会自动降级 `player_client` —— 那只会静默拿到 360p 画质，
  属于「假成功」，比失败更难排查。
- **登录态只在采集阶段使用**：cookie 不落库内容，只存规格字符串；下游阶段
  （转写/翻译/渲染）完全不需要登录态。

---

## 四、环境变量

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `KCLIP_WORKSPACE` | `<仓库>/data` | 素材工作区根目录（`tasks/<task_id>/`） |
| `KCLIP_DB_PATH` | `<仓库>/data/kclipstudio.db` | SQLite 任务库路径 |
| `KCLIP_FFMPEG` | 自动探测 | 指定 ffmpeg 可执行路径 |
| `KCLIP_ASR_MODEL` | `mlx-community/whisper-large-v3-turbo` | mlx_whisper 转写模型 |
| `DASHSCOPE_API_KEY` | 空（**必填**） | 百炼 API Key；也兼容旧名 `KCLIP_LLM_API_KEY` |
| `DASHSCOPE_BASE_URL` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | 百炼 OpenAI 兼容端点；也兼容旧名 `KCLIP_LLM_BASE_URL` |
| `KCLIP_LLM_MODEL` | `qwen3-vl-flash` | 视觉+翻译主模型（默认视觉与文本共用） |
| `KCLIP_LLM_VISION_MODEL` | 空（回退主模型） | Pass 1 看片模型；全片只调用 1 次，建议 `qwen3-vl-plus` |
| `KCLIP_LLM_TEXT_MODEL` | 空（回退主模型） | Pass 2 纯文本批译模型 |
| `KCLIP_LLM_JSON_MODE` | `0`（关） | 是否给「发布文案」与「Pass 1.5 全片纠偏词典」发送 `response_format={"type":"json_object"}`；默认关闭，见下方说明 |
| `KCLIP_LLM_TIMEOUT` | `120` | 单次百炼请求超时（秒） |
| `KCLIP_MAX_KEYFRAMES` | `36` | Pass 1 抽帧张数上限（至少 1；非法值回退 36） |
| `KCLIP_KEYFRAME_SHORT_SIDE` | `720` | 关键帧短边像素（低于 240 忽略） |
| `KCLIP_FILTER_BGM` | `1`（开） | 是否剔除 Pass 2 判定为 `[BGM]` 的残余 BGM 幻听行 |
| `KCLIP_DEFAULT_DEMUCS` | `0`（关） | 新建任务时人声分离的默认开关；请求体显式传 `demucs_enabled` 可覆盖 |
| `KCLIP_YTDLP_EJS` | `1`（开） | yt-dlp 的 EJS（JS 挑战求解）开关；**与反爬无关**，反爬靠登录态 |

### 关于 `KCLIP_LLM_JSON_MODE`（v3.5）

百炼的 `response_format={"type": "json_object"}` 在文本模型上**不是保证，而是干扰**。
2026-12-12 用真实生产字幕实测（每臂 8~15 次真实请求，非 mock）：

| 调用点 | 模型 | 带 `response_format` | 不带 | 结论 |
| --- | --- | --- | --- | --- |
| 发布文案（标题/简介/标签） | `qwen4-max` | 6/15（40%） | 14/15（93%） | 受害 |
| Pass 1.5 全片纠偏词典 | `qwen4-max` | 3/8（38%） | 8/8（100%） | 受害 |
| Pass 1 视觉摘要 | `qwen3-vl-plus` | 8/8 | 8/8 | 不受影响 |
| Pass 2 批译 | `qwen4-max` | 6/6 | 6/6 | 不受影响 |

失败输出的典型形态是**裸数组**——`["标题1","标题2","标题3"]` 或 `[0]`，即模型把
「要求一个 JSON 对象」理解成了「输出那个数组」，于是用户点「生成发布文案」会收到
`发布文案生成失败：期望 JSON 对象，实际得到 list`。

因此默认**不发送**该参数；发布文案另有「首轮失败 → 复述形状重试一次」的兜底。
只有显式设 `KCLIP_LLM_JSON_MODE=1` 才恢复发送。Pass 1 与 Pass 2 保留原行为——
实测未受影响，不动每集几十批的核心链路。

> 换模型（尤其是换成严格支持 JSON mode 的模型）后可重新实测再决定是否开启。

---

## 五、目录结构

```
backend/app/
  main.py            FastAPI 入口与全部 HTTP 端点
  env.py             极简 .env 加载器（标准库，终端环境变量优先）
  orchestrator.py    八阶段状态机（_heavy_lock 串行化重计算阶段）
  db.py              SQLite 任务库
  schemas.py         前后端共享契约（Pydantic）
  workers/
    downloader.py    yt-dlp 采集 + 代理视频 + 精准剪裁 + 富元数据
    asr.py           音频抽取 / demucs 分离 / mlx_whisper 隔离转写
    translator.py    百炼看图精翻（Pass 1 摘要 + Pass 2 双向滑窗批译）
    hardsub_ocr.py   画面硬字幕提取（ROI 灰度帧差切段 + 裁图 + 百炼视觉模型识字）
    ass_builder.py   ASS 字幕生成（自动折行 + 色块/描边双模式）
    renderer.py      ffmpeg 1080p 合成
frontend/src/
  App.tsx            页面编排与 SSE 订阅
  api/client.ts      后端 API 客户端
  types/api.ts       后端契约的强类型镜像
  components/        TopBar / TaskList / TaskDetail / SubtitleEditor / ExportPanel /
                     PublishMetaPanel / RemixStudio / RecipePreview …
  lib/               subtitleFit.ts（与后端同口径折行）/ clipboard.ts（复制降级）…
data/                运行时数据（SQLite + tasks 工作区，已 gitignore）
```

---

## 六、验收命令

### 6.1 事件流续传契约（v3.0-C）

事件流的**权威游标**是 `task_events.seq`（每任务从 1 递增）。三处对外口径：

| 接口 | 用途 | 关键字段 |
| --- | --- | --- |
| `GET /api/tasks/{id}/events` | SSE 事件流。**每条持久化事件都带 `id: <seq>` 行**（标准 SSE 续传游标）；实时进度帧 `seq=-1`，**不带 id 行**，避免把游标写成 -1 顶掉后续事件 | 查询参数 `after_seq` 与请求头 `Last-Event-ID` 二选一，**取较大者**续传 |
| `GET /api/tasks/{id}` | 任务详情 | `last_event_seq`：最新一条持久化事件的序号（0 = 尚无事件） |
| `GET /api/tasks/{id}/events/state` | 事件流权威状态快照（前端断线后先取它，避免空窗期误判） | `last_event_seq` / `last_event_type` / `terminal` / `terminal_seq` / `progress` / `current_stage` |

```bash
# 续传：只拿 Last-Event-ID 之后的事件
curl -sN -H "Last-Event-ID: 51" http://127.0.0.1:8000/api/tasks/<task_id>/events
# id: 52
# data: {"seq": 52, "type": "completed", ...}

# 状态快照
curl -s http://127.0.0.1:8000/api/tasks/<task_id>/events/state
```

- `tasks.last_event_seq` 与 `task_events` 的最大 `seq` **同事务写入**，每次启动自愈一次
  （只补仍为 0 的行），旧库补列后不会与 `/events/state` 口径打架。
- 未知任务返回 `404`。

### 6.2 冒烟命令

```bash
# 后端语法零错误
backend/.venv/bin/python -m compileall -q backend/app

# 前端类型检查 + 构建零错误
cd frontend && pnpm run build

# 后端冒烟（全部走临时目录，不污染 data/）
cd backend
.venv/bin/python smoke_m5.py        # 五端点 + capabilities + 发布文案路由 + v3.3 旧库自动补列
.venv/bin/python smoke_recipe_presets.py # 配方方案：CRUD/404/空名 422/倒序/重读一致/任务套用预设/旧任务零影响/旧库回填（离线）
.venv/bin/python smoke_hardsub_ocr.py  # 硬字幕 OCR：ROI 帧差切段/裁图封顶/Mock VL 分批/空串过滤/相似合并/临时目录清理/API 与编排契约 + 方案B：Apple Vision 真实识别/语种/时序合并/水印过滤/引擎调度/未译拦截（真 FFmpeg）
.venv/bin/python smoke_platform_subs.py # 平台原文轨：选原文轨/解析/仅存原文/剪裁重映射/下载器只抓原文轨/流水线跳过转写并进大模型精翻/API 契约（离线）
.venv/bin/python smoke_pipeline.py  # 八阶段状态机 + 成片渲染 + 剪裁闭环 + 日语场景
.venv/bin/python smoke_translator.py # 百炼看图精翻 + 发布文案离线自检（Mock 端点，不发网络请求）
.venv/bin/python smoke_asr.py       # whisper 后处理纯函数（幻觉过滤 / 弹性断句 / 日语拼接）
.venv/bin/python smoke_bailian_asr.py # 云端百炼 filetrans（本地 relay + mock 百炼）：句级保留 / 鬼畜清洗 / context 净化
.venv/bin/python smoke_ass.py       # ASS 编译（折行不溢出不劈词 / 色块与加粗 / 旧双语归一化）
.venv/bin/python smoke_delete.py    # 删任务端点（404/409/200 与副作用）
.venv/bin/python smoke_downloader.py # 采集层登录态/反爬/退避重试自检（离线，不发网络请求）
.venv/bin/python smoke_narration.py # 解说混剪：段内进度回调 + 字幕重映射 + 进度映射（真 ffmpeg）
.venv/bin/python smoke_wav_probe.py  # 百炼流式 WAV 占位头时长口径 + 头修复 + 超长护栏 + 端到端混剪
.venv/bin/python smoke_sse.py        # SSE 事件流：回放完整性 + 续传游标 + 终态断流 + 进度帧语义 + 状态快照 + 旧库回填
.venv/bin/python smoke_sse_http.py   # 事件流 HTTP 契约：id 行 + Last-Event-ID 续传 + last_event_seq + 状态快照（真起 uvicorn）
.venv/bin/python smoke_tiktok.py     # TikTok 平台轨：页面解析 / 语种归一 / 选流（短边）/ 下载管线 / 真实 yt-dlp callable 协议（离线）
.venv/bin/python smoke_bgm.py        # BGM 曲库：清单解析 / 取曲备料 / 配方解析 / 真 FFmpeg 混音（人声不被压低 + 短曲循环铺满）
.venv/bin/python smoke_cover.py      # 封面图：探针 / 清晰度选帧 / 抽帧 / 叠字合成 / 失败容错（真 FFmpeg + numpy，不发网络请求）
.venv/bin/python scripts/verify_tiktok_real.py "<tiktok-url>"  # 真机链路：下载 + 抓 TikTok 原文轨 + 百炼精翻（需要 .env 的 DASHSCOPE_API_KEY）
```

---

## 七、已知限制

- `mlx_whisper` 仅在 Apple Silicon 可用；转写跑在子进程，主服务进程不 import 它。
- `demucs`（人声分离）是**可选**依赖，会拉入 PyTorch（约数 GB），仅在
  `demucs_enabled=true` 且环境嘈杂时手动 `pip install demucs`。日韩重 BGM 综艺
  （如 SNL）可用 `KCLIP_DEFAULT_DEMUCS=1` 让新建任务默认勾选，或在新建任务弹窗
  里手动勾「人声分离」。片头垫音是 ASR 鬼畜幻听的主要来源，但 demucs 会明显拖慢
  音频阶段，非重噪节目保持默认关闭。
- 翻译依赖**云端百炼**：需要有效 API Key 与出网；`qwen3-vl-flash` 看片摘要阶段
  按抽帧数计费，5~8 分钟视频约 1 分钱。模型不支持图片输入时会自动降级为纯文本
  摘要，不会卡死流水线。
- **模型必须在你的业务空间已开通**：未开通时百炼返回 `HTTP 404 model_not_found`，
  流水线会明确提示「当前业务空间未开通模型 X」，请改 `.env` 的
  `KCLIP_LLM_MODEL`（可试 `qwen3-vl-flash` / `qwen3-vl-plus` / `qwen-flash`），
  而不是去换 Key。
- **百炼 TTS 返回的是流式 WAV**：`RIFF` 头里 `data` chunk 长度是占位值，用标准库
  `wave` 直读会把 6 秒旁白读成几小时，进而把画面撑成十几小时的超长片段。所有
  TTS 音频时长一律走 `backend/app/workers/wav_probe.py`（按文件实际字节数计算，
  并可就地修正占位头），禁止在别处再用 `wave.getnframes()` 读时长。
- 关键帧临时目录 `workdir/_keyframes` 在翻译结束（或异常）后必定清理，不残留磁盘。
- **平台原文轨模式只对带原文轨的视频有效**：YouTube 需提供对应语种的原文轨
  （人工字幕或自动字幕 `automatic_captions` 中的 `<语种>-orig`，如 `ko-orig` / `ja-orig`），
  不再要求 `zh-Hans` 自动翻译轨；找不到原文轨时命中「平台字幕轨缺失」并失败，
  此时请取消勾选改用转写+精译，或确认原片语种设置是否正确。平台原文轨的条目切分
  以平台轨自身时间轴为准，中文一律由百炼大模型精翻补齐，不再做原文-中文轨对齐。
- **画面硬字幕 OCR 模式（v3.12 方案 B）**：默认引擎为 macOS 原生 Apple Vision Framework
  本地 OCR（`vision_ocr.py`，需 `backend/requirements.txt` 中的 `pyobjc-framework-Vision`
  与 `pyobjc-framework-Quartz`，仅 macOS）；非 macOS 或未安装时自动回退百炼 VL（日志明示），
  也可用 `KCLIP_HARDSUB_ENGINE=bailian|vision` 强制指定。原片无硬字幕、字幕被裁剪出画面或
  ROI 预设没覆盖到字幕时识别结果为空并直接失败（不会回退到 ASR），此时请换
  `hardsub_roi`（`bottom` / `lower_mid` / `top` / `bottom_wide` / `full`）或改用语音转写。
  OCR 只抄写原文不翻译，原文语种由后续百炼大模型精翻补齐中文；成片保留原硬字幕不做遮挡，
  中文字幕的摆放位置需通过配方自行避让；OCR 在剪裁之后执行，时间轴天然对齐剪裁后的视频。
  翻译阶段若仍有行未获得中文译文，会保留原文并在任务上记录 `translation_warning`（审校页顶部
  黄色警告条），此时自动流水线停在审校关卡、渲染被拒绝；在审校页补齐译文并保存后警告自动清空。
  百炼 VL 回退链路下每批最多 6 张裁图、图像宽封顶 1280px，429/5xx 自动退避重试（0.5s/1.0s）；
  判为 BGM/噪音的字幕行不再整条剔除，保留原 id 并强制重译一次。
- **TikTok 原文轨依赖页面数据块**：TikTok 页面若返回风控空壳页（拿不到
  `__UNIVERSAL_DATA_FOR_REHYDRATION__`）或该视频本身没有字幕轨，会明确失败并提示，
  不静默回退到转写。此时可取消勾选改用转写 + 精译。字幕轨 URL 带时效签名，
  抓轨需带浏览器 UA + `Referer`，否则 CDN 返回 403。
- `yarn/pnpm install` 之外的产物（`node_modules/`、`dist/`、`data/`）不入库。
- `.env` 含真实密钥，**已在 `.gitignore` 中**，切勿手动 `git add`。
