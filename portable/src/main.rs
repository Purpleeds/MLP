//! MLP portable: a single exe that runs MLP without installing it.
//!
//! The payload (mlp.exe + DirectML / MSVC / OpenMP runtime DLLs, see build.rs) is unpacked once per
//! build into `%LOCALAPPDATA%\MLP\portable\<version>-<id>` (written to a temp folder, then renamed, so
//! a half-written copy is never used), then mlp.exe is started from there with our arguments and
//! `MLP_PORTABLE_EXE` = this exe's path. Settings, lyrics cache and AI downloads stay where the
//! installed app keeps them (%APPDATA%\com.mlp.lyrics), so both share one setup.
//!
//! Also: asks for the WebView2 runtime when Windows has none (old Windows 10), points "Start with
//! Windows" at this exe instead of the unpacked copy, and removes copies of older builds.
#![cfg_attr(windows, windows_subsystem = "windows")]

use std::path::{Path, PathBuf};
use std::process::Command;

static PAYLOAD: &[u8] = include_bytes!(concat!(env!("OUT_DIR"), "/payload.zip"));
const ID: &str = env!("MLP_PAYLOAD_ID");
const EMPTY: bool = matches!(env!("MLP_PAYLOAD_FILES").as_bytes(), b"0");
const MARKER: &str = ".complete";

fn main() {
    if let Err(e) = run() {
        message(&format!("MLP couldn't start.\n\n{e}"), true);
        std::process::exit(1);
    }
}

fn run() -> Result<(), String> {
    if EMPTY {
        return Err("This build has no app inside (it was built without MLP_PAYLOAD_DIR).".into());
    }
    let me = std::env::current_exe().map_err(|e| e.to_string())?;
    let root = root_dir()?;
    let dir = root.join(ID);
    if !is_complete(&dir) {
        unpack(&root, &dir)?;
    }
    #[cfg(windows)]
    {
        if !win::webview2_installed() && !win::continue_without_webview2() {
            return Ok(());
        }
        win::fix_autostart(&root, &me);
    }
    remove_old(&root);

    let exe = dir.join("mlp.exe");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(&exe, std::fs::Permissions::from_mode(0o755));
    }
    Command::new(&exe)
        .args(std::env::args_os().skip(1))
        .env("MLP_PORTABLE_EXE", &me)
        .spawn()
        .map_err(|e| format!("Couldn't run {}: {e}", exe.display()))?;
    Ok(())
}

/// `%LOCALAPPDATA%\MLP\portable` (`MLP_PORTABLE_ROOT` overrides it, for tests).
fn root_dir() -> Result<PathBuf, String> {
    if let Some(d) = std::env::var_os("MLP_PORTABLE_ROOT") {
        return Ok(PathBuf::from(d));
    }
    let base = std::env::var_os("LOCALAPPDATA")
        .map(PathBuf::from)
        .or_else(|| std::env::var_os("HOME").map(|h| PathBuf::from(h).join(".local/share")))
        .ok_or("LOCALAPPDATA isn't set")?;
    Ok(base.join("MLP").join("portable"))
}

fn is_complete(dir: &Path) -> bool {
    dir.join(MARKER).is_file() && dir.join("mlp.exe").is_file()
}

