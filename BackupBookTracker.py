#!/usr/bin/env python3
"""
Back up Book Tracker: the code and the database, as two separate files.

    ./BackupBookTracker.sh                      Linux / macOS
    .\\BackupBookTracker.ps1                     Windows
    python BackupBookTracker.py [--note "what changed"] [--backup-dir DIR]

Where backups go is set in config.ini (see `python BookTrackerApp.py paths`):

    [backup]
    dir = /path/to/backups

The first time, if it isn't set, you're asked for a folder and it's saved
there. BOOKTRACKER_BACKUP_DIR or --backup-dir override it for one run.

Each run writes, named <project>-v<version>-<ISO date>:
    BookTracker-v<version>-<YYYY-MM-DD>.tar.gz     the code (no venv, caches,
        binaries, database, logs or API keys); once per version -- if that
        version is already backed up, the code is skipped
    BookTrackerDB-v<version>-<YYYY-MM-DD>.tar.gz   BookTracker.db (+ .last-sync);
        one per day, replaced only if the data changed since
    about-this-backup-BookTracker.txt              log of every backup, newest
        first (a copy is also inside the code backup)
    RestoreBookTracker.py / .sh / .ps1             so a restore can run straight
        from the backup folder, even on a machine without Book Tracker

All paths inside the archives are relative. The database is copied with
SQLite's backup API, so it's safe to run while the server is running.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 11):
    sys.exit("Book Tracker needs Python 3.11 or newer.")

import argparse
import datetime
import fnmatch
import hashlib
import io
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))
import BookTrackerCfg as config  # noqa: E402
from BookTrackerVer import VERSION  # noqa: E402

PROJECT = "BookTracker"
DB_PREFIX = "BookTrackerDB"
LOG_NAME = "about-this-backup-BookTracker.txt"
RESTORE_FILES = ("RestoreBookTracker.py", "RestoreBookTracker.sh", "RestoreBookTracker.ps1")
DB_MEMBER = config.DB_FILENAME
SYNC_MEMBER = DB_MEMBER + ".last-sync"

# Left out of the code backup. Matched against each path relative to the
# app folder, and against its last part.
EXCLUDE = (
    "venv", ".venv", "env", "__pycache__", "*.pyc", "*.pyo",              # Python env / caches
    "BookTracker.db*", "booktracker.db*", "lnrelease.db*", "*.last-sync",  # the database (own backup)
    "*.apikey", "config.ini", "*.env", ".env*",                           # secrets
    "Logs", "*.log",                                                      # logs (hold book titles)
    "*.existing", "*.existing-*",                                         # set aside by a restore
    "*.exe", "*.dll", "*.so", "*.dylib", "*.apk", "*.aab", "*.avd",       # binaries / emulators
    ".DS_Store", "Thumbs.db",
)

LOG_HEADER = """\
ABOUT THIS BACKUP: BookTracker code base and database
=====================================================
Backups are listed newest first. Names: <Project>-v<version>-<ISO date>.tar.gz; paths inside are relative.
  BookTracker-v<version>-<date>.tar.gz    the code (git history included).
      Excluded: venv/, __pycache__/*.pyc and other binaries, emulators, the database,
      API keys (*.apikey, config.ini) and Logs/.
  BookTrackerDB-v<version>-<date>.tar.gz  the database: BookTracker.db + BookTracker.db.last-sync.
Restore code + database:  run RestoreBookTracker.sh (Linux/macOS) or RestoreBookTracker.ps1 (Windows)
                          from this folder; it asks where to restore to and runs the installer.

"""
RULE = "-" * 70


# ------------------------------------------------------------ backup folder

def _save_backup_dir(folder: Path) -> None:
    """Write [backup] dir into config.ini, keeping the rest of the file as is."""
    cf = config.init_config()                       # creates it (private) if missing
    lines = cf.read_text(encoding="utf-8").splitlines()
    out, in_backup, done = [], False, False
    for line in lines:
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            if in_backup and not done:
                out.append(f"dir = {folder}")
                done = True
            in_backup = s.lower() == "[backup]"
        elif in_backup and not done and s.split("=", 1)[0].strip().lower() == "dir" and "=" in s:
            out.append(f"dir = {folder}")
            done = True
            continue
        out.append(line)
    if in_backup and not done:
        out.append(f"dir = {folder}")
        done = True
    if not done:
        out += ["", "[backup]", "# Folder for backups made by BackupBookTracker.", f"dir = {folder}"]
    cf.write_text("\n".join(out) + "\n", encoding="utf-8")
    config.reload()


def resolve_backup_dir(arg: str | None, interactive: bool) -> Path | None:
    d = arg or os.environ.get("BOOKTRACKER_BACKUP_DIR") or config.get("backup", "dir")
    if d:
        return Path(d).expanduser()
    if not interactive:
        return None
    print(f"No backup folder is set yet (config file: {config.config_file()}).")
    try:
        answer = input("Folder to keep backups in: ").strip().strip('"')
    except EOFError:
        return None
    if not answer:
        return None
    folder = Path(answer).expanduser().resolve()
    _save_backup_dir(folder)
    print(f"Saved in config.ini:  [backup] dir = {folder}")
    return folder


# ------------------------------------------------------------ helpers

def _excluded(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel, pat) for pat in EXCLUDE)


def _fingerprint(db: Path) -> str | None:
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            if con.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                return None
            h = hashlib.sha256()
            for line in con.iterdump():
                h.update(line.encode("utf-8", "surrogatepass"))
            return h.hexdigest()
        finally:
            con.close()
    except sqlite3.Error:
        return None


def _snapshot(db: Path, dest: Path) -> None:
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    dst = sqlite3.connect(dest)
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()


def _git_commit() -> str:
    try:
        out = subprocess.run(["git", "-C", str(APP_DIR), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=10)
        if out.returncode != 0:
            return ""
        dirty = subprocess.run(["git", "-C", str(APP_DIR), "status", "--porcelain"],
                               capture_output=True, text=True, timeout=10).stdout.strip()
        return out.stdout.strip() + (" + uncommitted changes" if dirty else "")
    except (OSError, subprocess.SubprocessError):
        return ""


def _write_atomically(target: Path, build) -> None:
    """build(path) writes the archive; it only replaces target once complete."""
    partial = target.with_name(target.name + ".partial")
    try:
        build(partial)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)


# ------------------------------------------------------------ backups

def backup_code(folder: Path, day: str, log_text: str) -> Path | None:
    """The code tar, or None if this version is already backed up."""
    existing = sorted(folder.glob(f"{PROJECT}-v{VERSION}-*.tar.gz"))
    if existing:
        print(f"Code:      version {VERSION} is already backed up ({existing[-1].name}); skipped.\n"
              f"           Bump VERSION in BookTrackerVer.py to back up new code.")
        return None
    target = folder / f"{PROJECT}-v{VERSION}-{day}.tar.gz"
    root = APP_DIR.name                              # "booktracker"

    def build(path: Path) -> None:
        with tarfile.open(path, "w:gz") as tar:
            tar.add(APP_DIR, arcname=root, recursive=False)
            for dirpath, dirnames, filenames in os.walk(APP_DIR):
                rel_dir = Path(dirpath).relative_to(APP_DIR).as_posix()
                rel_dir = "" if rel_dir == "." else rel_dir + "/"
                dirnames[:] = sorted(d for d in dirnames if not _excluded(rel_dir + d))
                for d in dirnames:
                    tar.add(Path(dirpath, d), arcname=f"{root}/{rel_dir}{d}", recursive=False)
                for f in sorted(filenames):
                    p = Path(dirpath, f)
                    if _excluded(rel_dir + f) or p.is_symlink() or not p.is_file():
                        continue
                    tar.add(p, arcname=f"{root}/{rel_dir}{f}")
            data = log_text.encode("utf-8")
            info = tarfile.TarInfo(f"{root}/{LOG_NAME}")
            info.size, info.mtime, info.mode = len(data), int(datetime.datetime.now().timestamp()), 0o644
            tar.addfile(info, io.BytesIO(data))

    _write_atomically(target, build)
    print(f"Code:      {target}  ({target.stat().st_size:,} bytes)")
    return target


def backup_db(folder: Path, day: str, db: Path) -> Path | None:
    if _fingerprint(db) is None:
        print(f"Database:  {db} is missing or damaged; not backed up.")
        return None
    target = folder / f"{DB_PREFIX}-v{VERSION}-{day}.tar.gz"
    with tempfile.TemporaryDirectory() as tmp:
        snap = Path(tmp) / DB_MEMBER
        _snapshot(db, snap)
        if target.exists():
            with tempfile.TemporaryDirectory() as old, tarfile.open(target, "r:gz") as tar:
                try:
                    member = tar.getmember(DB_MEMBER)
                    with open(Path(old) / DB_MEMBER, "wb") as out:
                        shutil.copyfileobj(tar.extractfile(member), out)
                    same = _fingerprint(Path(old) / DB_MEMBER) == _fingerprint(snap)
                except (KeyError, tarfile.TarError, OSError):
                    same = False
            if same:
                print(f"Database:  already backed up today, no changes since ({target.name}).")
                return None
        sync = Path(f"{db}.last-sync")

        def build(path: Path) -> None:
            with tarfile.open(path, "w:gz") as tar:
                tar.add(snap, arcname=DB_MEMBER)
                if sync.exists():
                    tar.add(sync, arcname=SYNC_MEMBER)

        _write_atomically(target, build)
    print(f"Database:  {target}  ({target.stat().st_size:,} bytes)")
    return target


def log_entry(files: list[str], note: str, when: str) -> str:
    commit = _git_commit()
    lines = [RULE, *files, f"Date/time:  {when}",
             f"Version:    Book Tracker {VERSION}" + (f" · git {commit}" if commit else ""),
             f"Revision:   {note or '(no note given)'}", ""]
    return "\n".join(lines) + "\n"


def updated_log(folder: Path, entry: str) -> str:
    """The log with the new entry on top of the older ones."""
    path = folder / LOG_NAME
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    i = old.find(RULE)
    header, rest = (old[:i], old[i:]) if i >= 0 else (old or LOG_HEADER, "")
    if not header.strip():
        header = LOG_HEADER
    return header + entry + rest


def copy_restore_tools(folder: Path) -> None:
    for name in RESTORE_FILES:
        src = APP_DIR / name
        if src.exists():
            shutil.copy2(src, folder / name)


def main() -> int:
    p = argparse.ArgumentParser(description="Back up Book Tracker's code and database.")
    p.add_argument("--backup-dir", help="Backup folder for this run (default: [backup] dir in config.ini)")
    p.add_argument("--note", default=None, help="What changed (goes into the backup log)")
    p.add_argument("--db", default=str(config.default_db_path()), help="Database file")
    p.add_argument("--db-only", action="store_true", help="Back up only the database")
    args = p.parse_args()

    interactive = sys.stdin.isatty()
    folder = resolve_backup_dir(args.backup_dir, interactive)
    if folder is None:
        print("No backup folder set. Add it to config.ini, or use --backup-dir / BOOKTRACKER_BACKUP_DIR:\n"
              f"  [backup]\n  dir = /path/to/backups      ({config.config_file()})")
        return 2
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"Can't use backup folder {folder}: {e}  (is the drive or NAS mounted?)")
        return 1

    now = datetime.datetime.now().astimezone()
    day, when = now.date().isoformat(), now.isoformat(timespec="seconds")
    print(f"Book Tracker {VERSION} -> {folder}")

    code_name = f"{PROJECT}-v{VERSION}-{day}.tar.gz"
    code_due = not args.db_only and not any(folder.glob(f"{PROJECT}-v{VERSION}-*.tar.gz"))
    note = args.note
    if note is None and code_due and interactive:
        try:
            note = input("What changed in this version? (one line, Enter to skip): ").strip()
        except EOFError:
            note = ""
    db_name = f"{DB_PREFIX}-v{VERSION}-{day}.tar.gz"
    # The log inside the code backup already lists this entry.
    planned = ([code_name] if code_due else []) + [db_name]
    log_text = updated_log(folder, log_entry(planned, note or "", when))

    made: list[Path] = []
    if not args.db_only:
        code = backup_code(folder, day, log_text)
        if code:
            made.append(code)
    dbt = backup_db(folder, day, Path(args.db).expanduser())
    if dbt:
        made.append(dbt)

    if made:
        entry = log_entry([m.name for m in made], note or "", when)
        (folder / LOG_NAME).write_text(updated_log(folder, entry), encoding="utf-8")
        print(f"Log:       {folder / LOG_NAME}")
    copy_restore_tools(folder)
    if not made:
        print("Nothing new to back up.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
