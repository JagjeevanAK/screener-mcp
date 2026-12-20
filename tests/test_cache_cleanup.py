"""Offline tests for automatic document-cache retention (no chromadb needed)."""

import hashlib
import json
import os
import time
from datetime import datetime, timezone

import pytest

from screener_mcp.core import cache_cleanup
from screener_mcp.core.cache_cleanup import cleanup_caches, maybe_cleanup_caches


class FakeStore:
    def __init__(self, collections):
        self.collections = set(collections)
        self.deleted = []

    def list_collections(self, prefix=""):
        return sorted(c for c in self.collections if c.startswith(prefix))

    def delete_collection(self, name):
        self.deleted.append(name)
        self.collections.discard(name)


def _pdf_name(url: str) -> str:
    return hashlib.md5(url.encode(), usedforsecurity=False).hexdigest() + ".pdf"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _manifest(tmp_path, entries):
    path = tmp_path / "index_manifest.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


def test_stale_index_and_orphan_are_evicted_fresh_kept(tmp_path):
    now = time.time()
    stale_url = "https://x/stale.pdf"
    fresh_url = "https://x/fresh.pdf"
    manifest_path = _manifest(tmp_path, {
        "OLD_2024_annual": {"source_url": stale_url, "last_indexed_at": _iso(now - 30 * 86400)},
        "NEW_2026_annual": {"source_url": fresh_url, "last_indexed_at": _iso(now - 3600)},
    })
    pdf_dir = tmp_path / "pdf_cache"
    pdf_dir.mkdir()
    stale_pdf = pdf_dir / _pdf_name(stale_url)
    fresh_pdf = pdf_dir / _pdf_name(fresh_url)
    stale_pdf.write_bytes(b"old report")
    fresh_pdf.write_bytes(b"new report")
    # Make the stale PDF look old too so mtime-based eviction agrees with manifest age.
    old_mtime = now - 30 * 86400
    os.utime(stale_pdf, (old_mtime, old_mtime))

    store = FakeStore({"OLD_2024_annual", "NEW_2026_annual", "ORPHAN_2022_annual"})
    stats = cleanup_caches(
        pdf_dir=pdf_dir,
        manifest_path=manifest_path,
        price_dir=tmp_path / "price_cache",
        store=store,
        now=now,
        ttl_days=7,
        max_mb=0,
    )

    assert stats["collections_removed"] == ["OLD_2024_annual", "ORPHAN_2022_annual"]
    assert store.collections == {"NEW_2026_annual"}
    assert not stale_pdf.exists() and fresh_pdf.exists()
    assert stats["pdfs_removed"] == 1
    remaining = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert set(remaining) == {"NEW_2026_annual"}


def test_pdf_cache_size_cap_evicts_oldest_first(tmp_path):
    now = time.time()
    manifest_path = _manifest(tmp_path, {})
    pdf_dir = tmp_path / "pdf_cache"
    pdf_dir.mkdir()
    files = []
    for i in range(3):
        f = pdf_dir / f"{i}.pdf"
        f.write_bytes(b"x" * 400)  # 3 files = 1200 bytes
        os.utime(f, (now - (3 - i) * 60, now - (3 - i) * 60))
        files.append(f)

    # Cap at ~800 bytes worth of MB: 0.0008 MB ≈ 838 bytes → one file must go.
    stats = cleanup_caches(
        pdf_dir=pdf_dir,
        manifest_path=manifest_path,
        price_dir=tmp_path / "price_cache",
        store=FakeStore(set()),
        now=now,
        ttl_days=7,
        max_mb=0.0008,
    )
    assert stats["pdfs_removed"] == 1
    assert not files[0].exists()  # oldest evicted
    assert files[1].exists() and files[2].exists()


def test_stale_price_cache_files_cleaned(tmp_path):
    now = time.time()
    price_dir = tmp_path / "price_cache"
    price_dir.mkdir()
    old = price_dir / "1.json"
    fresh = price_dir / "2.json"
    old.write_text("{}", encoding="utf-8")
    fresh.write_text("{}", encoding="utf-8")
    os.utime(old, (now - 30 * 86400, now - 30 * 86400))

    stats = cleanup_caches(
        pdf_dir=tmp_path / "pdf_cache",
        manifest_path=_manifest(tmp_path, {}),
        price_dir=price_dir,
        store=FakeStore(set()),
        now=now,
        ttl_days=7,
    )
    assert stats["price_files_removed"] == 1
    assert not old.exists() and fresh.exists()


def test_ttl_zero_disables_age_eviction(tmp_path):
    now = time.time()
    url = "https://x/old.pdf"
    manifest_path = _manifest(tmp_path, {
        "OLD_2024_annual": {"source_url": url, "last_indexed_at": _iso(now - 365 * 86400)},
    })
    pdf_dir = tmp_path / "pdf_cache"
    pdf_dir.mkdir()
    pdf = pdf_dir / _pdf_name(url)
    pdf.write_bytes(b"old")
    os.utime(pdf, (now - 365 * 86400, now - 365 * 86400))

    store = FakeStore({"OLD_2024_annual"})
    stats = cleanup_caches(
        pdf_dir=pdf_dir,
        manifest_path=manifest_path,
        price_dir=tmp_path / "price_cache",
        store=store,
        now=now,
        ttl_days=0,
    )
    assert stats["collections_removed"] == []
    assert pdf.exists()


def test_maybe_cleanup_throttles_disables_and_swallows_errors(tmp_path, monkeypatch):
    calls = []

    def fake_cleanup(**kwargs):
        calls.append(kwargs)
        return {"collections_removed": [], "pdfs_removed": 0, "price_files_removed": 0, "bytes_freed": 0}

    monkeypatch.setattr(cache_cleanup, "cleanup_caches", fake_cleanup)
    monkeypatch.setattr(cache_cleanup, "_last_run", 0.0)
    monkeypatch.delenv("SCREENER_CACHE_CLEANUP", raising=False)
    monkeypatch.delenv("SCREENER_CACHE_CLEANUP_INTERVAL_MIN", raising=False)

    assert maybe_cleanup_caches() is not None
    assert maybe_cleanup_caches() is None  # throttled within the interval
    assert len(calls) == 1

    monkeypatch.setenv("SCREENER_CACHE_CLEANUP", "0")
    monkeypatch.setattr(cache_cleanup, "_last_run", 0.0)
    assert maybe_cleanup_caches() is None
    assert len(calls) == 1

    def boom(**kwargs):
        raise RuntimeError("disk on fire")

    monkeypatch.setenv("SCREENER_CACHE_CLEANUP", "1")
    monkeypatch.setattr(cache_cleanup, "cleanup_caches", boom)
    monkeypatch.setattr(cache_cleanup, "_last_run", 0.0)
    assert maybe_cleanup_caches() is None  # never raises


@pytest.mark.parametrize("bad", ["", "abc"])
def test_invalid_env_values_fall_back_to_defaults(monkeypatch, bad):
    monkeypatch.setenv("SCREENER_CACHE_TTL_DAYS", bad)
    assert cache_cleanup._ttl_days() == cache_cleanup._DEFAULT_TTL_DAYS
