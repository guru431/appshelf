//! Apple purchase history, licensing, publication and update scheduling.
use super::*;
use std::collections::{BTreeMap, HashSet};

exports!(
    db_upsert_purchases,
    db_list_purchases,
    db_has_purchase,
    db_history_refreshed_at,
    db_publish,
    db_has_app,
    db_no_license_ids,
    db_mark_no_license,
    db_removed_retry_allowed,
    db_removed_retry_status,
    db_mark_removed_retry,
    db_clear_removed_retry,
    db_clear_no_license,
    db_set_purchase_version,
    db_confirm_license,
    db_add_known,
    db_unconfirmed,
    db_drop_purchase,
    db_fill_names,
    db_retry,
    db_check_update,
    db_check_updates,
    db_updated_ids,
    db_apps_to_check,
    db_set_app_status,
    db_set_checked,
    db_current_version,
    db_dir_in_use,
    db_shelf_size,
    db_delete_shelf,
    db_enqueue_once
);

pub(super) fn require_account(c: &Obj<'_>, aid: i64) -> PyResult<()> {
    if !c.exists("SELECT 1 FROM accounts WHERE id=?", (aid,))? {
        return Err(db_error(c.py(), "AccountGone", aid)?);
    }
    Ok(())
}

pub(super) fn active(c: &Obj<'_>, aid: i64, kind: &str, app: Option<i64>) -> PyResult<bool> {
    c.exists(
        "SELECT 1 FROM jobs WHERE account_id=? AND kind=? AND app_id IS ?
              AND status IN ('queued', 'running')",
        (aid, kind, app),
    )
}

fn enqueue(c: &Obj<'_>, aid: i64, kind: &str, app: Option<i64>, now: &str) -> PyResult<()> {
    c.run("INSERT INTO jobs (account_id, kind, app_id, status, created_at) VALUES (?, ?, ?, 'queued', ?)",
          (aid,kind,app,now))?;
    Ok(())
}

#[pyfunction]
fn db_enqueue_once(
    c: &Obj<'_>,
    aid: i64,
    kind: &str,
    app: Option<i64>,
    now: &str,
) -> PyResult<bool> {
    require_account(c, aid)?;
    if active(c, aid, kind, app)? {
        return Ok(false);
    }
    enqueue(c, aid, kind, app, now)?;
    Ok(true)
}

fn requeue(c: &Obj<'_>, aid: i64, app: i64, now: &str, retry: bool) -> PyResult<bool> {
    let states = if retry {
        "('nolicense', 'error')"
    } else {
        "('nolicense')"
    };
    if !c.changed(
        &format!(
            "UPDATE apps SET status='queued', last_error='' WHERE account_id=? AND app_id=?
                            AND status IN {states}"
        ),
        (aid, app),
    )? {
        return Ok(false);
    }
    if !active(c, aid, "publish", Some(app))? {
        enqueue(c, aid, "publish", Some(app), now)?;
    }
    Ok(true)
}

#[pyfunction]
fn db_upsert_purchases(c: &Obj<'_>, aid: i64, items: &Obj<'_>, now: &str) -> PyResult<usize> {
    require_account(c, aid)?;
    c.run("UPDATE accounts SET history_at=? WHERE id=?", (now, aid))?;
    let int = c.py().import("builtins")?.getattr("int")?;
    let mut records = Vec::new();
    let mut ids = Vec::new();
    for item in items.try_iter()? {
        let item = item?;
        let raw = item.call_method1("get", ("id",))?;
        if !raw.is_truthy()? {
            continue;
        }
        let app = int.call1((raw,))?.extract::<i64>()?;
        if app <= 0 {
            continue;
        }
        let value = |field: &str| {
            item.call_method1("get", (field, ""))?
                .str()?
                .extract::<String>()
        };
        records.push((
            aid,
            app,
            value("bundleId")?,
            value("name")?,
            value("purchaseDate")?,
            now,
            value("version")?,
        ));
        ids.push((aid, app));
    }
    if ids.is_empty() {
        return Ok(0);
    }
    c.call_method1("executemany", (
        "INSERT INTO purchases (account_id, app_id, bundle_id, name, purchase_date, refreshed_at, version, source)
         VALUES (?, ?, ?, ?, ?, ?, ?, 'daap')
         ON CONFLICT(account_id, app_id) DO UPDATE SET bundle_id=excluded.bundle_id,
           name=excluded.name, purchase_date=excluded.purchase_date, refreshed_at=excluded.refreshed_at,
           version=excluded.version, source='daap', version_at=''", records))?;
    for table in ["removed_checks", "removed_retries"] {
        c.call_method1(
            "executemany",
            (
                format!("DELETE FROM {table} WHERE account_id=? AND app_id=?"),
                &ids,
            ),
        )?;
    }
    let blocked = c
        .all(
            "SELECT app_id FROM apps WHERE account_id=? AND status='nolicense'",
            (aid,),
        )?
        .iter()
        .map(|r| number(r, "app_id"))
        .collect::<PyResult<HashSet<_>>>()?;
    for &(_, app) in &ids {
        if blocked.contains(&app) {
            requeue(c, aid, app, now, false)?;
        }
    }
    Ok(ids.len())
}

#[pyfunction]
fn db_list_purchases<'py>(c: &Obj<'py>, aid: i64) -> PyResult<Vec<Obj<'py>>> {
    c.all(
        "SELECT p.*, a.app_id IS NOT NULL AS published FROM purchases p
           LEFT JOIN apps a ON a.account_id=p.account_id AND a.app_id=p.app_id
           WHERE p.account_id=? ORDER BY p.purchase_date DESC, p.name",
        (aid,),
    )
}

