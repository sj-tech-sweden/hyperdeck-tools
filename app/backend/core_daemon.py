import asyncio
import datetime
import ftplib
import json
import logging
import os
import re
import shutil
import string
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from app.backend.hyperdeck_control import parse_deck_host_port, parse_hyperdeck_response, send_hyperdeck_command
from app.backend.paths import data_path
from app.backend.utils import PARTIAL_SUFFIX, copy_verified, remove_quietly

logger = logging.getLogger(__name__)

ACTIVE_EVENT_FILE = data_path("active_event.json")
CONFIG_FILE = data_path("config.json")
STAGEWIRE_FILE = data_path("stagewire.json")

# Shared runtime cache for deck state snapshots exposed via /api/state.
global_deck_state_cache: dict[str, dict[str, Any]] = {}
_deck_state_lock = threading.Lock()

_monitor_task: asyncio.Task | None = None
_monitor_stop_event: asyncio.Event | None = None
_runtime_state: dict[str, dict[str, Any]] = {}

# The event loop only keeps weak references to tasks, so hold on to them here.
_background_tasks: set[asyncio.Task] = set()

VIDEO_EXTENSIONS = (".mov", ".mp4", ".mxf")
# How long to wait between two listings, to see which clips are still being written.
GROWTH_CHECK_SECONDS = 1.0
# How often to ask a deck how long it can still record.
REMAINING_TIME_SECONDS = 10.0

# Local names claimed by running transfers. A download is only visible under its
# final name once complete, so two decks stopping together must not pick the same.
_reserved_filenames: set[str] = set()
_reserved_filenames_lock = threading.Lock()


def _is_success_code(code: Any) -> bool:
    try:
        code_int = int(code)
    except (TypeError, ValueError):
        return False
    # 1xx codes are HyperDeck failures (104 disk full, 110 no input, ...).
    return 200 <= code_int < 300


def _transport_status_display(raw_status: str) -> str:
    raw = (raw_status or "").strip().lower()
    mapping = {
        "record": "Recording",
        "play": "Playing",
        "forward": "Playing",
        "reverse": "Reverse",
        "stopped": "Stopped",
        "stop": "Stopped",
        "preview": "Preview",
        "jog": "Jog",
        "shuttle": "Shuttle",
    }
    return mapping.get(raw, raw.title() if raw else "Online")


_config_cache: dict[str, Any] | None = None
_config_cache_mtime: float = 0.0


def _load_runtime_config() -> dict[str, Any]:
    global _config_cache, _config_cache_mtime
    try:
        mtime = os.path.getmtime(CONFIG_FILE) if os.path.exists(CONFIG_FILE) else 0
    except OSError:
        mtime = 0
    if _config_cache is not None and mtime == _config_cache_mtime:
        return dict(_config_cache)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                _config_cache = json.load(f) or {}
                _config_cache_mtime = mtime
                return dict(_config_cache)
        except Exception:
            pass
    _config_cache = {}
    _config_cache_mtime = 0
    return {}


def get_live_event_title() -> str:
    """Reads the active event configuration written by the web server."""
    if os.path.exists(ACTIVE_EVENT_FILE):
        try:
            with open(ACTIVE_EVENT_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return str(data.get("planned_title", "")).strip()
        except Exception:
            pass
    return ""


def get_weekday_sv3(now: datetime.datetime) -> str:
    # Swedish 3-letter weekday abbreviations, ASCII-safe for filenames.
    weekday_names = ["man", "tis", "ons", "tor", "fre", "lor", "son"]
    return weekday_names[now.weekday()]


def _resolve_deck_stage(config: dict[str, Any], deck_name: str) -> str:
    mode = str(config.get("stage_mode", "global"))
    if mode == "per_deck":
        return str((config.get("deck_stages") or {}).get(deck_name, "")).strip()
    return str(config.get("global_stage", "")).strip()


FILENAME_TOKENS = frozenset({
    "deck_name", "stage", "slot_id", "planned_title", "original_base", "ext",
    "year", "month", "day", "hour", "minute", "second", "weekday_sv3", "job",
})


def filename_template_error(template: str) -> str:
    """Return why a naming template cannot be used, or an empty string."""
    try:
        used = {name for _text, name, _spec, _conversion in string.Formatter().parse(template) if name is not None}
        unknown = sorted(used - FILENAME_TOKENS)
        if unknown:
            names = ", ".join(f"{{{name}}}" for name in unknown)
            return f"The naming template uses unknown tokens: {names}"
        template.format(**dict.fromkeys(FILENAME_TOKENS, "1"))
    except (ValueError, IndexError, KeyError) as exc:
        return f"The naming template cannot be read: {exc}"
    return ""


def _filename_safe(value: str) -> str:
    """Make a title or name usable in a filename. A slash would otherwise start a folder."""
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "-", value).replace(" ", "_")


def _relative_path(name: str) -> str:
    """Return *name* as a path that stays below the destination folder."""
    parts = [part.strip() for part in str(name or "").replace("\\", "/").split("/")]
    return "/".join(part for part in parts if part not in ("", ".", ".."))


