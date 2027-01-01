//! Assemble shelf and public-copy views. Load all versions for a shelf in one
//! query, group in Rust and retain sqlite3.Row objects expected by templates.
use super::*;
use std::collections::{HashMap, HashSet};

exports!(
    db_list_apps,
    db_list_android_apps,
    db_copy_preview,
    db_copy_selection,
    db_copy_signer,
    db_copy_default,
    db_copy_client_versions
);

fn fields<'py>(row: &Obj<'py>, names: &[&str]) -> PyResult<Bound<'py, PyDict>> {
    let result = PyDict::new(row.py());
    for &name in names {
        result.set_item(name, row.get_item(name)?)?;
    }
    Ok(result)
}

fn folded_name(row: &Obj<'_>) -> PyResult<String> {
    row.get_item("name")?.call_method0("casefold")?.extract()
}

#[pyfunction]
fn db_list_apps<'py>(c: &Obj<'py>, aid: i64, view: &Obj<'py>) -> PyResult<Vec<Obj<'py>>> {
    let apps = c.all("SELECT * FROM apps WHERE account_id=?", (aid,))?;
    let mut versions = HashMap::<i64, HashMap<String, Obj<'py>>>::new();
    for row in c.all("SELECT * FROM versions WHERE account_id=?", (aid,))? {
        versions
            .entry(number(&row, "app_id")?)
            .or_default()
            .insert(text(&row, "role")?, row);
    }
    let mut result = Vec::with_capacity(apps.len());
    for app in apps {
        let id = number(&app, "app_id")?;
        let roles = versions.remove(&id).unwrap_or_default();
        let data = fields(
            &app,
            &[
                "app_id",
                "name",
                "bundle_id",
                "status",
                "last_error",
                "checked_at",
                "check_result",
            ],
        )?;
        for role in ["current", "previous", "kept"] {
            data.set_item(role, roles.get(role))?;
        }
        result.push(((folded_name(&app)?, id), view.call((), Some(&data))?));
    }
    result.sort_unstable_by(|a, b| a.0.cmp(&b.0));
    Ok(result.into_iter().map(|(_, view)| view).collect())
}

#[pyfunction]
fn db_list_android_apps<'py>(c: &Obj<'py>, sid: i64, view: &Obj<'py>) -> PyResult<Vec<Obj<'py>>> {
    let prefix = format!("android_whatsnew:{sid}:");
    let mut notes = HashMap::new();
    for row in c.all(
        "SELECT key, value FROM state WHERE key LIKE ?",
        (format!("{prefix}%"),),
    )? {
        if let Some(package) = text(&row, "key")?.strip_prefix(&prefix) {
            notes.insert(package.to_owned(), json_load(&row.get_item("value")?)?);
        }
    }
    let mut active = HashMap::new();
    for row in c.all(
        "SELECT package, MAX(status='running') AS running FROM android_jobs WHERE shelf_id=?
                      AND status IN ('queued','running') GROUP BY package",
        (sid,),
    )? {
        active.insert(
            text(&row, "package")?,
            if flag(&row, "running")? {
                "downloading"
            } else {
                "queued"
            },
        );
    }
    let apps = c.all("SELECT * FROM android_apps WHERE shelf_id=?", (sid,))?;
    let mut groups = HashMap::<String, Vec<Obj<'py>>>::new();
    for version in c.all(
        "SELECT * FROM android_versions WHERE shelf_id=?
                           ORDER BY package, version_code DESC, (role='current') DESC, id DESC",
        (sid,),
    )? {
        groups
            .entry(text(&version, "package")?)
            .or_default()
            .push(version);
    }
    let mut result = Vec::with_capacity(apps.len());
    for app in apps {
        let package = text(&app, "package")?;
        let data = fields(
            &app,
            &[
                "package",
                "name",
                "source",
                "source_ref",
                "signer",
                "status",
                "last_error",
                "checked_at",
                "check_result",
                "source_page",
            ],
        )?;
        if let Some(status) = active.get(&package) {
            data.set_item("status", status)?;
        }
        data.set_item("paid", flag(&app, "paid")?)?;
        let mut roles = HashMap::new();
        let mut available = Vec::new();
        let comments = PyDict::new(c.py());
        let mut latest = String::new();
        for row in groups.remove(&package).unwrap_or_default() {
            let role = text(&row, "role")?;
            let note = if let Some(entries) = notes.get(&package) {
                notes::version_note(entries, &row)?
            } else {
                String::new()
            };
            comments.set_item(number(&row, "id")?, &note)?;
            if role == "current" && !roles.contains_key("current") {
                latest = note;
            }
            if matches!(role.as_str(), "current" | "previous" | "kept") {
                available.push(row.clone());
            }
            roles.entry(role).or_insert(row);
        }
        for role in ["current", "previous", "kept", "pending", "candidate"] {
            data.set_item(role, roles.get(role))?;
        }
        data.set_item("versions", PyTuple::new(c.py(), available)?)?;
        data.set_item("whats_new", latest)?;
        data.set_item("notes", comments)?;
        result.push(((folded_name(&app)?, package), view.call((), Some(&data))?));
    }
    result.sort_unstable_by(|a, b| a.0.cmp(&b.0));
    Ok(result.into_iter().map(|(_, view)| view).collect())
}

