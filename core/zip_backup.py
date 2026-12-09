import os
import json
import time
import shutil
import zipfile
import hashlib
import tempfile
from typing import Optional
from core.interfaces import IBackupManager
from core.logger import get_logger
from core.save_models import GameSaveSnapshot, SaveOperationCancelled
from typing import Any

logger = get_logger("ZipBackup")

_MANIFEST_NAME = "safelauncher_manifest.json"
MAX_ARCHIVE_MEMBERS = 100_000
MAX_ARCHIVE_EXPANDED_BYTES = 2 * 1024 * 1024 * 1024
MAX_MANIFEST_BYTES = 4 * 1024 * 1024


def _is_within(parent: str, candidate: str) -> bool:
    """True if candidate resolves inside parent, including through symlinks.

    Archive destinations can already contain symlinks (Wine prefixes commonly
    do). A lexical ``startswith`` check accepts ``prefix/link/file`` before
    noticing that ``link`` points outside the prefix, which turns a restore
    into an arbitrary local-file write. Resolve both paths first and compare
    path components rather than string prefixes.
    """
    try:
        parent_real = os.path.realpath(os.path.abspath(parent))
        cand_real = os.path.realpath(os.path.abspath(candidate))
        return os.path.commonpath((parent_real, cand_real)) == parent_real
    except OSError:
        return False


