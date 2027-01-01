//! Queue selection and recovery for the web worker and nightly job.
use super::catalog::{active, db_history_refreshed_at};
use super::*;
use pyo3::exceptions::PyValueError;

exports!(
    db_take_job,
    db_start_job,
    db_finish_job,
    db_has_runnable,
    db_queue_waiting_reason,
    db_waiting_reason,
    db_android_waiting_reason,
    db_requeue_job,
    db_set_progress,
    db_removed_progress,
    db_requeue_running,
    db_fail_stale_updates,
    db_has_running,
    db_account_running,
    db_refresh_status,
    db_has_active_jobs,
    db_enqueue_android,
    db_take_android_job,
    db_job_payload,
    db_open_jobs,
    db_dismiss_job,
    db_card_jobs,
    db_paused_checks,
    db_active_for,
    db_has_active
);

const APPLE: &str = "account_id IN (SELECT id FROM accounts WHERE session='ok')";

// Reuse the public Play source-change predicate also used by web handlers.
fn runnable(py: Python<'_>) -> PyResult<String> {
    py.import("appshelf.android.db")?
        .getattr("RUNNABLE")?
        .extract()
}

#[pyfunction]
fn db_take_job<'py>(c: &Obj<'py>, kinds: Vec<String>) -> PyResult<Obj<'py>> {
    let marks = vec!["?"; kinds.len()].join(",");
    let job = c.one(&format!("SELECT * FROM jobs WHERE status='queued' AND kind IN ({marks}) AND {APPLE}
             ORDER BY CASE kind WHEN 'publish' THEN 0 WHEN 'refresh_history' THEN 1 ELSE 2 END,id LIMIT 1"), kinds)?;
    if !job.is_none() {
        c.run(
            "UPDATE jobs SET status='running' WHERE id=?",
            (number(&job, "id")?,),
        )?;
    }
    Ok(job)
}

#[pyfunction]
fn db_start_job(c: &Obj<'_>, aid: i64, kind: &str, app: i64, now: &str) -> PyResult<Option<i64>> {
    let cursor = c.run("INSERT INTO jobs (account_id, kind, app_id, status, created_at) SELECT ?, ?, ?, 'running', ?
                        WHERE EXISTS (SELECT 1 FROM apps WHERE account_id=? AND app_id=?)", (aid,kind,app,now,aid,app))?;
    if cursor.getattr("rowcount")?.is_truthy()? {
        cursor.getattr("lastrowid")?.extract()
    } else {
        Ok(None)
    }
}

fn table(android: bool) -> &'static str {
    if android { "android_jobs" } else { "jobs" }
}

#[pyfunction]
fn db_finish_job(
    c: &Obj<'_>,
    job: i64,
    status: &str,
    now: &str,
    error: &str,
    android: bool,
) -> PyResult<()> {
    c.run(
        &format!(
            "UPDATE {} SET status=?, finished_at=?, error=? WHERE id=?",
            table(android)
        ),
        (status, now, short_error(error), job),
    )?;
    Ok(())
}

#[pyfunction]
fn db_has_runnable(c: &Obj<'_>, kind: &str) -> PyResult<bool> {
    c.exists(
        &format!("SELECT 1 FROM jobs WHERE status='queued' AND kind=? AND {APPLE} LIMIT 1"),
        (kind,),
    )
}

#[pyfunction]
fn db_queue_waiting_reason(c: &Obj<'_>) -> PyResult<&'static str> {
    let running = c.one(
        "SELECT kind FROM jobs WHERE status='running' ORDER BY id LIMIT 1",
        (),
    )?;
    if !running.is_none() && text(&running, "kind")? == "check_removed" {
        Ok("Ждёт завершения проверки текущего приложения")
    } else if !running.is_none()
        || c.exists(
            "SELECT 1 FROM android_jobs WHERE status='running' LIMIT 1",
            (),
        )?
    {
        Ok("Ждёт завершения текущего задания")
    } else {
        Ok("В очереди — задания Apple и Android выполняются по очереди")
    }
}

#[pyfunction]
fn db_waiting_reason(c: &Obj<'_>, aid: i64, app: i64) -> PyResult<&'static str> {
    let row = c.one(
        "SELECT a.session FROM jobs j JOIN accounts a ON a.id=j.account_id
                     WHERE j.account_id=? AND j.app_id=? AND j.status='queued' LIMIT 1",
        (aid, app),
    )?;
    if row.is_none() {
        Ok("")
    } else if text(&row, "session")? != "ok" {
        Ok("Ждёт входа в Apple ID")
    } else {
        db_queue_waiting_reason(c)
    }
}

#[pyfunction]
fn db_android_waiting_reason(c: &Obj<'_>, sid: i64, package: &str) -> PyResult<&'static str> {
    let row = c.one(
        &format!(
            "SELECT {} AS runnable FROM android_jobs j
                              WHERE shelf_id=? AND package=? AND status='queued' LIMIT 1",
            runnable(c.py())?
        ),
        (sid, package),
    )?;
    if row.is_none() {
        Ok("")
    } else if flag(&row, "runnable")? {
        db_queue_waiting_reason(c)
    } else {
        Ok("Ждёт подключения Google Play")
    }
}

#[pyfunction]
fn db_requeue_job(c: &Obj<'_>, id: i64, android: bool) -> PyResult<()> {
    c.run(
        &format!("UPDATE {} SET status='queued' WHERE id=?", table(android)),
        (id,),
    )?;
    Ok(())
}

#[pyfunction]
fn db_set_progress(c: &Obj<'_>, id: i64, progress: &Obj<'_>) -> PyResult<()> {
    c.run(
        "UPDATE jobs SET progress=? WHERE id=?",
        (json_dump(c.py(), progress, true, false)?, id),
    )?;
    Ok(())
}

#[pyfunction]
fn db_removed_progress<'py>(
    c: &Obj<'py>,
    aid: i64,
) -> PyResult<(Option<Obj<'py>>, Option<Obj<'py>>)> {
    let current = c.one(
        "SELECT progress FROM jobs WHERE account_id=? AND kind='check_removed'
                         AND status IN ('queued','running') ORDER BY id DESC LIMIT 1",
        (aid,),
    )?;
    let last = c.one(
        "SELECT progress, finished_at FROM jobs WHERE account_id=? AND kind='check_removed'
                      AND status='done' AND progress!='' ORDER BY finished_at DESC,id DESC LIMIT 1",
        (aid,),
    )?;
    let progress = if current.is_none() || !flag(&current, "progress")? {
        None
    } else {
        Some(json_load(&current.get_item("progress")?)?)
    };
    let finished = if last.is_none() {
        None
    } else {
        let data = json_load(&last.get_item("progress")?)?;
        data.set_item("at", last.get_item("finished_at")?)?;
        Some(data)
    };
    Ok((progress, finished))
}

#[pyfunction]
fn db_requeue_running(c: &Obj<'_>, android: bool) -> PyResult<()> {
    if android {
        c.run(
            "UPDATE android_jobs SET status='queued' WHERE status='running'",
            (),
        )?;
        return Ok(());
    }
    c.run("UPDATE jobs SET status='cancelled', error='Apple ID удалён' WHERE status IN ('queued','running')
           AND NOT EXISTS (SELECT 1 FROM accounts a WHERE a.id=jobs.account_id)", ())?;
    c.run("UPDATE apps SET status='queued' WHERE (account_id,app_id) IN
           (SELECT account_id,app_id FROM jobs WHERE status='running' AND kind='publish' AND app_id IS NOT NULL)", ())?;
    c.run("UPDATE jobs SET status='queued' WHERE status='running' AND kind IN ('publish','refresh_history','check_removed')", ())?;
    c.run(
        "UPDATE apps SET
           status=CASE WHEN EXISTS (SELECT 1 FROM versions v WHERE v.account_id=apps.account_id
                AND v.app_id=apps.app_id AND v.role='current') THEN 'ok' ELSE 'error' END,
           last_error='предыдущая загрузка не завершилась'
           WHERE status IN ('queued','downloading') AND NOT EXISTS (
               SELECT 1 FROM jobs j WHERE j.account_id=apps.account_id AND j.app_id=apps.app_id
               AND j.kind IN ('publish','update') AND j.status IN ('queued','running'))",
        (),
    )?;
    Ok(())
}

#[pyfunction]
fn db_fail_stale_updates(c: &Obj<'_>, now: &str) -> PyResult<()> {
    c.run("UPDATE jobs SET status='error', finished_at=?, error='прервано' WHERE status='running' AND kind='update'", (now,))?;
    for row in c.all("SELECT a.account_id, a.app_id, EXISTS (SELECT 1 FROM versions v
                        WHERE v.account_id=a.account_id AND v.app_id=a.app_id AND v.role='current') AS has_current
                      FROM apps a WHERE a.status='downloading' AND NOT EXISTS (SELECT 1 FROM jobs j
                        WHERE j.account_id=a.account_id AND j.app_id=a.app_id
                        AND j.kind='publish' AND j.status IN ('queued','running'))", ())? {
        let (status,error) = if flag(&row,"has_current")? { ("ok","") } else { ("error","скачивание прервано") };
        c.run("UPDATE apps SET status=?, last_error=? WHERE account_id=? AND app_id=?",
              (status,error,number(&row,"account_id")?,number(&row,"app_id")?))?;
    }
    Ok(())
}

#[pyfunction]
fn db_has_running(c: &Obj<'_>, kind: &str) -> PyResult<bool> {
    c.exists(
        "SELECT 1 FROM jobs WHERE kind=? AND status='running' LIMIT 1",
        (kind,),
    )
}

#[pyfunction]
fn db_account_running(c: &Obj<'_>, aid: i64) -> PyResult<bool> {
    c.exists(
        "SELECT 1 FROM jobs WHERE account_id=? AND status='running' LIMIT 1",
        (aid,),
    )
}

#[pyfunction]
fn db_refresh_status(c: &Obj<'_>, aid: i64) -> PyResult<(&'static str, String, String)> {
    let kind = if active(c, aid, "refresh_history", None)? {
        "refresh_history"
    } else if active(c, aid, "check_removed", None)? {
        "check_removed"
    } else {
        ""
    };
    let row = c.one(
        "SELECT status,error,finished_at FROM jobs WHERE account_id=? AND kind='refresh_history'
                     AND status IN ('done','error') ORDER BY id DESC LIMIT 1",
        (aid,),
    )?;
    if !row.is_none() && text(&row, "status")? == "error" {
        let at = text(&row, "finished_at")?;
        if at > db_history_refreshed_at(c, aid)? {
            return Ok((kind, text(&row, "error")?, at));
        }
    }
    Ok((kind, String::new(), String::new()))
}

#[pyfunction]
fn db_has_active_jobs(c: &Obj<'_>, aid: i64) -> PyResult<bool> {
    c.exists(
        &format!(
            "SELECT 1 FROM jobs WHERE account_id=? AND (status='running' OR
                       (status='queued' AND {APPLE})) LIMIT 1"
        ),
        (aid,),
    )
}

#[pyfunction]
fn db_enqueue_android(
    c: &Obj<'_>,
    sid: i64,
    kind: &str,
    now: &str,
    package: &str,
    payload: &Obj<'_>,
) -> PyResult<i64> {
    let json = if payload.is_truthy()? {
        json_dump(c.py(), payload, false, false)?
    } else {
        String::new()
    };
    let cursor = c.run(
        "INSERT INTO android_jobs (shelf_id, kind, package, payload, status, created_at)
                        SELECT ?, ?, ?, ?, 'queued', ? FROM android_shelves s WHERE s.id=?
                        AND (s.user_id IS NULL OR EXISTS (SELECT 1 FROM users WHERE id=s.user_id))",
        (sid, kind, package, json, now, sid),
    )?;
    if !cursor.getattr("rowcount")?.is_truthy()? {
        return Err(db_error(c.py(), "AppGone", "полка удалена")?);
    }
    cursor.getattr("lastrowid")?.extract()
}

#[pyfunction]
fn db_take_android_job<'py>(c: &Obj<'py>) -> PyResult<Obj<'py>> {
    let job = c.one(
        &format!(
            "SELECT * FROM android_jobs j WHERE status='queued' AND {} ORDER BY id LIMIT 1",
            runnable(c.py())?
        ),
        (),
    )?;
    if !job.is_none() {
        c.run(
            "UPDATE android_jobs SET status='running' WHERE id=?",
            (number(&job, "id")?,),
        )?;
    }
    Ok(job)
}

#[pyfunction]
fn db_job_payload<'py>(job: &Obj<'py>) -> PyResult<Obj<'py>> {
    let raw = job.get_item("payload")?;
    if raw.is_truthy()? {
        match json_load(&raw) {
            Ok(value) if value.is_instance_of::<PyDict>() => return Ok(value),
            Err(err) if !err.is_instance_of::<PyValueError>(job.py()) => return Err(err),
            _ => {}
        }
    }
    Ok(PyDict::new(job.py()).into_any())
}

