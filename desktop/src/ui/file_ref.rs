//! File references in chat text (`src/main.rs:42`, `file:///x/y.py#L10-L20`, `./notes.md`),
//! shared by the markdown view and the file sidebar. Mirrors `parseFileRef` and
//! `splitFileLineSuffix` in `app.js` so both clients agree on what counts as a file.

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FileRef {
    pub path: String,
    /// 1-based inclusive line range.
    pub line_start: Option<u32>,
    pub line_end: Option<u32>,
}

#[derive(Debug, Clone, Copy, Default)]
pub struct ParseOpts {
    /// The text came from a markdown link target, where `./x`, `../x`, `/x` and `~/x` are paths.
    pub allow_markdown_path: bool,
}

const EXTENSIONS: &[&str] = &[
    "py", "pyi", "js", "mjs", "cjs", "ts", "mts", "cts", "jsx", "tsx", "go", "mod", "sum", "rs",
    "toml", "rb", "php", "java", "kt", "kts", "swift", "c", "cc", "cpp", "cxx", "h", "hpp", "cs",
    "css", "scss", "sass", "less", "html", "htm", "vue", "svelte", "astro", "json", "jsonc",
    "jsonl", "yaml", "yml", "ini", "conf", "cfg", "env", "xml", "svg", "md", "mdx", "txt", "log",
    "sql", "sh", "bash", "zsh", "fish", "ps1", "bat", "cmd", "graphql", "gql", "proto", "prisma",
    "tf", "tfvars", "csv", "tsv", "output", "lock", "diff", "patch", "plist", "desktop", "service",
    "timer", "socket", "target", "rules", "mk", "cmake", "gradle", "properties",
];

const FILENAMES: &[&str] = &[
    "Makefile", "Dockerfile", "Containerfile", "Procfile", "Jenkinsfile", "Vagrantfile", "Gemfile",
    "Rakefile", "Brewfile", "Justfile", "README", "LICENSE", "CHANGELOG", ".gitignore",
    ".gitattributes", ".gitmodules", ".dockerignore", ".eslintignore", ".prettierignore", ".env",
    ".env.local", ".env.example", ".env.production", ".env.development", ".editorconfig", ".nvmrc",
    ".python-version", ".node-version", ".tool-versions",
];

/// Things that look like `file.ext` but are code or product names.
const DENYLIST: &[&str] = &[
    "console.log", "console.error", "console.warn", "console.info", "console.debug", "math.log",
    "window.location", "document.cookie", "document.title", "process.env", "module.exports",
    "object.keys", "array.from", "json.parse", "json.stringify", "node.js", "next.js", "vue.js",
    "nuxt.js", "react.js", "three.js", "express.js", "chart.js", "d3.js", "alpine.js", "solid.js",
    "svelte.js", "example.com", "example.org",
];

const COMMON_TLDS: &[&str] = &["com", "org", "net", "io", "dev", "ai", "nl", "de", "uk", "edu", "gov"];

/// Prefix of the synthetic link target used for linkified inline code. It rides on the `file://`
/// scheme because the markdown renderer is known to hand those links to `on_link_click`.
const LINK_PREFIX: &str = "file://hubref/";

fn parse_u32(digits: &str) -> Option<u32> {
    if digits.is_empty() || digits.len() > 9 || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    digits.parse().ok()
}

/// Reads leading ASCII digits, returning them and the rest.
fn take_digits(s: &str) -> (&str, &str) {
    let end = s.bytes().position(|b| !b.is_ascii_digit()).unwrap_or(s.len());
    s.split_at(end)
}

/// `L12`, `L12C3`, `L12-L20`, `L12-20`, `L12C1-L20C4` (the part after `#`).
fn parse_hash_range(rest: &str) -> Option<(u32, Option<u32>)> {
    let rest = rest.strip_prefix(['L', 'l'])?;
    let (start, rest) = take_digits(rest);
    let start = parse_u32(start)?;
    let rest = match rest.strip_prefix(['C', 'c']) {
        Some(after) => take_digits(after).1,
        None => rest,
    };
    if rest.is_empty() {
        return Some((start, None));
    }
    let rest = rest.strip_prefix('-')?;
    let rest = rest.strip_prefix(['L', 'l']).unwrap_or(rest);
    let (end, rest) = take_digits(rest);
    let end = parse_u32(end)?;
    let rest = match rest.strip_prefix(['C', 'c']) {
        Some(after) => take_digits(after).1,
        None => rest,
    };
    rest.is_empty().then_some((start, Some(end)))
}

