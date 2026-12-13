# deadbeef-lrc-viewer

A read-only lyrics panel for [DeaDBeeF](https://deadbeef.sourceforge.io/) (GTK3) that shows the `.lrc` file sitting next to the playing track.

- `Album/01. Song.flac` shows `Album/01. Song.lrc`.
- Timed lyrics follow playback: the current line is at full brightness and kept centered, the rest are dimmed. Only the color changes, so text never resizes or re-wraps while you follow along.
- Untimed `.lrc` files show as plain, scrollable text.
- Tracks without a `.lrc` show "No lyrics". A `.lrc` added or changed while the track plays is picked up within a couple of seconds.
- It never writes tags or files and never goes online. Getting lyrics is up to you (for example from [LRCLIB](https://lrclib.net)), which keeps your files exactly as you left them and makes the same `.lrc` files usable by other players and servers such as Jellyfin.

## LRC support

- Timestamps `[mm:ss]`, `[mm:ss.x]`, `[mm:ss.xx]` and `[mm:ss.xxx]`, including several on one line (`[00:12.00][01:30.00]Chorus`).
- `[offset:+/-ms]` is applied; ID tags such as `[ar:]` and `[ti:]` are skipped.
- Enhanced LRC word timestamps (`<00:12.34>`) are stripped and the line is shown whole.
- Empty timed lines (instrumental breaks) show as a music note.
- Files that are not valid UTF-8 are read as Windows-1252; a UTF-8 BOM is ignored.

## Build and install

Needs the DeaDBeeF plugin headers (`deadbeef/deadbeef.h` and `deadbeef/gtkui_api.h`, installed with the player or a `deadbeef-plugin-dev` style package), GTK 3 development files, and a C compiler.

```
make install   # builds and copies lrc_viewer_gtk3.so to ~/.local/lib/deadbeef
```

Restart DeaDBeeF, turn on View > Design Mode, right-click where the panel should go, choose Insert > LRC Viewer, then turn Design Mode off.

## Upkeep

The plugin only depends on DeaDBeeF's plugin API (which stays backward compatible) and GTK 3. If the panel ever disappears after a DeaDBeeF update, run `make install` again. The plugin refuses to load, rather than misbehave, if DeaDBeeF's GTK UI API changes major version; that would need a code update.
