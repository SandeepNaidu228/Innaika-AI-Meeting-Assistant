"""In-process registry of running pipeline tasks, keyed by meeting_id.

This is used to support NFR-2: cancel an in-flight transcription job via
`POST /api/meetings/{id}/reprocess?cancel=true`.
"""
import asyncio
import logging

logger = logging.getLogger("ama.job_registry")


class JobRegistry:
    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task] = {}

    def register(self, meeting_id: str, task: asyncio.Task) -> None:
        self._tasks[meeting_id] = task

    def unregister(self, meeting_id: str) -> None:
        self._tasks.pop(meeting_id, None)

    def get(self, meeting_id: str) -> asyncio.Task | None:
        return self._tasks.get(meeting_id)

    def is_running(self, meeting_id: str) -> bool:
        task = self._tasks.get(meeting_id)
        return task is not None and not task.done()

    def cancel(self, meeting_id: str) -> bool:
        """Cancel the running task for the given meeting_id.

        Returns True if a running task was found and cancelled, False otherwise.
        """
        task = self._tasks.get(meeting_id)
        if task is None or task.done():
            return False
        task.cancel()
        return True

    def clear(self) -> None:
        self._tasks.clear()


_registry: JobRegistry | None = None


def get_registry() -> JobRegistry:
    global _registry
    if _registry is None:
        _registry = JobRegistry()
    return _registry


def reset_registry() -> None:
    """Reset the global registry. Intended for tests and shutdown."""
    global _registry
    if _registry is not None:
        _registry.clear()
    _registry = None
