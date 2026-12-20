# ipod-tools

Two small command-line scripts for an iPod (built for an iPod nano 5G on Linux):

- `move_songs.py` — add songs to the iPod and keep the games and auth file safe. (I used the [Ipod Click Wheel Game Preservation Project](https://github.com/Olsro/ipodclickwheelgamespreservationproject/releases))
- `phase.py` — make the Phase game find your songs.

Both scripts work the same way:

1. Find the connected iPods and ask you to pick one.
2. Ask where to save a backup of the iPod database (default: `~/ipod-backups`).
3. Print a log with timestamps of every step.

Both have `--test` and `--help`.

## Requirements

- Linux with `udisksctl` (for mounting the iPod), `ffprobe` and `ffmpeg`.
- `move_songs.py` needs the `ipod_music` helper binary (source: `ipod_music.c`).
  The script looks for it in this order: `IPOD_HELPER` path, `PATH`, then the
  script's own folder. Build it with libgpod, glib and zlib, for example:
  `gcc ipod_music.c -o ipod_music $(pkg-config --cflags --libs libgpod-1.0 glib-2.0 zlib)`.
- `phase.py` needs iOpenPod: `uv tool install iopenpod`. The script finds the
  iOpenPod Python environment in `~/.local/share/uv/tools/iopenpod` automatically.
  On Linux, iOpenPod also needs its udev rule:
  `/etc/udev/rules.d/61-iopenpod.rules` (inside the app: Settings → Media Tools,
  or the setup prompt).

Tested with an iPod nano 5G. Other iPod models are not tested.

## move_songs.py

```sh
./move_songs.py ~/Music/NewAlbum            # add a folder
./move_songs.py song1.mp3 song2.mp3         # add single files
./move_songs.py --convert ~/Music/FLAC      # convert FLAC/Opus/OGG to M4A, then add
./move_songs.py --list                      # show the songs on the iPod
./move_songs.py --remove                    # remove songs: pick from a numbered list
./move_songs.py --remove "some words"       # remove songs: search first, then pick
./move_songs.py --dry-run ~/Music/Album     # show what would be added, write nothing
./move_songs.py --test                      # simulated run, changes nothing
```

Removing songs uses iOpenPod (same requirement as `phase.py`) so the music
database, playlists and Phase data stay in sync. You see a numbered list of
matches, enter numbers (for example `3 7 10-12`) or `all`, then confirm.
The script asks where to save the backup first and deletes the song files and
their database entries.

Useful options:

- `--device MOUNT` — use this mount point and skip the device menu.
- `--remove [TEXT ...]` — remove songs instead of adding them.
- `--backup-dir DIR` — save the backup under `DIR/music-sync-<date>` instead of
  asking. Without it, the script asks for the backup folder.
- Songs already on the iPod (same title and artist) are skipped.
- `IC-Info.sidb` (the games auth file) is locked read-only again after a sync.

## phase.py

```sh
./phase.py                    # select iPod, make the "Phase" playlist from all songs, analyze, save
./phase.py --limit 5          # test with only the first 5 songs
./phase.py --no-save          # analyze and check, write nothing
./phase.py --test             # simulated run, changes nothing
```

Useful options:

- `--playlist NAME` — playlist name (default: `Phase`).
- `--limit N` — only put the first N eligible songs in the playlist.
- `--backup-dir DIR` — save the backup under `DIR/phase-<date>` instead of asking.

Phase only accepts songs from 30 seconds to 30 minutes long, so only those go in
the playlist. The first run analyzes every new song and can take a long time
(about 20 seconds per song on a CPU). Analysis results are kept on the iPod, so
if you stop the script and run it again later, finished songs are not analyzed
again. For the game to use the playlist, the playlist must be marked for Phase
and the `Phase Data` files must exist; the script does both.

When it finishes, unmount the iPod before unplugging it, for example:

```sh
udisksctl unmount -b /dev/sdd1
```

## Notes

- The scripts back up only the iPod's `iTunes` database folder, not the songs.
- The scripts do not remove songs, games or the auth file.
