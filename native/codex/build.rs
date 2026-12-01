fn main() {
    println!("cargo:rerun-if-changed=Cargo.lock");
    let lock = toml_edit::Document::parse(include_str!("Cargo.lock")).expect("parse Cargo.lock");
    let core = lock["package"]
        .as_array_of_tables()
        .expect("missing packages in Cargo.lock")
        .iter()
        .find(|package| package["name"].as_str() == Some("codex-core"))
        .expect("missing codex-core in Cargo.lock");
    let (_, revision) = core["source"]
        .as_str()
        .and_then(|source| source.rsplit_once('#'))
        .expect("missing codex-core Git revision in Cargo.lock");
    println!("cargo:rustc-env=CODEX_REVISION={revision}");
}
