"""Automatic retention for the local document cache.

Downloaded PDFs, their plain-text copies, FTS5 index rows and price-history
files live under ``~/.screener-mcp`` and grow with every company/year ever
researched.  Swept from the RAG entry points, this module evicts documents
older than the TTL (and drops the oldest PDFs when the cache exceeds its size
cap) so disk use stays bounded without the user having to wipe anything by
hand.

Env vars:
  SCREENER_CACHE_TTL_DAYS              age after which cached docs/indexes are removed (default 7; 0 disables)
  SCREENER_CACHE_MAX_MB                max size of the PDF cache in MB (default 300; 0 disables the cap)
  SCREENER_CACHE_CLEANUP_INTERVAL_MIN  minimum minutes between sweeps (default 60)
  SCREENER_CACHE_CLEANUP               set to 0 to disable cleanup entirely
"""

import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_DEFAULT_TTL_DAYS = 7.0
_DEFAULT_MAX_MB = 300.0
_DEFAULT_INTERVAL_MIN = 60.0

# Throttle state for maybe_cleanup_caches() inside one server process.
_last_run: float = 0.0

_UNSAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        logger.debug("Ignoring invalid %s=%r", name, raw)
        return default


def _enabled() -> bool:
    return os.getenv("SCREENER_CACHE_CLEANUP", "1").strip().lower() not in ("0", "false", "no")


def _ttl_days() -> float:
    return max(_env_float("SCREENER_CACHE_TTL_DAYS", _DEFAULT_TTL_DAYS), 0.0)


def _max_mb() -> float:
    return max(_env_float("SCREENER_CACHE_MAX_MB", _DEFAULT_MAX_MB), 0.0)


def _interval_sec() -> float:
    return max(_env_float("SCREENER_CACHE_CLEANUP_INTERVAL_MIN", _DEFAULT_INTERVAL_MIN), 0.0) * 60.0


def _home() -> Path:
    return Path(os.getenv("SCREENER_HOME", str(Path.home() / ".screener-mcp")))


def _default_manifest() -> Path:
    return _home() / "index_manifest.json"


def _default_pdf_dir() -> Path:
    return _home() / "pdf_cache"


def _default_text_dir() -> Path:
    return Path(os.getenv("SCREENER_TEXT_CACHE_DIR", str(_home() / "text_cache")))


def _default_fts_db() -> Path:
    return Path(os.getenv("SCREENER_FTS_DB", str(_home() / "fts_index.sqlite3")))


def _default_price_dir() -> Path:
    return Path(os.getenv("SCREENER_PRICE_CACHE_DIR", str(_home() / "price_cache")))


def _url_pdf_name(url: str) -> str:
    """Same naming scheme rag._download_pdf uses for the disk cache."""
    return hashlib.md5(url.encode(), usedforsecurity=False).hexdigest() + ".pdf"


def text_cache_filename(doc_id: str) -> str:
    """Filename for a document's plain-text copy under text_cache/."""
    return _UNSAFE_FILENAME_RE.sub("_", doc_id).strip("_") + ".txt"


def _parse_ts(iso: Optional[str]) -> Optional[float]:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (ValueError, TypeError):
        return None


