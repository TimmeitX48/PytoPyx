fn main() {
    println!("cargo:rerun-if-changed=assetsrv.def");
    if std::env::var("CARGO_FEATURE_HIDE_EXPORTS").is_ok() {
        let def = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("assetsrv.def");
        println!("cargo:rustc-cdylib-link-arg=/DEF:{}", def.display());
    }
}