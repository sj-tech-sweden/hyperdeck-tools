"""SMB/CIFS storage plugin.

Uploads files to SMB/CIFS shares (Windows file shares, Samba, etc.)
using the smbprotocol library. No manual mounting required.
"""

import logging
import os
import re
import uuid

from app.backend.utils import PARTIAL_SUFFIX

logger = logging.getLogger(__name__)

CHUNK_SIZE = 1024 * 1024

PLUGIN_LABEL = "SMB / CIFS Share"
PLUGIN_DESCRIPTION = "Upload files to a Windows file share or Samba server"
PLUGIN_STORAGE_TYPE = "smb"
PLUGIN_CONFIG_FIELDS = [
    {"key": "server", "label": "Server Address", "type": "text", "required": True, "default": ""},
    {"key": "share", "label": "Share Name", "type": "text", "required": True, "default": ""},
    {"key": "username", "label": "Username", "type": "text", "required": True, "default": ""},
    {"key": "password", "label": "Password", "type": "password", "required": True, "default": ""},
    {"key": "domain", "label": "Domain (optional)", "type": "text", "required": False, "default": ""},
    {"key": "port", "label": "Port", "type": "text", "required": False, "default": "445"},
    {"key": "subfolder", "label": "Subfolder (optional)", "type": "text", "required": False, "default": ""},
]


def _get_smb_connection(config: dict):
    """Create and return an SMB connection."""
    try:
        from smbprotocol.connection import Connection
        from smbprotocol.session import Session
        from smbprotocol.tree import TreeConnect
    except ImportError as exc:
        raise ImportError(f"The smbprotocol library is not installed or could not be loaded: {exc}") from exc

    server = config.get("server", "")
    port = int(config.get("port", 445) or 445)
    username = config.get("username", "")
    password = config.get("password", "")
    domain = config.get("domain", "")
    share = config.get("share", "")

    if not server or not share:
        raise ValueError("Enter the server address and the share name.")

    if domain and username and "\\" not in username and "@" not in username:
        username = f"{domain}\\{username}"

    conn = Connection(uuid.uuid4(), server_name=server, port=port)
    conn.connect()

    session = Session(conn, username=username, password=password)
    session.connect()

    tree = TreeConnect(session, f"\\\\{server}\\{share}")
    tree.connect()

    return conn, session, tree


def _ensure_directory(tree, path_parts: list[str]) -> None:
    """Ensure a directory path exists on the SMB share."""
    from smbprotocol.open import (
        CreateDisposition,
        CreateOptions,
        FileAttributes,
        FilePipePrinterAccessMask,
        ImpersonationLevel,
        Open,
    )

    current = ""
    for part in path_parts:
        current = f"{current}\\{part}" if current else part
        try:
            f = Open(tree, current)
            f.create(
                ImpersonationLevel.Impersonation,
                FilePipePrinterAccessMask.GENERIC_READ,
                None,
                0,
                CreateDisposition.FILE_OPEN,
                CreateOptions.FILE_DIRECTORY_FILE,
                None,
            )
            f.close()
        except Exception:
            try:
                f = Open(tree, current)
                f.create(
                    ImpersonationLevel.Impersonation,
                    FilePipePrinterAccessMask.GENERIC_ALL,
                    FileAttributes.FILE_ATTRIBUTE_DIRECTORY,
                    0,
                    CreateDisposition.FILE_CREATE,
                    CreateOptions.FILE_DIRECTORY_FILE,
                    None,
                )
                f.close()
            except Exception:
                pass


def _open_file(tree, path: str, disposition, options: int = 0):
    """Open a file for writing, renaming and deleting."""
    from smbprotocol.open import FilePipePrinterAccessMask, ImpersonationLevel, Open

    f = Open(tree, path)
    f.create(
        ImpersonationLevel.Impersonation,
        FilePipePrinterAccessMask.GENERIC_WRITE | FilePipePrinterAccessMask.DELETE,
        None,
        0,
        disposition,
        options,
        None,
    )
    return f


