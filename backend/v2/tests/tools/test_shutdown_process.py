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

_RECOVERY_PROBE = r"""
import asyncio
import hashlib
import json
import sqlite3
import sys
import threading
import time
import traceback
import zipfile
from pathlib import Path

import uvicorn

from aria2deck.application.packs.models import ArchiveSource
from aria2deck.bootstrap import create_app
from aria2deck.domain.packs import PackStep, PreparedOutput
from aria2deck.infrastructure.archive_writer import ArchiveWriter
from aria2deck.infrastructure.content_store import DownloadContentStore
from aria2deck.infrastructure.sqlite.engine import SQLiteDatabase
from aria2deck.infrastructure.sqlite.repositories.accounts import AccountRepository
from aria2deck.infrastructure.sqlite.repositories.content import ContentRepository
from aria2deck.infrastructure.sqlite.repositories.packs import PackRepository
from aria2deck.infrastructure.sqlite.repositories.quota import QuotaRepository
from aria2deck.infrastructure.sqlite.unit_of_work import SQLiteUnitOfWork

ROOT = Path("/app/backend/downloads")
DATABASE = Path("/app/backend/data/v2.db")


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot(pack_id):
    connection = sqlite3.connect(DATABASE, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        job = connection.execute(
            '''
            SELECT id, status, step, step_progress, retry_count, prepared_path,
                   prepared_size, prepared_digest, output_content_id, error_code
            FROM pack_jobs WHERE id = ?
            ''',
            (pack_id,),
        ).fetchone()
        if job is None:
            raise RuntimeError(f"pack job {pack_id} does not exist")
        output = connection.execute(
            '''
            SELECT co.id AS content_id, co.storage_path, co.digest, co.size,
                   co.deletion_state, uf.id AS user_file_id, uf.display_name
            FROM pack_jobs AS pj
            LEFT JOIN content_objects AS co ON co.id = pj.output_content_id
            LEFT JOIN user_files AS uf
              ON uf.content_id = co.id AND uf.user_id = pj.owner_id
            WHERE pj.id = ?
            ''',
            (pack_id,),
        ).fetchone()
        part_references = connection.execute(
            '''
            SELECT COUNT(*) FROM user_files AS uf
            JOIN content_objects AS co ON co.id = uf.content_id
            WHERE co.storage_path LIKE '%.part'
            '''
        ).fetchone()[0]
    finally:
        connection.close()

    part_relative = job["prepared_path"] or f"packs/prepared-{pack_id}.part"
    part = ROOT.joinpath(*part_relative.split("/"))
    part_exists = part.is_file()
    part_zip_valid = False
    if part_exists:
        try:
            with zipfile.ZipFile(part) as archive:
                part_zip_valid = archive.testzip() is None
        except (OSError, zipfile.BadZipFile):
            pass
    output_result = None
    if output["content_id"] is not None:
        output_path = ROOT.joinpath(*output["storage_path"].split("/"))
        output_exists = output_path.is_file()
        zip_valid = False
        zip_entries = []
        if output_exists:
            try:
                with zipfile.ZipFile(output_path) as archive:
                    zip_valid = archive.testzip() is None
                    zip_entries = archive.namelist()
            except (OSError, zipfile.BadZipFile):
                pass
        output_result = {
            "content_id": output["content_id"],
            "storage_path": output["storage_path"],
            "registered_digest": output["digest"],
            "registered_size": output["size"],
            "deletion_state": output["deletion_state"],
            "user_file_id": output["user_file_id"],
            "display_name": output["display_name"],
            "exists": output_exists,
            "actual_size": output_path.stat().st_size if output_exists else None,
            "actual_digest": file_digest(output_path) if output_exists else None,
            "zip_valid": zip_valid,
            "zip_entries": zip_entries,
        }
    return {
        "pack_id": job["id"],
        "status": job["status"],
        "step": job["step"],
        "step_progress": job["step_progress"],
        "retry_count": job["retry_count"],
        "prepared_path": job["prepared_path"],
        "prepared_size": job["prepared_size"],
        "prepared_digest": job["prepared_digest"],
        "output_content_id": job["output_content_id"],
        "error_code": job["error_code"],
        "part_exists": part_exists,
        "part_size": part.stat().st_size if part_exists else None,
        "part_digest": file_digest(part) if part_exists else None,
        "part_zip_valid": part_zip_valid,
        "part_download_references": part_references,
        "remaining_parts": sorted(
            path.relative_to(ROOT).as_posix() for path in ROOT.glob("packs/*.part")
        ),
        "output": output_result,
    }


def print_snapshot(pack_id):
    current = snapshot(pack_id)
    print("E3_RECOVERY_SNAPSHOT " + json.dumps(current, sort_keys=True), flush=True)


async def await_terminal(pack_id):
    deadline = time.monotonic() + 40
    previous = None
    while True:
        current = snapshot(pack_id)
        encoded = json.dumps(current, sort_keys=True)
        if encoded != previous:
            print("E3_RECOVERY_OBSERVATION " + encoded, flush=True)
            previous = encoded
        if current["status"] in {"done", "failed", "cancelled"}:
            print("E3_RECOVERY_FINAL " + encoded, flush=True)
            return
        if time.monotonic() >= deadline:
            print("E3_RECOVERY_FINAL " + encoded, flush=True)
            raise TimeoutError(f"pack job {pack_id} did not converge within 40 seconds")
        await asyncio.sleep(0.05)


async def seed(app, scenario, state_path):
    database = SQLiteDatabase(DATABASE)
    try:
        now_ms = time.time_ns() // 1_000_000
        payload = f"E3 recovery source for {scenario}\n".encode()
        source_path = ROOT / "objects" / "file-e3-recovery-source"
        source_path.parent.mkdir(parents=True, exist_ok=True)
        source_path.write_bytes(payload)
        source_digest = hashlib.sha256(payload).hexdigest()
        async with SQLiteUnitOfWork(database) as uow:
            user_id = await AccountRepository(uow.connection).create_user(
                username=f"e3-{scenario}",
                password_hash="e3-test-only-not-a-login-credential",
                is_admin=True,
                quota_bytes=100 * 1024 * 1024,
                now_ms=now_ms,
            )
            content = ContentRepository(uow.connection)
            content_id = await content.create_object(
                kind="file",
                digest=source_digest,
                size=len(payload),
                storage_path="objects/file-e3-recovery-source",
                now_ms=now_ms,
            )
            file_id = await content.add_user_file(
                user_id=user_id,
                content_id=content_id,
                display_name="source.txt",
                now_ms=now_ms,
            )
            await QuotaRepository(uow.connection).rebuild(user_id)

        pack_id = await app.state.pack_admission.create(
            user_id,
            user_file_ids=[file_id],
            output_name="recovered.zip",
            delete_source=False,
        )
        async with SQLiteUnitOfWork(database) as uow:
            repository = PackRepository(uow.connection)
            claimed = await repository.claim_next_pending(now_ms=now_ms)
            if claimed != pack_id:
                raise RuntimeError(f"expected to claim {pack_id}, got {claimed}")
            advanced = await repository.update_step(
                pack_id,
                from_step=PackStep.VALIDATING,
                to_step=PackStep.COMPRESSING,
                now_ms=now_ms,
            )
            if not advanced:
                raise RuntimeError("failed to inject compressing state")
            if scenario == "recovery-prepared":
                advanced = await repository.update_step(
                    pack_id,
                    from_step=PackStep.COMPRESSING,
                    to_step=PackStep.VERIFYING,
                    now_ms=now_ms,
                )
                if not advanced:
                    raise RuntimeError("failed to inject verifying state")

        part_relative = f"packs/prepared-{pack_id}.part"
        part = ROOT.joinpath(*part_relative.split("/"))
        part.parent.mkdir(parents=True, exist_ok=True)
        if scenario == "recovery-partial":
            part.write_bytes(b"e3 incomplete archive")
        elif scenario == "recovery-prepared":
            store = DownloadContentStore(ROOT)
            async with SQLiteUnitOfWork(database) as uow:
                repository = PackRepository(uow.connection)
                job = await repository.get_job(pack_id)
                sources = await repository.list_admission_sources(
                    user_id=user_id, user_file_ids=[file_id]
                )
            await ArchiveWriter().write_archive(
                part,
                sources=[
                    ArchiveSource(
                        display_name=sources[0].display_name,
                        root=store.physical_path(sources[0].storage_path),
                        kind=sources[0].kind,
                    )
                ],
                pack_format=job.pack_format,
                compression_level=app.state.settings_service.current().pack_compression_level,
                compression_threads=1,
                max_output_bytes=job.reserved_bytes,
                min_free_bytes=0,
                cancel_event=threading.Event(),
            )
            size, digest = await store.verify_prepared(part_relative)
            async with SQLiteUnitOfWork(database) as uow:
                await PackRepository(uow.connection).set_prepared(
                    pack_id,
                    PreparedOutput(part_relative, size, digest),
                    now_ms=now_ms,
                )
        else:
            raise RuntimeError(f"unknown recovery scenario {scenario}")

        seeded = {
            "scenario": scenario,
            "pack_id": pack_id,
            "user_id": user_id,
            "source_digest": source_digest,
            "snapshot": snapshot(pack_id),
        }
        state_path.write_text(json.dumps(seeded, sort_keys=True), encoding="utf-8")
        print("E3_RECOVERY_SEEDED " + json.dumps(seeded, sort_keys=True), flush=True)
    finally:
        await database.close()


def observe_recovery(app, seeded):
    store = app.state.pack_dispatcher.content_store
    original_remove = store.remove_prepared
    original_install = store.install_prepared

    async def observed_remove(storage_path):
        print(f"E3_RECOVERY_REMOVE_PREPARED storage_path={storage_path}", flush=True)
        await original_remove(storage_path)

    async def observed_install(storage_path, digest, *, canonical=None):
        print(
            "E3_RECOVERY_INSTALL "
            + json.dumps(
                {"storage_path": storage_path, "digest": digest, "canonical": canonical},
                sort_keys=True,
            ),
            flush=True,
        )
        return await original_install(storage_path, digest, canonical=canonical)

    store.remove_prepared = observed_remove
    store.install_prepared = observed_install
    original_writer = app.state.pack_dispatcher.writer

    class ObservedWriter:
        async def write_archive(self, destination, **kwargs):
            print(f"E3_RECOVERY_COMPRESS destination={destination}", flush=True)
            return await original_writer.write_archive(destination, **kwargs)

    app.state.pack_dispatcher.writer = ObservedWriter()
    print("E3_RECOVERY_STARTED " + json.dumps(seeded, sort_keys=True), flush=True)


scenario = sys.argv[1]
if scenario == "snapshot":
    print_snapshot(int(sys.argv[2]))
elif scenario == "await":
    asyncio.run(await_terminal(int(sys.argv[2])))
else:
    app = create_app()
    app.state.pack_dispatcher.poll_interval_seconds = 0.05
    state_path = Path(f"/app/backend/data/e3-{scenario}-seeded.json")
    if state_path.exists():
        observe_recovery(app, json.loads(state_path.read_text(encoding="utf-8")))
    else:
        async def hold_dispatcher():
            await asyncio.Event().wait()

        async def seed_worker():
            try:
                await seed(app, scenario, state_path)
            except Exception:
                traceback.print_exc()
                raise
            await asyncio.Event().wait()

        app.state.pack_dispatcher.step_once = hold_dispatcher
        app.state.supervisor.register("e3-recovery-seed", seed_worker)
        print(f"E3_RECOVERY_SEED_MODE scenario={scenario}", flush=True)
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


def _write_recovery_probe(scenario: str) -> tuple[Path, str, str]:
    scenario_directory = EVIDENCE / scenario
    scenario_directory.mkdir(parents=True, exist_ok=True)
    probe = scenario_directory / "recovery_probe.py"
    probe.write_text(textwrap.dedent(_RECOVERY_PROBE).lstrip(), encoding="utf-8")
    project = f"aria2deck-e3-{scenario}"
    container = f"e3-shutdown-{scenario}"
    override = scenario_directory / "compose-recovery.yaml"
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
                  - {probe}:/tmp/e3_recovery_probe.py:ro
                command:
                  [
                    "uv", "run", "--no-sync", "python",
                    "/tmp/e3_recovery_probe.py", "{scenario}",
                  ]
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


def _wait_for_log_marker(
    compose: list[str], marker: str, *, timeout: float = 20
) -> subprocess.CompletedProcess[str]:
    deadline = time.monotonic() + timeout
    while True:
        logs = _run([*compose, "logs", "app"])
        if marker in logs.stdout or logs.returncode != 0 or time.monotonic() >= deadline:
            return logs
        time.sleep(0.1)


def _marker_payloads(output: str, marker: str) -> list[dict]:
    return [
        json.loads(line.split(marker, 1)[1].strip())
        for line in output.splitlines()
        if marker in line
    ]


def _probe_snapshot_command(compose: list[str], mode: str, pack_id: int) -> list[str]:
    return [
        *compose,
        "exec",
        "-T",
        "app",
        "uv",
        "run",
        "--no-sync",
        "python",
        "/tmp/e3_recovery_probe.py",  # noqa: S108  # 一次性容器内的固定只读挂载
        mode,
        str(pack_id),
    ]


def _assert_complete_output(state: dict) -> None:
    output = state["output"]
    assert output is not None
    assert output["user_file_id"] is not None, "成品必须对任务所有者可见"
    assert output["deletion_state"] == "active"
    assert output["exists"] is True
    assert output["zip_valid"] is True, "可下载产物必须通过完整 ZIP 校验"
    assert output["zip_entries"] == ["source.txt"]
    assert output["registered_digest"] == output["actual_digest"]
    assert output["registered_size"] == output["actual_size"]
    assert output["storage_path"].startswith("objects/")
    assert not output["storage_path"].endswith(".part")


def _exercise_restart_recovery(scenario: str) -> None:
    _require_compose()
    override, project, container = _write_recovery_probe(scenario)
    compose = _compose(project, override)
    evidence = EVIDENCE / f"process-{scenario}.log"
    records: list[str] = []
    try:
        started = _run(
            [
                *compose,
                "up",
                "-d",
                "--no-deps",
                "--build",
                "app",
            ],
            timeout=100,
        )
        records.extend(
            [
                "$ docker compose up -d --no-deps --build app（故障注入实例）",
                started.stdout,
                started.stderr,
            ]
        )
        startup_logs = _wait_for_log_marker(compose, "E3_RECOVERY_SEEDED ")
        records.extend(
            ["$ docker compose logs app（注入后停止前）", startup_logs.stdout, startup_logs.stderr]
        )
        assert started.returncode == 0
        seeded_items = _marker_payloads(startup_logs.stdout, "E3_RECOVERY_SEEDED ")
        assert len(seeded_items) == 1
        seeded = seeded_items[0]
        pack_id = int(seeded["pack_id"])

        before_stop = _run(_probe_snapshot_command(compose, "snapshot", pack_id), timeout=15)
        records.extend(
            [
                "$ docker compose exec app recovery_probe.py snapshot（停止前）",
                before_stop.stdout,
                before_stop.stderr,
            ]
        )
        assert before_stop.returncode == 0
        before = _marker_payloads(before_stop.stdout, "E3_RECOVERY_SNAPSHOT ")[0]
        assert before["status"] == "packing"
        assert before["part_exists"] is True
        assert before["part_download_references"] == 0
        assert before["output"] is None
        if scenario == "recovery-partial":
            assert before["step"] == "compressing"
            assert before["prepared_path"] is None
            assert before["prepared_digest"] is None
            assert before["part_zip_valid"] is False
        else:
            assert before["step"] == "verifying"
            assert before["prepared_path"] == f"packs/prepared-{pack_id}.part"
            assert before["prepared_digest"] == before["part_digest"]
            assert before["prepared_size"] == before["part_size"]
            assert before["part_zip_valid"] is True

        inspected_before = _run(["docker", "inspect", container])
        records.extend(
            ["$ docker inspect（停止前容器与卷）", inspected_before.stdout, inspected_before.stderr]
        )
        assert inspected_before.returncode == 0
        before_container = json.loads(inspected_before.stdout)[0]
        before_mounts = {
            mount["Destination"]: mount.get("Name") for mount in before_container["Mounts"]
        }
        assert before_mounts["/app/backend/data"]
        assert before_mounts["/app/backend/downloads"]

        stop_started = time.monotonic()
        stopped = _run([*compose, "stop", "app"], timeout=55)
        stop_elapsed = time.monotonic() - stop_started
        records.extend(
            [
                "$ docker compose stop app",
                stopped.stdout,
                stopped.stderr,
                f"实测停止耗时={stop_elapsed:.3f}s stop_command_exit={stopped.returncode}",
            ]
        )
        assert stopped.returncode == 0
        assert stop_elapsed <= MAX_STOP_SECONDS
        inspected_stopped = _run(["docker", "inspect", container])
        records.extend(
            [
                "$ docker inspect（停止后重启前）",
                inspected_stopped.stdout,
                inspected_stopped.stderr,
            ]
        )
        assert inspected_stopped.returncode == 0
        stopped_container = json.loads(inspected_stopped.stdout)[0]
        assert stopped_container["Id"] == before_container["Id"]
        assert stopped_container["State"]["Status"] == "exited"

        restart_started = time.monotonic()
        restarted = _run([*compose, "up", "-d", "--no-deps", "app"], timeout=30)
        restart_elapsed = time.monotonic() - restart_started
        records.extend(
            [
                "$ docker compose up -d --no-deps app（重启同一容器与同一数据卷）",
                restarted.stdout,
                restarted.stderr,
                f"实测重启命令耗时={restart_elapsed:.3f}s "
                f"restart_command_exit={restarted.returncode}",
            ]
        )
        assert restarted.returncode == 0
        inspected_restarted = _run(["docker", "inspect", container])
        records.extend(
            [
                "$ docker inspect（重启后）",
                inspected_restarted.stdout,
                inspected_restarted.stderr,
            ]
        )
        assert inspected_restarted.returncode == 0
        restarted_container = json.loads(inspected_restarted.stdout)[0]
        restarted_mounts = {
            mount["Destination"]: mount.get("Name") for mount in restarted_container["Mounts"]
        }
        assert restarted_container["Id"] == before_container["Id"]
        assert restarted_mounts["/app/backend/data"] == before_mounts["/app/backend/data"]
        assert (
            restarted_mounts["/app/backend/downloads"]
            == before_mounts["/app/backend/downloads"]
        )

        recovered = _run(_probe_snapshot_command(compose, "await", pack_id), timeout=50)
        records.extend(
            [
                "$ docker compose exec app recovery_probe.py await（重启恢复观测）",
                recovered.stdout,
                recovered.stderr,
            ]
        )
        recovery_logs = _run([*compose, "logs", "app"])
        records.extend(
            [
                "$ docker compose logs app（停止与重启恢复全过程）",
                recovery_logs.stdout,
                recovery_logs.stderr,
            ]
        )
        assert recovered.returncode == 0
        assert "E3_RECOVERY_STARTED " in recovery_logs.stdout
        observations = _marker_payloads(recovered.stdout, "E3_RECOVERY_OBSERVATION ")
        assert observations
        for observation in observations:
            assert observation["part_download_references"] == 0, (
                "任何恢复阶段都不得把 .part 登记为可下载内容"
            )
            if observation["output"] is not None:
                _assert_complete_output(observation)
        final_items = _marker_payloads(recovered.stdout, "E3_RECOVERY_FINAL ")
        assert len(final_items) == 1
        final = final_items[0]
        assert final["status"] == "done"
        assert final["error_code"] is None
        assert final["output_content_id"] is not None
        assert final["part_exists"] is False
        assert final["remaining_parts"] == []
        assert final["part_download_references"] == 0
        _assert_complete_output(final)

        if scenario == "recovery-partial":
            assert final["retry_count"] == 1, "半成品必须先暂态重排再重新压缩"
            assert final["output"]["registered_digest"] != before["part_digest"]
            assert (
                f"E3_RECOVERY_REMOVE_PREPARED storage_path=packs/prepared-{pack_id}.part"
                in recovery_logs.stdout
            )
            assert (
                f"E3_RECOVERY_COMPRESS destination=/app/backend/downloads/packs/"
                f"prepared-{pack_id}.part" in recovery_logs.stdout
            )
            recovery_result = "半成品 .part 已删除，任务重排一次并重新压缩为完整 ZIP"
        else:
            assert final["retry_count"] == 0, "有效 prepared 不得经过重排"
            assert final["prepared_digest"] == before["prepared_digest"]
            assert final["output"]["registered_digest"] == before["prepared_digest"]
            assert final["output"]["registered_size"] == before["prepared_size"]
            assert "E3_RECOVERY_COMPRESS " not in recovery_logs.stdout, (
                "已登记 prepared 的恢复不得重复压缩"
            )
            install_markers = [
                line for line in recovery_logs.stdout.splitlines() if "E3_RECOVERY_INSTALL " in line
            ]
            assert len(install_markers) == 1
            assert before["prepared_digest"] in install_markers[0]
            recovery_result = "有效 prepared 已重验并直接安装，压缩调用次数为零"
        records.append(
            f"恢复判定={recovery_result}；不完整输出可下载次数=0；最终 ZIP 校验=通过"
        )
        print(
            f"scenario={scenario} stop_elapsed={stop_elapsed:.3f}s "
            f"restart_elapsed={restart_elapsed:.3f}s retry_count={final['retry_count']} "
            "incomplete_downloads=0 zip_valid=True"
        )
    finally:
        removed = _run([*compose, "down", "-v", "--remove-orphans"], timeout=60)
        records.extend(
            ["$ docker compose down -v --remove-orphans", removed.stdout, removed.stderr]
        )
        evidence.write_text("\n".join(records), encoding="utf-8")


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


@pytest.mark.timeout(120)
def test_compose_restart_requeues_an_unregistered_partial_part() -> None:
    _exercise_restart_recovery("recovery-partial")


@pytest.mark.timeout(120)
def test_compose_restart_installs_a_valid_prepared_output_without_recompressing() -> None:
    _exercise_restart_recovery("recovery-prepared")
