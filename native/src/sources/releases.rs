//! GitHub, Codeberg and GitLab releases. An asset belongs to the project only
//! if both its raw path and every decoded representation pass the path checks.
use super::links::{host, project_path, quote, src_safe_project_path, unquote};
use super::{py_integer, string};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};
use regex::Regex;
use std::collections::BTreeMap;
use std::sync::LazyLock;

#[pyfunction]
fn src_rank(name: &str) -> Option<u8> {
    let s = name.to_lowercase();
    let has = |needles: &[&str]| needles.iter().any(|needle| s.contains(needle));
    if !s.ends_with(".apk")
        || has(&[
            "x86", "x64", "amd64", "split", "config.", "debug", "unsigned",
        ])
    {
        return None;
    }
    Some(if has(&["universal", "all-arch"]) {
        0
    } else if has(&["arm64", "aarch64", "v8a"]) {
        1
    } else if has(&["armeabi", "armv7", "v7a"]) {
        3
    } else {
        2
    })
}

fn owned<'a>(url: &'a str, domain: &str, prefixes: &[String]) -> Option<&'a str> {
    let path = project_path(url, domain)?;
    if !src_safe_project_path(path) {
        return None;
    }
    let lower = path.to_lowercase();
    prefixes
        .iter()
        .any(|p| path.len() > p.len() && lower.starts_with(&p.to_lowercase()))
        .then_some(path)
}
#[pyfunction]
fn src_owned(url: &str, domain: &str, prefixes: Vec<String>, fragment: bool) -> bool {
    (!fragment || !url.contains(['?', '#'])) && owned(url, domain, &prefixes).is_some()
}

fn mark(tag: &str, path: &str) -> String {
    format!(
        "github:{}:{}",
        quote(tag, false),
        quote(&unquote(path), true)
    )
}

#[pyfunction]
fn src_marks<'a>(stored: &'a str, current: &'a str) -> (&'a str, bool) {
    if stored.starts_with("github:")
        && stored.split('|').next() == current.split('|').next()
        && (!current.contains('|') || !stored.contains('|'))
    {
        return (
            if current.contains('|') {
                current
            } else {
                stored
            },
            false,
        );
    }
    (current, current != stored)
}

type Release = (String, String, String, String, String);
fn field(d: &Bound<'_, PyDict>, key: &str) -> PyResult<Option<String>> {
    Ok(d.get_item(key)?.and_then(|v| v.extract().ok()))
}
fn flag(d: &Bound<'_, PyDict>, key: &str) -> PyResult<bool> {
    d.get_item(key)?.map_or(Ok(false), |v| v.is_truthy())
}
fn invalid() -> PyErr {
    PyValueError::new_err("release")
}

#[pyfunction]
fn src_release(source: &str, reference: &str, d: &Bound<'_, PyDict>) -> PyResult<Option<Release>> {
    let domain = host(source).ok_or_else(invalid)?;
    let github = source == "github";
    let tag = field(d, "tag_name")?
        .filter(|s| !s.is_empty())
        .ok_or_else(invalid)?;
    if flag(d, "draft")? || flag(d, "prerelease")? {
        return Err(invalid());
    }
    let id = if github {
        Some(py_integer(&d.as_any().get_item("id")?)?)
    } else {
        None
    };
    let prefixes = [format!("/{reference}/releases/download/")];
    let mut cb = BTreeMap::new();
    let mut gh = None;
    for entry in d.as_any().get_item("assets")?.cast::<PyList>()? {
        let Ok(asset) = entry.cast_into::<PyDict>() else {
            continue;
        };
        let Some(url) = field(&asset, "browser_download_url")? else {
            continue;
        };
        if owned(&url, domain, &prefixes).is_none() {
            continue;
        }
        if !github {
            cb.insert(url, asset);
            continue;
        }
        if asset.contains("state")? && field(&asset, "state")?.as_deref() != Some("uploaded") {
            continue;
        }
        let Some(name) = field(&asset, "name")? else {
            continue;
        };
        let Some(rank) = src_rank(&name) else {
            continue;
        };
        let key = (rank, name.to_lowercase());
        if gh.as_ref().is_none_or(|(prev, _, _, _)| key < *prev) {
            gh = Some((key, name, url, asset));
        }
    }
    let (name, url, identity) = if let Some(id) = id {
        let Some((_, name, url, asset)) = gh else {
            return Ok(None);
        };
        let aid = py_integer(&asset.as_any().get_item("id")?)?;
        let modified = string(&asset, "updated_at")?;
        let key = mark(&tag, project_path(&url, domain).ok_or_else(invalid)?);
        (name, url, format!("{key}|{id}:{aid}:{modified}"))
    } else {
        let mut candidates = Vec::new();
        for (url, asset) in &cb {
            if let Some(name) = field(asset, "name")? {
                candidates.push((name, url.clone()));
            }
        }
        let Some((name, url)) = best(candidates) else {
            return Ok(None);
        };
        let release_id = py_integer(&d.as_any().get_item("id")?)?;
        let asset = &cb[&url];
        let aid = py_integer(&asset.as_any().get_item("id")?)?;
        (
            name,
            url,
            format!("cb:{release_id}:{aid}:{}", string(asset, "uuid")?),
        )
    };
    Ok(Some((
        tag,
        url,
        name,
        identity,
        field(d, "body")?.unwrap_or_default(),
    )))
}

