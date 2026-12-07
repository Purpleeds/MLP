# mediaremote-adapter (vendored)

Source: https://github.com/ungive/mediaremote-adapter, tag v0.9.1 (commit ca788dc), BSD-3-Clause (see LICENSE).
Only the adapter sources are kept, plus the test client's header they include (no test client, CMake or tooling).

Why: since macOS 15.4 only Apple-signed processes may read the system "Now Playing" info (MediaRemote).
`/usr/bin/perl` is one of them, so MLP runs `bin/mediaremote-adapter.pl` with perl, which loads this
framework and streams what any app plays (Safari / Chrome / Firefox tabs, Spotify, Music, ...) as JSON.

`src-tauri/build.rs` compiles it with clang into `src-tauri/macos/build/MediaRemoteAdapter.framework`
(the .pl script goes into the framework's Resources); `tauri.macos.conf.json` bundles that framework into
`MLP.app/Contents/Frameworks`. `src-tauri/src/media_unix.rs` runs it. To update: copy the same folders
from a newer tag and adjust the source list in build.rs if files were added.
