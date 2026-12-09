#!/usr/bin/env python3
"""
Restore Book Tracker (code and/or database) from backups made by
BackupBookTracker, then run the installer.

    ./RestoreBookTracker.sh                     Linux / macOS
    .\\RestoreBookTracker.ps1                    Windows
    python RestoreBookTracker.py [--backup-dir DIR] [--target DIR] [--list]

BackupBookTracker copies this script into the backup folder, so you can run
it straight from there -- also on a new machine. It needs only Python 3.11+
(standard library), not Book Tracker itself.

Steps:
 1. Finds the backups (this script's folder, --backup-dir, or asks) and lets
    you pick a code backup and a database backup (newest by default).
 2. Checks whether Book Tracker is already running (any version) and asks
    you to stop it first -- restoring under a running server would mix old
    and new files.
 3. Asks which folder to restore into, says whether it's empty, and lists
    what would be overwritten.
 4. Existing files and folders with the same names as ones in the backup are
    renamed, not deleted:  BookTrackerApp.py -> BookTrackerApp.py.existing,
    tests/ -> tests.existing/  (-2, -3 ... if that name is taken too).
    Anything not in the backup (venv/, Logs/ ...) is left alone.
 5. Restores, then runs InstallBookTracker.sh / .ps1 in that folder.
"""
from __future__ import annotations

import sys

if sys.version_info < (3, 11):
    sys.exit("Book Tracker needs Python 3.11 or newer.")

import argparse
import configparser
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

IS_WINDOWS = sys.platform.startswith("win")
IS_MACOS = sys.platform == "darwin"

CODE_RE = re.compile(r"^BookTracker-v(?P<ver>.+)-(?P<date>\d{4}-\d{2}-\d{2})\.tar\.gz$")
DB_RE = re.compile(r"^BookTrackerDB-v(?P<ver>.+)-(?P<date>\d{4}-\d{2}-\d{2})\.tar\.gz$")
DB_NAME = "BookTracker.db"
DB_FILES = (DB_NAME, DB_NAME + "-wal", DB_NAME + "-shm", DB_NAME + ".last-sync")
SUFFIX = ".existing"
DEFAULT_PORT = 7077
MAC_LABEL = "local.booktracker"


# ================================================================ prompts

class Cancelled(Exception):
    pass


