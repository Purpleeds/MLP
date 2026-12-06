# Screenshots

Taken 2026-12-06 from the real Tauri app (release build, `--no-default-features`, so no AI runtime) running on
Linux (Ubuntu 24.04, WebKitGTK) under Xvfb + openbox + xcompmgr in a cloud VM. The song is the built-in mock track
(`MLP_MOCK=1`, "Paper Satellites" by The Placeholder Band); LRCLIB was stubbed to "not found" because the VM can't
reach it, so the app falls back to the mock lyrics. Windows draws its own title bar on the Settings window, so
that part looks different there.

| File | What it shows |
|---|---|
| `01-lyrics-and-title.png` | Default mode (lyrics + title), fluid background, Korean line romanized with the original underneath |
| `02-hover-toolbar.png` | Hover toolbar: playback, display mode, timing offset, search, share, lock, settings |
| `03-mode-full.png` … `10-mode-custom.png` | Display modes: full, lyrics only, card, title, mini, taskbar bar, overlay, custom |
| `11-settings-song.png` … `17-settings-ai.png` | Settings sections: This song, General, Look, Motion, Players & lyrics, Languages, AI listening |

## Retaking them

```sh
npm ci && npm run build
cargo build --release --no-default-features --features tauri/custom-protocol --manifest-path src-tauri/Cargo.toml
Xvfb :99 -screen 0 1600x1000x24 & export DISPLAY=:99; openbox & xcompmgr &
eval $(dbus-launch --sh-syntax)
LIBGL_ALWAYS_SOFTWARE=1 MLP_MOCK=1 ./src-tauri/target/release/mlp &
xdotool key ctrl+alt+shift+m                         # next display mode
./src-tauri/target/release/mlp --settings=look       # open a Settings section
import -window root shot.png                         # ImageMagick
```

`--features tauri/custom-protocol` matters: a plain `cargo build` loads the dev server (localhost:1420) instead of
the built files. The fluid background needs a few seconds to start with software GL.