fn copy_versions<'py>(
    c: &Obj<'py>,
    sid: i64,
    package: &str,
    incoming: bool,
) -> PyResult<Vec<Obj<'py>>> {
    let sql = if incoming {
        "SELECT * FROM android_versions WHERE shelf_id=? AND package=? AND role IN ('current','previous','kept')
         ORDER BY (role='current') DESC,version_code DESC,id"
    } else {
        "SELECT * FROM android_versions WHERE shelf_id=? AND package=? ORDER BY id"
    };
    let dict = c.py().import("builtins")?.getattr("dict")?;
    c.all(sql, (sid, package))?
        .into_iter()
        .map(|row| {
            let v = dict.call1((row,))?;
            v.set_item("version_code_text", number(&v, "version_code")?.to_string())?;
            Ok(v)
        })
        .collect()
}

#[pyfunction]
fn db_copy_preview<'py>(
    c: &Obj<'py>,
    source: i64,
    target: Option<i64>,
    package: &str,
) -> PyResult<Bound<'py, PyDict>> {
    let original = android::db_get_app(c, source, package)?;
    let incoming = copy_versions(c, source, package, true)?;
    let mut saved = Vec::new();
    let mut current = c.py().None().into_bound(c.py());
    let mut rejected = HashSet::<String>::new();
    if let Some(sid) = target {
        current = android::db_get_app(c, sid, package)?;
        saved = copy_versions(c, sid, package, false)?;
        if !incoming.is_empty() {
            rejected.extend(notes::rejected(c, sid, package)?.hashes);
        }
    }
    let signer = if current.is_none() {
        String::new()
    } else {
        text(&current, "signer")?
    };
    let mut hashes = HashSet::new();
    let mut pending = false;
    for version in &saved {
        hashes.insert(text(version, "sha256")?);
        pending |= text(version, "role")? == "pending";
    }
    let mut rows = Vec::new();
    let mut total = 0i128;
    let mut count = 0usize;
    for version in incoming {
        let hash = text(&version, "sha256")?;
        let different = !signer.is_empty() && signer != text(&version, "signer")?;
        let (state, add) = if hashes.contains(&hash) {
            ("Уже есть по SHA-256", false)
        } else if rejected.contains(&hash) {
            ("Ранее отклонена", false)
        } else if different && pending {
            ("Ждёт решения по существующей подписи", false)
        } else if different {
            ("Проверка новой подписи; возможно потребуется решение", true)
        } else {
            ("Будет добавлена", true)
        };
        if add {
            total += i128::from(number(&version, "size")?);
            count += 1;
        }
        let row = PyDict::new(c.py());
        row.set_item("v", version)?;
        row.set_item("state", state)?;
        row.set_item("add", add)?;
        rows.push(row);
    }
    let keys = [
        "name",
        "source",
        "source_ref",
        "source_page",
        "google_account_id",
        "paid",
        "signer",
    ];
    let target_view = if current.is_none() {
        None
    } else {
        Some(fields(&current, &keys)?)
    };
    let snapshot = json_dump(
        c.py(),
        (fields(&original, &keys)?, target_view, &rows, &saved),
        true,
        true,
    )?;
    let plan = PyDict::new(c.py());
    plan.set_item("original", original)?;
    plan.set_item("target", current)?;
    plan.set_item("rows", rows)?;
    plan.set_item("total", total)?;
    plan.set_item("count", count)?;
    plan.set_item("snapshot", digest(&snapshot))?;
    plan.set_item("saved", saved)?;
    Ok(plan)
}

#[pyfunction]
fn db_copy_selection<'py>(plan: &Obj<'py>, digests: &Obj<'py>) -> PyResult<Vec<Obj<'py>>> {
    let mut selected = Vec::new();
    for row in plan.get_item("rows")?.try_iter()? {
        let row = row?;
        if flag(&row, "add")? {
            let version = row.get_item("v")?;
            if digests.contains(version.get_item("sha256")?)? {
                selected.push(version);
            }
        }
    }
    Ok(selected)
}

#[pyfunction]
fn db_copy_signer(plan: &Obj<'_>, selected: &Obj<'_>) -> PyResult<String> {
    let target = plan.get_item("target")?;
    if target.is_truthy()? {
        let signer = text(&target, "signer")?;
        if !signer.is_empty() {
            return Ok(signer);
        }
    }
    text(&selected.get_item(0)?, "signer")
}

#[pyfunction]
fn db_copy_default(plan: &Obj<'_>) -> PyResult<HashSet<String>> {
    let target = plan.get_item("target")?;
    let mut signer = if target.is_truthy()? {
        Some(text(&target, "signer")?).filter(|s| !s.is_empty())
    } else {
        None
    };
    let mut selected = HashSet::new();
    let mut other = false;
    for row in plan.get_item("rows")?.try_iter()? {
        let row = row?;
        if !flag(&row, "add")? {
            continue;
        }
        let v = row.get_item("v")?;
        let key = text(&v, "signer")?;
        if signer.get_or_insert_with(|| key.clone()) != &key {
            if other {
                continue;
            }
            other = true;
        }
        selected.insert(text(&v, "sha256")?);
    }
    Ok(selected)
}

#[pyfunction]
fn db_copy_client_versions<'py>(versions: &Obj<'py>) -> PyResult<Vec<Bound<'py, PyDict>>> {
    let names = [
        "sha256",
        "version_name",
        "version_code_text",
        "size",
        "signer",
        "role",
        "pinned",
    ];
    versions.try_iter()?.map(|v| fields(&v?, &names)).collect()
}
