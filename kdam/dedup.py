"""Visual duplicate & near-duplicate image detection for kde-avatar-manager (kdam).

3-stage hybrid pipeline designed for 100k+ image collections:
  1. Exact match     — file size + BLAKE2b byte digest (O(N)).
  2. Candidate index — multi-view 64-bit dHash + pHash (full, horizontal flip,
                       center/side/vertical crops) stored in SQLite WAL
                       (~/.kde-avatar-manager/dedup.db) and queried via
                       Multi-Index Hashing (MIH) + vectorized NumPy popcount.
  3. Geometric proof — OpenCV ORB + RANSAC (estimateAffinePartial2D) and
                       aligned-overlap normalized cross-correlation (NCC +
                       gradient correlation) so side-cropped, resized,
                       re-encoded, and flipped copies match while different
                       photos of the same person do NOT.
"""

from __future__ import annotations

import ctypes
import glob as _glob
import hashlib
import math
import os
import shutil
import sqlite3
import subprocess
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from . import config as _cfg_mod
from . import scanner
from .config import Config, ensure_dirs
from .db import ImageDB

cv2: Any
try:
    import cv2 as _cv2

    cv2 = _cv2
    _HAS_CV2 = True
except ImportError:  # pragma: no cover - pure NumPy/Pillow fallback
    cv2 = None
    _HAS_CV2 = False


# ── Constants & Presets ───────────────────────────────────────────────────────

NUM_VIEWS = 10
# Views stored per image (each has a 64-bit dhash and 64-bit phash -> 20 uint64s):
#   0: full
#   1: flip (horizontal mirror)
#   2: center80
#   3: center65
#   4: h_center75 (horizontal side-crop resilience, full height)
#   5: v_center75 (vertical crop resilience, full width)
#   6: left80
#   7: right80
#   8: top80
#   9: bottom80
VIEW_NAMES = (
    "full",
    "flip",
    "center80",
    "center65",
    "h_center75",
    "v_center75",
    "left80",
    "right80",
    "top80",
    "bottom80",
)

# Popcount LUT for fast uint8 -> bit count in NumPy
_POPCNT_LUT = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)

# 2D DCT basis matrix for 32x32 -> 8x8 pHash (precomputed once)
_DCT_K = np.arange(32, dtype=np.float32)[:, None]
_DCT_N = np.arange(32, dtype=np.float32)[None, :]
_DCT_M = np.cos(np.pi * (2.0 * _DCT_N + 1.0) * _DCT_K / 64.0).astype(np.float32)
_DCT_M[0, :] *= 1.0 / math.sqrt(32.0)
_DCT_M[1:, :] *= math.sqrt(2.0 / 32.0)
_DCT_M_T = _DCT_M.T


@dataclass(frozen=True)
class ThresholdPreset:
    """Verification thresholds per sensitivity mode."""

    name: str
    max_dhash_full: int
    max_phash_full: int
    max_sum_full: int
    max_dhash_crop: int
    max_phash_crop: int
    max_sum_crop: int
    min_inliers: int
    min_overlap_ratio: float
    min_ncc_orb: float
    min_grad_orb: float
    min_tile_ncc: float
    min_p25_tile_ncc: float
    min_ncc_template: float
    min_grad_template: float


PRESETS: dict[str, ThresholdPreset] = {
    "strict": ThresholdPreset(
        name="strict",
        max_dhash_full=14,
        max_phash_full=14,
        max_sum_full=24,
        max_dhash_crop=16,
        max_phash_crop=16,
        max_sum_crop=28,
        min_inliers=14,
        min_overlap_ratio=0.55,
        min_ncc_orb=0.88,
        min_grad_orb=0.60,
        min_tile_ncc=0.65,
        min_p25_tile_ncc=0.84,
        min_ncc_template=0.92,
        min_grad_template=0.72,
    ),
    "balanced": ThresholdPreset(
        name="balanced",
        max_dhash_full=18,
        max_phash_full=18,
        max_sum_full=32,
        max_dhash_crop=22,
        max_phash_crop=20,
        max_sum_crop=38,
        min_inliers=10,
        min_overlap_ratio=0.45,
        min_ncc_orb=0.84,
        min_grad_orb=0.52,
        min_tile_ncc=0.55,
        min_p25_tile_ncc=0.78,
        min_ncc_template=0.88,
        min_grad_template=0.65,
    ),
    "relaxed": ThresholdPreset(
        name="relaxed",
        max_dhash_full=22,
        max_phash_full=22,
        max_sum_full=40,
        max_dhash_crop=24,
        max_phash_crop=24,
        max_sum_crop=44,
        min_inliers=8,
        min_overlap_ratio=0.35,
        min_ncc_orb=0.76,
        min_grad_orb=0.45,
        min_tile_ncc=0.40,
        min_p25_tile_ncc=0.70,
        min_ncc_template=0.84,
        min_grad_template=0.58,
    ),
}


# ── Data Models ───────────────────────────────────────────────────────────────


@dataclass
class ImageFingerprint:
    path: str
    file_size: int
    mtime_ns: int
    content_hash: str
    width: int
    height: int
    dhashes: np.ndarray  # shape (8,), dtype uint64
    phashes: np.ndarray  # shape (8,), dtype uint64

    def to_blob(self) -> bytes:
        packed = np.empty(NUM_VIEWS * 2, dtype="<u8")
        packed[0::2] = self.dhashes
        packed[1::2] = self.phashes
        return packed.tobytes()

    @staticmethod
    def from_blob(blob: bytes) -> tuple[np.ndarray, np.ndarray]:
        arr = np.frombuffer(blob, dtype="<u8").astype(np.uint64, copy=False)
        return arr[0::2].copy(), arr[1::2].copy()


@dataclass
class MatchDetail:
    path_a: str
    path_b: str
    kind: str  # "exact" | "near" | "cropped" | "flipped" | "flipped-cropped"
    confidence: float  # 0.0..1.0
    inliers: int
    ncc: float
    hash_distance: int


@dataclass
class DuplicateGroup:
    group_id: int
    kind: str  # highest-severity kind or summary ("exact", "visual", "mixed")
    confidence: float
    members: list[ImageFingerprint]
    edges: list[MatchDetail]


@dataclass
class DedupScanResult:
    scanned_count: int
    newly_indexed: int
    skipped_unreadable: int
    ignored_edges_skipped: int
    groups: list[DuplicateGroup]


# ── Hashing Primitives ────────────────────────────────────────────────────────


def _compute_file_blake2b(path: Path) -> str:
    h = hashlib.blake2b(digest_size=24)
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _load_gray_and_dims(path: Path) -> tuple[np.ndarray, int, int] | None:
    """Decode image to RGB->grayscale uint8 array and return (gray, orig_w, orig_h)."""
    if _HAS_CV2:
        try:
            raw_bytes = np.fromfile(str(path), dtype=np.uint8)
            img = cv2.imdecode(raw_bytes, cv2.IMREAD_COLOR)
            if img is not None and img.size > 0:
                h, w = img.shape[:2]
                # Cap decoded working image to 512 px max side for fast hashing
                max_side = max(w, h)
                if max_side > 512:
                    scale = 512.0 / max_side
                    img = cv2.resize(
                        img,
                        (max(1, int(w * scale)), max(1, int(h * scale))),
                        interpolation=cv2.INTER_AREA,
                    )
                gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
                return gray, int(w), int(h)
        except Exception:
            pass

    try:
        with Image.open(path) as pil_img:
            w, h = pil_img.size
            max_side = max(w, h)
            if max_side > 512:
                scale = 512.0 / max_side
                pil_resized = pil_img.convert("L").resize(
                    (max(1, int(w * scale)), max(1, int(h * scale))),
                    Image.Resampling.BILINEAR,
                )
            else:
                pil_resized = pil_img.convert("L")
            gray = np.asarray(pil_resized, dtype=np.uint8)
            return gray, int(w), int(h)
    except Exception:
        return None


