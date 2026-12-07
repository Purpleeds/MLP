//! Now-playing on macOS and Linux (Upgrade 21), same events / commands as the Windows GSMTC module.
//! - Linux: MPRIS over D-Bus (Spotify, browsers, VLC, most players).
//! - macOS: the system Now Playing info (MediaRemote, via the bundled perl adapter: browsers, Spotify,
//!   Music, ...), AppleScript for Spotify and Music as the fallback.
//! Polled every 500 ms on a background thread; `now-playing` is emitted on change.

use serde::{Deserialize, Serialize};
use std::sync::mpsc::{channel, RecvTimeoutError, Sender};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tauri::{AppHandle, Emitter};

const POLL: Duration = Duration::from_millis(500);

#[derive(Clone, Debug, Serialize, PartialEq, Default)]
#[serde(rename_all = "camelCase")]
pub struct NowPlaying {
    pub source_app: String,
    pub source_kind: String,
    pub title: String,
    pub artist: String,
    pub album: String,
    pub duration_ms: f64,
    pub artwork: Option<String>,
    pub status: String,
    pub position_ms: f64,
    pub updated_at_ms: f64,
    pub rate: f64,
    pub timeline_ok: bool,
    pub can_seek: bool,
    pub artwork_same: bool,
}

#[derive(Clone, Debug, Deserialize, Default)]
#[serde(rename_all = "camelCase")]
pub struct MediaConfig {
    pub allow_other: bool,
    pub ignore: Vec<String>,
    pub prefer: String,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "action", rename_all = "camelCase")]
pub enum Control {
    Play,
    Pause,
    Toggle,
    Next,
    Prev,
    Seek { ms: f64 },
}

static CONFIG: Mutex<Option<MediaConfig>> = Mutex::new(None);
static LATEST: Mutex<Option<NowPlaying>> = Mutex::new(None);
static CONTROL_TX: OnceLock<Sender<Control>> = OnceLock::new();

pub fn classify(id: &str) -> &'static str {
    let a = id.to_ascii_lowercase();
    if a.contains("spotify") {
        "spotify"
    } else if a.contains("youtube-music") || a.contains("youtubemusic") || a.contains("pear") {
        "ytmusic-app"
    } else if ["chrom", "firefox", "brave", "edge", "opera", "vivaldi", "safari", "arc"].iter().any(|b| a.contains(b)) {
        "browser"
    } else {
        "other"
    }
}

fn now_ms() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_millis() as f64).unwrap_or(0.0)
}

fn allowed(kind: &str, id: &str, cfg: &MediaConfig) -> bool {
    let low = id.to_ascii_lowercase();
    if cfg.ignore.iter().any(|i| !i.trim().is_empty() && low.contains(&i.trim().to_ascii_lowercase())) {
        return false;
    }
    kind != "other" || cfg.allow_other
}

#[cfg(target_os = "linux")]
mod os {
    use super::*;
    use mpris::{PlaybackStatus, Player, PlayerFinder};

    pub struct Poller {
        finder: Option<PlayerFinder>,
    }

    impl Poller {
        pub fn new() -> Self {
            Self { finder: PlayerFinder::new().ok() }
        }

        fn pick(&self, cfg: &MediaConfig) -> Option<Player> {
            let players = self.finder.as_ref()?.find_all().ok()?;
            let mut best: Option<(i32, Player)> = None;
            for p in players {
                let id = p.identity().to_string();
                let kind = classify(&format!("{} {}", p.bus_name(), id));
                if !allowed(kind, &id, cfg) {
                    continue;
                }
                let playing = matches!(p.get_playback_status(), Ok(PlaybackStatus::Playing));
                let preferred = cfg.prefer == kind;
                let score = (playing as i32) * 2 + preferred as i32;
                if best.as_ref().map(|(s, _)| score > *s).unwrap_or(true) {
                    best = Some((score, p));
                }
            }
            best.map(|(_, p)| p)
        }