def stagewire_job_title() -> str:
    """Return the name of the job that was chosen in Stagewire, or nothing."""
    try:
        with open(STAGEWIRE_FILE, encoding="utf-8") as f:
            return str((json.load(f).get("job") or {}).get("title") or "").strip()
    except (OSError, ValueError, AttributeError):
        return ""


def generate_target_filename(
    deck_name: str,
    template: str,
    stage: str = "",
    ext: str = ".mov",
    original_base: str = "",
    slot_id: str = "1",
    started_at: datetime.datetime | None = None,
    title: str | None = None,
) -> str:
    """Name a recording. Without *title* it gets the title of the active event."""
    now = started_at or datetime.datetime.now()
    safe_deck_name = _filename_safe(deck_name)
    title_context = get_live_event_title() if title is None else title

    job = _filename_safe(stagewire_job_title()) if "{job}" in template else ""
    if not job:
        # Without a job, what separates it from the rest of the name goes too.
        template = re.sub(r"\{job\}[ _-]*", "", template)

    # Smart fallback: no event context -> timestamp + deck.
    if not title_context:
        name = f"{now.strftime('%Y%m%d_%H%M')}_{safe_deck_name}{ext or '.mov'}"
        return _relative_path(f"{job}{'/' if '{job}/' in template else '_'}{name}") if job else name

    tokens = {
        "deck_name": safe_deck_name,
        "stage": _filename_safe(stage) if stage else "",
        "slot_id": str(slot_id),
        "planned_title": _filename_safe(title_context),
        "original_base": original_base,
        "ext": ext or ".mov",
        "year": now.strftime("%Y"),
        "month": now.strftime("%m"),
        "day": now.strftime("%d"),
        "hour": now.strftime("%H"),
        "minute": now.strftime("%M"),
        "second": now.strftime("%S"),
        "weekday_sv3": get_weekday_sv3(now),
        "job": job,
    }
    try:
        rendered = template.format(**tokens)
        # Guard against templates like "... .{ext}" when ext already contains a leading dot.
        while ".." in rendered:
            rendered = rendered.replace("..", ".")
        # Without its extension, a recording cannot be opened. The template may leave it out.
        if "{ext" not in template and not rendered.lower().endswith(VIDEO_EXTENSIONS):
            rendered += tokens["ext"]
        return _relative_path(rendered)
    except Exception:
        return f"{now.strftime('%Y%m%d_%H%M')}_{safe_deck_name}{ext or '.mov'}"


def _dedupe_filename_for_destinations(destinations: list[str], requested_filename: str) -> str:
    """Return a collision-safe filename by appending _2, _3, ... before extension.

    The name may start with subfolders, which are relative to the destination.
    """
    clean = _relative_path(requested_filename) or "capture.mov"
    stem, suffix = os.path.splitext(clean)

    def _exists_anywhere(candidate: str) -> bool:
        if candidate in _reserved_filenames:
            return True
        for dest in destinations:
            try:
                if os.path.exists(os.path.join(dest, candidate)):
                    return True
            except Exception:
                continue
        return False

    if not _exists_anywhere(clean):
        return clean

    counter = 2
    while counter <= 9999:
        candidate = f"{stem}_{counter}{suffix}"
        if not _exists_anywhere(candidate):
            return candidate
        counter += 1

    # Final fallback for pathological cases.
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{stem}_{ts}{suffix}"


def reserve_filename(destinations: list[str], requested: str, exact: bool = False) -> str | None:
    """Claim a local filename for one transfer; pair with ``release_filename``.

    With *exact* the requested name is used as is, and None is returned when
    another running transfer already claimed it.
    """
    with _reserved_filenames_lock:
        if exact:
            if requested in _reserved_filenames:
                return None
            name = requested
        else:
            name = _dedupe_filename_for_destinations(destinations, requested)
        _reserved_filenames.add(name)
        return name


def release_filename(name: str) -> None:
    with _reserved_filenames_lock:
        _reserved_filenames.discard(name)


def _open_deck_ftp(host: str, slot_id: str, timeout: float) -> ftplib.FTP:
    ftp = ftplib.FTP(host, timeout=timeout)
    try:
        ftp.login()
        # Many servers only answer SIZE in binary mode.
        ftp.voidcmd("TYPE I")
        ftp.cwd(str(slot_id))
    except Exception:
        ftp.close()
        raise
    return ftp


def _close_ftp(ftp: ftplib.FTP | None) -> None:
    if ftp is None:
        return
    try:
        ftp.quit()
    except Exception:
        ftp.close()


def _list_names(ftp: ftplib.FTP) -> list[str]:
    names = ftp.nlst()
    # Listing switched to text mode, in which many servers do not answer SIZE.
    ftp.voidcmd("TYPE I")
    return names


