"""
Automatic Cloud / Local Save Synchronization Engine for SafeLauncher.

Two interchangeable backends sit behind this single API:

* "convex"  — private cloud storage on personal Convex instance (core.cloud_backend),
              active when QSettings cloud_mode == "convex" and a site URL is configured.
* "local"   — the legacy watched-folder engine (Syncthing/Nextcloud/whatever).

Every public method degrades gracefully: a cloud failure logs and falls back
to the local folder behaviour rather than losing data.
"""

import os
import time
import json
import hashlib
import hmac
import secrets
import zipfile
import tempfile
from typing import List, Tuple, Optional
from PyQt6.QtCore import QSettings

from core.ludusavi_detector import LudusaviDetector, SaveLocation
from core.save_models import (
    GameSaveSnapshot,
    SaveOperationCancelled,
    SaveOperationResult,
    SaveSnapshotPhase,
)
from core.save_validation import (
    describe_validation_failures,
    snapshot_from_validation,
    validate_save_locations,
)
from core.cloud_models import SaveStats, SyncStatus
from core.zip_backup import ZipBackupManager, _MANIFEST_NAME
from core.save_history import cloud_version_timestamp, history_device_metadata, newest_cloud_version
from core.cloud_storage import get_cloud_root
from core.logger import get_logger

logger = get_logger("CloudSaveSync")


def _stats_for_locations(locations: List[SaveLocation]) -> SaveStats:
    """Build stats from paths instead of trusting stale detector metadata."""
    total_files = 0
    total_bytes = 0
    max_mtime = 0.0

    for loc in locations:
        path = loc.path
        if not os.path.exists(path):
            continue
        paths = [path]
        if os.path.isdir(path):
            try:
                paths = [
                    os.path.join(root, name)
                    for root, _dirs, files in os.walk(path)
                    for name in files
                ]
            except OSError:
                paths = []
        for file_path in paths:
            try:
                stat = os.stat(file_path)
            except OSError:
                continue
            if not os.path.isfile(file_path):
                continue
            total_files += 1
            total_bytes += stat.st_size
            max_mtime = max(max_mtime, stat.st_mtime)

    non_reg_locs = [loc for loc in locations if not loc.path.lower().endswith((".reg", ".reg.old"))]
    target_locs = non_reg_locs if non_reg_locs else locations
    target_mtimes: list[Any] = []
    for loc in target_locs:
        if os.path.exists(loc.path):
            try:
                paths = [loc.path]
                if os.path.isdir(loc.path):
                    paths = [
                        os.path.join(root, name)
                        for root, _dirs, files in os.walk(loc.path)
                        for name in files
                    ]
                target_mtimes.extend(os.path.getmtime(p) for p in paths if os.path.isfile(p))
            except OSError:
                pass
    if target_mtimes:
        max_mtime = max(target_mtimes)

    try:
        from core.cloud_backend import get_device_identity
        device_name = str(get_device_identity()[1] or "").strip()
    except Exception:
        device_name = ""

    return SaveStats(
        exists=bool(locations) and total_files > 0,
        last_modified=max_mtime,
        size_bytes=total_bytes,
        file_count=total_files,
        display_path=locations[0].path if locations else "",
        device_name=device_name,
    )


# --------------------------------------------------------------------------- #
# Backend dispatch                                                            #
# --------------------------------------------------------------------------- #

import threading
from typing import Any

def cloud_mode() -> str:
    settings = QSettings("SafeLauncher", "SafeLauncher")
    mode = settings.value("cloud_mode", None)
    if mode is not None and str(mode).strip():
        return str(mode).strip()
    from core.cloud_backend import get_site_url
    url = get_site_url()
    # Only auto-activate when the stored URL looks complete: must start with
    # "https://" and have at least one dot after the scheme (i.e. a real host).
    # This prevents a leftover placeholder like "https://" or "https://example"
    # from silently enabling cloud sync and causing 6-second timeout storms.
    if url and url.startswith("https://") and "." in url[8:]:
        return "convex"
    return "local"


def set_cloud_mode(mode: str) -> None:
    if mode not in ("local", "convex"):
        raise ValueError(f"Unknown cloud mode: {mode}")
    QSettings("SafeLauncher", "SafeLauncher").setValue("cloud_mode", mode)


def backend_active() -> bool:
    """True when the Convex backend should serve sync operations."""
    if cloud_mode() != "convex":
        return False
    from core.cloud_backend import get_site_url
    return bool(get_site_url())


def _cloud_auth_configured() -> bool:
    """Return whether the fail-closed Convex API has a client secret."""
    from core.secret_store import get_secret
    return bool(get_secret(
        "cloud_secret_key",
        os.environ.get("SAFELAUNCHER_SECRET_KEY", ""),
        legacy_name="cloud_secret_key",
    ))


_backend_singleton = None
_backend_context = ""
_LISTING_LOCK = threading.Lock()


_CONTEXT_SALT_CACHE: list[bytes] = []


def _cloud_context_salt() -> bytes:
    """Per-install random salt so the fingerprint cannot be checked offline."""
    if _CONTEXT_SALT_CACHE:
        return _CONTEXT_SALT_CACHE[0]
    from core.secret_store import get_secret, set_secret
    salt = get_secret("cloud_context_salt")
    if not salt:
        salt = secrets.token_hex(32)
        set_secret("cloud_context_salt", salt)
    _CONTEXT_SALT_CACHE.append(salt.encode("utf-8"))
    return _CONTEXT_SALT_CACHE[0]


def cloud_context_fingerprint() -> str:
    """Stable opaque identity for the configuration backing cloud results.

    Results and caches must never cross an endpoint, mode, or credential
    change. The secret itself is never persisted in a cache or exposed to UI;
    only a salted HMAC of it participates in this context identity.
    """
    mode = cloud_mode()
    from core.cloud_backend import get_site_url
    endpoint = get_site_url().strip().rstrip("/")
    from core.secret_store import get_secret
    secret = get_secret("cloud_secret_key", legacy_name="cloud_secret_key")
    material = "\0".join((mode, endpoint, secret)).encode("utf-8")
    return hmac.new(_cloud_context_salt(), material, hashlib.sha256).hexdigest()


def _backend():
    global _backend_singleton, _backend_context
    context = cloud_context_fingerprint()
    with _LISTING_LOCK:
        if _backend_singleton is None or _backend_context != context:
            from core.cloud_client import CloudClient
            if _backend_singleton is not None:
                _backend_singleton.close()
            _backend_singleton = CloudClient()
            _backend_context = context
        return _backend_singleton


