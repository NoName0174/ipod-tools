#!/usr/bin/env python3
"""Move songs to an iPod Nano 5G (and other libgpod iPods) from a terminal.

Usage:
  ./move_songs.py [--list] [--remove [TEXT ...]] [--convert] [--dry-run] [--test]
                  [--device MOUNT] [--backup-dir DIR] [PATH ...]

Without PATH, the script asks for one or more folders or files.
The script lets you pick the iPod, then shows a log of every step.
It keeps the games and the auth file (IC-Info.sidb) untouched.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HELPER = (
    os.environ.get("IPOD_HELPER")
    or shutil.which("ipod_music")
    or os.path.join(os.path.dirname(os.path.abspath(__file__)), "ipod_music")
)
DEFAULT_BACKUP_BASE = os.environ.get("IPOD_BACKUP_ROOT", os.path.expanduser("~/ipod-backups"))
VENV_PY = os.path.expanduser("~/.local/share/uv/tools/iopenpod/bin/python")

OK_EXT = {
    ".mp3": ("MPEG audio file", "mp3"),
    ".m4a": ("AAC audio file", "m4a"),
    ".aac": ("AAC audio file", "m4a"),
    ".wav": ("WAV audio file", "wav"),
    ".aif": ("AIFF audio file", "aiff"),
    ".aiff": ("AIFF audio file", "aiff"),
}
CONV_EXT = {".flac", ".opus", ".ogg", ".oga", ".wma", ".m4b", ".webm", ".mp4", ".mkv", ".mka"}


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def run_cmd(cmd: list[str], **kw) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def list_ipods() -> list[dict]:
    """Return mounted or USB vfat volumes that may be an iPod."""
    try:
        raw = run_cmd(
            ["lsblk", "-J", "-b", "-o", "NAME,PATH,LABEL,FSTYPE,MOUNTPOINT,SIZE,TRAN"],
            check=False,
        ).stdout
        tree = json.loads(raw or "{}")
    except Exception as exc:
        log(f"Cannot read block devices: {exc}")
        return []

    devices: list[dict] = []

    def visit(node: dict) -> None:
        for child in node.get("children") or []:
            visit(child)
        path = node.get("path") or ""
        mount = node.get("mountpoint") or ""
        if not path or not path[-1].isdigit():
            return
        fstype = (node.get("fstype") or "").lower()
        label = (node.get("label") or "").upper()
        if mount and os.path.isdir(os.path.join(mount, "iPod_Control")):
            devices.append(
                {
                    "path": path,
                    "mount": mount,
                    "label": node.get("label") or "iPod",
                    "size": node.get("size") or 0,
                    "mounted": True,
                }
            )
        elif fstype == "vfat" and ("IPOD" in label or label == "ZALJAIS"):
            devices.append(
                {
                    "path": path,
                    "mount": "",
                    "label": node.get("label") or "iPod",
                    "size": node.get("size") or 0,
                    "mounted": False,
                }
            )

    for node in tree.get("blockdevices", []):
        visit(node)
    return devices


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024.0
    return f"{n:.1f} GB"


def select_device(fixed_mount: str | None) -> tuple[str, str]:
    """Pick the iPod. Returns (mountpoint, block device path)."""
    if fixed_mount:
        if not os.path.isdir(os.path.join(fixed_mount, "iPod_Control")):
            log(f"{fixed_mount} does not look like an iPod (no iPod_Control folder).")
            sys.exit(1)
        return fixed_mount, ""

    log("Looking for connected iPods ...")
    devices = list_ipods()
    if not devices:
        log("No iPod found. Connect the iPod, unlock it and try again.")
        sys.exit(1)

    if len(devices) == 1:
        d = devices[0]
        print(f"  1) {d['label']}  {d['path']}  {human_size(d['size'])}  {'mounted at ' + d['mount'] if d['mounted'] else 'not mounted'}")
        answer = input("Use this iPod? [Y/n]: ").strip().lower()
        if answer in ("n", "no"):
            log("Cancelled.")
            sys.exit(0)
        chosen = d
    else:
        print("Select an iPod:")
        for i, d in enumerate(devices, 1):
            state = f"mounted at {d['mount']}" if d["mounted"] else "not mounted"
            print(f"  {i}) {d['label']}  {d['path']}  {human_size(d['size'])}  {state}")
        while True:
            raw = input("Number: ").strip()
            if raw.isdigit() and 1 <= int(raw) <= len(devices):
                chosen = devices[int(raw) - 1]
                break
            print("Enter a number from the list.")

    mount = chosen["mount"]
    if not mount:
        log(f"Mounting {chosen['path']} ...")
        r = run_cmd(["udisksctl", "mount", "-b", chosen["path"]])
        if r.returncode != 0:
            log(f"Mount failed: {r.stderr.strip()}")
            log("Mount the iPod, then run the script again.")
            sys.exit(1)
        out = r.stdout.strip()
        mount = out.split(" at ", 1)[1].rstrip(".") if " at " in out else ""
        if not os.path.isdir(os.path.join(mount, "iPod_Control")):
            log(f"Mounted at {mount}, but no iPod_Control folder was found.")
            sys.exit(1)
    log(f"Using iPod {chosen['label']} at {mount}")
    return mount, chosen["path"]


def live_lines(cmd: list[str], stream) -> int:
    """Run a command and print its lines as they come."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", bufsize=1)
    # print both streams line by line
    import threading

    def pump(pipe, prefix=""):
        for line in pipe:
            text = line.rstrip("\n")
            if text:
                log(prefix + text)

    threads = [
        threading.Thread(target=pump, args=(proc.stdout, "")),
        threading.Thread(target=pump, args=(proc.stderr, "")),
    ]
    for t in threads:
        t.start()
    rc = proc.wait()
    for t in threads:
        t.join()
    return rc