def _resize_gray(gray: np.ndarray, width: int, height: int) -> np.ndarray:
    if _HAS_CV2:
        interp = cv2.INTER_AREA if (gray.shape[1] >= width and gray.shape[0] >= height) else cv2.INTER_LINEAR
        res = cv2.resize(gray, (width, height), interpolation=interp)
        return np.asarray(res, dtype=np.uint8)
    pil = Image.fromarray(gray).resize((width, height), Image.Resampling.BILINEAR)
    return np.asarray(pil, dtype=np.uint8)


def _pack_64_bits(bits: np.ndarray) -> int:
    """Pack a boolean array of length 64 into a Python int (uint64)."""
    packed = np.packbits(bits.astype(np.uint8), bitorder="big").tobytes()
    return int.from_bytes(packed, byteorder="big", signed=False)


def _dhash_64(gray: np.ndarray) -> int:
    small = _resize_gray(gray, 9, 8)
    diff = small[:, 1:] > small[:, :-1]
    return _pack_64_bits(diff.ravel())


def _phash_64(gray: np.ndarray) -> int:
    small = _resize_gray(gray, 32, 32).astype(np.float32)
    dct = _DCT_M @ small @ _DCT_M_T
    low = dct[:8, :8].ravel()
    # Exclude DC term [0] when computing median so uniform brightness shifts cancel
    med = float(np.median(low[1:]))
    bits = low > med
    return _pack_64_bits(bits)


def _extract_views(gray: np.ndarray) -> list[np.ndarray]:
    h, w = gray.shape[:2]

    def _crop_frac(x0: float, y0: float, x1: float, y1: float) -> np.ndarray:
        ix0 = max(0, min(w - 1, int(round(w * x0))))
        iy0 = max(0, min(h - 1, int(round(h * y0))))
        ix1 = max(ix0 + 1, min(w, int(round(w * x1))))
        iy1 = max(iy0 + 1, min(h, int(round(h * y1))))
        return gray[iy0:iy1, ix0:ix1]

    return [
        gray,  # 0: full
        np.ascontiguousarray(gray[:, ::-1]),  # 1: flip (horizontal mirror)
        _crop_frac(0.10, 0.10, 0.90, 0.90),  # 2: center80
        _crop_frac(0.175, 0.175, 0.825, 0.825),  # 3: center65
        _crop_frac(0.125, 0.0, 0.875, 1.0),  # 4: h_center75 (side-cropped, full height)
        _crop_frac(0.0, 0.125, 1.0, 0.875),  # 5: v_center75 (top/bottom cropped, full width)
        _crop_frac(0.0, 0.0, 0.80, 1.0),  # 6: left80
        _crop_frac(0.20, 0.0, 1.0, 1.0),  # 7: right80
        _crop_frac(0.0, 0.0, 1.0, 0.80),  # 8: top80
        _crop_frac(0.0, 0.20, 1.0, 1.0),  # 9: bottom80
    ]


def compute_fingerprint(path_str: str) -> ImageFingerprint | None:
    """Compute exact digest and 8-view dHash/pHash fingerprint for an image file."""
    p = Path(path_str)
    try:
        st = p.stat()
    except OSError:
        return None
    if not p.is_file():
        return None

    decoded = _load_gray_and_dims(p)
    if decoded is None:
        return None
    gray, w, h = decoded

    try:
        digest = _compute_file_blake2b(p)
    except OSError:
        return None

    views = _extract_views(gray)
    dhashes = np.array([_dhash_64(v) for v in views], dtype=np.uint64)
    phashes = np.array([_phash_64(v) for v in views], dtype=np.uint64)

    return ImageFingerprint(
        path=str(p.resolve()),
        file_size=int(st.st_size),
        mtime_ns=int(st.st_mtime_ns),
        content_hash=digest,
        width=w,
        height=h,
        dhashes=dhashes,
        phashes=phashes,
    )


# ── SQLite Index & Ignore-Pair Store ──────────────────────────────────────────


def _canonical_pair(path_a: str, path_b: str) -> tuple[str, str]:
    a = str(Path(path_a).expanduser().resolve())
    b = str(Path(path_b).expanduser().resolve())
    return (a, b) if a <= b else (b, a)