def _rename(f, new_path: str) -> None:
    """Give an open file another name, also when there is a file with that name already."""
    from smbprotocol.file_info import FileRenameInformation
    from smbprotocol.open import SMB2SetInfoRequest

    rename = FileRenameInformation()
    rename["replace_if_exists"] = True
    rename["file_name"] = new_path

    request = SMB2SetInfoRequest()
    request["info_type"] = rename.INFO_TYPE
    request["file_info_class"] = rename.INFO_CLASS
    request["file_id"] = f.file_id
    request["buffer"] = rename
    sent = f.connection.send(request, f.tree_connect.session.session_id, f.tree_connect.tree_connect_id)
    # This raises an error if the server refused.
    f.connection.receive(sent)


def send_file(local_path: str, remote_name: str, config: dict) -> bool:
    """Upload a file to the configured SMB share."""
    conn, session, tree = None, None, None
    try:
        conn, session, tree = _get_smb_connection(config)

        from smbprotocol.open import CreateDisposition, CreateOptions

        folders = [part for part in re.split(r"[\\/]", config.get("subfolder", "").strip()) if part]
        _ensure_directory(tree, folders)
        # Windows only accepts backslashes here.
        remote_path = "\\".join([*folders, remote_name])
        partial = remote_path + PARTIAL_SUFFIX

        try:
            f = _open_file(tree, partial, CreateDisposition.FILE_OVERWRITE_IF)
            offset = 0
            with open(local_path, "rb") as local_file:
                while chunk := local_file.read(CHUNK_SIZE):
                    f.write(chunk, offset)
                    offset += len(chunk)
            f.close(get_attributes=True)
            if f.end_of_file != os.path.getsize(local_path):
                raise OSError("The upload is incomplete.")

            f = _open_file(tree, partial, CreateDisposition.FILE_OPEN)
            _rename(f, remote_path)
            f.close()
        except Exception:
            # Closing the connection below also closes the file, if it is still open.
            try:
                f.close()
                _open_file(tree, partial, CreateDisposition.FILE_OPEN, CreateOptions.FILE_DELETE_ON_CLOSE).close()
            except Exception:
                logger.warning("The unfinished file %s could not be removed from the share", partial)
            raise
        return True
    finally:
        _disconnect(conn, session, tree)


def _disconnect(*parts) -> None:
    for part in reversed(parts):
        if part:
            try:
                part.disconnect()
            except Exception:
                pass


def test_connection(config: dict) -> dict:
    """Test SMB connectivity by connecting and listing the share."""
    try:
        from smbprotocol.open import (
            CreateDisposition,
            FilePipePrinterAccessMask,
            ImpersonationLevel,
            Open,
        )
    except ImportError as e:
        return {"ok": False, "message": f"The smbprotocol library is not installed or could not be loaded: {e}"}

    conn, session, tree = None, None, None
    try:
        conn, session, tree = _get_smb_connection(config)

        f = Open(tree, "")
        f.create(
            ImpersonationLevel.Impersonation,
            FilePipePrinterAccessMask.GENERIC_READ,
            None,
            0,
            CreateDisposition.FILE_OPEN,
            0,
            None,
        )
        f.close()

        server = config.get("server", "")
        share = config.get("share", "")
        return {"ok": True, "message": f"Connected to \\\\{server}\\{share}"}
    except ImportError as e:
        return {"ok": False, "message": str(e)}
    except Exception as e:
        error_msg = str(e)
        if "STATUS_LOGON_FAILURE" in error_msg or "logon" in error_msg.lower():
            return {"ok": False, "message": "Authentication failed. Check username/password."}
        if "STATUS_BAD_NETWORK_NAME" in error_msg or "bad network" in error_msg.lower():
            return {"ok": False, "message": f"Share not found: {config.get('share', '')}"}
        return {"ok": False, "message": error_msg}
    finally:
        _disconnect(conn, session, tree)
