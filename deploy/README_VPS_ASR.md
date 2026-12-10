# VPS 临时音频中转服务（K-ClipStudio 云端 ASR）

`vps_asr_relay.py` 是 K-ClipStudio v3.1「ASR 与翻译质量专项升级」的一个零件，
用来打通 **本机音频 → 阿里云百炼 `qwen3-asr-flash-filetrans`** 这条链路。

- **零依赖**：只用 Python 3 标准库，VPS 上不需要 `pip install` 任何东西。
- **纯 IP 可用**：不需要域名、不需要备案、不需要 HTTPS 证书。
- **一次性文件**：转写结束立刻删除；进程被 kill 也有 TTL 兜底清理。

---

## 1. 它解决什么问题

百炼的长音频 ASR 是**异步**接口，提交任务时必须提供一个公网可下载的 `file_url`，
由百炼的服务器**主动去拉**音频。K-ClipStudio 跑在开发者 Mac 上，本机没有稳定
公网入口，于是这条链路在纯本地方案里断在这里：

```
Mac(本机)  ──上传──▶  VPS(公网 IP)  ──百炼来拉──▶  阿里云百炼
     ▲                                                │
     └────────────  字幕结果 JSON  ◀────────────────────┘
```

中转服务就是中间那一格：它只当一次性的「文件寄存柜」，不做任何转写、不做内容
处理、不长期留痕。

---

## 2. 最简启动（纯 IP VPS）

假设 VPS 是 `114.66.48.82`，Python 3.10+ 已在（Ubuntu 22.04/24.04 自带）：

```bash
# 1) 生成一个鉴权密钥并保存（只保存一次，后面要用它配后端）
python3 -c 'import secrets; print(secrets.token_urlsafe(32))' | tee /root/kclip_asr_relay_token

# 2) 放服务文件
mkdir -p /opt/kclip-asr-relay
cp vps_asr_relay.py /opt/kclip-asr-relay/

# 3) 起服务（前台跑，先验证）
export RELAY_TOKEN="$(cat /root/kclip_asr_relay_token)"
python3 /opt/kclip-asr-relay/vps_asr_relay.py \
  --host 0.0.0.0 --port 8089 \
  --public-base-url http://114.66.48.82:8089
```

看到这行日志即代表启动成功：

```
中转服务已启动 http://0.0.0.0:8089（tmp=/tmp/kclip_asr_relay ttl=1800s max=104857600B ext=mp3）
```

`--public-base-url` 留空也可以——服务会按请求的 `Host` 头自动拼直链。
但**显式写上**更稳：百炼侧拿到的 URL 就固定是公网 IP 形式，不会因为 Host 头
异常变成内网地址。

### 参数 / 环境变量对照

| CLI 参数 | 环境变量 | 默认值 | 说明 |
|---|---|---|---|
| `--host` | `RELAY_HOST` | `0.0.0.0` | 监听地址 |
| `--port` | `RELAY_PORT` | `8089` | 监听端口 |
| `--token` | `RELAY_TOKEN` | — | **必填**，未配置直接拒绝启动 |
| `--public-base-url` | `PUBLIC_BASE_URL` | 空（按 Host 自动拼） | 对外暴露基址 |
| `--tmp-dir` | `RELAY_TMP_DIR` | `/tmp/kclip_asr_relay` | 临时目录 |
| `--ttl` | `RELAY_TTL_SECONDS` | `1800` | 文件过期秒数 |
| `--cleanup-interval` | `RELAY_CLEANUP_INTERVAL` | `60` | 清理线程扫描间隔 |
| `--max-bytes` | `RELAY_MAX_BYTES` | `104857600`（100MB） | 单文件上限 |
| `--allow-ext` | `RELAY_ALLOW_EXT` | `mp3` | 允许的扩展名，逗号分隔 |

---

## 3. systemd 守护

> **坑位提醒**：若在 unit 里写 `ReadWritePaths=/tmp/kclip_asr_relay`，而该目录
> **尚不存在**，systemd 会在挂载命名空间阶段直接失败：
> `Failed to set up mount namespacing: … No such file or directory`，
> 进程退出码 `226/NAMESPACE`，`ExecStartPre` 也救不了（它发生在命名空间之后）。
> 正确做法是用 `StateDirectory=kclip-asr-relay`——systemd 会自动创建并管理
> `/var/lib/kclip-asr-relay`，权限与生命周期都不用自己操心。

