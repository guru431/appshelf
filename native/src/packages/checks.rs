//! Read-only catalogue, shelf and OTA checks. All findings pass through Report.add
//! so token redaction also covers unexpected data in existing archives.
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PySet};
use std::collections::HashSet;
use std::ffi::OsString;
use std::fs;
use std::io;
use std::path::PathBuf;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(pkg_catalog_problems, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_archive_check, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_shelf_check, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_manifest_issues, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_ipa_issues, m)?)
}

/// Group rows in SQLite order, account for migrations in progress and isolate
/// unowned versions before scanning the archive's top level.
#[pyfunction]
fn pkg_archive_check(
    cfg: &Bound<'_, PyAny>,
    c: &Bound<'_, PyAny>,
    rep: &Bound<'_, PyAny>,
    adapters: (Bound<'_, PyAny>, Bound<'_, PyAny>),
    inspect: &Bound<'_, PyAny>,
) -> PyResult<()> {
    let py = c.py();
    let owned = PySet::empty(py)?;
    for (android, table, column, order, owner_count, row_count, owners) in [
        (
            false,
            "versions",
            "account_id",
            "app_id",
            "accounts",
            "versions",
            adapters.0,
        ),
        (
            true,
            "android_versions",
            "shelf_id",
            "package",
            "android_shelves",
            "apks",
            adapters.1,
        ),
    ] {
        let rows = PyDict::new(py);
        let sql = format!("SELECT * FROM {table} ORDER BY {column}, {order}, id");
        let mut count = 0;
        for row in c.call_method1("execute", (sql,))?.try_iter()? {
            let row = row?;
            let key = row.get_item(column)?;
            if let Some(group) = rows.get_item(&key)? {
                group.cast::<PyList>()?.append(row)?;
            } else {
                rows.set_item(key, PyList::new(py, [row])?)?;
            }
            count += 1;
        }
        rep.setattr(row_count, count)?;
        let mut count = 0;
        for owner in owners.call1((c,))?.try_iter()? {
            let owner = owner?;
            let id = owner.getattr("id")?;
            let token = if android {
                owner.getattr("shelf")?
            } else {
                cfg.call_method1("shelf_token", (&owner,))?
            };
            owned.add(token)?;
            let next = owner.getattr("shelf_next")?;
            if next.is_truthy()? {
                owned.add(next)?;
                if android {
                    rep.call_method1("add", ("shelf_next", py.None(), "", "", &id))?;
                } else {
                    rep.call_method1("add", ("shelf_next", &id))?;
                }
            }
            let versions = rows.call_method1("pop", (&id, PyList::empty(py)))?;
            inspect.call1((android, owner, versions))?;
            count += 1;
        }
        rep.setattr(owner_count, count)?;
        for (id, missing) in rows {
            let detail = format!("строк: {}", missing.len()?);
            if android {
                rep.call_method1("add", ("no_android_shelf", py.None(), "", detail, id))?;
            } else {
                rep.call_method1("add", ("no_account", id, "", detail))?;
            }
        }
    }
    let entries = cfg.getattr("archive")?.call_method0("iterdir")?;
    let sorted = py
        .import("builtins")?
        .getattr("sorted")?
        .call1((entries,))?;
    for path in sorted.try_iter()? {
        let name = path?.getattr("name")?;
        if !owned.contains(&name)? {
            let prefix: String = name.str()?.to_string_lossy().chars().take(4).collect();
            rep.call_method1("add", ("unknown", py.None(), format!("{prefix}…")))?;
        }
    }
    Ok(())
}

