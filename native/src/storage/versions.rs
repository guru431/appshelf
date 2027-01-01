//! Confirmation hashes, slot rotation and changes guarded by a snapshot.
//! Return directory names only after all matching database changes succeeded.
use super::*;
use pyo3::exceptions::PyKeyError;
use pyo3::types::PyList;

exports!(
    db_snapshot,
    db_version_snapshot,
    db_removal_snapshot,
    db_pin_snapshot,
    db_pin_drops,
    db_pin_version,
    db_remove_version,
    db_remove_app,
    db_version_space,
    db_add_ipa,
    db_repair_ipa,
    db_rotate_apk,
    db_app_removal,
    db_old_version,
    db_version_row,
    db_pinned_versions,
);

// Preserve json.dumps defaults (including ASCII escapes and whitespace) so a
// confirmation generated before a restart works after switching engines.
#[pyfunction]
fn db_snapshot(value: &Obj<'_>) -> PyResult<String> {
    let encoded = value.py().import("json")?.call_method1("dumps", (value,))?;
    Ok(digest(&encoded.extract::<String>()?))
}

#[pyfunction]
fn db_version_snapshot(row: &Obj<'_>) -> PyResult<String> {
    let fields = ["id", "dir", "sha256", "downloaded_at", "role", "pinned"];
    let values = fields.map(|k| row.get_item(k));
    db_snapshot(PyList::new(row.py(), values.into_iter().collect::<PyResult<Vec<_>>>()?)?.as_any())
}

fn fingerprints(rows: &[Obj<'_>]) -> PyResult<Vec<String>> {
    rows.iter().map(db_version_snapshot).collect()
}

#[pyfunction]
fn db_removal_snapshot(
    owner: i64,
    key: &Obj<'_>,
    app: &Obj<'_>,
    versions: Vec<Obj<'_>>,
) -> PyResult<String> {
    let data = (
        owner,
        key,
        app.get_item("published_at")?,
        fingerprints(&versions)?,
    );
    db_snapshot(data.into_pyobject(key.py())?.as_any())
}

#[pyfunction]
fn db_pin_snapshot(row: &Obj<'_>, pinned: Vec<Obj<'_>>) -> PyResult<String> {
    let mut hashes = fingerprints(&pinned)?;
    hashes.sort_unstable();
    db_snapshot(
        (db_version_snapshot(row)?, hashes)
            .into_pyobject(row.py())?
            .as_any(),
    )
}

#[pyfunction]
fn db_pin_drops<'py>(
    row: &Obj<'py>,
    pinned: Vec<Obj<'py>>,
    unpin: bool,
) -> PyResult<Vec<Obj<'py>>> {
    let mut dropped = Vec::new();
    for old in pinned {
        if text(&old, "role")? == "kept"
            && (if unpin {
                number(&old, "id")? == number(row, "id")?
            } else {
                !flag(row, "pinned")?
            })
        {
            dropped.push(old);
        }
    }
    Ok(dropped)
}

#[pyfunction]
fn db_pinned_versions<'py>(
    c: &Obj<'py>,
    owner: i64,
    key: &Obj<'py>,
    android: bool,
) -> PyResult<Vec<Obj<'py>>> {
    let query = if android {
        "SELECT * FROM android_versions WHERE shelf_id=? AND package=? AND pinned ORDER BY id"
    } else {
        "SELECT * FROM versions WHERE account_id=? AND app_id=? AND pinned"
    };
    c.all(query, (owner, key))
}

#[pyfunction]
fn db_version_row<'py>(
    c: &Obj<'py>,
    owner: i64,
    key: &Obj<'py>,
    id: i64,
    android: bool,
) -> PyResult<Obj<'py>> {
    let query = if android {
        "SELECT * FROM android_versions WHERE id=? AND shelf_id=? AND package=? AND role IN ('current','previous','kept')"
    } else {
        "SELECT * FROM versions WHERE id=? AND account_id=? AND app_id=?"
    };
    c.one(query, (id, owner, key))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn db_pin_version(
    c: &Obj<'_>,
    owner: i64,
    key: &Obj<'_>,
    id: i64,
    android: bool,
    unpin: bool,
    confirm_drop: bool,
    snapshot: Option<&str>,
) -> PyResult<Option<Vec<String>>> {
    let row = db_version_row(c, owner, key, id, android)?;
    if row.is_none() {
        return Ok(None);
    }
    let pinned = db_pinned_versions(c, owner, key, android)?;
    if let Some(expected) = snapshot
        && (expected != db_pin_snapshot(&row, pinned.clone())?
            || (!android
                && !confirm_drop
                && !db_pin_drops(&row, pinned.clone(), unpin)?.is_empty()))
    {
        return Ok(None);
    }
    let mut dirs = Vec::new();
    if android {
        if !unpin {
            c.run(
                "UPDATE android_versions SET pinned=0 WHERE shelf_id=? AND package=? AND pinned",
                (owner, key),
            )?;
        }
        c.run(
            "UPDATE android_versions SET pinned=? WHERE id=?",
            (!unpin, id),
        )?;
    } else {
        let release = match (unpin, flag(&row, "pinned")?) {
            (true, true) => vec![row],
            (false, false) => pinned,
            _ => Vec::new(),
        };
        for previous in release {
            let old_id = number(&previous, "id")?;
            if text(&previous, "role")? == "kept" {
                c.run("DELETE FROM versions WHERE id=?", (old_id,))?;
                dirs.push(text(&previous, "dir")?);
            } else {
                c.run("UPDATE versions SET pinned=0 WHERE id=?", (old_id,))?;
            }
        }
        if !unpin {
            c.run("UPDATE versions SET pinned=1 WHERE id=?", (id,))?;
        }
    }
    Ok(Some(dirs))
}

