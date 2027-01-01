use pyo3::{exceptions::PyValueError, prelude::*, types::PyDict};

#[pyfunction]
fn validate_config(
    env: &Bound<'_, PyAny>,
    default_keep: u32,
) -> PyResult<(String, String, String, String, String, u32)> {
    let read = |name: &str| env.call_method1("get", (name, ""))?.extract::<String>();
    let token = read("PUB_TOKEN")?;
    if token.len() != 32
        || !token
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(PyValueError::new_err(
            "PUB_TOKEN в appshelf.env — 32 символа 0-9a-f",
        ));
    }
    let base = read("APPSHELF_PUBLIC_BASE")?;
    if !base.starts_with("https://") && !base.starts_with("http://") {
        return Err(PyValueError::new_err(
            "APPSHELF_PUBLIC_BASE в appshelf.env — адрес сайта, например https://apps.example.com",
        ));
    }
    let plain = read("APPSHELF_BACKUP_DIR")?.trim().to_owned();
    let encrypted = read("APPSHELF_BACKUP_AGE_DIR")?.trim().to_owned();
    let recipients = read("APPSHELF_BACKUP_AGE_RECIPIENTS")?.trim().to_owned();
    if !plain.is_empty() && !encrypted.is_empty() {
        return Err(PyValueError::new_err(
            "задайте только один из APPSHELF_BACKUP_DIR и APPSHELF_BACKUP_AGE_DIR",
        ));
    }
    if encrypted.is_empty() != recipients.is_empty() {
        return Err(PyValueError::new_err(
            "APPSHELF_BACKUP_AGE_DIR и APPSHELF_BACKUP_AGE_RECIPIENTS задаются вместе",
        ));
    }
    let raw = read("APPSHELF_BACKUP_KEEP")?;
    let keep = raw.trim();
    let n = if keep.is_empty() {
        default_keep
    } else if keep.len() <= 9 && keep.bytes().all(|b| b.is_ascii_digit()) {
        keep.parse::<u32>().unwrap_or_default()
    } else {
        0
    };
    if n == 0 {
        return Err(PyValueError::new_err(
            "APPSHELF_BACKUP_KEEP — положительное целое число до 9 цифр",
        ));
    }
    Ok((token, base, plain, encrypted, recipients, n))
}

#[pyfunction]
fn appgallery_host(text: &str) -> PyResult<String> {
    let host = text.trim().to_lowercase();
    if !host.is_empty()
        && (!host.contains('.')
            || !host.split('.').all(|label| {
                !label.is_empty()
                    && label
                        .bytes()
                        .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
            }))
    {
        return Err(PyValueError::new_err(format!(
            "APPSHELF_APPGALLERY_HOST в appshelf.env — только имя хоста, без https:// и пути: «{host}»"
        )));
    }
    Ok(host)
}

#[pyfunction]
fn proxies<'py>(py: Python<'py>, text: &str) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    let split = py.import("urllib.parse")?.getattr("urlsplit")?;
    for item in text.split_whitespace() {
        let (name, url) = item.split_once('=').unwrap_or((item, ""));
        if !(1..=32).contains(&name.len())
            || !name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
            || out.contains(name)?
        {
            return Err(PyValueError::new_err(
                "APPSHELF_PROXIES в appshelf.env — «имя=url» через пробел, имена разные",
            ));
        }
        let valid = || -> PyResult<bool> {
            let u = split.call1((url,))?;
            Ok(matches!(
                u.getattr("scheme")?.extract::<String>()?.as_str(),
                "http" | "socks5h"
            ) && u.getattr("hostname")?.is_truthy()?
                && !u.getattr("port")?.is_none())
        };
        if !valid().unwrap_or(false) {
            return Err(PyValueError::new_err(format!(
                "APPSHELF_PROXIES в appshelf.env: у «{name}» нужен http://хост:порт или socks5h://хост:порт"
            )));
        }
        out.set_item(name, url)?;
    }
    Ok(out)
}

fn tail(text: &str) -> String {
    let lines = text
        .lines()
        .filter(|s| !s.trim().is_empty() && !s.starts_with("PROGRESS:"))
        .collect::<Vec<_>>()
        .join("\n");
    let start = lines.char_indices().rev().nth(499).map_or(0, |(i, _)| i);
    lines[start..].to_owned()
}