#[pyfunction]
fn pkg_catalog_problems(c: &Bound<'_, PyAny>, add: &Bound<'_, PyAny>) -> PyResult<()> {
    for (apps, versions, shelf, app, owners) in [
        ("apps", "versions", "account_id", "app_id", "accounts"),
        (
            "android_apps",
            "android_versions",
            "shelf_id",
            "package",
            "android_shelves",
        ),
    ] {
        let ids = |id: i64| {
            if shelf == "account_id" {
                (Some(id), None)
            } else {
                (None, Some(id))
            }
        };
        let missing = format!(
            "
            SELECT v.{shelf}, v.{app}, v.dir FROM {versions} v
            JOIN {owners} s ON s.id=v.{shelf}
            LEFT JOIN {apps} a ON a.{shelf}=v.{shelf} AND a.{app}=v.{app}
            WHERE a.{app} IS NULL"
        );
        for row in c.call_method1("execute", (missing,))?.try_iter()? {
            let row = row?;
            let (aid, sid) = ids(row.get_item(0)?.extract()?);
            let detail = format!("версия без карточки приложения {}", row.get_item(1)?);
            add.call1(("no_app", aid, row.get_item(2)?, detail, sid))?;
        }
        let count = format!("
            SELECT a.{shelf}, a.{app}, count(v.id) FROM {apps} a
            LEFT JOIN {versions} v ON a.{shelf}=v.{shelf} AND a.{app}=v.{app} AND v.role='current'
            GROUP BY a.{shelf}, a.{app}
            HAVING count(v.id)>1 OR (a.status='ok' AND count(v.id)=0 AND NOT EXISTS (
                SELECT 1 FROM {versions} p WHERE p.{shelf}=a.{shelf} AND p.{app}=a.{app} AND p.role='pending'
            ))");
        for row in c.call_method1("execute", (count,))?.try_iter()? {
            let row = row?;
            let (aid, sid) = ids(row.get_item(0)?.extract()?);
            let detail = format!(
                "текущих версий у {}: {}",
                row.get_item(1)?,
                row.get_item(2)?
            );
            add.call1(("current_count", aid, "", detail, sid))?;
        }
    }
    let missing_account = "
        SELECT j.account_id, count(*) FROM jobs j LEFT JOIN accounts a ON a.id=j.account_id
        WHERE a.id IS NULL AND j.status IN ('queued','running') GROUP BY j.account_id";
    for row in c.call_method1("execute", (missing_account,))?.try_iter()? {
        let row = row?;
        let detail = format!("заданий без Apple ID: {}", row.get_item(1)?);
        add.call1(("no_job_account", row.get_item(0)?, "", detail))?;
    }
    Ok(())
}

type Rules<'py> = (
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
);