#[pyfunction]
fn db_has_purchase(c: &Obj<'_>, aid: i64, app: i64) -> PyResult<bool> {
    c.exists(
        "SELECT 1 FROM purchases WHERE account_id=? AND app_id=?",
        (aid, app),
    )
}

#[pyfunction]
pub(super) fn db_history_refreshed_at(c: &Obj<'_>, aid: i64) -> PyResult<String> {
    let row = c.one("SELECT history_at FROM accounts WHERE id=?", (aid,))?;
    if row.is_none() {
        Ok(String::new())
    } else {
        text(&row, "history_at")
    }
}

#[pyfunction]
fn db_publish(c: &Obj<'_>, aid: i64, app: i64, now: &str) -> PyResult<bool> {
    if !c.changed("INSERT OR IGNORE INTO apps (account_id, app_id, name, bundle_id, published_at, status)
                   SELECT account_id, app_id, name, bundle_id, ?, 'queued' FROM purchases WHERE account_id=? AND app_id=?",
                  (now,aid,app))? {
        return Ok(false);
    }
    enqueue(c, aid, "publish", Some(app), now)?;
    Ok(true)
}

#[pyfunction]
fn db_has_app(c: &Obj<'_>, aid: i64, app: i64) -> PyResult<bool> {
    c.exists(
        "SELECT 1 FROM apps WHERE account_id=? AND app_id=?",
        (aid, app),
    )
}

#[pyfunction]
fn db_no_license_ids(c: &Obj<'_>, aid: i64) -> PyResult<HashSet<i64>> {
    c.all(
        "SELECT app_id FROM removed_checks WHERE account_id=?",
        (aid,),
    )?
    .iter()
    .map(|r| number(r, "app_id"))
    .collect()
}

#[pyfunction]
fn db_mark_no_license(c: &Obj<'_>, aid: i64, app: i64, now: &str) -> PyResult<bool> {
    if !c.changed("INSERT INTO removed_checks (account_id, app_id, checked_at) SELECT ?, ?, ?
                   WHERE EXISTS (SELECT 1 FROM accounts WHERE id=?)
                   AND NOT EXISTS (SELECT 1 FROM purchases WHERE account_id=? AND app_id=? AND source='daap')
                   ON CONFLICT(account_id, app_id) DO UPDATE SET checked_at=excluded.checked_at",
                  (aid,app,now,aid,aid,app))? {
        require_account(c,aid)?;
        return Ok(false);
    }
    db_clear_removed_retry(c, aid, app)?;
    Ok(true)
}

#[pyfunction]
fn db_removed_retry_allowed(
    c: &Obj<'_>,
    aid: i64,
    app: i64,
    session: &str,
    now: &str,
) -> PyResult<bool> {
    let row = c.one(
        "SELECT * FROM removed_retries WHERE account_id=? AND app_id=?",
        (aid, app),
    )?;
    Ok(row.is_none()
        || now >= text(&row, "retry_at")?.as_str()
        || (session != text(&row, "session_at")? && number(&row, "attempts")? < 2))
}

