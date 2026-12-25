"""Microsoft SharePoint / OneDrive storage plugin.

Uploads files to SharePoint document libraries or OneDrive folders
via the Microsoft Graph API. Requires Azure AD app registration.

Setup:
1. Register an app in Azure Portal > App registrations
2. Add API permissions: Files.ReadWrite.All (Delegated) for OneDrive,
   or Sites.ReadWrite.All (Application) for SharePoint app-only
3. For OneDrive: generate a refresh token via OAuth2 flow
4. For SharePoint app-only: create a client secret
"""

import logging
import os
import time

logger = logging.getLogger(__name__)

PLUGIN_LABEL = "SharePoint / OneDrive"
PLUGIN_DESCRIPTION = "Upload files to SharePoint or OneDrive via Microsoft Graph API"
PLUGIN_STORAGE_TYPE = "sharepoint"
PLUGIN_CONFIG_FIELDS = [
    {"key": "tenant_id", "label": "Tenant ID", "type": "text", "required": True, "default": ""},
    {"key": "client_id", "label": "Client ID (Application)", "type": "text", "required": True, "default": ""},
    {"key": "client_secret", "label": "Client Secret", "type": "password", "required": True, "default": ""},
    {
        "key": "auth_mode", "label": "Auth Mode (onedrive / sharepoint_app)",
        "type": "text", "required": True, "default": "onedrive",
    },
    {
        "key": "refresh_token", "label": "Refresh Token (for OneDrive)",
        "type": "password", "required": False, "default": "",
    },
    {
        "key": "site_url", "label": "SharePoint Site URL (for SharePoint)",
        "type": "text", "required": False, "default": "",
    },
    {
        "key": "drive_path", "label": "Drive Path (folder path in the drive)",
        "type": "text", "required": False, "default": "/HyperDeck",
    },
]


def _get_access_token(config: dict) -> str:
    """Acquire an access token using MSAL."""
    try:
        import msal
    except ImportError:
        raise ImportError("msal is required for SharePoint/OneDrive. Install with: pip install msal")

    tenant_id = config.get("tenant_id", "")
    client_id = config.get("client_id", "")
    client_secret = config.get("client_secret", "")
    auth_mode = config.get("auth_mode", "onedrive").lower()

    if not tenant_id or not client_id or not client_secret:
        raise ValueError("tenant_id, client_id, and client_secret are required")

    authority = f"https://login.microsoftonline.com/{tenant_id}"

    if auth_mode == "sharepoint_app":
        app = msal.ConfidentialClientApplication(
            client_id,
            authority=authority,
            client_credential=client_secret,
        )
        result = app.acquire_token_for_client(
            scopes=["https://graph.microsoft.com/.default"],
        )
    else:
        refresh_token = config.get("refresh_token", "")
        if not refresh_token:
            raise ValueError("refresh_token is required for OneDrive auth mode")

        app = msal.PublicClientApplication(
            client_id,
            authority=authority,
        )
        result = app.acquire_token_by_refresh_token(
            refresh_token,
            scopes=["https://graph.microsoft.com/.default"],
        )

    if "access_token" in result:
        return result["access_token"]

    error = result.get("error_description", result.get("error", "Unknown error"))
    raise RuntimeError(f"Failed to acquire token: {error}")


def _normalize_site_id(site_url: str) -> str:
    """Normalize a user-supplied site reference into a Graph site-id.

    Accepts a full URL (https://contoso.sharepoint.com/sites/Team), a bare
    hostname (contoso.sharepoint.com), or an already-correct Graph site-id
    (contoso.sharepoint.com:/sites/Team) and returns the Graph form.
    """
    import urllib.parse

    site_url = (site_url or "").strip()
    if not site_url:
        return ""
    lowered = site_url.lower()
    if lowered.startswith("http://") or lowered.startswith("https://"):
        parsed = urllib.parse.urlparse(site_url)
        host = parsed.netloc or parsed.path
        path = parsed.path or ""
        if path in ("", "/"):
            return host
        return f"{host}:{path}"
    return site_url


def _get_drive_base_url(config: dict) -> str:
    """Get the Graph API base URL for the configured drive."""
    auth_mode = config.get("auth_mode", "onedrive").lower()
    if auth_mode == "sharepoint_app":
        site_url = _normalize_site_id(config.get("site_url", ""))
        if not site_url:
            raise ValueError("site_url is required for SharePoint auth mode")
        import urllib.parse
        encoded_site = urllib.parse.quote(site_url, safe=":/")
        return f"https://graph.microsoft.com/v1.0/sites/{encoded_site}/drive/root"
    else:
        return "https://graph.microsoft.com/v1.0/me/drive/root"


