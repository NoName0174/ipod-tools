#!/usr/bin/env python3
"""Set up the Phase game on an iPod: pick the device, make a Phase playlist,
and create the per-song analysis files Phase needs. Shows live logs.

Usage:
  ./phase.py [--limit N] [--playlist NAME] [--no-save] [--test] [--backup-dir DIR]

Needs iOpenPod installed (uv tool install iopenpod). This script uses its
installed Python modules. The script selects the iPod, backs up the database,
adds all eligible songs (30 s to 30 min) to the Phase playlist, analyzes them
and writes the result. If the analysis stops, run it again later: finished
songs are reused.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time

VENV_PY = os.path.expanduser("~/.local/share/uv/tools/iopenpod/bin/python")
DEFAULT_BACKUP_BASE = os.environ.get("IPOD_BACKUP_ROOT", os.path.expanduser("~/ipod-backups"))


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def ensure_iopenpod_python() -> None:
    try:
        import iOpenPod  # noqa: F401
    except ImportError:
        if os.path.exists(VENV_PY) and os.path.realpath(sys.executable) != os.path.realpath(VENV_PY):
            os.execv(VENV_PY, [VENV_PY, os.path.abspath(__file__), *sys.argv[1:]])
        log("iOpenPod is not installed. Run: uv tool install iopenpod")
        sys.exit(1)


def main() -> None:
    ensure_iopenpod_python()

    import argparse
    from dataclasses import replace

    from iOpenPod.app.library_workspace import LibraryWorkspace
    from iOpenPod.app.library_write import LibraryPreparationRequest
    from iOpenPod.app.services.device_coordinator import DeviceCoordinator
    from iPodDB.library import MediaType, PlaylistKind
    from storage import Storage
    from storage.host_files import application_config_file
    from storage.platform.native import native_platform_adapter

    ap = argparse.ArgumentParser(description="Prepare the Phase playlist and song analysis on an iPod.")
    ap.add_argument("--limit", type=int, default=0, help="Only use the first N songs (for a quick test)")
    ap.add_argument("--playlist", default="Phase", help="Playlist name (default: Phase)")
    ap.add_argument("--no-save", action="store_true", help="Analyze and check, but do not write to the iPod")
    ap.add_argument("--backup-dir", help="Base folder for the backup (default: ask, ~/ipod-backups)")
    args = ap.parse_args()

    import json as _json

    def ipod_mounts() -> list[str]:
        raw = subprocess.run(
            ["lsblk", "-J", "-b", "-o", "NAME,PATH,LABEL,FSTYPE,MOUNTPOINT,SIZE"],
            capture_output=True, text=True,
        ).stdout
        found: list[str] = []
        try:
            tree = _json.loads(raw or "{}")
        except Exception:
            return found

        def walk(node: dict) -> None:
            for child in node.get("children") or []:
                walk(child)
            m = node.get("mountpoint") or ""
            if m and os.path.isdir(os.path.join(m, "iPod_Control")):
                found.append(m)

        for node in tree.get("blockdevices", []):
            walk(node)
        return found

    log("Starting Phase setup ...")
    log("Looking for connected iPods ...")
    platform = native_platform_adapter()
    storage = Storage(
        platform,
        transaction_recovery_directory=application_config_file(
            "iOpenPod", "TransactionRecovery", platform_name=platform.name
        ),
    )
    coordinator = DeviceCoordinator(storage)
    try:
        discovery = coordinator.discover_devices()
        candidates = list(discovery.candidates)
        if not candidates:
            log("No iPod found. Connect the iPod, unlock it and try again.")
            log("If Linux cannot verify the model, install iOpenPod's udev rule first.")
            sys.exit(1)

        if len(candidates) == 1:
            c = candidates[0]
            print(f"  1) {c.display_name}  ({c.readiness.value})")
            answer = input("Use this iPod? [Y/n]: ").strip().lower()
            if answer in ("n", "no"):
                log("Cancelled.")
                return
            chosen = c
        else:
            print("Select an iPod:")
            for i, c in enumerate(candidates, 1):
                print(f"  {i}) {c.display_name}  ({c.readiness.value})")
            while True:
                raw = input("Number: ").strip()
                if raw.isdigit() and 1 <= int(raw) <= len(candidates):
                    chosen = candidates[int(raw) - 1]
                    break
                print("Enter a number from the list.")

        log(f"Loading {chosen.display_name} ...")
        try:
            active = coordinator.select_device(
                chosen.id,
                reconcile_metadata=False,
                reconcile_sidecars=False,
                initialize_missing=False,
            )
        except Exception as exc:
            log(f"Could not load the iPod: {exc}")
            log("If the message says the device is 'conflicting', the iOpenPod udev rule is missing.")
            sys.exit(1)
        tracks = active.library.tracks
        log(f"Loaded {active.display_name}: {len(tracks)} songs, {len(active.library.playlists)} playlist(s)")

        ws = LibraryWorkspace()
        ws.load(active.library)

        eligible = [
            t.track_id
            for t in ws.tracks
            if t.media_types == (MediaType.AUDIO,) and 30 <= t.length_ms // 1000 <= 1800
        ]
        log(f"Songs that Phase can use (30 s to 30 min): {len(eligible)} of {len(ws.tracks)}")
        if not eligible:
            log("No song is eligible for Phase.")
            sys.exit(1)
        if args.limit:
            eligible = eligible[: args.limit]
            log(f"Test mode: only the first {len(eligible)} song(s)")

        existing = [p for p in ws.playlists if p.name == args.playlist]
        if existing:
            log(f"Updating the playlist '{args.playlist}' ...")
            pl = ws.update(existing[0].playlist_id, is_phase=True)
            pl = ws.set_tracks(pl.playlist_id, tuple(eligible))
        else:
            log(f"Creating the playlist '{args.playlist}' ...")
            pl = ws.create(PlaylistKind.PLAYLIST, args.playlist, track_ids=tuple(eligible), is_phase=True)
        log(f"Playlist '{pl.name}' has {len(pl.track_ids)} song(s) and is selected for Phase.")

        # Make a backup of the databases before any write.
        mounts = ipod_mounts()
        mount = ""
        if len(mounts) == 1:
            mount = mounts[0]
        else:
            name = (chosen.display_name or "").casefold()
            for m in mounts:
                label = (subprocess.run(["lsblk", "-no", "LABEL", m], capture_output=True, text=True).stdout.strip())
                if label.casefold() == name:
                    mount = m
                    break
        if mount and os.path.isdir(os.path.join(mount, "iPod_Control/iTunes")):
            if args.backup_dir:
                backup_base = os.path.expanduser(args.backup_dir)
            else:
                raw = input(f"Where should I save the backup? [{DEFAULT_BACKUP_BASE}]: ").strip()
                backup_base = os.path.expanduser(raw) if raw else DEFAULT_BACKUP_BASE
            bdir = os.path.join(backup_base, "phase-" + time.strftime("%Y%m%d-%H%M%S"))
            try:
                os.makedirs(bdir, exist_ok=True)
                shutil.copytree(os.path.join(mount, "iPod_Control/iTunes"), os.path.join(bdir, "iTunes"), dirs_exist_ok=True)
                log(f"Backup saved to {bdir}")
            except Exception as exc:
                log(f"Backup failed (continuing): {exc}")

        request = LibraryPreparationRequest(
            snapshot=ws.desired_snapshot(),
            source=active,
            workspace_generation=ws.generation,
            workspace_revision=ws.revision,
            delete_omissions=False,
            artwork=ws.artwork_assets,
            media=ws.media_sources,
        )
        cancel = threading.Event()
        last = [0.0]
        last_stage = [""]

        def progress(p) -> None:
            now = time.time()
            stage = str(p.phase)
            msg = (p.message or "").replace("\n", " ").strip()
            if stage != last_stage[0]:
                last_stage[0] = stage
                last[0] = now
                log(f"[{stage}] {msg}")
                return
            if now - last[0] >= 5:
                last[0] = now
                if p.total:
                    log(f"[{stage}] {p.completed}/{p.total} {p.current_item or msg}")
                elif msg:
                    log(f"[{stage}] {msg}")

        log("Preparing changes and analyzing songs (this can take a while) ...")
        review = coordinator.prepare_library(request, progress, cancel)
        errors = [i for i in review.result.issues if str(i.severity).endswith("error")]
        warnings = [i for i in review.result.issues if str(i.severity).endswith("warning")]
        for w in warnings:
            log(f"Warning: {w.message}")
        if review.plan is None or errors:
            for e in errors:
                log(f"Error [{e.code}]: {e.message}")
            log("Preparation failed. Nothing was written to the iPod.")
            sys.exit(1)
        log(f"Analysis and checks done. Files to write: {len(review.file_changes)}")

        if args.no_save:
            log("--no-save: stopping without writing. Run without --no-save to save.")
            return

        log("Saving to the iPod ...")
        result = coordinator.save_library(review, active, progress, cancel)
        save_errors = [i for i in result.issues if str(i.severity).endswith("error")]
        if save_errors:
            for e in save_errors:
                log(f"Error [{e.code}]: {e.message}")
            log("Save failed. Run the script again or restore the backup.")
            sys.exit(1)
        try:
            sidb = os.path.join(mount, "iPod_Control/iTunes/IC-Info.sidb")
            if os.path.exists(sidb):
                os.chmod(sidb, 0o444)
        except Exception:
            pass
        subprocess.run(["sync"], check=False)
        log("Done! Phase is ready. Eject/unmount the iPod before unplugging it.")
    finally:
        try:
            coordinator.close()
        except Exception:
            pass


def simulate() -> None:
    """Show a fake run so you can see the flow. Nothing is read or written."""
    log("[TEST] Simulation mode. No device or file is changed.")
    log("Starting Phase setup ...")
    log("Looking for connected iPods ...")
    time.sleep(0.3)
    print("  1) IPOD  (ready)", flush=True)
    log("[TEST] Auto-answer: Use this iPod? y")
    time.sleep(0.3)
    log("Loading IPOD ...")
    log("Loaded IPOD: 379 songs, 2 playlist(s)")
    log("Songs that Phase can use (30 s to 30 min): 379 of 379")
    log("Updating the playlist 'Phase' ...")
    log("Playlist 'Phase' has 379 song(s) and is selected for Phase.")
    log("[TEST] Auto-answer backup folder: ~/ipod-backups")
    log("Backup saved to /home/user/ipod-backups/phase-20261220-120000")
    log("Preparing changes and analyzing songs (this can take a while) ...")
    for done, title in ((0, "Cast List"), (1, "Man Out of Me"), (2, "Fernando"), (3, "Dancing Queen")):
        time.sleep(0.3)
        log(f"[resources.phase] Phase · Acoustic analysis · librosa · CPU · {done}/379 tracks {done}/379 {title}")
    log("[test] ... (the remaining 375 songs are analyzed the same way)")
    time.sleep(0.3)
    log("[source.check] Checking source")
    log("Analysis and checks done. Files to write: 13")
    log("Saving to the iPod ...")
    time.sleep(0.3)
    log("Done! Phase is ready. Eject/unmount the iPod before unplugging it.")
    log("[TEST] Simulation done. Nothing was changed.")


if __name__ == "__main__":
    try:
        if "--test" in sys.argv:
            simulate()
        else:
            main()
    except KeyboardInterrupt:
        log("Stopped by user.")
        sys.exit(130)
