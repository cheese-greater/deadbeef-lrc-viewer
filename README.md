# deadbeef-lrc-viewer

A read-only lyrics panel for [DeaDBeeF](https://deadbeef.sourceforge.io/) (GTK3) that shows the `.lrc` file sitting next to the playing track.

- `Album/01. Song.flac` shows `Album/01. Song.lrc`.
- Timed lyrics follow playback: the current line is at full brightness and kept centered, the rest are dimmed. Only the color changes, so text never resizes or re-wraps while you follow along.
- Untimed `.lrc` files show as plain, scrollable text.
- Tracks without a `.lrc` show "No lyrics". A `.lrc` added or changed while the track plays is picked up within a couple of seconds.
- It never writes tags or files and never goes online. Lyrics come from `.lrc` files you add, for example with the [lyrics scripts](#getting-lyrics-scripts) in this repo. Your audio files stay exactly as they are, and the same `.lrc` files work in other players and servers such as Jellyfin.

## LRC support

- Timestamps `[mm:ss]`, `[mm:ss.x]`, `[mm:ss.xx]` and `[mm:ss.xxx]`, including several on one line (`[00:12.00][01:30.00]Chorus`).
- `[offset:+/-ms]` is applied; ID tags such as `[ar:]` and `[ti:]` are skipped.
- Enhanced LRC word timestamps (`<00:12.34>`) are stripped and the line is shown whole.
- Empty timed lines (instrumental breaks) show as a music note.
- Files that are not valid UTF-8 are read as Windows-1252; a UTF-8 BOM is ignored.

## Build and install

Works with DeaDBeeF 1.9 or newer. Needs the DeaDBeeF plugin headers (`deadbeef/deadbeef.h` and `deadbeef/gtkui_api.h`, installed with the player or a `deadbeef-plugin-dev` style package), GTK 3 development files, and a C compiler.

```
make install   # builds and copies lrc_viewer_gtk3.so to ~/.local/lib/deadbeef
```

Restart DeaDBeeF, turn on View > Design Mode, right-click where the panel should go, choose Insert > LRC Viewer, then turn Design Mode off.

## Getting lyrics (scripts)

`scripts/` has two Python scripts that fill a music library with verified `.lrc` files from [LRCLIB](https://lrclib.net), a free, open lyrics database. They never write into the audio files: no `LYRICS` tags, no rewritten FLACs.

### How matching works

A record from LRCLIB is accepted only when all of these hold:

- The title matches, ignoring case, punctuation, accents, `feat.` credits and remaster notes.
- One of the track's artists (`ARTIST` values or `ALBUMARTIST`) matches one of LRCLIB's, after splitting on `&`, `,`, `feat.` and similar.
- The length is within 2 seconds of the track.

Synced lyrics are used when their timestamps never go backwards, end before the track does, and have at least 3 timed lines. When the first match only has plain lyrics, the script searches for another verified copy that has synced ones. Otherwise the plain lyrics are kept. No match means no file, never a near guess.

Instrumental and karaoke releases get no lyrics even if LRCLIB has some; a cappella tracks keep theirs.

Some wrong lyrics pass every check anyway, mostly instrumental jazz that LRCLIB has lyrics from other songs filed under. List those in `~/.local/share/music-lyrics/no-lyrics.txt`, one per line: an artist folder (nothing in it gets lyrics, except tracks with "vocal" in the title) or a single track path relative to the library. Lines starting with `#` are comments.

### Usage

Python 3 only, no packages to install; MP3 support uses `ffprobe` from FFmpeg. Results and the list of written files are kept in `~/.local/share/music-lyrics/`. Point the scripts at your library with `--library` (the default is `/mnt/media/music`); see `--help` for the rest.

1. Look up lyrics. Only reads the library; resumable, so rerun it any time, for example after adding music:

    ```
    python3 scripts/lyrics_lookup.py
    python3 scripts/lyrics_lookup.py --upgrade-plain     # retry tracks that only got plain lyrics
    python3 scripts/lyrics_lookup.py --retry-not-found   # retry tracks LRCLIB had nothing for
    ```

2. Review and write the `.lrc` files:

    ```
    python3 scripts/lyrics_write.py --review 20   # random matches, our tags against LRCLIB's
    python3 scripts/lyrics_write.py --dry-run     # counts only
    python3 scripts/lyrics_write.py               # write
    ```

    An existing `.lrc` is only replaced if this script wrote it and it is unchanged since; every write is logged to `written.jsonl` with a checksum.

3. Copy the `.lrc` files to another copy of the library, for example a Jellyfin server over SMB:

    ```
    rsync -rtv --include='*/' --include='*.lrc' --exclude='*' --prune-empty-dirs /path/to/music/ /path/to/share/
    ```

## Upkeep

The plugin only depends on DeaDBeeF's plugin API (which stays backward compatible) and GTK 3. If the panel ever disappears after a DeaDBeeF update, run `make install` again. The plugin refuses to load, rather than misbehave, if DeaDBeeF's GTK UI API changes major version; that would need a code update.

## License

MIT, see [LICENSE](LICENSE).
