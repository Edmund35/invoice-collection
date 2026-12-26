"""Single-process task queue and replayable, bounded progress subscriptions."""
import asyncio
from collections import deque
from dataclasses import asdict, dataclass, field
from time import monotonic
from uuid import uuid4

TERMINAL = {"done", "error", "cancelled"}


@dataclass(frozen=True)
class ProgressEvent:
    step: int
    total: int
    percent: int
    title: str
    message: str
    status: str = "running"
    error: str | None = None
    sequence: int = 0


@dataclass
class _Task:
    events: deque = field(default_factory=lambda: deque(maxlen=512))
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    state: str = "queued"
    cancel: bool = False
    touched: float = field(default_factory=monotonic)
    sequence: int = 0


class ProgressManager:
    def __init__(self):
        self._tasks = {}
        self._runners = set()
        self._lock = asyncio.Lock()

    def create_task(self):
        finished = sorted((k for k, v in self._tasks.items() if v.state in TERMINAL),
                          key=lambda k: self._tasks[k].touched, reverse=True)
        for index, key in enumerate(finished):
            if index >= 256 or monotonic() - self._tasks[key].touched > 3600:
                del self._tasks[key]
        task_id = uuid4().hex
        task = self._tasks[task_id] = _Task()
        task.sequence = 1
        task.events.append(ProgressEvent(0, 4, 0, "等待归集", "任务已进入队列", "queued", sequence=1))
        return task_id

    def exists(self, task_id):
        return task_id in self._tasks

    def snapshot(self, task_id):
        task = self._tasks[task_id]
        return {"task_id": task_id, "state": task.state, "cancel_requested": task.cancel,
                "event": asdict(task.events[-1])}

    def enqueue(self, task_id, worker, *args):
        async def run():
            try:
                async with self._lock:
                    if self.is_cancelled(task_id):
                        await self.emit(task_id, ProgressEvent(0, 4, 0, "已取消", "排队任务已取消", "cancelled"))
                        return
                    self._tasks[task_id].state = "running"
                    await worker(task_id, *args)
            except asyncio.CancelledError:
                await self.emit(task_id, ProgressEvent(0, 4, 0, "任务中止", "服务停止，未提交的归集已回滚", "error"))
                raise
            except Exception as exc:
                # Also cover failures before the worker opens its DB session.
                await self.emit(task_id, ProgressEvent(0, 4, 0, "归集出错", str(exc), "error", error=str(exc)))
        runner = asyncio.create_task(run())
        self._runners.add(runner)
        runner.add_done_callback(self._runners.discard)

    def request_cancel(self, task_id):
        task = self._tasks.get(task_id)
        if task is None or task.state in TERMINAL or task.state == "committing":
            return False
        task.cancel = True
        return True

    def is_cancelled(self, task_id):
        return self._tasks[task_id].cancel

    def begin_commit(self, task_id):
        task = self._tasks[task_id]
        if task.cancel:
            return False
        task.state = "committing"
        return True

    async def emit(self, task_id, event):
        task = self._tasks[task_id]
        if task.state in TERMINAL:
            return
        task.sequence += 1
        task.events.append(ProgressEvent(**{**asdict(event), "sequence": task.sequence}))
        task.touched = monotonic()
        if event.status in TERMINAL:
            task.state = event.status
        task.changed.set()
        # A checkpoint even for CPU-only classification, so cancellation can run.
        await asyncio.sleep(0)

    async def subscribe(self, task_id, after_sequence=0):
        task = self._tasks[task_id]
        while True:
            events = [e for e in task.events if e.sequence > after_sequence]
            for event in events:
                after_sequence = event.sequence
                yield event
            if task.sequence > after_sequence:
                continue
            if task.state in TERMINAL:
                return
            task.changed.clear()
            # Recheck after yielding: a producer may have emitted meanwhile.
            if task.sequence > after_sequence:
                continue
            try:
                await asyncio.wait_for(task.changed.wait(), timeout=15)
            except asyncio.TimeoutError:
                yield None  # SSE keepalive

    async def shutdown(self):
        runners = list(self._runners)
        for runner in runners:
            runner.cancel()
        await asyncio.gather(*runners, return_exceptions=True)


progress_manager = ProgressManager()
