use std::borrow::Cow;
use std::path::Path;

use wry::http::header::CONTENT_TYPE;
use wry::http::{Request as HttpRequest, Response as HttpResponse};

const INDEX: &str = include_str!("../static/index.html");
const APP_JS: &str = include_str!("../static/app.js");
const STYLE_CSS: &str = include_str!("../static/style.css");

fn embed(path: &str) -> Option<(Cow<'static, [u8]>, &'static str)> {
    let (data, mime) = match path {
        "/" | "/index.html" => (Cow::Borrowed(INDEX.as_bytes()), "text/html; charset=utf-8"),
        "/app.js" => (Cow::Borrowed(APP_JS.as_bytes()), "application/javascript"),
        "/style.css" => (Cow::Borrowed(STYLE_CSS.as_bytes()), "text/css; charset=utf-8"),
        _ => return None,
    };
    Some((data, mime))
}

fn dev_override(path: &str) -> Option<(Cow<'static, [u8]>, &'static str)> {
    let dir = std::env::var("GUI_STATIC_DIR").ok()?;
    let name = match path {
        "/" | "/index.html" => "index.html",
        "/app.js" => "app.js",
        "/style.css" => "style.css",
        _ => return None,
    };
    let file = Path::new(&dir).join(name);
    let data = std::fs::read(&file).ok()?;
    let mime = match name {
        "app.js" => "application/javascript",
        _ => "text/html; charset=utf-8",
    };
    let mime = if name == "style.css" { "text/css; charset=utf-8" } else { mime };
    Some((Cow::Owned(data), mime))
}

pub fn respond(req: &HttpRequest<Vec<u8>>) -> HttpResponse<Cow<'static, [u8]>> {
    let path = req.uri().path().to_owned();
    if let Some((data, mime)) = dev_override(&path).or_else(|| embed(&path)) {
        return HttpResponse::builder()
            .header(CONTENT_TYPE, mime)
            .header("Access-Control-Allow-Origin", "*")
            .header("Cache-Control", "no-cache")
            .body(data)
            .unwrap_or_else(|_| {
                HttpResponse::builder()
                    .status(500)
                    .body(Cow::Borrowed(b"500".as_slice()))
                    .unwrap()
            });
    }
    HttpResponse::builder()
        .status(404)
        .header(CONTENT_TYPE, "text/plain; charset=utf-8")
        .header("Cache-Control", "no-cache")
        .body(Cow::Borrowed(b"404 not found".as_slice()))
        .unwrap_or_else(|_| {
            HttpResponse::builder()
                .status(500)
                .body(Cow::Borrowed(b"500".as_slice()))
                .unwrap()
        })
}

#[cfg(test)]
mod tests {
    use super::*;
    use wry::http::{Method, Request};

    fn get(path: &str) -> HttpRequest<Vec<u8>> {
        Request::builder().method(Method::GET).uri(path).body(vec![]).unwrap()
    }

    #[test]
    fn route_index() {
        let resp = respond(&get("/"));
        assert_eq!(resp.status().as_u16(), 200);
        assert!(resp.body().starts_with(b"<!doctype html>"));
    }

    #[test]
    fn route_js_and_css() {
        assert_eq!(respond(&get("/app.js")).status().as_u16(), 200);
        assert_eq!(respond(&get("/style.css")).status().as_u16(), 200);
        assert_eq!(respond(&get("/missing.txt")).status().as_u16(), 404);
    }
}