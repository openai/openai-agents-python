fn main() {
    println!("cargo:rerun-if-changed=Cargo.lock");
    let lock = toml_edit::Document::parse(include_str!("Cargo.lock")).expect("parse Cargo.lock");
    let core = lock["package"]
        .as_array_of_tables()
        .expect("missing packages in Cargo.lock")
        .iter()
        .find(|package| package["name"].as_str() == Some("codex-core"))
        .expect("missing codex-core in Cargo.lock");
    // The wheel builder redirects Core to a patched local path in a temporary lockfile.
    println!("cargo:rerun-if-env-changed=AGENTS_CODEX_BUILD_REVISION");
    let revision = core
        .get("source")
        .and_then(|source| source.as_str())
        .and_then(|source| source.rsplit_once('#'))
        .map(|(_, revision)| revision.to_owned())
        .or_else(|| std::env::var("AGENTS_CODEX_BUILD_REVISION").ok())
        .expect("missing codex-core Git revision in Cargo.lock");
    println!("cargo:rustc-env=CODEX_REVISION={revision}");
}
