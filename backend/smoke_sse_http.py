"""事件流 HTTP 契约冒烟：SSE id 行、Last-Event-ID 续传、last_event_seq、状态快照。

本脚本在**真实 HTTP 层**验证 v3.0-C 的三项契约增强（backend/app/main.py）：

1. ``GET /api/tasks/{id}/events`` 的每一帧持久化事件都带标准 ``id: <seq>`` 行，
   实时进度帧（seq=-1）**不带** id 行——否则游标会被写成 -1，把后续事件顶掉；
2. 客户端用 ``Last-Event-ID`` 请求头续传时，服务端从该序号之后接着推，
   不重复、不漏事件；
3. ``GET /api/tasks/{id}`` 带 ``last_event_seq``；新增
   ``GET /api/tasks/{id}/events/state`` 返回事件流权威状态快照
   （最新游标 + 是否终态）。

SSE 是长连接：读完需要的帧就主动断开，**不能等服务端关流**（历史回放结束后
服务端会转入实时订阅并一直挂着）。读操作一律带显式超时兜底。

跑法：``cd backend && .venv/bin/python smoke_sse_http.py``
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="kclip-sse-http-"))
os.environ["KCLIP_DB_PATH"] = str(TMP / "sse_http.db")
os.environ["KCLIP_WORKSPACE"] = str(TMP / "workspace")

BACKEND_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BACKEND_DIR))

from app.db import Database  # noqa: E402
from app.schemas import EventType, TaskStatus  # noqa: E402

FAILED: list[str] = []
TASK_ID = "sse-http-0001"
# 读超时：SSE 长连接下，客户端拿够帧就断开；超时只作为「服务端没给数据」的兜底。
READ_TIMEOUT_S = 5.0


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{'  -> ' + detail if detail else ''}", flush=True)
    if not ok:
        FAILED.append(name)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _seed() -> None:
    """预置任务与历史事件（写完即关闭，避免与 uvicorn 子进程争 sqlite 写锁）。"""
    db = Database()
    await db.connect()
    await db.create_task(TASK_ID, "https://example.com/x", str(TMP / "work"), None)
    await db.update_task(task_id=TASK_ID, status=TaskStatus.COMPLETED, progress=100.0)
    await db.append_event(TASK_ID, EventType.LOG, "任务已创建")
    await db.append_event(TASK_ID, EventType.STAGE_CHANGE, "阶段：下载采集")
    await db.append_event(TASK_ID, EventType.LOG, "下载完成")
    await db.append_event(TASK_ID, EventType.COMPLETED, "任务完成")
    await db.close()


async def _read_sse(client, url: str, headers: dict | None = None, want: int = 10):
    """读 SSE 流的前 want 个 data 帧。

    返回 ``(id_lines, data_payloads)``。SSE 是长连接：拿到足够帧就主动断开，
    绝不等到服务端关流（否则测试会一直挂着）。读超时按「已读到的帧」返回。
    """
    id_lines: list[str] = []
    payloads: list[dict] = []
    try:
        async with client.stream("GET", url, headers=headers or {}) as response:
            if response.status_code != 200:
                return id_lines, payloads
            async for line in response.aiter_lines():
                if line.startswith("id: "):
                    id_lines.append(line[4:])
                elif line.startswith("data: "):
                    payloads.append(json.loads(line[6:]))
                    if len(payloads) >= want:
                        break
    except Exception as exc:  # 读超时/连接中断：按已读到的内容判定
        print(f"  （SSE 读取结束：{type(exc).__name__}，已读到 {len(payloads)} 帧）", flush=True)
    return id_lines, payloads


async def _wait_ready(base: str, proc: subprocess.Popen) -> bool:
    """轮询 /health 等子进程就绪。

    用 /health 而不是 /api/system/capabilities：后者会真实探测 ffmpeg 与工作目录，
    环境不齐时会 500，那是环境问题不是「进程没起来」，拿它当就绪信号会误判。
    """
    import httpx

    loop = asyncio.get_running_loop()
    deadline = loop.time() + 30
    while loop.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                response = await client.get(f"{base}/health")
                if response.status_code == 200:
                    return True
        except Exception:
            await asyncio.sleep(0.3)
    return False


async def _run_checks(base: str) -> None:
    import httpx

    timeout = httpx.Timeout(10.0, read=READ_TIMEOUT_S, connect=5.0, write=5.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        # ---- 1. SSE 帧带 id 行 ----
        id_lines, payloads = await _read_sse(
            client, f"{base}/api/tasks/{TASK_ID}/events?after_seq=0", want=4
        )
        check(
            "SSE 回放 4 帧历史事件",
            len(payloads) == 4,
            f"frames={len(payloads)}",
        )
        check(
            "SSE 每帧持久化事件都带 id 行",
            len(id_lines) == len(payloads),
            f"id 行 {len(id_lines)} 条 / data 帧 {len(payloads)} 条",
        )
        check(
            "id 行的序号与事件 seq 一一对应",
            id_lines == [str(p["seq"]) for p in payloads],
            f"id 行={id_lines}",
        )

        # ---- 2. Last-Event-ID 续传 ----
        _, payloads = await _read_sse(
            client,
            f"{base}/api/tasks/{TASK_ID}/events?after_seq=0",
            headers={"Last-Event-ID": "2"},
            want=2,
        )
        seqs = [p["seq"] for p in payloads]
        check(
            "Last-Event-ID 头续传：只给该序号之后的事件",
            seqs == [3, 4],
            f"seqs={seqs}",
        )

        _, payloads = await _read_sse(
            client,
            f"{base}/api/tasks/{TASK_ID}/events?after_seq=3",
            headers={"Last-Event-ID": "1"},
            want=1,
        )
        seqs = [p["seq"] for p in payloads]
        check(
            "Last-Event-ID 与 after_seq 取较大者",
            seqs == [4],
            f"seqs={seqs}",
        )

        # ---- 3. last_event_seq ----
        detail = await client.get(f"{base}/api/tasks/{TASK_ID}")
        check(
            "GET /api/tasks/{id} 返回 200",
            detail.status_code == 200,
            str(detail.status_code),
        )
        payload = detail.json()
        check(
            "GET /api/tasks/{id} 带 last_event_seq",
            payload.get("last_event_seq") == 4,
            f"last_event_seq={payload.get('last_event_seq')}",
        )

        # ---- 4. 事件流状态快照 ----
        state_resp = await client.get(f"{base}/api/tasks/{TASK_ID}/events/state")
        check(
            "GET /events/state 返回 200",
            state_resp.status_code == 200,
            str(state_resp.status_code),
        )
        state = state_resp.json()
        check(
            "状态快照给出最新游标",
            state.get("last_event_seq") == 4,
            f"last_event_seq={state.get('last_event_seq')}",
        )
        check(
            "状态快照识别终态",
            state.get("terminal") is True and state.get("terminal_seq") == 4,
            f"terminal={state.get('terminal')} terminal_seq={state.get('terminal_seq')}",
        )
        check(
            "状态快照带最新事件类型",
            state.get("last_event_type") == "completed",
            f"last_event_type={state.get('last_event_type')}",
        )
        check(
            "状态快照带任务状态",
            state.get("task_status") == "COMPLETED",
            f"task_status={state.get('task_status')}",
        )

        missing = await client.get(f"{base}/api/tasks/does-not-exist/events/state")
        check(
            "未知任务的 /events/state 返回 404",
            missing.status_code == 404,
            str(missing.status_code),
        )


async def main() -> int:
    await _seed()

    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    python = str(BACKEND_DIR / ".venv" / "bin" / "python")
    if not Path(python).exists():
        python = sys.executable

    env = dict(os.environ)
    env["KCLIP_DB_PATH"] = str(TMP / "sse_http.db")
    env["KCLIP_WORKSPACE"] = str(TMP / "workspace")
    # 工作目录必须存在：能力探测会真实访问它，缺目录会让 /api/system/capabilities 500。
    (TMP / "workspace").mkdir(parents=True, exist_ok=True)
    log_path = TMP / "uvicorn.log"
    log_file = log_path.open("wb")
    proc = subprocess.Popen(
        [
            python,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(BACKEND_DIR),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        # 独立进程组：收尾时整组强杀，避免 uvicorn 因长连接挂住而不退出。
        start_new_session=True,
    )

    try:
        if not await _wait_ready(base, proc):
            check("uvicorn 子进程启动", False, "超时未就绪")
            print(log_path.read_text(errors="replace")[-1500:], flush=True)
            return 1
        check("uvicorn 子进程启动", True, base)
        await asyncio.wait_for(_run_checks(base), timeout=90)
    except asyncio.TimeoutError:
        check("HTTP 契约检查在 90 秒内完成", False, "整体超时")
        print(log_path.read_text(errors="replace")[-1500:], flush=True)
        return 1
    finally:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
            proc.wait(timeout=10)
        log_file.close()

    if FAILED:
        print(f"\nSSE HTTP SMOKE FAILED —— {len(FAILED)} 项未通过：{FAILED}", flush=True)
        return 1
    print("\nSSE HTTP SMOKE OK —— 全部通过", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
