//! Android shelf actions and catalog presentation. All inputs are scoped to one
//! shelf by the route, under the same database transaction as the mutation.
use super::{PACKAGE, catalog::src_build_ref, links::repository, string};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};
use std::collections::{HashMap, HashSet};

fn catalog(source: &str) -> bool {
    matches!(source, "fdroid" | "fdroid_archive" | "izzy")
}

#[pyfunction]
fn src_validate_result(source: &str, reference: &str, package: &str, limit: usize) -> PyResult<()> {
    if reference.chars().count() > limit || !package.is_empty() && !PACKAGE.is_match(package) {
        return Err(PyValueError::new_err("не похоже на приложение Android"));
    }
    match source {
        s if catalog(s) => {
            if src_build_ref(reference)?.0 != package {
                return Err(PyValueError::new_err(
                    "пакет не совпал с выбранным результатом",
                ));
            }
        }
        "github" | "codeberg" | "gitlab" => {
            if repository(source, reference).as_deref() != Some(reference) {
                let name = match source {
                    "github" => "GitHub",
                    "codeberg" => "Codeberg",
                    _ => "GitLab",
                };
                return Err(PyValueError::new_err(format!(
                    "не похоже на репозиторий {name}"
                )));
            }
        }
        "rustore" | "appgallery" | "apkpure" | "play" => {
            if reference != package || !PACKAGE.is_match(reference) {
                return Err(PyValueError::new_err("не похоже на имя пакета Android"));
            }
        }
        _ => return Err(PyValueError::new_err("неизвестный источник")),
    }
    Ok(())
}

#[pyfunction]
fn src_change<'py>(
    py: Python<'py>,
    source: &str,
    reference: &str,
    link: &str,
    package: &str,
    ack: &str,
) -> PyResult<Bound<'py, PyDict>> {
    let result = PyDict::new(py);
    let known = catalog(source) || matches!(source, "rustore" | "play" | "appgallery" | "apkpure");
    let resolved = if link.is_empty() {
        if !known {
            return Err(PyValueError::new_err(
                "Источник — магазин, его страница или ссылка на APK",
            ));
        }
        package
    } else {
        let expected = if catalog(source) {
            src_build_ref(reference)?.0
        } else {
            reference
        };
        match source {
            "link" | "appgallery" | "github" | "fourpda" | "gitlab" | "codeberg" => (),
            _ if !known => {
                return Err(PyValueError::new_err(
                    "Источник — магазин, его страница или ссылка на APK",
                ));
            }
            _ if expected != package => {
                return Err(PyValueError::new_err(format!(
                    "На странице — приложение {reference}, а на карточке — {package}"
                )));
            }
            _ => (),
        }
        result.set_item("link", link)?;
        reference
    };
    result.set_item("source", source)?;
    result.set_item("ref", resolved)?;
    result.set_item("ack", ack == "1")?;
    Ok(result)
}

#[pyfunction]
fn src_alternative(source: &str, payload: &Bound<'_, PyDict>) -> PyResult<Option<String>> {
    let pkg = string(payload, "ref")?;
    if !matches!(source, "rustore" | "appgallery" | "fdroid")
        || !PACKAGE.is_match(&pkg)
        || !payload
            .get_item("split_only")?
            .is_some_and(|v| v.is_truthy().unwrap_or(false))
    {
        return Ok(None);
    }
    if let Some(alts) = payload.get_item("alternatives")? {
        for choice in alts.try_iter()? {
            if choice?.get_item("source")?.eq(source)? {
                return Ok(Some(pkg));
            }
        }
    }
    Ok(None)
}

#[pyfunction]
fn src_public_selection(
    plan: &str,
    snapshot: &str,
    digests: HashSet<String>,
    selected: Vec<(String, String)>,
    signer: &str,
) -> &'static str {
    if snapshot.is_empty()
        || snapshot != plan
        || selected
            .iter()
            .map(|(h, _)| h.clone())
            .collect::<HashSet<_>>()
            != digests
    {
        "Версии изменились. Проверьте сравнение и подтвердите заново"
    } else if selected.is_empty() {
        "Выберите версии для копирования"
    } else if selected.iter().filter(|(_, s)| s != signer).count() > 1 {
        "Можно скопировать только один APK с другой подписью за раз. Измените выбор"
    } else {
        ""
    }
}