#[pyfunction]
fn ipatool_output<'py>(
    py: Python<'py>,
    code: i64,
    out: &str,
    err: &str,
) -> PyResult<(Option<Bound<'py, PyAny>>, String, String)> {
    let parse = py.import("json")?.getattr("loads")?;
    let mut response = None;
    for line in out
        .lines()
        .rev()
        .map(str::trim)
        .filter(|l| l.starts_with(['[', '{']))
    {
        match parse.call1((line,)) {
            Ok(data) => {
                response = Some(data);
                break;
            }
            Err(e) if e.is_instance_of::<PyValueError>(py) => continue,
            Err(e) => return Err(e),
        }
    }
    if code == 0 {
        return if response.is_some() {
            Ok((response, String::new(), String::new()))
        } else {
            Ok((
                None,
                "bad_output".into(),
                format!("ipatool не вернул JSON: {}", tail(&format!("{out}{err}"))),
            ))
        };
    }
    let mut error = "error".to_string();
    let mut message = String::new();
    if let Some(data) = response
        && let Ok(dict) = data.cast::<PyDict>()
    {
        if let Some(v) = dict.get_item("error")? {
            error = v.str()?.to_string();
        }
        if let Some(v) = dict.get_item("message")? {
            message = v.str()?.to_string();
        }
    }
    if error == "error" && message == "account is disabled" {
        error = "account_disabled".into();
    }
    if error.is_empty() {
        error = "error".into();
    }
    if message.is_empty() {
        message = tail(err);
    }
    if message.is_empty() {
        message = format!("код выхода {code}");
    }
    Ok((None, error, message))
}

#[pyfunction]
fn login_log(step: i64, error: &str, message: &str, known: &Bound<'_, PyDict>) -> PyResult<String> {
    static STATUS: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
        regex::Regex::new(r"\b(?:HTTP |status=)([1-5][0-9]{2})\b").unwrap()
    });
    let code = if known.contains(error)? {
        error
    } else {
        "error"
    };
    let http = STATUS
        .captures(message)
        .and_then(|c| c.get(1))
        .map_or("unknown", |m| m.as_str());
    Ok(format!(
        "appshelf: Apple login step={step} error={code} http={http}"
    ))
}

#[pyfunction]
fn apple_intent(
    c: &Bound<'_, PyAny>,
    people: &Bound<'_, PyAny>,
    email: &str,
    user: Option<i64>,
    cookie: &str,
    owner: &str,
) -> PyResult<(&'static str, Option<i64>)> {
    let account = people.call_method1("account_by_email", (c, email))?;
    if !account.is_none() {
        return Ok(("known", Some(account.getattr("id")?.extract()?)));
    }
    if user.is_some() {
        return Ok(("add", user));
    }
    let invite = people.call_method1("active_invite", (c, cookie))?;
    if !invite.is_none() {
        return Ok(("invite", Some(invite.get_item("id")?.extract()?)));
    }
    if !owner.is_empty()
        && email == owner
        && !people.call_method1("owner_exists", (c,))?.is_truthy()?
    {
        return Ok(("owner", None));
    }
    Ok(("refuse", None))
}

#[pyfunction]
fn google_login(
    c: &Bound<'_, PyAny>,
    people: &Bound<'_, PyAny>,
    claims: &Bound<'_, PyAny>,
    now: &str,
) -> PyResult<Option<i64>> {
    let account = people.call_method1("google_by_sub", (c, claims.getattr("sub")?))?;
    if account.is_none() {
        return Ok(None);
    }
    let uid = account.getattr("user_id")?.extract::<i64>()?;
    if people.call_method1("get_user", (c, uid))?.is_none() {
        return Ok(None);
    }
    people.call_method1(
        "mark_google_login",
        (
            c,
            account.getattr("id")?,
            claims.getattr("email")?,
            claims.getattr("name")?,
            now,
        ),
    )?;
    Ok(Some(uid))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(validate_config, m)?)?;
    m.add_function(wrap_pyfunction!(appgallery_host, m)?)?;
    m.add_function(wrap_pyfunction!(proxies, m)?)?;
    m.add_function(wrap_pyfunction!(ipatool_output, m)?)?;
    m.add_function(wrap_pyfunction!(login_log, m)?)?;
    m.add_function(wrap_pyfunction!(apple_intent, m)?)?;
    m.add_function(wrap_pyfunction!(google_login, m)?)?;
    Ok(())
}