#[pyfunction]
fn db_open_jobs<'py>(c: &Obj<'py>, sid: i64) -> PyResult<Vec<Obj<'py>>> {
    c.all(
        "SELECT * FROM android_jobs WHERE shelf_id=? AND kind IN ('add','upload','copy')
           AND status IN ('queued','running','error') ORDER BY id",
        (sid,),
    )
}

#[pyfunction]
fn db_dismiss_job(c: &Obj<'_>, sid: i64, id: i64) -> PyResult<bool> {
    c.changed(
        "UPDATE android_jobs SET status='dismissed' WHERE id=? AND shelf_id=? AND status='error'",
        (id, sid),
    )
}

#[pyfunction]
fn db_card_jobs<'py>(c: &Obj<'py>, sid: i64) -> PyResult<Obj<'py>> {
    c.run("SELECT j.* FROM android_jobs j JOIN android_apps a ON a.shelf_id=j.shelf_id AND a.package=j.package
           WHERE j.shelf_id=? AND (j.status IN ('queued','running') OR j.id IN (
             SELECT MAX(id) FROM android_jobs WHERE shelf_id=? AND (
               kind='copy' OR kind='check' AND CASE WHEN json_valid(payload)
                   THEN json_type(payload,'$.source_change') IS NOT NULL ELSE 0 END)
             GROUP BY package, kind
           ) AND j.status IN ('error','done') AND j.created_at>=a.published_at)
           ORDER BY j.id", (sid,sid))
}

#[pyfunction]
fn db_paused_checks(c: &Obj<'_>, sid: i64, package: &str) -> PyResult<Vec<i64>> {
    c.all(
        &format!(
            "SELECT j.id FROM android_jobs j WHERE j.shelf_id=? AND j.package=?
           AND j.status='queued' AND j.kind='check' AND NOT ({})",
            runnable(c.py())?
        ),
        (sid, package),
    )?
    .iter()
    .map(|r| number(r, "id"))
    .collect()
}

#[pyfunction]
fn db_active_for(c: &Obj<'_>, sid: i64, package: &str) -> PyResult<bool> {
    c.exists("SELECT 1 FROM android_jobs WHERE shelf_id=? AND package=? AND status IN ('queued','running') LIMIT 1",
             (sid,package))
}

#[pyfunction]
fn db_has_active(c: &Obj<'_>, sid: i64) -> PyResult<bool> {
    c.exists(
        "SELECT 1 FROM android_jobs WHERE shelf_id=? AND status IN ('queued','running') LIMIT 1",
        (sid,),
    )
}