#[pyfunction]
fn db_removed_retry_status(c: &Obj<'_>, aid: i64) -> PyResult<BTreeMap<i64, String>> {
    let mut statuses = BTreeMap::new();
    for row in c.all(
        "SELECT app_id, attempts, retry_at FROM removed_retries WHERE account_id=?",
        (aid,),
    )? {
        let prefix = if number(&row, "attempts")? < 2 {
            "Apple не подтвердил лицензию — повторим после нового входа или "
        } else {
            "Проверка временно отложена после двух отказов Apple — повторим "
        };
        let date = text(&row, "retry_at")?.chars().take(10).collect::<String>();
        statuses.insert(number(&row, "app_id")?, format!("{prefix}{date}"));
    }
    Ok(statuses)
}

#[pyfunction]
fn db_mark_removed_retry(
    c: &Obj<'_>,
    aid: i64,
    app: i64,
    session: &str,
    now: &str,
    retry_at: &str,
) -> PyResult<()> {
    require_account(c, aid)?;
    c.run("INSERT INTO removed_retries (account_id, app_id, attempts, session_at, retry_at)
           SELECT ?, ?, 1, ?, ? WHERE NOT EXISTS (SELECT 1 FROM purchases WHERE account_id=? AND app_id=? AND source='daap')
           ON CONFLICT(account_id, app_id) DO UPDATE SET attempts=CASE WHEN retry_at<=? THEN 1 ELSE attempts+1 END,
           session_at=excluded.session_at, retry_at=excluded.retry_at", (aid,app,session,retry_at,aid,app,now))?;
    Ok(())
}

#[pyfunction]
fn db_clear_removed_retry(c: &Obj<'_>, aid: i64, app: i64) -> PyResult<()> {
    c.run(
        "DELETE FROM removed_retries WHERE account_id=? AND app_id=?",
        (aid, app),
    )?;
    Ok(())
}

#[pyfunction]
fn db_clear_no_license(c: &Obj<'_>, aid: i64, app: i64, clear_retry: &Obj<'_>) -> PyResult<()> {
    c.run(
        "DELETE FROM removed_checks WHERE account_id=? AND app_id=?",
        (aid, app),
    )?;
    clear_retry.call1((c, aid, app))?;
    Ok(())
}

#[pyfunction]
fn db_set_purchase_version(
    c: &Obj<'_>,
    aid: i64,
    app: i64,
    version: &str,
    now: &str,
    downloaded: bool,
) -> PyResult<()> {
    let sql = if downloaded {
        "UPDATE purchases SET version=?, version_at=?, source='license' WHERE account_id=? AND app_id=? AND source!='daap'"
    } else {
        "UPDATE purchases SET version=?, version_at=? WHERE account_id=? AND app_id=? AND source!='daap'"
    };
    c.run(sql, (version, now, aid, app))?;
    Ok(())
}

#[pyfunction]
fn db_confirm_license(c: &Obj<'_>, aid: i64, app: i64, now: &str) -> PyResult<()> {
    c.run(
        "UPDATE purchases SET source='license' WHERE account_id=? AND app_id=? AND source='manual'",
        (aid, app),
    )?;
    requeue(c, aid, app, now, false)?;
    Ok(())
}

#[pyfunction]
fn db_add_known(c: &Obj<'_>, aid: i64, app: i64, name: &str, source: &str) -> PyResult<()> {
    if !c.changed(
        "INSERT OR IGNORE INTO purchases (account_id, app_id, name, refreshed_at, source)
                   SELECT ?, ?, ?, '', ? WHERE EXISTS (SELECT 1 FROM accounts WHERE id=?)",
        (aid, app, name, source, aid),
    )? {
        require_account(c, aid)?;
    }
    Ok(())
}

#[pyfunction]
fn db_unconfirmed(c: &Obj<'_>, aid: i64, app: i64) -> PyResult<bool> {
    c.exists(
        "SELECT 1 FROM purchases WHERE account_id=? AND app_id=? AND source='manual'",
        (aid, app),
    )
}

#[pyfunction]
fn db_drop_purchase(c: &Obj<'_>, aid: i64, app: i64) -> PyResult<()> {
    c.run(
        "DELETE FROM purchases WHERE account_id=? AND app_id=?",
        (aid, app),
    )?;
    Ok(())
}

#[pyfunction]
fn db_fill_names(c: &Obj<'_>, aid: i64, app: i64, name: &str, bundle_id: &str) -> PyResult<()> {
    for table in ["apps", "purchases"] {
        c.run(&format!("UPDATE {table} SET name=?, bundle_id=? WHERE account_id=? AND app_id=? AND bundle_id=''"),
              (name,bundle_id,aid,app))?;
    }
    Ok(())
}

#[pyfunction]
fn db_retry(c: &Obj<'_>, aid: i64, app: i64, now: &str) -> PyResult<bool> {
    requeue(c, aid, app, now, true)
}

#[pyfunction]
fn db_check_update(c: &Obj<'_>, aid: i64, app: i64, now: &str) -> PyResult<bool> {
    if !c.changed("UPDATE apps SET status='queued' WHERE account_id=? AND app_id=? AND status IN ('ok','error')
          AND EXISTS (SELECT 1 FROM versions WHERE account_id=? AND app_id=? AND role='current')
          AND NOT EXISTS (SELECT 1 FROM jobs WHERE account_id=? AND app_id=? AND kind='publish' AND status IN ('queued','running'))",
          (aid,app,aid,app,aid,app))? {
        return Ok(false);
    }
    enqueue(c, aid, "publish", Some(app), now)?;
    Ok(true)
}

#[pyfunction]
fn db_check_updates(c: &Obj<'_>, aid: i64, now: &str) -> PyResult<usize> {
    let mut count = 0;
    for row in c.all("SELECT app_id FROM apps WHERE account_id=?", (aid,))? {
        if db_check_update(c, aid, number(&row, "app_id")?, now)? {
            count += 1;
        }
    }
    Ok(count)
}

#[pyfunction]
fn db_updated_ids(c: &Obj<'_>, aid: i64) -> PyResult<HashSet<i64>> {
    c.all("SELECT v.app_id FROM versions v JOIN apps a ON a.account_id=v.account_id AND a.app_id=v.app_id
           WHERE v.account_id=? AND v.role='current' AND EXISTS (
             SELECT 1 FROM jobs j WHERE j.account_id=v.account_id AND j.app_id=v.app_id
             AND j.kind IN ('publish','update') AND j.status='done'
             AND j.created_at>=a.published_at AND j.finished_at<v.downloaded_at)", (aid,))?
        .iter().map(|r| number(r,"app_id")).collect()
}

#[pyfunction]
fn db_apps_to_check<'py>(c: &Obj<'py>, aid: i64) -> PyResult<Vec<Obj<'py>>> {
    c.all(
        "SELECT * FROM apps WHERE account_id=? AND status IN ('ok','error') ORDER BY app_id",
        (aid,),
    )
}