        pub fn snapshot(&mut self, cfg: &MediaConfig) -> Option<NowPlaying> {
            if self.finder.is_none() {
                self.finder = PlayerFinder::new().ok();
            }
            let p = self.pick(cfg)?;
            let md = p.get_metadata().ok()?;
            let id = p.identity().to_string();
            let status = match p.get_playback_status() {
                Ok(PlaybackStatus::Playing) => "playing",
                Ok(PlaybackStatus::Paused) => "paused",
                _ => "stopped",
            };
            let duration_ms = md.length().map(|d| d.as_millis() as f64).unwrap_or(0.0);
            let position_ms = p.get_position().map(|d| d.as_millis() as f64).unwrap_or(0.0);
            Some(NowPlaying {
                source_kind: classify(&format!("{} {}", p.bus_name(), id)).into(),
                source_app: id,
                title: md.title().unwrap_or("").to_string(),
                artist: md.artists().map(|a| a.join(", ")).unwrap_or_default(),
                album: md.album_name().unwrap_or("").to_string(),
                duration_ms,
                artwork: md.art_url().map(String::from),
                status: status.into(),
                position_ms,
                updated_at_ms: now_ms(),
                rate: p.get_playback_rate().unwrap_or(1.0),
                timeline_ok: duration_ms > 0.0,
                can_seek: p.can_seek().unwrap_or(false),
                artwork_same: false,
            })
        }

        pub fn control(&mut self, cfg: &MediaConfig, c: Control) {
            let Some(p) = self.pick(cfg) else { return };
            let _ = match c {
                Control::Play => p.play(),
                Control::Pause => p.pause(),
                Control::Toggle => p.play_pause(),
                Control::Next => p.next(),
                Control::Prev => p.previous(),
                Control::Seek { ms } => match p.get_metadata().ok().and_then(|m| m.track_id()) {
                    Some(track) => p.set_position(track, &Duration::from_millis(ms.max(0.0) as u64)),
                    None => Ok(()),
                },
            };
        }
    }
}

#[cfg(target_os = "macos")]
mod os {
    //! Since macOS 15.4 only Apple-signed processes may read the system "Now Playing" info (MediaRemote),
    //! which is the only place browsers (Safari / Chrome / Firefox tabs) report what they play. `/usr/bin/perl`
    //! is one of them, so the vendored mediaremote-adapter (src-tauri/macos, bundled as
    //! Contents/Frameworks/MediaRemoteAdapter.framework) is run with perl and streams JSON lines.
    //! When the adapter is missing or keeps failing, Spotify and Music are still read through AppleScript.
    use super::*;
    use serde_json::{Map, Value};
    use std::io::{BufRead, BufReader};
    use std::path::PathBuf;
    use std::process::{Command, Stdio};
    use std::sync::Arc;

    const PERL: &str = "/usr/bin/perl";
    const FRAMEWORK: &str = "MediaRemoteAdapter.framework";
    /// Waits before restarting the adapter after it exited: 2 s, 10 s, then every 60 s.
    const RETRY: [u64; 3] = [2, 10, 60];

    #[derive(Clone)]
    struct Adapter {
        script: PathBuf,
        framework: PathBuf,
    }

    impl Adapter {
        /// Contents/Frameworks next to the app's MacOS folder (tauri-build also copies it to target/Frameworks
        /// for `tauri dev`), else the build folder in the source tree.
        fn find() -> Option<Self> {
            let mut dirs = Vec::new();
            if let Ok(exe) = std::env::current_exe().and_then(|e| e.canonicalize()) {
                if let Some(d) = exe.parent().and_then(|d| d.parent()) {
                    dirs.push(d.join("Frameworks"));
                }
            }
            dirs.push(PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("macos/build"));
            dirs.into_iter().find_map(|d| {
                let framework = d.join(FRAMEWORK);
                let script = framework.join("Resources/mediaremote-adapter.pl");
                (script.is_file()).then_some(Self { script, framework })
            })
        }

        fn command(&self) -> Command {
            let mut c = Command::new(PERL);
            c.arg(&self.script).arg(&self.framework);
            c
        }
    }