fn best(candidates: Vec<(String, String)>) -> Option<(String, String)> {
    candidates
        .into_iter()
        .filter_map(|(name, url)| Some((src_rank(&name)?, name.to_lowercase(), name, url)))
        .min()
        .map(|(_, _, name, url)| (name, url))
}

#[pyfunction]
fn src_html_release(reference: &str, raw_tag: &str, links: Vec<String>) -> Option<Release> {
    let prefix = [format!("/{reference}/releases/download/{raw_tag}/")];
    let candidates = links
        .into_iter()
        .filter_map(|url| {
            let path = owned(&url, "github.com", &prefix)?;
            let name = unquote(path.rsplit('/').next()?);
            Some((name, url))
        })
        .collect();
    let (name, url) = best(candidates)?;
    let tag = unquote(raw_tag);
    let identity = mark(&tag, project_path(&url, "github.com")?);
    Some((tag, url, name, identity, String::new()))
}

static UPLOAD: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\]\((/uploads/[0-9a-f]{32}/[^)/\s\\]+)\)").unwrap());
static INLINE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\[[^\]\n]*\]\(/uploads/[^)\s]*\)").unwrap());
static TRAILING: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(?m)\\$").unwrap());

#[pyfunction]
fn src_gitlab(pid: i128, path: &str, d: &Bound<'_, PyDict>) -> PyResult<Option<Release>> {
    let tag = field(d, "tag_name")?
        .filter(|s| !s.is_empty())
        .ok_or_else(invalid)?;
    let description = field(d, "description")?.unwrap_or_default();
    let prefixes = [
        format!("/-/project/{pid}/uploads/"),
        format!("/{path}/-/package_files/"),
    ];
    let mut candidates = Vec::new();
    for entry in d
        .as_any()
        .get_item("assets")?
        .get_item("links")?
        .try_iter()?
    {
        let Ok(link) = entry?.cast_into::<PyDict>() else {
            continue;
        };
        if let (Some(name), Some(url)) = (field(&link, "name")?, field(&link, "url")?) {
            candidates.push((name, url));
        }
    }
    for cap in UPLOAD.captures_iter(&description) {
        let upload = &cap[1];
        let name = unquote(upload.rsplit('/').next().unwrap_or_default());
        candidates.push((name, format!("https://gitlab.com/-/project/{pid}{upload}")));
    }
    candidates.retain(|(_, url)| owned(url, "gitlab.com", &prefixes).is_some());
    let Some((name, url)) = best(candidates) else {
        return Ok(None);
    };
    let notes = TRAILING
        .replace_all(&INLINE.replace_all(&description, ""), "")
        .into_owned();
    let identity = format!("gl:{pid}:{tag}:{url}");
    Ok(Some((tag, url, name, identity, notes)))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(src_rank, m)?)?;
    m.add_function(wrap_pyfunction!(src_owned, m)?)?;
    m.add_function(wrap_pyfunction!(src_marks, m)?)?;
    m.add_function(wrap_pyfunction!(src_release, m)?)?;
    m.add_function(wrap_pyfunction!(src_html_release, m)?)?;
    m.add_function(wrap_pyfunction!(src_gitlab, m)?)?;
    Ok(())
}