def ask(question: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    try:
        reply = input(f"{question}{hint}: ").strip().strip('"')
    except EOFError:
        raise Cancelled("no input")
    return reply or default


def confirm(question: str, default: bool, assume_yes: bool = False) -> bool:
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        raise Cancelled(f"'{question}' needs an answer; run it in a terminal, or add --yes")
    reply = ask(f"{question} {'[Y/n]' if default else '[y/N]'}").lower()
    return default if not reply else reply.startswith("y")


# ================================================================ settings

def config_file() -> Path:
    override = os.environ.get("BOOKTRACKER_CONFIG_DIR")
    if override:
        return Path(override).expanduser() / "config.ini"
    if IS_WINDOWS:
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "BookTracker" / "config.ini"
    if IS_MACOS:
        return Path.home() / "Library" / "Application Support" / "Book Tracker" / "config.ini"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "booktracker" / "config.ini"


def setting(section: str, key: str) -> str:
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(config_file(), encoding="utf-8")
    except configparser.Error:
        return ""
    return cp.get(section, key, fallback="").strip()


# ================================================================ backups

def find_backups(folder: Path, pattern: re.Pattern) -> list[Path]:
    """Newest first: by the date in the name, then by file time."""
    if not folder.is_dir():
        return []
    found = [p for p in folder.iterdir() if pattern.match(p.name)]
    return sorted(found, key=lambda p: (pattern.match(p.name)["date"], p.stat().st_mtime), reverse=True)


def choose(kind: str, backups: list[Path], given: str | None, assume_yes: bool) -> Path | None:
    if given:
        if given.lower() == "none":
            return None
        p = Path(given).expanduser()
        if not p.exists() and backups:
            p = backups[0].parent / given
        if not p.exists():
            raise Cancelled(f"{kind} backup not found: {given}")
        return p
    if not backups:
        print(f"No {kind} backups found.")
        return None
    if assume_yes:
        return backups[0]
    print(f"\n{kind.capitalize()} backups (newest first):")
    for i, b in enumerate(backups, 1):
        print(f"  {i}. {b.name}  ({b.stat().st_size:,} bytes)")
    print(f"  0. don't restore the {kind}")
    while True:
        reply = ask(f"Restore which {kind} backup", "1")
        if reply.isdigit() and 0 <= int(reply) <= len(backups):
            return backups[int(reply) - 1] if int(reply) else None
        print("  Type one of the numbers above.")


def code_members(archive: Path) -> tuple[str, list[str]]:
    """(top folder inside the archive, top-level names under it)."""
    with tarfile.open(archive, "r:gz") as tar:
        names = [m.name for m in tar.getmembers()]
    roots = {n.split("/", 1)[0] for n in names}
    if len(roots) != 1:
        raise Cancelled(f"{archive.name} doesn't look like a Book Tracker code backup")
    root = roots.pop()
    tops = sorted({n.split("/")[1] for n in names if n.count("/") >= 1 and n.split("/")[1]})
    if "BookTrackerApp.py" not in tops:
        raise Cancelled(f"{archive.name} has no BookTrackerApp.py; not a Book Tracker code backup")
    return root, tops


def db_members(archive: Path) -> list[str]:
    with tarfile.open(archive, "r:gz") as tar:
        names = [m.name for m in tar.getmembers() if m.isfile()]
    if DB_NAME not in names:
        raise Cancelled(f"{archive.name} has no {DB_NAME}; not a Book Tracker database backup")
    return [n for n in names if n in DB_FILES]


def _safe_extract(tar: tarfile.TarFile, dest: Path, members) -> None:
    if hasattr(tarfile, "data_filter"):         # Python 3.11.4+: blocks ../ and absolute paths
        tar.extractall(dest, members=members, filter="data")
        return
    base = str(dest.resolve())
    for m in members:
        if not str((dest / m.name).resolve()).startswith(base) or m.issym() or m.islnk():
            raise Cancelled(f"unsafe path in backup: {m.name}")
    tar.extractall(dest, members=members)


def extract_code(archive: Path, root: str, target: Path) -> None:
    with tarfile.open(archive, "r:gz") as tar:
        members = []
        for m in tar.getmembers():
            if m.name == root or not m.name.startswith(root + "/"):
                continue
            m.name = m.name[len(root) + 1:]      # booktracker/x.py -> x.py
            members.append(m)
        _safe_extract(tar, target, members)


def extract_db(archive: Path, db_dir: Path) -> None:
    with tarfile.open(archive, "r:gz") as tar:
        _safe_extract(tar, db_dir, [m for m in tar.getmembers() if m.name in DB_FILES])


# ================================================================ database comparison

def fingerprint(db: Path) -> str | None:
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


def compare_db(current: Path, archive: Path) -> str:
    """One line on how the current DB relates to the backup."""
    if not current.exists():
        return "no database there yet"
    # Read the change time before opening: opening a WAL DB touches -wal/-shm.
    changed = max(p.stat().st_mtime for p in (current, Path(f"{current}-wal")) if p.exists())
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(archive, "r:gz") as tar:
        member = tar.getmember(DB_NAME)
        _safe_extract(tar, Path(tmp), [member])
        theirs, taken = fingerprint(Path(tmp) / DB_NAME), member.mtime
    mine = fingerprint(current)
    if mine is None:
        return "the current database is damaged; restoring it is recommended"
    if mine == theirs:
        return "in sync: the current database holds the same data as the backup"
    if changed > taken:
        return ("OUT OF SYNC: the current database has NEWER changes than the backup "
                f"(changed {datetime.datetime.fromtimestamp(changed):%Y-%m-%d %H:%M}, backup taken "
                f"{datetime.datetime.fromtimestamp(taken):%Y-%m-%d %H:%M}); it will be kept as "
                f"{DB_NAME}{SUFFIX}")
    return "OUT OF SYNC: the backup is newer than the current database"


# ================================================================ running instances

# A Python interpreter running "BookTrackerApp.py serve" (not, say, a shell
# whose command line merely mentions the file).
_SERVER_CMD = re.compile(r"""^\S*pythonw?[\d.]*(\.exe)?["']?\s+(-\S+\s+)*\S*BookTrackerApp\.py["']?\s+serve\b""",
                         re.IGNORECASE)


def _processes() -> list[tuple[int, str]]:
    """(pid, command line) of every process running BookTrackerApp.py serve."""
    found: list[tuple[int, str]] = []
    try:
        if IS_WINDOWS:
            ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*BookTrackerApp.py*' } "
                  "| Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress")
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                                 capture_output=True, text=True, timeout=60).stdout.strip()
            rows = json.loads(out) if out else []
            rows = [rows] if isinstance(rows, dict) else rows
            found = [(int(r["ProcessId"]), r.get("CommandLine") or "") for r in rows]
        else:
            out = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True,
                                 timeout=30).stdout
            for line in out.splitlines():
                pid, _, cmd = line.strip().partition(" ")
                if pid.isdigit():
                    found.append((int(pid), cmd))
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    return [(pid, cmd) for pid, cmd in found if pid != os.getpid() and _SERVER_CMD.search(cmd)]