def _get_cloud_listing(force_refresh: bool = False, max_age_seconds: float | None = None) -> dict:
    """Compatibility wrapper around the canonical cloud-save repository."""
    # ``max_age_seconds`` remains accepted for old callers, but no feature may
    # define a second TTL here.  The named cloud-listing policy is authoritative.
    from core.cloud_repository import CloudSaveRepository

    return CloudSaveRepository.shared().listing(force_refresh=force_refresh)


def _invalidate_cloud_listing():
    from core.cloud_repository import CloudSaveRepository

    CloudSaveRepository.shared().invalidate()
    if _backend_singleton is not None:
        _backend_singleton.invalidate_key_cache()


def reset_cloud_backend() -> None:
    """Reset the cloud backend singleton and cache (e.g. after credential updates)."""
    global _backend_singleton, _backend_context
    from core.cloud_repository import CloudSaveRepository

    CloudSaveRepository.shared().invalidate()
    with _LISTING_LOCK:
        if _backend_singleton is not None:
            _backend_singleton.close()
    _backend_singleton = None
    _backend_context = ""


def _clean_game_slug(name: str) -> str:
    """Normalize game title to alphanumeric slug, stripping release tags and symbols."""
    import re
    # Strip trailing release group tags and version strings.
    # Pattern covers: -GroupName, _GroupName, (GroupName), [GroupName] style tags
    # and common suffixes like vX.Y, Build.XXXXXXX, Early Access, etc.
    s = re.sub(
        r"[-_ ]+(?:"
        r"AnkerGames|SteamRIP|FitGirl|DODI|"
        r"Razor1911|CODEX|RUNE|FLT|TENOKE|"
        r"SKIDROW|EMPRESS|PLAZA|CPY|HOODLUM|"
        r"TiNYiSO|P2P|SiMPLEX|RELOADED|PROPER|"
        r"GOG|Repack|Portable|"
        r"Early[. ]Access|Build[.\d]+|"
        r"v\d+[\d.]*"
        r")$",
        "",
        name.strip(),
        flags=re.IGNORECASE,
    )
    return "".join(c for c in s.lower() if c.isalnum())


def resolve_name_key(game_name: str) -> str:
    """Return the canonical or existing legacy key from the shared resolver."""
    from core.cloud_repository import CloudSaveRepository
    from core.cloud_backend import normalize_name_key

    try:
        return CloudSaveRepository.shared().resolve(game_name).name_key
    except Exception as exc:
        key = normalize_name_key(game_name)
        logger.debug("Cloud key resolution unavailable; using normalized key: %s", exc)
        return key


def resolve_cloud_game_ref(game_name: str, *, force_refresh: bool = False):
    """Return the shared resolved identity used by every cloud operation."""
    from core.cloud_repository import CloudSaveRepository

    return CloudSaveRepository.shared().resolve(game_name, force_refresh=force_refresh)


def match_cloud_game_to_library(name_key: str, display_name: str, all_games: list):
    """Find a library game record matching a cloud game's nameKey or displayName."""
    from core.cloud_backend import normalize_name_key, legacy_name_key
    target_slug = _clean_game_slug(display_name or name_key)
    target_key_slug = _clean_game_slug(name_key)

    for g in all_games:
        # 1. Exact name or key
        if g.name == name_key or g.name == display_name:
            return g
        # 2. Normalized key or legacy key
        norm_g = normalize_name_key(g.name)
        leg_g = legacy_name_key(g.name)
        if norm_g == name_key or leg_g == name_key:
            return g
        # 3. Case-insensitive
        if g.name.lower() == name_key.lower() or g.name.lower() == display_name.lower():
            return g

    # 4. Slug-based match
    if target_slug or target_key_slug:
        for g in all_games:
            g_slug = _clean_game_slug(g.name)
            if not g_slug:
                continue
            if g_slug == target_slug or g_slug == target_key_slug:
                return g
            # Substring match only when both slugs are long AND the shorter
            # one covers at least 85% of the longer one.
            for ts in (target_slug, target_key_slug):
                if not ts or len(ts) < 8:
                    continue
                shorter = min(len(ts), len(g_slug))
                longer = max(len(ts), len(g_slug))
                if shorter / longer >= 0.85 and (ts in g_slug or g_slug in ts):
                    return g
    return None



def _candidate_save_keys(game_name: str) -> list[str]:
    """Generate all possible key aliases for a game name to guarantee robust lookups.

    Intentionally does NOT call ``resolve_name_key`` here because that function
    may trigger a live cloud listing fetch (network I/O).  QSettings version-
    persistence functions are called from many contexts, including the Qt main
    thread; a hidden network call would block the UI for up to 6 seconds on a
    cache miss.  The cloud nameKey alias is handled at the call sites that
    already hold the resolved key (e.g. ``set_active_save_version`` is always
    called right after an upload/restore that has already resolved the key).
    """
    candidates = []
    if game_name:
        candidates.append(game_name)
        if game_name.lower() not in candidates:
            candidates.append(game_name.lower())
        slug = _clean_game_slug(game_name)
        if slug and slug not in candidates:
            candidates.append(slug)
        hyphenated = "".join(c if c.isalnum() else "-" for c in game_name.lower()).strip("-")
        while "--" in hyphenated:
            hyphenated = hyphenated.replace("--", "-")
        if hyphenated and hyphenated not in candidates:
            candidates.append(hyphenated)
    return candidates


def get_active_save_version(game_name: str) -> Optional[int]:
    """Retrieve locally activated cloud save generation for this game, if set.

    Checks candidates in priority order — the resolved cloud nameKey is tried
    first because it is always written by ``set_active_save_version``.  Other
    aliases exist for backwards compatibility with saves written before the
    canonical key scheme was introduced.
    """
    settings = QSettings("SafeLauncher", "SafeLauncher")
    for k_name in _candidate_save_keys(game_name):
        val = settings.value(f"active_save_ver_{k_name}", None)
        if val is not None:
            try:
                return int(val)
            except (ValueError, TypeError):
                pass
    return None


def get_active_cloud_top_version(game_name: str) -> Optional[int]:
    """Retrieve the highest cloud version known when the active save version was set."""
    settings = QSettings("SafeLauncher", "SafeLauncher")
    for k_name in _candidate_save_keys(game_name):
        val = settings.value(f"active_save_top_{k_name}", None)
        if val is not None:
            try:
                return int(val)
            except (ValueError, TypeError):
                pass
    return None