    #[derive(Default)]
    struct Shared {
        /// Latest full payload (diffs merged in); None = no output yet / adapter not running.
        state: Option<Map<String, Value>>,
        /// data: URL of the current artwork (only rebuilt when the adapter sends new artwork).
        art: Option<String>,
        running: bool,
        /// The adapter printed at least one line during this run (MediaRemote access works).
        working: bool,
    }

    fn art_url(state: &Map<String, Value>) -> Option<String> {
        let data = state.get("artworkData")?.as_str()?;
        let mime = state.get("artworkMimeType").and_then(Value::as_str).unwrap_or("image/jpeg");
        Some(format!("data:{mime};base64,{}", data.replace(['\n', '\r'], "")))
    }

    fn apply(shared: &Mutex<Shared>, line: &str) {
        let Ok(v) = serde_json::from_str::<Value>(line) else { return };
        if v.get("type").and_then(Value::as_str) != Some("data") {
            return;
        }
        let payload = v.get("payload").and_then(Value::as_object).cloned().unwrap_or_default();
        let diff = v.get("diff").and_then(Value::as_bool).unwrap_or(false);
        let mut sh = shared.lock().unwrap();
        sh.working = true;
        let art_changed = payload.contains_key("artworkData");
        let state = if diff {
            let mut st = sh.state.take().unwrap_or_default();
            for (k, val) in payload {
                if val.is_null() {
                    st.remove(&k);
                } else {
                    st.insert(k, val);
                }
            }
            st
        } else {
            payload
        };
        if art_changed || !diff {
            sh.art = art_url(&state);
        }
        sh.state = Some(state);
    }

    fn spawn_stream(adapter: &Adapter, shared: Arc<Mutex<Shared>>) -> bool {
        let child = adapter
            .command()
            .args(["stream", "--micros", "--debounce=50"])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn();
        let mut child = match child {
            Ok(c) => c,
            Err(e) => {
                eprintln!("[media] can't start the MediaRemote adapter: {e}");
                return false;
            }
        };
        {
            let mut sh = shared.lock().unwrap();
            sh.running = true;
            sh.working = false;
            sh.state = None;
            sh.art = None;
        }
        if let Some(err) = child.stderr.take() {
            std::thread::spawn(move || {
                // Every stderr line is a (usually harmless) error message; keep a few for diagnosis.
                for line in BufReader::new(err).lines().map_while(Result::ok).take(50) {
                    eprintln!("[media] adapter: {line}");
                }
            });
        }
        let out = child.stdout.take();
        let _ = std::thread::Builder::new().name("media-adapter".into()).spawn(move || {
            if let Some(out) = out {
                for line in BufReader::new(out).lines().map_while(Result::ok) {
                    apply(&shared, &line);
                }
            }
            let status = child.wait();
            eprintln!("[media] MediaRemote adapter exited: {status:?}");
            let mut sh = shared.lock().unwrap();
            sh.running = false;
            sh.state = None;
            sh.art = None;
        });
        true
    }

    fn num(v: Option<&Value>) -> Option<f64> {
        v.and_then(Value::as_f64)
    }

    fn from_state(st: &Map<String, Value>, art: Option<String>, cfg: &MediaConfig) -> Option<NowPlaying> {
        let text = |k: &str| st.get(k).and_then(Value::as_str).unwrap_or("").trim().to_string();
        let title = text("title");
        if title.is_empty() {
            return None;
        }
        let mut id = text("parentApplicationBundleIdentifier");
        if id.is_empty() {
            id = text("bundleIdentifier");
        }
        let kind = classify(&id);
        // Apple Music is the Mac's own player: follow it without "other media apps".
        if !(allowed(kind, &id, cfg) || id.eq_ignore_ascii_case("com.apple.Music")) {
            return None;
        }
        let playing = st.get("playing").and_then(Value::as_bool).unwrap_or(false);
        let duration_ms = num(st.get("durationMicros")).unwrap_or(0.0) / 1000.0;
        let elapsed = num(st.get("elapsedTimeMicros"));
        let updated = num(st.get("timestampEpochMicros")).map(|t| t / 1000.0).unwrap_or_else(now_ms);
        let rate = num(st.get("playbackRate")).filter(|r| *r > 0.0).unwrap_or(1.0);
        Some(NowPlaying {
            source_app: id.clone(),
            source_kind: kind.into(),
            title,
            artist: text("artist"),
            album: text("album"),
            duration_ms,
            artwork: art,
            status: if playing { "playing" } else { "paused" }.into(),
            position_ms: elapsed.unwrap_or(0.0) / 1000.0,
            updated_at_ms: updated,
            rate,
            timeline_ok: duration_ms > 0.0 && elapsed.is_some(),
            can_seek: duration_ms > 0.0,
            artwork_same: false,
        })
    }