#[pyfunction]
fn db_set_app_status(c: &Obj<'_>, aid: i64, app: i64, status: &str, error: &str) -> PyResult<()> {
    c.run(
        "UPDATE apps SET status=?, last_error=? WHERE account_id=? AND app_id=?",
        (status, short_error(error), aid, app),
    )?;
    Ok(())
}

#[pyfunction]
fn db_set_checked(c: &Obj<'_>, aid: i64, app: i64, now: &str, result: &str) -> PyResult<()> {
    c.run(
        "UPDATE apps SET checked_at=?, check_result=? WHERE account_id=? AND app_id=?",
        (now, result, aid, app),
    )?;
    Ok(())
}

#[pyfunction]
fn db_current_version<'py>(c: &Obj<'py>, aid: i64, app: i64) -> PyResult<Obj<'py>> {
    c.one(
        "SELECT * FROM versions WHERE account_id=? AND app_id=? AND role='current'",
        (aid, app),
    )
}

#[pyfunction]
fn db_dir_in_use(c: &Obj<'_>, aid: i64, name: &str) -> PyResult<bool> {
    c.exists(
        "SELECT 1 FROM versions WHERE account_id=? AND dir=?",
        (aid, name),
    )
}

#[pyfunction]
fn db_shelf_size(c: &Obj<'_>, aid: i64) -> PyResult<i64> {
    number(
        &c.one(
            "SELECT COALESCE(SUM(size),0) AS s FROM versions WHERE account_id=?",
            (aid,),
        )?,
        "s",
    )
}

#[pyfunction]
fn db_delete_shelf(c: &Obj<'_>, aid: i64) -> PyResult<()> {
    for table in [
        "purchases",
        "apps",
        "versions",
        "jobs",
        "removed_checks",
        "removed_retries",
    ] {
        c.run(&format!("DELETE FROM {table} WHERE account_id=?"), (aid,))?;
    }
    Ok(())
}