def _snapshot_clips_sync(host: str, slot_id: str) -> dict[str, int | None] | None:
    """Return {clip name: size} for a slot, or None when it could not be listed.

    A size is None when the deck does not report it.
    """
    ftp = None
    try:
        ftp = _open_deck_ftp(host, slot_id, timeout=12)
        clips: dict[str, int | None] = {}
        for raw_name in _list_names(ftp):
            name = os.path.basename(str(raw_name))
            if not name.lower().endswith(VIDEO_EXTENSIONS):
                continue
            try:
                clips[name] = ftp.size(name)
            except Exception:
                clips[name] = None
        return clips
    except Exception as exc:
        logger.warning("Could not list clips on %s slot %s: %s", host, slot_id, exc)
        return None
    finally:
        _close_ftp(ftp)


def _natural_key(name: str) -> list[tuple[int, int, str]]:
    return [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in re.split(r"([0-9]+)", name.lower()) if p]


def _newest_clip_sync(host: str, slot_id: str, names: list[str]) -> str:
    """Pick the newest of *names* by modification time, else by clip number."""
    if len(names) == 1:
        return names[0]
    fallback = max(names, key=_natural_key)
    ftp = None
    try:
        ftp = _open_deck_ftp(host, slot_id, timeout=12)
        modified = {name: ftp.sendcmd(f"MDTM {name}").split()[-1] for name in names}
        newest = max(modified.values())
        return max((n for n in names if modified[n] == newest), key=_natural_key)
    except Exception:
        return fallback
    finally:
        _close_ftp(ftp)


def _changed_clips(before: dict[str, int | None], after: dict[str, int | None]) -> list[str]:
    """Clips that appeared or grew. A clip being recorded can already be in *before*."""
    return [
        name
        for name, size in after.items()
        if name not in before or (size is not None and before[name] is not None and size != before[name])
    ]


def _find_recorded_clips_sync(
    host: str, slot_id: str, before: dict[str, int | None] | None, is_recording: Callable[[], bool] = lambda: False
) -> tuple[list[str], bool]:
    """Find the clips that were recorded since *before*. Returns (names, is_certain).

    *before* is the listing taken when recording started. Without a usable one
    the newest clip is the best guess, which is reported as not certain. A clip
    that is still being written is left out: the deck may be recording again.
    """
    first = _snapshot_clips_sync(host, slot_id)
    if not first:
        return [], False
    time.sleep(GROWTH_CHECK_SECONDS)
    after = _snapshot_clips_sync(host, slot_id)
    if not after:
        return [], False
    growing = set(_changed_clips(first, after))
    finished = {name: size for name, size in after.items() if name not in growing}
    changed = list(finished) if before is None else [n for n in _changed_clips(before, after) if n in finished]
    if is_recording() and not growing and len(changed) > 1:
        # The deck does not show which clip grows. The newest one is being recorded.
        changed.remove(_newest_clip_sync(host, slot_id, changed))
    sizes_known = before is not None and all(size is not None for size in [*before.values(), *after.values()])
    if before is not None and (changed or sizes_known):
        return sorted(changed, key=_natural_key), True
    if before is not None:
        changed = list(finished)
    return ([_newest_clip_sync(host, slot_id, changed)] if changed else []), False


@dataclass
class TransferResult:
    """Outcome per destination folder."""

    completed: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return bool(self.completed) and not self.failed

    def error_summary(self) -> str:
        if self.ok:
            return ""
        reasons = "; ".join(f"{dest}: {reason}" for dest, reason in self.failed.items())
        prefix = f"Copied to {', '.join(self.completed)}, but not to all folders." if self.completed \
            else "The copy failed."
        return f"{prefix} {reasons or 'No destination folders configured.'}"


def _check_destination(dest: str, needed: int | None) -> None:
    # Never create the folder: if a drive is unplugged that would silently
    # record onto the system disk instead.
    if not os.path.isdir(dest):
        raise OSError("folder not found (is the drive connected?)")
    if needed is not None and shutil.disk_usage(dest).free < needed:
        raise OSError("not enough free space")


def _make_subfolder(dest: str, local_filename: str) -> None:
    """Create the folders that a naming template adds below an existing destination."""
    subfolder = os.path.dirname(local_filename)
    if subfolder:
        os.makedirs(os.path.join(dest, subfolder), exist_ok=True)


def _has_complete_file(path: str, size: int | None) -> bool:
    return size is not None and os.path.isfile(path) and os.path.getsize(path) == size


def _copy_verified(source: str, dest: str, local_filename: str) -> None:
    target = os.path.join(dest, local_filename)
    size = os.path.getsize(source)
    if _has_complete_file(target, size):
        return
    _check_destination(dest, size)
    _make_subfolder(dest, local_filename)
    copy_verified(source, target)


