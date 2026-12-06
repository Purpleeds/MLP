// Packs the files in MLP_PAYLOAD_DIR (mlp.exe + runtime DLLs) into an xz-compressed zip that main.rs
// embeds, and names the unpack folder after the version and the payload's hash, so a new build never
// reuses an old folder. Without MLP_PAYLOAD_DIR (plain `cargo check`) the payload is empty and the exe
// only says so.
use sha2::{Digest, Sha256};
use std::io::Write;
use std::path::{Path, PathBuf};
use zip::write::SimpleFileOptions;
use zip::{CompressionMethod, ZipWriter};

fn main() {
    println!("cargo:rerun-if-env-changed=MLP_PAYLOAD_DIR");
    println!("cargo:rerun-if-env-changed=MLP_VERSION");
    let out = PathBuf::from(std::env::var("OUT_DIR").unwrap());
    let zip_path = out.join("payload.zip");

    let mut files: Vec<PathBuf> = Vec::new();
    if let Some(dir) = std::env::var_os("MLP_PAYLOAD_DIR") {
        let dir = PathBuf::from(dir);
        println!("cargo:rerun-if-changed={}", dir.display());
        for e in std::fs::read_dir(&dir).unwrap_or_else(|e| panic!("MLP_PAYLOAD_DIR {}: {e}", dir.display())) {
            let p = e.unwrap().path();
            if p.is_file() {
                println!("cargo:rerun-if-changed={}", p.display());
                files.push(p);
            }
        }
        files.sort();
        assert!(files.iter().any(|p| name(p).eq_ignore_ascii_case("mlp.exe")), "MLP_PAYLOAD_DIR has no mlp.exe");
    }

    let mut zip = ZipWriter::new(std::fs::File::create(&zip_path).unwrap());
    // Fixed timestamps: the same files give the same bytes, hence the same folder name.
    let opts = SimpleFileOptions::default()
        .compression_method(CompressionMethod::Xz)
        .compression_level(Some(9))
        .last_modified_time(zip::DateTime::default())
        .large_file(true);
    for p in &files {
        zip.start_file(name(p), opts).unwrap();
        zip.write_all(&std::fs::read(p).unwrap()).unwrap();
    }
    zip.finish().unwrap();

    let bytes = std::fs::read(&zip_path).unwrap();
    let hash = Sha256::digest(&bytes);
    let id: String = hash.iter().take(6).map(|b| format!("{b:02x}")).collect();
    let version = std::env::var("MLP_VERSION").unwrap_or_else(|_| std::env::var("CARGO_PKG_VERSION").unwrap());
    println!("cargo:rustc-env=MLP_PAYLOAD_ID={version}-{id}");
    println!("cargo:rustc-env=MLP_PAYLOAD_FILES={}", files.len());
    println!("cargo:warning=portable payload: {} files, {:.1} MB packed, id {version}-{id}", files.len(), bytes.len() as f64 / 1e6);

    #[cfg(windows)]
    windows_resources(&version);
}

fn name(p: &Path) -> String {
    p.file_name().unwrap().to_string_lossy().into_owned()
}

/// Icon, version info and an asInvoker manifest (no UAC prompt).
#[cfg(windows)]
fn windows_resources(version: &str) {
    let icon = Path::new(env!("CARGO_MANIFEST_DIR")).join("../src-tauri/icons/icon.ico");
    println!("cargo:rerun-if-changed={}", icon.display());
    let mut res = winresource::WindowsResource::new();
    res.set_icon(&icon.to_string_lossy())
        .set("ProductName", "MLP")
        .set("FileDescription", "MLP floating lyrics (portable)")
        .set("ProductVersion", version)
        .set("OriginalFilename", "MLP-portable.exe")
        .set_manifest(
            r#"<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v3">
    <security><requestedPrivileges><requestedExecutionLevel level="asInvoker" uiAccess="false"/></requestedPrivileges></security>
  </trustInfo>
  <application xmlns="urn:schemas-microsoft-com:asm.v3">
    <windowsSettings>
      <dpiAware xmlns="http://schemas.microsoft.com/SMI/2005/WindowsSettings">true/pm</dpiAware>
      <dpiAwareness xmlns="http://schemas.microsoft.com/SMI/2016/WindowsSettings">PerMonitorV2</dpiAwareness>
    </windowsSettings>
  </application>
</assembly>"#,
        );
    // Version numbers must be numeric (0.2.0-nightly → 0.2.0).
    let num: Vec<u64> = version.split(['.', '-', '+']).take(3).map(|s| s.parse().unwrap_or(0)).collect();
    let packed = num.iter().chain(std::iter::repeat(&0)).take(4).fold(0u64, |acc, n| (acc << 16) | (n & 0xffff));
    res.set_version_info(winresource::VersionInfo::FILEVERSION, packed);
    res.set_version_info(winresource::VersionInfo::PRODUCTVERSION, packed);
    res.compile().expect("couldn't compile the Windows resources (rc.exe)");
}