#[pyfunction]
fn db_old_version<'py>(
    c: &Obj<'py>,
    owner: i64,
    key: &Obj<'py>,
    id: i64,
    android: bool,
) -> PyResult<Obj<'py>> {
    let query = if android {
        "SELECT v.*, a.name AS app_name FROM android_versions v JOIN android_apps a
         ON a.shelf_id=v.shelf_id AND a.package=v.package
         WHERE v.id=? AND v.shelf_id=? AND v.package=? AND v.role IN ('previous', 'kept')"
    } else {
        "SELECT v.*, a.name AS app_name FROM versions v JOIN apps a
         ON a.account_id=v.account_id AND a.app_id=v.app_id
         WHERE v.id=? AND v.account_id=? AND v.app_id=? AND v.role IN ('previous', 'kept')"
    };
    c.one(query, (id, owner, key))
}

#[pyfunction]
fn db_remove_version(
    c: &Obj<'_>,
    owner: i64,
    key: &Obj<'_>,
    id: i64,
    android: bool,
    snapshot: &str,
) -> PyResult<Option<Vec<String>>> {
    let row = db_old_version(c, owner, key, id, android)?;
    if row.is_none() || db_version_snapshot(&row)? != snapshot {
        return Ok(None);
    }
    let sql = if android {
        "DELETE FROM android_versions WHERE id=?"
    } else {
        "DELETE FROM versions WHERE id=?"
    };
    c.run(sql, (id,))?;
    Ok(Some(vec![text(&row, "dir")?]))
}

#[pyfunction]
fn db_app_removal<'py>(
    c: &Obj<'py>,
    owner: i64,
    key: &Obj<'py>,
    android: bool,
) -> PyResult<(Obj<'py>, Vec<Obj<'py>>)> {
    let (app, versions) = if android {
        (
            "SELECT * FROM android_apps WHERE shelf_id=? AND package=?",
            "SELECT * FROM android_versions WHERE shelf_id=? AND package=? ORDER BY version_code DESC, id DESC",
        )
    } else {
        (
            "SELECT * FROM apps WHERE account_id=? AND app_id=?",
            "SELECT * FROM versions WHERE account_id=? AND app_id=? ORDER BY id",
        )
    };
    Ok((c.one(app, (owner, key))?, c.all(versions, (owner, key))?))
}

pub(super) const ANDROID_STATE: [&str; 5] = [
    "rejected",
    "pending",
    "updated",
    "whatsnew",
    "pending_source",
];

#[pyfunction]
fn db_remove_app(
    c: &Obj<'_>,
    owner: i64,
    key: &Obj<'_>,
    android: bool,
    snapshot: Option<&str>,
) -> PyResult<Option<Vec<String>>> {
    let (app, versions) = db_app_removal(c, owner, key, android)?;
    if app.is_none() {
        return Ok(None);
    }
    let dirs = versions
        .iter()
        .map(|r| text(r, "dir"))
        .collect::<PyResult<Vec<_>>>()?;
    if let Some(hash) = snapshot
        && hash != db_removal_snapshot(owner, key, &app, versions)?
    {
        return Ok(None);
    }
    if android {
        let package: String = key.extract()?;
        c.run(
            "DELETE FROM android_versions WHERE shelf_id=? AND package=?",
            (owner, key),
        )?;
        c.run(
            "DELETE FROM android_apps WHERE shelf_id=? AND package=?",
            (owner, key),
        )?;
        for tag in ANDROID_STATE {
            c.run(
                "DELETE FROM state WHERE key=?",
                (format!("android_{tag}:{owner}:{package}"),),
            )?;
        }
        c.run(
            "UPDATE android_jobs SET status='cancelled', error='снято с полки'
               WHERE shelf_id=? AND package=? AND status='queued'",
            (owner, key),
        )?;
    } else {
        c.run(
            "DELETE FROM versions WHERE account_id=? AND app_id=?",
            (owner, key),
        )?;
        c.run(
            "DELETE FROM apps WHERE account_id=? AND app_id=?",
            (owner, key),
        )?;
        c.run(
            "UPDATE jobs SET status='cancelled', error='снято с публикации'
               WHERE account_id=? AND app_id=? AND status='queued'",
            (owner, key),
        )?;
    }
    Ok(Some(dirs))
}