fn unpack(root: &Path, dir: &Path) -> Result<(), String> {
    std::fs::create_dir_all(root).map_err(|e| format!("Couldn't create {}: {e}", root.display()))?;
    let tmp = root.join(format!("{ID}.tmp-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&tmp);
    let result = extract_to(&tmp);
    if let Err(e) = result {
        let _ = std::fs::remove_dir_all(&tmp);
        return Err(e);
    }
    // A copy without its marker (deleted files, an antivirus) is replaced.
    if dir.exists() && !is_complete(dir) {
        let _ = std::fs::remove_dir_all(dir);
    }
    if std::fs::rename(&tmp, dir).is_err() {
        let _ = std::fs::remove_dir_all(&tmp);
        // Another launcher started at the same moment and won the race: use its copy.
        if !is_complete(dir) {
            return Err(format!("Couldn't unpack MLP into {}. Is a file there in use?", dir.display()));
        }
    }
    Ok(())
}

fn extract_to(tmp: &Path) -> Result<(), String> {
    let space = |e: std::io::Error| format!("Couldn't unpack MLP into {}: {e}\n(Is the disk full?)", tmp.display());
    std::fs::create_dir_all(tmp).map_err(space)?;
    let mut zip = zip::ZipArchive::new(std::io::Cursor::new(PAYLOAD)).map_err(|e| format!("The app inside is damaged: {e}"))?;
    for i in 0..zip.len() {
        let mut f = zip.by_index(i).map_err(|e| format!("The app inside is damaged: {e}"))?;
        // Flat file names only.
        let name = f.enclosed_name().filter(|p| p.components().count() == 1).ok_or("The app inside is damaged: bad file name")?;
        let mut out = std::fs::File::create(tmp.join(name)).map_err(space)?;
        // The zip reader checks each file's CRC at the end.
        std::io::copy(&mut f, &mut out).map_err(space)?;
    }
    std::fs::write(tmp.join(MARKER), ID).map_err(space)?;
    Ok(())
}

/// Removes copies of other builds and leftovers of interrupted unpacks. A folder whose mlp.exe still
/// runs can't be renamed on Windows, so it is skipped and goes on a later start.
fn remove_old(root: &Path) {
    let Ok(entries) = std::fs::read_dir(root) else { return };
    for e in entries.flatten() {
        let name = e.file_name().to_string_lossy().into_owned();
        if name == ID || !e.path().is_dir() {
            continue;
        }
        let partial = name.contains(".tmp-") || name.contains(".del-");
        if partial && !older_than(&e.path(), 3600) {
            continue; // maybe another launcher is unpacking right now
        }
        let doomed = if partial { e.path() } else { root.join(format!("{name}.del-{}", std::process::id())) };
        if partial || std::fs::rename(e.path(), &doomed).is_ok() {
            let _ = std::fs::remove_dir_all(&doomed);
        }
    }
}

fn older_than(p: &Path, secs: u64) -> bool {
    p.metadata().and_then(|m| m.modified()).ok().and_then(|t| t.elapsed().ok()).is_some_and(|d| d.as_secs() > secs)
}

fn message(text: &str, error: bool) {
    #[cfg(windows)]
    win::message_box(text, if error { win::ICON_ERROR } else { 0 });
    #[cfg(not(windows))]
    {
        let _ = error;
        eprintln!("{text}");
    }
}

#[cfg(windows)]
mod win {
    use std::path::Path;
    use windows_sys::Win32::UI::Shell::ShellExecuteW;
    use windows_sys::Win32::UI::WindowsAndMessaging::{IDNO, MB_ICONERROR, MB_ICONWARNING, MB_YESNOCANCEL, MessageBoxW, SW_SHOWNORMAL};
    use winreg::RegKey;
    use winreg::enums::{HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE, KEY_READ, KEY_WRITE};

    pub const ICON_ERROR: u32 = MB_ICONERROR;
    const WEBVIEW2_DOWNLOAD: &str = "https://developer.microsoft.com/microsoft-edge/webview2/#download";
    const WEBVIEW2_CLIENT: &str = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}";

    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    pub fn message_box(text: &str, flags: u32) -> i32 {
        let (t, c) = (wide(text), wide("MLP"));
        unsafe { MessageBoxW(std::ptr::null_mut(), t.as_ptr(), c.as_ptr(), flags) }
    }

    /// The same check as Tauri's installer: the Evergreen runtime registers its version ("pv") here.
    pub fn webview2_installed() -> bool {
        let places = [
            (HKEY_LOCAL_MACHINE, format!(r"SOFTWARE\WOW6432Node\{WEBVIEW2_CLIENT}")),
            (HKEY_LOCAL_MACHINE, format!(r"SOFTWARE\{WEBVIEW2_CLIENT}")),
            (HKEY_CURRENT_USER, format!(r"Software\{WEBVIEW2_CLIENT}")),
        ];
        places.iter().any(|(hive, path)| {
            RegKey::predef(*hive)
                .open_subkey_with_flags(path, KEY_READ)
                .and_then(|k| k.get_value::<String, _>("pv"))
                .is_ok_and(|v| !v.is_empty() && v != "0.0.0.0")
        })
    }

    /// Yes = open the download page and stop, No = start anyway, Cancel = stop.
    pub fn continue_without_webview2() -> bool {
        let answer = message_box(
            "MLP needs the Microsoft Edge WebView2 Runtime, which this PC doesn't seem to have \
             (Windows 11 and up-to-date Windows 10 include it).\n\n\
             Yes: open Microsoft's download page (get the \"Evergreen Bootstrapper\", run it, then start MLP again).\n\
             No: start MLP anyway.",
            MB_YESNOCANCEL | MB_ICONWARNING,
        );
        if answer == IDNO {
            return true;
        }
        if answer != windows_sys::Win32::UI::WindowsAndMessaging::IDCANCEL {
            let (op, url) = (wide("open"), wide(WEBVIEW2_DOWNLOAD));
            unsafe { ShellExecuteW(std::ptr::null_mut(), op.as_ptr(), url.as_ptr(), std::ptr::null(), std::ptr::null(), SW_SHOWNORMAL) };
        }
        false
    }

    /// "Start with Windows" (tauri-plugin-autostart) registers the running mlp.exe, which here is the
    /// unpacked copy that a newer build removes. Point such Run entries at this exe instead.
    pub fn fix_autostart(root: &Path, me: &Path) {
        let Ok(run) = RegKey::predef(HKEY_CURRENT_USER)
            .open_subkey_with_flags(r"Software\Microsoft\Windows\CurrentVersion\Run", KEY_READ | KEY_WRITE)
        else {
            return;
        };
        let root_l = root.to_string_lossy().to_ascii_lowercase();
        let values: Vec<(String, String)> = run
            .enum_values()
            .flatten()
            .filter_map(|(name, _)| run.get_value::<String, _>(&name).ok().map(|v| (name, v)))
            .collect();
        for (name, data) in values {
            let lower = data.to_ascii_lowercase();
            if !lower.contains(&root_l) {
                continue;
            }
            let Some(i) = lower.find("mlp.exe") else { continue };
            let rest = &data[i + "mlp.exe".len()..];
            let rest = rest.strip_prefix('"').unwrap_or(rest);
            let _ = run.set_value(&name, &format!("\"{}\"{rest}", me.display()));
        }
    }
}
