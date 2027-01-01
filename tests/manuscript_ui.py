"""Shared workbench actions for the Qt manuscript tests."""
import asyncio
from pathlib import Path
from unittest.mock import patch

from PySide6.QtWidgets import QFileDialog

from wuwaterm_client.ui.manuscript_view import ManuscriptView


def save_manuscript_as(view: ManuscriptView, path: Path) -> bool:
    with patch.object(QFileDialog, "getSaveFileName", return_value=(str(path), "")) as picker:
        saved = view.save_document(save_as=True)
    picker.assert_called_once()
    if saved:
        assert view.document_path == path
    return saved


async def wait_for_review(view: ManuscriptView) -> None:
    """Wait for both review stages, including work queued by completion callbacks."""
    reviews = view._controller.reviews
    async with asyncio.timeout(10):
        while True:
            await asyncio.sleep(0)
            tasks = [task for task in (reviews.task, reviews.semantic_task) if task and not task.done()]
            if not tasks:
                return
            await asyncio.wait(tasks)
