"""Configuration management for kde-avatar-manager.

All runtime data lives in ~/.kde-avatar-manager/ — independent of where the
project source directory is located.  Moving the project only requires re-running
install.sh from the new location to refresh the binary in ~/.local/bin/kdam.
"""

import contextlib
import fcntl
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

# ── Paths ─────────────────────────────────────────────────────────────────────

CONFIG_DIR: Path = Path.home() / ".kde-avatar-manager"
CONFIG_FILE: Path = CONFIG_DIR / "config.json"
IMAGES_FILE: Path = CONFIG_DIR / "images.json"
DEDUP_DB_FILE: Path = CONFIG_DIR / "dedup.db"
PROCESSED_DIR: Path = CONFIG_DIR / "processed"
BACKUP_FILE: Path = CONFIG_DIR / "backup.png"
LOGS_DIR: Path = CONFIG_DIR / "logs"
LOG_FILE: Path = LOGS_DIR / "rotation.log"
_LOCK_FILE: Path = CONFIG_DIR / ".lock"

# ── Avatar output ─────────────────────────────────────────────────────────────

AVATAR_SIZE: int = 256  # px — KDE AccountsService avatar dimension


def cleanup_temp_files() -> None:
    """Silently remove any stray temporary files in PROCESSED_DIR.

    Only panic.png is kept. Stray temporary files from interrupted
    rotations or unexpected process kills are cleaned automatically.
    """
    if not PROCESSED_DIR.exists():
        return
    panic_png = (PROCESSED_DIR / "panic.png").resolve()
    try:
        for p in PROCESSED_DIR.iterdir():
            if p.is_file() and p.resolve() != panic_png:
                p.unlink(missing_ok=True)
    except Exception:
        pass


def ensure_dirs() -> None:
    """Create all runtime directories if they don't exist and clean stray temp files."""
    CONFIG_DIR.mkdir(mode=0o700, exist_ok=True)
    try:
        CONFIG_DIR.chmod(0o700)
    except Exception:
        pass
    PROCESSED_DIR.mkdir(exist_ok=True)
    LOGS_DIR.mkdir(exist_ok=True)
    cleanup_temp_files()