def _download_verified(ftp: ftplib.FTP, remote_filename: str, size: int | None, target: str, on_progress) -> None:
    partial = target + PARTIAL_SUFFIX
    downloaded = 0
    try:
        with open(partial, "wb") as f:
            def _write_chunk(chunk: bytes) -> None:
                nonlocal downloaded
                f.write(chunk)
                downloaded += len(chunk)
                on_progress(downloaded)

            ftp.retrbinary(f"RETR {remote_filename}", _write_chunk)
        if size is not None and downloaded != size:
            raise OSError(f"download is incomplete ({downloaded} of {size} bytes)")
        if downloaded == 0:
            raise OSError("the deck sent an empty file")
        os.replace(partial, target)
    except Exception:
        remove_quietly(partial)
        raise


def _download_and_distribute_sync(
    host: str,
    slot_id: str,
    remote_filename: str,
    local_filename: str,
    destinations: list[str],
    progress_callback=None,
    max_retries: int = 3,
) -> TransferResult:
    """Download a clip once and copy it to every destination. Never raises.

    Files are written under a temporary name and only renamed once their size is
    verified, so a file with its final name is always complete.
    """
    result = TransferResult()

    def _emit_progress(downloaded: int, total: int, started: float) -> None:
        if not progress_callback:
            return
        pct = max(0, min(100, int(downloaded / total * 100))) if total else 0
        try:
            progress_callback(pct, downloaded, total, max(0.0, time.monotonic() - started))
        except TypeError:
            progress_callback(pct)

    def _download_to_first_usable(attempt: int) -> None:
        ftp = _open_deck_ftp(host, slot_id, timeout=30)
        try:
            try:
                size = ftp.size(remote_filename)
            except Exception:
                size = None

            usable = []
            for dest in destinations:
                try:
                    if not _has_complete_file(os.path.join(dest, local_filename), size):
                        _check_destination(dest, size)
                    usable.append(dest)
                except OSError as exc:
                    result.failed[dest] = str(exc)
            if not usable:
                return

            # Move on to another folder if writing to the first one failed.
            dest = usable[attempt % len(usable)]
            target = os.path.join(dest, local_filename)
            started = time.monotonic()
            if not _has_complete_file(target, size):
                _emit_progress(0, size or 0, started)
                try:
                    _make_subfolder(dest, local_filename)
                    _download_verified(
                        ftp, remote_filename, size, target,
                        lambda done: _emit_progress(done, size or 0, started),
                    )
                except Exception as exc:
                    result.failed[dest] = str(exc)
                    raise
            result.failed.pop(dest, None)
            result.completed.append(dest)
        finally:
            _close_ftp(ftp)

    for attempt in range(max_retries):
        if attempt:
            time.sleep(2 * attempt)
        if not result.completed:
            try:
                _download_to_first_usable(attempt)
            except Exception as exc:
                logger.warning("Download of %s from %s failed: %s", remote_filename, host, exc)
                for dest in destinations:
                    result.failed.setdefault(dest, str(exc))
        if not result.completed:
            continue

        source = os.path.join(result.completed[0], local_filename)
        for dest in destinations:
            if dest in result.completed:
                continue
            try:
                _copy_verified(source, dest, local_filename)
                result.completed.append(dest)
                result.failed.pop(dest, None)
            except Exception as exc:
                logger.warning("Copy of %s to %s failed: %s", local_filename, dest, exc)
                result.failed[dest] = str(exc)
        if not result.failed:
            break

    if progress_callback and result.completed:
        _emit_progress(1, 1, time.monotonic())
    return result


def _list_recordings_from_ftp_sync(host: str, slot_id: str) -> list[dict[str, Any]]:
    """List the video files in a slot. Raises when the deck cannot be reached."""
    recordings: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _collect_from_current_dir(ftp: ftplib.FTP) -> None:
        names: list[str] = []
        try:
            names = _list_names(ftp)
        except Exception:
            names = []

        for raw_name in names:
            name = os.path.basename(str(raw_name or "").strip())
            lower = name.lower()
            if not lower.endswith((".mov", ".mp4", ".mxf")):
                continue
            if name in seen:
                continue
            seen.add(name)

            size = 0
            try:
                size = int(ftp.size(raw_name) or 0)
            except Exception:
                try:
                    size = int(ftp.size(name) or 0)
                except Exception:
                    size = 0

            recordings.append({"name": name, "size": size, "modified": ""})

    ftp = ftplib.FTP(host, timeout=15)
    try:
        ftp.login()

        # Some models expose files in /<slot>, others in root.
        target_slot = str(slot_id or "1").strip() or "1"
        probe_paths = [f"/{target_slot}", target_slot, "/", ""]

        for path in probe_paths:
            try:
                if path:
                    ftp.cwd(path)
                _collect_from_current_dir(ftp)
            except Exception:
                continue
    finally:
        _close_ftp(ftp)

    recordings.sort(key=lambda item: str(item.get("name", "")).lower(), reverse=True)
    return recordings


