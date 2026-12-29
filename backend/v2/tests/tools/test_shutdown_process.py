from __future__ import annotations

import json
import os
import shutil
import subprocess
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
EVIDENCE = ROOT / ".tmp" / "e3"
PROBE_IMAGE = "aria2deck-e3-probe:local"
APP_BUDGET_SECONDS = 30
COMPOSE_GRACE_SECONDS = 45
MAX_STOP_SECONDS = 47
WRITER_PACK_ID = 930001

_PROBE = r"""
import asyncio
import time
from pathlib import Path

import uvicorn

from aria2deck.bootstrap import create_app

scenario = __import__("sys").argv[1]
app = create_app()


async def stubborn_worker():
    print("E3_PROBE_READY scenario=stubborn-worker", flush=True)
    while True:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            print("E3_PROBE_WORKER_CANCEL_IGNORED worker=e3-stubborn-worker", flush=True)


async def stubborn_write(cancel_event):
    def write_and_wait():
        destination = Path("/app/backend/downloads/packs/prepared-930001.part")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"e3 incomplete archive")
        print("E3_PROBE_WRITER_THREAD_STARTED pack_id=930001", flush=True)
        time.sleep(120)

    await asyncio.to_thread(write_and_wait)


async def writer_owner():
    await app.state.pack_dispatcher._run_job(930001, stubborn_write)


if scenario == "stubborn-worker":
    app.state.supervisor.register("e3-stubborn-worker", stubborn_worker)
elif scenario == "stubborn-writer":
    app.state.supervisor.register("e3-writer-owner", writer_owner)
else:
    raise RuntimeError("unknown E3 probe scenario")

uvicorn.run(
    app,
    host="0.0.0.0",
    port=8001,
    ws_max_size=4096,
    access_log=False,
    log_level="info",
)
"""


