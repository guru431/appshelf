use pyo3::{prelude::*, types::PyDict};
use regex::Regex;
use std::collections::HashMap;
use std::sync::LazyLock;

#[pyfunction]
fn public_upload(path: &str) -> bool {
    path.starts_with("/android/public/uploads")
        || (path.starts_with("/android/public/") && path.ends_with("/upload"))
}

#[pyfunction]
fn mutation_kind(path: &str) -> &'static str {
    if matches!(path, "/" | "/api/status" | "/history" | "/blocked")
        || ["/apps/", "/history/", "/blocked/"]
            .iter()
            .any(|p| path.starts_with(p))
    {
        "account"
    } else if matches!(
        path,
        "/api/android/status"
            | "/android"
            | "/android/public"
            | "/android/public/add"
            | "/android/public/add/from-shelf"
    ) || public_upload(path)
        || path.starts_with("/android/") && !path.starts_with("/android/public")
    {
        "person"
    } else {
        ""
    }
}

#[pyfunction]
fn mutation_url(
    url: &str,
    path: &str,
    account: Option<i64>,
    person: Option<i64>,
    owner: Option<i64>,
) -> String {
    let kind = mutation_kind(path);
    let id = match kind {
        "account" => account,
        "person" if path == "/android/public/add/from-shelf" || public_upload(path) => owner,
        "person" => person,
        _ => None,
    };
    match id {
        Some(id) => format!(
            "{url}{}{kind}={id}",
            if url.contains('?') { '&' } else { '?' }
        ),
        None => url.to_owned(),
    }
}

#[pyfunction]
fn shelf_target(values: Vec<String>, ids: Vec<i64>) -> (u16, usize) {
    let [value] = values.as_slice() else {
        return (409, 0);
    };
    if !(1..=19).contains(&value.len()) || !value.bytes().all(|b| b.is_ascii_digit()) {
        return (409, 0);
    }
    value
        .parse::<i64>()
        .ok()
        .and_then(|id| ids.iter().position(|&n| n == id))
        .map_or((403, 0), |i| (200, i))
}

#[pyfunction]
fn browser_shelves(
    users: Vec<i64>,
    accounts: Vec<(i64, i64)>,
    want: &str,
    whom: &str,
) -> (usize, Option<usize>, usize) {
    let index = accounts
        .iter()
        .position(|(id, _)| id.to_string() == want)
        .or_else(|| (!accounts.is_empty()).then_some(0));
    let holder = index.and_then(|i| users.iter().position(|&uid| uid == accounts[i].1));
    let who = users
        .iter()
        .position(|uid| uid.to_string() == whom)
        .or(holder)
        .unwrap_or(0);
    (holder.unwrap_or(who), index, who)
}

#[pyfunction]
fn labels(users: Vec<(i64, String)>) -> HashMap<i64, String> {
    let mut frequency = HashMap::new();
    for (_, name) in &users {
        *frequency.entry(name.as_str()).or_insert(0) += 1;
    }
    users
        .iter()
        .map(|(id, name)| {
            (
                *id,
                if frequency[name.as_str()] > 1 {
                    format!("№{id} · {name}")
                } else {
                    name.clone()
                },
            )
        })
        .collect()
}

#[pyfunction]
fn safe_next(target: &str) -> &str {
    if !target.starts_with('/')
        || target.starts_with("//")
        || target.bytes().any(|c| c == b'\\' || c.is_ascii_control())
    {
        "/"
    } else {
        target
    }
}

fn device(ua: &str) -> &'static str {
    if ua.contains("Android") {
        "android"
    } else if ["iPhone", "iPad", "iPod"].iter().any(|s| ua.contains(s)) {
        "apple"
    } else {
        "desktop"
    }
}

#[pyfunction]
fn section(ua: &str, cookie: Option<&str>, explicit: Option<&str>) -> &'static str {
    match explicit {
        Some("android") => "android",
        Some("apple") => "apple",
        _ => match device(ua) {
            "desktop" => {
                if cookie == Some("android") {
                    "android"
                } else {
                    "apple"
                }
            }
            other => other,
        },
    }
}

