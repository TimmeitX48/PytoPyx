//! HTTP `Range` header parsing (RFC 7233), single range only.
//!
//! Semantics implemented by the server:
//!   - unknown range unit            -> serve the entity (200, RFC 7233 §3.1)
//!   - multiple ranges in one header -> serve the entity (200, RFC 7233 §4.1)
//!   - malformed / unsatisfiable     -> 416 with `Content-Range: bytes */total`
//!   - suffix form `-N`, open form `a-`, closed form `a-b`

#[derive(Debug, PartialEq, Eq)]
pub enum RangeSpec {
    Whole,
    Multiple,
    Unsatisfiable,
    Slice(u64, u64),
}

pub fn parse_range(value: &str, total: u64) -> RangeSpec {
    let value = value.trim();
    if !value.get(..6).map(|p| p.eq_ignore_ascii_case("bytes=")).unwrap_or(false) {
        // unknown range unit: ignore the header per RFC 7233 §3.1
        return RangeSpec::Whole;
    }

    if total == 0 {
        // a successful range request is impossible for an empty entity
        return RangeSpec::Unsatisfiable;
    }

    let spec = &value[6..];
    if spec.contains(',') {
        return RangeSpec::Multiple;
    }
    let spec = spec.trim();
    if spec.is_empty() {
        return RangeSpec::Unsatisfiable;
    }

    if let Some(suffix) = spec.strip_prefix('-') {
        let n: u64 = match suffix.trim().parse() {
            Ok(n) if n > 0 => n,
            _ => return RangeSpec::Unsatisfiable,
        };
        if n >= total {
            return RangeSpec::Slice(0, total - 1);
        }
        return RangeSpec::Slice(total - n, total - 1);
    }

    let (a_str, b_str) = match spec.split_once('-') {
        Some(pair) => pair,
        None => return RangeSpec::Unsatisfiable,
    };
    if a_str.trim().is_empty() {
        return RangeSpec::Unsatisfiable;
    }
    let a: u64 = match a_str.trim().parse() {
        Ok(a) => a,
        Err(_) => return RangeSpec::Unsatisfiable,
    };
    if a >= total {
        return RangeSpec::Unsatisfiable;
    }
    let end = if b_str.trim().is_empty() {
        total - 1
    } else {
        match b_str.trim().parse::<u64>() {
            Ok(b) => b.min(total - 1),
            Err(_) => return RangeSpec::Unsatisfiable,
        }
    };
    if end < a {
        return RangeSpec::Unsatisfiable;
    }
    RangeSpec::Slice(a, end)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn whole() {
        assert_eq!(parse_range("", 100), RangeSpec::Whole);
        assert_eq!(parse_range("items=0-4", 100), RangeSpec::Whole);
    }

    #[test]
    fn closed() {
        assert_eq!(parse_range("bytes=0-4", 100), RangeSpec::Slice(0, 4));
        assert_eq!(parse_range("bytes=95-500", 100), RangeSpec::Slice(95, 99));
    }

    #[test]
    fn open() {
        assert_eq!(parse_range("bytes=50-", 100), RangeSpec::Slice(50, 99));
        assert_eq!(parse_range("bytes=0-", 1), RangeSpec::Slice(0, 0));
    }

    #[test]
    fn suffix() {
        assert_eq!(parse_range("bytes=-10", 100), RangeSpec::Slice(90, 99));
        assert_eq!(parse_range("bytes=-200", 100), RangeSpec::Slice(0, 99));
    }

    #[test]
    fn multiple_or_bad() {
        assert_eq!(parse_range("bytes=0-4,7-9", 100), RangeSpec::Multiple);
        assert_eq!(parse_range("bytes=5", 100), RangeSpec::Unsatisfiable);
        assert_eq!(parse_range("bytes=-", 100), RangeSpec::Unsatisfiable);
        assert_eq!(parse_range("bytes=100-", 100), RangeSpec::Unsatisfiable);
        assert_eq!(parse_range("bytes=9-4", 100), RangeSpec::Unsatisfiable);
        assert_eq!(parse_range("bytes=0-4", 0), RangeSpec::Unsatisfiable);
    }
}