def _require_compose() -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("进程级 E3 验收需要 Docker Compose")
    result = subprocess.run(  # noqa: S603  # 测试仅执行固定 Docker CLI
        [docker, "compose", "version"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip("进程级 E3 验收需要可用的 Docker Compose")


def _environment() -> dict[str, str]:
    return os.environ | {
        "ARIA2DECK_ARIA2_RPC_SECRET": "e3-worker-rpc-secret",
        "ARIA2DECK_CREDENTIAL_PEPPER": "e3-credential-pepper-" + "x" * 32,
        "ARIA2DECK_INITIAL_ADMIN_PASSWORD": "",
        "ARIA2DECK_SHUTDOWN_TIMEOUT_SECONDS": str(APP_BUDGET_SECONDS),
        "ARIA2DECK_STOP_GRACE_PERIOD": f"{COMPOSE_GRACE_SECONDS}s",
    }


def _compose(project: str, override: Path) -> list[str]:
    docker = shutil.which("docker")
    assert docker is not None
    return [
        docker,
        "compose",
        "--project-name",
        project,
        "--project-directory",
        str(ROOT),
        "-f",
        str(ROOT / "docker-compose.yml"),
        "-f",
        str(override),
    ]


def _run(command: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  # 命令仅由测试内的 Docker 参数组成
        command,
        env=_environment(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _write_probe(scenario: str) -> tuple[Path, str, str]:
    scenario_directory = EVIDENCE / scenario
    scenario_directory.mkdir(parents=True, exist_ok=True)
    probe = scenario_directory / "probe.py"
    probe.write_text(textwrap.dedent(_PROBE).lstrip(), encoding="utf-8")
    project = f"aria2deck-e3-{scenario}"
    container = f"e3-shutdown-{scenario}"
    override = scenario_directory / "compose.yaml"
    override.write_text(
        textwrap.dedent(
            f"""
            services:
              app:
                image: {PROBE_IMAGE}
                container_name: {container}
                restart: "no"
                network_mode: bridge
                pid: ""
                environment:
                  ARIA2DECK_DEBUG: "true"
                  ARIA2DECK_NGINX_LOCATIONS_FILE: ""
                  ARIA2DECK_SHUTDOWN_TIMEOUT_SECONDS: "{APP_BUDGET_SECONDS}"
                volumes:
                  - data:/app/backend/data
                  - downloads:/app/backend/downloads
                  - aria2-logs:/var/log/monitoring/aria2:ro
                  - nginx-logs:/var/log/monitoring/nginx:ro
                  - {probe}:/tmp/e3_probe.py:ro
                command:
                  ["uv", "run", "--no-sync", "python", "/tmp/e3_probe.py", "{scenario}"]
            volumes:
              data:
              downloads:
              aria2-logs:
              nginx-logs:
            """
        ).lstrip(),
        encoding="utf-8",
    )
    return override, project, container


def _exercise_shutdown(scenario: str, ready_marker: str, pending_markers: list[str]) -> None:
    _require_compose()
    override, project, container = _write_probe(scenario)
    compose = _compose(project, override)
    evidence = EVIDENCE / f"process-{scenario}.log"
    records: list[str] = []
    try:
        configured = _run([*compose, "config", "--format", "json"])
        records.extend(["$ docker compose config --format json", configured.stderr])
        assert configured.returncode == 0
        config = json.loads(configured.stdout)
        app = config["services"]["app"]
        assert app["environment"]["ARIA2DECK_SHUTDOWN_TIMEOUT_SECONDS"] == "30"
        assert app["stop_grace_period"] == "45s"
        records.append("应用等待预算=30s Compose停止窗口=45s")

        started = _run(
            [
                *compose,
                "up",
                "-d",
                "--no-deps",
                "--build",
                "--wait",
                "--wait-timeout",
                "60",
                "app",
            ],
            timeout=120,
        )
        records.extend(
            ["$ docker compose up -d --no-deps --build --wait app", started.stdout, started.stderr]
        )
        startup_logs = _run([*compose, "logs", "app"])
        records.extend(
            ["$ docker compose logs app（停止前）", startup_logs.stdout, startup_logs.stderr]
        )
        assert started.returncode == 0
        assert ready_marker in startup_logs.stdout

        stop_started = time.monotonic()
        stopped = _run([*compose, "stop", "app"], timeout=55)
        elapsed = time.monotonic() - stop_started
        records.extend(
            [
                "$ docker compose stop app",
                stopped.stdout,
                stopped.stderr,
                f"实测停止耗时={elapsed:.3f}s stop_command_exit={stopped.returncode}",
            ]
        )
        inspected = _run(["docker", "inspect", container])
        records.extend(["$ docker inspect", inspected.stderr])
        assert inspected.returncode == 0
        state = json.loads(inspected.stdout)[0]["State"]
        logs = _run([*compose, "logs", "app"])
        records.extend(["$ docker compose logs app（停止后）", logs.stdout, logs.stderr])

        exit_code = int(state["ExitCode"])
        if exit_code == 137:
            exit_reason = "Docker stop_grace_period 到期后 SIGKILL"
        elif exit_code == 143:
            exit_reason = "应用等待超时后完成退出（SIGTERM）"
        else:
            exit_reason = "应用正常退出"
        records.append(
            f"容器退出原因={exit_reason} exit_code={exit_code} status={state['Status']}"
        )
        assert stopped.returncode == 0
        assert elapsed <= MAX_STOP_SECONDS
        assert exit_code in {0, 137, 143}
        if exit_code == 137:
            assert elapsed >= 43.0, "Docker 兜底必须使用配置的 45 秒停止窗口"
        else:
            assert "Application shutdown complete" in logs.stdout
            assert "Finished server process" in logs.stdout
        assert state["Status"] == "exited"
        for marker in pending_markers:
            assert marker in logs.stdout
        assert "应用资源释放 resource=" not in logs.stdout
        print(
            f"scenario={scenario} app_budget=30s compose_grace=45s "
            f"stop_elapsed={elapsed:.3f}s exit_reason={exit_reason} exit_code={exit_code}"
        )
    finally:
        removed = _run([*compose, "down", "-v", "--remove-orphans"], timeout=60)
        records.extend(
            ["$ docker compose down -v --remove-orphans", removed.stdout, removed.stderr]
        )
        evidence.write_text("\n".join(records), encoding="utf-8")


@pytest.mark.timeout(120)
def test_compose_stop_is_bounded_for_a_stubborn_worker() -> None:
    _exercise_shutdown(
        "stubborn-worker",
        "E3_PROBE_READY scenario=stubborn-worker",
        ["后台任务停止超时 worker=e3-stubborn-worker", "workers=e3-stubborn-worker"],
    )


@pytest.mark.timeout(120)
def test_compose_stop_is_bounded_for_a_stubborn_writer() -> None:
    _exercise_shutdown(
        "stubborn-writer",
        f"E3_PROBE_WRITER_THREAD_STARTED pack_id={WRITER_PACK_ID}",
        [
            "后台任务停止超时 worker=e3-writer-owner",
            f"pack_ids={WRITER_PACK_ID}",
        ],
    )
