//! 4PDA response decoding, durable reference normalization and session validation.
//! Never include response data, an attachment token or a cookie in an error.
use super::links::unquote;
use encoding_rs::WINDOWS_1251;
use percent_encoding::{NON_ALPHANUMERIC, utf8_percent_encode};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyList};
use regex::Regex;
use serde_json::Value;
use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;
use url::form_urlencoded;

const FORUM: &str = "https://4pda.to/forum/index.php";
static APK: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)^/forum/dl/post/[1-9][0-9]{0,11}/[^/]+\.apk$").unwrap());
static DECIMAL: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\d+$").unwrap());

#[pyfunction]
fn src_forum_decode(body: &[u8], content_type: &str) -> String {
    let prefix = &body[..body.len().min(2000)];
    if content_type.to_ascii_lowercase().contains("utf-8")
        || prefix
            .to_ascii_lowercase()
            .windows(15)
            .any(|s| s == b"charset=\"utf-8\"")
    {
        String::from_utf8_lossy(body).into_owned()
    } else {
        WINDOWS_1251
            .decode_without_bom_handling(body)
            .0
            .replace('\u{98}', "\u{fffd}")
    }
}

fn args(query: &str) -> HashMap<String, Vec<String>> {
    let mut result = HashMap::<_, Vec<_>>::new();
    for (key, value) in form_urlencoded::parse(query.as_bytes()) {
        if !value.is_empty() {
            result
                .entry(key.into_owned())
                .or_default()
                .push(value.into_owned());
        }
    }
    result
}

#[pyfunction]
fn src_forum_topic(path: &str, query: &str) -> Option<String> {
    if path != "/forum/index.php" {
        return None;
    }
    let q = args(query);
    let num = |key: &str, n: usize| {
        q.get(key)?
            .first()
            .filter(|s| s.chars().count() <= n && DECIMAL.is_match(s))
    };
    let mut params = form_urlencoded::Serializer::new(String::new());
    params.append_pair("showtopic", num("showtopic", 12)?);
    if let Some(post) = num("p", 12).filter(|_| q.get("view").is_some_and(|v| v == &["findpost"])) {
        params
            .append_pair("view", "findpost")
            .append_pair("p", post);
    } else if let Some(st) = num("st", 10) {
        params.append_pair("st", st);
    }
    Some(format!("{FORUM}?{}", params.finish()))
}

#[pyfunction]
fn src_forum_file(path: &str, query: &str, fragment: &str) -> Option<String> {
    if !query.is_empty() || !fragment.is_empty() || !APK.is_match(path) {
        return None;
    }
    let filename = unquote(path.rsplit('/').next()?);
    if filename.bytes().any(|b| b < 32 || b == b'/' || b == b'\\') {
        return None;
    }
    const SAFE: &percent_encoding::AsciiSet = &NON_ALPHANUMERIC
        .remove(b'/')
        .remove(b'%')
        .remove(b':')
        .remove(b'+')
        .remove(b'-')
        .remove(b'.')
        .remove(b'_')
        .remove(b'~')
        .remove(b'(')
        .remove(b')');
    Some(format!(
        "https://4pda.to{}",
        utf8_percent_encode(path, SAFE)
    ))
}

#[pyfunction]
fn src_forum_target(path: &str, query: &str, attachment: &str) -> bool {
    if path != "/forum/index.php" {
        return false;
    }
    let q = args(query);
    q.get("act").is_some_and(|v| v == &["attach"])
        && q.contains_key("dlsess")
        && q.get("id").is_some_and(|v| v == &[attachment])
}

#[pyfunction]
fn src_forum_identity(links: &Bound<'_, PyAny>) -> PyResult<Option<String>> {
    let mut name = String::new();
    for link in links.try_iter()? {
        let link = link?;
        let url: String = link.getattr("url")?.extract()?;
        if url.contains("showuser=") {
            name = link.getattr("name")?.extract()?;
        }
        if url.contains("action=logout") {
            return Ok(Some(if name.is_empty() { "4PDA".into() } else { name }));
        }
    }
    Ok(None)
}

type Session<'py> = (String, String, Bound<'py, PyDict>);
#[pyfunction]
fn src_forum_session<'py>(
    py: Python<'py>,
    raw: &[u8],
    allowed: HashSet<String>,
) -> PyResult<Session<'py>> {
    let bad = || PyValueError::new_err("4PDA");
    let data: Value = serde_json::from_slice(raw).map_err(|_| bad())?;
    let ua = data["user_agent"].as_str().ok_or_else(bad)?;
    if !(1..=512).contains(&ua.len()) || !ua.is_ascii() || ua.bytes().any(|c| c < 32) {
        return Err(bad());
    }
    let clean = PyDict::new(py);
    let cookies = data["cookies"].as_object().ok_or_else(bad)?;
    for (k, v) in cookies {
        if !allowed.contains(k) {
            continue;
        }
        let value = v.as_str().ok_or_else(bad)?;
        if !(1..=8192).contains(&value.len())
            || value
                .bytes()
                .any(|c| !(0x21..=0x7e).contains(&c) || c == b';')
        {
            return Err(bad());
        }
        if k == "member_id" && !value.bytes().all(|c| c.is_ascii_digit()) {
            return Err(bad());
        }
        clean.set_item(k, value)?;
    }
    if !clean.contains("member_id")? || !clean.contains("pass_hash")? {
        return Err(bad());
    }
    let name = data
        .get("name")
        .and_then(Value::as_str)
        .unwrap_or("4PDA")
        .chars()
        .take(100)
        .collect();
    Ok((name, ua.into(), clean))
}

