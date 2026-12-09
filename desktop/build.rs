//! Embeds the Windows icon and version info into the exe.
//!
//! gpui loads the window/taskbar icon from resource id 1 of the running module, and Explorer
//! reads the same resource, so a single `1 ICON` entry covers both. Without it Windows shows
//! the generic application icon.

fn main() {
    println!("cargo:rerun-if-changed=assets/icon.ico");
    println!("cargo:rerun-if-changed=build.rs");
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows") {
        return;
    }

    let manifest_dir = std::env::var("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR");
    let out_dir = std::env::var("OUT_DIR").expect("OUT_DIR");
    let icon = std::path::Path::new(&manifest_dir)
        .join("assets")
        .join("icon.ico")
        .to_string_lossy()
        .replace('\\', "/");

    let version = std::env::var("CARGO_PKG_VERSION").unwrap_or_else(|_| "0.0.0".to_string());
    let mut nums = version
        .split(|c: char| !c.is_ascii_digit())
        .filter(|part| !part.is_empty())
        .map(|part| part.parse::<u16>().unwrap_or(0));
    let (major, minor, patch) = (
        nums.next().unwrap_or(0),
        nums.next().unwrap_or(0),
        nums.next().unwrap_or(0),
    );

    let rc = format!(
        r#"1 ICON "{icon}"

1 VERSIONINFO
FILEVERSION {major},{minor},{patch},0
PRODUCTVERSION {major},{minor},{patch},0
{{
  BLOCK "StringFileInfo"
  {{
    BLOCK "040904B0"
    {{
      VALUE "ProductName", "Agent Hub"
      VALUE "FileDescription", "Agent Hub"
      VALUE "InternalName", "agent-hub-desktop"
      VALUE "OriginalFilename", "agent-hub-desktop.exe"
      VALUE "FileVersion", "{version}"
      VALUE "ProductVersion", "{version}"
    }}
  }}
  BLOCK "VarFileInfo"
  {{
    VALUE "Translation", 0x0409, 0x04B0
  }}
}}
"#
    );
    let rc_path = std::path::Path::new(&out_dir).join("app.rc");
    std::fs::write(&rc_path, rc).expect("write app.rc");

    embed_resource::compile(&rc_path, embed_resource::NONE)
        .manifest_required()
        .expect("failed to embed Windows resources (is llvm-rc on PATH?)");
}
