# KDAM — KDE Avatar Manager: Full Architecture

> [!NOTE]
> KDAM (`kde-avatar-manager`) is a Python CLI tool that auto-rotates KDE Plasma user avatars on a configurable schedule, with a themeable dark-studio PyQt5 crop editor, 3-stage visual duplicate detection (`kdam dedup`), systemd timer integration, panic/safe-image support, and a portable backup system.

---

## Table of Contents

1. [Project Overview](#1-project-overview)
2. [Repository Layout](#2-repository-layout)
3. [High-Level Architecture](#3-high-level-architecture)
4. [Module Breakdown](#4-module-breakdown)
   - [Package Entry Point](#41-package-entry-point)
   - [config.py — Configuration & Paths](#42-configpy--configuration--paths)
   - [db.py — Image Registry](#43-dbpy--image-registry)
   - [scanner.py — Directory Scanner](#44-scannerpy--directory-scanner)
   - [rotator.py — Rotation Engine](#45-rotatorpy--rotation-engine)
   - [editor.py — Crop Editor (PyQt5)](#46-editorpy--crop-editor-pyqt5)
   - [kde.py — D-Bus / AccountsService Bridge](#47-kdepy--d-bus--accountsservice-bridge)
   - [notify.py — Desktop Notifications](#48-notifypy--desktop-notifications)
   - [backup.py — Backup & Restore](#49-backuppy--backup--restore)
   - [_cli_shared.py — Shared CLI Utilities](#410-_cli_sharedpy--shared-cli-utilities)
   - [cli.py — Root CLI Group & Leaf Commands](#411-clipy--root-cli-group--leaf-commands)
   - [cli_config.py — Config Sub-group](#412-cli_configpy--config-sub-group)
   - [cli_dirs.py — Dirs Sub-group](#413-cli_dirspy--dirs-sub-group)
   - [cli_panic.py — Panic Sub-group](#414-cli_panicpy--panic-sub-group)
   - [cli_backup.py — Backup Sub-group](#415-cli_backuppy--backup-sub-group)
   - [cli_dedup.py & dedup.py — Visual Duplicate Detection](#416-cli_deduppy--deduppy--visual-duplicate-detection)
5. [Data Model](#5-data-model)
6. [Data Flow Diagrams](#6-data-flow-diagrams)
   - [Normal Rotation Cycle](#61-normal-rotation-cycle)
   - [Panic Reset Flow](#62-panic-reset-flow)
   - [Crop Editor Integration](#63-crop-editor-integration)
   - [Backup & Restore Flow](#64-backup--restore-flow)
7. [File System Layout at Runtime](#7-file-system-layout-at-runtime)
8. [Concurrency & Safety Model](#8-concurrency--safety-model)
9. [Systemd Integration](#9-systemd-integration)
10. [Rotation Modes & Selection Orders](#10-rotation-modes--selection-orders)
11. [CLI Command Reference Tree](#11-cli-command-reference-tree)
12. [Dependency Graph](#12-dependency-graph)
13. [Test Suite](#13-test-suite)
14. [Technology Stack](#14-technology-stack)

---

## 1. Project Overview

| Property        | Value                                              |
|-----------------|----------------------------------------------------|
| Package name    | `kde-avatar-manager`                               |
| CLI binary      | `kdam`                                             |
| Python version  | ≥ 3.11                                            |
| Version         | 1.0.0                                              |
| License         | MIT                                                |
| Entry point     | `kdam.cli:cli`                                     |
| Build backend   | `setuptools ≥ 61`                                  |

KDAM's purpose is to:

1. **Discover** avatar images in user-configured directories.
2. **Crop** each image interactively to a square via a PyQt5 GUI editor.
3. **Rotate** the KDE Plasma user avatar on a configurable schedule (daily, interval, weekly, monthly, specific times).
4. **Apply** the avatar atomically via the `org.freedesktop.Accounts` D-Bus interface — the same path used by KDE System Settings; no root access required.
5. **Protect** a designated "panic" (safe/default) image that is always excluded from rotation and can be applied instantly.
6. **Back up** and **restore** the full configuration, metadata, and images as a portable `.tar.gz`.

---

## 2. Repository Layout

```
kde-avatar-manager/
├── kdam/                       # Main Python package
│   ├── __init__.py             # Version & author
│   ├── __main__.py             # `python -m kdam` entrypoint
│   ├── cli.py                  # Root Click group + all leaf commands
│   ├── _cli_shared.py          # Shared helpers, constants, systemd utilities
│   ├── cli_config.py           # `kdam config` sub-group
│   ├── cli_dirs.py             # `kdam dirs` sub-group
│   ├── cli_panic.py            # `kdam panic` sub-group
│   ├── cli_backup.py           # `kdam backup` sub-group
│   ├── cli_dedup.py            # `kdam dedup` sub-group + Rich live progress UI
│   ├── config.py               # Config/EditorConfig dataclasses, themes, atomic I/O
│   ├── db.py                   # ImageDB (JSON image registry)
│   ├── scanner.py              # Directory scanner / image discovery
│   ├── rotator.py              # Rotation engine + image processing
│   ├── editor.py               # PyQt5 studio crop editor (Liquid Glass slider, themes)
│   ├── dedup.py                # 3-stage duplicate detection + SQLite WAL index
│   ├── _dedup_accel.c          # Optional native POPCNT MIH accelerator
│   ├── kde.py                  # D-Bus / AccountsService interface
│   ├── notify.py               # notify-send desktop notifications
│   └── backup.py               # Backup/restore (.tar.gz)
├── tests/                      # pytest test suite
│   ├── conftest.py
│   ├── helpers.py
│   ├── test_backup.py
│   ├── test_cli.py
│   ├── test_cli_extended.py
│   ├── test_config.py
│   ├── test_db.py
│   ├── test_dbus_integration.py
│   ├── test_dedup.py
│   ├── test_e2e.py
│   ├── test_editor.py
│   ├── test_fuzz_and_smoke.py
│   ├── test_healthcheck.py
│   ├── test_option_audit.py
│   ├── test_rotator.py
│   ├── test_scanner.py
│   ├── test_systemd_consistency.py
│   └── test_uninstall.py
├── systemd/
│   ├── kde-avatar-rotate.service   # Reference systemd service unit
│   └── kde-avatar-rotate.timer     # Reference systemd timer unit
├── install.sh                  # Install script
├── uninstall.sh                # Uninstall script
├── pyproject.toml              # Build config, deps, tool config
└── README.md
```

---

## 3. High-Level Architecture

```mermaid
flowchart TD
    USER["👤 User"]
    CLI["CLI Layer\n(kdam binary)"]
    CFG["config.py\nConfig + State + Editor"]
    DB["db.py\nImage Registry"]
    SCN["scanner.py\nDirectory Walker"]
    ROT["rotator.py\nRotation Engine"]
    EDT["editor.py\nStudio Crop Editor (PyQt5)"]
    DED["dedup.py\nVisual Dedup Engine"]
    KDE["kde.py\nD-Bus Bridge"]
    NTF["notify.py\nDesktop Notifications"]
    BCK["backup.py\nBackup / Restore"]
    SYS["systemd\n~/.config/systemd/user/"]
    ACC["AccountsService\n(org.freedesktop.Accounts)"]
    PIL["Pillow / OpenCV / NumPy\nImage Processing"]
    FS["Filesystem\n~/.kde-avatar-manager/"]

    USER -->|"kdam <command>"| CLI
    CLI -->|reads/writes| CFG
    CLI -->|reads/writes| DB
    CLI -->|triggers| SCN
    CLI -->|triggers| ROT
    CLI -->|opens| EDT
    CLI -->|triggers| DED
    CLI -->|invokes| BCK
    CLI -->|systemctl --user| SYS

    SCN -->|discovers images| DB
    SCN -->|reads dirs| CFG

    ROT -->|picks next image| DB
    ROT -->|crop + resize| PIL
    ROT -->|set avatar| KDE
    ROT -->|notify| NTF
    ROT -->|saves state| CFG

    EDT -->|reads/writes crop| DB
    EDT -->|reads/saves theme| CFG
    EDT -->|load/preview| PIL

    DED -->|reads registered/dirs| DB
    DED -->|SQLite WAL cache| FS
    DED -->|hashes + RANSAC| PIL

    KDE -->|D-Bus SetIconFile| ACC
    BCK -->|reads| CFG
    BCK -->|reads| DB
    BCK -->|tar.gz| FS

    CFG -->|JSON I/O| FS
    DB -->|JSON I/O| FS
    SYS -->|"kdam next --quiet"| CLI
```

---

## 4. Module Breakdown

### 4.1 Package Entry Point

| File | Purpose |
|------|---------|
| [`__init__.py`](kdam/__init__.py) | Exposes `__version__ = "1.0.0"` and `__author__` |
| [`__main__.py`](kdam/__main__.py) | Enables `python -m kdam` |

---

### 4.2 [`config.py`](kdam/config.py) — Configuration & Paths

**Responsibility:** Define all runtime paths, data structures, and atomic I/O for the configuration file.

#### Constants / Paths

| Constant | Value |
|----------|-------|
| `CONFIG_DIR` | `~/.kde-avatar-manager/` |
| `CONFIG_FILE` | `~/.kde-avatar-manager/config.json` |
| `IMAGES_FILE` | `~/.kde-avatar-manager/images.json` |
| `DEDUP_DB_FILE` | `~/.kde-avatar-manager/dedup.db` |
| `PROCESSED_DIR` | `~/.kde-avatar-manager/processed/` |
| `BACKUP_FILE` | `~/.kde-avatar-manager/backup.png` |
| `LOGS_DIR` | `~/.kde-avatar-manager/logs/` |
| `LOG_FILE` | `~/.kde-avatar-manager/logs/rotation.log` |
| `AVATAR_SIZE` | `256` px |
| `EDITOR_THEMES` | Built-in presets (`obsidian`, `midnight`, `amethyst`, `emerald`, `amber`, `daylight`) |
| `EDITOR_COLOR_KEYS` | 15 customizable UI/overlay component tokens |

#### Dataclasses

```mermaid
classDiagram
    class Config {
        +RotationConfig rotation
        +List~Directory~ directories
        +PanicConfig panic
        +State state
        +EditorConfig editor
        +to_dict()
        +from_dict()
    }
    class RotationConfig {
        +str mode
        +str order
        +int interval_hours
        +str interval
        +int start_hour
        +List~str~ times
        +str weekday
        +str lru_pool_size
    }
    class Directory {
        +str path
        +bool recursive
        +bool enabled
    }
    class PanicConfig {
        +str|None path
        +dict|None crop
    }
    class State {
        +bool enabled
        +int current_index
        +str|None last_rotation
        +str|None last_image_path
        +bool frozen
        +str|None frozen_until
        +List~str~ deck
    }
    class EditorConfig {
        +str theme
        +dict~str,str~ colors
    }

    Config --> RotationConfig
    Config --> Directory
    Config --> PanicConfig
    Config --> State
    Config --> EditorConfig
```

#### Key Functions

| Function | Description |
|----------|-------------|
| `ensure_dirs()` | Create all runtime dirs (`mode=0o700`) + clean stray temp files |
| `cleanup_temp_files()` | Remove stale temp files in `processed/` (keeps `panic.png`) |
| `load_config()` | Exclusive-lock read; corrupt file renamed to `.json.corrupt` |
| `save_config(config)` | Atomic write via temp file + `rename()` under exclusive lock |
| `_db_lock()` | Context manager: `fcntl.flock(LOCK_EX)` on `~/.kde-avatar-manager/.lock` |

> [!IMPORTANT]
> All config I/O is serialized through `_db_lock()` using an exclusive advisory `fcntl` lock. This prevents corruption when the systemd timer fires concurrently with a user command.

---

### 4.3 [`db.py`](kdam/db.py) — Image Registry

**Responsibility:** JSON-backed registry (`images.json`) mapping resolved absolute paths → `ImageEntry`.

#### Data Classes

```mermaid
classDiagram
    class CropInfo {
        +int x
        +int y
        +int size
        +to_dict()
        +from_dict()
    }
    class ImageEntry {
        +bool configured
        +bool enabled
        +float weight
        +CropInfo|None crop
        +str|None last_used
        +bool suspended_by_dir
        +to_dict()
        +from_dict()
    }
    ImageEntry --> CropInfo
```

#### `ImageDB` — Key Interface

| Method | Description |
|--------|-------------|
| `has(path)` | Check if path is registered |
| `get(path)` | Return `ImageEntry` or `None` |
| `set(path, entry)` | Upsert an entry (key is resolved absolute path) |
| `remove(path)` | Delete registry entry |
| `all()` | Return copy of full registry dict |
| `active()` | Entries with `configured=True` AND `enabled=True` |
| `unconfigured()` | Entries with `configured=False` |
| `stale()` | Entries whose source file no longer exists on disk |
| `save()` | Atomic write via temp file swap under `_db_lock` |

> [!NOTE]
> All registry keys are **resolved absolute paths** (via `Path.resolve()`). This ensures symlinks and relative paths never cause duplicate entries.

---

### 4.4 [`scanner.py`](kdam/scanner.py) — Directory Scanner

**Responsibility:** Walk configured directories and discover new image files.

#### Supported Formats

`.jpg`, `.jpeg`, `.png`, `.gif`, `.bmp`, `.webp`, `.tiff`, `.tif`

#### Core Function

```
scan(config, db) → (new_images: list[str], stale_paths: list[str])
```

- Reads `config.directories`, skips disabled ones.
- Calls `_walk_directory(path, recursive)` — uses `os.walk` for recursive, `iterdir()` for flat.
- Validates each candidate with `_is_valid_image()` (Pillow `img.verify()`).
- Adds genuinely new paths to `db` as unconfigured (`configured=False, enabled=False`).
- Returns stale entries (in registry, missing on disk) — **does not remove them** (caller decides).

---

### 4.5 [`rotator.py`](kdam/rotator.py) — Rotation Engine

**Responsibility:** Select the next image, process it (crop + resize), apply via D-Bus, update state, log, and notify.

#### `process_image(source_path, crop) → Path`

1. Opens source with Pillow → converts to RGBA.
2. Clamps crop coordinates to image bounds (guards against image replacement with smaller files).
3. Crops → resizes to 256×256 (LANCZOS).
4. Writes to a temp file in `PROCESSED_DIR` (same filesystem as KDE data → avoids cross-device move issues).
5. **Returns temp path; caller is responsible for deletion.**

#### `rotate(config, db, quiet=False) → bool | None`

| Return | Meaning |
|--------|---------|
| `True` | Rotation succeeded |
| `False` | Rotation failed (missing file, D-Bus error) |
| `None` | Active pool is empty — caller should not retry |

Full cycle:
1. `get_next_image(config, db)` — pick via selected order.
2. Check file exists on disk.
3. `process_image()` → temp PNG.
4. `kde.set_avatar(processed)` — D-Bus call.
5. Update `entry.last_used`, `config.state`, save both.
6. Write rotation log entry + desktop notification (only if image actually changed).
7. Always delete temp file in `finally`.

#### Selection Orders — `get_next_image()`

| Order | Algorithm |
|-------|-----------|
| `random` | `random.choice()`, avoids repeating last image if > 1 candidate |
| `sequential` | Index modulo pool size; index saved in `config.state.current_index` |
| `weighted` | `random.choices()` with per-image `weight` |
| `lru` | Sort by `last_used` ASC (never-used = epoch 0, tie-broken randomly); pick from top-K pool |
| `deck` | Shuffle-bag: exhausts all images before reshuffling; new images inserted randomly mid-cycle |

#### Error Rate-Limiter

A 1-hour cooldown (`_ERROR_NOTIFY_COOLDOWN_SECS = 3600`) persisted to `~/.kde-avatar-manager/.last_error_notify` prevents notification spam when the systemd timer fires repeatedly into a broken D-Bus environment.

---

### 4.6 [`editor.py`](kdam/editor.py) — Crop Editor (PyQt5)

**Responsibility:** Themeable dark-studio PyQt5 GUI for selecting a square crop region with 4-corner L-bracket resizing, circular KDE preview, smooth Liquid Glass pill slider, and live component color customization.

#### Architecture

```mermaid
classDiagram
    class CropEditorWindow {
        +dict|None result_crop
        +bool _quit
        -str _theme
        -dict _custom_colors
        -dict _palette
        -QPixmap _display_pm
        -Image _fast_src
        -float _fast_scale
        +_apply_appearance(theme, colors, persist)
        +_open_theme_customizer()
        +_save()
        +_skip()
        +_quit_editor()
        +_reset_crop()
        +_on_crop_changed(x, y, size)
        +keyPressEvent()
    }
    class ImageCropWidget {
        +int crop_x
        +int crop_y
        +int crop_size
        +Signal crop_changed
        -str|None _drag_mode
        -tuple|None _vis_crop
        -QPixmap|None _scaled_pm
        +get_crop() dict
        +set_palette(palette)
        -_get_scaled_pixmap(dw, dh)
        -_crop_dirty_rect(vx, vy, vs)
        -_clamp()
        -_display_params()
        -_hit_zone(wx, wy)
        +paintEvent()
        +mousePressEvent()
        +mouseMoveEvent()
        +wheelEvent()
        +keyPressEvent()
    }
    class CirclePreview {
        -QPixmap _src_pm
        -QRect _src_rect
        -dict _palette
        +update_crop(crop)
        +set_palette(palette)
        +paintEvent()
    }
    class LiquidGlassSlider {
        +Signal valueChanged
        -int _value
        -float _visual_value
        -QTimer _anim_timer
        +setValue(value, animate)
        +snap_visual()
        +set_palette(palette)
        -_on_anim_tick()
        +paintEvent()
    }
    class ThemeStudioDialog {
        +selected_appearance()
        -_select_preset(key)
        -_pick_color(key, title)
        -_reset_overrides()
    }

    CropEditorWindow --> ImageCropWidget
    CropEditorWindow --> CirclePreview
    CropEditorWindow --> LiquidGlassSlider
    CropEditorWindow --> ThemeStudioDialog
```

#### Performance & Interaction Design

| Optimization / Feature | Detail |
|---|---|
| Display pixmap pre-scaling & DPR cache | Source downscaled once to ≤1800px at load; `_get_scaled_pixmap()` caches widget-size + HiDPI scaled copy so drag frames never rescale |
| Zero-PIL live preview | `CirclePreview` converts ≤800px source to `_src_pm` once and blits `_src_rect` directly inside a circular clip path |
| Opaque dirty-rect canvas painting | `Qt.WA_OpaquePaintEvent` avoids parent QSS repaints; drag updates paint only the union dirty rect via 4 scrim `QRectF`s + `OddEvenFill` corner mask |
| Jump-free drag & smooth slider | Subpixel `_vis_crop` float tracking + continuous `_corner_delta(u, v)` on all 4 corners + 60 fps (`16ms`) `_smooth_slider_step()` animation on `LiquidGlassSlider` |
| Dynamic theming | `resolve_editor_palette()` + `_build_studio_qss()` + `ThemeStudioDialog` update QSS and custom QPainter widgets live and persist to `config.json` |
| Qt message filtering | Custom handler silences `QFont::fromString` KDE noise |

#### Return Values of `open_crop_editor()`

| Return | Meaning |
|--------|---------|
| `dict {x, y, size}` | User saved a crop |
| `None` | User skipped (closed or clicked Skip) |
| `EDITOR_QUIT` | User clicked Quit (stop `configure-all` loop) |

`EDITOR_QUIT` is a typed singleton (`EditorQuit` class) so `mypy` can verify `result is EDITOR_QUIT` checks.

---

### 4.7 [`kde.py`](kdam/kde.py) — D-Bus / AccountsService Bridge

**Responsibility:** Set and read the KDE user avatar via the `org.freedesktop.Accounts` D-Bus interface.

| Function | Description |
|----------|-------------|
| `set_avatar(icon_path)` | Calls `org.freedesktop.Accounts.User.SetIconFile`; raises `RuntimeError` on D-Bus failure |
| `get_current_avatar()` | Reads `IconFile` property; returns `None` on failure |
| `backup_current_avatar(dest)` | Copies current avatar file to `dest`; returns `True/False` |

> [!NOTE]
> D-Bus path template: `/org/freedesktop/Accounts/User{uid}` (derived from `os.getuid()`). This is **exactly** the same call KDE System Settings makes internally — no root access is ever required.

---

### 4.8 [`notify.py`](kdam/notify.py) — Desktop Notifications

**Responsibility:** Fire-and-forget desktop notifications via `notify-send`.

- Silently skips if `notify-send` is not in `PATH`.
- Uses `subprocess.Popen` (non-blocking) to avoid blocking the main process.
- App name: `KDAM`, supports `urgency` levels (`normal`, `critical`).

---

### 4.9 [`backup.py`](kdam/backup.py) — Backup & Restore

**Responsibility:** Create and restore portable `.tar.gz` archives of the full KDAM state.

#### Backup Types

| Type | Contents |
|------|----------|
| `full` | `kdam_manifest.json` + `config.json` + `images.json` + `backup.png` + source images |
| `metadata_only` | manifest + `config.json` + `images.json` + `backup.png` (no image files) |
| `config_only` | manifest + `config.json` only |

#### Archive Layout

```
kdam_backup_YYYYMMDD_HHMMSS.tar.gz
├── kdam_manifest.json       # version, created_at, original_home, backup_type, …
├── config.json
├── images.json
├── backup.png
└── images/
    ├── 0001_portrait.jpg
    ├── 0002_selfie.png
    └── …
```

#### Restore — Key Features

- **Home path remapping**: `/home/olduser` → `/home/newuser` applied to all paths in `config.json` and `images.json`.
- **Filename collision handling**: If two archived images share the same basename (from different source dirs), they keep their indexed prefix (`0001_`, `0002_`) and a warning is printed.
- **Path traversal guard**: `dest_file.relative_to(img_dest_dir)` ensures extracted paths never escape the target directory.
- **Pre-restore backup**: Existing `backup.png` is renamed to `backup.png.pre-restore` before being overwritten.

---

### 4.10 [`_cli_shared.py`](kdam/_cli_shared.py) — Shared CLI Utilities

**Responsibility:** All utilities needed by multiple CLI modules; re-exported from `cli.py` for test compatibility.

#### Systemd Helpers

| Function | Description |
|----------|-------------|
| `_write_systemd_files(config)` | Generate `.service` and `.timer` files from current config |
| `_build_timer_directives(config)` | Return `(lines, description)` systemd `[Timer]` block |
| `_systemd(*args)` | Run `systemctl --user *args` |
| `_timer_active()` | Check if timer unit is currently active |
| `_kdam_bin()` | Resolve `kdam` binary path (shutil.which or fallback) |

#### Path & Image Utilities

| Function | Description |
|----------|-------------|
| `_resolve_image_path(query, db)` | Resolve a user query to an absolute registry path (fuzzy match + interactive disambiguation) |
| `_process_panic_image(src, crop)` | Crop+resize → write `processed/panic.png` + `backup.png` |
| `_do_panic_reset(config)` | Apply panic image via D-Bus (shared by `panic reset` and `toggle`) |
| `_ensure_backup()` | Snapshot current KDE avatar to `backup.png` if not yet present |
| `_log_replace_path(old, new)` | Line-aware path migration in `rotation.log` (avoids substring false positives) |
| `_write_log_entry(path)` | Append one ISO-8601 timestamped line to `rotation.log` under lock |
| `_parse_duration(s)` | Parse `"3h"`, `"1w"`, `"12d 13h 52m"` → `timedelta` |
| `_fmt_duration(td)` | Format `timedelta` → human string |

#### Shell Completion Providers

| Function | Completes |
|----------|-----------|
| `_complete_image_name` | Registered image names/paths + filesystem paths |
| `_complete_configured_dirs` | Directories in current config |
| `_complete_command_name` | Top-level kdam commands |
| `_complete_config_key` | Valid `rotation.*` and `editor.*` keys |
| `_complete_config_value` | Valid values for a given config key (rotation options, presets, hex samples) |

---

### 4.11 [`cli.py`](kdam/cli.py) — Root CLI Group & Leaf Commands

**Responsibility:** Defines the root `cli` Click group and all top-level leaf commands. Sub-groups (`config`, `dirs`, `panic`, `backup`) are registered here by being imported.

The root group is the Click entry point: `kdam = "kdam.cli:cli"`.

#### Commands Defined Directly in `cli.py`

| Command | Description |
|---------|-------------|
| `help [command]` | Rich-rendered full reference or per-command help |
| `scan` | Walk directories, register new images, report stale |
| `list [-p]` | Rich table of all registered images with status/crop/weight |
| `add <paths>` | Add images + open crop editor |
| `remove [paths] [--stale] [--all-unconfigured] [--delete-file]` | Remove from registry |
| `unconfigure <paths>` | Reset crop, return to unconfigured state |
| `rename <old> <new>` | Rename on disk + migrate all references (DB, config, log) |
| `edit <path>` | Re-open crop editor for an existing image |
| `configure [paths]` | Open crop editor for specified or all unconfigured images |
| `configure-all` | Batch crop editor for every unconfigured image |
| `set <path>` | Apply specific image immediately via D-Bus |
| `freeze [dur] [-i path]` | Freeze rotation indefinitely or for duration |
| `unfreeze [-r]` | Unfreeze; optional immediate rotation |
| `next [--count N] [--dry-run] [--quiet]` | Trigger rotation; used by systemd service |
| `status` | Full status display (timer, freeze, counts, next run time) |
| `log [-n N] [--all] [--desc] [--prune N]` | Rotation history |
| `resync` | Re-link registry after files moved in a file manager |
| `enable-image / disable-image` | Toggle individual image in rotation pool |
| `weight <path> <n>` | Set per-image weight for weighted-random mode |
| `enable / disable / toggle` | Install/start or stop/disable systemd timer |
| `completion [--shell bash|zsh|fish]` | Shell completion setup instructions |
| `uninstall [--purge] [-y]` | Stop timer, remove binary |

---

### 4.12 [`cli_config.py`](kdam/cli_config.py) — Config Sub-group

| Sub-command | Description |
|-------------|-------------|
| `config show` | Print full config as JSON |
| `config set <key> <value>` | Validate and set `rotation.*` or `editor.*` config fields; auto-reload systemd timer on schedule edits |

Config keys: `rotation.mode`, `rotation.order`, `rotation.interval`, `rotation.interval_hours`, `rotation.start_hour`, `rotation.times`, `rotation.weekday`, `rotation.lru_pool_size`, `editor.theme`, `editor.colors`, `editor.color.<part>`

---

### 4.13 [`cli_dirs.py`](kdam/cli_dirs.py) — Dirs Sub-group

| Sub-command | Description |
|-------------|-------------|
| `dirs list` | Show configured directories with status |
| `dirs add <path> [-r]` | Add directory (recursive or flat) |
| `dirs remove <path>` | Remove from scan config (images stay in registry) |
| `dirs toggle <path>` | Enable/disable scanning (images stay active) |
| `dirs edit <path>` | Show or change recursive flag |
| `dirs suspend <path>` | Disable scanning + pause all images from this dir (`suspended_by_dir=True`) |
| `dirs resume <path>` | Re-enable scanning + restore all dir-suspended images |

---

### 4.14 [`cli_panic.py`](kdam/cli_panic.py) — Panic Sub-group

| Sub-command | Description |
|-------------|-------------|
| `panic reset` | Apply panic image via D-Bus + disable rotation |
| `panic set <path> [--current] [--no-editor]` | Designate panic image; optionally snapshot current KDE avatar |
| `panic snapshot` | Capture current KDE avatar → `backup.png` |
| `panic edit` | Re-crop the panic image; syncs `processed/panic.png` + `backup.png` |
| `panic show` | Display configured panic image path + backup status |

---

### 4.15 [`cli_backup.py`](kdam/cli_backup.py) — Backup Sub-group

| Sub-command | Description |
|-------------|-------------|
| `backup create [path] [--no-images] [--config-only]` | Create `.tar.gz` archive |
| `backup info <archive>` | Inspect manifest without restoring |
| `backup restore <archive> [-d dir] [-f]` | Restore config, metadata, images |

---

### 4.16 [`cli_dedup.py`](kdam/cli_dedup.py) & [`dedup.py`](kdam/dedup.py) — Visual Duplicate Detection

**Responsibility:** Detect exact and crop/scale/flip-invariant duplicate images across registered libraries, external directories, and wildcards without false-matching distinct photos of the same person.

#### Sub-commands (`_DedupGroup` routes bare arguments to `scan`)

| Sub-command | Description |
|-------------|-------------|
| `dedup [scan] [targets...] [-d dir] [-L depth] [-s strict\|balanced\|relaxed] [--exact-only] [-i]` | Run duplicate scan with Rich live progress bars and optional auto/interactive resolution |
| `dedup ignore <img1> <img2>` | Persist pair whitelist edge in `dedup.db` |
| `dedup unignore <img1> <img2>` | Remove pair whitelist edge |
| `dedup ignored` | Display table of all whitelisted pairs |
| `dedup stats` | Show cached fingerprint counts, DB size, and ignored-pair count |
| `dedup prune` | Evict stale entries for missing files from `dedup.db` |

#### 3-Stage Matching Pipeline

1. **Exact Digest**: Group identical `(file_size, BLAKE2b)` files in $O(N)$.
2. **Multi-View Hash Candidate Index (`DedupDB`)**: Compute 10 crops/views (`full`, `flip`, `center80`, `center65`, `h_center75`, `v_center75`, `left80`, `right80`, `top80`, `bottom80`) of 64-bit `dHash` + `pHash`, cached in SQLite WAL (`~/.kde-avatar-manager/dedup.db`), searched via Multi-Index Hashing + vectorized NumPy / compiled `_dedup_accel.c` (`gcc -O3 -mpopcnt`).
3. **Geometric Verification**: OpenCV ORB keypoints + `estimateAffinePartial2D` RANSAC + aligned-overlap normalized cross-correlation (NCC) & gradient correlation to distinguish true crops/re-encodes from different poses.

---

## 5. Data Model

```mermaid
erDiagram
    CONFIG {
        json config_dot_json
    }
    ROTATION_CONFIG {
        string mode
        string order
        string interval
        int interval_hours
        int start_hour
        list times
        string weekday
        string lru_pool_size
    }
    DIRECTORY {
        string path
        bool recursive
        bool enabled
    }
    PANIC_CONFIG {
        string path
        dict crop
    }
    STATE {
        bool enabled
        int current_index
        string last_rotation
        string last_image_path
        bool frozen
        string frozen_until
        list deck
    }
    EDITOR_CONFIG {
        string theme
        dict colors
    }
    IMAGE_REGISTRY {
        json images_dot_json
    }
    IMAGE_ENTRY {
        bool configured
        bool enabled
        float weight
        int crop_x
        int crop_y
        int crop_size
        string last_used
        bool suspended_by_dir
    }
    DEDUP_DB {
        sqlite images
        sqlite ignored_pairs
    }

    CONFIG ||--|| ROTATION_CONFIG : "rotation"
    CONFIG ||--o{ DIRECTORY : "directories"
    CONFIG ||--|| PANIC_CONFIG : "panic"
    CONFIG ||--|| STATE : "state"
    CONFIG ||--|| EDITOR_CONFIG : "editor"
    IMAGE_REGISTRY ||--o{ IMAGE_ENTRY : "keyed by abs path"
```

---

## 6. Data Flow Diagrams

### 6.1 Normal Rotation Cycle

```mermaid
sequenceDiagram
    participant T as systemd timer
    participant N as kdam next --quiet
    participant C as config.py
    participant D as db.py
    participant R as rotator.py
    participant P as Pillow
    participant K as kde.py
    participant FS as Filesystem
    participant NF as notify.py

    T->>N: fires (OnCalendar / OnUnitActiveSec)
    N->>C: load_config()
    C-->>N: Config (with State)
    N->>N: Check enabled, frozen, freeze expiry
    N->>R: rotate(config, db)
    R->>D: db.active() → candidates
    R->>R: get_next_image() [random/lru/deck/etc]
    R->>P: process_image(path, crop)
    P-->>R: temp PNG (256×256)
    R->>K: set_avatar(temp_path)
    K->>K: D-Bus SetIconFile
    R->>D: db.set(path, entry) + db.save()
    R->>C: save_config(state)
    R->>FS: _write_log_entry(path)
    R->>NF: send("Avatar changed", name)
    R->>FS: temp_png.unlink()
```

### 6.2 Panic Reset Flow

```mermaid
sequenceDiagram
    participant U as User
    participant CLI as kdam panic reset
    participant C as config.py
    participant SH as _cli_shared.py
    participant P as Pillow
    participant K as kde.py
    participant SD as systemd

    U->>CLI: kdam panic reset
    CLI->>C: load_config()
    CLI->>SH: _do_panic_reset(config)
    SH->>SH: resolve panic source (config.panic.path or backup.png)
    SH->>P: _process_panic_image(src, crop)
    P-->>SH: processed/panic.png (256×256)
    SH->>K: set_avatar(panic.png)
    SH->>C: save_config()
    CLI->>C: config.state.enabled = False; save_config()
    CLI->>SD: systemctl --user stop kde-avatar-rotate.timer
    CLI-->>U: ✓ Panic reset applied
```

### 6.3 Crop Editor Integration

```mermaid
sequenceDiagram
    participant CLI as kdam add / configure
    participant E as editor.py
    participant C as config.py
    participant QA as QApplication
    participant W as CropEditorWindow
    participant IC as ImageCropWidget
    participant CP as CirclePreview
    participant LS as LiquidGlassSlider
    participant PIL as Pillow

    CLI->>E: open_crop_editor(path, initial_crop, progress)
    E->>PIL: Image.open(path)
    E->>PIL: resize display_pm (≤1800px) + fast_src (≤800px)
    E->>C: load_config().editor (theme + custom colors)
    E->>QA: QApplication.instance() or new
    E->>W: CropEditorWindow(path, initial_crop, progress)
    W->>IC: ImageCropWidget(pil_image, display_pm, palette)
    W->>CP: CirclePreview(fast_src, fast_scale, palette)
    W->>LS: LiquidGlassSlider(palette)
    W->>QA: show() + exec_()
    IC->>IC: User drags box / corners / wheel (dirty rects)
    IC-->>CP: crop_changed signal
    IC-->>LS: smooth 60fps pill animation
    CP->>CP: paintEvent (cached QPixmap blit + circle clip)
    W->>C: save_config() if Theme customized via 🎨 Theme
    W->>W: _save() on Enter / Save Crop button
    W-->>E: result_crop = {x, y, size}
    E-->>CLI: dict | None | EDITOR_QUIT
```

### 6.4 Backup & Restore Flow

```mermaid
flowchart LR
    subgraph Create
        A["kdam backup create"] --> B["collect images.json\nconfig.json\nbackup.png\nsource images"]
        B --> C["write kdam_manifest.json"]
        C --> D[".tar.gz archive"]
    end

    subgraph Restore
        D --> E["kdam backup restore"]
        E --> F["read manifest\ndetect old_home vs new_home"]
        F --> G["extract config.json\n+ remap paths"]
        F --> H["extract images.json\n+ remap paths"]
        F --> I["extract images/\nto dest dir"]
        G --> J["save_config()"]
        H --> K["write images.json\natomically"]
        I --> K
    end
```

---

## 7. File System Layout at Runtime

```
~/.kde-avatar-manager/          (mode 0700)
├── config.json                 # Config dataclass (rotation, dirs, panic, state, editor)
├── images.json                 # ImageDB: abs_path → ImageEntry
├── dedup.db                    # SQLite WAL perceptual hash cache & ignored_pairs
├── _dedup_accel.so             # Optional compiled C POPCNT library (built on demand)
├── backup.png                  # Snapshot of original KDE avatar (panic fallback)
├── .lock                       # Advisory fcntl lock file
├── .last_error_notify          # Timestamp of last error notification (rate limiter)
├── processed/
│   ├── panic.png               # Cropped+resized panic image (persisted)
│   └── *.png                   # Temp files from in-progress rotations (cleaned up)
└── logs/
    └── rotation.log            # Append-only log: "ISO8601 | /abs/path/to/image\n"

~/.config/systemd/user/
├── kde-avatar-rotate.service   # Oneshot service: kdam next --quiet
└── kde-avatar-rotate.timer     # Calendar/interval timer
```

---

## 8. Concurrency & Safety Model

```mermaid
flowchart TD
    A["systemd timer fires\n(kdam next)"]
    B["User runs kdam command"]
    C["_db_lock()\nfcntl.LOCK_EX on .lock"]
    D["Read config.json\nimages.json"]
    E["Modify in memory"]
    F["Write to .tmp file"]
    G["os.rename(.tmp → target)\natomic on Linux"]
    H["Release lock"]

    A --> C
    B --> C
    C --> D --> E --> F --> G --> H
```

**Key safety properties:**

- **Mutual exclusion**: `fcntl.flock(LOCK_EX)` on `~/.kde-avatar-manager/.lock` serializes all reads and writes, whether from the systemd timer or the user's terminal.
- **Atomic writes**: All JSON files are written to a `.tmp` sibling then `os.rename()`'d into place, so a crash mid-write never leaves a corrupt file.
- **Corrupt file handling**: If `config.json` or `images.json` is corrupt (invalid JSON), it is renamed to `.json.corrupt` and defaults are loaded.
- **Temp file cleanup**: `cleanup_temp_files()` removes stale temp PNGs from `processed/` on every `ensure_dirs()` call.
- **TOCTOU guard in rename**: `os.open(O_CREAT | O_EXCL)` atomically claims the destination slot before `shutil.move()`, preventing races between existence check and rename.

---

## 9. Systemd Integration

### Unit Files

KDAM generates its own user-scoped systemd units in `~/.config/systemd/user/`:

**Service** (`kde-avatar-rotate.service`):
```ini
[Unit]
Description=KDE Avatar Auto-Rotator
After=plasma-plasmashell.service
Wants=plasma-plasmashell.service

[Service]
Type=oneshot
ExecStart=/home/user/.local/bin/kdam next --quiet
```

**Timer** (`kde-avatar-rotate.timer`) — dynamically generated from config:

| Rotation mode | Systemd directive example |
|---------------|--------------------------|
| `daily` | `OnCalendar=daily` |
| `weekly` | `OnCalendar=Mon *-*-* 00:00:00` |
| `monthly` | `OnCalendar=*-*-01 00:00:00` |
| `times` | `OnCalendar=*-*-* 08:00:00` (repeated per time) |
| `interval` (clock-aligned, e.g. 6h) | `OnCalendar=*-*-* 00,06,12,18:00:00` |
| `interval` (arbitrary, e.g. 45m) | `OnBootSec=1min` + `OnUnitActiveSec=45m` |

All timer modes add `Persistent=true` (catches missed fires) and `RandomizedDelaySec=30s` (avoids thundering herd on multi-user systems).

### Lifecycle Commands

| Command | Effect |
|---------|--------|
| `kdam enable` | Write unit files → `daemon-reload` → `enable --now` timer |
| `kdam disable` | `stop` + `disable` timer |
| `kdam toggle` | If timer active: `panic reset` + `disable`; if inactive: `enable` |
| `config set rotation.*` | Rewrites timer file → `daemon-reload` → `restart` timer (auto, if active) |

---

## 10. Rotation Modes & Selection Orders

### Rotation Modes (Schedule)

```mermaid
flowchart LR
    M{rotation.mode}
    M -->|daily| D["midnight every day\nOnCalendar=daily"]
    M -->|interval| I["every N minutes/hours/days\nclock-aligned if even-hour divisor of 24"]
    M -->|times| T["specific HH:MM times\nOnCalendar per time"]
    M -->|weekly| W["once per week\nspecified weekday"]
    M -->|monthly| MO["1st of month\nOnCalendar=*-*-01 00:00:00"]
```

### Selection Orders (Pool)

```mermaid
flowchart TD
    O{rotation.order}
    O -->|random| R["Uniform random\nAvoids immediate repeat"]
    O -->|sequential| S["Deterministic index\nSaved in state.current_index"]
    O -->|weighted| W["Weighted random.choices()\nPer-image weight field"]
    O -->|lru| L["Sort by last_used ASC\nTop-K pool (10-50, 15% default)\nWeighted within pool"]
    O -->|deck| D["Shuffle-bag cycle\nEach image once before reshuffle\nNew images inserted mid-cycle"]
```

---

## 11. CLI Command Reference Tree

```
kdam
├── help [command_name...]
├── scan
├── list [-p]
├── add <paths...> [--no-editor]
├── remove [paths] [--stale] [--all-unconfigured] [--delete-file]
├── unconfigure <paths...>
├── rename <old> <new>
├── edit <path>
├── configure [paths...]
├── configure-all
├── set <path>
├── freeze [duration] [-i path]
├── unfreeze [-r]
├── next [--quiet] [-c N] [--dry-run]
├── status
├── log [-n N] [--all] [--desc] [--prune N]
├── resync
├── enable-image <path>
├── disable-image <path>
├── weight <path> <n>
├── enable
├── disable
├── toggle
├── completion [--shell bash|zsh|fish]
├── uninstall [--purge] [-y]
│
├── config
│   ├── show
│   └── set <key> <value>
│
├── dirs
│   ├── list
│   ├── add <path> [-r]
│   ├── remove <path>
│   ├── toggle <path>
│   ├── edit <path> [--recursive|--no-recursive]
│   ├── suspend <path>
│   └── resume <path>
│
├── panic
│   ├── reset
│   ├── set [path] [--current] [--no-editor]
│   ├── snapshot
│   ├── edit
│   └── show
│
├── dedup
│   ├── scan [targets...] [-d dir] [-L depth] [-s strict|balanced|relaxed] [--exact-only] [-i]
│   ├── ignore <img1> <img2>
│   ├── unignore <img1> <img2>
│   ├── ignored
│   ├── stats
│   └── prune
│
└── backup
    ├── create [path] [--no-images] [--config-only]
    ├── info <archive>
    └── restore <archive> [-d dir] [-f]
```

---

## 12. Dependency Graph

```mermaid
flowchart TD
    cli["cli.py\n(root group + commands)"]
    cli_config["cli_config.py"]
    cli_dirs["cli_dirs.py"]
    cli_panic["cli_panic.py"]
    cli_backup["cli_backup.py"]
    cli_dedup["cli_dedup.py"]
    shared["_cli_shared.py"]
    config["config.py"]
    db["db.py"]
    scanner["scanner.py"]
    rotator["rotator.py"]
    editor["editor.py"]
    dedup["dedup.py"]
    kde["kde.py"]
    notify["notify.py"]
    backup["backup.py"]

    cli --> shared
    cli --> config
    cli --> db
    cli --> rotator
    cli --> scanner
    cli --> editor

    cli_config --> shared
    cli_config --> config
    cli_dirs --> shared
    cli_dirs --> config
    cli_panic --> shared
    cli_panic --> kde
    cli_backup --> backup
    cli_backup --> shared
    cli_dedup --> dedup
    cli_dedup --> shared
    cli_dedup --> db

    shared --> config
    shared --> db
    shared --> kde
    shared --> notify
    shared --> scanner

    rotator --> config
    rotator --> db
    rotator --> kde
    rotator --> notify

    db --> config
    scanner --> config
    scanner --> db
    backup --> config
    backup --> db
    editor --> config
    dedup --> config
    dedup --> db
    dedup --> scanner

    editor --> PIL["Pillow\nPyQt5"]
    rotator --> PIL
    scanner --> PIL
    dedup --> cv2np["Pillow / OpenCV\nNumPy / SQLite"]
    kde --> dbus["dbus-python"]
    notify --> notifysend["notify-send\n(subprocess)"]
    cli --> click["click\nrich"]
```

### External Dependencies

| Package | Version | Used For |
|---------|---------|----------|
| `click` | ≥ 8.0 | CLI framework, argument parsing, shell completion |
| `Pillow` | ≥ 9.0 | Image open/crop/resize/verify |
| `numpy` | ≥ 1.24 | Vectorized bit-popcount & hash comparisons in `dedup` |
| `opencv-python-headless` | ≥ 4.8 | ORB feature matching & RANSAC geometric proof in `dedup` |
| `rich` | ≥ 12.0 | Rich terminal output (tables, panels, progress bars, colors) |
| `PyQt5` | ≥ 5.15 | Crop editor studio GUI |
| `dbus-python` | any | D-Bus connection to `org.freedesktop.Accounts` |

---

## 13. Test Suite

Located in [`tests/`](tests/), using `pytest` + `hypothesis`.

| Test File | Coverage Area |
|-----------|--------------|
| `test_config.py` | Config & EditorConfig load/save, corrupt handling, `editor.*` CLI validation |
| `test_db.py` | ImageDB CRUD, stale detection, atomic save |
| `test_scanner.py` | Directory walking, image validation, new/stale detection |
| `test_rotator.py` | All selection orders, freeze logic, process_image, error rate-limiter |
| `test_editor.py` | CropEditorWindow, LiquidGlassSlider, themes/QSS, corner drag continuity, EDITOR_QUIT |
| `test_dedup.py` | 3-stage duplicate detection, target collection, ignore whitelist, dedup CLI |
| `test_cli.py` | CLI command smoke tests |
| `test_cli_extended.py` | Extended CLI scenarios |
| `test_backup.py` | Create/restore cycle, path remapping, conflict handling |
| `test_dbus_integration.py` | D-Bus mocking/integration |
| `test_e2e.py` | End-to-end rotation scenarios |
| `test_fuzz_and_smoke.py` | Hypothesis-based fuzz tests |
| `test_healthcheck.py` | System state health checks |
| `test_option_audit.py` | CLI option completeness audit |
| `test_systemd_consistency.py` | Systemd unit file generation consistency |
| `test_uninstall.py` | Uninstall command behavior |
| `conftest.py` | Shared fixtures |
| `helpers.py` | Test utility functions |

---

## 14. Technology Stack

| Layer | Technology |
|-------|------------|
| Language | Python 3.11+ |
| CLI framework | [Click](https://click.palletsprojects.com/) ≥ 8.0 |
| Terminal UI | [Rich](https://rich.readthedocs.io/) ≥ 12.0 |
| Image processing | [Pillow](https://pillow.readthedocs.io/) ≥ 9.0, [OpenCV](https://opencv.org/) ≥ 4.8, [NumPy](https://numpy.org/) ≥ 1.24 |
| Dedup index & accel | SQLite WAL (`dedup.db`) + optional compiled C (`_dedup_accel.c` / `-mpopcnt`) |
| Crop editor GUI | [PyQt5](https://riverbankcomputing.com/software/pyqt/) ≥ 5.15 |
| KDE D-Bus integration | [dbus-python](https://dbus.freedesktop.org/doc/dbus-python/) |
| Desktop notifications | `notify-send` (subprocess, optional) |
| Scheduling | `systemd --user` (timer + service) |
| Persistence | JSON files + `fcntl` advisory locking |
| Build system | setuptools ≥ 61 (`pyproject.toml`) |
| Testing | pytest ≥ 7.0 + hypothesis ≥ 6.0 |
| Type checking | mypy ≥ 1.0 |
| Linting & formatting | ruff (`E`, `F`, `I`, `B`, `UP` + `ruff format`) |
| CI | GitHub Actions (`.github/workflows/ci.yml` — Python 3.11 / 3.12 / 3.13 + `xvfb`) |
