//! Builds the SPARK core (kernel/spark/spark_core_lib.gpr) with gprbuild and links it, only when
//! the `ada` feature is on. Without the feature this script does nothing and no Ada tool is
//! looked for.
//!
//! Linux and macOS: the link is the static library, the static Ada runtime (`libgnat.a`) and
//! nothing else; no patching. Windows with the MSVC linker needs a set of repairs (the GNAT
//! runtime is MinGW code); they are marked below and are not exercised by CI.
//!
//! Environment (feature `ada` only):
//!   DS_SPARK_TOOLCHAIN  a directory whose sub-directories each contain a `bin/` or `*/bin/`
//!                       (the layout kernel/spark/fetch_toolchain.sh creates: install/{gnat,
//!                       gprbuild,gnatprove}/<release>/bin). It must provide gprbuild and gcc.
//!   DS_GPRBUILD         optional: explicit path to gprbuild; overrides the search.
use std::env;
use std::path::{Path, PathBuf};
use std::process::Command;

fn main() {
    println!("cargo:rerun-if-env-changed=DS_SPARK_TOOLCHAIN");
    println!("cargo:rerun-if-env-changed=DS_GPRBUILD");
    println!("cargo:rerun-if-changed=build.rs");
    if env::var_os("CARGO_FEATURE_ADA").is_none() {
        return;
    }
    let manifest = PathBuf::from(env::var("CARGO_MANIFEST_DIR").unwrap());
    let spark = strip_verbatim(
        manifest
            .join("../../kernel/spark")
            .canonicalize()
            .unwrap_or_else(|e| fail(&format!("cannot find kernel/spark next to rust/: {e}"))),
    );
    for d in ["src", "capi"] {
        println!("cargo:rerun-if-changed={}", spark.join(d).display());
    }
    println!(
        "cargo:rerun-if-changed={}",
        spark.join("spark_core_lib.gpr").display()
    );

    let bins = toolchain_bins();
    let exe = if cfg!(windows) { ".exe" } else { "" };
    let gprbuild = match env::var_os("DS_GPRBUILD") {
        Some(p) => PathBuf::from(p),
        None => bins
            .iter()
            .map(|b| b.join(format!("gprbuild{exe}")))
            .find(|p| p.is_file())
            .unwrap_or_else(|| fail("gprbuild not found under DS_SPARK_TOOLCHAIN")),
    };
    let gcc = bins
        .iter()
        .map(|b| b.join(format!("gcc{exe}")))
        .find(|p| p.is_file())
        .unwrap_or_else(|| fail("gcc (GNAT) not found under DS_SPARK_TOOLCHAIN"));

    // PATH for the child only: gprbuild finds gcc, gnatbind, ar next to itself or via PATH.
    let mut path = env::split_paths(&env::var_os("PATH").unwrap_or_default()).collect::<Vec<_>>();
    for b in bins.iter().rev() {
        path.insert(0, b.clone());
    }
    let path = env::join_paths(path).unwrap();

    let out = PathBuf::from(env::var("OUT_DIR").unwrap());
    // gprlib writes a temporary linker script and names it relative to its own directory; with a
    // deep build tree and a temp directory elsewhere that relative name does not resolve (seen on
    // Windows: "cannot open linker script file ..\..\..\AppData\Local\Temp\.partial_link_..").
    // A temp directory inside OUT_DIR keeps it short and valid everywhere.
    let tmp = out.join("tmp");
    std::fs::create_dir_all(&tmp).unwrap();
    let status = Command::new(&gprbuild)
        .env("PATH", &path)
        .env("TMPDIR", &tmp)
        .env("TMP", &tmp)
        .env("TEMP", &tmp)
        .arg("-P")
        .arg(spark.join("spark_core_lib.gpr"))
        .arg("-p")
        .arg("-j0")
        .arg("-q")
        // Position-independent objects for the PIE executables rustc makes (not needed on Windows).
        .env("DS_PIC", if cfg!(windows) { "no" } else { "yes" })
        .arg(format!("--relocate-build-tree={}", out.display()))
        .status()
        .unwrap_or_else(|e| fail(&format!("could not run {}: {e}", gprbuild.display())));
    if !status.success() {
        fail("gprbuild failed (see its output above)");
    }
    // --relocate-build-tree puts lib/ under <out>/<path of the project dir relative to cwd>.
    let lib = find_file(&out, "libdsspark.a")
        .unwrap_or_else(|| fail("gprbuild succeeded but libdsspark.a was not found"));
    // MSVC's linker rejects the partially-linked object gprbuild makes for a standalone library
    // (LNK1223 "invalid .pdata contributions": GNAT/ld merge .pdata/.xdata into odd sections such
    // as .pdata.startup and .pdata.unlikely). The Windows x64 unwind records of that one object
    // (the bound core, about 60 KB of code) are therefore removed. Nothing is lost at run time,
    // because the core is proved free of run-time errors and never raises; what is lost is the
    // ability of a debugger or crash reporter to walk the stack through those frames.
    if cfg!(all(windows, target_env = "msvc")) {
        strip_unwind_chunks(&bins, &path, &lib);
    }
    println!(
        "cargo:rustc-link-search=native={}",
        lib.parent().unwrap().display()
    );
    println!("cargo:rustc-link-lib=static=dsspark");

    // The Ada runtime (static) and libgcc come from the same GNAT as gcc. The runtime archives
    // are copied into OUT_DIR with their DWARF removed: libgnat.a is built with -g, and without
    // this the final executable carries about 700 KB of debug sections (strip = true in the
    // Rust profile does not touch DWARF that comes from MinGW objects).
    let libgcc = capture(&gcc, &path, &["-print-libgcc-file-name"]);
    let libgcc = PathBuf::from(libgcc.trim());
    let gccdir = libgcc.parent().unwrap().to_path_buf();
    let adalib = gccdir.join("adalib");
    let mut search = vec![adalib.clone(), gccdir.clone()];
    if cfg!(windows) {
        search.extend(
            gccdir
                .ancestors()
                .nth(4)
                .map(|r| r.join("x86_64-w64-mingw32/lib")),
        );
    }
    let rt = out.join("rt");
    std::fs::create_dir_all(&rt).unwrap();
    // The GNAT binutils when the toolchain has them, else the system's: stripping only saves
    // size, so on Linux and macOS a missing or failing strip is a warning, not an error.
    let strip = bins
        .iter()
        .map(|b| b.join(format!("strip{exe}")))
        .find(|p| p.is_file());
    let mut libs = vec!["gnat"];
    if cfg!(windows) {
        // MinGW objects inside libgnat need libgcc, the unwinder, the MinGW C shims and advapi32.
        libs.extend(["gcc", "gcc_eh", "mingwex", "mingw32", "moldname"]);
    }
    for l in &libs {
        let name = format!("lib{l}.a");
        let src = search
            .iter()
            .map(|d| d.join(&name))
            .find(|p| p.is_file())
            .unwrap_or_else(|| fail(&format!("{name} not found in the GNAT installation")));
        let dst = rt.join(&name);
        std::fs::copy(&src, &dst).unwrap();
        let (tool, flag) = match &strip {
            Some(s) => (s.clone(), "--strip-debug"),
            None if cfg!(target_os = "macos") => (PathBuf::from("strip"), "-S"),
            None => (PathBuf::from("strip"), "--strip-debug"),
        };
        let ok = Command::new(&tool)
            .arg(flag)
            .arg(&dst)
            .status()
            .map(|s| s.success())
            .unwrap_or(false);
        if !ok {
            if cfg!(windows) {
                fail(&format!("strip --strip-debug failed on {}", dst.display()));
            }
            println!(
                "cargo:warning=could not strip debug sections from {}; the binary is larger",
                dst.display()
            );
        }
    }
    println!("cargo:rustc-link-search=native={}", rt.display());
    for l in &libs {
        println!("cargo:rustc-link-lib=static={l}");
    }
    if cfg!(windows) {
        println!("cargo:rustc-link-lib=dylib=advapi32");
        println!("cargo:rustc-link-lib=dylib=oldnames");
        println!("cargo:rustc-link-lib=dylib=legacy_stdio_definitions");
    }
}

