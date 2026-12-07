fn main() {
    // macOS: ONNX Runtime's CoreML code calls `__isPlatformVersionAtLeast` (behind `@available`), which
    // lives in clang's runtime library; Rust links with -nodefaultlibs, so add libclang_rt.osx.a.
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("macos") {
        let dir = std::process::Command::new("clang")
            .arg("--print-runtime-dir")
            .output()
            .ok()
            .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string())
            .filter(|d| std::path::Path::new(d).join("libclang_rt.osx.a").exists());
        if let Some(dir) = dir {
            println!("cargo:rustc-link-search=native={dir}");
            println!("cargo:rustc-link-lib=static=clang_rt.osx");
        } else {
            println!("cargo:warning=libclang_rt.osx.a not found (clang --print-runtime-dir); linking ONNX Runtime may fail");
        }
        // Must exist before tauri_build copies the frameworks listed in tauri.macos.conf.json.
        mac_adapter::build();
    }
    tauri_build::build()
}

/// Builds the vendored mediaremote-adapter (macos/mediaremote-adapter, see VENDORED.md) into
/// macos/build/MediaRemoteAdapter.framework with clang, so no CMake is needed. The perl script goes into
/// the framework's Resources, so the one bundled framework holds everything media_unix.rs runs.
mod mac_adapter {
    use std::fs;
    use std::path::{Path, PathBuf};
    use std::process::Command;

    const NAME: &str = "MediaRemoteAdapter";

    fn sources(dir: &Path, out: &mut Vec<PathBuf>) {
        let Ok(rd) = fs::read_dir(dir) else { return };
        let mut entries: Vec<_> = rd.flatten().map(|e| e.path()).collect();
        entries.sort();
        for p in entries {
            if p.is_dir() {
                sources(&p, out);
            } else if p.extension().is_some_and(|e| e == "m") {
                out.push(p);
            }
        }
    }

    fn run(cmd: &mut Command) {
        let st = cmd.status().unwrap_or_else(|e| panic!("mediaremote-adapter: can't run {cmd:?}: {e}"));
        assert!(st.success(), "mediaremote-adapter: {cmd:?} failed ({st})");
    }

    pub fn build() {
        let src = PathBuf::from("macos/mediaremote-adapter");
        println!("cargo:rerun-if-changed={}", src.display());
        let fw = PathBuf::from("macos/build").join(format!("{NAME}.framework"));
        let _ = fs::remove_dir_all(&fw);
        let ver = fw.join("Versions/A");
        fs::create_dir_all(ver.join("Resources")).expect("create framework folders");

        let mut files = Vec::new();
        sources(&src.join("src"), &mut files);
        let arch = match std::env::var("CARGO_CFG_TARGET_ARCH").as_deref() {
            Ok("aarch64") => "arm64",
            _ => "x86_64",
        };
        let min = std::env::var("MACOSX_DEPLOYMENT_TARGET").unwrap_or_else(|_| "13.4".into());
        let mut cc = Command::new("clang");
        cc.args(["-dynamiclib", "-arch", arch, &format!("-mmacosx-version-min={min}"), "-O2"])
            .args(["-fobjc-arc", "-fvisibility=default"])
            .arg("-I").arg(src.join("include"))
            .arg("-I").arg(src.join("src"))
            .args(["-install_name", &format!("@rpath/{NAME}.framework/Versions/A/{NAME}")])
            .args(["-framework", "Foundation", "-framework", "AppKit", "-framework", "CoreServices"])
            .args(["-framework", "ImageIO", "-framework", "UniformTypeIdentifiers"])
            .arg("-o").arg(ver.join(NAME))
            .args(&files);
        run(&mut cc);

        fs::copy(src.join("bin/mediaremote-adapter.pl"), ver.join("Resources/mediaremote-adapter.pl")).expect("copy adapter script");
        fs::write(
            ver.join("Resources/Info.plist"),
            format!(
                r#"<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>{NAME}</string>
  <key>CFBundleIdentifier</key><string>com.mlp.lyrics.{NAME}</string>
  <key>CFBundleName</key><string>{NAME}</string>
  <key>CFBundlePackageType</key><string>FMWK</string>
  <key>CFBundleShortVersionString</key><string>0.9.1</string>
  <key>CFBundleVersion</key><string>0.9.1</string>
  <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
</dict>
</plist>
"#
            ),
        )
        .expect("write framework Info.plist");
        #[cfg(unix)]
        {
            use std::os::unix::fs::symlink;
            symlink("A", fw.join("Versions/Current")).expect("symlink Versions/Current");
            symlink(format!("Versions/Current/{NAME}"), fw.join(NAME)).expect("symlink binary");
            symlink("Versions/Current/Resources", fw.join("Resources")).expect("symlink Resources");
        }
        // Ad-hoc signature (tauri re-signs it inside the app bundle; this one covers `tauri dev`).
        run(Command::new("codesign").args(["--force", "--sign", "-"]).arg(&fw));
    }
}