#[pyfunction(signature=(scheme, host, port, resource))]
fn src_browser_route(scheme: &str, host: &str, port: Option<u16>, resource: &str) -> bool {
    scheme == "https"
        && matches!(port, None | Some(443))
        && (matches!(host, "4pda.to" | "challenges.cloudflare.com") || host.ends_with(".4pda.to"))
        && !matches!(resource, "media" | "websocket")
}

#[derive(FromPyObject)]
#[pyo3(from_item_all)]
struct Viewport {
    width: f64,
    height: f64,
}

#[derive(FromPyObject)]
#[pyo3(from_item_all)]
struct Visual {
    width: f64,
    height: f64,
    left: f64,
    top: f64,
    dpr: f64,
}

#[pyfunction]
fn src_browser_click(x: f64, y: f64, size: Viewport, visual: Visual) -> Option<(f64, f64)> {
    let w = size.width * visual.dpr;
    let h = size.height * visual.dpr;
    if !(0.0..w).contains(&x) || !(0.0..h).contains(&y) {
        return None;
    }
    Some((
        visual.left + x * visual.width / w,
        visual.top + y * visual.height / h,
    ))
}

#[pyfunction]
fn src_browser_input(action: &str, data: &Bound<'_, PyDict>) -> PyResult<(String, i32)> {
    match action {
        "text" => {
            let text: String = match data.get_item("text")? {
                Some(v) => v.str()?.extract()?,
                None => String::new(),
            };
            if text.chars().count() > 256 {
                return Err(PyValueError::new_err("Слишком длинный ввод"));
            }
            Ok((text, 0))
        }
        "key" => {
            let key: String = data
                .get_item("key")?
                .and_then(|v| v.extract().ok())
                .unwrap_or_default();
            if !matches!(
                key.as_str(),
                "Enter"
                    | "Tab"
                    | "Shift+Tab"
                    | "Backspace"
                    | "Delete"
                    | "ArrowLeft"
                    | "ArrowRight"
                    | "ArrowUp"
                    | "ArrowDown"
                    | "Control+A"
            ) {
                return Err(PyValueError::new_err("Неизвестная клавиша"));
            }
            Ok((key, 0))
        }
        "scroll" => {
            let delta = match data.get_item("delta")? {
                Some(v) => {
                    let n = data
                        .py()
                        .get_type::<PyInt>()
                        .call1((v,))
                        .map_err(|_| PyValueError::new_err("Некорректная прокрутка"))?;
                    if n.gt(700)? {
                        700
                    } else if n.lt(-700)? {
                        -700
                    } else {
                        n.extract()?
                    }
                }
                None => 0,
            };
            Ok((String::new(), delta))
        }
        _ => Err(PyValueError::new_err("Неизвестное действие")),
    }
}

// The browser already scopes its cookie jar to the configured forum origin.
// Imported lists must prove the domain of every row before we use any value.
#[pyfunction(signature=(rows, browser_names=None))]
fn src_forum_cookies<'py>(
    rows: &Bound<'py, PyList>,
    browser_names: Option<HashSet<String>>,
) -> PyResult<Option<Bound<'py, PyDict>>> {
    if browser_names.is_none() {
        for item in rows {
            let Ok(cookie) = item.cast::<PyDict>() else {
                return Ok(None);
            };
            let domain: Option<String> = cookie.get_item("domain")?.and_then(|v| v.extract().ok());
            if !domain.is_some_and(|s| s.trim_start_matches('.') == "4pda.to") {
                return Ok(None);
            }
        }
    }
    let clean = PyDict::new(rows.py());
    for item in rows {
        let name = item.get_item("name")?;
        if browser_names
            .as_ref()
            .is_some_and(|allowed| !name.extract::<String>().is_ok_and(|s| allowed.contains(&s)))
        {
            continue;
        }
        clean.set_item(name, item.get_item("value")?)?;
    }
    Ok(Some(clean))
}

fn topic_id(url: &str) -> Option<&str> {
    url.split_once("?showtopic=")?.1.split('&').next()
}
fn attachment(url: &str) -> Option<u64> {
    url.strip_prefix("https://4pda.to/")?
        .split('/')
        .nth(3)?
        .parse()
        .ok()
}

#[pyfunction]
fn src_forum_marks(
    topic: &str,
    stored: Vec<(String, String)>,
    files: Vec<String>,
) -> HashMap<String, &'static str> {
    let current = topic_id(topic);
    let chosen: HashSet<_> = stored
        .into_iter()
        .filter(|(_, page)| current.is_some() && topic_id(page) == current)
        .map(|(url, _)| url)
        .collect();
    let Some(latest) = chosen.iter().filter_map(|s| attachment(s)).max() else {
        return HashMap::new();
    };
    files
        .into_iter()
        .filter_map(|url| {
            if chosen.contains(&url) {
                Some((url, "на полке"))
            } else if attachment(&url).is_some_and(|id| id > latest) {
                Some((url, "новее выбранного"))
            } else {
                None
            }
        })
        .collect()
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(src_browser_route, m)?)?;
    m.add_function(wrap_pyfunction!(src_browser_click, m)?)?;
    m.add_function(wrap_pyfunction!(src_browser_input, m)?)?;
    m.add_function(wrap_pyfunction!(src_forum_cookies, m)?)?;
    m.add_function(wrap_pyfunction!(src_forum_marks, m)?)?;
    m.add_function(wrap_pyfunction!(src_forum_decode, m)?)?;
    m.add_function(wrap_pyfunction!(src_forum_topic, m)?)?;
    m.add_function(wrap_pyfunction!(src_forum_file, m)?)?;
    m.add_function(wrap_pyfunction!(src_forum_target, m)?)?;
    m.add_function(wrap_pyfunction!(src_forum_identity, m)?)?;
    m.add_function(wrap_pyfunction!(src_forum_session, m)?)?;
    Ok(())
}
