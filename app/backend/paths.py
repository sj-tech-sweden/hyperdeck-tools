"""Where the app keeps its own files, and its settings, schedules, uploads and logs of changes.

Set ``HYPERDECK_DATA_DIR`` to keep them outside the program folder, for example
on a Docker volume. Without it they stay next to the code, as before.
"""

import os
from pathlib import Path

DEFAULT_DATA_DIR = "app/backend"


APP_DIR = Path(__file__).resolve().parent.parent


def program_path(*parts: str) -> str:
    """Return the path of a file that ships with the app, wherever it was started from."""
    return str(APP_DIR.joinpath(*parts))


def data_path(name: str) -> str:
    return os.path.join(os.environ.get("HYPERDECK_DATA_DIR", "").strip() or DEFAULT_DATA_DIR, name)
