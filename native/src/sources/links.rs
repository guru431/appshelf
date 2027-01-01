//! URL recognition. Work with the raw escaped path before any dot-segment
//! normalization; net.Http separately vets every address before connecting.
use super::PACKAGE;
use percent_encoding::{NON_ALPHANUMERIC, percent_decode_str, utf8_percent_encode};
use pyo3::prelude::*;
use regex::Regex;
use std::sync::LazyLock;
use url::form_urlencoded;

static GITHUB: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}$").unwrap());
static SEGMENT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$").unwrap());
static ARCHIVE_APK: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^(.+)_(\d+)\.apk$").unwrap());

pub(super) fn unquote(s: &str) -> String {
    percent_decode_str(s).decode_utf8_lossy().into_owned()
}

pub(super) fn quote(text: &str, path: bool) -> String {
    const COMPONENT: &percent_encoding::AsciiSet = &NON_ALPHANUMERIC
        .remove(b'-')
        .remove(b'.')
        .remove(b'_')
        .remove(b'~');
    const PATH: &percent_encoding::AsciiSet = &COMPONENT.remove(b'/');
    utf8_percent_encode(text, if path { PATH } else { COMPONENT }).to_string()
}

#[pyfunction]
pub(super) fn src_safe_project_path(path: &str) -> bool {
    let mut s = path.to_owned();
    for _ in 0..3 {
        if s.contains('\\')
            || s.as_bytes()
                .windows(3)
                .any(|w| w.eq_ignore_ascii_case(b"%2f") || w.eq_ignore_ascii_case(b"%5c"))
            || s.split('/').any(|p| matches!(p, "." | ".."))
        {
            return false;
        }
        let decoded = unquote(&s);
        if decoded == s {
            return true;
        }
        s = decoded;
    }
    false
}

pub(super) fn project_path<'a>(url: &'a str, host: &str) -> Option<&'a str> {
    let (scheme, rest) = url.split_once("://")?;
    if !scheme.eq_ignore_ascii_case("https") || url.contains(['\r', '\n', '\t']) {
        return None;
    }
    let route = rest.split(['?', '#']).next()?;
    let (authority, _) = route.split_once('/')?;
    let (server, port) = authority.split_once(':').unwrap_or((authority, ""));
    if !server.eq_ignore_ascii_case(host)
        || !port.is_empty()
            && (!port.bytes().all(|b| b.is_ascii_digit()) || port.parse::<u16>() != Ok(443))
    {
        return None;
    }
    Some(&route[authority.len()..])
}

pub(super) fn host(source: &str) -> Option<&'static str> {
    match source {
        "github" => Some("github.com"),
        "codeberg" => Some("codeberg.org"),
        "gitlab" => Some("gitlab.com"),
        _ => None,
    }
}

pub(super) fn repository(source: &str, text: &str) -> Option<String> {
    let text = text.trim();
    let joined;
    let path = if text.contains("://") {
        let raw = project_path(text, host(source)?)?.trim_matches('/');
        let parts: Vec<_> = raw.split('/').collect();
        if source == "gitlab" {
            joined = parts[..parts.iter().position(|v| *v == "-").unwrap_or(parts.len())].join("/");
        } else {
            if parts.len() < 2
                || parts.len() > 2
                    && !matches!(
                        (source, parts[2]),
                        (_, "releases") | ("github", "tree" | "blob") | ("codeberg", "src")
                    )
            {
                return None;
            }
            joined = parts[..2].join("/");
        }
        &joined
    } else {
        text
    };
    let path = path.strip_suffix(".git").unwrap_or(path);
    if source == "github" {
        if !GITHUB.is_match(path) || matches!(path.split_once('/')?.1, "." | "..") {
            return None;
        }
    } else {
        let max = if source == "gitlab" { 20 } else { 2 };
        if !(2..=max).contains(&path.split('/').count())
            || path
                .split('/')
                .any(|p| !SEGMENT.is_match(p) || p.ends_with('.'))
        {
            return None;
        }
    }
    Some(path.to_owned())
}
#[pyfunction]
fn src_repository(source: &str, text: &str) -> String {
    repository(source, text).unwrap_or_default()
}

fn package_id(query: &str) -> String {
    form_urlencoded::parse(query.as_bytes())
        .find(|(k, v)| k == "id" && !v.is_empty())
        .map(|(_, v)| v.into_owned())
        .unwrap_or_default()
}

#[pyfunction]
fn src_play_link(scheme: &str, netloc: &str, path: &str, query: &str) -> String {
    if !matches!(scheme, "" | "https")
        || !matches!(netloc, "" | "play.google.com")
        || path != "/store/apps/details"
    {
        return String::new();
    }
    let package = package_id(query);
    if PACKAGE.is_match(&package) {
        package
    } else {
        String::new()
    }
}