#[pyfunction]
fn src_job_view<'py>(
    job: &Bound<'py, PyAny>,
    payload: &Bound<'py, PyDict>,
    filename: &str,
    edit: bool,
) -> PyResult<Bound<'py, PyDict>> {
    let view = PyDict::new(job.py());
    let private = !edit && string(payload, "source")? == "link";
    let query = if !private && job.get_item("kind")?.eq("add")? {
        string(payload, "ref")?
    } else {
        String::new()
    };
    let name = string(payload, "name")?;
    let saved = string(payload, "filename")?;
    let title = [name.as_str(), &query, &saved, filename]
        .into_iter()
        .find(|s| !s.is_empty())
        .unwrap_or(if private {
            "APK по ссылке"
        } else {
            "Свой файл"
        });
    view.set_item("id", job.get_item("id")?)?;
    view.set_item("status", job.get_item("status")?)?;
    if private {
        view.set_item("error", "источник недоступен")?;
    } else {
        view.set_item("error", job.get_item("error")?)?;
    }
    view.set_item("title", title)?;
    view.set_item("query", query)?;
    view.set_item(
        "split_only",
        payload.call_method1("get", ("split_only", false))?,
    )?;
    view.set_item(
        "alternatives",
        payload.call_method1("get", ("alternatives", PyList::empty(job.py())))?,
    )?;
    Ok(view)
}

type Job<'py> = (Bound<'py, PyAny>, Bound<'py, PyDict>);
type CardViews<'py> = (Bound<'py, PyDict>, Bound<'py, PyDict>, Bound<'py, PyDict>);
#[pyfunction]
fn src_card_jobs<'py>(
    py: Python<'py>,
    jobs: Vec<Job<'py>>,
    edit: bool,
    apps: &Bound<'py, PyAny>,
    missing: HashSet<i64>,
) -> PyResult<CardViews<'py>> {
    let ops = PyDict::new(py);
    let changes = PyDict::new(py);
    let reports = PyDict::new(py);
    let mut copies = HashMap::new();
    for (job, payload) in jobs {
        let package: String = job.get_item("package")?.extract()?;
        let kind: String = job.get_item("kind")?.extract()?;
        let status: String = job.get_item("status")?.extract()?;
        let change = payload
            .get_item("source_change")?
            .filter(|v| v.is_truthy().unwrap_or(false));
        if matches!(status.as_str(), "queued" | "running") {
            let name = if change.is_some() {
                "смена источника"
            } else {
                match kind.as_str() {
                    "upload" => "загрузка файла",
                    "check" => "проверка",
                    "copy" => "копирование",
                    "add" => "добавление сборки",
                    other => other,
                }
            };
            let state = if status == "queued" {
                "в очереди"
            } else {
                "выполняется"
            };
            ops.call_method1("setdefault", (&package, PyList::empty(py)))?
                .call_method1("append", (format!("{name} · {state}"),))?;
        }
        if !edit {
            continue;
        }
        if let Some(switch) = change {
            let record = switch.cast::<PyDict>()?.copy()?;
            record.set_item("error", job.get_item("error")?)?;
            record.set_item("status", &status)?;
            changes.set_item(&package, record)?;
        }
        if kind == "copy" {
            copies.insert(package, (status, payload));
        }
    }
    if copies.is_empty() {
        return Ok((ops, changes, reports));
    }
    let mut available = HashMap::<String, HashSet<String>>::new();
    for app in apps.try_iter()? {
        let app = app?;
        let pkg: String = app.getattr("package")?.extract()?;
        if !copies.contains_key(&pkg) {
            continue;
        }
        let hashes = available.entry(pkg).or_default();
        for row in app.getattr("versions")?.try_iter()? {
            let row = row?;
            if !missing.contains(&row.get_item("id")?.extract::<i64>()?) {
                hashes.insert(row.get_item("sha256")?.extract()?);
            }
        }
    }
    for (pkg, (status, payload)) in copies {
        if status != "error" {
            continue;
        }
        let labels = payload.call_method1("get", ("labels", PyDict::new(py)))?;
        let digests: Vec<String> = payload
            .call_method1("get", ("digests", PyList::empty(py)))?
            .extract()?;
        let mut rows = Vec::new();
        for digest in digests {
            let accepted = available.get(&pkg).is_some_and(|s| s.contains(&digest));
            let label = labels.call_method1(
                "get",
                (&digest, digest.chars().take(12).collect::<String>()),
            )?;
            rows.push((label, accepted));
        }
        reports.set_item(pkg, rows)?;
    }
    Ok((ops, changes, reports))
}

type Search = (Vec<String>, HashMap<String, String>, HashSet<String>);
#[pyfunction]
fn src_search_shelf(
    packages: Vec<String>,
    apps: &Bound<'_, PyAny>,
    available: HashSet<String>,
    jobs: Vec<Job<'_>>,
) -> PyResult<Search> {
    let valid = packages
        .into_iter()
        .take(5)
        .filter(|p| PACKAGE.is_match(p))
        .collect();
    let mut missing = HashMap::new();
    let mut split = HashSet::new();
    for app in apps.try_iter()? {
        let app = app?;
        let pkg: String = app.getattr("package")?.extract()?;
        if !available.contains(&pkg) {
            missing.insert(pkg.clone(), app.getattr("status")?.extract()?);
        }
        if app
            .getattr("last_error")?
            .extract::<String>()?
            .contains("набором файлов")
        {
            split.insert(pkg);
        }
    }
    for (job, payload) in jobs {
        let pkg = string(&payload, "ref")?;
        if job
            .get_item("error")?
            .extract::<String>()?
            .contains("набором файлов")
            && PACKAGE.is_match(&pkg)
        {
            split.insert(pkg);
        }
    }
    Ok((valid, missing, split))
}