@contextlib.contextmanager
def _db_lock():
    """Exclusive advisory lock around any read-modify-write on the data files.

    Uses fcntl.flock on ~/.kde-avatar-manager/.lock so concurrent kdam calls
    (e.g. systemd timer firing while the user runs a command) cannot corrupt
    images.json or config.json.  The lock is released automatically on exit.
    """
    CONFIG_DIR.mkdir(exist_ok=True)  # only need CONFIG_DIR to exist for the lock file
    with _LOCK_FILE.open("a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


# ── Data classes ──────────────────────────────────────────────────────────────


@dataclass
class Directory:
    path: str
    recursive: bool = False
    enabled: bool = True

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Directory":
        return cls(
            path=d["path"],
            recursive=d.get("recursive", False),
            enabled=d.get("enabled", True),
        )


@dataclass
class PanicConfig:
    """Panic reset configuration.  path=None means use the auto-snapshot backup."""

    path: str | None = None
    crop: dict | None = None  # {"x": int, "y": int, "size": int}

    def to_dict(self) -> dict:
        return {"path": self.path, "crop": self.crop}

    @classmethod
    def from_dict(cls, d: dict) -> "PanicConfig":
        return cls(path=d.get("path"), crop=d.get("crop"))


@dataclass
class RotationConfig:
    mode: str = "daily"  # "daily" | "interval" | "times" | "weekly" | "monthly"
    order: str = "random"  # "sequential" | "random" | "weighted" | "lru" | "deck"
    interval_hours: int = 24  # integer hours for simple intervals (legacy & quick)
    interval: str = ""  # flexible duration (e.g. "6h", "45m", "12d 13h 52m")
    start_hour: int = 0  # anchor hour (0-23) for clock-aligned intervals (e.g. 0 -> 00:00, 06:00...)
    times: list[str] = field(default_factory=list)  # list of "HH:MM" clock times for "times" mode
    weekday: str = "mon"  # "mon".."sun" for "weekly" mode
    lru_pool_size: str = "default"  # "default" or integer string (e.g. "15")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "RotationConfig":
        raw_times = d.get("times", [])
        if isinstance(raw_times, str):
            times_list = [t.strip() for t in raw_times.split(",") if t.strip()]
        else:
            times_list = list(raw_times)

        return cls(
            mode=d.get("mode", "daily"),
            order=d.get("order", "random"),
            interval_hours=max(1, int(d.get("interval_hours", 24))),
            interval=str(d.get("interval", "")).strip(),
            start_hour=max(0, min(23, int(d.get("start_hour", 0)))),
            times=times_list,
            weekday=str(d.get("weekday", "mon")).strip().lower(),
            lru_pool_size=str(d.get("lru_pool_size", "default")),
        )


# ── Crop editor themes ────────────────────────────────────────────────────────

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")

EDITOR_COLOR_KEYS: tuple[tuple[str, str, str], ...] = (
    ("window_bg", "Window Background", "Surfaces & Chrome"),
    ("card_bg", "Sidebar & Header Card", "Surfaces & Chrome"),
    ("panel_bg", "Inner Cards & Canvas", "Surfaces & Chrome"),
    ("button_bg", "Secondary Buttons", "Surfaces & Chrome"),
    ("border", "Borders & Dividers", "Surfaces & Chrome"),
    ("accent", "Primary Accent", "Accents & Text"),
    ("accent_secondary", "Secondary Accent", "Accents & Text"),
    ("text_primary", "Primary Text", "Accents & Text"),
    ("text_muted", "Labels & Hint Text", "Accents & Text"),
    ("danger", "Quit / Danger Accent", "Accents & Text"),
    ("crop_border", "Crop Frame Border", "Crop Overlays"),
    ("crop_handles", "Corner Handles", "Crop Overlays"),
    ("circle_guide", "Circular Avatar Guide", "Crop Overlays"),
    ("scrim", "Outer Dim Scrim", "Crop Overlays"),
    ("gridlines", "Rule-of-Thirds Grid", "Crop Overlays"),
)

EDITOR_THEMES: dict[str, dict[str, str]] = {
    "obsidian": {
        "window_bg": "#0f1116",
        "card_bg": "#161922",
        "panel_bg": "#1c202b",
        "button_bg": "#212633",
        "border": "#242936",
        "accent": "#3daee9",
        "accent_secondary": "#6384ff",
        "text_primary": "#f3f6fc",
        "text_muted": "#8f9bb3",
        "danger": "#e58e8e",
        "crop_border": "#f0f4fc",
        "crop_handles": "#ffffff",
        "circle_guide": "#5cc8ff",
        "scrim": "#07090d",
        "gridlines": "#ffffff",
    },
    "midnight": {
        "window_bg": "#06080d",
        "card_bg": "#0c1018",
        "panel_bg": "#121723",
        "button_bg": "#171e2d",
        "border": "#1f293d",
        "accent": "#0ea5e9",
        "accent_secondary": "#8b5cf6",
        "text_primary": "#f8fafc",
        "text_muted": "#94a3b8",
        "danger": "#f87171",
        "crop_border": "#e2e8f0",
        "crop_handles": "#ffffff",
        "circle_guide": "#38bdf8",
        "scrim": "#030509",
        "gridlines": "#e2e8f0",
    },
    "amethyst": {
        "window_bg": "#120e18",
        "card_bg": "#1a1424",
        "panel_bg": "#231b30",
        "button_bg": "#2b213a",
        "border": "#36294a",
        "accent": "#c084fc",
        "accent_secondary": "#f472b6",
        "text_primary": "#faf5ff",
        "text_muted": "#b4a3cb",
        "danger": "#fb7185",
        "crop_border": "#f3e8ff",
        "crop_handles": "#ffffff",
        "circle_guide": "#e879f9",
        "scrim": "#09060e",
        "gridlines": "#f5d0fe",
    },
    "emerald": {
        "window_bg": "#0b1210",
        "card_bg": "#111c19",
        "panel_bg": "#162621",
        "button_bg": "#1c302a",
        "border": "#243d36",
        "accent": "#10b981",
        "accent_secondary": "#06b6d4",
        "text_primary": "#ecfdf5",
        "text_muted": "#88a99e",
        "danger": "#f87171",
        "crop_border": "#d1fae5",
        "crop_handles": "#ffffff",
        "circle_guide": "#34d399",
        "scrim": "#050908",
        "gridlines": "#d1fae5",
    },
    "amber": {
        "window_bg": "#14100d",
        "card_bg": "#1e1813",
        "panel_bg": "#272019",
        "button_bg": "#322820",
        "border": "#413328",
        "accent": "#f59e0b",
        "accent_secondary": "#f97316",
        "text_primary": "#fffbeb",
        "text_muted": "#b8a391",
        "danger": "#fb7185",
        "crop_border": "#fef3c7",
        "crop_handles": "#ffffff",
        "circle_guide": "#fbbf24",
        "scrim": "#0a0705",
        "gridlines": "#fde68a",
    },
    "daylight": {
        "window_bg": "#e8edf4",
        "card_bg": "#ffffff",
        "panel_bg": "#f3f6fb",
        "button_bg": "#e4eaf4",
        "border": "#cfd9e8",
        "accent": "#2563eb",
        "accent_secondary": "#0284c7",
        "text_primary": "#0f172a",
        "text_muted": "#475569",
        "danger": "#dc2626",
        "crop_border": "#0f172a",
        "crop_handles": "#2563eb",
        "circle_guide": "#0284c7",
        "scrim": "#0f172a",
        "gridlines": "#ffffff",
    },
}

EDITOR_THEME_LABELS: dict[str, str] = {
    "obsidian": "Obsidian",
    "midnight": "Midnight",
    "amethyst": "Amethyst",
    "emerald": "Emerald",
    "amber": "Amber",
    "daylight": "Daylight",
}


def normalize_hex_color(value: str) -> str | None:
    """Validate and normalize #RGB / #RRGGBB to lowercase #rrggbb, or None."""
    s = value.strip()
    if not _HEX_COLOR_RE.match(s):
        return None
    if len(s) == 4:
        return "#" + "".join(ch * 2 for ch in s[1:]).lower()
    return s.lower()


@dataclass
class EditorConfig:
    """Visual theme preset and per-component hex color overrides for crop editor."""

    theme: str = "obsidian"
    colors: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"theme": self.theme, "colors": dict(self.colors)}

    @classmethod
    def from_dict(cls, d: dict) -> "EditorConfig":
        raw_theme = str(d.get("theme", "obsidian")).strip().lower() or "obsidian"
        raw_colors = d.get("colors", {})
        colors: dict[str, str] = {}
        if isinstance(raw_colors, dict):
            for k, v in raw_colors.items():
                if isinstance(k, str) and isinstance(v, str) and v.strip():
                    colors[k.strip()] = v.strip()
        return cls(theme=raw_theme, colors=colors)