#[pyfunction]
fn pkg_shelf_check(
    root: PathBuf,
    versions: &Bound<'_, PyList>,
    rules: Rules<'_>,
    report: &Bound<'_, PyAny>,
    owners: (Option<i64>, Option<i64>),
    inspect: &Bound<'_, PyAny>,
    deep: bool,
) -> PyResult<usize> {
    let py = versions.py();
    let (dir_re, package_re, pending_re, apk_name) = rules;
    let (aid, sid) = owners;
    let android = sid.is_some();
    let mut no_digest = 0;
    let mut known = HashSet::new();
    for row in versions {
        let dir = row.get_item("dir")?.extract::<String>()?;
        known.insert(OsString::from(&dir));
        if dir_re.call_method1("fullmatch", (&dir,))?.is_none()
            || (android
                && package_re
                    .call_method1("fullmatch", (row.get_item("package")?,))?
                    .is_none())
        {
            report.call1(("bad_dir", aid, &dir, "", sid))?;
            continue;
        }
        // Never attach unchecked strings from a snapshot to filesystem paths.
        let folder = root.join(&dir);
        if !py.detach(|| folder.is_dir()) {
            report.call1(("no_dir", aid, &dir, "", sid))?;
            continue;
        }
        let name = if android {
            if matches!(
                row.get_item("role")?.extract::<String>()?.as_str(),
                "pending" | "candidate"
            ) && pending_re.call_method1("search", (&dir,))?.is_none()
            {
                report.call1(("pending_name", aid, &dir, "", sid))?;
            }
            apk_name
                .call1((row.get_item("package")?, row.get_item("version_name")?))?
                .extract::<String>()?
        } else {
            "app.ipa".to_owned()
        };
        let app = folder.join(&name);
        let path = format!("{dir}/{name}");
        let (size, has_icon) = py.detach(|| {
            (
                app.metadata().ok().filter(|m| m.is_file()).map(|m| m.len()),
                folder.join("icon.png").is_file(),
            )
        });
        if let Some(size) = size {
            let expected = row.get_item("size")?;
            if !expected.eq(size)? {
                let kind = if android { "apk_size" } else { "size" };
                report.call1((
                    kind,
                    aid,
                    &path,
                    format!("на диске {size}, в базе {expected}"),
                    sid,
                ))?;
            }
            if android && deep {
                let digest = row.get_item("sha256")?;
                if !digest.is_truthy()? {
                    no_digest += 1;
                } else if !inspect.call1((app,))?.eq(digest)? {
                    report.call1(("apk_sha256", aid, &path, "", sid))?;
                }
            }
        } else {
            let kind = if android { "no_apk" } else { "no_ipa" };
            report.call1((kind, aid, &path, "", sid))?;
        }
        if !has_icon {
            report.call1(("no_icon", aid, format!("{dir}/icon.png"), "", sid))?;
        }
        if !android {
            inspect.call1((folder, row, size.is_some()))?;
        }
    }
    let mut extra = py.detach(move || -> io::Result<_> {
        let mut extra = Vec::new();
        for entry in fs::read_dir(root)? {
            let name = entry?.file_name();
            if !known.contains(&name) {
                extra.push(name);
            }
        }
        Ok(extra)
    })?;
    extra.sort();
    for name in extra {
        let display = name.to_string_lossy();
        let kind = if display.starts_with('.') && display.ends_with(".partial") {
            "partial"
        } else {
            "orphan"
        };
        report.call1((kind, aid, name, "", sid))?;
    }
    Ok(no_digest)
}

type Issues = Vec<(&'static str, String)>;

#[pyfunction]
fn pkg_manifest_issues(
    urls: &Bound<'_, PyDict>,
    expected: (String, String),
    token: &str,
    token_re: &Bound<'_, PyAny>,
    version: &str,
    wanted_version: &str,
) -> PyResult<Issues> {
    let mut issues = Vec::new();
    for (kind, want) in [
        ("software-package", expected.0),
        ("display-image", expected.1),
    ] {
        let got = match urls.get_item(kind)? {
            Some(v) if v.is_truthy()? => v.str()?.extract::<String>()?,
            _ => String::new(),
        };
        if got != want {
            let shown = if got.is_empty() {
                "нет".to_owned()
            } else {
                token_re
                    .call_method1("sub", ("<другой токен>", got.replace(token, "<токен>")))?
                    .extract::<String>()?
            };
            let wanted = want.replace(token, "<токен>");
            issues.push(("manifest_url", format!("{kind}: {shown}, нужно {wanted}")));
        }
    }
    if version != wanted_version {
        issues.push((
            "manifest_version",
            format!("{version}, в базе {wanted_version}"),
        ));
    }
    Ok(issues)
}

#[pyfunction]
fn pkg_ipa_issues(
    info: &Bound<'_, PyAny>,
    v: &Bound<'_, PyAny>,
    bundle: Option<&str>,
) -> PyResult<Issues> {
    let mut issues = Vec::new();
    for (attr, key, kind) in [
        ("item_id", "app_id", "ipa_item_id"),
        (
            "external_version_id",
            "external_version_id",
            "ipa_external_id",
        ),
    ] {
        let actual = info.getattr(attr)?;
        let stored = v.get_item(key)?;
        if !actual.eq(&stored)? {
            issues.push((kind, format!("в IPA {actual}, в базе {stored}")));
        }
    }
    if let Some(expected) = bundle {
        let actual = info.getattr("bundle_id")?;
        if !actual.eq(expected)? {
            issues.push((
                "ipa_bundle_id",
                format!("в IPA {actual}, в manifest {expected}"),
            ));
        }
    }
    Ok(issues)
}
