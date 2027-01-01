use pyo3::prelude::*;
use std::collections::{HashMap, HashSet};

// Keep the order of the checks: a repair of an already accepted hash is allowed
// even if a newer build has since been installed.
#[pyfunction]
fn apk_action(
    roles: HashMap<String, i64>,
    code: i64,
    existing: Option<&str>,
    missing: bool,
    flags: (bool, bool, bool, bool),
) -> &'static str {
    let (promote, new_key, allow_older, rejected) = flags;
    let switch_key = promote && new_key;
    if switch_key {
        if matches!(existing, Some("pending" | "candidate")) {
            return "confirm";
        }
        if rejected {
            return "rejected";
        }
    }
    if missing && existing.is_some() {
        return "repair";
    }
    let older = allow_older || switch_key;
    if existing.is_some()
        || rejected
        || !older && roles.get("current").is_some_and(|&old| code <= old)
    {
        return "same";
    }
    if new_key && roles.contains_key("pending") {
        if !older {
            return "same";
        }
        if roles.contains_key("candidate") {
            return "busy";
        }
    }
    "store"
}

#[pyfunction]
fn apk_check(
    known: Option<i64>,
    latest: Option<i64>,
    changed: bool,
    decided: bool,
    missing: bool,
    force: bool,
    skip_split: bool,
) -> &'static str {
    if !force && let Some(old) = known {
        if !missing && (decided || latest.map_or(!changed, |v| v <= old)) {
            return "same";
        }
        if skip_split {
            return "split";
        }
    }
    "fetch"
}

#[pyfunction]
fn apk_reference(
    source: &str,
    compare: bool,
    expected: &str,
    signer: &str,
    reference: Option<&str>,
    unverified: &str,
    differs: &str,
) -> (String, &'static str, String) {
    if source == "apkpure" {
        if let Some(sig) = reference.filter(|s| !s.is_empty()) {
            (sig.to_owned(), "rustore", String::new())
        } else {
            (String::new(), "", unverified.to_owned())
        }
    } else {
        let warning = compare && reference.is_some_and(|sig| !sig.is_empty() && signer != sig);
        (
            expected.to_owned(),
            "",
            if warning {
                differs.to_owned()
            } else {
                String::new()
            },
        )
    }
}

#[pyfunction]
fn copy_guard(public: bool, owner: bool, listed: bool, paid: bool) -> Option<&'static str> {
    if !public || !owner {
        Some("Копировать в публичную можно только с полки владельца")
    } else if !listed {
        Some("Приложение больше не доступно на полке владельца")
    } else if paid {
        Some("Купленное в Google Play нельзя добавлять на публичную полку")
    } else {
        None
    }
}

#[pyfunction]
fn copy_checked(
    versions: Vec<Bound<'_, PyAny>>,
    chosen: HashSet<String>,
    confirmed: bool,
    signer: &str,
) -> PyResult<Option<&'static str>> {
    let mut actual = HashSet::new();
    let mut changed = 0;
    for v in versions {
        actual.insert(v.get_item("sha256")?.extract::<String>()?);
        if !v.get_item("signer")?.eq(signer)? {
            changed += 1;
        }
    }
    if chosen.is_empty() || !confirmed || actual != chosen {
        return Ok(Some(
            "Версии изменились — откройте сравнение на личной полке и подтвердите заново",
        ));
    }
    if changed > 1 {
        return Ok(Some(
            "Можно скопировать только один APK с другой подписью за раз. Измените выбор",
        ));
    }
    Ok(None)
}

#[pyfunction]
fn recover_android(c: &Bound<'_, PyAny>, db: &Bound<'_, PyAny>, now: &str) -> PyResult<()> {
    let dumps = c.py().import("json")?.getattr("dumps")?;
    let interrupted = c
        .call_method1(
            "execute",
            ("SELECT id, payload FROM android_jobs WHERE status='running'",),
        )?
        .call_method0("fetchall")?;
    for job in interrupted.try_iter()? {
        let job = job?;
        let payload = db.call_method1("job_payload", (&job,))?;
        let id = job.get_item("id")?;
        if payload.call_method1("get", ("interrupted",))?.is_truthy()? {
            db.call_method1(
                "finish_job",
                (
                    c,
                    id,
                    "error",
                    now,
                    "Загрузка дважды прервана. Проверьте APK и повторите вручную",
                ),
            )?;
        } else {
            payload.set_item("interrupted", true)?;
            c.call_method1(
                "execute",
                (
                    "UPDATE android_jobs SET payload=? WHERE id=?",
                    (dumps.call1((payload,))?, id),
                ),
            )?;
        }
    }
    db.call_method1("requeue_running", (c,))?;
    Ok(())
}

#[pyfunction]
fn failure_android(
    c: &Bound<'_, PyAny>,
    db: &Bound<'_, PyAny>,
    shelf: i64,
    package: &str,
    error: &str,
    notices: Vec<String>,
    now: &str,
) -> PyResult<()> {
    let app = db.call_method1("get_app", (c, shelf, package))?;
    if app.is_none() {
        return Ok(());
    }
    if db
        .call_method1("has_current", (c, shelf, package))?
        .is_truthy()?
    {
        let mut lines: Vec<String> = app
            .get_item("last_error")?
            .extract::<String>()?
            .lines()
            .filter(|s| notices.iter().any(|n| n == s))
            .map(str::to_owned)
            .collect();
        lines.push(error.to_owned());
        db.call_method1("set_status", (c, shelf, package, "ok", lines.join("\n")))?;
        db.call_method1("set_checked", (c, shelf, package, now, "error"))?;
    } else {
        db.call_method1("set_status", (c, shelf, package, "error", error))?;
    }
    Ok(())
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(apk_action, m)?)?;
    m.add_function(wrap_pyfunction!(apk_check, m)?)?;
    m.add_function(wrap_pyfunction!(apk_reference, m)?)?;
    m.add_function(wrap_pyfunction!(copy_guard, m)?)?;
    m.add_function(wrap_pyfunction!(copy_checked, m)?)?;
    m.add_function(wrap_pyfunction!(recover_android, m)?)?;
    m.add_function(wrap_pyfunction!(failure_android, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn pending_and_repair() {
        let roles = HashMap::from([
            ("current".to_string(), 5),
            ("pending".to_string(), 6),
            ("candidate".to_string(), 7),
        ]);
        assert_eq!(
            apk_action(
                roles.clone(),
                2,
                Some("kept"),
                true,
                (false, false, false, false)
            ),
            "repair"
        );
        assert_eq!(
            apk_action(
                roles.clone(),
                7,
                Some("candidate"),
                false,
                (true, true, true, false)
            ),
            "confirm"
        );
        assert_eq!(
            apk_action(roles.clone(), 8, None, false, (false, true, true, false)),
            "busy"
        );
        assert_eq!(
            apk_action(roles, 5, None, false, (false, true, false, false)),
            "same"
        );
        assert_eq!(
            apk_check(Some(8), Some(8), false, false, true, false, false),
            "fetch"
        );
    }
}
