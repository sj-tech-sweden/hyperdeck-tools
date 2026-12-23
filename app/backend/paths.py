"""Where the app keeps its settings, schedules, uploads and logs of changes.

Set ``HYPERDECK_DATA_DIR`` to keep them outside the program folder, for example
on a Docker volume. Without it they stay next to the code, as before.
"""

import os

DEFAULT_DATA_DIR = "app/backend"


def data_path(name: str) -> str:
    return os.path.join(os.environ.get("HYPERDECK_DATA_DIR", "").strip() or DEFAULT_DATA_DIR, name)
