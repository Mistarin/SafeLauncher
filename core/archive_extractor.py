import os
import shutil
import subprocess
import tempfile
import threading
import time
from typing import List, Optional, Dict
from core.host_process import host_process_env

from core.logger import get_logger
from typing import Any

logger = get_logger("archive_extractor")

DEFAULT_SANDBOX_DIR = os.path.expanduser("~/Games/Sandbox")
CONFIG_FILE = ".sandbox-config"


def executable_sort_key(relative_path: str) -> tuple:
    """Rank likely game binaries ahead of installers and helper programs."""
    lower = relative_path.lower().replace("\\", "/")
    name = os.path.basename(lower)
    excluded_terms = (
        "redist/", "redistributable", "directx", "dxwebsetup",
        "vcredist", "physx", "crashhandler", "crashsender",
        "uninstall", "setup.exe",
    )
    penalty = 1 if any(term in lower or term in name for term in excluded_terms) else 0
    extension_penalty = 0 if name.endswith(".exe") else 1
    return (penalty, extension_penalty, len(relative_path.split(os.sep)), len(relative_path), lower)

def ensure_sandbox_dir(path: str = DEFAULT_SANDBOX_DIR) -> str:
    """Ensure base sandbox directory exists and setup ignore files for media crawlers."""
    os.makedirs(path, exist_ok=True)
    for ignore_file in [".nomedia", ".trackerignore"]:
        ignore_path = os.path.join(path, ignore_file)
        if not os.path.exists(ignore_path):
            try:
                with open(ignore_path, "w"):
                    pass
            except Exception:
                logger.debug("Ignoring non-fatal error in best-effort step", exc_info=True)
    return path

def save_sandbox_config(game_dir: str, executable: str):
    """Write .sandbox-config file for 100% interoperability with bash sandbox scripts."""
    config_path = os.path.join(game_dir, CONFIG_FILE)
    try:
        with open(config_path, "w") as f:
            f.write(f'EXECUTABLE="{executable}"\n')
    except Exception as e:
        logger.warning("Error saving %s: %s", CONFIG_FILE, e)

def load_sandbox_config(game_dir: str) -> Optional[str]:
    """Read EXECUTABLE from .sandbox-config if present."""
    config_path = os.path.join(game_dir, CONFIG_FILE)
    if os.path.isfile(config_path):
        try:
            with open(config_path, "r") as f:
                for line in f:
                    if line.startswith("EXECUTABLE="):
                        val = line.split("=", 1)[1].strip().strip('"').strip("'")
                        return val
        except Exception as e:
            logger.warning("Error reading %s: %s", CONFIG_FILE, e)
    return None