def get_active_save_mtime(game_name: str) -> Optional[float]:
    """Return the local save timestamp recorded for the active cloud version."""
    settings = QSettings("SafeLauncher", "SafeLauncher")
    for k_name in _candidate_save_keys(game_name):
        value = settings.value(f"active_save_mtime_{k_name}", None)
        if value is not None:
            try:
                return float(value)
            except (TypeError, ValueError):
                pass
    return None


def set_active_save_version(game_name: str, version: Optional[int],
                            cloud_top_version: Optional[int] = None,
                            name_key: str = "",
                            local_mtime: Optional[float] = None) -> None:
    """Store or clear locally activated cloud save generation for this game.

    ``name_key`` is the resolved cloud nameKey (e.g. "the-witcher-3").  Pass
    it when the caller already holds the key to avoid a duplicate network
    lookup.  The key will be included in the written aliases so lookups via
    the cloud key always succeed.

    Writes under every candidate alias so lookups always succeed regardless
    of which key variant was used historically.  On clear (``version=None``),
    all candidate aliases are removed so no stale shadow entries remain that
    could be read as a phantom active version on subsequent checks.
    """
    settings = QSettings("SafeLauncher", "SafeLauncher")
    candidates = _candidate_save_keys(game_name)
    if name_key and name_key not in candidates:
        candidates.append(name_key)
    for k_name in candidates:
        k = f"active_save_ver_{k_name}"
        k_top = f"active_save_top_{k_name}"
        k_mtime = f"active_save_mtime_{k_name}"
        if version is None:
            settings.remove(k)
            settings.remove(k_top)
            settings.remove(k_mtime)
        else:
            settings.setValue(k, int(version))
            if cloud_top_version is not None:
                settings.setValue(k_top, int(cloud_top_version))
            if local_mtime is not None:
                settings.setValue(k_mtime, float(local_mtime))

    if version is None:
        # Sweep for any lingering keys that might have been written under
        # candidate aliases that are not generated by the *current* game name
        # (e.g. after the game was renamed in the library).  This prevents
        # phantom "active version" reads from a previous naming scheme.
        # We only remove keys whose suffix exactly matches a candidate so we
        # do not accidentally clear unrelated games.
        candidates_set = set(candidates)
        all_keys = settings.allKeys()
        for qk in all_keys:
            for prefix in ("active_save_ver_", "active_save_top_", "active_save_mtime_"):
                if qk.startswith(prefix):
                    suffix = qk[len(prefix):]
                    if suffix in candidates_set:
                        settings.remove(qk)