/// `12`, `12:5`, `12-20`, `12:5-20:8` (the part after a `:`).
fn parse_colon_range(rest: &str) -> Option<(u32, Option<u32>)> {
    let (start, rest) = take_digits(rest);
    let start = parse_u32(start)?;
    let rest = match rest.strip_prefix(':') {
        Some(after) => {
            let (col, tail) = take_digits(after);
            parse_u32(col)?;
            tail
        }
        None => rest,
    };
    if rest.is_empty() {
        return Some((start, None));
    }
    let rest = rest.strip_prefix('-')?;
    let (end, rest) = take_digits(rest);
    let end = parse_u32(end)?;
    let rest = match rest.strip_prefix(':') {
        Some(after) => {
            let (col, tail) = take_digits(after);
            parse_u32(col)?;
            tail
        }
        None => rest,
    };
    rest.is_empty().then_some((start, Some(end)))
}

fn ordered(start: u32, end: Option<u32>) -> (u32, u32) {
    let end = end.unwrap_or(start);
    if end < start { (end, start) } else { (start, end) }
}

/// Splits `path#L10-L20` / `path:10-20` into the path and its line range.
pub fn split_line_suffix(raw: &str) -> (String, Option<u32>, Option<u32>) {
    let value = raw.trim();
    // `#L…` wins; the first `#L` whose remainder is a valid range.
    let lower = value.to_ascii_lowercase();
    let mut from = 0;
    while let Some(found) = lower[from..].find("#l") {
        let at = from + found;
        if at > 0 {
            if let Some((start, end)) = parse_hash_range(&value[at + 1..]) {
                let (s, e) = ordered(start, end);
                return (value[..at].to_string(), Some(s), Some(e));
            }
        }
        from = at + 2;
    }
    // Earliest `:` whose remainder is a valid range (so `C:\x` or `a:b` don't match).
    for (at, _) in value.match_indices(':') {
        if at == 0 {
            continue;
        }
        if let Some((start, end)) = parse_colon_range(&value[at + 1..]) {
            let (s, e) = ordered(start, end);
            return (value[..at].to_string(), Some(s), Some(e));
        }
    }
    (value.to_string(), None, None)
}