def _make_staging_dir(near_path: str) -> str:
    """Temp dir placed beside the target (same filesystem) so merges are renames."""
    probe = os.path.dirname(os.path.abspath(near_path)) or os.sep
    while not os.path.isdir(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            probe = None
            break
        probe = parent
    return tempfile.mkdtemp(prefix=".safelauncher-import-", dir=probe)


def _write_zip_atomically(export_zip_path: str, writer, error_sink=None) -> bool:
    """Build the archive at a temp path beside the target, then swap it in.

    A crash mid-compression leaves any previous good archive untouched.
    """
    out_dir = os.path.dirname(os.path.abspath(export_zip_path)) or "."
    try:
        os.makedirs(out_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".safelauncher-zip-", suffix=".tmp", dir=out_dir)
        os.close(fd)
    except Exception as e:
        logger.error(f"Could not prepare temp file for {export_zip_path}: {e}")
        return False

    try:
        writer(tmp_path)
        os.replace(tmp_path, export_zip_path)
        return True
    except Exception as e:
        if error_sink is not None:
            error_sink(e)
        logger.error(f"Save export failed: {e}")
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return False


class ZipBackupManager(IBackupManager):
    """Manages game save snapshot compression, export, and secure restoration."""

    def __init__(self):
        self.last_error = ""

    def export_save(self, save_path: str, export_zip_path: str) -> bool:
        """Legacy direct directory export."""
        if not os.path.exists(save_path):
            return False

        def writer(tmp_path: str) -> None:
            with zipfile.ZipFile(tmp_path, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as zipf:
                for root, _, files in os.walk(save_path):
                    for file in files:
                        full_path = os.path.join(root, file)
                        arcname = os.path.relpath(full_path, start=save_path)
                        zipf.write(full_path, arcname)

        return _write_zip_atomically(export_zip_path, writer)

    def export_save_locations(
        self,
        locations: list,
        export_zip_path: str,
        game_name: str = "",
        game_path: str = "",
        launcher_metadata: Optional[dict] = None,
        *,
        snapshot: Optional[GameSaveSnapshot] = None,
        cancel_check=None,
        progress_callback=None,
    ) -> bool:
        """Export multiple detected save locations with metadata manifest."""
        self.last_error = ""
        if not locations:
            self.last_error = "No save locations were supplied."
            return False

        if progress_callback is not None:
            progress_callback(0.0)

        max_source_mtime = 0.0
        max_save_mtime = 0.0
        game_abs = os.path.abspath(game_path) if game_path else ""
        prefix_dir = os.path.join(game_abs, "prefix") if game_abs else ""
        home_dir = os.path.expanduser("~")

        def classify_location(src_path: str, fallback_rel: str) -> dict:
            """Record where a location truly lives so import can map it back.

            Legacy archives (no "base") restore into the prefix only; that was
            wrong for game-folder and native (home) saves, so new exports name
            the base explicitly.
            """
            if not game_abs:
                return {}
            if prefix_dir and _is_within(prefix_dir, src_path):
                return {"base": "prefix", "relative_to_prefix": os.path.relpath(src_path, prefix_dir)}
            if _is_within(game_abs, src_path):
                return {"base": "game", "relative_to_prefix": os.path.relpath(src_path, game_abs)}
            if _is_within(home_dir, src_path):
                return {
                    "base": "home",
                    "relative_to_prefix": fallback_rel,
                    "relative_to_home": os.path.relpath(src_path, home_dir),
                }
            return {}

        def archive_member(src_file: str) -> tuple[str, float]:
            nonlocal max_source_mtime, max_save_mtime
            mtime = 0.0
            try:
                mtime = os.stat(src_file).st_mtime
                lower = os.path.basename(src_file).lower()
                is_junk = any(lower.endswith(sfx) for sfx in (
                    ".log", ".tmp", ".bak", ".old", ".dmp", ".crash",
                    ".log.1", ".log.2", ".log.3", ".log.txt",
                ))
                if not is_junk:
                    max_save_mtime = max(max_save_mtime, mtime)
                max_source_mtime = max(max_source_mtime, mtime)
            except OSError:
                pass
            return src_file, mtime

        def walk_files(src_path: str):
            if os.path.isfile(src_path):
                if os.path.islink(src_path):
                    return
                yield archive_member(src_path), os.path.basename(src_path)
            else:
                for root, dirs, files in os.walk(src_path, followlinks=False):
                    dirs[:] = [name for name in dirs if not os.path.islink(os.path.join(root, name))]
                    for file in files:
                        full_path = os.path.join(root, file)
                        if os.path.islink(full_path):
                            continue
                        yield archive_member(full_path), os.path.relpath(full_path, start=src_path)

        try:
            def writer(tmp_path: str) -> None:
                nonlocal max_source_mtime, max_save_mtime
                written_any = False
                with zipfile.ZipFile(tmp_path, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as zipf:
                    items_meta = []
                    for idx, loc in enumerate(locations):
                        if cancel_check and cancel_check():
                            raise SaveOperationCancelled()
                        src_path = loc.path if hasattr(loc, "path") else str(loc)
                        disp_name = loc.display_name if hasattr(loc, "display_name") else os.path.basename(src_path)

                        if not os.path.exists(src_path):
                            continue

                        item_meta = {
                            "id": idx,
                            "display_name": disp_name,
                            "relative_to_prefix": (
                                loc.relative_to_prefix if hasattr(loc, "relative_to_prefix") else ""
                            ),
                            "is_directory": os.path.isdir(src_path),
                            "archive_prefix": f"data/{idx}",
                        }
                        item_meta.update(classify_location(src_path, item_meta["relative_to_prefix"]))

                        if snapshot is not None:
                            current, reason = snapshot.verify_current(cancel_check)
                            if not current:
                                raise RuntimeError(reason)

                        file_mtimes = {}
                        for (full_path, mtime), rel in walk_files(src_path):
                            if cancel_check and cancel_check():
                                raise SaveOperationCancelled()
                            if snapshot is not None:
                                current, reason = snapshot.verify_file(full_path)
                                if not current:
                                    raise RuntimeError(reason)
                            zipf.write(full_path, f"data/{idx}/{rel}")
                            if snapshot is not None:
                                current, reason = snapshot.verify_file(full_path)
                                if not current:
                                    raise RuntimeError(reason)
                            file_mtimes[rel] = int(mtime)
                            written_any = True
                        if file_mtimes:
                            # True epoch mtimes so a restore keeps the original
                            # content clock (zip headers alone lose the timezone).
                            item_meta["files"] = file_mtimes
                        items_meta.append(item_meta)
                        if progress_callback is not None:
                            progress_callback((idx + 1) / max(1, len(locations)))

                    if not written_any:
                        raise ValueError("No save files found to archive")

                    effective_mtime = max_save_mtime if max_save_mtime > 0.0 else max_source_mtime
                    manifest = {
                        "format_version": 1,
                        # Content timestamp: newest mtime among archived files. Unlike a
                        # wall-clock upload stamp this stays comparable to local save
                        # mtimes across machines (see SyncStatus comparison).
                        "source_max_mtime": int(effective_mtime),
                        "game_name": game_name,
                        "items": items_meta,
                        "launcher_metadata": {
                            "playtime_seconds": max(0, int((launcher_metadata or {}).get("playtime_seconds", 0) or 0)),
                            "last_played": max(0, int((launcher_metadata or {}).get("last_played", 0) or 0)),
                        },
                    }
                    if int(effective_mtime) <= 0:
                        # Only archives without a usable content clock need a
                        # creation stamp; omitting it keeps identical saves
                        # byte-identical so the cloud can hash-skip re-uploads.
                        manifest["created_at"] = int(time.time())
                    # Fixed date for the manifest member, otherwise the wall
                    # clock would leak into the archive hash.
                    manifest_info = zipfile.ZipInfo(
                        _MANIFEST_NAME, date_time=(1980, 1, 1, 0, 0, 0))
                    manifest_info.compress_type = zipfile.ZIP_DEFLATED
                    zipf.writestr(manifest_info, json.dumps(manifest, indent=2))
                    if progress_callback is not None:
                        progress_callback(1.0)

            def record_error(error):
                if isinstance(error, SaveOperationCancelled):
                    self.last_error = "Save packaging was cancelled."
                else:
                    self.last_error = str(error) or error.__class__.__name__

            return _write_zip_atomically(
                export_zip_path,
                writer,
                error_sink=record_error,
            )
        except SaveOperationCancelled:
            self.last_error = "Save packaging was cancelled."
            logger.info("Save packaging cancelled before archive completion.")
            return False
        except Exception as e:
            self.last_error = str(e)
            logger.error(f"Multi-location save export failed: {e}")
            return False

    @staticmethod
    def read_launcher_metadata(import_zip_path: str) -> dict:
        """Read optional launcher metadata without extracting an archive."""
        try:
            with zipfile.ZipFile(import_zip_path, "r") as zipf:
                if _MANIFEST_NAME not in zipf.namelist():
                    return {}
                if zipf.getinfo(_MANIFEST_NAME).file_size > MAX_MANIFEST_BYTES:
                    return {}
                with zipf.open(_MANIFEST_NAME) as mf:
                    raw_bytes = mf.read(MAX_MANIFEST_BYTES + 1)
                if len(raw_bytes) > MAX_MANIFEST_BYTES:
                    return {}
                manifest = json.loads(raw_bytes.decode("utf-8"))
                raw = manifest.get("launcher_metadata") or {}
                return {
                    "playtime_seconds": max(0, int(raw.get("playtime_seconds", 0) or 0)),
                    "last_played": max(0, int(raw.get("last_played", 0) or 0)),
                }
        except (OSError, ValueError, TypeError, KeyError, zipfile.BadZipFile):
            return {}

    def plan_import_destinations(
        self,
        import_zip_path: str,
        destination_path: str,
        game_path: str = "",
    ) -> Optional[list[str]]:
        """Return final target file paths for an archive without writing to disk."""
        dest_abs = os.path.abspath(destination_path)
        game_abs = os.path.abspath(game_path) if game_path else ""
        home_dir = os.path.expanduser("~")
        try:
            with zipfile.ZipFile(import_zip_path, "r") as zipf:
                namelist = zipf.namelist()
                members = [m for m in zipf.infolist() if not m.is_dir()]
                if _MANIFEST_NAME in namelist:
                    planned = self._plan_manifest_import(zipf, dest_abs, game_abs, home_dir)
                    if planned is None:
                        return None
                    return [final_path for _m, final_path, _mt in planned]
                return [os.path.normpath(os.path.join(dest_abs, m.filename)) for m in members]
        except (OSError, zipfile.BadZipFile):
            return None

    def import_save(
        self,
        import_zip_path: str,
        destination_path: str,
        game_path: str = "",
        cancel_check=None,
    ) -> bool:
        """Import save archive into destination path (supports both manifest & raw ZIP).

        Every member is unpacked into a staging directory first; live save data
        is only touched after the whole archive has been safely extracted and
        its paths validated, so an interrupted import cannot corrupt saves.

        game_path lets manifest items recorded as living in the game folder or
        the user's home (native games) resolve to their real location instead
        of being dumped inside the prefix.
        """
        if not os.path.exists(import_zip_path):
            return False
        if cancel_check and cancel_check():
            return False

        dest_abs = os.path.abspath(destination_path)
        game_abs = os.path.abspath(game_path) if game_path else ""
        home_dir = os.path.expanduser("~")

        staging_root = None
        rollback_root = None
        rollback_failed = False
        try:
            with zipfile.ZipFile(import_zip_path, 'r') as zipf:
                namelist = zipf.namelist()
                members = [member for member in zipf.infolist() if not member.is_dir()]
                if len(members) > MAX_ARCHIVE_MEMBERS:
                    logger.warning("Refusing save archive with too many members: %s", import_zip_path)
                    return False
                expanded_bytes = 0
                for member in members:
                    mode = (int(member.external_attr) >> 16) & 0o170000
                    if mode == 0o120000:
                        logger.warning("Refusing symlink archive member: %s", member.filename)
                        return False
                    expanded_bytes += max(0, int(member.file_size or 0))
                    if expanded_bytes > MAX_ARCHIVE_EXPANDED_BYTES:
                        logger.warning("Refusing oversized expanded save archive: %s", import_zip_path)
                        return False

                # Planned transfers: list of (ZipInfo, final destination path, mtime).
                planned = None
                if _MANIFEST_NAME in namelist:
                    planned = self._plan_manifest_import(zipf, dest_abs, game_abs, home_dir)
                    # A present manifest is a restore-scope contract.  Do not
                    # silently reinterpret a malformed or escaping manifest
                    # as a raw archive.
                    if planned is None:
                        return False
                else:
                    # Standard / Legacy safe extraction of the whole archive.
                    for member in members:
                        target_path = os.path.join(dest_abs, member.filename)
                        if not _is_within(dest_abs, target_path):
                            logger.warning(f"Refusing to extract unsafe file: {member.filename}")
                            return False
                    planned = [
                        (member, os.path.normpath(os.path.join(dest_abs, member.filename)), None)
                        for member in members
                    ]

                destinations = [
                    os.path.normcase(os.path.abspath(final_path))
                    for _member, final_path, _mtime in planned
                ]
                if len(destinations) != len(set(destinations)):
                    logger.warning("Refusing save archive with duplicate destination paths")
                    return False

                staging_root = _make_staging_dir(dest_abs)
                staged = []
                actual_expanded = 0
                for idx, (member, final_path, mtime) in enumerate(planned):
                    if cancel_check and cancel_check():
                        raise SaveOperationCancelled()
                    staged_path = os.path.join(staging_root, f"p{idx}")
                    os.makedirs(os.path.dirname(staged_path), exist_ok=True)
                    with zipf.open(member) as src_file, open(staged_path, "wb") as out_f:
                        while True:
                            chunk = src_file.read(65536)
                            if not chunk:
                                break
                            actual_expanded += len(chunk)
                            if actual_expanded > MAX_ARCHIVE_EXPANDED_BYTES:
                                logger.warning("Refusing oversized expanded save archive stream: %s", import_zip_path)
                                return False
                            out_f.write(chunk)
                    if mtime and mtime > 0:
                        try:
                            os.utime(staged_path, (mtime, mtime))
                        except OSError:
                            pass
                    staged.append((staged_path, final_path))

            # Archive fully materialized in staging. Preserve every existing
            # destination before applying the new version so a later disk/full
            # permission failure cannot leave a mixed old/new save tree.
            rollback_root = _make_staging_dir(dest_abs)
            moved_any = False
            replaced = []
            originals = []
            try:
                for idx, (staged_path, final_path) in enumerate(staged):
                    if cancel_check and cancel_check():
                        raise SaveOperationCancelled()
                    final_path = os.path.normpath(final_path)
                    os.makedirs(os.path.dirname(final_path), exist_ok=True)
                    if os.path.lexists(final_path):
                        original_path = os.path.join(rollback_root, f"old-{idx}")
                        shutil.move(final_path, original_path)
                        originals.append((original_path, final_path))
                    shutil.move(staged_path, final_path)
                    replaced.append(final_path)
                    moved_any = True
            except Exception:
                # Remove only files written by this restore, then put every
                # displaced source file back where it was. This deliberately
                # leaves unrelated files created by the game alone.
                for final_path in reversed(replaced):
                    try:
                        if os.path.lexists(final_path):
                            os.unlink(final_path)
                    except OSError as rollback_error:
                        rollback_failed = True
                        logger.critical(
                            "Save restore rollback could not remove %s: %s",
                            final_path,
                            rollback_error,
                        )
                for original_path, final_path in reversed(originals):
                    try:
                        os.makedirs(os.path.dirname(final_path), exist_ok=True)
                        if os.path.lexists(original_path):
                            shutil.move(original_path, final_path)
                    except OSError as rollback_error:
                        rollback_failed = True
                        logger.critical("Save restore rollback failed for %s: %s", final_path, rollback_error)
                if rollback_failed:
                    logger.critical(
                        "Preserving save restore rollback files for manual recovery at %s",
                        rollback_root,
                    )
                raise

            if not moved_any:
                logger.warning(f"Save archive contained no restorable files: {import_zip_path}")
                return False
            return True
        except Exception as e:
            logger.error(f"Save import failed: {e}")
            return False
        finally:
            if staging_root and os.path.isdir(staging_root):
                shutil.rmtree(staging_root, ignore_errors=True)
            if rollback_root and os.path.isdir(rollback_root) and not rollback_failed:
                shutil.rmtree(rollback_root, ignore_errors=True)

    def validate_archive(
        self,
        import_zip_path: str,
        destination_path: str,
        game_path: str = "",
    ) -> bool:
        """Validate an archive and its restore scope without touching saves.

        Restore callers use this before creating a safety backup.  It repeats
        the exact member/path checks used by :meth:`import_save`, preventing a
        malformed archive from consuming the backup step or reaching the live
        save tree.
        """
        if not import_zip_path or not os.path.isfile(import_zip_path):
            return False
        dest_abs = os.path.abspath(destination_path)
        game_abs = os.path.abspath(game_path) if game_path else ""
        home_dir = os.path.expanduser("~")
        try:
            with zipfile.ZipFile(import_zip_path, "r") as zipf:
                members = [member for member in zipf.infolist() if not member.is_dir()]
                if not members or len(members) > MAX_ARCHIVE_MEMBERS:
                    return False
                expanded_bytes = 0
                for member in members:
                    mode = (int(member.external_attr) >> 16) & 0o170000
                    if mode == 0o120000:
                        return False
                    expanded_bytes += max(0, int(member.file_size or 0))
                    if expanded_bytes > MAX_ARCHIVE_EXPANDED_BYTES:
                        return False
                if _MANIFEST_NAME in zipf.namelist():
                    planned = self._plan_manifest_import(zipf, dest_abs, game_abs, home_dir)
                    if planned is None:
                        return False
                else:
                    planned = []
                    for member in members:
                        target = os.path.normpath(os.path.join(dest_abs, member.filename))
                        if not _is_within(dest_abs, target):
                            return False
                        planned.append((member, target, None))
                if not planned:
                    return False
                destinations = [
                    os.path.normcase(os.path.abspath(final_path))
                    for _member, final_path, _mtime in planned
                ]
                return len(destinations) == len(set(destinations))
        except (OSError, ValueError, zipfile.BadZipFile):
            return False

    def verify_import(
        self,
        import_zip_path: str,
        destination_path: str,
        game_path: str = "",
        cancel_check=None,
    ) -> bool:
        """Content-check a completed import: every archive member must exist on
        disk with identical bytes at the location import_save would place it.

        This is what makes a 'restore succeeded' claim trustworthy — a merge
        that a concurrently running game immediately rewrote, or that silently
        placed nothing, fails here instead of lying to the user.
        """
        home_dir = os.path.expanduser("~")
        game_abs = os.path.abspath(game_path) if game_path else ""
        try:
            with zipfile.ZipFile(import_zip_path, 'r') as zipf:
                planned = self._plan_manifest_import(
                    zipf, os.path.abspath(destination_path), game_abs, home_dir)
                if planned is None:
                    return False
                checked = 0
                for member, final_path, _mtime in planned:
                    if cancel_check and cancel_check():
                        return False
                    final_path = os.path.normpath(final_path)
                    if not os.path.isfile(final_path):
                        logger.warning(f"Restore verification: missing {final_path}")
                        return False
                    final_digest = hashlib.sha256()
                    with open(final_path, 'rb') as f_final:
                        for chunk in iter(lambda: f_final.read(1024 * 1024), b""):
                            final_digest.update(chunk)
                    archive_digest = hashlib.sha256()
                    with zipf.open(member, "r") as archive_file:
                        for chunk in iter(lambda: archive_file.read(1024 * 1024), b""):
                            archive_digest.update(chunk)
                    if archive_digest.digest() != final_digest.digest():
                        logger.warning(f"Restore verification: content mismatch at {final_path}")
                        return False
                    checked += 1
                return checked > 0
        except Exception as e:
            logger.warning(f"Restore verification failed: {e}")
            return False

    @staticmethod
    def _archive_members_have_same_content(zipf, first, second) -> bool:
        """Compare duplicate archive members without trusting CRC metadata."""
        if int(first.file_size or 0) != int(second.file_size or 0):
            return False
        first_digest = hashlib.sha256()
        second_digest = hashlib.sha256()
        with zipf.open(first, "r") as first_file:
            for chunk in iter(lambda: first_file.read(1024 * 1024), b""):
                first_digest.update(chunk)
        with zipf.open(second, "r") as second_file:
            for chunk in iter(lambda: second_file.read(1024 * 1024), b""):
                second_digest.update(chunk)
        return first_digest.digest() == second_digest.digest()

    def _plan_manifest_import(self, zipf, dest_abs: str, game_abs: str = "",
                              home_dir: str = "") -> Optional[list]:
        """Resolve manifest items into (ZipInfo, final destination path, mtime) triples.

        Returns None when the manifest is unusable so callers can fall back to
        plain whole-archive extraction.
        """
        try:
            manifest_info = zipf.getinfo(_MANIFEST_NAME)
            if int(manifest_info.file_size or 0) > MAX_MANIFEST_BYTES:
                logger.warning("Refusing oversized save archive manifest")
                return None
            manifest_data = json.loads(zipf.read(_MANIFEST_NAME).decode("utf-8"))
            items = manifest_data.get("items", [])
            transfers = []
            destination_map: dict[str, Any] = {}
            for item in items:
                arc_prefix = item.get("archive_prefix", "")
                if not arc_prefix:
                    continue
                rel_prefix = item.get("relative_to_prefix", "") or ""
                base = item.get("base")
                file_mtimes = item.get("files") or {}

                if base == "home" and home_dir:
                    if not item.get("relative_to_home"):
                        continue
                    target_dir = os.path.normpath(os.path.join(home_dir, item["relative_to_home"]))
                    root = home_dir
                elif base == "game" and game_abs:
                    target_dir = os.path.normpath(os.path.join(game_abs, rel_prefix)) if rel_prefix else game_abs
                    root = game_abs
                else:
                    # "prefix" items and legacy archives: relative to the import destination.
                    target_dir = os.path.normpath(os.path.join(dest_abs, rel_prefix)) if rel_prefix else dest_abs
                    root = dest_abs

                # is_directory defaults to True for legacy/missing manifest entries —
                # treating an unknown item as a directory means target_dir is not
                # re-parented via dirname, which is the safe choice for directory-type
                # save locations that represent a folder, not a file path.
                if not item.get("is_directory", True):
                    target_dir = os.path.dirname(target_dir)


                # Escape attempts fall back to the base root instead of executing.
                if not _is_within(root, target_dir):
                    logger.warning(
                        "Refusing manifest item outside %s root (%s)",
                        base or "destination",
                        rel_prefix,
                    )
                    return None

                matched = 0
                for member in zipf.infolist():
                    if member.filename.startswith(arc_prefix + "/") and not member.is_dir():
                        sub_rel = os.path.relpath(member.filename, arc_prefix)
                        final_out = os.path.normpath(os.path.join(target_dir, sub_rel))
                        if not _is_within(root, final_out):
                            logger.warning("Refusing unsafe archive member: %s", member.filename)
                            return None
                        try:
                            mtime = float(file_mtimes.get(sub_rel)) if file_mtimes.get(sub_rel) else None
                        except (TypeError, ValueError):
                            mtime = None
                        matched += 1
                        destination_key = os.path.normcase(os.path.abspath(final_out))
                        previous = destination_map.get(destination_key)
                        if previous is not None:
                            # Ludusavi and the heuristic detector can report a
                            # directory plus one of its files (for example a
                            # Steam userdata tree and achievements.ini).  The
                            # exporter legitimately stores both views, so an
                            # identical duplicate is harmless and should not
                            # make an otherwise valid cloud archive unusable.
                            if not self._archive_members_have_same_content(zipf, previous[0], member):
                                logger.warning(
                                    "Refusing manifest archive with conflicting duplicate destination: %s",
                                    final_out,
                                )
                                return None
                            continue
                        transfer = (member, final_out, mtime)
                        destination_map[destination_key] = transfer
                        transfers.append(transfer)
                if matched == 0:
                    logger.warning(f"No archive members found for manifest item '{arc_prefix}'")
            return transfers
        except Exception as merr:
            logger.warning(f"Manifest parse encountered error, falling back to raw extraction: {merr}")
            return None