type Page = (&'static str, String);
fn archive(source: &'static str, file: &str) -> Option<Page> {
    let captures = ARCHIVE_APK.captures(file)?;
    Some((source, format!("{}@{}", &captures[1], &captures[2])))
}

#[pyfunction]
fn src_store_page(host: &str, path: &str, query: &str, fragment: &str, url: &str) -> Option<Page> {
    let parts: Vec<_> = path
        .split('/')
        .filter(|s| !s.is_empty())
        .map(unquote)
        .collect();
    let mut p: Vec<_> = parts.iter().map(String::as_str).collect();
    let page = match host {
        "4pda.to" => ("fourpda", url.to_owned()),
        "apt.izzysoft.de" => match p.as_slice() {
            ["fdroid", "index", "apk", pkg] => ("izzy", (*pkg).into()),
            ["fdroid", "repo", apk] => return archive("izzy", apk),
            _ => return None,
        },
        "github.com" | "codeberg.org"
            if matches!(
                p.as_slice(),
                [_, _] | [_, _, "releases"] | [_, _, "releases", "latest"]
            ) =>
        {
            (
                if host == "github.com" {
                    "github"
                } else {
                    "codeberg"
                },
                p[..2].join("/"),
            )
        }
        "gitlab.com" if p.len() >= 2 && p[0] != "-" && !p.last()?.ends_with(".apk") => {
            let end = p.iter().position(|v| *v == "-").unwrap_or(p.len());
            if end < p.len()
                && !matches!(
                    &p[end + 1..],
                    ["releases"] | ["releases", "permalink", "latest"]
                )
            {
                return None;
            }
            ("gitlab", p[..end].join("/"))
        }
        "f-droid.org" | "www.f-droid.org" => match p.as_slice() {
            ["archive", apk] => return archive("fdroid_archive", apk),
            ["packages" | "app", pkg] | [_, "packages" | "app", pkg] => ("fdroid", (*pkg).into()),
            _ => return None,
        },
        "play.google.com" if p == ["store", "apps", "details"] => ("play", package_id(query)),
        "appgallery.huawei.com" | "appgallery.cloud.huawei.com" => {
            p.extend(fragment.split('/').filter(|v| !v.is_empty()));
            let pair = p
                .windows(2)
                .find(|a| matches!(a[0], "app" | "appdl" | "outGoingApp"))?;
            ("appgallery", pair[1].into())
        }
        "apkpure.com" | "www.apkpure.com" | "m.apkpure.com" | "apkpure.net" | "m.apkpure.net" => {
            if matches!(*p.last()?, "download" | "versions") {
                p.pop();
            }
            if p.len() < 2 || !p.last()?.contains('.') {
                return None;
            }
            ("apkpure", p.last()?.to_string())
        }
        "rustore.ru" | "www.rustore.ru" | "apps.rustore.ru"
            if matches!(p.as_slice(), ["catalog", "app", _])
                || host == "apps.rustore.ru" && matches!(p.as_slice(), ["app", _]) =>
        {
            ("rustore", p.last()?.to_string())
        }
        _ => return None,
    };
    Some(page)
}

#[pyfunction]
fn src_page_url(source: &str, reference: &str) -> String {
    if let Some(domain) = host(source) {
        return repository(source, reference)
            .map(|p| format!("https://{domain}/{p}"))
            .unwrap_or_default();
    }
    let package = reference.split('@').next().unwrap_or_default();
    if !PACKAGE.is_match(package) {
        return String::new();
    }
    match source {
        "rustore" => format!("https://www.rustore.ru/catalog/app/{package}"),
        "play" => format!("https://play.google.com/store/apps/details?id={package}"),
        "fdroid" | "fdroid_archive" => format!("https://f-droid.org/packages/{package}/"),
        "izzy" => format!("https://apt.izzysoft.de/fdroid/index/apk/{package}"),
        "apkpure" => format!("https://apkpure.com/app/{package}"),
        _ => String::new(),
    }
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(src_safe_project_path, m)?)?;
    m.add_function(wrap_pyfunction!(src_repository, m)?)?;
    m.add_function(wrap_pyfunction!(src_store_page, m)?)?;
    m.add_function(wrap_pyfunction!(src_play_link, m)?)?;
    m.add_function(wrap_pyfunction!(src_page_url, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn escaped_separators() {
        for value in [
            "a/%2e./b",
            "a/%252F/b",
            "a/%255C/b",
            "a/%25252e/b",
            "a/../b",
            "./a",
        ] {
            assert!(!src_safe_project_path(value));
        }
        assert!(src_safe_project_path("/tag/a%20b.apk"));
        assert!(project_path("https://x@github.com/org/name", "github.com").is_none());
    }
}
