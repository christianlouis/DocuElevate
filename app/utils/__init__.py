"""
Utility functions and helpers for the document processor application.
"""

from typing import TYPE_CHECKING, Any

from app.utils.file_operations import hash_file
from app.utils.filename_utils import get_unique_filepath_with_counter, sanitize_filename
from app.utils.text_sanitizer import remove_nul_bytes

if TYPE_CHECKING:
    from app.utils.logging import log_task_progress


def __getattr__(name: str) -> Any:
    """Keep CLI translations usable without loading the server's database settings."""
    if name == "log_task_progress":
        from app.utils.logging import log_task_progress

        return log_task_progress
    raise AttributeError(name)


# Export all the functions that should be available when importing from app.utils
__all__ = [
    "hash_file",
    "log_task_progress",
    "get_unique_filepath_with_counter",
    "sanitize_filename",
    "remove_nul_bytes",
]
