use pyo3::{
    prelude::*,
    types::{PyDict, PyList},
};

fn rows<'py>(c: &Bound<'py, PyAny>, sql: &str, id: i64) -> PyResult<Bound<'py, PyAny>> {
    c.call_method1("execute", (sql, (id,)))?
        .call_method0("fetchall")
}

fn snapshots(
    c: &Bound<'_, PyAny>,
    store: &Bound<'_, PyAny>,
    sql: &str,
    id: i64,
) -> PyResult<Vec<String>> {
    let mut keys = Vec::new();
    for row in rows(c, sql, id)?.try_iter()? {
        keys.push(store.call_method1("version_snapshot", (row?,))?.extract()?);
    }
    keys.sort();
    Ok(keys)
}

#[pyfunction]
fn account_removal(
    c: &Bound<'_, PyAny>,
    store: &Bound<'_, PyAny>,
    uid: i64,
    aid: Option<i64>,
    gid: Option<i64>,
    accounts: (Vec<i64>, Vec<i64>),
    shelf: Option<i64>,
) -> PyResult<(String, bool, usize, usize)> {
    let (mut apple, mut google) = accounts;
    apple.sort_unstable();
    google.sort_unstable();
    let last = apple.len() + google.len() == 1;
    let mut apps = Vec::new();
    let mut versions = Vec::new();
    if let Some(sid) = shelf.filter(|_| last) {
        for row in rows(c, "SELECT package FROM android_apps WHERE shelf_id=?", sid)?.try_iter()? {
            apps.push(row?.get_item(0)?.extract::<String>()?);
        }
        apps.sort();
        versions = snapshots(
            c,
            store,
            "SELECT * FROM android_versions WHERE shelf_id=?",
            sid,
        )?;
    }
    let mut affected = Vec::new();
    if let Some(g) = gid.filter(|&id| id != 0) {
        for row in rows(c,"SELECT shelf_id, package FROM android_apps WHERE source='play' AND google_account_id=?",g)?.try_iter()? {
            let item=row?;
            affected.push((item.get_item(0)?.extract::<i64>()?,item.get_item(1)?.extract::<String>()?));
        }
        affected.sort();
    }
    let ipa = match aid.filter(|&id| id != 0) {
        Some(id) => snapshots(c, store, "SELECT * FROM versions WHERE account_id=?", id)?,
        None => Vec::new(),
    };
    let value = store.call_method1(
        "snapshot",
        ((
            uid, aid, gid, apple, google, shelf, &apps, versions, &affected, ipa,
        ),),
    )?;
    Ok((value.extract()?, last, apps.len(), affected.len()))
}

type ShelfIdentity = (i64, String, String);

#[pyfunction]
fn user_removal(
    c: &Bound<'_, PyAny>,
    store: &Bound<'_, PyAny>,
    uid: i64,
    mut apple: Vec<ShelfIdentity>,
    mut google: Vec<i64>,
    shelf: Option<ShelfIdentity>,
) -> PyResult<(String, usize, usize)> {
    apple.sort();
    google.sort_unstable();
    let apps = PyList::empty(c.py());
    let mut versions = Vec::new();
    for (aid, _, _) in &apple {
        for row in rows(c, "SELECT app_id FROM apps WHERE account_id=?", *aid)?.try_iter()? {
            apps.append((aid, row?.get_item(0)?))?;
        }
        versions.extend(snapshots(
            c,
            store,
            "SELECT * FROM versions WHERE account_id=?",
            *aid,
        )?);
    }
    if let Some((id, _, _)) = &shelf {
        for row in rows(c, "SELECT package FROM android_apps WHERE shelf_id=?", *id)?.try_iter()? {
            apps.append((0, row?.get_item(0)?))?;
        }
        versions.extend(snapshots(
            c,
            store,
            "SELECT * FROM android_versions WHERE shelf_id=?",
            *id,
        )?);
    }
    apps.sort()?;
    versions.sort();
    let value = store.call_method1("snapshot", ((uid, apple, google, shelf, &apps, &versions),))?;
    Ok((value.extract()?, apps.len(), versions.len()))
}