pub fn percent_decode(raw: &str) -> String {
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            let hex = std::str::from_utf8(&bytes[i + 1..i + 3]).ok();
            if let Some(value) = hex.and_then(|h| u8::from_str_radix(h, 16).ok()) {
                out.push(value);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn percent_encode(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len() * 2);
    for b in raw.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.' | b'_' | b'~' | b'/') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

fn has_unsafe_char(raw: &str) -> bool {
    raw.chars()
        .any(|c| c.is_whitespace() || matches!(c, '<' | '>' | '"' | '\'' | '`' | '*' | '?' | ';' | ',' | '$' | '&' | '|' | '!'))
}

fn has_blocked_scheme(raw: &str) -> bool {
    let lower = raw.to_ascii_lowercase();
    [
        "http:", "https:", "ws:", "wss:", "ftp:", "mailto:", "vscode:", "cursor:", "javascript:",
        "vbscript:", "data:", "blob:", "about:", "tel:", "sms:",
    ]
    .iter()
    .any(|scheme| lower.starts_with(scheme))
}

/// Decides whether `raw` names a file worth opening in the sidebar.
pub fn parse_file_ref(raw: &str, opts: ParseOpts) -> Option<FileRef> {
    let trimmed = raw.trim();
    if trimmed.len() < 2 || trimmed.len() > 420 || has_unsafe_char(trimmed) {
        return None;
    }

    let mut explicit_scheme = false;
    let working: String = if trimmed.len() >= 7 && trimmed[..7].eq_ignore_ascii_case("file://") {
        explicit_scheme = true;
        let rest = &trimmed[7..];
        // `file://host/path` → `/path`; `file:///path` → `/path`.
        let path_start = rest.find('/').unwrap_or(rest.len());
        let (path, fragment) = match rest[path_start..].split_once('#') {
            Some((p, f)) => (p, Some(f)),
            None => (&rest[path_start..], None),
        };
        let mut decoded = percent_decode(path);
        if let Some(fragment) = fragment {
            decoded.push('#');
            decoded.push_str(fragment);
        }
        decoded
    } else if has_blocked_scheme(trimmed) {
        return None;
    } else {
        trimmed.to_string()
    };

    let (base, line_start, line_end) = split_line_suffix(&working);
    if base.is_empty() || base.starts_with("//") || base.contains("//") {
        return None;
    }
    if base == "/api" || base.starts_with("/api/") {
        return None;
    }
    if DENYLIST.contains(&base.to_ascii_lowercase().as_str()) {
        return None;
    }
    let found = |path: String| Some(FileRef { path, line_start, line_end });
    if explicit_scheme {
        return found(base);
    }
    if opts.allow_markdown_path {
        if base.starts_with('#') {
            return None;
        }
        if base.starts_with("./") || base.starts_with("../") || base.starts_with('/') || base.starts_with("~/") {
            return found(base);
        }
    }

    let filename = base.rsplit('/').next().unwrap_or("");
    if filename.is_empty() || filename == "." || filename == ".." {
        return None;
    }
    if FILENAMES.contains(&filename) {
        return found(base);
    }
    let ext = filename
        .rfind('.')
        .filter(|&dot| dot > 0)
        .map(|dot| filename[dot + 1..].to_ascii_lowercase())
        .unwrap_or_default();
    if !ext.is_empty() && EXTENSIONS.contains(&ext.as_str()) {
        if !base.contains('/') && filename.starts_with('.') {
            return None;
        }
        return found(base);
    }
    let rooted = base.starts_with("~/")
        || ["/home/", "/tmp/", "/etc/", "/var/", "/opt/", "/usr/", "/srv/", "/root/"]
            .iter()
            .any(|root| base.starts_with(root));
    if rooted && base.len() > 6 {
        return found(base);
    }
    None
}

/// `bare` prose like `example.com/foo.js` must not read as a file (used for inline code too,
/// where the web is lenient; here we only apply it to domain-looking paths).
fn looks_like_domain_path(base: &str) -> bool {
    let Some((host, _)) = base.split_once('/') else { return false };
    let Some((name, tld)) = host.rsplit_once('.') else { return false };
    !name.is_empty()
        && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
        && COMMON_TLDS.contains(&tld.to_ascii_lowercase().as_str())
}

/// Link target for inline code, read back by [`parse_link_target`].
fn link_target(raw: &str) -> String {
    format!("{LINK_PREFIX}{}", percent_encode(raw.trim()))
}

/// Turns a markdown link target into a file reference, if it is one. `None` for web links,
/// anchors and anything that isn't file-like.
pub fn parse_link_target(url: &str) -> Option<FileRef> {
    let url = url.trim();
    if let Some(encoded) = url.strip_prefix(LINK_PREFIX) {
        return parse_file_ref(&percent_decode(encoded), ParseOpts { allow_markdown_path: true });
    }
    parse_file_ref(url, ParseOpts { allow_markdown_path: true })
}

fn is_fence(line: &str) -> Option<char> {
    let trimmed = line.trim_start_matches(' ');
    if line.len() - trimmed.len() > 3 {
        return None;
    }
    let ch = trimmed.chars().next().filter(|c| matches!(c, '`' | '~'))?;
    (trimmed.chars().take_while(|c| *c == ch).count() >= 3).then_some(ch)
}

/// Wraps inline code that names a file in a link so clicking it opens the sidebar, as the web
/// does. Fenced code, existing links and anything that doesn't look like a file are left alone.
pub fn linkify_inline_code_refs(md: &str) -> String {
    if !md.contains('`') {
        return md.to_string();
    }
    let mut out = String::with_capacity(md.len() + 64);
    let mut fence: Option<char> = None;
    for (index, line) in md.split('\n').enumerate() {
        if index > 0 {
            out.push('\n');
        }
        match (fence, is_fence(line)) {
            (Some(open), Some(close)) if open == close => {
                fence = None;
                out.push_str(line);
            }
            (Some(_), _) => out.push_str(line),
            (None, Some(open)) => {
                fence = Some(open);
                out.push_str(line);
            }
            (None, None) => linkify_line(line, &mut out),
        }
    }
    out
}

fn linkify_line(line: &str, out: &mut String) {
    let bytes = line.as_bytes();
    let mut i = 0;
    let mut copied = 0;
    while i < bytes.len() {
        if bytes[i] != b'`' {
            i += 1;
            continue;
        }
        let run_start = i;
        while i < bytes.len() && bytes[i] == b'`' {
            i += 1;
        }
        let run = i - run_start;
        // Closing run of exactly the same length.
        let mut j = i;
        let mut close = None;
        while j < bytes.len() {
            if bytes[j] == b'`' {
                let start = j;
                while j < bytes.len() && bytes[j] == b'`' {
                    j += 1;
                }
                if j - start == run {
                    close = Some(start);
                    break;
                }
            } else {
                j += 1;
            }
        }
        let Some(close) = close else { break };
        let span_end = close + run;
        let content = line[i..close].trim();
        let in_link_label = run_start > 0 && bytes[run_start - 1] == b'[';
        let in_link_target = line[..run_start].ends_with("](");
        if !in_link_label && !in_link_target {
            if let Some(reference) = parse_file_ref(content, ParseOpts::default()) {
                if !looks_like_domain_path(&reference.path) {
                    out.push_str(&line[copied..run_start]);
                    out.push('[');
                    out.push_str(&line[run_start..span_end]);
                    out.push_str("](");
                    out.push_str(&link_target(content));
                    out.push(')');
                    copied = span_end;
                }
            }
        }
        i = span_end;
    }
    out.push_str(&line[copied..]);
}

pub fn format_bytes(bytes: u64) -> String {
    const KB: f64 = 1024.0;
    let b = bytes as f64;
    if b < KB {
        format!("{bytes} B")
    } else if b < KB * KB {
        format!("{:.1} KB", b / KB)
    } else {
        format!("{:.1} MB", b / (KB * KB))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn r(raw: &str) -> Option<FileRef> {
        parse_file_ref(raw, ParseOpts::default())
    }

    fn lines(raw: &str) -> (String, Option<u32>, Option<u32>) {
        split_line_suffix(raw)
    }

    #[test]
    fn splits_every_line_suffix_form_the_web_accepts() {
        assert_eq!(lines("a.rs"), ("a.rs".into(), None, None));
        assert_eq!(lines("a.rs:42"), ("a.rs".into(), Some(42), Some(42)));
        assert_eq!(lines("a.rs:42:7"), ("a.rs".into(), Some(42), Some(42)));
        assert_eq!(lines("a.rs:42-50"), ("a.rs".into(), Some(42), Some(50)));
        assert_eq!(lines("a.rs:50-42"), ("a.rs".into(), Some(42), Some(50)), "reversed range is ordered");
        assert_eq!(lines("a.rs#L42"), ("a.rs".into(), Some(42), Some(42)));
        assert_eq!(lines("a.rs#L42-L50"), ("a.rs".into(), Some(42), Some(50)));
        assert_eq!(lines("a.rs#L42C3-L50C9"), ("a.rs".into(), Some(42), Some(50)));
        assert_eq!(lines("C:\\dir\\a.rs"), ("C:\\dir\\a.rs".into(), None, None));
        assert_eq!(lines("notes:v2"), ("notes:v2".into(), None, None));
    }

    #[test]
    fn accepts_paths_the_web_treats_as_files() {
        let f = r("desktop/src/ui/shell.rs:260").expect("path with line");
        assert_eq!((f.path.as_str(), f.line_start), ("desktop/src/ui/shell.rs", Some(260)));
        assert!(r("Makefile").is_some());
        assert!(r(".gitignore").is_some());
        assert!(r("/home/operator/projects/x/main.py").is_some());
        assert!(r("/home/operator/projects/x/no-extension").is_some());
        assert!(r("package.json").is_some());
        let f = r("file:///home/operator/a%20b/c.rs#L5-L9").expect("file url");
        assert_eq!(f.path, "/home/operator/a b/c.rs");
        assert_eq!((f.line_start, f.line_end), (Some(5), Some(9)));
    }

    #[test]
    fn rejects_code_urls_and_prose() {
        for raw in [
            "console.log", "Math.log", "example.com", "next.js", "https://x.dev/a.rs", "mailto:a@b.c",
            "foo bar.rs", "a.rs?x=1", "cargo build", "/api/files", "x", "..", ".hidden.rs", "a//b.rs",
            "javascript:alert(1).js", "src/", "#anchor",
        ] {
            assert!(r(raw).is_none(), "{raw:?} must not be a file ref");
        }
    }

    #[test]
    fn markdown_link_targets_allow_relative_and_rooted_paths() {
        assert!(parse_link_target("./notes").is_some());
        assert!(parse_link_target("../up/one").is_some());
        assert!(parse_link_target("~/work/todo").is_some());
        assert!(parse_link_target("/srv/app/data").is_some());
        assert!(r("./notes").is_none(), "bare inline code stays strict");
        assert!(parse_link_target("#section").is_none());
        assert!(parse_link_target("https://example.com/a.rs").is_none());
        let f = parse_link_target("/home/operator/x/a.rs:12-14").expect("colon range in link");
        assert_eq!((f.path.as_str(), f.line_start, f.line_end), ("/home/operator/x/a.rs", Some(12), Some(14)));
    }

    #[test]
    fn linkifies_inline_code_and_round_trips_through_the_link_target() {
        let md = "See `src/main.rs:42` and run `cargo test`, then `README.md`.";
        let out = linkify_inline_code_refs(md);
        assert!(out.contains("[`src/main.rs:42`](file://hubref/src/main.rs%3A42)"), "{out}");
        assert!(out.contains("run `cargo test`,"), "non-file code untouched: {out}");
        assert!(out.contains("[`README.md`](file://hubref/README.md)"), "{out}");

        let f = parse_link_target("file://hubref/src/main.rs%3A42").expect("round trip");
        assert_eq!((f.path.as_str(), f.line_start), ("src/main.rs", Some(42)));
    }

    #[test]
    fn linkify_leaves_fenced_blocks_existing_links_and_domains_alone() {
        let fenced = "```rust\nlet p = \"`src/lib.rs`\";\n```\nafter `lib.rs`";
        let out = linkify_inline_code_refs(fenced);
        assert!(out.contains("let p = \"`src/lib.rs`\";"), "inside fence untouched: {out}");
        assert!(out.contains("[`lib.rs`](file://hubref/lib.rs)"), "after fence linkified: {out}");

        let tilde = "~~~\n`a.rs`\n~~~";
        assert_eq!(linkify_inline_code_refs(tilde), tilde);

        let linked = "[`a.rs`](https://example.com/a) and [x](`b.rs`)";
        assert_eq!(linkify_inline_code_refs(linked), linked);

        assert_eq!(linkify_inline_code_refs("`example.com/foo.js`"), "`example.com/foo.js`");
        assert_eq!(linkify_inline_code_refs("an `unclosed.rs tick"), "an `unclosed.rs tick");
        assert_eq!(linkify_inline_code_refs("no ticks.rs"), "no ticks.rs");
        // Double-backtick spans and several refs on one line.
        let out = linkify_inline_code_refs("``a.rs`` + `b.py`");
        assert!(out.contains("[``a.rs``](file://hubref/a.rs)"), "{out}");
        assert!(out.contains("[`b.py`](file://hubref/b.py)"), "{out}");
    }

    #[test]
    fn percent_decode_handles_edges() {
        assert_eq!(percent_decode("a%20b"), "a b");
        assert_eq!(percent_decode("100%"), "100%");
        assert_eq!(percent_decode("%zz"), "%zz");
        assert_eq!(percent_decode("%e2%82%ac"), "€");
        assert_eq!(percent_decode("%2"), "%2");
    }

    #[test]
    fn formats_sizes() {
        assert_eq!(format_bytes(512), "512 B");
        assert_eq!(format_bytes(2048), "2.0 KB");
        assert_eq!(format_bytes(3 * 1024 * 1024), "3.0 MB");
    }
}
