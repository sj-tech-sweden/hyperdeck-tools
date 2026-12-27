"""Nextcloud storage plugin.

Uploads files to a Nextcloud server via the WebDAV API.
No special libraries required — uses HTTP PUT for uploads.

Setup:
1. In Nextcloud, go to Settings > Security > App passwords
2. Create an app password for this application
3. Enter the server URL, username, and app password in the plugin config
"""

import logging
from urllib.parse import quote

logger = logging.getLogger(__name__)

PLUGIN_LABEL = "Nextcloud"
PLUGIN_DESCRIPTION = "Upload files to a Nextcloud server via WebDAV"
PLUGIN_STORAGE_TYPE = "nextcloud"
PLUGIN_CONFIG_FIELDS = [
    {"key": "server_url", "label": "Server URL", "type": "text", "required": True, "default": ""},
    {"key": "username", "label": "Username", "type": "text", "required": True, "default": ""},
    {"key": "password", "label": "App Password", "type": "password", "required": True, "default": ""},
    {"key": "folder", "label": "Folder (optional)", "type": "text", "required": False, "default": "/HyperDeck"},
]


def _validate_config(config: dict) -> str | None:
    """Validate config and return an error message, or None if OK."""
    server_url = config.get("server_url", "").strip()
    username = config.get("username", "")
    password = config.get("password", "")

    if not server_url:
        return "Server URL is required."
    if not username:
        return "Username is required."
    if not password:
        return "App Password is required."

    if not server_url.startswith(("http://", "https://")):
        return f"Server URL must start with http:// or https://. Got: {server_url}"

    return None


def _create_folder(config: dict, auth: tuple[str, str]) -> None:
    """Create the folder and the ones above it. The server refuses to do that in one step."""
    import requests

    parts = [part for part in config.get("folder", "/HyperDeck").strip().split("/") if part]
    for depth in range(1, len(parts) + 1):
        url = _get_webdav_url({**config, "folder": "/".join(parts[:depth])})
        resp = requests.request("MKCOL", url, auth=auth, timeout=15)
        if resp.status_code not in (201, 405):  # 405 means that it exists.
            logger.warning("Nextcloud MKCOL returned %d for %s", resp.status_code, url)


def _get_webdav_url(config: dict, remote_name: str = "") -> str:
    """Build the WebDAV URL for a file."""
    server_url = config.get("server_url", "").strip().rstrip("/")
    username = config.get("username", "")
    folder = config.get("folder", "/HyperDeck").strip().strip("/")

    parts = [username, *folder.split("/"), *remote_name.split("/")]
    return f"{server_url}/remote.php/dav/files/" + "/".join(quote(part) for part in parts if part)


_UPLOAD_ERRORS = {
    401: "Authentication failed (401). Check the username and the app password.",
    403: "Access denied (403). The account may not upload to this folder.",
    404: "Not found (404). Check the server URL.",
    413: "The file is larger than the Nextcloud server allows (413).",
    507: "The Nextcloud account has no space left (507).",
}


def send_file(local_path: str, remote_name: str, config: dict) -> bool:
    """Upload a file to the configured Nextcloud server via WebDAV."""
    import requests

    validation_error = _validate_config(config)
    if validation_error:
        raise ValueError(validation_error)

    auth = (config.get("username", ""), config.get("password", ""))
    _create_folder(config, auth)
    with open(local_path, "rb") as f:
        resp = requests.put(
            _get_webdav_url(config, remote_name),
            auth=auth,
            headers={"Content-Type": "application/octet-stream"},
            data=f,
            timeout=300,
        )
    if resp.status_code not in (201, 204):
        raise RuntimeError(
            _UPLOAD_ERRORS.get(resp.status_code, f"Unexpected response from server: HTTP {resp.status_code}")
        )
    return True


def test_connection(config: dict) -> dict:
    """Test connectivity by listing the root WebDAV directory."""
    validation_error = _validate_config(config)
    if validation_error:
        return {"ok": False, "message": validation_error}

    try:
        import requests
        from requests.exceptions import ConnectionError, SSLError, Timeout
    except ImportError:
        return {"ok": False, "message": "The 'requests' library is not installed."}

    server_url = config.get("server_url", "").strip().rstrip("/")
    username = config.get("username", "")
    password = config.get("password", "")

    webdav_root = _get_webdav_url({**config, "folder": ""})

    try:
        resp = requests.request(
            "PROPFIND",
            webdav_root,
            auth=(username, password),
            headers={"Depth": "0"},
            timeout=15,
        )

        if resp.status_code == 207:
            return {"ok": True, "message": f"Connected to Nextcloud as: {username}"}

        if resp.status_code == 401:
            return {
                "ok": False,
                "message": (
                    "Authentication failed (401). "
                    "Make sure you are using an app password, not your regular login password. "
                    "Create one at: Settings > Security > App passwords"
                ),
            }

        if resp.status_code == 403:
            return {
                "ok": False,
                "message": (
                    "Access denied (403). "
                    "WebDAV may be disabled on this server, or your account lacks permissions. "
                    "Check with your Nextcloud administrator."
                ),
            }

        if resp.status_code == 404:
            return {
                "ok": False,
                "message": (
                    f"WebDAV endpoint not found (404) at: {webdav_root}\n"
                    "Possible causes:\n"
                    "- Server URL is wrong (should be like https://cloud.example.com)\n"
                    "- WebDAV / DAV plugin is disabled on the server\n"
                    "- Username is incorrect"
                ),
            }

        return {"ok": False, "message": f"Unexpected response from server: HTTP {resp.status_code}"}

    except SSLError:
        return {
            "ok": False,
            "message": (
                f"SSL certificate error connecting to {server_url}. "
                "The server needs a certificate that this computer trusts."
            ),
        }
    except ConnectionError:
        return {
            "ok": False,
            "message": (
                f"Could not connect to {server_url}. "
                "Check that the server is running and the URL is correct. "
                "If behind a firewall, ensure ports 443 (HTTPS) or 80 (HTTP) are open."
            ),
        }
    except Timeout:
        return {
            "ok": False,
            "message": f"Connection to {server_url} timed out. The server may be slow or unreachable.",
        }
    except Exception as e:
        return {"ok": False, "message": f"Connection error: {e}"}
