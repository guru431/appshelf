use pyo3::prelude::*;
use std::fmt::Write;

#[pyfunction]
fn result_for(
    result: &str,
    email: &str,
    separator: &str,
    integrity: &str,
    fallback: &str,
) -> String {
    let prefix = format!("{email}: ");
    let mut apple = Vec::new();
    for part in result.split(separator) {
        if part.starts_with("Android: ") || part.starts_with(integrity) {
            continue;
        }
        if let Some(report) = part.strip_prefix(&prefix) {
            return report.to_owned();
        }
        apple.push(part);
    }
    let report = apple.join(separator);
    if report.contains('@') {
        fallback.to_owned()
    } else {
        report
    }
}

#[pyfunction]
fn nightly_accounts(accounts: Vec<Bound<'_, PyAny>>, weekday: i64) -> PyResult<Vec<(usize, bool)>> {
    let mut items = Vec::new();
    for (index, account) in accounts.iter().enumerate() {
        if account.getattr("session")?.eq("ok")? {
            items.push((
                index,
                account.getattr("id")?.extract::<i64>()?.rem_euclid(7) == weekday,
            ));
        }
    }
    Ok(items)
}

#[pyfunction]
fn nightly_unchanged(
    c: &Bound<'_, PyAny>,
    store: &Bound<'_, PyAny>,
    aid: i64,
    app: &Bound<'_, PyAny>,
    current: &Bound<'_, PyAny>,
) -> PyResult<bool> {
    let id = app.get_item("app_id")?;
    let fresh = c
        .call_method1(
            "execute",
            (
                "SELECT * FROM apps WHERE account_id=? AND app_id=?",
                (aid, &id),
            ),
        )?
        .call_method0("fetchone")?;
    Ok(fresh.eq(app)?
        && store
            .call_method1("current_version", (c, aid, &id))?
            .eq(current)?
        && !store
            .call_method1("_active", (c, aid, "publish", id))?
            .is_truthy()?)
}

#[pyfunction]
fn digest_parts(
    c: &Bound<'_, PyAny>,
    shelves: Vec<(String, String, i64)>,
    apple_query: &str,
    since: &str,
    base: &str,
    uid: i64,
    public: Option<i64>,
) -> PyResult<Vec<String>> {
    let mut parts = Vec::new();
    for (title, query, id) in shelves {
        let apple = query == apple_query;
        let field = if apple { "app_id" } else { "package" };
        let mut rows = Vec::new();
        for row in c
            .call_method1("execute", (&query, (id, since)))?
            .try_iter()?
        {
            let row = row?;
            let name = row.get_item("name")?;
            rows.push((
                name.call_method0("casefold")?.extract::<String>()?,
                name.str()?.to_string(),
                row.get_item("version")?.str()?.to_string(),
                row.get_item(field)?.str()?.to_string(),
            ));
        }
        if rows.is_empty() {
            continue;
        }
        rows.sort_by(|a, b| a.0.cmp(&b.0));
        let link = if apple {
            format!("{base}/?os=apple&account={id}&q=")
        } else if public == Some(id) {
            format!("{base}/android/public?q=")
        } else {
            format!("{base}/android?person={uid}&q=")
        };
        let mut part = format!("{title}:\n");
        for (_, name, version, key) in rows {
            let _ = writeln!(part, "  {name} {version}\n  {link}{key}");
        }
        parts.push(part);
    }
    Ok(parts)
}

#[pyfunction]
fn digest_expired(
    accounts: Vec<Bound<'_, PyAny>>,
    google: Vec<Bound<'_, PyAny>>,
) -> PyResult<Vec<String>> {
    let mut lines = Vec::new();
    for a in accounts {
        if a.getattr("session")?.eq("expired")? {
            lines.push(format!(
                "  Apple ID {} — вход истёк\n",
                a.getattr("email")?.str()?
            ));
        }
    }
    for g in google {
        if g.getattr("play")?.eq("expired")? {
            lines.push(format!(
                "  Google Play {} — подключение истекло\n",
                g.getattr("email")?.str()?
            ));
        }
    }
    Ok(lines)
}

#[pyfunction]
fn digest_body(base: &str, since: &str, parts: Vec<String>, expired: Vec<String>) -> String {
    let mut blocks = Vec::new();
    if !expired.is_empty() {
        blocks.push(format!("Требует входа — новые версии с этих аккаунтов не скачиваются:\n{}Войти заново: {base}/apple\n",expired.concat()));
    }
    if !parts.is_empty() {
        blocks.push(format!(
            "Новые версии на ваших полках с {}:\n\n{}",
            since.chars().take(10).collect::<String>(),
            parts.join("\n")
        ));
    }
    format!(
        "{}\nОткрыть полки: {base}/\nОтключить эти письма: {base}/settings\n",
        blocks.join("\n")
    )
}

#[pyfunction]
fn digest_setting(
    c: &Bound<'_, PyAny>,
    uid: i64,
    on: bool,
    off: &str,
    pending: &str,
) -> PyResult<()> {
    let key = format!("{off}{uid}");
    if on {
        c.call_method1("execute", ("DELETE FROM state WHERE key=?", (key,)))?;
    } else {
        c.call_method1("execute",("INSERT INTO state (key, value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE SET value='1'",(key,)))?;
        c.call_method1(
            "execute",
            (
                "DELETE FROM state WHERE key=?",
                (format!("{pending}{uid}"),),
            ),
        )?;
    }
    Ok(())
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(result_for, m)?)?;
    m.add_function(wrap_pyfunction!(nightly_accounts, m)?)?;
    m.add_function(wrap_pyfunction!(nightly_unchanged, m)?)?;
    m.add_function(wrap_pyfunction!(digest_parts, m)?)?;
    m.add_function(wrap_pyfunction!(digest_expired, m)?)?;
    m.add_function(wrap_pyfunction!(digest_body, m)?)?;
    m.add_function(wrap_pyfunction!(digest_setting, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn redact_other_accounts() {
        let text = "other@example: done | Android: ok | internal: info";
        assert_eq!(
            result_for(text, "a@example", " | ", "internal: ", "none"),
            "none"
        );
        assert_eq!(
            result_for(text, "other@example", " | ", "internal: ", "none"),
            "done"
        );
    }
}
