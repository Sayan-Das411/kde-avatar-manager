"""Tests for kdam.dedup, kdam dedup CLI, and resync/rename/remove/backup integration."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from click.testing import CliRunner
from helpers import _patch_paths
from PIL import Image


def _make_textured_image(path: Path, seed: int = 1, size: tuple[int, int] = (320, 240)) -> Path:
    """Create a richly textured deterministic image suitable for ORB + perceptual hashing."""
    rng = np.random.default_rng(seed)
    w, h = size
    # Multi-frequency sinusoidal pattern + structured blocks + fine texture
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    phase1 = rng.uniform(0.0, 6.28)
    phase2 = rng.uniform(0.0, 6.28)
    f1 = rng.uniform(0.04, 0.11)
    f2 = rng.uniform(0.04, 0.11)

    r = 128.0 + 70.0 * np.sin(xx * f1 + phase1) * np.cos(yy * f2 + phase2)
    g = 128.0 + 70.0 * np.cos(xx * (f2 * 1.3) + phase2) + 30.0 * np.sin((xx + yy) * 0.07)
    b = 128.0 + 70.0 * np.sin((xx - yy) * (f1 * 0.9) + phase1)

    # Add deterministic sharp geometric shapes for strong local keypoints
    for _ in range(35):
        cx = int(rng.integers(12, max(13, w - 12)))
        cy = int(rng.integers(12, max(13, h - 12)))
        rw = int(rng.integers(4, 18))
        rh = int(rng.integers(4, 18))
        col = rng.integers(0, 255, size=3)
        r[max(0, cy - rh) : min(h, cy + rh), max(0, cx - rw) : min(w, cx + rw)] = float(col[0])
        g[max(0, cy - rh) : min(h, cy + rh), max(0, cx - rw) : min(w, cx + rw)] = float(col[1])
        b[max(0, cy - rh) : min(h, cy + rh), max(0, cx - rw) : min(w, cx + rw)] = float(col[2])

    arr = np.clip(np.stack([r, g, b], axis=-1), 0, 255).astype(np.uint8)
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(arr, mode="RGB").save(path)
    return path


class TestDedupCoreEngine:
    def test_exact_duplicate_detected(self, tmp_path, monkeypatch):
        _patch_paths(tmp_path, monkeypatch)
        from kdam.dedup import DedupDB, find_duplicates

        img1 = _make_textured_image(tmp_path / "a" / "orig.png", seed=10)
        img2 = tmp_path / "b" / "copy.png"
        img2.parent.mkdir(parents=True, exist_ok=True)
        img2.write_bytes(img1.read_bytes())

        res = find_duplicates([str(img1), str(img2)], DedupDB())
        assert len(res.groups) == 1
        assert res.groups[0].kind == "exact"
        assert len(res.groups[0].members) == 2

    def test_reencoded_and_resized_duplicate_detected(self, tmp_path, monkeypatch):
        _patch_paths(tmp_path, monkeypatch)
        from kdam.dedup import DedupDB, find_duplicates

        orig = _make_textured_image(tmp_path / "orig.png", seed=20, size=(360, 360))
        reenc = tmp_path / "reenc.jpg"
        with Image.open(orig) as im:
            im.resize((220, 220), Image.Resampling.LANCZOS).save(reenc, format="JPEG", quality=82)

        res = find_duplicates([str(orig), str(reenc)], DedupDB())
        assert len(res.groups) == 1
        assert res.groups[0].kind in ("near", "exact", "cropped")

    def test_side_cropped_duplicate_detected(self, tmp_path, monkeypatch):
        _patch_paths(tmp_path, monkeypatch)
        from kdam.dedup import DedupDB, find_duplicates

        orig = _make_textured_image(tmp_path / "orig.png", seed=30, size=(400, 320))
        cropped = tmp_path / "side_cropped.jpg"
        with Image.open(orig) as im:
            # Crop 18% from left and 12% from right
            w, h = im.size
            im.crop((int(w * 0.18), 0, int(w * 0.88), h)).save(cropped, quality=88)

        res = find_duplicates([str(orig), str(cropped)], DedupDB())
        assert len(res.groups) == 1
        assert res.groups[0].kind in ("cropped", "near")

    def test_horizontally_flipped_duplicate_detected(self, tmp_path, monkeypatch):
        _patch_paths(tmp_path, monkeypatch)
        from kdam.dedup import DedupDB, find_duplicates

        orig = _make_textured_image(tmp_path / "orig.png", seed=40, size=(320, 320))
        flipped = tmp_path / "flipped.png"
        with Image.open(orig) as im:
            im.transpose(Image.Transpose.FLIP_LEFT_RIGHT).save(flipped)

        res = find_duplicates([str(orig), str(flipped)], DedupDB())
        assert len(res.groups) == 1
        assert "flipped" in res.groups[0].kind

    def test_distinct_images_not_matched(self, tmp_path, monkeypatch):
        _patch_paths(tmp_path, monkeypatch)
        from kdam.dedup import DedupDB, find_duplicates

        img1 = _make_textured_image(tmp_path / "person_pose1.png", seed=101, size=(320, 320))
        img2 = _make_textured_image(tmp_path / "person_pose2.png", seed=202, size=(320, 320))

        res = find_duplicates([str(img1), str(img2)], DedupDB())
        assert res.groups == []

    def test_ignore_pair_prevents_match(self, tmp_path, monkeypatch):
        _patch_paths(tmp_path, monkeypatch)
        from kdam.dedup import DedupDB, find_duplicates

        img1 = _make_textured_image(tmp_path / "a.png", seed=55)
        img2 = tmp_path / "b.png"
        img2.write_bytes(img1.read_bytes())

        ddb = DedupDB()
        ddb.ignore_pair(str(img1), str(img2))
        res = find_duplicates([str(img1), str(img2)], ddb)
        assert res.groups == []
        assert res.ignored_edges_skipped == 1

        assert ddb.unignore_pair(str(img1), str(img2)) is True
        res2 = find_duplicates([str(img1), str(img2)], ddb)
        assert len(res2.groups) == 1

    def test_progress_callback_reports_all_stages(self, tmp_path, monkeypatch):
        _patch_paths(tmp_path, monkeypatch)
        from kdam.dedup import DedupDB, find_duplicates

        img1 = _make_textured_image(tmp_path / "p1.png", seed=15, size=(320, 320))
        img2 = tmp_path / "p2.jpg"
        with Image.open(img1) as im:
            im.resize((240, 240), Image.Resampling.LANCZOS).save(img2, quality=85)

        events: list[tuple[str, int, int, str]] = []
        res = find_duplicates(
            [str(img1), str(img2)],
            DedupDB(),
            progress_cb=lambda s, c, t, d: events.append((s, c, t, d)),
        )
        assert len(res.groups) == 1
        stages = {e[0] for e in events}
        assert "indexing" in stages
        assert "candidates" in stages
        assert "verifying" in stages
        for stage in ("indexing", "candidates", "verifying"):
            stage_evs = [e for e in events if e[0] == stage]
            assert stage_evs[-1][1] == stage_evs[-1][2]

    def test_large_scale_mih_path_and_numpy_fallback(self, tmp_path, monkeypatch):
        """Exercise N > 3500 MIH path with a planted cropped duplicate (both C and NumPy fallback)."""
        _patch_paths(tmp_path, monkeypatch)
        import kdam.dedup as dedup_mod
        from kdam.dedup import PRESETS, ImageFingerprint, _find_visual_candidates, compute_fingerprint

        p_orig = _make_textured_image(tmp_path / "orig.png", seed=77, size=(320, 320))
        # Realistic crop: 12% off left and right sides (matches h_center75 / side-crop)
        crop = tmp_path / "crop.png"
        with Image.open(p_orig) as im:
            w, h = im.size
            im.crop((int(w * 0.12), 0, int(w * 0.88), h)).save(crop)

        fp_orig = compute_fingerprint(str(p_orig))
        fp_crop = compute_fingerprint(str(crop))
        assert fp_orig is not None and fp_crop is not None

        rng = np.random.default_rng(999)
        fps: list[ImageFingerprint] = [fp_orig]
        for i in range(3600):
            fps.append(
                ImageFingerprint(
                    path=str(tmp_path / f"synth_{i}.png"),
                    file_size=1000 + i,
                    mtime_ns=1,
                    content_hash=f"h_{i}",
                    width=256,
                    height=256,
                    dhashes=rng.integers(0, 2**64, size=10, dtype=np.uint64),
                    phashes=rng.integers(0, 2**64, size=10, dtype=np.uint64),
                )
            )
        fps.append(fp_crop)

        # Force pure NumPy fallback path
        monkeypatch.setattr(dedup_mod, "_load_c_accel", lambda: None)
        cands_np = _find_visual_candidates(fps, PRESETS["balanced"], set())
        assert (0, len(fps) - 1) in cands_np

        # Also test C accelerator if gcc is installed
        monkeypatch.undo()
        _patch_paths(tmp_path, monkeypatch)
        dedup_mod._ACCEL_LIB = None
        dedup_mod._ACCEL_TRIED = False
        if dedup_mod._load_c_accel() is not None:
            cands_c = _find_visual_candidates(fps, PRESETS["balanced"], set())
            assert (0, len(fps) - 1) in cands_c


class TestDedupTargetsDepthAndCLI:
    def test_depth_and_nested_parent_child_dirs(self, tmp_path, monkeypatch):
        _patch_paths(tmp_path, monkeypatch)
        from kdam.cli import cli

        root = tmp_path / "collection"
        sub1 = root / "sub1"
        sub2 = sub1 / "sub2"
        img_top = _make_textured_image(root / "top.png", seed=1)
        img_s1 = _make_textured_image(sub1 / "s1.png", seed=1)  # duplicate of top
        img_s2 = _make_textured_image(sub2 / "s2.png", seed=1)  # duplicate of top

        # Depth 1: only top.png -> 1 image, 0 groups
        r1 = CliRunner().invoke(cli, ["dedup", "--depth", "1", "--json", str(root)])
        assert r1.exit_code == 0, r1.output
        assert json.loads(r1.output)["scanned_count"] == 1

        # Depth 2: top.png + s1.png -> 2 images, 1 group
        r2 = CliRunner().invoke(cli, ["dedup", "--depth", "2", "--json", str(root)])
        assert r2.exit_code == 0, r2.output
        d2 = json.loads(r2.output)
        assert d2["scanned_count"] == 2
        assert len(d2["groups"]) == 1

        # Parent + child directory passed together -> no duplicate counting, 3 unique paths
        r_both = CliRunner().invoke(cli, ["dedup", "--json", str(root), str(sub1)])
        assert r_both.exit_code == 0, r_both.output
        dboth = json.loads(r_both.output)
        assert dboth["scanned_count"] == 3
        assert len(dboth["groups"]) == 1
        assert {m["path"] for m in dboth["groups"][0]["members"]} == {
            str(img_top.resolve()),
            str(img_s1.resolve()),
            str(img_s2.resolve()),
        }

    def test_unrelated_external_dirs_and_wildcards(self, tmp_path, monkeypatch):
        _patch_paths(tmp_path, monkeypatch)
        from kdam.cli import cli
        from kdam.config import load_config
        from kdam.db import ImageDB

        ext_a = tmp_path / "ext_a"
        ext_b = tmp_path / "ext_b"
        p1 = _make_textured_image(ext_a / "one.jpg", seed=33)
        p2 = _make_textured_image(ext_b / "two.jpg", seed=33)
        _make_textured_image(ext_b / "other.png", seed=44)

        # Wildcard pattern
        r_glob = CliRunner().invoke(cli, ["dedup", "--json", f"{tmp_path}/ext_*/*.jpg"])
        assert r_glob.exit_code == 0, r_glob.output
        data = json.loads(r_glob.output)
        assert data["scanned_count"] == 2
        assert len(data["groups"]) == 1
        assert {m["path"] for m in data["groups"][0]["members"]} == {str(p1.resolve()), str(p2.resolve())}

        # External scan must NOT touch kdam config or ImageDB
        assert load_config().directories == []
        assert len(ImageDB()) == 0

    def test_resolution_actions_disable_remove_delete_and_panic_guard(self, tmp_path, monkeypatch):
        _patch_paths(tmp_path, monkeypatch)
        from kdam.cli import cli
        from kdam.config import load_config, save_config
        from kdam.db import CropInfo, ImageDB, ImageEntry

        p_keep = _make_textured_image(tmp_path / "keep.png", seed=88, size=(360, 360))
        p_dup = tmp_path / "dup.png"
        with Image.open(p_keep) as im:
            im.resize((240, 240), Image.Resampling.LANCZOS).save(p_dup)

        db = ImageDB()
        db.set(str(p_keep), ImageEntry(configured=True, enabled=True, crop=CropInfo(0, 0, 200)))
        db.set(str(p_dup), ImageEntry(configured=True, enabled=True, crop=CropInfo(0, 0, 200)))
        db.save()

        # 1. Disable dupes
        r_dis = CliRunner().invoke(cli, ["dedup", "--keep", "highest-res", "--disable-dupes"])
        assert r_dis.exit_code == 0, r_dis.output
        db2 = ImageDB()
        assert db2.get(str(p_keep)).enabled is True
        assert db2.get(str(p_dup)).enabled is False

        # 2. Panic guard: make p_dup the panic image and try --delete-file --yes
        cfg = load_config()
        cfg.panic.path = str(p_dup)
        save_config(cfg)

        r_del_panic = CliRunner().invoke(cli, ["dedup", "--keep", "highest-res", "--delete-file", "--yes"])
        assert r_del_panic.exit_code == 0, r_del_panic.output
        assert p_dup.exists(), "Configured panic image must never be deleted by dedup!"

        # 3. Normal delete when not panic
        cfg.panic.path = None
        save_config(cfg)
        r_del = CliRunner().invoke(cli, ["dedup", "--keep", "highest-res", "--delete-file", "--yes"])
        assert r_del.exit_code == 0, r_del.output
        assert p_keep.exists()
        assert not p_dup.exists()
        assert not ImageDB().has(str(p_dup))

    def test_dedup_subcommands_ignore_stats_prune_and_help(self, tmp_path, monkeypatch):
        _patch_paths(tmp_path, monkeypatch)
        from kdam.cli import cli

        a = _make_textured_image(tmp_path / "a.png", seed=12)
        b = tmp_path / "b.png"
        b.write_bytes(a.read_bytes())

        runner = CliRunner()
        assert runner.invoke(cli, ["dedup", str(a), str(b)]).exit_code == 0
        assert runner.invoke(cli, ["dedup", "ignore", str(a), str(b)]).exit_code == 0

        r_ignored = runner.invoke(cli, ["dedup", "ignored"], env={"COLUMNS": "65"})
        assert r_ignored.exit_code == 0
        assert "a.png" in r_ignored.output
        assert "b.png" in r_ignored.output

        r_stats = runner.invoke(cli, ["dedup", "stats"])
        assert r_stats.exit_code == 0
        assert "Indexed images" in r_stats.output

        b.unlink()
        r_prune = runner.invoke(cli, ["dedup", "prune"])
        assert r_prune.exit_code == 0
        assert "Pruned 1" in r_prune.output

        # Help integration checks
        assert "dedup" in runner.invoke(cli, ["help"]).output
        assert runner.invoke(cli, ["help", "dedup"]).exit_code == 0
        assert runner.invoke(cli, ["dedup", "--help"]).exit_code == 0
        assert runner.invoke(cli, ["help", "dedup", "ignore"]).exit_code == 0
        assert runner.invoke(cli, ["dedup", "ignore", "--help"]).exit_code == 0


class TestResyncAndCrossCommandSync:
    def test_resync_works_even_after_scan_registered_moved_file(self, tmp_path, monkeypatch):
        """Regression: move file -> run `kdam scan` -> run `kdam resync` must migrate crop."""
        _patch_paths(tmp_path, monkeypatch)
        from kdam.cli import cli
        from kdam.config import Directory, load_config, save_config
        from kdam.db import CropInfo, ImageDB, ImageEntry

        root = tmp_path / "avatars"
        dir_a = root / "folder_a"
        dir_b = root / "folder_b"
        old_file = _make_textured_image(dir_a / "moved_pic.png", seed=61)
        dir_b.mkdir(parents=True, exist_ok=True)

        cfg = load_config()
        cfg.directories = [Directory(path=str(root), recursive=True, enabled=True)]
        save_config(cfg)

        db = ImageDB()
        db.set(
            str(old_file),
            ImageEntry(configured=True, enabled=True, weight=2.5, crop=CropInfo(10, 20, 120)),
        )
        db.save()

        # Move file to another subfolder
        new_file = dir_b / "moved_pic.png"
        old_file.rename(new_file)

        runner = CliRunner()
        # User runs scan first (which registers new_file as unconfigured and flags old_file stale)
        r_scan = runner.invoke(cli, ["scan"])
        assert r_scan.exit_code == 0
        assert ImageDB().get(str(new_file)).configured is False

        # Now resync must migrate the configured entry to new_file!
        r_resync = runner.invoke(cli, ["resync"])
        assert r_resync.exit_code == 0, r_resync.output
        db_after = ImageDB()
        assert not db_after.has(str(old_file))
        migrated = db_after.get(str(new_file))
        assert migrated is not None
        assert migrated.configured is True
        assert migrated.enabled is True
        assert migrated.weight == 2.5
        assert migrated.crop == CropInfo(10, 20, 120)

    def test_backup_preserves_ignored_dedup_pairs_with_home_remapping(self, tmp_path, monkeypatch):
        _patch_paths(tmp_path, monkeypatch)
        from kdam.backup import create_backup, restore_backup
        from kdam.dedup import DedupDB

        fake_home = tmp_path / "fake_home"
        p1 = _make_textured_image(fake_home / "pics" / "a.png", seed=9)
        p2 = _make_textured_image(fake_home / "pics" / "b.png", seed=11)

        ddb = DedupDB()
        ddb.ignore_pair(str(p1), str(p2))

        archive = tmp_path / "bk.tar.gz"
        create_backup(str(archive))

        # Wipe dedup.db and restore
        ddb.db_path.unlink()
        ok, _ = restore_backup(str(archive))
        assert ok is True
        assert len(DedupDB().list_ignored()) == 1