@dataclass
class State:
    enabled: bool = True
    current_index: int = 0  # pointer for sequential rotation
    last_rotation: str | None = None  # ISO-8601 datetime string
    last_image_path: str | None = None  # Source path of currently applied rotation image
    frozen: bool = False  # True = rotation paused
    frozen_until: str | None = None  # ISO-8601 end time; None = indefinite
    deck: list[str] = field(default_factory=list)  # Remaining images in current deck cycle

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "State":
        return cls(
            enabled=d.get("enabled", True),
            current_index=d.get("current_index", 0),
            last_rotation=d.get("last_rotation"),
            last_image_path=d.get("last_image_path"),
            frozen=d.get("frozen", False),
            frozen_until=d.get("frozen_until"),
            deck=list(d.get("deck", [])),
        )


@dataclass
class Config:
    rotation: RotationConfig = field(default_factory=RotationConfig)
    directories: list[Directory] = field(default_factory=list)
    panic: PanicConfig = field(default_factory=PanicConfig)
    state: State = field(default_factory=State)
    editor: EditorConfig = field(default_factory=EditorConfig)

    def to_dict(self) -> dict:
        return {
            "rotation": self.rotation.to_dict(),
            "directories": [d.to_dict() for d in self.directories],
            "panic": self.panic.to_dict(),
            "state": self.state.to_dict(),
            "editor": self.editor.to_dict(),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Config":
        return cls(
            rotation=RotationConfig.from_dict(d.get("rotation", {})),
            directories=[Directory.from_dict(x) for x in d.get("directories", [])],
            panic=PanicConfig.from_dict(d.get("panic", {})),
            state=State.from_dict(d.get("state", {})),
            editor=EditorConfig.from_dict(d.get("editor", {})),
        )


# ── I/O ───────────────────────────────────────────────────────────────────────


def load_config() -> Config:
    """Load config from disk (exclusive lock).  Returns defaults if missing or corrupt.

    If the file exists but is corrupt (invalid JSON), it is renamed to
    config.json.corrupt so the user can inspect it, and defaults are loaded.
    """
    with _db_lock():
        if CONFIG_FILE.exists():
            try:
                with CONFIG_FILE.open() as f:
                    data = json.load(f)
                return Config.from_dict(data)
            except json.JSONDecodeError:
                # Preserve the corrupt file for user inspection
                corrupt = CONFIG_FILE.with_suffix(".json.corrupt")
                try:
                    CONFIG_FILE.rename(corrupt)
                    print(
                        f"⚠ {CONFIG_FILE} was corrupt — renamed to {corrupt.name}",
                        file=sys.stderr,
                    )
                except OSError:
                    pass
            except Exception:
                pass  # other I/O errors — fall through to defaults
    return Config()


def save_config(config: Config) -> None:
    """Persist config to disk atomically (exclusive lock + temp-file swap)."""
    with _db_lock():
        ensure_dirs()
        tmp = CONFIG_FILE.with_suffix(".tmp")
        try:
            with tmp.open("w") as f:
                json.dump(config.to_dict(), f, indent=2)
            tmp.replace(CONFIG_FILE)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