fn toolchain_bins() -> Vec<PathBuf> {
    let root = env::var_os("DS_SPARK_TOOLCHAIN").unwrap_or_else(|| {
        fail("feature `ada` needs DS_SPARK_TOOLCHAIN (directory holding gnat/gprbuild, see kernel/spark/fetch_toolchain.sh); build without --features ada to skip the SPARK core")
    });
    let root = PathBuf::from(root);
    let mut bins = Vec::new();
    for entry in read_dirs(&root) {
        for cand in [entry.join("bin")]
            .into_iter()
            .chain(read_dirs(&entry).into_iter().map(|d| d.join("bin")))
        {
            if cand.is_dir() {
                bins.push(cand);
            }
        }
    }
    if bins.is_empty() {
        fail(&format!(
            "no bin/ directories under DS_SPARK_TOOLCHAIN={}",
            root.display()
        ));
    }
    bins
}

fn read_dirs(p: &Path) -> Vec<PathBuf> {
    match std::fs::read_dir(p) {
        Ok(rd) => rd
            .filter_map(|e| e.ok())
            .map(|e| e.path())
            .filter(|p| p.is_dir())
            .collect(),
        Err(_) => Vec::new(),
    }
}

fn find_file(dir: &Path, name: &str) -> Option<PathBuf> {
    for e in std::fs::read_dir(dir).ok()?.filter_map(|e| e.ok()) {
        let p = e.path();
        if p.is_dir() {
            if let Some(f) = find_file(&p, name) {
                return Some(f);
            }
        } else if p.file_name().map(|n| n == name).unwrap_or(false) {
            return Some(p);
        }
    }
    None
}