#[pyfunction]
pub(super) fn db_version_space<'py>(rows: &Obj<'py>) -> PyResult<Bound<'py, PyDict>> {
    let mut sizes = [0i128; 7];
    for row in rows.try_iter()? {
        let row = row?;
        let size = i128::from(number(&row, "size")?);
        let role = text(&row, "role")?;
        let bucket = match role.as_str() {
            "current" => 0,
            "previous" => 1,
            "kept" => 2,
            "pending" | "candidate" => 3,
            _ => return Err(PyKeyError::new_err(role)),
        };
        sizes[bucket] += size;
        if flag(&row, "pinned")? {
            sizes[4] += size;
        } else if matches!(bucket, 1 | 2) {
            sizes[6] += size;
        }
        if row.call_method0("keys")?.contains("source")? && text(&row, "source")? == "upload" {
            sizes[5] += size;
        }
    }
    let report = PyDict::new(rows.py());
    for (name, value) in [
        "current", "previous", "kept", "pending", "pinned", "upload", "rotation",
    ]
    .into_iter()
    .zip(sizes)
    {
        report.set_item(name, value)?;
    }
    Ok(report)
}

fn rotate(
    c: &Obj<'_>,
    owner: i64,
    key: &Obj<'_>,
    apk: Option<i64>,
    keep_history: bool,
) -> PyResult<Vec<String>> {
    let mut dirs = Vec::new();
    let (table, item, expired) = if apk.is_some() {
        (
            "android_versions",
            "shelf_id=? AND package=?",
            "role IN ('previous', 'kept')",
        )
    } else {
        ("versions", "account_id=? AND app_id=?", "role='previous'")
    };
    if !keep_history {
        let clause = format!("FROM {table} WHERE {item} AND {expired} AND NOT pinned");
        let old = c.all(&format!("SELECT dir {clause}"), (owner, key))?;
        dirs = old
            .iter()
            .map(|r| text(r, "dir"))
            .collect::<PyResult<Vec<_>>>()?;
        c.run(&format!("DELETE {clause}"), (owner, key))?;
    }
    c.run(
        &format!("UPDATE {table} SET role='kept' WHERE {item} AND role='previous'"),
        (owner, key),
    )?;
    let updated = c.changed(
        &format!("UPDATE {table} SET role='previous' WHERE {item} AND role='current'"),
        (owner, key),
    )?;
    if let Some(code) = apk.filter(|_| updated) {
        let package: String = key.extract()?;
        c.run(
            "INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
            (
                format!("android_updated:{owner}:{package}"),
                code.to_string(),
            ),
        )?;
    }
    Ok(dirs)
}

#[pyfunction]
pub(super) fn db_rotate_apk(
    c: &Obj<'_>,
    sid: i64,
    package: &str,
    code: i64,
    keep_history: bool,
) -> PyResult<Vec<String>> {
    rotate(
        c,
        sid,
        package.into_pyobject(c.py())?.as_any(),
        Some(code),
        keep_history,
    )
}

#[pyfunction]
fn db_add_ipa(c: &Obj<'_>, aid: i64, app: i64, v: &Obj<'_>, now: &str) -> PyResult<Vec<String>> {
    if !c.exists(
        "SELECT 1 FROM apps WHERE account_id=? AND app_id=?",
        (aid, app),
    )? {
        return Err(db_error(c.py(), "AppGone", app)?);
    }
    let dirs = rotate(c, aid, app.into_pyobject(c.py())?.as_any(), None, false)?;
    c.run(
        "INSERT INTO versions (account_id, app_id, version, build, external_version_id, min_ios,
           device_family, size, dir, downloaded_at, built, sha256, role)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'current')",
        (
            aid,
            app,
            v.getattr("version")?,
            v.getattr("build")?,
            v.getattr("external_version_id")?,
            v.getattr("min_ios")?,
            v.getattr("device_family")?,
            v.getattr("size")?,
            v.getattr("dir")?,
            now,
            v.getattr("built")?,
            v.getattr("sha256")?,
        ),
    )?;
    c.run(
        "UPDATE apps SET status='ok', last_error='' WHERE account_id=? AND app_id=?",
        (aid, app),
    )?;
    Ok(dirs)
}

#[pyfunction]
fn db_repair_ipa(c: &Obj<'_>, aid: i64, app: i64, previous: &Obj<'_>, v: &Obj<'_>) -> PyResult<()> {
    if !c.changed("UPDATE versions SET version=?, build=?, min_ios=?, device_family=?, size=?, dir=?, built=?, sha256=?
                   WHERE id=? AND account_id=? AND app_id=? AND role='current' AND dir=?",
                  (v.getattr("version")?,v.getattr("build")?,v.getattr("min_ios")?,v.getattr("device_family")?,
                   v.getattr("size")?,v.getattr("dir")?,v.getattr("built")?,v.getattr("sha256")?,
                   previous.get_item("id")?,aid,app,previous.get_item("dir")?))? {
        return Err(db_error(c.py(),"AppGone", app)?);
    }
    c.run(
        "UPDATE apps SET status='ok', last_error='' WHERE account_id=? AND app_id=?",
        (aid, app),
    )?;
    Ok(())
}