class CloudSaveSyncEngine:
    """Manages comparison and bi-directional synchronization between local and cloud save files."""

    _last_sync_error = ""

    @classmethod
    def last_sync_error(cls) -> str:
        """Return the most recent upload failure explanation for the UI."""
        return cls._last_sync_error

    @staticmethod
    def get_cloud_root() -> str:
        """Get configured cloud saves root folder from QSettings or default."""
        return get_cloud_root()

    @classmethod
    def get_cloud_save_path(cls, game_name: str) -> str:
        """Get the destination zip archive path for a given game in the cloud root."""
        clean_name = "".join(c for c in game_name if c.isalnum() or c in "-_ ").strip() or "game"
        game_folder = os.path.join(cls.get_cloud_root(), clean_name)
        os.makedirs(game_folder, mode=0o700, exist_ok=True)
        try:
            os.chmod(game_folder, 0o700)
        except OSError:
            pass
        return os.path.join(game_folder, "save_cloud.zip")

    # ------------------------------------------------------------------ #
    # Stats / conflict detection                                         #
    # ------------------------------------------------------------------ #

    @classmethod
    def get_local_save_stats(cls, game_name: str, game_path: str, steam_id: str = "") -> Tuple[SaveStats, List[SaveLocation]]:
        """Scan and calculate aggregate stats for all detected local save locations."""
        locations = LudusaviDetector.detect_saves(game_name, game_path, steam_id)
        if not locations:
            return SaveStats(exists=False), []
        # Discovery may come from a persisted cache. Status must never trust
        # cached counts or retain vanished locations as local saves.
        validation = validate_save_locations(locations, check_readable=False)
        valid_locations = [result.location for result in validation if result.valid]
        if not valid_locations:
            return SaveStats(exists=False), []
        stats = _stats_for_locations(valid_locations)
        stats.snapshot = snapshot_from_validation(
            game_name, game_path, validation, source="status-check"
        )
        return stats, valid_locations

    @staticmethod
    def _remote_game_snapshot(name_key: str) -> Optional[dict]:
        """Cloud metadata for one game via the Convex backend, or None."""
        listing = _get_cloud_listing()
        for game in listing.get("games", []):
            if game.get("nameKey") == name_key:
                return game
        return None
    @classmethod
    def _remote_stats(cls, name_key: str, local_mtime: float = 0.0,
                      game_name: str = "") -> Tuple[Optional[SaveStats], Optional[dict]]:
        """Best-effort cloud stats; preserve authentication failures for callers.

        ``game_name`` should be the raw library title (e.g. "The Witcher 3").
        ``name_key`` is the normalised cloud key (e.g. "the-witcher-3").
        """
        try:
            snapshot = cls._remote_game_snapshot(name_key)
        except Exception as e:
            # Authentication errors are actionable configuration failures,
            # not transient offline states. Let check_sync_status translate
            # them into the same setup-required status used for a missing key.
            if getattr(e, "status_code", 0) in (401, 403) or getattr(e, "code", "") in {
                "auth",
                "auth_required",
            }:
                raise
            logger.warning(f"Cloud stats unavailable for '{name_key}': {e}")
            return None, None
        if not snapshot:
            return SaveStats(exists=False), None
        versions = snapshot.get("versions") or []
        if not versions:
            return SaveStats(exists=False), snapshot

        # Always compare against the newest save-content timestamp across all
        # devices.  A retained generation's numeric version is a storage
        # sequence, not a reliable indication of which device has the newest
        # save contents.
        target = newest_cloud_version(versions) or versions[0]
        device_metadata = history_device_metadata(target)
        stats = SaveStats(
            exists=True,
            # Content clock: manifest source_max_mtime recorded at upload,
            # directly comparable with local file mtimes across machines.
            last_modified=cloud_version_timestamp(target),
            size_bytes=int(target.get("sizeBytes") or 0),
            file_count=int(
                target.get("fileCount")
                if target.get("fileCount") is not None
                else len(target.get("files") or ())
            ),
            display_path=f"{snapshot.get('displayName', name_key)} (v{target.get('version', 0)})",
            cloud_version=(int(target["version"]) if target.get("version") is not None else None),
            device_name=device_metadata.get("uploaded") or device_metadata.get("created") or "",
        )
        return stats, snapshot

    @classmethod
    def get_cloud_save_stats(cls, game_name: str) -> Tuple[SaveStats, str]:
        """Read metadata and stats of the game's cloud save archive (local-folder engine)."""
        cloud_zip = cls.get_cloud_save_path(game_name)
        if not os.path.isfile(cloud_zip) or os.path.getsize(cloud_zip) == 0:
            return SaveStats(exists=False, display_path=cloud_zip), cloud_zip

        try:
            stat = os.stat(cloud_zip)
            mtime = stat.st_mtime
            total_size = stat.st_size
            file_count = 0

            with zipfile.ZipFile(cloud_zip, 'r') as zipf:
                # Prefer the manifest's recorded newest-content mtime so local and
                # cloud snapshots are compared on the same clock domain. Archives
                # produced before this field existed fall back to the zip's own
                # filesystem mtime.
                if _MANIFEST_NAME in zipf.namelist():
                    try:
                        manifest = json.loads(zipf.read(_MANIFEST_NAME).decode("utf-8"))
                        content_mtime = manifest.get("source_max_mtime")
                        if content_mtime:
                            mtime = float(content_mtime)
                        else:
                            mtime = float(manifest.get("created_at", mtime))
                    except Exception as e:
                        logger.debug(f"Legacy manifest mtime fallback failed: {e}")
                file_count = len([m for m in zipf.infolist() if not m.is_dir() and m.filename != "safelauncher_manifest.json"])

            stats = SaveStats(
                exists=True,
                last_modified=mtime,
                size_bytes=total_size,
                file_count=file_count,
                display_path=cloud_zip
            )
            return stats, cloud_zip
        except Exception as e:
            logger.warning(f"Failed to read cloud save stats for '{game_name}': {e}")
            return SaveStats(exists=False, display_path=cloud_zip), cloud_zip

    @classmethod
    def check_sync_status(cls, game_name: str, game_path: str, steam_id: str = "") -> Tuple[SyncStatus, SaveStats, SaveStats]:
        """Compare local and cloud save timestamps to determine sync action required."""
        local_stats, _ = cls.get_local_save_stats(game_name, game_path, steam_id)

        if backend_active():
            if not _cloud_auth_configured():
                return SyncStatus.CLOUD_AUTH_REQUIRED, local_stats, SaveStats(exists=False)
            try:
                # Name resolution may refresh the cloud listing, so it must
                # be inside the same failure boundary as the remote stats
                # request. In online mode this is an unavailable backend,
                # distinct from the user's explicit offline policy.
                key = resolve_cloud_game_ref(game_name).name_key
                cloud_stats, _snap = cls._remote_stats(
                    key,
                    local_mtime=local_stats.last_modified,
                    game_name=game_name,
                )
            except Exception as exc:
                if getattr(exc, "status_code", 0) in (401, 403) or getattr(exc, "code", "") in {
                    "auth",
                    "auth_required",
                }:
                    return SyncStatus.CLOUD_AUTH_REQUIRED, local_stats, SaveStats(exists=False)
                logger.warning(f"Cloud stats unavailable for '{game_name}': {exc}")
                return SyncStatus.CLOUD_UNAVAILABLE, local_stats, SaveStats(exists=False)
            if cloud_stats is not None:
                active_version = get_active_save_version(game_name)
                active_mtime = get_active_save_mtime(game_name)
                if (
                    local_stats.exists
                    and cloud_stats.exists
                    and active_version is not None
                    and active_mtime is not None
                ):
                    local_changed = abs(local_stats.last_modified - active_mtime) > 2.0
                    cloud_changed = (
                        cloud_stats.cloud_version is not None
                        and cloud_stats.cloud_version != active_version
                    )
                    if not local_changed and not cloud_changed:
                        return SyncStatus.IN_SYNC, local_stats, cloud_stats
                    if local_changed and cloud_changed:
                        return SyncStatus.CONFLICT, local_stats, cloud_stats
                return cls._decide(local_stats, cloud_stats)
            # Cloud unreachable: say so instead of guessing a sync state from
            # the local-folder engine's disk cache.
            return SyncStatus.CLOUD_UNAVAILABLE, local_stats, SaveStats(exists=False)

        cloud_stats, _zip = cls.get_cloud_save_stats(game_name)
        return cls._decide(local_stats, cloud_stats)

    @staticmethod
    def _decide(local_stats: SaveStats, cloud_stats: SaveStats) -> Tuple[SyncStatus, SaveStats, SaveStats]:
        if not local_stats.exists and not cloud_stats.exists:
            return SyncStatus.NO_SAVES, local_stats, cloud_stats
        if not local_stats.exists and cloud_stats.exists:
            return SyncStatus.CLOUD_ONLY, local_stats, cloud_stats
        if local_stats.exists and not cloud_stats.exists:
            return SyncStatus.LOCAL_NEWER, local_stats, cloud_stats

        diff = local_stats.last_modified - cloud_stats.last_modified
        if abs(diff) <= 2.0:
            return SyncStatus.IN_SYNC, local_stats, cloud_stats
        elif diff > 2.0:
            return SyncStatus.LOCAL_NEWER, local_stats, cloud_stats
        else:
            return SyncStatus.CLOUD_NEWER, local_stats, cloud_stats

    # ------------------------------------------------------------------ #
    # Transfers                                                          #
    # ------------------------------------------------------------------ #

    @classmethod
    def _launcher_metadata(cls, game_name: str) -> dict:
        """Read local launcher metadata for archive embedding."""
        try:
            from database import GameDatabase
            db = GameDatabase()
            try:
                row = db.conn.execute(
                    "SELECT playtime_seconds, last_played FROM games WHERE name = ? LIMIT 1",
                    (game_name,),
                ).fetchone()
                if row:
                    return {"playtime_seconds": int(row[0] or 0), "last_played": int(row[1] or 0)}
            finally:
                db.close()
        except Exception as e:
            logger.debug(f"Could not read launcher metadata for '{game_name}': {e}")
        return {"playtime_seconds": 0, "last_played": 0}

    @classmethod
    def _merge_restored_metadata(cls, game_name: str, metadata: dict) -> None:
        """Apply restored metadata to the matching local library record."""
        if not metadata:
            return
        try:
            from database import GameDatabase
            db = GameDatabase()
            try:
                row = db.conn.execute("SELECT id FROM games WHERE name = ? LIMIT 1", (game_name,)).fetchone()
                if row:
                    db.merge_playtime_metadata(row[0], metadata.get("playtime_seconds", 0), metadata.get("last_played", 0))
            finally:
                db.close()
        except Exception as e:
            logger.debug(f"Could not merge restored launcher metadata for '{game_name}': {e}")

    @classmethod
    def sync_local_to_cloud(cls, game_name: str, game_path: str, steam_id: str = "",
                            locations: Optional[List[SaveLocation]] = None,
                            snapshot: Optional[GameSaveSnapshot] = None,
                            cancel_check=None,
                            progress_callback=None) -> SaveOperationResult:
        """Archive latest local save state directly into cloud save repository."""
        cls._last_sync_error = ""
        if progress_callback is not None:
            progress_callback(0.02)
        if snapshot is not None:
            if snapshot.game_name != game_name or os.path.abspath(snapshot.game_path) != os.path.abspath(game_path):
                error = "The save snapshot belongs to a different game or install path. Rescan local saves."
                cls._last_sync_error = error
                return SaveOperationResult(False, "Cloud upload", game_name, error=error, category="local_save_missing")
            try:
                current, reason = snapshot.verify_current(cancel_check)
            except SaveOperationCancelled:
                error = "Save upload was cancelled before packaging completed."
                cls._last_sync_error = error
                return SaveOperationResult(False, "Cloud upload", game_name, error=error, category="cancelled")
            if not current:
                cls._last_sync_error = reason
                return SaveOperationResult(False, "Cloud upload", game_name, error=reason, category="local_save_changed")
            locations = list(snapshot.locations)
            local_stats = _stats_for_locations(locations)
        elif locations is None:
            local_stats, locations = cls.get_local_save_stats(game_name, game_path, steam_id)
        else:
            local_stats = _stats_for_locations(locations)

        if progress_callback is not None:
            progress_callback(0.15)

        # This is the final trust boundary for every upload caller. Detector
        # metadata and UI snapshots are advisory; the archive must use paths
        # that exist and are readable at the moment packaging begins.
        validation = validate_save_locations(locations or [], cancel_check)
        if any(result.reason == "save validation was cancelled" for result in validation):
            error = "Save upload was cancelled before packaging completed."
            cls._last_sync_error = error
            return SaveOperationResult(False, "Cloud upload", game_name, error=error, category="cancelled")
        invalid_locations = [result for result in validation if not result.valid]
        if invalid_locations:
            cls._last_sync_error = describe_validation_failures(validation)
            logger.info(f"Selected save paths failed final upload validation for '{game_name}'")
            return SaveOperationResult(False, "Cloud upload", game_name, error=cls._last_sync_error, category="local_save_missing")
        locations = [result.location for result in validation]
        if snapshot is None:
            snapshot = snapshot_from_validation(
                game_name, game_path, validation, source="cloud-sync"
            )
        local_stats = _stats_for_locations(locations)
        local_stats.snapshot = snapshot
        if progress_callback is not None:
            progress_callback(0.25)
        if not local_stats.exists or not locations:
            cls._last_sync_error = (
                "No readable files were found in the selected save locations. "
                "Rescan Save Manager and check that the paths still exist."
            )
            logger.info(f"No local save files to upload for '{game_name}'")
            return SaveOperationResult(False, "Cloud upload", game_name, error=cls._last_sync_error, category="local_save_missing")

        if backend_active():
            listing = _get_cloud_listing()
            quota_bytes = int(listing.get("quotaBytes") or 0)
            used_bytes = int(listing.get("bytesUsed") or 0)
            max_save_bytes = int(listing.get("maxSaveBytes") or quota_bytes or 0)
            if max_save_bytes and local_stats.size_bytes > max_save_bytes:
                error = (
                    f"Local save is {local_stats.size_bytes} bytes, but the cloud "
                    f"allows at most {max_save_bytes} bytes per save."
                )
                cls._last_sync_error = error
                return SaveOperationResult(
                    False, "Cloud upload", game_name, error=error, category="quota",
                    guidance="Launch with local saves or increase the account cloud quota.",
                    payload={"quota_bytes": quota_bytes, "used_bytes": used_bytes,
                             "available_bytes": max(0, quota_bytes - used_bytes),
                             "requested_bytes": local_stats.size_bytes},
                )
            if quota_bytes and used_bytes + local_stats.size_bytes > quota_bytes:
                error = (
                    f"Cloud quota is insufficient: {used_bytes} bytes used of "
                    f"{quota_bytes}; this save needs {local_stats.size_bytes} bytes."
                )
                cls._last_sync_error = error
                return SaveOperationResult(
                    False, "Cloud upload", game_name, error=error, category="quota",
                    guidance="Launch with local saves or increase the account cloud quota.",
                    payload={"quota_bytes": quota_bytes, "used_bytes": used_bytes,
                             "available_bytes": max(0, quota_bytes - used_bytes),
                             "requested_bytes": local_stats.size_bytes},
                )

        snapshot = snapshot.with_phase(SaveSnapshotPhase.PACKAGING)
        if progress_callback is not None:
            progress_callback(0.30)

        if backend_active():
            from core.cloud_backend import CloudBackendError
            # Resolve once and reuse the exact key for upload, duplicate
            # detection, active-version state, and follow-up reads.  Using a
            # fresh normalized key here could fork an existing legacy entry.
            cloud_ref = resolve_cloud_game_ref(game_name)
            resolved_key = cloud_ref.name_key
            listing = _get_cloud_listing()
            backup_mgr = ZipBackupManager()
            tmp_fd, tmp_zip = tempfile.mkstemp(prefix=".sl-up-", suffix=".zip",
                                               dir=cls.get_cloud_root())
            os.close(tmp_fd)
            try:
                if not backup_mgr.export_save_locations(
                        locations, tmp_zip, game_name=game_name, game_path=game_path,
                        launcher_metadata=cls._launcher_metadata(game_name),
                        snapshot=snapshot, cancel_check=cancel_check,
                        progress_callback=(
                            (lambda value: progress_callback(0.30 + 0.45 * float(value)))
                            if progress_callback is not None else None
                        )):
                    cls._last_sync_error = (
                        backup_mgr.last_error
                        or "The selected save paths could not be packaged. Check file permissions "
                           "and confirm the files are still present."
                    )
                    return SaveOperationResult(
                        False, "Cloud upload", game_name, error=cls._last_sync_error,
                        category="local_save_unreadable",
                        payload={"snapshot": snapshot.with_phase(SaveSnapshotPhase.FAILED)},
                    )
                result = _backend().upload_plaintext_zip(
                    resolved_key, game_name,
                    tmp_zip,
                    source_max_mtime=local_stats.last_modified,
                    cancel_check=cancel_check,
                    progress_callback=(
                        (lambda value: progress_callback(0.75 + 0.18 * float(value)))
                        if progress_callback is not None else None
                    ),
                    existing_listing=listing,
                )
                if result.get("skipped"):
                    logger.info(f"Cloud already up-to-date for '{game_name}'.")
                    skipped_ver = result.get("version")
                    if skipped_ver is not None:
                        remote_snapshot = cls._remote_game_snapshot(resolved_key)
                        top = newest_cloud_version(
                            remote_snapshot.get("versions") if remote_snapshot else ()
                        )
                        top_v = top.get("version") if top else skipped_ver
                        set_active_save_version(game_name, int(skipped_ver), cloud_top_version=top_v,
                                                name_key=resolved_key,
                                                local_mtime=local_stats.last_modified)
                    return SaveOperationResult(
                        True, "Cloud upload", game_name,
                        payload={"backend": result, "snapshot": snapshot.with_phase(SaveSnapshotPhase.COMPLETED)},
                    )
                evicted = result.get("evictedVersions") or []
                if evicted:
                    logger.info(f"Pruned old cloud generations {evicted} for '{game_name}'.")
                _invalidate_cloud_listing()
                uploaded_ver = result.get("version")
                if uploaded_ver is not None:
                    set_active_save_version(game_name, int(uploaded_ver), cloud_top_version=int(uploaded_ver),
                                            name_key=resolved_key,
                                            local_mtime=local_stats.last_modified)

                logger.info(
                    f"Uploaded encrypted save to cloud for '{game_name}' "
                    f"(v{result.get('version')})."
                )
                if progress_callback is not None:
                    progress_callback(0.95)
                return SaveOperationResult(
                    True, "Cloud upload", game_name,
                    payload={"backend": result, "snapshot": snapshot.with_phase(SaveSnapshotPhase.COMPLETED)},
                )
            except SaveOperationCancelled:
                cls._last_sync_error = "Save upload was cancelled."
                return SaveOperationResult(
                    False, "Cloud upload", game_name,
                    error=cls._last_sync_error,
                    category="cancelled",
                    payload={"snapshot": snapshot.with_phase(SaveSnapshotPhase.CANCELLED)},
                )
            except CloudBackendError as e:
                from core.cloud_backend import describe_cloud_error
                cls._last_sync_error = describe_cloud_error(e)
                logger.warning(f"Cloud upload failed ({e.code}); save kept locally.")
                quota_failure = e.status in (413, 507) or e.code in {
                    "payload_too_large", "save_too_large", "quota_exceeded"
                }
                return SaveOperationResult(
                    False, "Cloud upload", game_name, error=cls._last_sync_error,
                    category="quota" if quota_failure else "backend_unavailable",
                    guidance=(
                        "Launch with local saves or increase the account cloud quota."
                        if quota_failure else "Check the cloud connection and retry."
                    ),
                    payload={"snapshot": snapshot.with_phase(SaveSnapshotPhase.FAILED),
                             **(e.extra if quota_failure else {})},
                )
            finally:
                try:
                    os.unlink(tmp_zip)
                except OSError:
                    pass

        cloud_zip = cls.get_cloud_save_path(game_name)
        backup_mgr = ZipBackupManager()
        success = backup_mgr.export_save_locations(
            locations,
            cloud_zip,
            game_name=game_name,
            game_path=game_path,
            launcher_metadata=cls._launcher_metadata(game_name),
            snapshot=snapshot,
            cancel_check=cancel_check,
            progress_callback=(
                (lambda value: progress_callback(0.30 + 0.60 * float(value)))
                if progress_callback is not None else None
            ),
        )
        if progress_callback is not None:
            progress_callback(0.95)
        if success:
            logger.info(f"Uploaded local save to cloud archive: {cloud_zip} ({local_stats.file_count} files, {local_stats.size_bytes} bytes)")
            return SaveOperationResult(
                True, "Cloud upload", game_name,
                payload={"path": cloud_zip, "snapshot": snapshot.with_phase(SaveSnapshotPhase.COMPLETED)},
            )
        else:
            cls._last_sync_error = (
                backup_mgr.last_error
                or "The selected save paths could not be packaged into a cloud archive. "
                   "Check file permissions and confirm the files are still present."
            )
            logger.error(f"Failed to upload local save to cloud for '{game_name}'")
            return SaveOperationResult(
                False, "Cloud upload", game_name, error=cls._last_sync_error,
                category="local_save_unreadable",
                payload={"snapshot": snapshot.with_phase(SaveSnapshotPhase.FAILED)},
            )

    @classmethod
    def sync_cloud_to_local(cls, game_name: str, game_path: str,
                            steam_id: str = "", preserve_local_fork: bool = True,
                            target_version: Optional[int] = None,
                            cancel_check=None,
                            progress_callback=None,
                            restore_plan=None) -> SaveOperationResult:
        """Extract and restore cloud save archive into local game/prefix.

        With preserve_local_fork (the default), the current local save is kept
        as a local backup archive before it is overwritten, so accepting
        the cloud side of a conflict never destroys local progress.
        """
        prefix_dest = os.path.join(game_path, "prefix")
        target_dest = prefix_dest

        def cancelled_result() -> SaveOperationResult:
            return SaveOperationResult(
                False, "Cloud restore", game_name,
                error="Cloud save restore was cancelled.", category="cancelled",
            )

        def is_cancelled() -> bool:
            return bool(cancel_check and cancel_check())

        if progress_callback is not None:
            progress_callback(0.02)
        if is_cancelled():
            return cancelled_result()

        if backend_active():
            cloud_ref = resolve_cloud_game_ref(game_name)
            key = cloud_ref.name_key
            selected_version = target_version
            if restore_plan is not None:
                if (
                    getattr(restore_plan, "game_name", game_name) != game_name
                    or os.path.abspath(getattr(restore_plan, "game_path", game_path) or "")
                    != os.path.abspath(game_path or "")
                ):
                    return SaveOperationResult(
                        False, "Cloud restore", game_name,
                        error="The restore target changed before restore.",
                        category="stale_selection", retry_safe=False,
                    )
                if getattr(restore_plan, "source_key", "") and restore_plan.source_key != key:
                    return SaveOperationResult(
                        False, "Cloud restore", game_name,
                        error="The selected cloud save belongs to a different game.",
                        category="stale_selection", retry_safe=False,
                    )
                versions = cloud_ref.listing_metadata.get("versions") or []
                newest = newest_cloud_version(versions)
                latest_version = newest.get("version") if newest else None
                selected_version = target_version if target_version is not None else latest_version
                selected_metadata = next(
                    (item for item in versions if item.get("version") == selected_version),
                    None,
                )
                if (
                    restore_plan.source_version is not None
                    and (
                        selected_version is None
                        or int(restore_plan.source_version) != int(selected_version)
                    )
                ):
                    return SaveOperationResult(
                        False, "Cloud restore", game_name,
                        error="The selected cloud save version changed before restore.",
                        category="stale_selection", retry_safe=False,
                    )
                if selected_metadata is not None:
                    expected_size = int(getattr(restore_plan, "source_size_bytes", 0) or 0)
                    current_size = int(selected_metadata.get("sizeBytes", 0) or 0)
                    if expected_size and current_size and expected_size != current_size:
                        return SaveOperationResult(
                            False, "Cloud restore", game_name,
                            error="The selected cloud save metadata changed before restore.",
                            category="stale_selection", retry_safe=False,
                        )
            # Stage and authenticate the remote archive before touching the
            # current local save.  A network failure must never leave a new
            # safety fork behind while the restore itself did not happen.
            plain_zip = None
            try:
                plain_zip, meta = _backend().download_to_temp(
                    key,
                    version=selected_version,
                    cancel_check=cancel_check,
                    progress_callback=(
                        (lambda value: progress_callback(0.06 + 0.22 * float(value)))
                        if progress_callback is not None else None
                    ),
                )
            except Exception as e:
                if is_cancelled():
                    return cancelled_result()
                logger.warning(f"Cloud download failed for '{game_name}': {e}")
                return SaveOperationResult(
                    False, "Cloud restore", game_name, error=str(e), category="backend_unavailable"
                )
            if progress_callback is not None:
                progress_callback(0.28)
            if is_cancelled():
                try:
                    os.unlink(plain_zip)
                except OSError:
                    pass
                return cancelled_result()
            if not ZipBackupManager().validate_archive(
                plain_zip, target_dest, game_path=game_path
            ):
                try:
                    os.unlink(plain_zip)
                except OSError:
                    pass
                return SaveOperationResult(
                    False,
                    "Cloud restore",
                    game_name,
                    error="The downloaded cloud save failed safety validation.",
                    category="local_save_unreadable",
                    guidance="The local save was left unchanged; retry after refreshing cloud history.",
                    retry_safe=True,
                )
            if progress_callback is not None:
                progress_callback(0.32)
            if is_cancelled():
                try:
                    os.unlink(plain_zip)
                except OSError:
                    pass
                return cancelled_result()
            local_stats, locations = cls.get_local_save_stats(game_name, game_path, steam_id)
            restore_locations = locations if preserve_local_fork and local_stats.exists else []
            fork_dir = os.path.join(os.path.dirname(cls.get_cloud_root()), "save_forks")
            clean_name = "".join(c for c in game_name if c.isalnum() or c in "-_ ").strip() or "game"
            prefix_key = key or clean_name
            os.makedirs(fork_dir, mode=0o700, exist_ok=True)
            try:
                os.chmod(fork_dir, 0o700)
            except OSError:
                pass
            fork_zip = os.path.join(fork_dir, f"{prefix_key}_fork_{time.time_ns()}.zip")
            metadata = ZipBackupManager.read_launcher_metadata(plain_zip)
            from core.save_restore_service import restore_archive_with_safety_backup
            restore_result = restore_archive_with_safety_backup(
                plain_zip,
                target_dest,
                game_name=game_name,
                game_path=game_path,
                current_locations=restore_locations,
                backup_zip_path=fork_zip,
                operation="Restore cloud save",
                cancel_check=cancel_check,
                source_metadata={
                    "source_type": "cloud",
                    "source_version": meta.get("version"),
                    "source_timestamp": meta.get("createdAt", 0.0),
                    "source_size_bytes": meta.get("sizeBytes", 0),
                    "source_file_count": meta.get("fileCount", 0),
                    "source_device": meta.get("uploadedDeviceName", ""),
                },
            )
            try:
                os.unlink(plain_zip)
            except OSError:
                pass
            if restore_result.success:
                if restore_locations:
                    cls._prune_safety_forks(fork_dir, prefix_key, clean_name, keep=10)
                if progress_callback is not None:
                    progress_callback(0.95)
                cls._merge_restored_metadata(game_name, metadata)
                restored_ver = meta.get("version")
                if restored_ver is not None:
                    snapshot = cls._remote_game_snapshot(key)
                    top = newest_cloud_version(
                        snapshot.get("versions") if snapshot else ()
                    )
                    top_v = top.get("version") if top else restored_ver
                    restored_local_stats, _ = cls.get_local_save_stats(
                        game_name, game_path, steam_id
                    )
                    set_active_save_version(game_name, int(restored_ver), cloud_top_version=top_v,
                                            name_key=key,
                                            local_mtime=restored_local_stats.last_modified)
                logger.info("Restored cloud save v%s for '%s'", restored_ver, game_name)
            return restore_result

        cloud_stats, cloud_zip = cls.get_cloud_save_stats(game_name)
        if not cloud_stats.exists:
            logger.warning(f"No cloud save available to restore for '{game_name}'")
            return SaveOperationResult(
                False, "Cloud restore", game_name,
                error="No cloud save is available to restore.", category="cloud_missing"
            )

        if progress_callback is not None:
            progress_callback(0.12)
        if is_cancelled():
            return cancelled_result()
        local_stats, locations = cls.get_local_save_stats(game_name, game_path, steam_id)
        restore_locations = locations if preserve_local_fork and local_stats.exists else []
        # Unique, listed fork name: a fixed name would let a second restore
        # replace the only copy of the pre-restore local state.
        fork_dir = os.path.join(os.path.dirname(cls.get_cloud_root()), "save_forks")
        clean_name = "".join(c for c in game_name if c.isalnum() or c in "-_ ").strip() or "game"
        from core.cloud_backend import normalize_name_key
        key = resolve_cloud_game_ref(game_name).name_key if backend_active() else normalize_name_key(game_name)
        prefix_key = key or clean_name
        os.makedirs(fork_dir, mode=0o700, exist_ok=True)
        fork_zip = os.path.join(fork_dir, f"{prefix_key}_fork_{time.time_ns()}.zip")
        metadata = ZipBackupManager.read_launcher_metadata(cloud_zip)
        from core.save_restore_service import restore_archive_with_safety_backup
        restore_result = restore_archive_with_safety_backup(
            cloud_zip,
            target_dest,
            game_name=game_name,
            game_path=game_path,
            current_locations=restore_locations,
            backup_zip_path=fork_zip,
            operation="Restore cloud save",
            cancel_check=cancel_check,
            source_metadata={
                "source_type": "local-cloud-archive",
                "source_size_bytes": os.path.getsize(cloud_zip) if os.path.isfile(cloud_zip) else 0,
                "source_file_count": int(local_stats.file_count or 0),
            },
        )
        if restore_result.success:
            if restore_locations:
                cls._prune_safety_forks(fork_dir, prefix_key, clean_name, keep=10)
            if progress_callback is not None:
                progress_callback(0.95)
            cls._merge_restored_metadata(game_name, metadata)
            logger.info(f"Successfully restored cloud save archive for '{game_name}' into {target_dest}")
        return restore_result

    @classmethod
    def _prune_safety_forks(cls, fork_dir: str, prefix_key: str, clean_name: str, keep: int = 10) -> int:
        """Keep only the newest `keep` fork archives for a game, removing older ones."""
        pruned_count = 0
        try:
            if not os.path.isdir(fork_dir):
                return 0
            game_forks = []
            for fname in os.listdir(fork_dir):
                if (fname.startswith(f"{prefix_key}_fork_") or fname.startswith(f"{clean_name}_fork_")) and fname.endswith(".zip"):
                    game_forks.append(os.path.join(fork_dir, fname))
            def _fork_sort_key(p: str) -> int:
                """Extract the Unix timestamp from the fork filename for stable ordering.

                Fork filenames are ``{prefix}_fork_{unix_ts}.zip``.  The embedded
                timestamp is the authoritative creation order — filesystem mtime
                is fragile after rsync/backup copies.  Falls back to 0 (oldest)
                so corrupt or mis-named forks are pruned first.
                """
                try:
                    stem = os.path.basename(p).replace(".zip", "")
                    ts_str = stem.rsplit("_fork_", 1)[-1]
                    return int(ts_str)
                except (ValueError, IndexError):
                    return 0

            game_forks.sort(key=_fork_sort_key, reverse=True)

            for old_fork in game_forks[keep:]:
                try:
                    os.unlink(old_fork)
                    pruned_count += 1
                    logger.info(f"Pruned older safety fork: {os.path.basename(old_fork)}")
                except OSError:
                    pass
        except Exception as e:
            logger.debug(f"Error pruning forks in {fork_dir}: {e}")
        return pruned_count

    @classmethod
    def restore_cloud_generation(cls, game_name: str, game_path: str,
                                 steam_id: str = "", version: Optional[int] = None) -> SaveOperationResult:
        """Roll the game back to a retained cloud generation without minting duplicate versions."""
        if not backend_active():
            logger.warning("Generation restore requires the Convex cloud backend.")
            return SaveOperationResult(
                False, "Cloud restore", game_name,
                error="Generation restore requires the cloud backend.", category="backend_inactive"
            )
        return cls.sync_cloud_to_local(
            game_name, game_path, steam_id=steam_id, preserve_local_fork=True, target_version=version
        )

    @classmethod
    def get_available_versions(cls, game_name: str, game_path: str = "", steam_id: str = "") -> list[dict]:
        """Return all available cloud generations and local safety forks for a game."""
        results = []
        from core.cloud_backend import normalize_name_key
        # Local history must not perform a hidden remote listing request.
        key = resolve_cloud_game_ref(game_name).name_key if backend_active() else normalize_name_key(game_name)
        active_ver = get_active_save_version(game_name)
        local_stats = SaveStats(exists=False)
        if game_path:
            local_stats, _ = cls.get_local_save_stats(game_name, game_path, steam_id)

        # 1. Cloud versions
        if backend_active():
            snapshot = cls._remote_game_snapshot(key)
            if snapshot and snapshot.get("versions"):
                cloud_versions = list(snapshot["versions"])
                cloud_versions.sort(
                    key=lambda item: (
                        cloud_version_timestamp(item),
                        int(item.get("version") or 0),
                    ),
                    reverse=True,
                )
                for _idx, v in enumerate(cloud_versions):
                    v_num = v.get("version", 0)
                    v_mtime = cloud_version_timestamp(v)
                    is_active = False
                    if local_stats.exists:
                        if active_ver is not None and v_num == active_ver:
                            is_active = True
                        elif active_ver is None and abs(local_stats.last_modified - v_mtime) <= 2.0:
                            is_active = True

                    results.append({
                        "version": v_num,
                        "source": "cloud",
                        "display_name": f"Cloud save version {v_num}",
                        "mtime": v_mtime,
                        "source_max_mtime": v_mtime,
                        "created_at": v.get("createdAt", v.get("created_at", 0)),
                        "uploaded_at": v.get("uploadedAt", v.get("uploaded_at", 0)),
                        "size_bytes": int(v.get("sizeBytes", 0)),
                        "file_count": int(v.get("fileCount", 0) or 0),
                        "is_active": is_active,
                        **history_device_metadata(v),
                        "raw": v,
                    })

        # 2. Local forks in save_forks/
        fork_dir = os.path.join(os.path.dirname(cls.get_cloud_root()), "save_forks")
        clean_name = "".join(c for c in game_name if c.isalnum() or c in "-_ ").strip() or "game"
        prefix_key = key or clean_name
        if os.path.isdir(fork_dir):
            try:
                for fname in sorted(os.listdir(fork_dir), reverse=True):
                    if (fname.startswith(f"{prefix_key}_fork_") or fname.startswith(f"{clean_name}_fork_")) and fname.endswith(".zip"):
                        fpath = os.path.join(fork_dir, fname)
                        try:
                            f_size = os.path.getsize(fpath)
                            f_mtime = os.path.getmtime(fpath)
                            with zipfile.ZipFile(fpath, "r") as z:
                                if _MANIFEST_NAME in z.namelist():
                                    mf = json.loads(z.read(_MANIFEST_NAME).decode("utf-8"))
                                    f_mtime = float(mf.get("source_max_mtime", f_mtime))
                            is_active = local_stats.exists and abs(local_stats.last_modified - f_mtime) <= 2.0
                            results.append({
                                "version": fname,
                                "source": "fork",
                                "display_name": f"Local Backup ({fname.split('_fork_')[-1].replace('.zip', '')})",
                                "mtime": f_mtime,
                                "created_at": f_mtime,
                                "size_bytes": f_size,
                                "is_active": is_active,
                                "path": fpath,
                            })
                        except Exception:
                            logger.debug("Ignoring non-fatal error in best-effort step", exc_info=True)
            except Exception:
                logger.debug("Ignoring non-fatal error in best-effort step", exc_info=True)

        # Sort by mtime descending
        results.sort(key=lambda x: x.get("mtime", 0.0), reverse=True)
        return results