    /// One player through AppleScript: "playing|title|artist|album|duration s|position s".
    fn query(app: &str) -> Option<Vec<String>> {
        let dur = if app == "Spotify" { "(duration of current track) / 1000" } else { "duration of current track" };
        let script = format!(
            "if application \"{app}\" is running then tell application \"{app}\" to if player state is not stopped then return (player state as text) & \"|\" & name of current track & \"|\" & artist of current track & \"|\" & album of current track & \"|\" & ({dur}) & \"|\" & player position"
        );
        let out = Command::new("osascript").args(["-e", &script]).output().ok()?;
        let s = String::from_utf8_lossy(&out.stdout).trim().to_string();
        let parts: Vec<String> = s.split('|').map(String::from).collect();
        (parts.len() >= 6).then_some(parts)
    }

    fn parse_num(s: &str) -> f64 {
        s.trim().replace(',', ".").parse().unwrap_or(0.0)
    }

    fn applescript_snapshot(cfg: &MediaConfig) -> Option<NowPlaying> {
        let mut found = Vec::new();
        for app in ["Spotify", "Music"] {
            let kind = if app == "Spotify" { "spotify" } else { "other" };
            if app == "Spotify" && !allowed(kind, app, cfg) {
                continue;
            }
            if let Some(p) = query(app) {
                found.push((app, kind, p));
            }
        }
        found.sort_by_key(|(_, _, p)| (p[0] != "playing") as u8);
        let (app, kind, p) = found.into_iter().next()?;
        let duration_ms = parse_num(&p[4]) * 1000.0;
        Some(NowPlaying {
            source_app: app.into(),
            source_kind: kind.into(),
            title: p[1].clone(),
            artist: p[2].clone(),
            album: p[3].clone(),
            duration_ms,
            artwork: None,
            status: if p[0] == "playing" { "playing".into() } else { "paused".into() },
            position_ms: parse_num(&p[5]) * 1000.0,
            updated_at_ms: now_ms(),
            rate: 1.0,
            timeline_ok: duration_ms > 0.0,
            can_seek: true,
            artwork_same: false,
        })
    }

    pub struct Poller {
        adapter: Option<Adapter>,
        shared: Arc<Mutex<Shared>>,
        /// Earliest time of the next adapter start, and how many runs ended so far.
        next_start: Instant,
        runs: usize,
        /// Adapter runs that ended without printing anything (no MediaRemote access) in a row.
        dead_runs: usize,
    }

    impl Poller {
        pub fn new() -> Self {
            let adapter = Adapter::find();
            match &adapter {
                Some(a) => println!("[media] MediaRemote adapter: {}", a.framework.display()),
                None => eprintln!("[media] MediaRemote adapter not found; only Spotify / Music (AppleScript) are followed"),
            }
            Self { adapter, shared: Arc::default(), next_start: Instant::now(), runs: 0, dead_runs: 0 }
        }

        /// (Re)starts the stream when it isn't running; true while it runs.
        fn ensure(&mut self) -> bool {
            let Some(adapter) = self.adapter.clone() else { return false };
            let (running, working) = {
                let sh = self.shared.lock().unwrap();
                (sh.running, sh.working)
            };
            if running {
                return true;
            }
            if Instant::now() < self.next_start {
                return false;
            }
            if self.runs > 0 {
                self.dead_runs = if working { 0 } else { self.dead_runs + 1 };
            }
            let wait = RETRY[self.dead_runs.min(RETRY.len() - 1)];
            self.next_start = Instant::now() + Duration::from_secs(wait);
            self.runs += 1;
            spawn_stream(&adapter, self.shared.clone())
        }

