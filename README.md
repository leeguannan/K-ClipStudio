# K-ClipStudio

韩语长视频 → 中文二创成片工作台。针对 macOS Apple Silicon（M3 / 16GB / 512GB）调优的
**下载 → 音频 → 转写 → 翻译 → 人工校对 → 渲染** 全链路流水线。

- 后端：FastAPI + SQLite + SSE 实时进度
- 前端：React 19 + Vite + Tailwind（监控与二创控制台）
- 渲染：ffmpeg（`h264_videotoolbox` 硬件编码），1080p 竖屏 / 横屏
- 转写：`mlx_whisper` 端侧（Apple Silicon），跑在隔离子进程，用完即退，归还统一内存
- 翻译：本地 Ollama（默认 `qwen2.5:7b`）

项目仓库：<https://github.com/leeguannan/K-ClipStudio.git>

---

## 一、环境要求

| 组件 | 版本 | 说明 |
| --- | --- | --- |
| macOS | 13+ | Apple Silicon（M 系列），端侧转写依赖 Metal |
| Python | 3.11+ | 后端虚拟环境在 `backend/.venv` |
| Node.js | 20+ | 前端构建与开发服务器 |
| ffmpeg | **ffmpeg-full** | 必须带 `drawtext` + `ass` 滤镜，否则成片烧不上字幕 |
| Ollama | 0.5+ | 本地翻译模型服务 |

`brew install ffmpeg-full` 装出的二进制在 `/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg`，
后端会**优先**使用该路径（与状态栏探测同一份逻辑），无需手动配置环境变量。

```bash
brew install ffmpeg-full
ollama pull qwen2.5:7b
```

> 状态栏「字幕滤镜」芯片显示 `drawtext ✓ / ass ✓` 才代表可以出成片；
> 若显示 `✗`，请确认装的是 `ffmpeg-full` 而不是 `ffmpeg`。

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

## 三、流水线七阶段

| 阶段 | 做什么 | 关键产物 |
| --- | --- | --- |
| `DOWNLOADING` | yt-dlp 采集源视频 + 生成 480p 代理 | `proxy_480p.mp4` |
| `AUDIO_PROCESSING` | ffmpeg 抽 16kHz 单声道音频；`demucs_enabled` 时先分离人声 | `asr_input.wav` |
| `TRANSCRIBING` | 隔离子进程跑 mlx_whisper 出韩语字幕，**结束后立即删除临时 WAV** | `subtitles`（韩文） |
| `TRANSLATING` | 调本地 Ollama 批量翻译，模型用完即卸载（`keep_alive=0`） | `subtitles`（中韩双语） |
| `AWAITING_REVIEW` | 人工校对字幕与二创配方；**不占用重计算锁**，任务在此挂起 | — |
| `RENDERING` | 生成 ASS 字幕 → ffmpeg 合成 1080p 成片 | `out_1080p.mp4` |
| `COMPLETED` | 落库成片路径，前端可预览 / 下载 | — |

- **进度语义**：任务进度是**当前阶段的相对进度**（0-100），每阶段各自从 0 起算。
- **人工介入**：默认 `auto_pipeline=false`，流水线在 `AWAITING_REVIEW` 停下；
  校对后点「渲染」即从 `RENDERING` 续跑。`auto_pipeline=true` 时跳过等待直接出片。
- **失败即真失败**：任一阶段异常都会把任务置 `FAILED` 并保留 `current_stage`，
  绝不伪造产物、绝不自动跳过。可用「重试」从失败阶段断点续跑。

### 清理：清缓存 vs 删任务

两个动作都不可静默，必须在界面上明确点出来：

| 操作 | 入口 | 删什么 | 留什么 |
| --- | --- | --- | --- |
| 清缓存 | 成片导出面板「清理缓存」 | 原始大视频、音频等中间产物 | **保留成片** `out_1080p.mp4` |
| 删任务 | 任务列表卡片右上角垃圾桶 → 二次确认 | 任务记录、全部事件历史、**整个工作目录（含成片）** | 什么都不留 |

- 删任务走 `DELETE /api/tasks/{task_id}`，**连已渲染的成片一起删**，不可撤销。
- 运行中的任务拒绝删除（`409`），避免与正在写入的 ffmpeg 抢文件。
- 后端会校验工作目录必须落在 `data/tasks/` 之内，越界直接拒绝（防路径穿越）。

---

## 四、环境变量

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `KCLIP_WORKSPACE` | `<仓库>/data` | 素材工作区根目录（`tasks/<task_id>/`） |
| `KCLIP_DB_PATH` | `<仓库>/data/kclipstudio.db` | SQLite 任务库路径 |
| `KCLIP_FFMPEG` | 自动探测 | 指定 ffmpeg 可执行路径 |
| `KCLIP_ASR_MODEL` | `mlx-community/whisper-large-v3-turbo` | mlx_whisper 转写模型 |
| `KCLIP_OLLAMA_MODEL` | `qwen2.5:7b` | 翻译模型 |
| `KCLIP_OLLAMA_BASE_URL` | `http://localhost:11434` | Ollama 服务地址 |

---

## 五、目录结构

```
backend/app/
  main.py            FastAPI 入口与全部 HTTP 端点
  orchestrator.py    七阶段状态机（_heavy_lock 串行化重计算阶段）
  db.py              SQLite 任务库
  schemas.py         前后端共享契约（Pydantic）
  workers/
    downloader.py    yt-dlp 采集 + 代理视频
    asr.py           音频抽取 / demucs 分离 / mlx_whisper 隔离转写
    translator.py    Ollama 批量翻译
    ass_builder.py   ASS 字幕生成
    renderer.py      ffmpeg 1080p 合成
frontend/src/
  App.tsx            页面编排与 SSE 订阅
  api/client.ts      后端 API 客户端
  types/api.ts       后端契约的强类型镜像
  components/        TopBar / TaskList / TaskDetail / SubtitleEditor / ExportPanel …
data/                运行时数据（SQLite + tasks 工作区，已 gitignore）
```

---

## 六、验收命令

```bash
# 后端语法零错误
backend/.venv/bin/python -m compileall -q backend/app

# 前端类型检查 + 构建零错误
cd frontend && pnpm run build

# 后端冒烟（全部走临时目录，不污染 data/）
cd backend
.venv/bin/python smoke_m5.py        # 五个预留端点 + capabilities
.venv/bin/python smoke_pipeline.py  # 七阶段状态机 + 成片渲染
.venv/bin/python smoke_translator.py # 翻译熔断与降级
.venv/bin/python smoke_delete.py    # 删任务端点（404/409/200 与副作用）
```

---

## 七、已知限制

- `mlx_whisper` 仅在 Apple Silicon 可用；转写跑在子进程，主服务进程不 import 它。
- `demucs`（人声分离）是**可选**依赖，会拉入 PyTorch（约数 GB），仅在
  `demucs_enabled=true` 且环境嘈杂时手动 `pip install demucs`。
- `yarn/pnpm install` 之外的产物（`node_modules/`、`dist/`、`data/`）不入库。
