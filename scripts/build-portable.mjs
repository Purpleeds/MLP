// Builds the portable MLP (one exe, no installer) after `tauri build`:
//   node scripts/build-portable.mjs           build it
//   node scripts/build-portable.mjs --smoke   start the built exe (temp unpack folder), check mlp.exe runs
// Packs target/release/mlp.exe + the runtime DLLs the installer would add (src-tauri/redist, made by
// prepare-redist.mjs) into portable/ (a small launcher with a static C runtime) and writes
//   <target>/release/bundle/portable/MLP_<version>_x64-portable.exe
// Then checks that the launcher imports no DLL a clean PC may lack.
import { copyFileSync, existsSync, mkdirSync, readFileSync, readdirSync, rmSync, statSync } from "node:fs";
import { execFileSync, spawn } from "node:child_process";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { tmpdir } from "node:os";

if (process.platform !== "win32") {
  console.log("[portable] Windows only — skipped");
  process.exit(0);
}
const repo = join(dirname(fileURLToPath(import.meta.url)), "..");
const tauriDir = join(repo, "src-tauri");
const target = process.env.CARGO_TARGET_DIR || join(tauriDir, "target");
const version = JSON.parse(readFileSync(join(tauriDir, "tauri.conf.json"), "utf8")).version;

const outDir = join(target, "release", "bundle", "portable");
const out = join(outDir, `MLP_${version}_x64-portable.exe`);
if (process.argv.includes("--smoke")) {
  await smoke(out);
  process.exit(0);
}

const exe = join(target, "release", "mlp.exe");
if (!existsSync(exe)) throw new Error(`${exe} not found: run \`npx tauri build\` first`);
const redist = join(tauriDir, "redist");
const dlls = ["DirectML.dll", "msvcp140.dll", "msvcp140_1.dll", "vcruntime140.dll", "vcruntime140_1.dll", "vcomp140.dll"];
if (!dlls.every((d) => existsSync(join(redist, d)))) {
  execFileSync(process.execPath, [join(repo, "scripts", "prepare-redist.mjs")], { stdio: "inherit" });
}

const payload = join(target, "portable-payload");
rmSync(payload, { recursive: true, force: true });
mkdirSync(payload, { recursive: true });
copyFileSync(exe, join(payload, "mlp.exe"));
for (const d of dlls) copyFileSync(join(redist, d), join(payload, d));

const buildTarget = join(target, "portable");
// cwd = portable/ so its .cargo/config.toml (static CRT) applies.
execFileSync("cargo", ["build", "--release", "--locked"], {
  cwd: join(repo, "portable"),
  stdio: "inherit",
  env: { ...process.env, MLP_PAYLOAD_DIR: payload, MLP_VERSION: version, CARGO_TARGET_DIR: buildTarget },
});
mkdirSync(outDir, { recursive: true });
copyFileSync(join(buildTarget, "release", "mlp-portable.exe"), out);
console.log(`[portable] ${out} (${(statSync(out).size / 1e6).toFixed(1)} MB)`);

// --- imports: the launcher must start without the VC++ runtime ---------------------------------
const imports = peImports(readFileSync(out));
console.log(`[portable] launcher imports: ${imports.join(", ")}`);
const bad = imports.filter((d) => /^(vcruntime|msvcp|ucrtbase|api-ms-win-crt-|directml|onnxruntime|vcomp)/i.test(d));
if (bad.length) throw new Error(`the launcher needs DLLs a clean PC may lack: ${bad.join(", ")}`);

/** DLL names from a PE32+ file's import and delay-import tables. */
function peImports(buf) {
  const pe = buf.readUInt32LE(0x3c);
  if (buf.toString("latin1", pe, pe + 4) !== "PE\0\0") throw new Error("not a PE file");
  const sections = buf.readUInt16LE(pe + 6);
  const optSize = buf.readUInt16LE(pe + 20);
  const opt = pe + 24;
  if (buf.readUInt16LE(opt) !== 0x20b) throw new Error("not a 64-bit PE file");
  const secs = [];
  for (let i = 0, s = opt + optSize; i < sections; i++, s += 40) {
    secs.push({ va: buf.readUInt32LE(s + 12), size: Math.max(buf.readUInt32LE(s + 8), buf.readUInt32LE(s + 16)), raw: buf.readUInt32LE(s + 20) });
  }
  const off = (rva) => {
    const s = secs.find((x) => rva >= x.va && rva < x.va + x.size);
    if (!s) throw new Error(`RVA ${rva.toString(16)} outside the sections`);
    return rva - s.va + s.raw;
  };
  const cstr = (o) => buf.toString("latin1", o, buf.indexOf(0, o));
  const names = [];
  // Data directories 1 (imports, 20-byte entries, name at +12) and 13 (delay imports, 32-byte, name at +4).
  for (const [dir, size, at] of [[1, 20, 12], [13, 32, 4]]) {
    const rva = buf.readUInt32LE(opt + 112 + dir * 8);
    if (!rva) continue;
    for (let d = off(rva); ; d += size) {
      const name = buf.readUInt32LE(d + at);
      if (!name) break;
      names.push(cstr(off(name)));
    }
  }
  return names;
}

/** Starts the portable exe with a temp unpack folder and checks that mlp.exe runs from it. */
async function smoke(exePath) {
  if (!existsSync(exePath)) throw new Error(`${exePath} not found: build it first`);
  const root = join(tmpdir(), `mlp-portable-smoke-${process.pid}`);
  rmSync(root, { recursive: true, force: true });
  const child = spawn(exePath, ["--hidden"], { env: { ...process.env, MLP_PORTABLE_ROOT: root }, stdio: "ignore" });
  const code = await new Promise((res) => child.on("exit", res));
  if (code !== 0) throw new Error(`the launcher exited with ${code}`);
  const dirs = existsSync(root) ? readdirSync(root) : [];
  console.log(`[portable] unpacked: ${dirs.join(", ")} → ${dirs.length ? readdirSync(join(root, dirs[0])).join(", ") : "nothing"}`);
  if (dirs.length !== 1 || !existsSync(join(root, dirs[0], ".complete"))) throw new Error("the launcher didn't unpack the app");
  const ps = (cmd) => execFileSync("powershell", ["-NoProfile", "-Command", cmd], { encoding: "utf8" }).trim();
  const running = () => ps(`(Get-Process mlp -ErrorAction SilentlyContinue | Where-Object { $_.Path -like '${root}*' } | Measure-Object).Count`);
  await new Promise((r) => setTimeout(r, 10000));
  const n = Number(running());
  ps(`Get-Process mlp -ErrorAction SilentlyContinue | Where-Object { $_.Path -like '${root}*' } | Stop-Process -Force`);
  await new Promise((r) => setTimeout(r, 1000));
  rmSync(root, { recursive: true, force: true });
  if (n < 1) throw new Error("mlp.exe from the portable copy isn't running 10 s after the start");
  console.log("[portable] smoke test: mlp.exe started from the unpacked copy and kept running for 10 s");
}