def probe(path: str) -> dict | None:
    r = run_cmd(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path])
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except Exception:
        return None


def clean(v) -> str:
    if v is None:
        return ""
    return str(v).replace("\t", " ").replace("\n", " ").replace("\r", " ").strip()


def parse_frac(v) -> tuple[int, int]:
    if not v:
        return 0, 0
    v = str(v)
    if "/" in v:
        a, b = v.split("/", 1)
        try:
            return int(a), int(b)
        except Exception:
            return 0, 0
    try:
        return int(float(v)), 0
    except Exception:
        return 0, 0


def meta_from_probe(info: dict, fallback_title: str) -> dict:
    tags: dict[str, str] = {}
    fmt = info.get("format", {})
    for k, v in (fmt.get("tags") or {}).items():
        tags[k.lower()] = v
    stream = None
    for st in info.get("streams", []):
        if st.get("codec_type") == "audio":
            stream = st
            break
    if stream:
        for k, v in (stream.get("tags") or {}).items():
            tags.setdefault(k.lower(), v)
    artist = tags.get("artist") or tags.get("album_artist") or ""
    albumartist = tags.get("album_artist") or tags.get("albumartist") or artist
    tr, tt = parse_frac(tags.get("track") or tags.get("tracknumber"))
    dn, dt = parse_frac(tags.get("disc") or tags.get("discnumber"))
    date = tags.get("date") or tags.get("year") or ""
    year = date[:4] if len(date) >= 4 and date[:4].isdigit() else "0"
    return {
        "title": tags.get("title") or fallback_title,
        "artist": artist,
        "album": tags.get("album") or "",
        "albumartist": albumartist,
        "genre": tags.get("genre") or "",
        "composer": tags.get("composer") or "",
        "comment": tags.get("comment") or "",
        "track_nr": tr,
        "tracks": tt,
        "cd_nr": dn or 1,
        "cds": dt or 1,
        "year": int(year),
        "duration": int(float(fmt.get("duration") or 0) * 1000),
        "bitrate": int(int(fmt.get("bit_rate") or 0) / 1000),
        "samplerate": int((stream or {}).get("sample_rate") or 44100),
        "channels": int((stream or {}).get("channels") or 2),
    }


def collect(inputs: list[str]) -> list[str]:
    files: list[str] = []
    for p in inputs:
        p = os.path.expanduser(p)
        if os.path.isfile(p):
            files.append(p)
        elif os.path.isdir(p):
            for root, dirs, names in os.walk(p):
                dirs.sort()
                for name in sorted(names):
                    if not name.startswith("."):
                        files.append(os.path.join(root, name))
        else:
            log(f"Not found: {p}")
    return [f for f in files if os.path.splitext(f)[1].lower() in OK_EXT or os.path.splitext(f)[1].lower() in CONV_EXT]