def _list_sites(token: str) -> list[dict]:
    """Return sites visible to the token, with their SharePoint hostnames.

    Used to help the user discover the correct ``site_url`` — Graph rejects a
    host that does not belong to the token's tenancy with
    "Invalid hostname for this tenancy".

    Queries ``sites/root`` (always returns the tenant's root host) and
    ``sites?search=*`` (enumerates all sites), combining the results. A failure
    in one call is tolerated; only if *all* calls fail is an error raised.
    """
    import urllib.parse

    import requests

    headers = {"Authorization": f"Bearer {token}"}
    found: dict[str, dict] = {}
    errors: list[str] = []

    def _consume(resp):
        if resp.status_code != 200:
            msg = resp.json().get("error", {}).get("message", resp.text[:200])
            raise RuntimeError(f"Graph error {resp.status_code}: {msg}")
        data = resp.json()
        items = data.get("value", [])
        if not items and "siteCollection" in data:
            items = [data]
        for site in items:
            sc = site.get("siteCollection", {})
            hostname = sc.get("hostname", "")
            if not hostname:
                continue
            web_url = site.get("webUrl", "")
            path = ""
            if web_url:
                parsed = urllib.parse.urlparse(web_url)
                path = parsed.path or ""
            if path in ("", "/"):
                graph_site_id = hostname
                display = web_url or f"https://{hostname}"
            else:
                graph_site_id = f"{hostname}:{path}"
                display = web_url
            found[graph_site_id] = {
                "hostname": hostname,
                "webUrl": web_url,
                "displayName": site.get("displayName", ""),
                "site_url": graph_site_id,
                "display": display,
            }
        return data.get("@odata.nextLink")

    def _walk(url: str) -> None:
        nxt = url
        while nxt:
            resp = requests.get(nxt, headers=headers, timeout=15)
            nxt = _consume(resp)

    # 1) Root site — most reliable, yields the tenant's primary host.
    try:
        _walk("https://graph.microsoft.com/v1.0/sites/root")
    except Exception as e:
        errors.append(f"root: {e}")

    # 2) Enumerate all sites (some tenants reject the `*` query — tolerated).
    try:
        _walk("https://graph.microsoft.com/v1.0/sites?search=*")
    except Exception as e:
        errors.append(f"search: {e}")

    if not found and errors:
        raise RuntimeError("; ".join(errors))
    return list(found.values())



def _get_item_url(config: dict, remote_name: str) -> str:
    import urllib.parse

    folder = config.get("drive_path", "/HyperDeck").strip().strip("/")
    path = f"/{folder}/{remote_name}" if folder else f"/{remote_name}"
    return f"{_get_drive_base_url(config)}:{urllib.parse.quote(path, safe='/')}:"


# Microsoft requires a multiple of 320 KiB, and at most 60 MiB.
_PART_SIZE = 32 * 320 * 1024


def _upload_in_parts(local_path: str, item_url: str, token: str) -> None:
    """Upload a file in an upload session, because a single request is limited to 250 MB."""
    import requests

    headers = {"Authorization": f"Bearer {token}"}
    size = os.path.getsize(local_path)
    if size == 0:
        raise ValueError("the file is empty")
    session = requests.post(
        f"{item_url}/createUploadSession", headers=headers, timeout=30,
        json={"item": {"@microsoft.graph.conflictBehavior": "replace"}},
    )
    session.raise_for_status()
    # The address holds its own permission, and refuses the token.
    upload_url = session.json()["uploadUrl"]

    with open(local_path, "rb") as f:
        start = 0
        while start < size:
            f.seek(start)
            part = f.read(_PART_SIZE)
            part_range = f"bytes {start}-{start + len(part) - 1}/{size}"
            for attempt in range(4):
                time.sleep(2 * attempt)
                try:
                    resp = requests.put(upload_url, data=part, headers={"Content-Range": part_range}, timeout=300)
                except requests.RequestException:
                    if attempt == 3:
                        raise
                    continue
                if resp.status_code < 500 and resp.status_code != 429:
                    break
            resp.raise_for_status()
            start += len(part)


def send_file(local_path: str, remote_name: str, config: dict) -> bool:
    """Upload a file to the configured SharePoint/OneDrive drive."""
    if not os.path.exists(local_path):
        return False

    try:
        _upload_in_parts(local_path, _get_item_url(config, remote_name), _get_access_token(config))
        return True
    except ImportError:
        raise
    except Exception as e:
        logger.error("SharePoint upload error: %s -> %s: %s", local_path, remote_name, e)
        return False


def test_connection(config: dict) -> dict:
    """Test connectivity by fetching the current user or site info."""
    try:
        token = _get_access_token(config)
    except ImportError as e:
        return {"ok": False, "message": str(e)}
    except Exception as e:
        return {"ok": False, "message": str(e)}

    auth_mode = config.get("auth_mode", "onedrive").lower()

    try:
        import requests

        headers = {"Authorization": f"Bearer {token}"}

        if auth_mode == "sharepoint_app":
            site_url = _normalize_site_id(config.get("site_url", ""))
            if not site_url:
                return {"ok": False, "message": "site_url is required for SharePoint."}
            import urllib.parse
            encoded_site = urllib.parse.quote(site_url, safe=":/")
            resp = requests.get(
                f"https://graph.microsoft.com/v1.0/sites/{encoded_site}",
                headers=headers,
                timeout=15,
            )
            if resp.status_code == 200:
                site_data = resp.json()
                name = site_data.get("displayName", site_url)
                return {"ok": True, "message": f"Connected to SharePoint site: {name}"}
            else:
                error = resp.json().get("error", {}).get("message", resp.text[:200])
                extra = ""
                try:
                    discovered = _list_sites(token)
                    hosts = sorted({s.get("display", s["site_url"]) for s in discovered if s.get("site_url")})
                    if hosts:
                        extra = " Valid site URLs in this tenancy: " + ", ".join(hosts)
                    else:
                        extra = " (no sites could be enumerated for this tenancy)"
                except Exception as e:
                    extra = f" (could not enumerate sites: {e})"
                return {"ok": False, "message": f"SharePoint error: {error}{extra}"}
        else:
            resp = requests.get(
                "https://graph.microsoft.com/v1.0/me",
                headers=headers,
                timeout=15,
            )
            if resp.status_code == 200:
                user = resp.json()
                name = user.get("displayName", user.get("userPrincipalName", "Unknown"))
                return {"ok": True, "message": f"Connected to OneDrive as: {name}"}
            else:
                error = resp.json().get("error", {}).get("message", resp.text[:200])
                return {"ok": False, "message": f"OneDrive error: {error}"}
    except Exception as e:
        return {"ok": False, "message": str(e)}
