"""What a clean install and the macOS and Windows downloads need."""

import ast
import re
import sys
from importlib.metadata import packages_distributions
from pathlib import Path

from app.backend import auth, server, storage_plugin_manager, wp_server

ROOT = Path(__file__).parent.parent
# Always installed together with FastAPI.
FASTAPI_PARTS = {"pydantic", "starlette"}


def _imported_modules(path: Path) -> set[str]:
    modules = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            modules.add(node.module.split(".")[0])
    return modules


def test_requirements_list_every_library_the_app_uses():
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    required = {re.split(r"[=<>~\[]", line)[0].strip().lower() for line in text.splitlines() if line.strip()}
    used = {name for path in (ROOT / "app").rglob("*.py") for name in _imported_modules(path)}
    distributions = packages_distributions()
    missing = {
        name
        for name in used - set(sys.stdlib_module_names) - FASTAPI_PARTS - {"app"}
        if not required & {d.lower() for d in distributions.get(name, [])}
    }
    assert not missing


def test_program_files_are_found_from_any_folder():
    for path in (
        server.PLUGINS_DIR, server.MODEL_CAPABILITY_PROFILES_FILE, server.FRONTEND_DIR, wp_server.FRONTEND_DIR,
        wp_server.KEY_PLUGINS_DIR, storage_plugin_manager.STORAGE_PLUGINS_DIR, auth.LOGIN_PAGE,
    ):
        assert Path(path).is_absolute() and Path(path).exists(), path


def test_youtube_sign_in_asks_only_for_the_youtube_scope():
    assert wp_server.YOUTUBE_SCOPES == "https://www.googleapis.com/auth/youtube"


def test_page_loads_nothing_from_the_internet():
    for page in (ROOT / "app" / "frontend").glob("*.html"):
        html = page.read_text(encoding="utf-8")
        assert not re.findall(r"<(?:script|link|img)[^>]*(?:src|href)=[\"'](?:https?:)?//[^\"']*", html), page
    css = (ROOT / "app" / "frontend" / "app.css").read_text(encoding="utf-8")
    assert not re.findall(r"(?:url\(|@import\s*)[\"']?(?:https?:)?//[^\"')]*", css)
    fonts = re.findall(r"url\([\"']?/(fonts/[^\"')]+)", css)
    assert fonts and all((ROOT / "app" / "frontend" / font).is_file() for font in fonts)


def test_the_version_is_known():
    from app.backend.utils import app_version

    assert re.fullmatch(r"\d+\.\d+\.\d+", app_version())
    assert '".release-please-manifest.json"' in (ROOT / "hyperdeck-tools.spec").read_text(encoding="utf-8")