#[pyfunction]
fn page_device(
    ua: &str,
    nav: &str,
    section: &str,
    other: Vec<String>,
) -> (String, &'static str, bool) {
    let os = if nav.starts_with("a_") {
        "android"
    } else if matches!(nav, "catalog" | "history" | "blocked") {
        "apple"
    } else {
        section
    };
    let d = device(ua);
    (
        os.to_owned(),
        d,
        d == "apple" && other.iter().any(|s| ua.contains(s)),
    )
}

#[pyfunction]
fn parse_app_id(text: &str) -> Option<u64> {
    static RE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"^(?:id)?([0-9]{5,12})$|/id([0-9]{5,12})(?:[/?#]|$)").unwrap()
    });
    let captures = RE.captures(text.trim())?;
    captures
        .get(1)
        .or_else(|| captures.get(2))?
        .as_str()
        .parse()
        .ok()
}

#[pyfunction]
fn filter_shelf<'py>(
    apps: Vec<Bound<'py, PyAny>>,
    fresh: &Bound<'py, PyAny>,
    android: bool,
    needle: &str,
    source: &str,
    mode: &str,
    exact: Option<i64>,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let mut result = Vec::new();
    for app in apps {
        let key = app.getattr(if android { "package" } else { "app_id" })?;
        if let Some(id) = exact.filter(|&v| v != 0) {
            if key.extract::<i64>()? != id {
                continue;
            }
        } else if !needle.is_empty() {
            let name = app.getattr("name")?.extract::<String>()?;
            let mut query = format!("{name} {}", key.str()?);
            if !android {
                query.push(' ');
                query.push_str(&app.getattr("bundle_id")?.extract::<String>()?);
            }
            if !fold(app.py(), &query)?.contains(needle) {
                continue;
            }
        }
        if !source.is_empty() && !app.getattr("source")?.eq(source)? {
            continue;
        }
        let keep = match mode {
            "recent" => fresh.contains(&key)?,
            "errors" => {
                matches!(
                    app.getattr("status")?.extract::<String>()?.as_str(),
                    "error" | "nolicense"
                ) || app.getattr("check_result")?.eq("error")?
            }
            "active" => matches!(
                app.getattr("status")?.extract::<String>()?.as_str(),
                "queued" | "downloading"
            ),
            "pending" => app.getattr("pending")?.is_truthy()?,
            _ => true,
        };
        if keep {
            result.push(app);
        }
    }
    Ok(result)
}

// Use the interpreter's Unicode tables for exact agreement with casefold in the catalog.
fn fold(py: Python<'_>, text: &str) -> PyResult<String> {
    if text.is_ascii() {
        Ok(text.to_ascii_lowercase())
    } else {
        pyo3::types::PyString::new(py, text)
            .call_method0("casefold")?
            .extract()
    }
}

#[derive(Eq, PartialEq, Ord, PartialOrd)]
enum Component {
    Number(usize, String),
    Text(String),
}

fn version_parts(v: &str) -> Vec<Component> {
    v.split(['.', '-', '_', ' '])
        .filter(|p| !p.is_empty())
        .map(|p| {
            if p.bytes().all(|b| b.is_ascii_digit()) {
                let significant = p.trim_start_matches('0');
                Component::Number(significant.len(), significant.to_owned())
            } else {
                Component::Text(p.to_owned())
            }
        })
        .collect()
}