        pub fn snapshot(&mut self, cfg: &MediaConfig) -> Option<NowPlaying> {
            if self.ensure() {
                let sh = self.shared.lock().unwrap();
                if sh.working {
                    return sh.state.as_ref().and_then(|st| from_state(st, sh.art.clone(), cfg));
                }
            }
            applescript_snapshot(cfg)
        }

        pub fn control(&mut self, _cfg: &MediaConfig, c: Control) {
            let Some(app) = LATEST.lock().unwrap().as_ref().map(|n| n.source_app.clone()) else { return };
            let working = self.shared.lock().unwrap().working;
            if let (Some(a), true) = (&self.adapter, working) {
                let mut cmd = a.command();
                match c {
                    Control::Seek { ms } => cmd.args(["seek", &((ms.max(0.0) * 1000.0) as u64).to_string()]),
                    other => {
                        let id = match other {
                            Control::Play => 0,
                            Control::Pause => 1,
                            Control::Toggle => 2,
                            Control::Next => 4,
                            _ => 5,
                        };
                        cmd.args(["send", &id.to_string()])
                    }
                };
                let _ = cmd.stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).status();
                return;
            }
            if app != "Spotify" && app != "Music" {
                return;
            }
            let cmd = match c {
                Control::Play => "play".to_string(),
                Control::Pause => "pause".to_string(),
                Control::Toggle => "playpause".to_string(),
                Control::Next => "next track".to_string(),
                Control::Prev => "previous track".to_string(),
                Control::Seek { ms } => format!("set player position to {}", ms.max(0.0) / 1000.0),
            };
            let _ = Command::new("osascript").args(["-e", &format!("tell application \"{app}\" to {cmd}")]).output();
        }
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        const FULL: &str = r#"{"type":"data","diff":false,"payload":{"bundleIdentifier":"com.google.Chrome.helper","parentApplicationBundleIdentifier":"com.google.Chrome","playing":true,"title":"Song","artist":"Artist","durationMicros":200000000,"elapsedTimeMicros":12500000,"timestampEpochMicros":1765000000000000,"playbackRate":1,"artworkMimeType":"image/png","artworkData":"iVBO\nRw0K"}}"#;