```bash
cat >/etc/systemd/system/kclip-asr-relay.service <<'EOF'
[Unit]
Description=K-ClipStudio ASR audio relay (temporary file host for DashScope)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/kclip-asr-relay
EnvironmentFile=/etc/kclip-asr-relay.env
ExecStart=/usr/bin/python3 /opt/kclip-asr-relay/vps_asr_relay.py \
  --host 0.0.0.0 --port 8089 --public-base-url http://114.66.48.82:8089
Restart=always
RestartSec=3
# 临时目录：由 systemd 自动创建 /var/lib/kclip-asr-relay（避免 226/NAMESPACE）
StateDirectory=kclip-asr-relay
StateDirectoryMode=0700
# 安全加固：除临时目录外不给写权限
NoNewPrivileges=true
PrivateTmp=false
ProtectSystem=full
ProtectHome=true
ReadWritePaths=/var/lib/kclip-asr-relay

[Install]
WantedBy=multi-user.target
EOF

# 密钥单独放 env 文件（权限 600），不要写进 unit 文件
cat >/etc/kclip-asr-relay.env <<'EOF'
RELAY_TOKEN=把上面生成的密钥粘在这里
RELAY_TMP_DIR=/var/lib/kclip-asr-relay
PUBLIC_BASE_URL=http://114.66.48.82:8089
EOF
chmod 600 /etc/kclip-asr-relay.env

systemctl daemon-reload
systemctl enable --now kclip-asr-relay
systemctl status kclip-asr-relay --no-pager
```

> `PrivateTmp=false` 是必须的：默认的私有 `/tmp` 会让服务写进一个
> 命名空间隔离的目录，与 `ReadWritePaths` 的实际路径对不上。
> 若坚持把临时目录放在 `/tmp`，就必须先手工 `mkdir -p` 且保证它不会被清理。

---

## 4. 防火墙放行

```bash
# Ubuntu (ufw)
ufw allow 8089/tcp comment 'K-ClipStudio ASR relay'

# CentOS / RHEL (firewalld)
# firewall-cmd --permanent --add-port=8089/tcp && firewall-cmd --reload
```

放行后确认端口在公网可达（**从另一台机器测**，别在 VPS 本机自测）：

```bash
# 在你自己的电脑上
curl -sS -m 10 http://114.66.48.82:8089/health
# 期望：{"ok": true}
```

如果连不上，依次排查：云厂商安全组 → VPS 防火墙 → `systemctl status` → 监听地址
是不是 `127.0.0.1`（必须是 `0.0.0.0` 或 VPS 的内网 IP）。

---

## 5. curl 验证全链路

```bash
BASE=http://114.66.48.82:8089
TOKEN="$(cat /root/kclip_asr_relay_token)"   # 本机则是从配置里取

# ① 健康检查（不校验 token，且不回显 token）
curl -sS $BASE/health
# {"ok": true}

# ② 未授权上传 → 401
curl -sS -o /dev/null -w '%{http_code}\n' -X POST --data-binary @a.mp3 $BASE/upload
# 401

# ③ 授权上传 → 拿到一次性直链
curl -sS -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: audio/mpeg" \
  -H "X-File-Name: a.mp3" \
  --data-binary @a.mp3 $BASE/upload
# {"file_id": "3f2a....mp3", "url": "http://114.66.48.82:8089/files/3f2a....mp3"}

# ③' multipart 写法（curl -F）同样支持
curl -sS -X POST -H "Authorization: Bearer $TOKEN" -F "file=@a.mp3" $BASE/upload

# ④ 下载（不需要 token，百炼侧就是这条路径）
curl -sS -o /dev/null -w '%{http_code} %{size_download}\n' $BASE/files/<file_id>.mp3
# 200 <字节数>

# ⑤ HEAD：看 Content-Type / Content-Length / Accept-Ranges
curl -sSI $BASE/files/<file_id>.mp3

# ⑥ Range 请求（百炼下载器可能带）
curl -sS -r 0-9 -o /dev/null -w '%{http_code} %{size_download}\n' \
  $BASE/files/<file_id>.mp3
# 206 10

# ⑦ 删除（转写结束必须调用；失败只影响残留清理，不阻断主流程）
curl -sS -X DELETE -H "Authorization: Bearer $TOKEN" $BASE/files/<file_id>.mp3
# {"ok": true, "file_id": "..."}
```

---

## 6. 后端配置

仓库根目录 `.env`（或 `.env.example` 模板）：

```bash
# 云端 ASR 引擎（auto / bailian_filetrans / mlx_whisper）
KCLIP_ASR_ENGINE=bailian_filetrans
# 中转服务地址（VPS 公网 IP + 端口）
KCLIP_ASR_RELAY_URL=http://114.66.48.82:8089
# 与 VPS 上 RELAY_TOKEN 一致
KCLIP_ASR_RELAY_TOKEN=与VPS上相同的密钥
# 百炼 ASR 模型与超时
KCLIP_ASR_BAILIAN_MODEL=qwen3-asr-flash-filetrans
KCLIP_ASR_TIMEOUT=600
```

`KCLIP_ASR_ENGINE=auto` 时：只要 `DASHSCOPE_API_KEY` 与 `KCLIP_ASR_RELAY_URL`
都非空就自动走云端，否则回退本地 `mlx-whisper`——中转服务临时挂了不会让整条
流水线停摆。