#[pyfunction]
fn history<'py>(
    rows: Vec<Bound<'py, PyAny>>,
    needle: &str,
    aliases: &Bound<'py, PyDict>,
    sort: &str,
    descending: bool,
    exact: Option<i64>,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let mut keys = Vec::with_capacity(rows.len());
    for row in rows {
        let id = row.get_item("app_id")?.extract::<i64>()?;
        let name = row
            .get_item("name")?
            .call_method0("casefold")?
            .extract::<String>()?;
        if let Some(id_filter) = exact.filter(|&a| a != 0) {
            if id_filter != id {
                continue;
            }
        } else if !needle.is_empty()
            && !name.contains(needle)
            && !row
                .get_item("bundle_id")?
                .call_method0("casefold")?
                .contains(needle)?
            && !aliases
                .get_item(id)?
                .map(|s| s.contains(needle))
                .transpose()?
                .unwrap_or(false)
        {
            continue;
        }
        let primary = match sort {
            "version" => version_parts(&row.get_item("version")?.extract::<String>()?),
            "date" => vec![Component::Text(row.get_item("purchase_date")?.extract()?)],
            "bundle" => vec![Component::Text(
                row.get_item("bundle_id")?
                    .call_method0("casefold")?
                    .extract()?,
            )],
            "status" => vec![Component::Number(
                row.get_item("published")?.is_truthy()? as usize,
                String::new(),
            )],
            _ => vec![Component::Text(name.clone())],
        };
        keys.push((primary, name, row));
    }
    keys.sort_by(|a, b| {
        let order = if descending {
            b.0.cmp(&a.0)
        } else {
            a.0.cmp(&b.0)
        };
        order.then_with(|| a.1.cmp(&b.1))
    });
    Ok(keys.into_iter().map(|(_, _, row)| row).collect())
}

type BlockedPage<'py> = (Vec<Bound<'py, PyAny>>, HashMap<String, usize>, String);

#[pyfunction]
fn blocked<'py>(
    items: Vec<Bound<'py, PyAny>>,
    requested: &str,
    needle: &str,
    exact: Option<i64>,
) -> PyResult<BlockedPage<'py>> {
    let mut counts: HashMap<_, _> = ["owned", "failed", "unknown", "missing"]
        .iter()
        .map(|s| (s.to_string(), 0))
        .collect();
    let mut keys = Vec::new();
    for item in items {
        let status = item.get_item("status")?.extract::<String>()?;
        *counts.entry(status.clone()).or_default() += 1;
        let name = item
            .get_item("name")?
            .call_method0("casefold")?
            .extract::<String>()?;
        if let Some(id) = exact.filter(|&n| n != 0) {
            if !item.get_item("id")?.eq(id)? {
                continue;
            }
        } else if !needle.is_empty()
            && !name.contains(needle)
            && !item
                .get_item("catalog_name")?
                .call_method0("casefold")?
                .contains(needle)?
            && !item.get_item("aliases")?.contains(needle)?
        {
            continue;
        }
        let rank = match status.as_str() {
            "owned" => 0,
            "missing" => 2,
            _ => 1,
        };
        keys.push((rank, name, status, item));
    }
    let shown = if requested == "all" || counts.contains_key(requested) {
        requested
    } else if counts["owned"] > 0 {
        "owned"
    } else {
        "all"
    };
    keys.retain(|(_, _, s, _)| shown == "all" || s == shown);
    keys.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
    Ok((
        keys.into_iter().map(|(_, _, _, row)| row).collect(),
        counts,
        shown.to_owned(),
    ))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(public_upload, m)?)?;
    m.add_function(wrap_pyfunction!(mutation_kind, m)?)?;
    m.add_function(wrap_pyfunction!(mutation_url, m)?)?;
    m.add_function(wrap_pyfunction!(shelf_target, m)?)?;
    m.add_function(wrap_pyfunction!(browser_shelves, m)?)?;
    m.add_function(wrap_pyfunction!(labels, m)?)?;
    m.add_function(wrap_pyfunction!(safe_next, m)?)?;
    m.add_function(wrap_pyfunction!(section, m)?)?;
    m.add_function(wrap_pyfunction!(page_device, m)?)?;
    m.add_function(wrap_pyfunction!(parse_app_id, m)?)?;
    m.add_function(wrap_pyfunction!(filter_shelf, m)?)?;
    m.add_function(wrap_pyfunction!(history, m)?)?;
    m.add_function(wrap_pyfunction!(blocked, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn shelf_access() {
        assert_eq!(mutation_kind("/android/public/uploads/abc"), "person");
        assert_eq!(mutation_kind("/android/public/pin"), "");
        assert_eq!(shelf_target(vec!["1".into(), "1".into()], vec![1]).0, 409);
        assert_eq!(
            shelf_target(vec!["9999999999999999999".into()], vec![1]).0,
            403
        );
        assert_eq!(safe_next("/\t/elsewhere"), "/");
        assert!(version_parts("10.0") > version_parts("2.09"));
    }
}
