import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
RUNTIME_FILES = """
import json
from app.backend import core_daemon, server, stagewire_client, stagewire_integration, storage_plugin_manager
from app.backend import transfer_log, wp_audit, wp_daemon, wp_server
from app.backend.plugins.keys import custom, youtube
print(json.dumps([
    server.CONFIG_FILE, server.SCHEDULE_FILE, server.ACTIVE_EVENT_FILE, server.UPLOADS_DIR,
    core_daemon.CONFIG_FILE, core_daemon.ACTIVE_EVENT_FILE, storage_plugin_manager.CONFIG_FILE,
    wp_server.CONFIG_FILE, wp_server.SCHEDULE_FILE, wp_server.ACTIVE_EVENT_FILE, wp_server.ACTIVE_STREAM_FILE,
    wp_server.STREAM_PROFILES_FILE, wp_server.YOUTUBE_CONFIG_FILE,
    wp_daemon.CONFIG_FILE, wp_daemon.SCHEDULE_FILE, wp_daemon.ACTIVE_EVENT_FILE,
    wp_daemon.STREAM_PROFILES_FILE, wp_daemon.PENDING_CHANGES_FILE,
    stagewire_integration.STREAM_PROFILES_FILE, stagewire_integration.STAGEWIRE_LABELS_FILE,
    stagewire_client.STREAM_PROFILES_FILE, stagewire_client.STAGEWIRE_FILE, core_daemon.STAGEWIRE_FILE,
    transfer_log.TRANSFERS_FILE, wp_audit.AUDIT_LOG, custom.ACTIVE_STREAM_FILE, youtube.YOUTUBE_CONFIG_FILE,
]))
"""


def _runtime_files(**env):
    env = {**os.environ, "HYPERDECK_LOG_DIR": os.devnull, **env}
    out = subprocess.run([sys.executable, "-c", RUNTIME_FILES], cwd=REPO, env=env, capture_output=True, check=True)
    return json.loads(out.stdout)


def test_all_runtime_files_follow_the_data_dir(tmp_path):
    assert {os.path.dirname(p) for p in _runtime_files(HYPERDECK_DATA_DIR=str(tmp_path))} == {str(tmp_path)}


def test_default_location_is_unchanged():
    assert {os.path.dirname(p) for p in _runtime_files(HYPERDECK_DATA_DIR="")} == {"app/backend"}