def _http_version(port: int) -> str | None:
    """The version a Book Tracker server on this port reports, or None."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as r:
            body = r.read(400_000).decode("utf-8", "replace")
    except (OSError, ValueError):
        return None
    if "Book Tracker" not in body:
        return None
    m = re.search(r"(\d{4}\.\d{2}\.\d{2}-\d{2})", body)
    return m.group(1) if m else "(unknown version)"


def find_running() -> list[str]:
    """Descriptions of Book Tracker servers running on this machine."""
    port_setting = setting("server", "port")
    port = int(port_setting) if port_setting.isdigit() else DEFAULT_PORT
    found = []
    version = _http_version(port)
    if version:
        found.append(f"Book Tracker {version} answering on port {port}")
    for pid, cmd in _processes():
        found.append(f"process {pid}: {cmd[:120]}")
    return found


def stop_commands() -> list[list[str]]:
    """Commands that stop Book Tracker the way it was started."""
    cmds: list[list[str]] = []
    if IS_WINDOWS:
        return [["taskkill", "/PID", str(pid), "/F"] for pid, _ in _processes()]
    if IS_MACOS and (Path.home() / "Library" / "LaunchAgents" / f"{MAC_LABEL}.plist").exists():
        cmds.append(["launchctl", "bootout", f"gui/{os.getuid()}/{MAC_LABEL}"])
    elif shutil.which("systemctl") and subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", "booktracker.service"]).returncode == 0:
        cmds.append(["systemctl", "--user", "stop", "booktracker.service"])
    if not cmds:
        cmds = [["kill", str(pid)] for pid, _ in _processes()]
    return cmds


def wait_until_stopped(assume_yes: bool) -> None:
    while True:
        running = find_running()
        if not running:
            return
        print("\nBook Tracker is already running:")
        for r in running:
            print(f"  - {r}")
        cmds = stop_commands()
        print("Please stop it before restoring" + (", for example with:" if cmds else "."))
        for c in cmds:
            print("    " + " ".join(c))
        if assume_yes or not sys.stdin.isatty():
            raise Cancelled("Book Tracker is running; stop it and run the restore again")
        reply = ask("Press Enter once it's stopped, [s] to stop it for you, or [q] to cancel").lower()
        if reply.startswith("q"):
            raise Cancelled("cancelled")
        if reply.startswith("s"):
            for c in cmds:
                subprocess.run(c)
            time.sleep(2)


# ================================================================ target folder

def guess_install_dir() -> Path:
    """Where Book Tracker is installed now, from its autostart entry."""
    candidates = [
        Path.home() / ".config" / "systemd" / "user" / "booktracker.service",
        Path.home() / ".config" / "autostart" / "booktracker.desktop",
        Path.home() / "Library" / "LaunchAgents" / f"{MAC_LABEL}.plist",
    ]
    for f in candidates:
        try:
            m = re.search(r"([^\s\"'<>=]+)[\\/]BookTrackerApp\.py", f.read_text(encoding="utf-8"))
        except OSError:
            continue
        if m:
            return Path(m.group(1))
    for _, cmd in _processes():
        m = re.search(r"(\S+)[\\/]BookTrackerApp\.py", cmd)
        if m:
            return Path(m.group(1))
    return Path.home() / "booktracker"


def plan_renames(folder: Path, names: list[str]) -> list[tuple[Path, Path]]:
    """(existing, new name) for every name that already exists in folder."""
    plan = []
    for name in names:
        p = folder / name
        if p.exists() or p.is_symlink():
            aside, n = folder / f"{name}{SUFFIX}", 2
            while aside.exists() or aside.is_symlink():
                aside, n = folder / f"{name}{SUFFIX}-{n}", n + 1
            plan.append((p, aside))
    return plan


def db_location(target: Path) -> Path:
    """Folder the database goes in: [database] path in config.ini, else the app folder."""
    configured = os.environ.get("BOOKTRACKER_DB") or setting("database", "path")
    return Path(configured).expanduser().parent if configured else target


# ================================================================ installer

def run_installer(target: Path, lan: bool) -> int:
    if IS_WINDOWS:
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
               "-File", str(target / "InstallBookTracker.ps1")] + (["-Lan"] if lan else [])
    else:
        cmd = ["bash", str(target / "InstallBookTracker.sh")] + (["--lan"] if lan else [])
    print("\nRunning: " + " ".join(cmd), flush=True)
    return subprocess.run(cmd, cwd=target).returncode


# ================================================================ main

def restore(args) -> int:
    folder = Path(args.backup_dir).expanduser() if args.backup_dir else Path(__file__).resolve().parent
    if not (find_backups(folder, CODE_RE) or find_backups(folder, DB_RE)):
        if args.backup_dir or args.yes:
            raise Cancelled(f"no Book Tracker backups in {folder}")
        folder = Path(ask("Folder that holds the Book Tracker backups")).expanduser()
    codes, dbs = find_backups(folder, CODE_RE), find_backups(folder, DB_RE)
    print(f"Backups in {folder}: {len(codes)} code, {len(dbs)} database")
    if args.list:
        for b in codes + dbs:
            print(f"  {b.name}  ({b.stat().st_size:,} bytes)")
        return 0
    if not codes and not dbs:
        raise Cancelled(f"no Book Tracker backups in {folder}")

    code = choose("code", codes, args.code, args.yes)
    dbb = choose("database", dbs, args.db, args.yes)
    if not code and not dbb:
        print("Nothing to restore.")
        return 0
    root, tops = code_members(code) if code else ("", [])
    db_names = db_members(dbb) if dbb else []

    if not args.ignore_running:
        wait_until_stopped(args.yes)

    # ---- where to
    default_target = guess_install_dir()
    if args.target:
        target = Path(args.target).expanduser()
    elif args.yes:
        target = default_target
    else:
        target = Path(ask("\nRestore into which folder", str(default_target))).expanduser()
    target = target.resolve()
    if target.exists() and not target.is_dir():
        raise Cancelled(f"{target} is a file, not a folder")
    if code is None and not (target / "BookTrackerApp.py").exists():
        raise Cancelled(f"{target} has no Book Tracker in it; restore a code backup as well")
    db_dir = db_location(target)

    renames = plan_renames(target, tops) if code else []
    if dbb:
        # The DB's -wal/-shm must never be paired with a different DB file,
        # so they're set aside even though backups don't contain them.
        db_set = [n for n in DB_FILES if n in db_names or n != DB_NAME + ".last-sync"]
        renames += [r for r in plan_renames(db_dir, db_set) if r[0] not in {s for s, _ in renames}]

    contents = sorted(p.name for p in target.iterdir()) if target.exists() else []
    print()
    if not target.exists():
        print(f"{target} doesn't exist yet; it will be created.")
    elif not contents:
        print(f"{target} is empty.")
    else:
        print(f"WARNING: {target} is not empty ({len(contents)} items).")
    if dbb:
        print(f"Database -> {db_dir / DB_NAME}: {compare_db(db_dir / DB_NAME, dbb)}")
    if renames:
        print(f"WARNING: {len(renames)} existing item(s) have the same name as something in the backup.")
        print("They will be RENAMED, not overwritten or deleted:")
        for src, dst in renames:
            print(f"  {src.name}{'/' if src.is_dir() else ''}  ->  {dst.name}")
        others = len(contents) - sum(1 for s, _ in renames if s.parent == target)
        if others > 0:
            print(f"The other {others} item(s) (e.g. venv, Logs) aren't in the backup and stay as they are.")
    elif contents:
        print("Nothing there has the same name as anything in the backup; nothing gets overwritten.")

    print("\nAbout to restore:")
    if code:
        print(f"  code      {code.name}  ->  {target}")
    if dbb:
        print(f"  database  {dbb.name}  ->  {db_dir}")
    if not confirm("Go ahead?", default=not renames, assume_yes=args.yes):
        print("Nothing changed.")
        return 0

    target.mkdir(parents=True, exist_ok=True)
    db_dir.mkdir(parents=True, exist_ok=True)
    for src, dst in renames:
        src.rename(dst)
        print(f"  renamed   {src.name} -> {dst.name}")
    if code:
        extract_code(code, root, target)
        print(f"  restored  code into {target}")
    if dbb:
        extract_db(dbb, db_dir)
        print(f"  restored  {DB_NAME} into {db_dir}")

    installer = target / ("InstallBookTracker.ps1" if IS_WINDOWS else "InstallBookTracker.sh")
    if args.no_install:
        print("\nDone. Run the installer yourself when ready: " + str(installer))
        return 0
    if not installer.exists():
        print(f"\nDone. {installer.name} isn't in that folder, so the installer wasn't run.")
        return 0
    on_lan = setting("server", "host") in ("0.0.0.0", "::")
    if args.lan is not None:
        lan = args.lan
    elif args.yes:
        lan = on_lan
    else:
        lan = confirm("\nMake it reachable from other devices on your network (--lan)?", default=on_lan)
    rc = run_installer(target, lan)
    print("\nRestore finished." if rc == 0 else f"\nThe installer exited with code {rc}; see above.")
    return rc


def main() -> int:
    p = argparse.ArgumentParser(description="Restore Book Tracker from a backup, then run the installer.")
    p.add_argument("--backup-dir", help="Folder with the backups (default: this script's folder)")
    p.add_argument("--target", help="Folder to restore into (default: asks)")
    p.add_argument("--code", help="Code backup file to restore, or 'none' (default: asks)")
    p.add_argument("--db", help="Database backup file to restore, or 'none' (default: asks)")
    p.add_argument("--list", action="store_true", help="Only list the backups")
    p.add_argument("--yes", action="store_true",
                   help="Don't ask: newest backups, the current install folder, then the installer")
    p.add_argument("--no-install", action="store_true", help="Don't run the installer afterwards")
    lan = p.add_mutually_exclusive_group()
    lan.add_argument("--lan", dest="lan", action="store_true", default=None, help="Install with --lan")
    lan.add_argument("--no-lan", dest="lan", action="store_false", help="Install without --lan")
    p.add_argument("--ignore-running", action="store_true", help=argparse.SUPPRESS)  # tests only
    args = p.parse_args()
    try:
        return restore(args)
    except Cancelled as e:
        print(f"\nStopped: {e}. Nothing more was changed.")
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