---

## 7. 运维与安全

- **临时文件**：上传即落 `<RELAY_TMP_DIR>/<uuid>.mp3`，后端在 `finally`
  里必定调用 `DELETE` 删除；TTL（默认 30 分钟）兜底清理孤儿文件。
  默认目录是 `/tmp/kclip_asr_relay`；若用 systemd + `StateDirectory` 方案
  （推荐），实际路径是 `/var/lib/kclip-asr-relay`。
- **下载无鉴权**是刻意设计：百炼服务器不会带我们的 Token，靠 128-bit 随机
  UUID 防猜测，文件名正则严格锚定，杜绝路径穿越。
- **Token 权限**：`/etc/kclip-asr-relay.env` 设为 `600`；不要把 Token 写进
  仓库、脚本日志或前端可见的接口。
- **日志**：`journalctl -u kclip-asr-relay -f`；服务不会回显 Token。
- **换 Token**：改 env 文件后 `systemctl restart kclip-asr-relay`，并同步更新
  本地 `.env` 的 `KCLIP_ASR_RELAY_TOKEN`。
- **停用**：`systemctl disable --now kclip-asr-relay` + `ufw delete allow 8089/tcp`
  + `rm -rf /var/lib/kclip-asr-relay`。

---

## 8. 已部署实例（2026-12-10）

本文档配套的中转服务已经部署到 Gary 的 82 号 VPS，当前可用：

| 项 | 值 |
|---|---|
| 公网地址 | `http://114.66.48.82:8089`（`PUBLIC_BASE_URL` 同值） |
| 脚本 | `/opt/kclip-asr-relay/vps_asr_relay.py` |
| 配置 | `/etc/kclip-asr-relay.env`（600） |
| 临时目录 | `/var/lib/kclip-asr-relay`（`StateDirectory=kclip-asr-relay` 自动创建） |
| systemd | `kclip-asr-relay.service`（enabled + active，`Restart=always`） |
| 防火墙 | ufw 已放行 `8089/tcp`（v4 + v6） |
| TTL / 上限 | 1800 秒 / 100 MB / 白名单 `mp3,wav,m4a` |

**实测结论**（Mac + 141 双外部源）：

- `GET /health` → `200 {"ok": true}`；
- 未授权 `POST /upload` / `DELETE` → `401`；
- 授权上传 → 返回 32 位 hex UUID 直链；`HEAD` → 200 + 正确
  `Content-Type` / `Content-Length` / `Accept-Ranges: bytes`；
- `GET` 下载字节与本地文件 `cmp` 完全一致；
- `Range: bytes=0-9` → `206 Partial Content` + 正确 `Content-Range`；
- `DELETE` → `200 {"ok": true, ...}`，随即 `GET` → `404`；
- 同机 91 视频站 `http://114.66.48.82:9191/` 复测 200，未受影响。

**踩坑记录**：首次用 `ReadWritePaths=/tmp/kclip_asr_relay` 部署，服务反复
`226/NAMESPACE` 起不来——`ReadWritePaths` 指向的目录必须**事先存在**，
而 `ExecStartPre` 在命名空间建立之后才执行，救不了。改为
`StateDirectory=kclip-asr-relay` 后由 systemd 自动建目录，问题消失。

### 8.1 版本同步记录

| 时间 | 动作 | 校验 |
|---|---|---|
| 2026-12-10 17:13 | 首次部署（commit `300656b`） | Mac + 141 双外部源实测全通 |
| 2026-12-10 18:57 | 同步 keep-alive 请求体消费修复（commit `281fd9b`） | `sha256` 线上 = 仓库 `b5e3d0b3e3e9…`；公网复验 16 项全通；旧版备份 `vps_asr_relay.py.bak.20261210185724` |

**keep-alive 缺陷（2026-12-10 修复）**：旧版 `_handle_upload()` 先鉴权后读
body，未授权上传直接 401 返回、**不消费请求体**。HTTP/1.1 keep-alive 下，
残留字节留在连接缓冲里，被下一条请求当成请求行解析，表现为
`501 Unsupported method ('<残留字节>DELETE')`——客户端在同一连接上做完
「未授权上传」再发任何请求都会踩到。

修复：新增 `_content_length()` / `_drain_body()`，所有会提前返回的错误
路径先读完请求体（超限与非法 `Content-Length` 则断开连接，不读巨量
无用字节）。回归由 `backend/smoke_bailian_asr.py` 的「未授权删除返回 401」
断言守住（同连接复用），并用旧版/新版对拍脚本验证过：旧版 501、新版 401。

回滚：`systemctl disable --now kclip-asr-relay` +
`ufw delete allow 8089/tcp` + `rm -rf /var/lib/kclip-asr-relay`。

