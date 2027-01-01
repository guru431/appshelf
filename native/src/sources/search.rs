//! Grouped search ranking and GitHub author discovery. Python controls network
//! pacing, the event stream and HTML tokenization.
use super::links::{project_path, repository};
use pyo3::prelude::*;
use pyo3::types::PyDict;
use regex::Regex;
use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

fn folded(value: &Bound<'_, PyAny>) -> PyResult<String> {
    value.call_method0("casefold")?.extract()
}

#[pyfunction]
fn src_order(
    options: &Bound<'_, PyDict>,
    term: &str,
    exact: &str,
    sources: Vec<String>,
) -> PyResult<Vec<usize>> {
    let mut groups = HashMap::<String, u8>::new();
    let mut order = Vec::with_capacity(options.len());
    for (i, (_, option)) in options.iter().enumerate() {
        let name = folded(&option.getattr("name")?)?;
        let package: String = option.getattr("package")?.extract()?;
        let source: String = option.getattr("source")?.extract()?;
        let rank = if !exact.is_empty() && package == exact || name == term {
            0
        } else if name.starts_with(term) {
            1
        } else if name.contains(term) {
            2
        } else {
            3
        };
        let mut key = package;
        if key.is_empty() {
            key = option.getattr("related_package")?.extract()?;
        }
        if key.is_empty() {
            key = option.getattr("ref")?.extract()?;
        }
        groups
            .entry(key.clone())
            .and_modify(|r| *r = (*r).min(rank))
            .or_insert(rank);
        order.push((
            key,
            sources
                .iter()
                .position(|v| v == &source)
                .unwrap_or(sources.len()),
            i,
        ));
    }
    order.sort_by(|(ka, sa, _), (kb, sb, _)| (groups[ka], ka, sa).cmp(&(groups[kb], kb, sb)));
    Ok(order.into_iter().map(|(_, _, i)| i).collect())
}

#[pyfunction]
fn src_packages(
    names: &Bound<'_, PyDict>,
    play: &Bound<'_, PyDict>,
    exact: &str,
    term: &str,
    limit: usize,
) -> PyResult<Vec<String>> {
    let mut packages = Vec::with_capacity(names.len());
    for (k, v) in names {
        let pkg: String = k.extract()?;
        packages.push((
            (
                pkg != exact,
                folded(&v)? != term,
                !play.contains(k)?,
                v.len()?,
            ),
            pkg,
        ));
    }
    packages.sort_by_key(|(key, _)| *key);
    Ok(packages
        .into_iter()
        .take(limit)
        .map(|(_, pkg)| pkg)
        .collect())
}

static DOMAIN: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\b(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}\b").unwrap());
#[pyfunction]
fn src_search_error(message: &str, domain: &str) -> String {
    let mut text = message.to_owned();
    if message.contains("TimeoutError") || message.contains("timed out") {
        let host = DOMAIN.find(message).map_or(domain, |m| m.as_str());
        text = format!("{host}: источник не ответил вовремя — повторите поиск позже");
    }
    text.chars().take(200).collect()
}

static URL: LazyLock<Regex> = LazyLock::new(|| Regex::new(r#"(?i)https://[^\s<>"']+"#).unwrap());
static CREDITS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)libraries|library|credits|third.party|powered by|thanks|библиотек|благодар")
        .unwrap()
});
static SOURCE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)source|github|code|android|download|исход|скачать").unwrap());

fn urls(s: &str) -> impl Iterator<Item = &str> {
    URL.find_iter(s).map(|m| {
        m.as_str()
            .trim_end_matches(['.', ',', ';', ':', '!', '?', ')', '。'])
    })
}
fn repo(url: &str) -> Option<String> {
    if url.starts_with("https://github.com/") {
        repository("github", url)
    } else {
        None
    }
}
fn direct(url: &str) -> bool {
    project_path(url, "github.com").is_some_and(|p| p.to_ascii_lowercase().ends_with(".apk"))
}
fn unique(repos: impl Iterator<Item = String>, limit: usize) -> Vec<String> {
    let mut seen = HashSet::new();
    repos
        .filter(|repo| seen.insert(repo.to_ascii_lowercase()))
        .take(limit)
        .collect()
}

#[pyfunction]
fn src_description(lines: Vec<(String, String)>, limit: usize) -> Vec<String> {
    unique(
        lines
            .iter()
            .filter(|(raw, _)| !CREDITS.is_match(raw))
            .flat_map(|(_, text)| urls(text))
            .filter_map(repo),
        limit,
    )
}

#[pyfunction]
fn src_author_links(page: &str, links: Vec<(String, String)>, limit: usize) -> Vec<String> {
    // Scripts only count when they point to an APK, never a library project.
    let direct_urls = urls(page).filter(|url| direct(url)).filter_map(repo);
    let labeled = |want_apk: bool| {
        links.iter().filter_map(move |(url, label)| {
            if CREDITS.is_match(label)
                || direct(url) != want_apk
                || !want_apk && !SOURCE.is_match(label)
            {
                return None;
            }
            repo(url)
        })
    };
    unique(
        direct_urls.chain(labeled(true)).chain(labeled(false)),
        limit,
    )
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(src_order, m)?)?;
    m.add_function(wrap_pyfunction!(src_packages, m)?)?;
    m.add_function(wrap_pyfunction!(src_search_error, m)?)?;
    m.add_function(wrap_pyfunction!(src_description, m)?)?;
    m.add_function(wrap_pyfunction!(src_author_links, m)?)?;
    Ok(())
}