def extract_archive_sandboxed(archive_path: str, dest_dir: str, cancel_callback=None, progress_callback=None) -> bool:
    """Extract game archive securely in a Firejail sandbox.

    ZIP, 7z, and RAR archives are handled by their command-line extractors;
    tar archives are handled by ``tar``.
    
    Uses shell=False (argument lists) to eliminate all shell injection surface.
    Firejail whitelist strictly scopes the extractor process to only the archive
    and destination directory.
    """
    # [H2 FIX] Validate archive path is a real, regular file before proceeding.
    if not os.path.isfile(archive_path):
        return False

    os.makedirs(dest_dir, exist_ok=True)

    archive_abs = os.path.abspath(archive_path)
    dest_abs = os.path.abspath(dest_dir)

    lower_arc = archive_abs.lower()

    # Extract into a staging directory beside the destination. The live game
    # folder is only merged once the whole archive extracted cleanly, so a
    # cancelled or failed install never leaves a half-extracted mix behind.
    # The whitelist scopes the extractor to the staging dir instead of the
    # destination itself; both live under the same parent.
    dest_parent = os.path.dirname(dest_abs) or "."
    os.makedirs(dest_parent, exist_ok=True)

    archive_type = None
    if lower_arc.endswith(".zip"):
        archive_type = "zip"
    elif lower_arc.endswith(".7z"):
        archive_type = "7z"
    elif lower_arc.endswith(".rar"):
        archive_type = "rar"
    elif lower_arc.endswith((".tar.gz", ".tgz")):
        archive_type = "tar.gz"
    elif lower_arc.endswith(".tar"):
        archive_type = "tar"

    if archive_type is None:
        return False

    staging_dir = tempfile.mkdtemp(prefix=".safelauncher-extract-", dir=dest_parent)
    dest_real = os.path.realpath(dest_abs)

    def _safe_dest_path(rel_path: str) -> str:
        """Resolve rel_path under dest_abs and reject symlink or traversal escapes."""
        parts = [p for p in rel_path.split(os.sep) if p and p != "."]
        if any(p == ".." for p in parts):
            raise ValueError(f"Archive entry escapes destination: {rel_path}")
        cursor = dest_abs
        for part in parts[:-1]:
            cursor = os.path.join(cursor, part)
            if os.path.islink(cursor):
                raise ValueError(f"Refusing to traverse symlink in destination: {cursor}")
        final_path = os.path.join(dest_abs, *parts) if parts else dest_abs
        parent_real = os.path.realpath(os.path.dirname(final_path))
        if os.path.commonpath([dest_real, parent_real]) != dest_real:
            raise ValueError(f"Destination parent escapes root: {final_path}")
        return final_path

    def _transfer_staged() -> None:
        """Move staged regular files and directories into destination without following symlinks."""
        for root, dirs, files in os.walk(staging_dir, followlinks=False):
            safe_dirs = []
            for d in dirs:
                full_d = os.path.join(root, d)
                if os.path.islink(full_d):
                    logger.warning("Skipping symlink directory from archive: %s", full_d)
                    continue
                safe_dirs.append(d)
                rel_d = os.path.relpath(full_d, start=staging_dir)
                final_d = _safe_dest_path(rel_d)
                if os.path.islink(final_d):
                    os.unlink(final_d)
                os.makedirs(final_d, exist_ok=True)
            dirs[:] = safe_dirs

            for file in files:
                staged_file = os.path.join(root, file)
                if os.path.islink(staged_file) or not os.path.isfile(staged_file):
                    logger.warning("Skipping non-regular/symlink entry from archive: %s", staged_file)
                    continue
                rel = os.path.relpath(staged_file, start=staging_dir)
                final_path = _safe_dest_path(rel)
                os.makedirs(os.path.dirname(final_path), exist_ok=True)
                if os.path.islink(final_path):
                    os.unlink(final_path)
                elif os.path.isdir(final_path):
                    shutil.rmtree(final_path)
                shutil.move(staged_file, final_path)

    def _discard_staged() -> None:
        shutil.rmtree(staging_dir, ignore_errors=True)

    extractor_bin = "unzip" if archive_type == "zip" else ("7z" if archive_type in ("7z", "rar") else "tar")
    if not shutil.which("firejail") or not shutil.which(extractor_bin):
        logger.error("Required extraction tool missing (firejail or %s).", extractor_bin)
        _discard_staged()
        return False

    firejail_base = [
        "firejail", "--noprofile", "--net=none",
        f"--whitelist={archive_abs}",
        f"--whitelist={staging_dir}",
    ]

    if archive_type == "zip":
        cmd = firejail_base + ["unzip", "-q", "-o", archive_abs, "-d", staging_dir]
    elif archive_type in ("7z", "rar"):
        cmd = firejail_base + ["7z", "x", "-y", archive_abs, f"-o{staging_dir}"]
    elif archive_type == "tar.gz":
        cmd = firejail_base + ["tar", "-xzf", archive_abs, "-C", staging_dir]
    else:
        cmd = firejail_base + ["tar", "-xf", archive_abs, "-C", staging_dir]

    try:
        # Drain stderr continuously. Progress-heavy extractors (e.g. 7z prints
        # a line per file) otherwise fill the pipe buffer (~64 KB) and block
        # forever while this loop waits on poll().
        stderr_lines: List[str] = []
        process = None
        drainer = None

        def _drain_stderr(pipe) -> None:
            try:
                for line in iter(pipe.readline, ""):
                    stderr_lines.append(line)
            except Exception:
                logger.debug("Ignoring non-fatal error in best-effort step", exc_info=True)

        process = subprocess.Popen(
            cmd,
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            env=host_process_env(),
        )
        # This helper is owned by this extraction call. It must be joined
        # before the worker returns so no reader outlives the subprocess.
        drainer = threading.Thread(target=_drain_stderr, args=(process.stderr,), name="SafeLauncher-ArchiveStderr")
        drainer.start()
        try:
            while process.poll() is None:
                if cancel_callback and cancel_callback():
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
                    _discard_staged()
                    return False
                if progress_callback:
                    progress_callback(-1)
                time.sleep(0.25)
        finally:
            # The extractor is owned by this call. Even an exception from a
            # progress callback must not leave a child or pipe reader behind.
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
            if process is not None and process.stderr:
                try:
                    process.stderr.close()
                except (OSError, ValueError):
                    pass
            if drainer is not None:
                # stderr is closed and the child is gone, so readline() must
                # reach EOF. Joining without a timeout makes the ownership
                # guarantee explicit and avoids leaking a non-daemon thread.
                drainer.join()
        if process.returncode == 0:
            _transfer_staged()
            return True
        logger.error("Sandboxed extraction failed (exit %s): %s", process.returncode, "".join(stderr_lines))
        return False
    except Exception as e:
        logger.error("Error during sandboxed extraction: %s", e)
        return False
    finally:
        _discard_staged()

def find_executables(game_dir: str) -> List[str]:
    """Scan directory recursively for executable files (.exe, .bat, .sh)."""
    exes: list[Any] = []
    if not os.path.isdir(game_dir):
        return exes

    for root, dirs, files in os.walk(game_dir):
        # Wine prefixes hold helper .exe files that must not outrank real game binaries.
        dirs[:] = [d for d in dirs if d != "prefix"]
        for f in files:
            ext = os.path.splitext(f)[1].lower()
            if ext in [".exe", ".bat", ".sh"]:
                full_path = os.path.join(root, f)
                rel_path = os.path.relpath(full_path, start=game_dir)
                exes.append(rel_path)

    exes.sort(key=executable_sort_key)
    return exes

def scan_sandbox_games(sandbox_dir: str = DEFAULT_SANDBOX_DIR) -> List[Dict]:
    """Scan ~/Games/Sandbox for installed game folders and auto-detect executables & config."""
    found_games: list[Any] = []
    if not os.path.exists(sandbox_dir):
        return found_games

    try:
        entries = os.listdir(sandbox_dir)
        for name in entries:
            if name.startswith("."):
                # Hidden folders hold temp/staging leftovers, not games.
                continue
            full_path = os.path.join(sandbox_dir, name)
            if os.path.isdir(full_path):
                cfg_exe = load_sandbox_config(full_path)
                exes = find_executables(full_path)

                exe = cfg_exe if cfg_exe else (exes[0] if exes else "")

                # Determine mode based on executable extension
                if exe.lower().endswith(".sh"):
                    mode = "linux"
                else:
                    mode = "umu"

                if exe:
                    found_games.append({
                        'name': name,
                        'path': full_path,
                        'executable': exe,
                        'mode': mode
                    })
    except Exception as e:
        logger.warning("Error scanning sandbox games: %s", e)

    return found_games
