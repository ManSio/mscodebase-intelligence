"""Task queue: a hung job must reach a terminal state, and one slow job must
not starve the others (scan_changes stayed queued 305 s behind an idle docs
job, 2026-12-05)."""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from src.core.task_queue import Task, TaskQueue


@pytest.mark.asyncio
async def test_task_timeout_reaches_terminal_state():
    queue = TaskQueue(max_workers=1)
    await queue.start()
    try:
        task_id = queue.submit_sync(
            "slow_probe", lambda: time.sleep(2.0), timeout_sec=0.2
        )
        assert task_id
        deadline = time.monotonic() + 5.0
        status = None
        while time.monotonic() < deadline:
            status = queue.get_status(task_id)
            if status and status["status"] in ("failed", "completed"):
                break
            await asyncio.sleep(0.05)
        assert status is not None
        assert status["status"] == "failed", status
        assert "timed out" in (status.get("error") or "")
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_second_worker_runs_while_first_is_busy():
    queue = TaskQueue(max_workers=2)
    await queue.start()
    release = threading.Event()
    started: list[str] = []

    def slow():
        started.append("slow")
        release.wait(3.0)  # without a second worker, fast() never runs
        return "slow"

    def fast():
        started.append("fast")
        release.set()
        return "fast"

    try:
        a = queue.submit_sync("slow_job", slow, timeout_sec=5.0)
        b = queue.submit_sync("fast_job", fast, timeout_sec=5.0)
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            sa = queue.get_status(a)
            sb = queue.get_status(b)
            if sa["status"] == "completed" and sb["status"] == "completed":
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail(f"jobs did not finish in parallel: {started}")

        assert set(started) == {"slow", "fast"}
        assert queue.get_status(a)["status"] == "completed"
        assert queue.get_status(b)["status"] == "completed"
    finally:
        release.set()
        await queue.stop()


@pytest.mark.asyncio
async def test_explicit_zero_timeout_is_not_replaced_by_default():
    """timeout_sec=0 means 'no budget', not the 300 s fallback."""
    queue = TaskQueue()
    await queue.start()
    try:
        task_id = await queue.submit("zero_timeout", lambda: 1, timeout_sec=0)
        assert task_id is not None
        assert queue._results[task_id].timeout_sec == 0
    finally:
        await queue.stop()


def test_submit_sync_without_running_loop_is_rejected(monkeypatch):
    """submit_sync вне loop не должен оставлять задачу навсегда в queued."""
    queue = TaskQueue()
    monkeypatch.setattr(queue, "ensure_started", lambda: False)
    assert queue.submit_sync("no_loop", lambda: 1) is None
    assert queue._results == {}
    assert queue._pending_names == set()


def test_executor_uses_argument_snapshot_after_timeout_clear():
    """Поздний поток executora обязан получить исходные args/kwargs."""
    queue = TaskQueue()
    received = {}

    def work(value, *, tag):
        received["value"] = value
        received["tag"] = tag
        return value

    task = Task(
        id="snap", name="snap", func=work, args=(7,), kwargs={"tag": "kept"}
    )
    # Имитируем `finally` таймаута: живые поля обнулены до старта потока.
    task.func = None
    task.args = ()
    task.kwargs = {}
    assert queue._run_sync_task(task, work, (7,), {"tag": "kept"}) == 7
    assert received == {"value": 7, "tag": "kept"}