#[pyfunction]
fn src_bulk_check(
    rows: Vec<(Bound<'_, PyAny>, bool)>,
    connected: HashSet<i64>,
) -> PyResult<(Vec<usize>, usize, usize, usize)> {
    let (mut active, mut manual, mut offline) = (0, 0, 0);
    let mut queue = Vec::new();
    for (i, (row, busy)) in rows.into_iter().enumerate() {
        let source: String = row.get_item("source")?.extract()?;
        if busy {
            active += 1;
        } else if matches!(source.as_str(), "upload" | "fourpda")
            || catalog(&source)
                && row
                    .get_item("source_ref")?
                    .extract::<String>()?
                    .contains('@')
        {
            manual += 1;
        } else if source == "play"
            && !row
                .get_item("google_account_id")?
                .extract::<Option<i64>>()?
                .is_some_and(|id| connected.contains(&id))
        {
            offline += 1;
        } else {
            queue.push(i);
        }
    }
    Ok((queue, active, manual, offline))
}

#[pyfunction]
fn src_fresh(
    apps: &Bound<'_, PyAny>,
    updated: HashSet<String>,
    cutoff: &Bound<'_, PyAny>,
    parse: &Bound<'_, PyAny>,
) -> PyResult<HashSet<String>> {
    let mut result = HashSet::new();
    for app in apps.try_iter()? {
        let app = app?;
        let pkg: String = app.getattr("package")?.extract()?;
        if app.getattr("previous")?.is_none() && !updated.contains(&pkg) {
            continue;
        }
        let current = app.getattr("current")?;
        let mut stamp = current.get_item("available_at")?;
        if !stamp.is_truthy()? {
            stamp = current.get_item("downloaded_at")?;
        }
        if parse.call1((stamp,))?.ge(cutoff)? {
            result.insert(pkg);
        }
    }
    Ok(result)
}

#[pyfunction]
fn src_play_account<'py>(
    accounts: Vec<Bound<'py, PyAny>>,
    requested: &Bound<'py, PyAny>,
    single: bool,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let mut matching = None;
    let mut count = 0;
    for account in accounts {
        if !account.getattr("play")?.eq("ok")? {
            continue;
        }
        if account.getattr("id")?.eq(requested)? {
            return Ok(Some(account));
        }
        count += 1;
        if count == 1 {
            matching = Some(account);
        }
    }
    if single && count == 1 && !requested.is_truthy()? {
        Ok(matching)
    } else {
        Ok(None)
    }
}

#[pyfunction]
fn src_app_file<'a>(token: &str, file: &'a str) -> Option<&'a str> {
    if token.len() != 32
        || !token
            .bytes()
            .all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
    {
        return None;
    }
    let package = file.strip_suffix(".apk")?;
    PACKAGE.is_match(package).then_some(package)
}

type Enqueue<'py> = (&'static str, Bound<'py, PyDict>);
#[pyfunction]
fn src_requeue<'py>(
    row: &Bound<'py, PyAny>,
    has_current: bool,
    public: bool,
) -> PyResult<Option<Enqueue<'py>>> {
    let source: String = row.get_item("source")?.extract()?;
    if source == "upload" || source == "fourpda" && (public || has_current) {
        return Ok(None);
    }
    let payload = PyDict::new(row.py());
    if has_current {
        return Ok(Some(("check", payload)));
    }
    payload.set_item("source", source)?;
    for (field, key) in [
        ("ref", "source_ref"),
        ("name", "name"),
        ("source_page", "source_page"),
    ] {
        payload.set_item(field, row.get_item(key)?)?;
    }
    Ok(Some(("add", payload)))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(src_fresh, m)?)?;
    m.add_function(wrap_pyfunction!(src_play_account, m)?)?;
    m.add_function(wrap_pyfunction!(src_app_file, m)?)?;
    m.add_function(wrap_pyfunction!(src_requeue, m)?)?;
    m.add_function(wrap_pyfunction!(src_validate_result, m)?)?;
    m.add_function(wrap_pyfunction!(src_change, m)?)?;
    m.add_function(wrap_pyfunction!(src_alternative, m)?)?;
    m.add_function(wrap_pyfunction!(src_public_selection, m)?)?;
    m.add_function(wrap_pyfunction!(src_job_view, m)?)?;
    m.add_function(wrap_pyfunction!(src_card_jobs, m)?)?;
    m.add_function(wrap_pyfunction!(src_search_shelf, m)?)?;
    m.add_function(wrap_pyfunction!(src_bulk_check, m)?)?;
    Ok(())
}