class DedupDB:
    """SQLite-backed fingerprint cache and ignored-pair registry."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or _cfg_mod.DEDUP_DB_FILE
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self) -> None:
        if not self.db_path.parent.exists():
            ensure_dirs()
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS fingerprints (
                    path TEXT PRIMARY KEY,
                    file_size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    hashes BLOB NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ignored_pairs (
                    path_a TEXT NOT NULL,
                    path_b TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (path_a, path_b)
                )
                """
            )

    def get_cached(self, paths: list[str]) -> dict[str, ImageFingerprint]:
        """Load cached fingerprints for *paths* in chunks."""
        if not paths:
            return {}
        out: dict[str, ImageFingerprint] = {}
        chunk_size = 900
        with self._connect() as conn:
            for i in range(0, len(paths), chunk_size):
                chunk = paths[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT path, file_size, mtime_ns, content_hash, width, height, hashes "
                    f"FROM fingerprints WHERE path IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    p, fsz, mns, chash, w, h, blob = row
                    if len(blob) != NUM_VIEWS * 16:
                        continue
                    dh, ph = ImageFingerprint.from_blob(blob)
                    out[p] = ImageFingerprint(
                        path=p,
                        file_size=int(fsz),
                        mtime_ns=int(mns),
                        content_hash=str(chash),
                        width=int(w),
                        height=int(h),
                        dhashes=dh,
                        phashes=ph,
                    )
        return out

    def get_all_cached(self) -> list[ImageFingerprint]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT path, file_size, mtime_ns, content_hash, width, height, hashes FROM fingerprints"
            ).fetchall()
        out: list[ImageFingerprint] = []
        for p, fsz, mns, chash, w, h, blob in rows:
            if len(blob) != NUM_VIEWS * 16:
                continue
            dh, ph = ImageFingerprint.from_blob(blob)
            out.append(
                ImageFingerprint(
                    path=p,
                    file_size=int(fsz),
                    mtime_ns=int(mns),
                    content_hash=str(chash),
                    width=int(w),
                    height=int(h),
                    dhashes=dh,
                    phashes=ph,
                )
            )
        return out

    def upsert_many(self, fps: list[ImageFingerprint]) -> None:
        if not fps:
            return
        now = datetime.now().isoformat()
        rows = [
            (
                fp.path,
                fp.file_size,
                fp.mtime_ns,
                fp.content_hash,
                fp.width,
                fp.height,
                fp.to_blob(),
                now,
            )
            for fp in fps
        ]
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO fingerprints
                    (path, file_size, mtime_ns, content_hash, width, height, hashes, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    file_size=excluded.file_size,
                    mtime_ns=excluded.mtime_ns,
                    content_hash=excluded.content_hash,
                    width=excluded.width,
                    height=excluded.height,
                    hashes=excluded.hashes,
                    updated_at=excluded.updated_at
                """,
                rows,
            )

    def remove_paths(self, paths: list[str]) -> int:
        """Delete fingerprints and ignored pairs referencing any path in *paths*."""
        if not paths:
            return 0
        resolved = [str(Path(p).expanduser().resolve()) for p in paths]
        removed = 0
        chunk_size = 450
        with self._connect() as conn:
            for i in range(0, len(resolved), chunk_size):
                chunk = resolved[i : i + chunk_size]
                ph = ",".join("?" for _ in chunk)
                cur = conn.execute(f"DELETE FROM fingerprints WHERE path IN ({ph})", chunk)
                removed += cur.rowcount
                conn.execute(
                    f"DELETE FROM ignored_pairs WHERE path_a IN ({ph}) OR path_b IN ({ph})",
                    chunk + chunk,
                )
        return removed

    def migrate_path(self, old_path: str, new_path: str) -> None:
        """Move fingerprint and ignored-pair records from *old_path* to *new_path*."""
        old_r = str(Path(old_path).expanduser().resolve())
        new_r = str(Path(new_path).expanduser().resolve())
        if old_r == new_r:
            return
        with self._connect() as conn:
            row = conn.execute(
                "SELECT file_size, mtime_ns, content_hash, width, height, hashes, updated_at "
                "FROM fingerprints WHERE path = ?",
                (old_r,),
            ).fetchone()
            if row is not None:
                conn.execute("DELETE FROM fingerprints WHERE path = ?", (old_r,))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO fingerprints
                        (path, file_size, mtime_ns, content_hash, width, height, hashes, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (new_r, *row),
                )

            # Update ignored pairs referencing old_r while preserving canonical (a <= b) ordering
            pairs = conn.execute(
                "SELECT path_a, path_b, created_at FROM ignored_pairs WHERE path_a = ? OR path_b = ?",
                (old_r, old_r),
            ).fetchall()
            if pairs:
                conn.execute(
                    "DELETE FROM ignored_pairs WHERE path_a = ? OR path_b = ?",
                    (old_r, old_r),
                )
                for pa, pb, created_at in pairs:
                    other = pb if pa == old_r else pa
                    if other == new_r:
                        continue
                    na, nb = _canonical_pair(new_r, other)
                    conn.execute(
                        "INSERT OR IGNORE INTO ignored_pairs (path_a, path_b, created_at) VALUES (?, ?, ?)",
                        (na, nb, created_at),
                    )

    def prune_missing(self) -> int:
        """Remove cached entries and ignore pairs whose files no longer exist on disk."""
        with self._connect() as conn:
            fp_paths = [r[0] for r in conn.execute("SELECT path FROM fingerprints").fetchall()]
            pair_rows = conn.execute("SELECT path_a, path_b FROM ignored_pairs").fetchall()

        missing_fps = [p for p in fp_paths if not Path(p).exists()]
        removed = self.remove_paths(missing_fps)

        stale_pairs = [(a, b) for a, b in pair_rows if (not Path(a).exists()) or (not Path(b).exists())]
        if stale_pairs:
            with self._connect() as conn:
                conn.executemany(
                    "DELETE FROM ignored_pairs WHERE path_a = ? AND path_b = ?",
                    stale_pairs,
                )
        return removed

    # ── Ignored Pairs ─────────────────────────────────────────────────────────

    def ignore_pair(self, path_a: str, path_b: str) -> tuple[str, str]:
        a, b = _canonical_pair(path_a, path_b)
        if a == b:
            raise ValueError("Cannot ignore an image with itself.")
        now = datetime.now().isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO ignored_pairs (path_a, path_b, created_at) VALUES (?, ?, ?)",
                (a, b, now),
            )
        return a, b

    def unignore_pair(self, path_a: str, path_b: str) -> bool:
        a, b = _canonical_pair(path_a, path_b)
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM ignored_pairs WHERE path_a = ? AND path_b = ?",
                (a, b),
            )
            return cur.rowcount > 0

    def list_ignored(self) -> list[tuple[str, str, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT path_a, path_b, created_at FROM ignored_pairs ORDER BY created_at DESC"
            ).fetchall()
        return [(str(a), str(b), str(c)) for a, b, c in rows]

    def ignored_set(self) -> set[tuple[str, str]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT path_a, path_b FROM ignored_pairs").fetchall()
        return {(str(a), str(b)) for a, b in rows}

    def export_ignored_pairs(self) -> list[dict[str, str]]:
        return [{"path_a": a, "path_b": b, "created_at": c} for a, b, c in self.list_ignored()]

    def import_ignored_pairs(
        self,
        records: list[dict[str, str]],
        old_home: str = "",
        new_home: str = "",
    ) -> int:
        if not records:
            return 0
        imported = 0
        with self._connect() as conn:
            for rec in records:
                pa = str(rec.get("path_a", ""))
                pb = str(rec.get("path_b", ""))
                if not pa or not pb:
                    continue
                if old_home and new_home:
                    if pa.startswith(old_home):
                        pa = pa.replace(old_home, new_home, 1)
                    if pb.startswith(old_home):
                        pb = pb.replace(old_home, new_home, 1)
                ca, cb = _canonical_pair(pa, pb)
                if ca == cb:
                    continue
                created = str(rec.get("created_at") or datetime.now().isoformat())
                cur = conn.execute(
                    "INSERT OR IGNORE INTO ignored_pairs (path_a, path_b, created_at) VALUES (?, ?, ?)",
                    (ca, cb, created),
                )
                imported += cur.rowcount
        return imported

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            fp_count = conn.execute("SELECT COUNT(*) FROM fingerprints").fetchone()[0]
            exact_groups = conn.execute(
                "SELECT COUNT(*) FROM ("
                "SELECT content_hash FROM fingerprints GROUP BY content_hash HAVING COUNT(*) > 1"
                ")"
            ).fetchone()[0]
            ignored_count = conn.execute("SELECT COUNT(*) FROM ignored_pairs").fetchone()[0]
        db_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        return {
            "db_path": str(self.db_path),
            "indexed_images": int(fp_count),
            "cached_exact_groups": int(exact_groups),
            "ignored_pairs": int(ignored_count),
            "db_bytes": int(db_bytes),
        }


# ── Target Discovery (Depth + Overlap Safe) ───────────────────────────────────


def _walk_dir_depth(root: Path, max_depth: int | None) -> list[Path]:
    """Walk *root* up to *max_depth* levels (1 = direct children only, None = unlimited)."""
    images: list[Path] = []
    if not root.exists() or not root.is_dir():
        return images

    root_resolved = root.resolve()
    root_depth = len(root_resolved.parts)

    for dirpath, dirnames, filenames in os.walk(
        str(root_resolved), followlinks=False, onerror=lambda _: None
    ):
        cur_path = Path(dirpath)
        cur_level = len(cur_path.parts) - root_depth + 1  # root itself is level 1
        if max_depth is not None and cur_level >= max_depth:
            dirnames[:] = []  # stop descending further
        else:
            dirnames.sort()
        for fname in sorted(filenames):
            fpath = (cur_path / fname).resolve()
            if fpath.suffix.lower() in scanner.SUPPORTED_EXTENSIONS and fpath.is_file():
                images.append(fpath)
    return images


def parse_depth(depth_str: str | int | None) -> int | None:
    """Parse --depth value ('all', '0', or positive integer >= 1)."""
    if depth_str is None:
        return None
    if isinstance(depth_str, int):
        return None if depth_str <= 0 else depth_str
    s = str(depth_str).strip().lower()
    if s in ("all", "inf", "unlimited", "0", "-1"):
        return None
    val = int(s)
    if val < 1:
        return None
    return val


def collect_target_files(
    targets: tuple[str, ...] | list[str],
    dirs: tuple[str, ...] | list[str],
    depth: int | None,
    config: Config,
    db: ImageDB,
) -> tuple[list[str], int, bool]:
    """Resolve target files for deduplication without registering external files into kdam.

    Returns:
        (sorted_unique_abs_paths, missing_count, has_external_targets)
    """
    unique: dict[str, None] = {}
    missing_count = 0
    has_external = False

    if not targets and not dirs:
        # Default mode: all images registered in kdam
        for p_str in db.all():
            p = Path(p_str)
            if p.exists() and p.is_file():
                unique[str(p.resolve())] = None
            else:
                missing_count += 1
        return sorted(unique.keys()), missing_count, False

    # Collect directory roots first so nested/parent-child directories are pruned cleanly
    dir_specs: list[tuple[Path, int | None]] = []
    registered_dir_map = {str(Path(d.path).expanduser().resolve()): d for d in config.directories}

    for d_arg in dirs:
        dp = Path(d_arg).expanduser().resolve()
        if not dp.exists() or not dp.is_dir():
            raise FileNotFoundError(f"Directory not found: {d_arg}")
        if str(dp) not in registered_dir_map:
            has_external = True
        dir_specs.append((dp, depth))

    for t in targets:
        expanded = str(Path(t).expanduser())
        if any(ch in expanded for ch in ("*", "?", "[")):
            matched = sorted(_glob.glob(expanded, recursive=True))
            for m in matched:
                mp = Path(m).resolve()
                if mp.is_dir():
                    if str(mp) not in registered_dir_map:
                        has_external = True
                    dir_specs.append((mp, depth))
                elif mp.is_file() and mp.suffix.lower() in scanner.SUPPORTED_EXTENSIONS:
                    if not db.has(str(mp)):
                        has_external = True
                    unique[str(mp)] = None
            continue

        tp = Path(expanded)
        if tp.exists():
            rp = tp.resolve()
            if rp.is_dir():
                if str(rp) not in registered_dir_map:
                    has_external = True
                dir_specs.append((rp, depth))
            elif rp.is_file():
                if not db.has(str(rp)):
                    has_external = True
                unique[str(rp)] = None
        else:
            # Try matching registered image filename in ImageDB
            from ._cli_shared import _resolve_image_path

            resolved = _resolve_image_path(t, db, interactive=False)
            if resolved and Path(resolved).exists():
                unique[str(Path(resolved).resolve())] = None
            else:
                missing_count += 1

    # Deduplicate overlapping / parent-child directory specs:
    # Sort shallowest path first (fewer path parts, unlimited depth preferred).
    dir_specs.sort(key=lambda item: (len(item[0].parts), 0 if item[1] is None else 1))
    effective_dirs: list[tuple[Path, int | None]] = []
    for cand_dir, cand_depth in dir_specs:
        covered = False
        for parent_dir, parent_depth in effective_dirs:
            try:
                rel = cand_dir.relative_to(parent_dir)
            except ValueError:
                continue
            # cand_dir is parent_dir or inside parent_dir
            if parent_depth is None:
                covered = True
                break
            rel_levels = len(rel.parts)
            if cand_depth is not None and (rel_levels + cand_depth) <= parent_depth:
                covered = True
                break
        if not covered:
            effective_dirs.append((cand_dir, cand_depth))

    for d_root, d_depth in effective_dirs:
        for img_p in _walk_dir_depth(d_root, d_depth):
            unique[str(img_p)] = None

    return sorted(unique.keys()), missing_count, has_external


# ── Stage 1 & Stage 2: Indexing + MIH Candidate Search ────────────────────────


def _hamming64(a: int, b: int) -> int:
    return (int(a) ^ int(b)).bit_count()


_ACCEL_LIB: ctypes.CDLL | None = None
_ACCEL_TRIED = False


def _load_c_accel() -> ctypes.CDLL | None:
    """Lazily compile and load _dedup_accel.c with gcc -O3 -mpopcnt when available."""
    global _ACCEL_LIB, _ACCEL_TRIED
    if _ACCEL_TRIED:
        return _ACCEL_LIB
    _ACCEL_TRIED = True

    c_src = Path(__file__).with_name("_dedup_accel.c")
    gcc = shutil.which("gcc")
    if not c_src.exists() or not gcc:
        return None

    so_path = _cfg_mod.CONFIG_DIR / "_dedup_accel.so"
    try:
        _cfg_mod.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        need_build = (not so_path.exists()) or (c_src.stat().st_mtime > so_path.stat().st_mtime)
        if need_build:
            cmd = [gcc, "-O3", "-shared", "-fPIC", "-mpopcnt", str(c_src), "-o", str(so_path)]
            res = subprocess.run(cmd, capture_output=True)
            if res.returncode != 0:
                # Retry without -mpopcnt on non-x86 architectures
                res = subprocess.run(
                    [gcc, "-O3", "-shared", "-fPIC", str(c_src), "-o", str(so_path)],
                    capture_output=True,
                )
                if res.returncode != 0:
                    return None
        lib = ctypes.CDLL(str(so_path))
        lib.mih_scan_band.restype = ctypes.c_int
        lib.mih_scan_band.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_int32,
        ]
        _ACCEL_LIB = lib
    except Exception:
        _ACCEL_LIB = None
    return _ACCEL_LIB


ProgressCallback = Callable[[str, int, int, str], None]


def _emit_progress(
    cb: ProgressCallback | None,
    stage: str,
    completed: int,
    total: int,
    detail: str = "",
) -> None:
    if cb is not None:
        cb(stage, completed, total, detail)


def _find_visual_candidates(
    fps: list[ImageFingerprint],
    preset: ThresholdPreset,
    ignored: set[tuple[str, str]],
    progress_cb: ProgressCallback | None = None,
) -> dict[tuple[int, int], tuple[int, bool]]:
    """Return candidate index pairs (i, j) -> (best_hash_dist, flipped_hint)."""
    n = len(fps)
    if n < 2:
        return {}

    d_mat = np.stack([fp.dhashes for fp in fps], axis=0)  # (N, 8) uint64
    p_mat = np.stack([fp.phashes for fp in fps], axis=0)  # (N, 8) uint64

    candidates: dict[tuple[int, int], tuple[int, bool]] = {}

    def _consider(i: int, j: int, dist: int, flipped: bool) -> None:
        if i == j:
            return
        u, v = (i, j) if i < j else (j, i)
        if (fps[u].path, fps[v].path) in ignored:
            return
        if fps[u].content_hash == fps[v].content_hash:
            return
        prev = candidates.get((u, v))
        if prev is None or dist < prev[0]:
            candidates[(u, v)] = (dist, flipped)

    if n <= 3500:
        # Fast vectorized batch scan for small/medium sets: 100% recall across full/flip/crop views
        step = max(1, n // 25)
        _emit_progress(progress_cb, "candidates", 0, n, "0 candidates")
        for q_idx in range(n):
            rem = n - q_idx - 1
            if rem <= 0:
                break
            d_sub = d_mat[q_idx + 1 :]  # (rem, 8)
            p_sub = p_mat[q_idx + 1 :]  # (rem, 8)

            for q_view, is_flip in ((0, False), (1, True)):
                qd = d_mat[q_idx, q_view]
                qp = p_mat[q_idx, q_view]
                dx = np.bitwise_xor(d_sub, qd).view(np.uint8).reshape(rem, NUM_VIEWS, 8)
                px = np.bitwise_xor(p_sub, qp).view(np.uint8).reshape(rem, NUM_VIEWS, 8)
                dd = _POPCNT_LUT[dx].sum(axis=2)  # (rem, NUM_VIEWS)
                dp = _POPCNT_LUT[px].sum(axis=2)  # (rem, NUM_VIEWS)
                dsum = dd + dp

                mask_full = (
                    (dd[:, :2] <= preset.max_dhash_full)
                    & (dp[:, :2] <= preset.max_phash_full)
                    & (dsum[:, :2] <= preset.max_sum_full)
                )
                mask_crop = (
                    (dd[:, 2:] <= preset.max_dhash_crop)
                    & (dp[:, 2:] <= preset.max_phash_crop)
                    & (dsum[:, 2:] <= preset.max_sum_crop)
                )

                hit_full = np.nonzero(mask_full.any(axis=1))[0]
                for offset in hit_full:
                    j = q_idx + 1 + int(offset)
                    best_d = int(dsum[offset, :2][mask_full[offset]].min())
                    _consider(q_idx, j, best_d, is_flip)

                hit_crop = np.nonzero(mask_crop.any(axis=1))[0]
                for offset in hit_crop:
                    j = q_idx + 1 + int(offset)
                    best_d = int(dsum[offset, 2:][mask_crop[offset]].min())
                    _consider(q_idx, j, best_d, is_flip)

            # Symmetric: q is the larger uncropped image and j is the crop (q.views 2..7 vs j.view 0/1)
            for q_view in range(2, NUM_VIEWS):
                qd = d_mat[q_idx, q_view]
                qp = p_mat[q_idx, q_view]
                dx = np.bitwise_xor(d_sub[:, :2], qd).view(np.uint8).reshape(rem, 2, 8)
                px = np.bitwise_xor(p_sub[:, :2], qp).view(np.uint8).reshape(rem, 2, 8)
                dd = _POPCNT_LUT[dx].sum(axis=2)
                dp = _POPCNT_LUT[px].sum(axis=2)
                dsum = dd + dp
                mask = (
                    (dd <= preset.max_dhash_crop)
                    & (dp <= preset.max_phash_crop)
                    & (dsum <= preset.max_sum_crop)
                )
                hits = np.nonzero(mask.any(axis=1))[0]
                for offset in hits:
                    j = q_idx + 1 + int(offset)
                    for jv in (0, 1):
                        if mask[offset, jv]:
                            _consider(q_idx, j, int(dsum[offset, jv]), jv == 1)

            if (q_idx + 1) % step == 0:
                _emit_progress(progress_cb, "candidates", q_idx + 1, n, f"{len(candidates)} candidates")

        _emit_progress(progress_cb, "candidates", n, n, f"{len(candidates)} candidates")
        return candidates

    # Large-scale path (N > 3500, scales to 100k–500k+):
    # NumPy argsort + searchsorted over 5x12-bit bands on BOTH dHash and pHash (10 bands total),
    # evaluated via C POPCNT accelerator (or pure NumPy fallback).
    d_flat = np.ascontiguousarray(d_mat.ravel(), dtype=np.uint64)
    p_flat = np.ascontiguousarray(p_mat.ravel(), dtype=np.uint64)
    img_ids = np.ascontiguousarray(np.repeat(np.arange(n, dtype=np.int32), NUM_VIEWS))
    view_ids = np.ascontiguousarray(np.tile(np.arange(NUM_VIEWS, dtype=np.uint8), n))
    q_d = d_mat[:, :2].ravel()
    q_p = p_mat[:, :2].ravel()
    n_queries = int(len(q_d))
    max_bucket = max(512, n // 15)
    band_shifts = (0, 12, 24, 36, 48)
    total_bands = len(band_shifts) * 2
    band_done = 0
    _emit_progress(progress_cb, "candidates", 0, total_bands, "MIH bands")

    c_lib = _load_c_accel()
    if c_lib is not None:
        max_out = max(100_000, n * 4)
        out_u = np.empty(max_out, dtype=np.int32)
        out_v = np.empty(max_out, dtype=np.int32)
        out_dist = np.empty(max_out, dtype=np.int32)
        out_flip = np.empty(max_out, dtype=np.uint8)

        for mat, qv in ((d_flat, q_d), (p_flat, q_p)):
            for shift_int in band_shifts:
                shift = np.uint64(shift_int)
                keys = ((mat >> shift) & np.uint64(0xFFF)).astype(np.uint16)
                order = np.ascontiguousarray(np.argsort(keys, kind="mergesort"), dtype=np.int32)
                skeys = keys[order]
                qkeys = ((qv >> shift) & np.uint64(0xFFF)).astype(np.uint16)
                lo = np.ascontiguousarray(np.searchsorted(skeys, qkeys, side="left"), dtype=np.int32)
                hi = np.ascontiguousarray(np.searchsorted(skeys, qkeys, side="right"), dtype=np.int32)

                cnt = c_lib.mih_scan_band(
                    d_flat.ctypes.data,
                    p_flat.ctypes.data,
                    img_ids.ctypes.data,
                    view_ids.ctypes.data,
                    order.ctypes.data,
                    lo.ctypes.data,
                    hi.ctypes.data,
                    n_queries,
                    NUM_VIEWS,
                    max_bucket,
                    preset.max_dhash_full,
                    preset.max_phash_full,
                    preset.max_sum_full,
                    preset.max_dhash_crop,
                    preset.max_phash_crop,
                    preset.max_sum_crop,
                    out_u.ctypes.data,
                    out_v.ctypes.data,
                    out_dist.ctypes.data,
                    out_flip.ctypes.data,
                    max_out,
                )
                for k in range(cnt):
                    _consider(int(out_u[k]), int(out_v[k]), int(out_dist[k]), bool(out_flip[k]))
                band_done += 1
                _emit_progress(
                    progress_cb, "candidates", band_done, total_bands, f"{len(candidates)} candidates"
                )
        return candidates

    # Pure NumPy fallback when gcc is unavailable
    for mat, qv in ((d_flat, q_d), (p_flat, q_p)):
        for shift_int in band_shifts:
            shift = np.uint64(shift_int)
            keys = ((mat >> shift) & np.uint64(0xFFF)).astype(np.uint16)
            order_np = np.argsort(keys, kind="mergesort")
            skeys = keys[order_np]
            qkeys = ((qv >> shift) & np.uint64(0xFFF)).astype(np.uint16)
            lo_np = np.searchsorted(skeys, qkeys, side="left")
            hi_np = np.searchsorted(skeys, qkeys, side="right")

            for q in range(n_queries):
                bsize = int(hi_np[q] - lo_np[q])
                if bsize <= 0 or bsize > max_bucket:
                    continue
                qi = q >> 1
                q_view = q & 1
                targets = order_np[lo_np[q] : hi_np[q]]
                ti = img_ids[targets]
                mask_other = ti != qi
                if not mask_other.any():
                    continue
                targets = targets[mask_other]
                ti = ti[mask_other]
                tv = view_ids[targets]

                qd = d_flat[qi * NUM_VIEWS + q_view]
                qp = p_flat[qi * NUM_VIEWS + q_view]
                dx = np.bitwise_xor(d_flat[targets], qd).view(np.uint8).reshape(len(targets), 8)
                px = np.bitwise_xor(p_flat[targets], qp).view(np.uint8).reshape(len(targets), 8)
                dd = _POPCNT_LUT[dx].sum(axis=1)
                dp = _POPCNT_LUT[px].sum(axis=1)
                dsum = dd + dp

                is_crop = tv >= 2
                ok = np.where(
                    is_crop,
                    (dd <= preset.max_dhash_crop)
                    & (dp <= preset.max_phash_crop)
                    & (dsum <= preset.max_sum_crop),
                    (dd <= preset.max_dhash_full)
                    & (dp <= preset.max_phash_full)
                    & (dsum <= preset.max_sum_full),
                )
                for pos in np.nonzero(ok)[0]:
                    _consider(qi, int(ti[pos]), int(dsum[pos]), (q_view == 1) != (int(tv[pos]) == 1))
            band_done += 1
            _emit_progress(progress_cb, "candidates", band_done, total_bands, f"{len(candidates)} candidates")

    return candidates


# ── Stage 3: Geometric Verification (ORB + RANSAC + Aligned-Overlap NCC) ──────


def _gradient_magnitude(gray_f32: np.ndarray) -> np.ndarray:
    gx = np.zeros_like(gray_f32)
    gy = np.zeros_like(gray_f32)
    gx[:, 1:] = gray_f32[:, 1:] - gray_f32[:, :-1]
    gy[1:, :] = gray_f32[1:, :] - gray_f32[:-1, :]
    return np.asarray(np.hypot(gx, gy), dtype=np.float32)


def _masked_ncc(a: np.ndarray, b: np.ndarray, mask: np.ndarray) -> float:
    """Pearson normalized cross-correlation over *mask* boolean pixels."""
    count = int(mask.sum())
    if count < 64:
        return 0.0
    va = a[mask].astype(np.float32)
    vb = b[mask].astype(np.float32)
    va -= va.mean()
    vb -= vb.mean()
    denom = float(np.linalg.norm(va) * np.linalg.norm(vb))
    if denom < 1e-6:
        return 0.0
    return float(np.dot(va, vb) / denom)


def _verify_with_cv2_orb(
    gray_a: np.ndarray,
    gray_b: np.ndarray,
    preset: ThresholdPreset,
) -> tuple[bool, int, float]:
    """Run ORB + RANSAC affine partial 2D + warped overlap NCC & gradient check."""
    assert _HAS_CV2
    orb = cv2.ORB_create(nfeatures=700, fastThreshold=10, nlevels=8, scaleFactor=1.2)
    kp1, des1 = orb.detectAndCompute(gray_a, None)
    kp2, des2 = orb.detectAndCompute(gray_b, None)
    if des1 is None or des2 is None or len(kp1) < 8 or len(kp2) < 8:
        return False, 0, 0.0

    matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
    raw_matches = matcher.knnMatch(des2, des1, k=2)
    good = []
    for pair in raw_matches:
        if len(pair) == 2 and pair[0].distance < 0.78 * pair[1].distance:
            good.append(pair[0])

    if len(good) < preset.min_inliers:
        return False, len(good), 0.0

    pts_b = np.array([kp2[m.queryIdx].pt for m in good], dtype=np.float32).reshape(-1, 1, 2)
    pts_a = np.array([kp1[m.trainIdx].pt for m in good], dtype=np.float32).reshape(-1, 1, 2)

    mat, inliers_mask = cv2.estimateAffinePartial2D(
        pts_b,
        pts_a,
        method=cv2.RANSAC,
        ransacReprojThreshold=4.0,
        maxIters=2000,
        confidence=0.995,
    )
    if mat is None or inliers_mask is None:
        return False, 0, 0.0

    inliers = int(inliers_mask.sum())
    if inliers < preset.min_inliers:
        return False, inliers, 0.0

    # Check transform sanity: reject arbitrary rotations and degenerate scales
    a00, a01 = float(mat[0, 0]), float(mat[0, 1])
    scale = math.hypot(a00, a01)
    angle_deg = abs(math.degrees(math.atan2(a01, a00)))
    if not (0.25 <= scale <= 4.0) or angle_deg > 6.5:
        return False, inliers, 0.0

    ha, wa = gray_a.shape[:2]
    hb, wb = gray_b.shape[:2]
    warped_b = cv2.warpAffine(gray_b, mat, (wa, ha), flags=cv2.INTER_LINEAR, borderValue=0)
    ones_b = np.full((hb, wb), 255, dtype=np.uint8)
    warped_mask = cv2.warpAffine(ones_b, mat, (wa, ha), flags=cv2.INTER_NEAREST, borderValue=0) > 127

    # Require overlap to cover a substantial fraction of the smaller image in A's space
    expected_b_area = min(ha * wa, (hb * scale) * (wb * scale))
    overlap_area = int(warped_mask.sum())
    if expected_b_area <= 0 or (overlap_area / expected_b_area) < preset.min_overlap_ratio:
        return False, inliers, 0.0

    # Erode 2 px from border of overlap mask to avoid warp boundary artifacts
    if ha > 8 and wa > 8:
        kernel = np.ones((3, 3), dtype=np.uint8)
        warped_mask = cv2.erode(warped_mask.astype(np.uint8), kernel, iterations=1) > 0

    ncc = _masked_ncc(gray_a, warped_b, warped_mask)
    if ncc < preset.min_ncc_orb:
        return False, inliers, ncc

    ga = _gradient_magnitude(gray_a.astype(np.float32))
    gb = _gradient_magnitude(warped_b.astype(np.float32))
    grad_ncc = _masked_ncc(ga, gb, warped_mask)
    if grad_ncc < preset.min_grad_orb:
        return False, inliers, ncc

    # 4x4 spatial-tile NCC over the aligned overlap box rejects "same room / different pose"
    # pairs where background aligns well globally (high NCC) but the person differs locally.
    ys, xs = np.where(warped_mask)
    if len(ys) == 0:
        return False, inliers, ncc
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    tile_nccs: list[float] = []
    for ty in range(4):
        ty0 = y0 + (y1 - y0) * ty // 4
        ty1 = y0 + (y1 - y0) * (ty + 1) // 4
        for tx in range(4):
            tx0 = x0 + (x1 - x0) * tx // 4
            tx1 = x0 + (x1 - x0) * (tx + 1) // 4
            tm = warped_mask[ty0:ty1, tx0:tx1]
            if int(tm.sum()) >= 64:
                tile_nccs.append(_masked_ncc(gray_a[ty0:ty1, tx0:tx1], warped_b[ty0:ty1, tx0:tx1], tm))

    if tile_nccs:
        min_tile = min(tile_nccs)
        p25_tile = float(np.percentile(tile_nccs, 25))
        if min_tile < preset.min_tile_ncc or p25_tile < preset.min_p25_tile_ncc:
            return False, inliers, ncc

    return True, inliers, ncc


def _verify_with_template_ncc(
    gray_a: np.ndarray,
    gray_b: np.ndarray,
    preset: ThresholdPreset,
) -> tuple[bool, float]:
    """Low-texture / clean-crop fallback using multi-scale template NCC + gradient check."""

    # Downscale working images to max 160 px so template matching is < 2ms
    def _cap160(g: np.ndarray) -> np.ndarray:
        h, w = g.shape[:2]
        m = max(w, h)
        if m > 160:
            s = 160.0 / m
            return _resize_gray(g, max(8, int(w * s)), max(8, int(h * s)))
        return g

    ga = _cap160(gray_a)
    gb = _cap160(gray_b)

    if float(np.std(ga)) < 6.0 or float(np.std(gb)) < 6.0:
        # Near-uniform solid images: direct resize NCC only if nearly identical
        gb_fit = _resize_gray(gb, ga.shape[1], ga.shape[0])
        mask = np.ones_like(ga, dtype=bool)
        ncc = _masked_ncc(ga, gb_fit, mask)
        return ncc >= 0.98, ncc

    best_ncc = 0.0
    # 1. Direct resize check (handles aspect-preserved resizes & re-encodes)
    ha, wa = ga.shape[:2]
    hb, wb = gb.shape[:2]
    ar_a = wa / max(1, ha)
    ar_b = wb / max(1, hb)
    if 0.85 <= (ar_a / max(1e-6, ar_b)) <= 1.18:
        gb_fit = _resize_gray(gb, wa, ha)
        mask = np.ones_like(ga, dtype=bool)
        ncc = _masked_ncc(ga, gb_fit, mask)
        best_ncc = max(best_ncc, ncc)
        if ncc >= preset.min_ncc_template:
            g1 = _gradient_magnitude(ga.astype(np.float32))
            g2 = _gradient_magnitude(gb_fit.astype(np.float32))
            if _masked_ncc(g1, g2, mask) >= preset.min_grad_template:
                return True, ncc

    if not _HAS_CV2:
        return best_ncc >= preset.min_ncc_template, best_ncc

    # 2. Multi-scale cv2.matchTemplate in both directions (handles side/edge crops)
    for big, small in ((ga, gb), (gb, ga)):
        bh, bw = big.shape[:2]
        sh, sw = small.shape[:2]
        for scale in (1.0, 0.90, 0.80, 0.70, 0.60):
            tw = max(12, int(bw * scale))
            th = max(12, int(tw * (sh / max(1, sw))))
            if th > bh or tw > bw:
                th = max(12, int(bh * scale))
                tw = max(12, int(th * (sw / max(1, sh))))
            if th > bh or tw > bw or th < 12 or tw < 12:
                continue
            # Ensure template covers at least preset.min_overlap_ratio of big
            if (th * tw) / max(1, bh * bw) < preset.min_overlap_ratio:
                continue
            tmpl = _resize_gray(small, tw, th)
            res = cv2.matchTemplate(big, tmpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            best_ncc = max(best_ncc, float(max_val))
            if max_val >= preset.min_ncc_template:
                x0, y0 = max_loc
                patch = big[y0 : y0 + th, x0 : x0 + tw]
                g1 = _gradient_magnitude(patch.astype(np.float32))
                g2 = _gradient_magnitude(tmpl.astype(np.float32))
                if _masked_ncc(g1, g2, np.ones_like(patch, dtype=bool)) >= preset.min_grad_template:
                    return True, float(max_val)

    return False, best_ncc


def verify_pair(
    fp_a: ImageFingerprint,
    fp_b: ImageFingerprint,
    hash_dist: int,
    flipped_hint: bool,
    preset: ThresholdPreset,
) -> MatchDetail | None:
    """Verify a candidate pair via Stage 3 geometric & pixel-overlap alignment."""
    if fp_a.content_hash == fp_b.content_hash:
        return MatchDetail(
            path_a=fp_a.path,
            path_b=fp_b.path,
            kind="exact",
            confidence=1.0,
            inliers=0,
            ncc=1.0,
            hash_distance=0,
        )

    dec_a = _load_gray_and_dims(Path(fp_a.path))
    dec_b = _load_gray_and_dims(Path(fp_b.path))
    if dec_a is None or dec_b is None:
        return None
    gray_a = dec_a[0]
    gray_b_raw = dec_b[0]

    # Try hinted orientation first, then the opposite orientation
    orientations = (True, False) if flipped_hint else (False, True)
    for use_flip in orientations:
        gray_b = np.ascontiguousarray(gray_b_raw[:, ::-1]) if use_flip else gray_b_raw

        if _HAS_CV2:
            ok_orb, inliers, ncc_orb = _verify_with_cv2_orb(gray_a, gray_b, preset)
            if ok_orb:
                kind = _classify_match_kind(fp_a, fp_b, use_flip, hash_dist)
                conf = min(0.99, max(0.70, 0.65 * ncc_orb + 0.35 * min(1.0, inliers / 30.0)))
                return MatchDetail(
                    path_a=fp_a.path,
                    path_b=fp_b.path,
                    kind=kind,
                    confidence=round(conf, 3),
                    inliers=inliers,
                    ncc=round(ncc_orb, 3),
                    hash_distance=hash_dist,
                )

        # Fallback for low-texture / smooth / small-crop pairs with tight Stage 2 hashes
        if hash_dist <= (preset.max_sum_crop + 2):
            ok_tmpl, ncc_tmpl = _verify_with_template_ncc(gray_a, gray_b, preset)
            if ok_tmpl:
                kind = _classify_match_kind(fp_a, fp_b, use_flip, hash_dist)
                return MatchDetail(
                    path_a=fp_a.path,
                    path_b=fp_b.path,
                    kind=kind,
                    confidence=round(min(0.98, max(0.75, ncc_tmpl)), 3),
                    inliers=0,
                    ncc=round(ncc_tmpl, 3),
                    hash_distance=hash_dist,
                )

    return None


def _classify_match_kind(
    fp_a: ImageFingerprint,
    fp_b: ImageFingerprint,
    flipped: bool,
    hash_dist: int,
) -> str:
    ar_a = fp_a.width / max(1, fp_a.height)
    ar_b = fp_b.width / max(1, fp_b.height)
    aspect_diff = abs(ar_a - ar_b) / max(ar_a, ar_b)
    d_full = _hamming64(int(fp_a.dhashes[0]), int(fp_b.dhashes[1 if flipped else 0]))
    p_full = _hamming64(int(fp_a.phashes[0]), int(fp_b.phashes[1 if flipped else 0]))
    cropped = aspect_diff > 0.06 or (d_full + p_full) > (hash_dist + 6)
    if flipped and cropped:
        return "flipped-cropped"
    if flipped:
        return "flipped"
    if cropped:
        return "cropped"
    return "near"


# ── End-to-End Scan & Clustering ──────────────────────────────────────────────


def index_files(
    paths: list[str],
    dedup_db: DedupDB,
    reindex: bool = False,
    workers: int | None = None,
    progress_cb: ProgressCallback | None = None,
) -> tuple[list[ImageFingerprint], int, int]:
    """Ensure all existing *paths* are fingerprinted and cached in *dedup_db*.

    Returns:
        (fingerprints, newly_indexed_count, skipped_unreadable_count)
    """
    cached = {} if reindex else dedup_db.get_cached(paths)
    ready: dict[str, ImageFingerprint] = {}
    to_compute: list[str] = []

    for p_str in paths:
        p = Path(p_str)
        try:
            st = p.stat()
        except OSError:
            continue
        fp = cached.get(p_str)
        if fp is not None and fp.file_size == int(st.st_size) and fp.mtime_ns == int(st.st_mtime_ns):
            ready[p_str] = fp
        else:
            to_compute.append(p_str)

    newly_indexed = 0
    skipped = 0
    if to_compute:
        total_compute = len(to_compute)
        _emit_progress(progress_cb, "indexing", 0, total_compute, f"{len(ready)} cached")
        max_workers = workers or min(8, os.cpu_count() or 4)
        computed: list[ImageFingerprint] = []
        done = 0
        if max_workers > 1 and total_compute > 4:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = [pool.submit(compute_fingerprint, p_str) for p_str in to_compute]
                for fut in as_completed(futures):
                    res = fut.result()
                    if res is not None:
                        computed.append(res)
                    else:
                        skipped += 1
                    done += 1
                    _emit_progress(progress_cb, "indexing", done, total_compute, f"{len(computed)} indexed")
        else:
            for p_str in to_compute:
                res = compute_fingerprint(p_str)
                if res is not None:
                    computed.append(res)
                else:
                    skipped += 1
                done += 1
                _emit_progress(progress_cb, "indexing", done, total_compute, f"{len(computed)} indexed")

        dedup_db.upsert_many(computed)
        newly_indexed = len(computed)
        for fp in computed:
            ready[fp.path] = fp
    elif ready:
        _emit_progress(progress_cb, "indexing", len(ready), len(ready), "from cache")

    ordered = [ready[p] for p in paths if p in ready]
    return ordered, newly_indexed, skipped


def find_duplicates(
    paths: list[str],
    dedup_db: DedupDB,
    sensitivity: str = "balanced",
    exact_only: bool = False,
    reindex: bool = False,
    workers: int | None = None,
    progress_cb: ProgressCallback | None = None,
) -> DedupScanResult:
    """Run the 3-stage duplicate detection pipeline on *paths*."""
    preset = PRESETS.get(sensitivity, PRESETS["balanced"])
    fps, newly_indexed, skipped_unreadable = index_files(
        paths, dedup_db, reindex=reindex, workers=workers, progress_cb=progress_cb
    )
    if len(fps) < 2:
        return DedupScanResult(
            scanned_count=len(fps),
            newly_indexed=newly_indexed,
            skipped_unreadable=skipped_unreadable,
            ignored_edges_skipped=0,
            groups=[],
        )

    ignored = dedup_db.ignored_set()
    ignored_skipped = 0
    confirmed_edges: list[MatchDetail] = []

    # Stage 1: Exact byte-digest groups
    by_digest: dict[str, list[int]] = defaultdict(list)
    for idx, fp in enumerate(fps):
        by_digest[fp.content_hash].append(idx)

    for idxs in by_digest.values():
        if len(idxs) < 2:
            continue
        for a_pos in range(len(idxs)):
            for b_pos in range(a_pos + 1, len(idxs)):
                u, v = idxs[a_pos], idxs[b_pos]
                pa, pb = _canonical_pair(fps[u].path, fps[v].path)
                if (pa, pb) in ignored:
                    ignored_skipped += 1
                    continue
                confirmed_edges.append(
                    MatchDetail(
                        path_a=fps[u].path,
                        path_b=fps[v].path,
                        kind="exact",
                        confidence=1.0,
                        inliers=0,
                        ncc=1.0,
                        hash_distance=0,
                    )
                )

    if not exact_only:
        # Stage 2: Multi-crop / flip MIH candidate search
        candidates = _find_visual_candidates(fps, preset, ignored, progress_cb=progress_cb)

        # Stage 3: Geometric & overlap verification on candidate pairs
        def _verify_item(item: tuple[tuple[int, int], tuple[int, bool]]) -> MatchDetail | None:
            (u, v), (hdist, flip_hint) = item
            return verify_pair(fps[u], fps[v], hdist, flip_hint, preset)

        cand_items = list(candidates.items())
        total_cands = len(cand_items)
        if total_cands > 0:
            visual_found = 0
            _emit_progress(progress_cb, "verifying", 0, total_cands, "0 visual matches")
            max_workers = workers or min(8, os.cpu_count() or 4)
            done_cands = 0
            if max_workers > 1 and total_cands > 8:
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futures = [pool.submit(_verify_item, item) for item in cand_items]
                    for fut in as_completed(futures):
                        res = fut.result()
                        if res is not None:
                            confirmed_edges.append(res)
                            visual_found += 1
                        done_cands += 1
                        _emit_progress(
                            progress_cb,
                            "verifying",
                            done_cands,
                            total_cands,
                            f"{visual_found} visual match(es)",
                        )
            else:
                for item in cand_items:
                    res = _verify_item(item)
                    if res is not None:
                        confirmed_edges.append(res)
                        visual_found += 1
                    done_cands += 1
                    _emit_progress(
                        progress_cb,
                        "verifying",
                        done_cands,
                        total_cands,
                        f"{visual_found} visual match(es)",
                    )

    # Cluster confirmed non-ignored edges into connected groups via Union-Find
    path_to_idx = {fp.path: idx for idx, fp in enumerate(fps)}
    parent = list(range(len(fps)))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(x: int, y: int) -> None:
        rx, ry = _find(x), _find(y)
        if rx != ry:
            parent[ry] = rx

    for edge in confirmed_edges:
        u = path_to_idx[edge.path_a]
        v = path_to_idx[edge.path_b]
        _union(u, v)

    comp_members: dict[int, list[ImageFingerprint]] = defaultdict(list)
    comp_edges: dict[int, list[MatchDetail]] = defaultdict(list)

    involved = set()
    for edge in confirmed_edges:
        u = path_to_idx[edge.path_a]
        v = path_to_idx[edge.path_b]
        involved.add(u)
        involved.add(v)
        comp_edges[_find(u)].append(edge)

    for u in sorted(involved):
        comp_members[_find(u)].append(fps[u])

    groups: list[DuplicateGroup] = []
    for gid, root in enumerate(sorted(comp_members.keys()), 1):
        members = sorted(comp_members[root], key=lambda m: (-(m.width * m.height), -m.file_size, m.path))
        edges = comp_edges[root]
        kinds = {e.kind for e in edges}
        if kinds == {"exact"}:
            g_kind = "exact"
        elif len(kinds) == 1:
            g_kind = next(iter(kinds))
        else:
            g_kind = "mixed"
        avg_conf = sum(e.confidence for e in edges) / max(1, len(edges))
        groups.append(
            DuplicateGroup(
                group_id=gid,
                kind=g_kind,
                confidence=round(avg_conf, 3),
                members=members,
                edges=edges,
            )
        )

    return DedupScanResult(
        scanned_count=len(fps),
        newly_indexed=newly_indexed,
        skipped_unreadable=skipped_unreadable,
        ignored_edges_skipped=ignored_skipped,
        groups=groups,
    )


def choose_keeper(
    members: list[ImageFingerprint],
    strategy: str,
    config: Config,
    db: ImageDB,
) -> ImageFingerprint:
    """Select which image in a duplicate group to keep under *strategy*."""
    panic_r = str(Path(config.panic.path).resolve()) if config.panic.path else None

    def _is_panic(p: str) -> int:
        return 1 if (panic_r and p == panic_r) else 0

    def _mtime(p: str) -> int:
        try:
            return int(Path(p).stat().st_mtime_ns)
        except OSError:
            return 0

    if strategy == "highest-res":
        return max(members, key=lambda m: (m.width * m.height, m.file_size, m.path))
    if strategy == "largest":
        return max(members, key=lambda m: (m.file_size, m.width * m.height, m.path))
    if strategy == "newest":
        return max(members, key=lambda m: (_mtime(m.path), m.width * m.height))
    if strategy == "oldest":
        return max(members, key=lambda m: (-_mtime(m.path), m.width * m.height))
    if strategy == "first":
        return members[0]

    # Default: "configured" — prefer panic image, then configured+enabled, then configured, then highest res
    def _cfg_score(m: ImageFingerprint) -> tuple[int, int, int, int, int]:
        entry = db.get(m.path)
        configured = 1 if (entry and entry.configured) else 0
        enabled = 1 if (entry and entry.configured and entry.enabled) else 0
        return (_is_panic(m.path), enabled, configured, m.width * m.height, m.file_size)

    return max(members, key=_cfg_score)


def quick_check_against_registered(
    image_path: str,
    db: ImageDB,
    dedup_db: DedupDB | None = None,
) -> list[MatchDetail]:
    """Quickly check *image_path* against cached registered fingerprints (non-blocking helper for add)."""
    ddb = dedup_db or DedupDB()
    if not ddb.db_path.exists():
        return []
    registered = [str(Path(p).resolve()) for p in db.all() if Path(p).exists()]
    if not registered:
        return []
    fp = compute_fingerprint(image_path)
    if fp is None:
        return []
    cached = ddb.get_cached(registered)
    if not cached:
        return []
    ddb.upsert_many([fp])

    ignored = ddb.ignored_set()
    preset = PRESETS["balanced"]
    matches: list[MatchDetail] = []
    for other in cached.values():
        if other.path == fp.path:
            continue
        pa, pb = _canonical_pair(fp.path, other.path)
        if (pa, pb) in ignored:
            continue
        if other.content_hash == fp.content_hash:
            matches.append(
                MatchDetail(
                    path_a=fp.path,
                    path_b=other.path,
                    kind="exact",
                    confidence=1.0,
                    inliers=0,
                    ncc=1.0,
                    hash_distance=0,
                )
            )
            continue
        best_dist = 999
        best_flip = False
        for qv, is_flip in ((0, False), (1, True)):
            for ov in range(NUM_VIEWS):
                dd = _hamming64(int(fp.dhashes[qv]), int(other.dhashes[ov]))
                dp = _hamming64(int(fp.phashes[qv]), int(other.phashes[ov]))
                dsum = dd + dp
                if ov >= 2:
                    ok = (
                        dd <= preset.max_dhash_crop
                        and dp <= preset.max_phash_crop
                        and dsum <= preset.max_sum_crop
                    )
                else:
                    ok = (
                        dd <= preset.max_dhash_full
                        and dp <= preset.max_phash_full
                        and dsum <= preset.max_sum_full
                    )
                if ok and dsum < best_dist:
                    best_dist = dsum
                    best_flip = is_flip
        if best_dist < 999:
            verified = verify_pair(fp, other, best_dist, best_flip, preset)
            if verified is not None:
                matches.append(verified)
    return matches
