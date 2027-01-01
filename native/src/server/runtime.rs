use pyo3::{
    prelude::*,
    types::{PyBytes, PyDict},
};
use std::{io, path::PathBuf};
use subtle::ConstantTimeEq;

#[pyfunction]
fn cli_error(args: &Bound<'_, PyAny>) -> PyResult<Option<&'static str>> {
    match args.getattr("cmd")?.extract::<String>()?.as_str() {
        "backup" => {
            let keep = args.getattr("keep")?;
            if !keep.is_none() && keep.lt(1)? {
                return Ok(Some("--keep — от 1"));
            }
            if args.getattr("daily")?.is_truthy()? && args.getattr("age_recipients")?.is_truthy()? {
                return Ok(Some("--age-recipients применяется только с --out"));
            }
        }
        "rotate-token" => {
            let user = args.getattr("user_id")?;
            let android = args.getattr("android")?.is_truthy()?;
            if android && !args.getattr("email")?.is_truthy()? && !user.is_truthy()? {
                return Ok(Some("--android — только с --email или --user-id"));
            }
            if !user.is_none() && (user.lt(1)? || !android) {
                return Ok(Some(
                    "--user-id — положительный номер участника, только с --android",
                ));
            }
        }
        _ => {}
    }
    Ok(None)
}

#[pyfunction]
fn write_stamp(
    py: Python<'_>,
    stamp: PathBuf,
    now: &str,
    replace: &Bound<'_, PyAny>,
) -> PyResult<()> {
    let tmp = stamp.with_extension("tmp");
    let write = py.detach(|| -> io::Result<()> {
        if let Some(dir) = stamp.parent() {
            std::fs::create_dir_all(dir)?;
        }
        std::fs::write(&tmp, format!("{now}\n"))
    });
    let result = write
        .map_err(PyErr::from)
        .and_then(|_| replace.call1((&tmp, stamp)).map(|_| ()));
    if result.is_err() {
        let _ = std::fs::remove_file(tmp);
    }
    result
}

#[pyfunction]
fn purge_logins<'py>(
    pending: &Bound<'py, PyDict>,
    finishing: &Bound<'py, PyDict>,
    now: f64,
) -> PyResult<Vec<(String, Bound<'py, PyAny>)>> {
    let expired = |entries: &Bound<'py, PyDict>| -> PyResult<Vec<(String, Bound<'py, PyAny>)>> {
        let mut dead = Vec::new();
        for (key, value) in entries.iter() {
            if value.getattr("expires")?.le(now)? {
                dead.push((key.extract::<String>()?, value));
            }
        }
        for (key, _) in &dead {
            entries.del_item(key)?;
        }
        Ok(dead)
    };
    let dead = expired(pending)?;
    expired(finishing)?;
    Ok(dead)
}

#[pyfunction]
fn begin_login<'py>(
    pending: &Bound<'py, PyDict>,
    running: &Bound<'py, PyDict>,
    email: &str,
    password: &str,
    limit: usize,
    make: &Bound<'py, PyAny>,
) -> PyResult<(&'static str, Option<Bound<'py, PyAny>>)> {
    if let Some(other) = running.get_item(email)? {
        let value = other.getattr("password")?;
        let previous = value.extract::<&str>()?;
        let same = bool::from(password.as_bytes().ct_eq(previous.as_bytes()));
        return Ok((if same { "join" } else { "conflict" }, Some(other)));
    }
    if pending.len() + running.len() >= limit {
        return Ok(("full", None));
    }
    let mine = make.call1((password,))?;
    running.set_item(email, &mine)?;
    Ok(("start", Some(mine)))
}

#[pyfunction]
fn login_rejection(code: &str, message: &str, secrets: Vec<String>) -> (String, String) {
    let mut kind = code;
    let mut text = message;
    for secret in secrets.iter().filter(|s| !s.is_empty()) {
        if kind == secret {
            kind = "error";
        }
        if text.contains(secret) {
            text = "Apple отклонила вход";
        }
    }
    (kind.to_owned(), text.to_owned())
}

#[pyfunction]
fn request_kind(path: &str, types: Vec<String>) -> &'static str {
    let parts = path
        .strip_prefix("/android/")
        .map(|s| s.strip_prefix("public/").unwrap_or(s));
    if let Some(p) = parts {
        let mut pieces = p.split('/');
        match (
            pieces.next(),
            pieces.next(),
            pieces.next(),
            pieces.next(),
            pieces.next(),
        ) {
            (Some("uploads"), Some(id), Some("parts"), Some(index), None)
                if !id.is_empty() && !index.is_empty() =>
            {
                return "part";
            }
            (Some("add"), Some("upload"), None, None, None) => return "file",
            (Some("apps"), Some(pkg), Some("upload"), None, None) if !pkg.is_empty() => {
                return "file";
            }
            _ => {}
        }
    }
    if types.iter().any(|t| {
        t.trim_start()
            .to_ascii_lowercase()
            .starts_with("multipart/")
    }) {
        let forum = path
            .strip_prefix("/fourpda/")
            .and_then(|p| p.strip_suffix("/import"))
            .is_some_and(|id| !id.is_empty() && !id.contains('/'));
        if !forum {
            return "forbidden";
        }
    }
    "form"
}

#[pyfunction]
fn same_origin(
    fetch_site: Option<&str>,
    origin: Option<&str>,
    site: &Bound<'_, PyAny>,
    parse: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    if !matches!(fetch_site, None | Some("same-origin" | "none")) {
        return Ok(false);
    }
    match origin {
        None => Ok(true),
        Some("null") if fetch_site == Some("same-origin") => Ok(true),
        Some(url) => parse.call1((url,))?.eq(site),
    }
}

#[pyclass]
struct RequestBody {
    limit: usize,
    data: Vec<u8>,
}

#[pymethods]
impl RequestBody {
    #[new]
    fn new(limit: usize) -> Self {
        Self {
            limit,
            data: Vec::new(),
        }
    }
    fn append(&mut self, chunk: &[u8]) -> bool {
        if chunk.len() > self.limit - self.data.len() {
            return false;
        }
        self.data.extend_from_slice(chunk);
        true
    }
    fn finish<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.data)
    }
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<RequestBody>()?;
    m.add_function(wrap_pyfunction!(cli_error, m)?)?;
    m.add_function(wrap_pyfunction!(write_stamp, m)?)?;
    m.add_function(wrap_pyfunction!(purge_logins, m)?)?;
    m.add_function(wrap_pyfunction!(begin_login, m)?)?;
    m.add_function(wrap_pyfunction!(login_rejection, m)?)?;
    m.add_function(wrap_pyfunction!(request_kind, m)?)?;
    m.add_function(wrap_pyfunction!(same_origin, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn gate_and_stream_limits() {
        let post = vec![" Multipart/form-data".to_owned()];
        assert_eq!(
            request_kind("/android/public/uploads/u/parts/3", post.clone()),
            "part"
        );
        assert_eq!(
            request_kind("/android/apps/name/upload", post.clone()),
            "file"
        );
        assert_eq!(
            request_kind("/android/apps//upload", post.clone()),
            "forbidden"
        );
        assert_eq!(request_kind("/fourpda/42/import", post), "form");
        let mut buffer = RequestBody::new(4);
        assert!(buffer.append(b"12"));
        assert!(buffer.append(b"34"));
        assert!(!buffer.append(b"5"));
    }
}