#[pyfunction]
fn link_space<'py>(
    c: &Bound<'py, PyAny>,
    src: i64,
    dst: i64,
    selected: Vec<i64>,
    destination: &Bound<'py, PyAny>,
    free: &Bound<'py, PyAny>,
    reserve: u64,
) -> PyResult<Option<Bound<'py, PyDict>>> {
    let versions = c
        .call_method1(
            "execute",
            (
                "SELECT v.* FROM android_versions v JOIN android_apps a \
        ON a.shelf_id=v.shelf_id AND a.package=v.package WHERE v.shelf_id=? AND NOT EXISTS (\
        SELECT 1 FROM android_apps b WHERE b.shelf_id=? AND b.package=v.package)",
                (src, dst),
            ),
        )?
        .call_method0("fetchall")?;
    for id in selected {
        let v = c
            .call_method1(
                "execute",
                (
                    "SELECT * FROM android_versions WHERE shelf_id=? AND id=?",
                    (src, id),
                ),
            )?
            .call_method0("fetchone")?;
        if v.is_none() {
            return Ok(None);
        }
        versions.call_method1("append", (v,))?;
    }
    let (mut copied, mut reused, mut required) = (0, 0, 0_u64);
    for v in versions.try_iter()? {
        let v = v?;
        let location = destination.call1((&v,))?;
        if location.get_item(2)?.is_truthy()? {
            reused += 1;
        } else {
            copied += 1;
            let source = location.get_item(0)?;
            let icon = source
                .call_method1("joinpath", ("icon.png",))?
                .call_method0("stat")?
                .getattr("st_size")?
                .extract::<u64>()?;
            required = required
                .saturating_add(v.get_item("size")?.extract::<u64>()?)
                .saturating_add(icon);
        }
    }
    let available = free.call0()?.extract::<u64>()?;
    let result = PyDict::new(c.py());
    result.set_item("copied", copied)?;
    result.set_item("reused", reused)?;
    result.set_item("required", required)?;
    result.set_item("free", available)?;
    result.set_item(
        "fits",
        required == 0
            || available
                .checked_sub(required)
                .is_some_and(|v| v >= reserve),
    )?;
    Ok(Some(result))
}

#[pyfunction]
fn retry_job(
    c: &Bound<'_, PyAny>,
    table: &str,
    job_id: i64,
    store: &Bound<'_, PyAny>,
    db: &Bound<'_, PyAny>,
    fetch: &Bound<'_, PyAny>,
    now: &Bound<'_, PyAny>,
) -> PyResult<()> {
    let sql = match table {
        "jobs" => "SELECT * FROM jobs WHERE id=? AND status IN ('queued','running')",
        "android_jobs" => {
            "SELECT * FROM android_jobs WHERE id=? AND status IN ('queued','running')"
        }
        _ => return Err(pyo3::exceptions::PyValueError::new_err("Unknown job table")),
    };
    let job = c
        .call_method1("execute", (sql, (job_id,)))?
        .call_method0("fetchone")?;
    if job.is_none() {
        return Ok(());
    }
    if table == "jobs" {
        store.call_method1("requeue_job", (c, job_id))?;
        let app = job.get_item("app_id")?;
        if !app.is_none() {
            store.call_method1(
                "set_app_status",
                (c, job.get_item("account_id")?, app, "queued"),
            )?;
        }
        return Ok(());
    }
    let shelf = job.get_item("shelf_id")?;
    let pkg = job.get_item("package")?;
    if job.get_item("kind")?.eq("upload")?
        && !super::worker::upload_available(
            c.py(),
            &job.get_item("payload")?
                .extract::<Option<String>>()?
                .unwrap_or_default(),
            false,
        )
    {
        let message = fetch.getattr("UPLOAD_LOST")?;
        db.call_method1("finish_job", (c, job_id, "error", now.call0()?, &message))?;
        if pkg.is_truthy()? {
            let error = fetch.call_method1("SourceError", (message,))?;
            fetch.call_method1("app_failed", (c, shelf, pkg, error, now.call0()?))?;
        }
    } else {
        db.call_method1("requeue_job", (c, job_id))?;
        if pkg.is_truthy()? {
            db.call_method1("set_status", (c, shelf, pkg, "queued"))?;
        }
    }
    Ok(())
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(account_removal, m)?)?;
    m.add_function(wrap_pyfunction!(user_removal, m)?)?;
    m.add_function(wrap_pyfunction!(link_space, m)?)?;
    m.add_function(wrap_pyfunction!(retry_job, m)?)?;
    Ok(())
}