def recording_end_time(host: str, slot_id: str, remote_filename: str) -> datetime.datetime | None:
    """Ask the deck when a recording was finished, in local time. None if it does not tell."""
    ftp = None
    try:
        ftp = _open_deck_ftp(host, slot_id, timeout=15)
        stamp = ftp.sendcmd(f"MDTM {remote_filename}").split()[-1][:14]
        modified = datetime.datetime.strptime(stamp, "%Y%m%d%H%M%S")
    except (OSError, EOFError, ftplib.Error, ValueError, IndexError):
        return None
    finally:
        _close_ftp(ftp)
    # The FTP standard says UTC. A time that has not come yet shows that this deck sends its local time.
    local = modified.replace(tzinfo=datetime.UTC).astimezone().replace(tzinfo=None)
    return modified if local > datetime.datetime.now() + datetime.timedelta(minutes=5) else local


async def list_recordings_from_deck(host: str, slot_id: str = "1") -> list[dict[str, Any]]:
    return await asyncio.to_thread(_list_recordings_from_ftp_sync, host, slot_id)


def _upload_playback_file_to_deck_sync(host: str, slot_id: str, filename: str, file_path: str) -> dict[str, Any]:
    target_slot = str(slot_id or "1").strip() or "1"
    clean_name = os.path.basename(str(filename or "").strip())
    if not clean_name:
        raise ValueError("filename is required")

    ftp = ftplib.FTP(host, timeout=30)
    try:
        ftp.login()
        try:
            ftp.cwd(target_slot)
        except Exception:
            ftp.cwd(f"/{target_slot}")

        with open(file_path, "rb") as f:
            ftp.storbinary(f"STOR {clean_name}", f)

        size = os.path.getsize(file_path)
        try:
            size = int(ftp.size(clean_name) or size)
        except Exception:
            pass

        return {"filename": clean_name, "size": size, "slot_id": target_slot}
    finally:
        try:
            ftp.quit()
        except Exception:
            pass


async def upload_playback_file_to_deck(host: str, slot_id: str, filename: str, file_path: str) -> dict[str, Any]:
    return await asyncio.to_thread(_upload_playback_file_to_deck_sync, host, slot_id, filename, file_path)


async def _trigger_transfer_for_stop(
    deck_name: str,
    host: str,
    slot_id: str,
    started_at: datetime.datetime,
    config: dict[str, Any],
    clips_before: dict[str, int | None] | None = None,
    title: str | None = None,
) -> None:
    """Transfer the clip that was just recorded, and always leave a final state."""
    runtime = _runtime_state.setdefault(host, {})
    try:
        await _transfer_recorded_clips(deck_name, host, slot_id, started_at, config, clips_before, title)
    except Exception as exc:
        logger.exception("Transfer from %s failed", host)
        _finish_transfer(host, "Copy failed", f"The copy failed: {exc}")
    finally:
        runtime["is_transferring"] = False


def _finish_transfer(host: str, status: str, error: str = "") -> None:
    runtime = _runtime_state.setdefault(host, {})
    runtime["is_transferring"] = False
    runtime["transfer_eta_seconds"] = None if error else 0
    # Kept until the next recording, because polling soon replaces the status.
    runtime["transfer_error"] = error
    with _deck_state_lock:
        state = dict(global_deck_state_cache.get(host, {}))
        state["status"] = status
        state["is_transferring"] = False
        state["transfer_eta_seconds"] = runtime["transfer_eta_seconds"]
        state["transfer_error"] = error
        global_deck_state_cache[host] = state


async def _transfer_recorded_clips(
    deck_name: str,
    host: str,
    slot_id: str,
    started_at: datetime.datetime,
    config: dict[str, Any],
    clips_before: dict[str, int | None] | None,
    title: str | None = None,
) -> None:
    from app.backend.transfer_log import log_transfer_start

    destinations = [str(p).strip() for p in (config.get("destinations") or []) if str(p).strip()]
    if not destinations:
        _finish_transfer(host, "Not Copied", "The recording was not copied, because no destination folder is set.")
        return

    runtime = _runtime_state.setdefault(host, {})
    clips: list[str] = []
    certain = False
    for attempt in range(6):
        await asyncio.sleep(1.2 if attempt == 0 else 1.5)
        clips, certain = await asyncio.to_thread(
            _find_recorded_clips_sync, host, slot_id, clips_before, lambda: bool(runtime.get("was_recording"))
        )
        if clips:
            break
    if not clips:
        _finish_transfer(
            host,
            "Copy failed (no clip found)",
            f"No new clip was found in slot {slot_id} after recording. Check the deck and copy it by hand.",
        )
        return
    if not certain:
        logger.warning("Could not compare clips on %s; assuming %s is the new recording", host, clips[0])

    stage = _resolve_deck_stage(config, deck_name)
    template = str(config.get("filename_template") or "{year}{month}{day}_{planned_title}{ext}")
    # There can be more than one, when the deck was stopped and started between two polls.
    local_names = {}
    for clip in clips:
        original_base, ext = os.path.splitext(clip)
        local_names[clip] = reserve_filename(destinations, generate_target_filename(
            deck_name=deck_name,
            template=template,
            stage=stage,
            ext=ext,
            original_base=original_base,
            slot_id=slot_id,
            started_at=started_at,
            title=title,
        ))
        # Note them all, so that those that still wait are not forgotten in a restart.
        log_transfer_start(host, slot_id, clip, local_names[clip])
    errors = []
    for clip, local_filename in local_names.items():
        try:
            result = await run_transfer(deck_name, host, slot_id, clip, local_filename, destinations, config)
        finally:
            release_filename(local_filename)
        if not result.ok:
            errors.append(f"{clip}: {result.error_summary()}")
    if errors and len(clips) > 1:
        _finish_transfer(host, "Copy incomplete", " ".join(errors))


