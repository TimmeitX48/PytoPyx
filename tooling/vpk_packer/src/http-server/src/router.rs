//! URL normalization for the assetsrv HTTP layer.
//!
//! An origin-form request target arrives here (path + optional query / '#'-fragment).
//! We decode it once and reject anything that could escape the pack namespace
//! (path traversal) or resolve to a host/disk path.

pub const MAX_URL_BYTES: usize = 8192;

/// Normalize an origin-form target into a list of non-empty segments.
///
/// Returns `Err(())` (HTTP 400) for:
///   - empty targets or targets longer than `MAX_URL_BYTES`
///   - invalid `%xx` escapes or non-UTF-8 after decoding
///   - control characters / `DEL` anywhere in the decoded path
///   - `://` scheme syntax or double leading slashes
///   - empty segments, `.` / `..` segments
///   - drive-letter segments (`C:`, `d:`)
#[allow(clippy::manual_is_ascii_check)]
pub fn normalize(raw: &str) -> Result<Vec<String>, ()> {
    let without_frag = raw.split('#').next().unwrap_or("");
    let path = without_frag.split('?').next().unwrap_or("");
    if path.is_empty() || path.len() > MAX_URL_BYTES {
        return Err(());
    }
    if !path.starts_with('/') {
        // origin-form invariant; defensive
        return Err(());
    }

    let decoded = percent_decode(path)?;

    for &b in decoded.as_bytes() {
        if b < 0x20 || b == 0x7f {
            return Err(());
        }
    }

    let decoded = decoded.replace('\\', "/");
    if decoded.contains("://") || decoded.starts_with("//") {
        return Err(());
    }

    let mut segs: Vec<String> = Vec::new();
    for seg in decoded.split('/').skip(1) {
        if seg.is_empty() || seg == "." || seg == ".." {
            return Err(());
        }
        let b = seg.as_bytes();
        if b.len() >= 2 && b[0].is_ascii_alphabetic() && b[1] == b':' {
            return Err(());
        }
        segs.push(seg.to_string());
    }
    if segs.is_empty() {
        return Err(());
    }
    Ok(segs)
}

fn hex(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn percent_decode(s: &str) -> Result<String, ()> {
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' {
            if i + 2 >= bytes.len() {
                return Err(());
            }
            let hi = hex(bytes[i + 1]).ok_or(())?;
            let lo = hex(bytes[i + 2]).ok_or(())?;
            out.push((hi << 4) | lo);
            i += 3;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8(out).map_err(|_| ())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ok() {
        assert_eq!(normalize("/a/b.png").unwrap(), vec!["a", "b.png"]);
        assert_eq!(normalize("/A/..-B").unwrap(), vec!["A", "..-B"]);
        assert_eq!(normalize("/a%20b/c?x=1").unwrap(), vec!["a b", "c"]);
        assert_eq!(normalize("/a#frag").unwrap(), vec!["a"]);
        assert_eq!(normalize("/a/b\\c").unwrap(), vec!["a", "b", "c"]);
    }

    #[test]
    fn rejects() {
        assert!(normalize("").is_err());
        assert!(normalize("/").is_err());
        assert!(normalize("//a").is_err());
        assert!(normalize("http://x").is_err());
        assert!(normalize("a/b").is_err());
        assert!(normalize("/a/../b").is_err());
        assert!(normalize("/a/./b").is_err());
        assert!(normalize("/a//b").is_err());
        assert!(normalize("/C:/x").is_err());
        assert!(normalize("/%zz").is_err());
        assert!(normalize("/%0a").is_err());
        assert!(normalize("/a/%00").is_err());
        let long = format!("/{}", "a".repeat(MAX_URL_BYTES + 1));
        assert!(normalize(&long).is_err());
    }
}