def _load_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_manifest(path: Path, manifest: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _remove(path: Path) -> int:
    """Unlink a file, returning its size in bytes (0 if it was already gone)."""
    try:
        size = path.stat().st_size
        path.unlink()
        return size
    except OSError:
        return 0


def cleanup_caches(
    *,
    pdf_dir: Optional[Path] = None,
    text_dir: Optional[Path] = None,
    manifest_path: Optional[Path] = None,
    fts_db: Optional[Path] = None,
    price_dir: Optional[Path] = None,
    store=None,
    now: Optional[float] = None,
    ttl_days: Optional[float] = None,
    max_mb: Optional[float] = None,
) -> dict:
    """Evict expired documents, orphan indexes and excess cached files.

    Returns a small stats dict (counts of what was removed).  ``store`` lets
    callers/tests pass an FTS-store double instead of opening SQLite.
    """
    now_ts = time.time() if now is None else float(now)
    ttl = _ttl_days() if ttl_days is None else max(float(ttl_days), 0.0)
    cap_mb = _max_mb() if max_mb is None else max(float(max_mb), 0.0)
    cutoff = now_ts - ttl * 86400.0 if ttl > 0 else None

    pdf_dir = Path(pdf_dir) if pdf_dir is not None else _default_pdf_dir()
    manifest_path = Path(manifest_path) if manifest_path is not None else _default_manifest()
    if text_dir is not None:
        text_dir = Path(text_dir)
    elif manifest_path != _default_manifest():
        text_dir = manifest_path.parent / "text_cache"
    else:
        text_dir = _default_text_dir()
    if fts_db is not None:
        fts_db_path = Path(fts_db)
    elif manifest_path != _default_manifest():
        fts_db_path = manifest_path.parent / "fts_index.sqlite3"
    else:
        fts_db_path = _default_fts_db()
    price_dir = Path(price_dir) if price_dir is not None else _default_price_dir()

    stats = {
        "indexes_removed": [],
        "pdfs_removed": 0,
        "text_files_removed": 0,
        "price_files_removed": 0,
        "bytes_freed": 0,
    }

    manifest = _load_manifest(manifest_path)
    stale_names: list[str] = []
    dead_pdfs: set[str] = set()
    if cutoff is not None:
        for name, entry in manifest.items():
            if not isinstance(entry, dict):
                continue
            ts = _parse_ts(entry.get("last_indexed_at"))
            if ts is not None and ts < cutoff:
                stale_names.append(name)
                url = entry.get("source_url")
                if isinstance(url, str) and url:
                    dead_pdfs.add(_url_pdf_name(url))

    # FTS5 index rows: expired manifest entries plus orphans with no manifest
    # record (e.g. manifest wiped or an interrupted index) would otherwise
    # keep their chunks in SQLite forever.
    if store is None and fts_db_path.exists():
        try:
            from .fts_store import FTSStore

            store = FTSStore(fts_db_path)
        except Exception:
            logger.debug("cache cleanup: FTS store unavailable", exc_info=True)
    removed_docs: set[str] = set(stale_names)
    if store is not None:
        try:
            existing = set(store.list_documents())
        except Exception:
            existing = set()
        live = set(manifest) - set(stale_names)
        removed_docs |= existing - live
        for name in sorted(removed_docs & existing):
            try:
                store.delete_document(name)
                stats["indexes_removed"].append(name)
            except Exception:
                logger.debug("cache cleanup: could not delete index %s", name, exc_info=True)
    for name in stale_names:
        manifest.pop(name, None)

    # Plain-text copies for grep/read: drop removed docs, age-expired files.
    if cutoff is not None or removed_docs:
        try:
            text_files = list(text_dir.glob("*.txt"))
        except OSError:
            text_files = []
        removed_text_names = {text_cache_filename(n) for n in removed_docs}
        for f in text_files:
            try:
                mtime = f.stat().st_mtime
            except OSError:
                continue
            if f.name in removed_text_names or (cutoff is not None and mtime < cutoff):
                stats["bytes_freed"] += _remove(f)
                stats["text_files_removed"] += 1

    # Cached PDFs: expired by manifest/index age or by file age, then trimmed
    # oldest-first to the size cap.
    try:
        pdf_files = list(pdf_dir.glob("*.pdf"))
    except OSError:
        pdf_files = []
    survivors: list[tuple[float, Path]] = []
    for f in pdf_files:
        try:
            mtime = f.stat().st_mtime
        except OSError:
            continue
        if f.name in dead_pdfs or (cutoff is not None and mtime < cutoff):
            stats["bytes_freed"] += _remove(f)
            stats["pdfs_removed"] += 1
        else:
            survivors.append((mtime, f))
    if cap_mb > 0:
        limit = int(cap_mb * 1024 * 1024)
        total = sum(f.stat().st_size for _, f in survivors if f.exists())
        for _, f in sorted(survivors, key=lambda item: item[0]):
            if total <= limit:
                break
            size = _remove(f)
            if size:
                total -= size
                stats["bytes_freed"] += size
                stats["pdfs_removed"] += 1

    # Price-history cache: tiny files, but stale ones serve no purpose either.
    if cutoff is not None and price_dir.exists():
        for f in price_dir.glob("*.json"):
            try:
                if f.stat().st_mtime < cutoff:
                    stats["bytes_freed"] += _remove(f)
                    stats["price_files_removed"] += 1
            except OSError:
                continue

    if stale_names:
        _save_manifest(manifest_path, manifest)

    return stats


def maybe_cleanup_caches(**kwargs) -> Optional[dict]:
    """Run cleanup_caches() at most once per interval, swallowing all errors so
    a cache sweep can never break a tool call."""
    global _last_run
    if not _enabled():
        return None
    now = time.time()
    if _last_run and (now - _last_run) < _interval_sec():
        return None
    _last_run = now
    try:
        stats = cleanup_caches(now=now, **kwargs)
        if (
            stats["indexes_removed"]
            or stats["pdfs_removed"]
            or stats["text_files_removed"]
            or stats["price_files_removed"]
        ):
            logger.info(
                "Cache cleanup: removed %d index(es), %d PDF(s), %d text file(s), "
                "%d price file(s), freed %.1f MB",
                len(stats["indexes_removed"]),
                stats["pdfs_removed"],
                stats["text_files_removed"],
                stats["price_files_removed"],
                stats["bytes_freed"] / (1024 * 1024),
            )
        return stats
    except Exception:
        logger.debug("cache cleanup failed", exc_info=True)
        return None