async def run_transfer(
    deck_name: str,
    host: str,
    slot_id: str,
    latest_file: str,
    local_filename: str,
    destinations: list[str],
    config: dict[str, Any],
) -> TransferResult:
    """Copy one clip to all destinations and storages, and show the progress on the card."""
    runtime = _runtime_state.setdefault(host, {})
    runtime["is_transferring"] = True
    runtime["transfer_progress"] = 0
    runtime["transfer_file"] = local_filename
    current = dict(global_deck_state_cache.get(host, {}))
    global_deck_state_cache[host] = {
        **current,
        "name": deck_name,
        "connected": True,
        "status": "Copying",
        "transport_status": current.get("transport_status", "Stopped"),
        "progress": 0,
        "file": local_filename,
        "is_transferring": True,
    }

    from app.backend.transfer_log import log_transfer_start

    log_transfer_start(host, slot_id, latest_file, local_filename)

    def _progress_callback(pct: int, downloaded: int = 0, total: int = 0, elapsed: float = 0.0) -> None:
        runtime["transfer_progress"] = pct
        eta_seconds = None
        if total > 0 and downloaded > 0 and elapsed > 0:
            remaining = max(total - downloaded, 0)
            rate = downloaded / elapsed
            if rate > 0:
                eta_seconds = int(remaining / rate)
        runtime["transfer_eta_seconds"] = eta_seconds

        with _deck_state_lock:
            state = dict(global_deck_state_cache.get(host, {}))
            state["progress"] = pct
            state["file"] = local_filename
            state["status"] = f"Copying ({pct}%)"
            state["is_transferring"] = True
            state["transfer_eta_seconds"] = eta_seconds
            global_deck_state_cache[host] = state

    result = await asyncio.to_thread(
        _download_and_distribute_sync,
        host,
        slot_id,
        latest_file,
        local_filename,
        destinations,
        _progress_callback,
    )

    from app.backend.transfer_log import log_transfer_complete, log_transfer_failed

    if result.ok:
        runtime["transfer_progress"] = 100
        _finish_transfer(host, "Copied")
        log_transfer_complete(host, slot_id, latest_file, local_filename, result.completed)
    else:
        status = "Copy incomplete" if result.completed else "Copy failed"
        _finish_transfer(host, status, result.error_summary())
        log_transfer_failed(host, slot_id, latest_file, result.completed)
    if result.completed:
        _distribute_to_storage_destinations(local_filename, config)
    return result


async def _wait_until_deck_answers(host: str) -> None:
    while True:
        runtime = _runtime_state.get(host, {})
        # The first failures after a start do not count as a lost connection yet, so look for an answer.
        if runtime.get("poll_failures") == 0 and runtime.get("last_transport_status") != "Configured":
            return
        await asyncio.sleep(1)


async def _resume_transfers_from_deck(deck_name: str, host: str, transfers: list[dict[str, Any]]) -> None:
    try:
        # After a power cut, the deck can need more time to start than this program.
        await _wait_until_deck_answers(host)
        for item in transfers:
            config = _load_runtime_config()
            destinations = [str(p).strip() for p in (config.get("destinations") or []) if str(p).strip()]
            logger.info("Continuing with %s from %s", item["remote_filename"], host)
            await run_transfer(
                deck_name, host, item["slot_id"], item["remote_filename"], item["local_filename"], destinations, config
            )
    finally:
        for item in transfers:
            release_filename(item["local_filename"])


def resume_interrupted_transfers() -> None:
    """Start again with the recordings that were being copied when the program stopped."""
    from app.backend.transfer_log import interrupted_transfers, log_transfer_failed

    decks = _load_runtime_config().get("hyperdecks") or {}
    deck_names = {parse_deck_host_port(value)[0]: str(name) for name, value in decks.items()}
    by_host: dict[str, list[dict[str, Any]]] = {}
    for item in interrupted_transfers():
        host = item["deck_host"]
        # Claim the name now, so that a new recording does not take it.
        if host in deck_names and reserve_filename([], item["local_filename"], exact=True):
            by_host.setdefault(host, []).append(item)
        else:
            log_transfer_failed(host, item["slot_id"], item["remote_filename"])
    for host, transfers in by_host.items():
        _start_background(_resume_transfers_from_deck(deck_names[host], host, transfers))


