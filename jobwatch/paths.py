"""Where everything lives. Local data stays outside any folder that syncs."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BUILD_DIR = Path(__file__).resolve().parent.parent


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value) if value else default


def default_local_home() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return _env_path("JOB_WATCH_HOME", Path(base) / "job-watch")


def default_files_dir() -> Path:
    """Your own files: the settings, the rulebook, the workbook, and the posting files.
    This folder may sync."""
    return _env_path("JOB_WATCH_FILES", Path.home() / "Job Watch")


def sync_roots() -> list[Path]:
    """Folders that sync off this PC. Local data must never sit under one."""
    roots = [Path.home() / "Google Drive", Path.home() / "OneDrive"]
    for name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        if os.environ.get(name):
            roots.append(Path(os.environ[name]))
    return roots


def is_under(path: Path, root: Path) -> bool:
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
    except ValueError:
        return False
    return True


class SyncFolderError(RuntimeError):
    pass


def assert_not_synced(path: Path, roots: list[Path] | None = None) -> Path:
    for root in sync_roots() if roots is None else roots:
        if is_under(path, root):
            raise SyncFolderError(
                f"Local data folder {path} is inside the sync folder {root}. A sync app can "
                "lock or copy the database mid-write. Choose a folder that doesn't sync.")
    return Path(path)


@dataclass(frozen=True)
class Paths:
    """One run's file layout. `data_dir` is the local home in live mode and a
    `dryrun` folder under it otherwise, so test runs never touch live state."""

    rulebook: Path
    sources: Path
    watch_workbook: Path
    packets: Path
    data_dir: Path

    @property
    def store(self) -> Path:
        return self.data_dir / "jobwatch.sqlite"

    @property
    def feed(self) -> Path:
        return self.data_dir / "feed" / "job_watch_feed.csv"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def eml_dir(self) -> Path:
        return self.data_dir / "eml"

    @property
    def temp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def recordings(self) -> Path:
        return self.data_dir / "recordings"

    @property
    def screen_cwd(self) -> Path:
        """Empty working folder for the headless screener call."""
        return self.data_dir / "screen_cwd"

    @property
    def lock_file(self) -> Path:
        return self.data_dir / "tick.lock"


def build_paths(*, live: bool, local_home: Path | None = None,
                files: Path | None = None, check_sync: bool = True) -> Paths:
    home = Path(local_home) if local_home else default_local_home()
    if check_sync:
        assert_not_synced(home)
    files = Path(files) if files else default_files_dir()
    data_dir = home if live else home / "dryrun"
    return Paths(
        rulebook=files / "rulebook.md",
        sources=files / "sources.toml",
        watch_workbook=files / "job_watch.xlsx",
        packets=(files / "packets") if live else data_dir / "packets",
        data_dir=data_dir,
    )