        #[test]
        fn stream_full_then_diff() {
            let sh = Mutex::new(Shared::default());
            apply(&sh, FULL);
            let cfg = MediaConfig::default();
            let g = sh.lock().unwrap();
            let np = from_state(g.state.as_ref().unwrap(), g.art.clone(), &cfg).unwrap();
            assert_eq!(np.source_app, "com.google.Chrome");
            assert_eq!(np.source_kind, "browser");
            assert_eq!(np.status, "playing");
            assert_eq!(np.duration_ms, 200000.0);
            assert_eq!(np.position_ms, 12500.0);
            assert_eq!(np.updated_at_ms, 1765000000000.0);
            assert!(np.timeline_ok);
            assert_eq!(np.artwork.as_deref(), Some("data:image/png;base64,iVBORw0K"));
            drop(g);

            // A diff: paused, album appears, artwork removed.
            apply(&sh, r#"{"type":"data","diff":true,"payload":{"playing":false,"album":"LP","artworkData":null}}"#);
            let g = sh.lock().unwrap();
            let np = from_state(g.state.as_ref().unwrap(), g.art.clone(), &cfg).unwrap();
            assert_eq!(np.status, "paused");
            assert_eq!(np.album, "LP");
            assert_eq!(np.title, "Song");
            assert!(np.artwork.is_none());
            drop(g);

            // Nothing playing: empty full payload.
            apply(&sh, r#"{"type":"data","diff":false,"payload":{}}"#);
            let g = sh.lock().unwrap();
            assert!(from_state(g.state.as_ref().unwrap(), None, &cfg).is_none());
        }

        #[test]
        fn other_apps_need_the_setting_but_music_does_not() {
            let st = |id: &str| {
                serde_json::from_str::<Map<String, Value>>(&format!(r#"{{"bundleIdentifier":"{id}","playing":true,"title":"T"}}"#)).unwrap()
            };
            let off = MediaConfig::default();
            assert!(from_state(&st("org.videolan.vlc"), None, &off).is_none());
            assert!(from_state(&st("com.apple.Music"), None, &off).is_some());
            assert!(from_state(&st("com.apple.Safari"), None, &off).is_some());
            assert!(from_state(&st("com.spotify.client"), None, &off).is_some());
            let on = MediaConfig { allow_other: true, ..Default::default() };
            assert!(from_state(&st("org.videolan.vlc"), None, &on).is_some());
        }
    }
}

#[cfg(not(any(target_os = "linux", target_os = "macos")))]
mod os {
    use super::*;
    pub struct Poller;
    impl Poller {
        pub fn new() -> Self {
            Self
        }
        pub fn snapshot(&mut self, _cfg: &MediaConfig) -> Option<NowPlaying> {
            None
        }
        pub fn control(&mut self, _cfg: &MediaConfig, _c: Control) {}
    }
}

pub fn start(app: AppHandle) {
    let (tx, rx) = channel::<Control>();
    let _ = CONTROL_TX.set(tx);
    std::thread::Builder::new()
        .name("media".into())
        .spawn(move || {
            let mut poller = os::Poller::new();
            let mut last: Option<NowPlaying> = None;
            let mut next = Instant::now();
            loop {
                match rx.recv_timeout(next.saturating_duration_since(Instant::now())) {
                    Ok(c) => {
                        let cfg = CONFIG.lock().unwrap().clone().unwrap_or_default();
                        poller.control(&cfg, c);
                        continue;
                    }
                    Err(RecvTimeoutError::Disconnected) => break,
                    Err(RecvTimeoutError::Timeout) => {}
                }
                next = Instant::now() + POLL;
                let cfg = CONFIG.lock().unwrap().clone().unwrap_or_default();
                let np = poller.snapshot(&cfg);
                // Position moves every poll; only emit when something else changed or it jumped.
                let changed = match (&np, &last) {
                    (Some(a), Some(b)) => {
                        let expected = b.position_ms + if b.status == "playing" { a.updated_at_ms - b.updated_at_ms } else { 0.0 };
                        a.title != b.title
                            || a.artist != b.artist
                            || a.album != b.album
                            || a.source_app != b.source_app
                            || a.status != b.status
                            || a.duration_ms != b.duration_ms
                            || a.artwork != b.artwork
                            || (a.position_ms - expected).abs() > 1500.0
                    }
                    (None, None) => false,
                    _ => true,
                };
                if changed {
                    if let Some(n) = &np {
                        crate::tray::set_tooltip(&app, &format!("MLP — {} · {}", n.title, n.artist));
                    }
                    *LATEST.lock().unwrap() = np.clone();
                    // Don't resend the (large) artwork data URL when only playback state changed.
                    let same_art = matches!((&np, &last), (Some(a), Some(b)) if a.artwork.is_some() && a.artwork == b.artwork);
                    let payload = np.clone().map(|mut n| {
                        if same_art {
                            n.artwork = None;
                            n.artwork_same = true;
                        }
                        n
                    });
                    let _ = app.emit("now-playing", &payload);
                    last = np;
                }
            }
        })
        .expect("spawn media thread");
}

pub fn latest() -> Option<NowPlaying> {
    LATEST.lock().unwrap().clone()
}

#[tauri::command]
pub fn get_now_playing() -> Option<NowPlaying> {
    latest()
}

#[tauri::command]
pub fn media_control(control: Control) {
    if let Some(tx) = CONTROL_TX.get() {
        let _ = tx.send(control);
    }
}

#[tauri::command]
pub fn set_media_config(config: MediaConfig) {
    *CONFIG.lock().unwrap() = Some(config);
}