def _distribute_to_storage_destinations(local_filename: str, config: dict[str, Any]) -> None:
    """Queue file transfers to all enabled storage destinations."""
    from app.backend.storage_plugin_manager import (
        get_enabled_storage_destinations,
        get_or_create_queue,
    )

    storage_dests = get_enabled_storage_destinations()
    if not storage_dests:
        return

    destinations = [str(p).strip() for p in (config.get("destinations") or []) if str(p).strip()]
    if not destinations:
        return

    local_path = ""
    for dest_dir in destinations:
        candidate = os.path.join(dest_dir, local_filename)
        if os.path.exists(candidate):
            local_path = candidate
            break

    if not local_path:
        return

    for dest in storage_dests:
        if not dest.get("id") or not dest.get("plugin_type"):
            continue
        # Not every storage service creates folders, so keep them as part of the name.
        remote_name = local_filename.replace("/", "_")
        get_or_create_queue(dest["id"], dest.get("max_concurrent", 1)).queue_transfer(local_path, remote_name)


def _start_background(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def _take_clip_snapshot(runtime: dict[str, Any], slot_id: str) -> dict[str, int | None] | None:
    """Return the listing from the start of the recording, if it can be trusted."""
    snapshot = runtime.get("clip_snapshot")
    runtime["clip_snapshot"] = None
    if not snapshot:
        return None
    snapshot_slot, task = snapshot
    # A listing that is still running may already include the finished clip.
    if snapshot_slot != slot_id or not task.done() or task.cancelled() or task.exception():
        return None
    return task.result()


def _event_at_start(config: dict[str, Any], deck_name: str) -> dict[str, Any]:
    from app.backend import server

    return {"event": server.event_for_deck(config, deck_name), "active": server.load_active_event()}


def _title_at_stop(config: dict[str, Any], deck_name: str, runtime: dict[str, Any]) -> str:
    """Return the title for the recording that just ended.

    It keeps the event that it started with, because the next one may be due by now.
    An event that someone has chosen by hand in the meantime wins.
    """
    from app.backend import server

    start = runtime.get("recording_event") or {}
    event = start.get("event") or {}
    active = server.load_active_event()
    by_hand = isinstance(active.get("chosen_over"), list) or not config.get("schedule_auto_mode", True)
    if not event or (by_hand and active.get("id") != start["active"].get("id")):
        event = server.event_for_deck(config, deck_name)
    # Follow a title that was corrected during the recording.
    event = next((item for item in server.load_schedule() if item.get("id") == event.get("id")), event)
    return str(event.get("planned_title") or "").strip()


def _refresh_active_event(config: dict[str, Any]) -> None:
    from app.backend import server

    try:
        server.refresh_active_event(config)
    except Exception:
        logger.exception("Could not update the active event")


async def _check_remaining_time(host: str, slot_id: str, runtime: dict[str, Any]) -> None:
    """Note how long the deck can still record in the slot that it uses."""
    now = time.monotonic()
    if runtime.get("remaining_slot") == slot_id and now - runtime["remaining_checked_at"] < REMAINING_TIME_SECONDS:
        return
    runtime.update(remaining_slot=slot_id, remaining_checked_at=now, remaining_seconds=None)
    # An empty slot, or none, is an answer without a time.
    with suppress(OSError, ValueError, asyncio.TimeoutError):
        info = parse_hyperdeck_response(await send_hyperdeck_command(host, f"slot info: slot id: {slot_id}"))
        if _is_success_code(info.get("_code", 0)) and info.get("status") == "mounted":
            runtime["remaining_seconds"] = int(info["recording time"]) if "recording time" in info else None


async def _poll_single_deck(deck_name: str, host: str, config: dict[str, Any]) -> None:
    runtime = _runtime_state.setdefault(host, {
        "was_recording": False,
        "record_started_at": None,
        "is_transferring": False,
        "transfer_progress": 0,
        "transfer_file": "",
        "transfer_eta_seconds": None,
        "poll_failures": 0,
        "last_transport_status": "Configured",
        "last_slot_id": "1",
        "transfer_error": "",
        "clip_snapshot": None,
    })
    connected = False
    status_display = "Configured"
    transport_status_display = "Configured"
    slot_id = "1"

    try:
        response = await send_hyperdeck_command(host, "transport info")
        parsed = parse_hyperdeck_response(response)
        code = parsed.get("_code", 0)
        if _is_success_code(code):
            connected = True
            runtime["poll_failures"] = 0
            raw = str(parsed.get("status", "online")).strip().lower()
            slot_id = str(parsed.get("slot id", "1") or "1")
            transport_status_display = _transport_status_display(raw)
            runtime["last_transport_status"] = transport_status_display
            runtime["last_slot_id"] = slot_id
            status_display = transport_status_display

            is_recording = raw.startswith("record")
            was_recording = bool(runtime.get("was_recording"))

            def _start_snapshot() -> None:
                snapshot = _start_background(asyncio.to_thread(_snapshot_clips_sync, host, slot_id))
                runtime["clip_snapshot"] = (slot_id, snapshot)

            if is_recording and not was_recording:
                runtime["record_started_at"] = datetime.datetime.now()
                runtime["transfer_progress"] = 0
                runtime["transfer_error"] = ""
                runtime["recording_event"] = _event_at_start(config, deck_name)
                _start_snapshot()
            elif is_recording and slot_id != (runtime.get("clip_snapshot") or (slot_id,))[0]:
                # The card was full and the deck went on in the other slot.
                full_slot = runtime["clip_snapshot"][0]
                _start_background(_trigger_transfer_for_stop(
                    deck_name, host, full_slot, runtime.get("record_started_at") or datetime.datetime.now(), config,
                    _take_clip_snapshot(runtime, full_slot), _title_at_stop(config, deck_name, runtime),
                ))
                _start_snapshot()
            if (not is_recording) and was_recording and (raw in {"stopped", "preview"} or raw.startswith("stop")):
                started_at = runtime.get("record_started_at") or datetime.datetime.now()
                clips_before = _take_clip_snapshot(runtime, slot_id)
                title = _title_at_stop(config, deck_name, runtime)
                _start_background(
                    _trigger_transfer_for_stop(deck_name, host, slot_id, started_at, config, clips_before, title)
                )
            runtime["was_recording"] = is_recording
            await _check_remaining_time(host, slot_id, runtime)
        else:
            runtime["poll_failures"] = int(runtime.get("poll_failures", 0) or 0) + 1
            transport_status_display = str(runtime.get("last_transport_status") or "Configured")
    except Exception:
        runtime["poll_failures"] = int(runtime.get("poll_failures", 0) or 0) + 1
        transport_status_display = str(runtime.get("last_transport_status") or "Configured")

    existing = dict(global_deck_state_cache.get(host, {}))
    failures = int(runtime.get("poll_failures", 0) or 0)
    if not connected and failures <= 3:
        connected = bool(existing.get("connected", True))
        if not status_display or status_display == "Configured":
            status_display = str(existing.get("status") or "Monitoring")
        if not transport_status_display or transport_status_display == "Configured":
            existing_ts = existing.get("transport_status")
            runtime_ts = runtime.get("last_transport_status")
            transport_status_display = str(existing_ts or runtime_ts or "Monitoring")

    is_transferring = bool(runtime.get("is_transferring"))
    transfer_progress = int(runtime.get("transfer_progress", 0) or 0)
    transfer_file = str(runtime.get("transfer_file", "") or "")
    transfer_eta_seconds = runtime.get("transfer_eta_seconds")
    if is_transferring:
        status_display = f"Copying ({max(0, min(100, transfer_progress))}%)"

    global_deck_state_cache[host] = {
        "name": deck_name,
        "connected": connected,
        "status": status_display if connected else "Configured",
        "transport_status": transport_status_display if connected else "Configured",
        "is_transferring": is_transferring,
        "progress": max(0, min(100, transfer_progress)) if is_transferring else int(existing.get("progress", 0) or 0),
        "file": transfer_file if is_transferring else existing.get("file", ""),
        "transfer_eta_seconds": transfer_eta_seconds if is_transferring else existing.get("transfer_eta_seconds"),
        "transfer_error": str(runtime.get("transfer_error") or ""),
        "remaining_recording_seconds": runtime.get("remaining_seconds") if connected else None,
    }


async def _monitor_loop() -> None:
    global _monitor_stop_event
    while _monitor_stop_event is not None and not _monitor_stop_event.is_set():
        config = _load_runtime_config()
        decks = config.get("hyperdecks", {}) if isinstance(config, dict) else {}
        if isinstance(decks, dict) and decks:
            # Also when no page is open, because recordings can be started on the deck itself.
            _refresh_active_event(config)
            hosts = {str(name): parse_deck_host_port(value)[0] for name, value in decks.items()}
            await asyncio.gather(
                *[_poll_single_deck(name, host, config) for name, host in hosts.items()],
                return_exceptions=True,
            )
            active_hosts = set(hosts.values())
            for stale_host in list(global_deck_state_cache.keys()):
                if stale_host not in active_hosts:
                    global_deck_state_cache.pop(stale_host, None)
                    _runtime_state.pop(stale_host, None)
        else:
            global_deck_state_cache.clear()
            _runtime_state.clear()

        try:
            await asyncio.wait_for(_monitor_stop_event.wait(), timeout=1.5)
        except asyncio.TimeoutError:
            pass


def start_background_monitor() -> None:
    global _monitor_task, _monitor_stop_event
    if _monitor_task and not _monitor_task.done():
        return
    _monitor_stop_event = asyncio.Event()
    _monitor_task = asyncio.create_task(_monitor_loop())


async def stop_background_monitor() -> None:
    global _monitor_task, _monitor_stop_event
    if not _monitor_task:
        return
    if _monitor_stop_event:
        _monitor_stop_event.set()
    try:
        await asyncio.wait_for(_monitor_task, timeout=3.0)
    except asyncio.TimeoutError:
        _monitor_task.cancel()
    finally:
        _monitor_task = None
        _monitor_stop_event = None