def list_existing(mp: str) -> list[tuple[str, str]]:
    log("Reading the song list from the iPod ...")
    proc = subprocess.Popen([HELPER, "list", mp], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace")
    rows: list[tuple[str, str]] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        # NOTE: keep reading after the tracks we need, so the helper is not killed by a closed pipe.
        if "\t|\t" in line:
            parts = line.split("\t|\t")
            if len(parts) >= 2:
                title = parts[0].split(". ", 1)[-1].strip().lower()
                artist = parts[1].strip().lower()
                rows.append((title, artist))
                if len(rows) % 100 == 0:
                    log(f"  read {len(rows)} songs ...")
    proc.wait()
    log(f"Found {len(rows)} songs on the iPod.")
    return rows


def ensure_iopenpod_python() -> None:
    try:
        import iOpenPod  # noqa: F401
    except ImportError:
        if os.path.exists(VENV_PY) and os.path.realpath(sys.executable) != os.path.realpath(VENV_PY):
            os.execv(VENV_PY, [VENV_PY, os.path.abspath(__file__), *sys.argv[1:]])
        log("Removing songs needs iOpenPod. Install it with: uv tool install iopenpod")
        sys.exit(1)


def ask_backup_base(cli_value: str | None, label: str) -> str:
    if cli_value:
        return os.path.expanduser(cli_value)
    raw = input(f"Where should I save the backup? [{DEFAULT_BACKUP_BASE}]: ").strip()
    return os.path.expanduser(raw) if raw else DEFAULT_BACKUP_BASE


def parse_choice(text: str, count: int) -> list[int]:
    """Parse '3 7 10-12' into sorted 1-based numbers within 1..count."""
    out: set[int] = set()
    for tok in text.replace(",", " ").split():
        if "-" in tok:
            a, _, b = tok.partition("-")
            if a.isdigit() and b.isdigit():
                lo, hi = sorted((int(a), int(b)))
                out.update(n for n in range(lo, hi + 1) if 1 <= n <= count)
        elif tok.isdigit():
            n = int(tok)
            if 1 <= n <= count:
                out.add(n)
    return sorted(out)


def run_remove(mp: str, block: str, terms: list[str], backup_dir: str | None) -> None:
    """Remove songs with iOpenPod so all database files stay in sync."""
    ensure_iopenpod_python()

    import threading
    from iOpenPod.app.library_workspace import LibraryWorkspace
    from iOpenPod.app.library_write import LibraryPreparationRequest
    from iOpenPod.app.services.device_coordinator import DeviceCoordinator
    from storage import Storage
    from storage.host_files import application_config_file
    from storage.platform.native import native_platform_adapter

    log("Loading the iPod library ...")
    platform = native_platform_adapter()
    storage = Storage(
        platform,
        transaction_recovery_directory=application_config_file(
            "iOpenPod", "TransactionRecovery", platform_name=platform.name
        ),
    )
    coordinator = DeviceCoordinator(storage)
    try:
        candidates = list(coordinator.discover_devices().candidates)
        if not candidates:
            log("No iPod found.")
            sys.exit(1)
        label = os.path.basename(mp.rstrip("/"))
        chosen = next((c for c in candidates if c.display_name.casefold() == label.casefold()), candidates[0] if len(candidates) == 1 else None)
        if chosen is None:
            print("Select an iPod:")
            for i, c in enumerate(candidates, 1):
                print(f"  {i}) {c.display_name}  ({c.readiness.value})")
            while True:
                raw = input("Number: ").strip()
                if raw.isdigit() and 1 <= int(raw) <= len(candidates):
                    chosen = candidates[int(raw) - 1]
                    break
                print("Enter a number from the list.")
        active = coordinator.select_device(
            chosen.id,
            reconcile_metadata=False,
            reconcile_sidecars=False,
            initialize_missing=False,
        )
        ws = LibraryWorkspace()
        ws.load(active.library)
        tracks = sorted(ws.tracks, key=lambda t: ((t.title or "").casefold(), (t.artist or "").casefold()))
        log(f"Loaded {active.display_name}: {len(tracks)} songs")
        if not tracks:
            log("No songs on the iPod.")
            return

        def matches(t) -> bool:
            if not terms:
                return True
            hay = f"{t.title or ''} {t.artist or ''} {t.album or ''}".casefold()
            return all(w.casefold() in hay for w in terms)

        if not terms and len(tracks) > 80:
            raw = input("Words to find the songs (empty = show all): ").strip()
            if raw:
                terms = raw.split()
        found = [t for t in tracks if matches(t)]
        if not found:
            log("No song matches.")
            return
        if len(found) > 250:
            log(f"{len(found)} matches. Add more words to narrow the list.")
            return
        print("\nSongs:")
        for i, t in enumerate(found, 1):
            print(f"  {i:3d}. {t.title or '?'} - {t.artist or '?'}  [{t.album or ''}]")
        raw = input("\nSong numbers to remove (e.g. 3 7 10-12, or 'all'): ").strip()
        if raw.casefold() == "all":
            nums = list(range(1, len(found) + 1))
        else:
            nums = parse_choice(raw, len(found))
        if not nums:
            log("Nothing selected. Cancelled.")
            return
        picked = [found[n - 1] for n in nums]
        log(f"Selected {len(picked)} song(s) to remove:")
        for t in picked:
            log(f"  - {t.title or '?'} - {t.artist or '?'}")
        if input("Remove these songs from the iPod? [y/N]: ").strip().casefold() not in ("y", "yes"):
            log("Cancelled.")
            return

        backup_base = ask_backup_base(backup_dir, "music-remove")
        try:
            bdir = os.path.join(backup_base, "music-remove-" + time.strftime("%Y%m%d-%H%M%S"))
            os.makedirs(bdir, exist_ok=True)
            log(f"Backing up the iPod database to {bdir} ...")
            shutil.copytree(os.path.join(mp, "iPod_Control/iTunes"), os.path.join(bdir, "iTunes"), dirs_exist_ok=True)
        except OSError as exc:
            log(f"Cannot make the backup in {backup_base}: {exc}")
            return

        ids = tuple(t.track_id for t in picked)
        ws.remove_tracks(ids, expected=ws.edit_revision)
        log(f"Staging removal of {len(ids)} song(s) ...")
        request = LibraryPreparationRequest(
            snapshot=ws.desired_snapshot(),
            source=active,
            workspace_generation=ws.generation,
            workspace_revision=ws.revision,
            delete_omissions=ws.delete_omissions,
            artwork=ws.artwork_assets,
            media=ws.media_sources,
        )
        cancel = threading.Event()
        last = [0.0]

        def progress(p) -> None:
            now = time.time()
            if now - last[0] >= 3:
                last[0] = now
                msg = (getattr(p, "message", "") or "").replace("\n", " ").strip()
                log(f"[{getattr(p, 'phase', '?')}] {msg}")

        log("Checking and preparing changes ...")
        review = coordinator.prepare_library(request, progress, cancel)
        errors = [i for i in review.result.issues if str(i.severity).endswith("error")]
        if review.plan is None or errors:
            for e in errors:
                log(f"Error [{e.code}]: {e.message}")
            log("Removal failed. Nothing was changed on the iPod.")
            sys.exit(1)
        log(f"Ready. File changes: {len(review.file_changes)}. Saving ...")
        result = coordinator.save_library(review, active, progress, cancel)
        save_errors = [i for i in result.issues if str(i.severity).endswith("error")]
        if save_errors:
            for e in save_errors:
                log(f"Error [{e.code}]: {e.message}")
            log(f"Save failed. Backup is in {bdir}")
            sys.exit(1)
        try:
            os.chmod(os.path.join(mp, "iPod_Control/iTunes/IC-Info.sidb"), 0o444)
        except OSError:
            pass
        subprocess.run(["sync"], check=False)
        log(f"Removed {len(ids)} song(s) from the iPod.")
        if block:
            log(f"Done. Unmount the iPod before unplugging it (for example: udisksctl unmount -b {block}).")
        else:
            log("Done. Unmount the iPod before unplugging it.")
    finally:
        try:
            coordinator.close()
        except Exception:
            pass


def simulate() -> None:
    """Show a fake run so you can see the flow. Nothing is read or written."""
    log("[TEST] Simulation mode. No device or file is changed.")
    log("Looking for connected iPods ...")
    time.sleep(0.3)
    print("  1) IPOD  /dev/sdb1  7.4 GB  mounted at /run/media/user/IPOD", flush=True)
    log("[TEST] Auto-answer: Use this iPod? y")
    time.sleep(0.3)
    log("Using iPod IPOD at /run/media/user/IPOD")
    log("Free space on the iPod: 1.7 GB")
    log("Looking for audio files ...")
    time.sleep(0.3)
    log("Found 3 audio file(s): 2 new, 1 already on the iPod.")
    log("Size of the new files: 12.1 MB")
    log("[TEST] Auto-answer backup folder: ~/ipod-backups")
    log("Backing up the iPod database to /home/user/ipod-backups/music-sync-20261220-120000 ...")
    time.sleep(0.3)
    log("Reading the song list from the iPod ...")
    log("Found 379 songs on the iPod.")
    log("Reading song information ...")
    log("[1/3] prepared: New Song One - Artist A")
    log("[2/3] skip, already on iPod: Old Song")
    log("[3/3] prepared: New Song Two - Artist B")
    log("Copying files and writing the iPod database ...")
    time.sleep(0.3)
    log("added 2, failed 0, writing database...")
    log("write ok")
    log("Done. Unmount the iPod before unplugging it (for example: udisksctl unmount -b /dev/sdb1).")
    log("[TEST] Simulation done. Nothing was changed.")


def main() -> None:
    ap = argparse.ArgumentParser(description="Move songs to an iPod, with device selection and live logs.")
    ap.add_argument("paths", nargs="*", help="Audio files or folders to add")
    ap.add_argument("--list", action="store_true", help="Only list the songs on the iPod")
    ap.add_argument("--convert", action="store_true", help="Convert FLAC/Opus/OGG/etc to M4A (AAC)")
    ap.add_argument("--dry-run", action="store_true", help="Show what would be added, do not write")
    ap.add_argument("--remove", nargs="*", metavar="TEXT", default=None, help="Remove songs: optional words to find the songs, then pick from a list")
    ap.add_argument("--test", action="store_true", help="Simulate a full run with fake songs, change nothing")
    ap.add_argument("--device", help="iPod mount point (skip the device menu)")
    ap.add_argument("--backup-dir", help="Base folder for the backup (default: ask, ~/ipod-backups)")
    args = ap.parse_args()

    if args.test:
        simulate()
        return

    if args.remove is not None:
        ensure_iopenpod_python()
        mp, block = select_device(args.device)
        run_remove(mp, block, list(args.remove), args.backup_dir)
        return

    if not os.path.exists(HELPER):
        log(f"Helper not found: {HELPER}")
        log("Set IPOD_HELPER to the ipod_music binary path.")
        sys.exit(1)

    mp, block = select_device(args.device)
    free = shutil.disk_usage(mp).free
    log(f"Free space on the iPod: {human_size(free)}")

    if args.list:
        log("Songs on the iPod:")
        rc = live_lines([HELPER, "list", mp], sys.stdout)
        sys.exit(0 if rc == 0 else 1)

    inputs = [p for p in args.paths if p.strip()]
    if not inputs:
        raw = input("Folder or file to add (separate with spaces): ").strip()
        inputs = raw.split()
    if not inputs:
        log("No input given.")
        sys.exit(1)

    log("Looking for audio files ...")
    files = collect(inputs)
    if not files:
        log("No audio files found.")
        sys.exit(1)
    need_conv = [f for f in files if os.path.splitext(f)[1].lower() in CONV_EXT]
    log(f"Found {len(files)} audio file(s).")
    if need_conv and not args.convert:
        log(f"{len(need_conv)} file(s) need conversion (FLAC/Opus/OGG/etc).")
        log("Run again with --convert.")
        sys.exit(2)

    total_src = sum(os.path.getsize(f) for f in files)
    log(f"Size of the new files: {human_size(total_src)}")
    if total_src > free * 0.97:
        log("Not enough free space on the iPod.")
        sys.exit(3)

    if args.dry_run:
        for f in files:
            log(f"would add: {f}")
        log("Test done. Nothing was changed.")
        return

    backup_base = ask_backup_base(args.backup_dir, "music-sync")
    if not backup_base:
        log("No backup folder given. Stopping.")
        sys.exit(1)
    try:
        os.makedirs(backup_base, exist_ok=True)
        bdir = os.path.join(backup_base, "music-sync-" + time.strftime("%Y%m%d-%H%M%S"))
        os.makedirs(bdir, exist_ok=True)
    except OSError as exc:
        log(f"Cannot create the backup folder {backup_base}: {exc}")
        sys.exit(1)
    log(f"Backing up the iPod database to {bdir} ...")
    shutil.copytree(os.path.join(mp, "iPod_Control/iTunes"), os.path.join(bdir, "iTunes"), dirs_exist_ok=True)

    existing = set(list_existing(mp))

    tmpdir = tempfile.mkdtemp(prefix="ipodsync-")
    manifest = os.path.join(tmpdir, "manifest.tsv")
    converted: list[str] = []
    skipped_dup = 0
    failed_prep = 0
    log("Reading song information ...")
    with open(manifest, "w", encoding="utf-8") as mf:
        for i, f in enumerate(files, 1):
            ext = os.path.splitext(f)[1].lower()
            src = f
            if ext in CONV_EXT:
                out = os.path.join(tmpdir, os.path.splitext(os.path.basename(f))[0] + ".m4a")
                log(f"[{i}/{len(files)}] converting {os.path.basename(f)} ...")
                r = run_cmd(["ffmpeg", "-y", "-loglevel", "error", "-i", f, "-vn", "-c:a", "aac", "-b:a", "192k", out])
                if r.returncode != 0:
                    log(f"convert failed: {f}: {r.stderr.strip()[:120]}")
                    failed_prep += 1
                    continue
                src = out
                converted.append(out)
                ext = ".m4a"
            info = probe(src)
            if info is None:
                log(f"cannot read: {f}")
                failed_prep += 1
                continue
            filetype, _ = OK_EXT.get(ext, ("AAC audio file", "m4a"))
            m = meta_from_probe(info, os.path.splitext(os.path.basename(f))[0])
            key = (clean(m["title"]).lower(), clean(m["artist"]).lower())
            if key in existing:
                skipped_dup += 1
                log(f"[{i}/{len(files)}] skip, already on iPod: {m['title']}")
                continue
            existing.add(key)
            cols = [
                src, m["title"], m["artist"], m["album"], m["albumartist"], m["genre"],
                m["composer"], m["comment"], str(m["track_nr"]), str(m["tracks"]),
                str(m["cd_nr"]), str(m["cds"]), str(m["year"]), str(m["duration"]),
                str(m["bitrate"]), str(m["samplerate"]), str(m["channels"]), filetype,
            ]
            mf.write("\t".join(clean(c) for c in cols) + "\n")
            log(f"[{i}/{len(files)}] prepared: {m['title']} - {m['artist']}")
    if skipped_dup:
        log(f"Skipped {skipped_dup} duplicate(s).")

    log("Copying files and writing the iPod database ...")
    rc = live_lines([HELPER, "add", mp, manifest], sys.stdout)
    shutil.rmtree(tmpdir, ignore_errors=True)
    if rc not in (0, 4):
        log(f"Database update failed (code {rc}). Backup is in {bdir}")
        sys.exit(rc or 1)

    sidb = os.path.join(mp, "iPod_Control/iTunes/IC-Info.sidb")
    try:
        os.chmod(sidb, 0o444)
    except Exception:
        pass
    subprocess.run(["sync"], check=False)
    if block:
        log("Done. Unmount the iPod before unplugging it (for example: udisksctl unmount -b %s)." % block)
    else:
        log("Done. Unmount the iPod before unplugging it.")
    if failed_prep:
        log(f"Skipped/failed files: {failed_prep}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped.")
        sys.exit(130)