fn capture(exe: &Path, path: &std::ffi::OsStr, args: &[&str]) -> String {
    let o = Command::new(exe)
        .env("PATH", path)
        .args(args)
        .output()
        .unwrap_or_else(|e| fail(&format!("could not run {}: {e}", exe.display())));
    String::from_utf8_lossy(&o.stdout).into_owned()
}

fn fail(msg: &str) -> ! {
    eprintln!("\nerror: ds-kernel-spark: {msg}\n");
    std::process::exit(1)
}

/// `canonicalize` on Windows returns `\\?\C:\...`, which gprbuild mis-parses.
fn strip_verbatim(p: PathBuf) -> PathBuf {
    match p.to_str().and_then(|s| s.strip_prefix(r"\\?\")) {
        Some(s) => PathBuf::from(s),
        None => p,
    }
}

fn strip_unwind_chunks(bins: &[PathBuf], path: &std::ffi::OsStr, lib: &Path) {
    let tool = |name: &str| {
        bins.iter()
            .map(|b| b.join(format!("{name}.exe")))
            .find(|p| p.is_file())
            .unwrap_or_else(|| {
                fail(&format!(
                    "{name} (GNAT binutils) not found under DS_SPARK_TOOLCHAIN"
                ))
            })
    };
    let (ar, objcopy) = (tool("ar"), tool("objcopy"));
    let work = lib.parent().unwrap().join("fix");
    let _ = std::fs::remove_dir_all(&work);
    std::fs::create_dir_all(&work).unwrap();
    let run = |exe: &Path, args: &[&std::ffi::OsStr]| {
        let s = Command::new(exe)
            .env("PATH", path)
            .current_dir(&work)
            .args(args)
            .status();
        if !s.map(|s| s.success()).unwrap_or(false) {
            fail(&format!("{} failed", exe.display()));
        }
    };
    let o = std::ffi::OsStr::new;
    run(&ar, &[o("x"), lib.as_os_str(), o("p__dsspark.o")]);
    let mut args = vec![o("p__dsspark.o"), o("q__dsspark.o")];
    for s in [
        ".pdata",
        ".xdata",
        ".pdata.exit",
        ".pdata.startup",
        ".pdata.unlikely",
        ".xdata.exit",
        ".xdata.startup",
        ".xdata.unlikely",
    ] {
        args.push(o("-R"));
        args.push(o(s));
    }
    run(&objcopy, &args);
    std::fs::rename(work.join("q__dsspark.o"), work.join("p__dsspark.o")).unwrap();
    run(&ar, &[o("r"), lib.as_os_str(), o("p__dsspark.o")]);
}
