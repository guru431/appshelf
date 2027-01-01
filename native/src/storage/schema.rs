//! The DDL and column manifests in appshelf.store are shared by both engines.
//! Execute every statement on the migration transaction, including v1 imports.
use super::*;
use std::collections::{HashMap, HashSet};

exports!(
    db_prepare,
    db_upgrade,
    db_get_state,
    db_set_state,
    db_claim_state
);

#[pyfunction]
fn db_prepare(c: &Obj<'_>, target: i64, key: &str) -> PyResult<bool> {
    c.run("PRAGMA journal_mode=WAL", ())?;
    c.run("PRAGMA busy_timeout=30000", ())?;
    let version = c
        .one("PRAGMA user_version", ())?
        .get_item(0)?
        .extract::<i64>()?;
    if version > target {
        let row = c.one("SELECT value FROM state WHERE key=?", (key,))?;
        if row.is_none()
            || !flag(&row, "value")?
            || c.py()
                .import("builtins")?
                .getattr("int")?
                .call1((row.get_item("value")?,))?
                .gt(target)?
        {
            return Err(db_error(
                c.py(),
                "MigrationError",
                format!(
                    "база — схемы версии {version}, а этот appshelf знает только {target}: выложите версию, создавшую базу, или новее"
                ),
            )?);
        }
    }
    Ok(version < target)
}

#[pyfunction]
fn db_get_state<'py>(c: &Obj<'py>, key: &str, default: &Obj<'py>) -> PyResult<Obj<'py>> {
    let row = c.one("SELECT value FROM state WHERE key=?", (key,))?;
    if row.is_none() {
        Ok(default.clone())
    } else {
        row.get_item("value")
    }
}

#[pyfunction]
pub(super) fn db_set_state(c: &Obj<'_>, key: &str, value: &str) -> PyResult<()> {
    c.run(
        "INSERT INTO state (key, value) VALUES (?, ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )?;
    Ok(())
}

#[pyfunction]
fn db_claim_state(c: &Obj<'_>, key: &str, value: &str) -> PyResult<bool> {
    c.changed(
        "INSERT INTO state (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE state.value=''",
        (key, value),
    )
}

fn create(c: &Obj<'_>, schema: &str) -> PyResult<()> {
    for stmt in schema.split(';').filter(|s| !s.trim().is_empty()) {
        c.run(stmt, ())?;
    }
    Ok(())
}

fn columns(c: &Obj<'_>, table: &str) -> PyResult<Vec<String>> {
    c.all(&format!("PRAGMA table_info({table})"), ())?
        .iter()
        .map(|r| text(r, "name"))
        .collect()
}

fn add_columns(c: &Obj<'_>, store: &Bound<'_, PyModule>, names: &[&str]) -> PyResult<()> {
    for &name in names {
        let changes: Vec<(String, String)> = store.getattr(name)?.extract()?;
        for (table, column) in changes {
            let field = column.split_whitespace().next().unwrap_or_default();
            if !columns(c, &table)?.iter().any(|k| k == field) {
                c.run(&format!("ALTER TABLE {table} ADD COLUMN {column}"), ())?;
            }
        }
    }
    Ok(())
}

fn from_v1(
    c: &Obj<'_>,
    store: &Bound<'_, PyModule>,
    schema: &str,
    email: &str,
    clock: &Obj<'_>,
) -> PyResult<()> {
    let existing: HashSet<String> = c
        .all("SELECT name FROM sqlite_master WHERE type='table'", ())?
        .iter()
        .map(|r| text(r, "name"))
        .collect::<PyResult<_>>()?;
    let mut old: Vec<String> = store.getattr("SHELF_TABLES")?.extract()?;
    old.retain(|t| existing.contains(t));
    for table in &old {
        c.run(&format!("ALTER TABLE {table} RENAME TO {table}_v1"), ())?;
    }
    create(c, schema)?;
    for table in old {
        let new = columns(c, &table)?;
        let mut keep = columns(c, &format!("{table}_v1"))?;
        keep.retain(|k| new.contains(k));
        let fields = keep.join(", ");
        c.run(
            &format!(
                "INSERT INTO {table} (account_id, {fields}) SELECT 1, {fields} FROM {table}_v1"
            ),
            (),
        )?;
        c.run(&format!("DROP TABLE {table}_v1"), ())?;
    }
    let state: HashMap<String, String> = c
        .all("SELECT key, value FROM state", ())?
        .iter()
        .map(|r| Ok((text(r, "key")?, text(r, "value")?)))
        .collect::<PyResult<_>>()?;
    let get = |key: &str| state.get(key).map_or("", String::as_str);
    let session = get("session");
    if !session.is_empty()
        || c.exists(
            "SELECT 1 FROM purchases UNION ALL SELECT 1 FROM apps LIMIT 1",
            (),
        )?
    {
        if email.is_empty() {
            return Err(db_error(
                c.py(),
                "MigrationError",
                "задайте APPSHELF_OWNER в appshelf.env — Apple ID владельца нынешних данных",
            )?);
        }
        let name = get("account_name");
        let now = clock.call0()?;
        c.run(
            "INSERT INTO users (id, name, role, created_at) VALUES (1, ?, 'owner', ?)",
            (if name.is_empty() { email } else { name }, &now),
        )?;
        c.run(
            "INSERT INTO accounts (id, user_id, email, name, storefront, session, session_since,
                expired_mail_sent, legacy_pub, created_at) VALUES (1, 1, ?, ?, ?, ?, ?, ?, 1, ?)",
            (
                email,
                name,
                get("storefront"),
                if session.is_empty() { "none" } else { session },
                get("session_since"),
                get("expired_mail_sent"),
                now,
            ),
        )?;
    }
    for key in store.getattr("LEGACY_STATE")?.extract::<Vec<String>>()? {
        c.run("DELETE FROM state WHERE key=?", (key,))?;
    }
    Ok(())
}

// Old ids may have been reused after a delete. Preserve all existing ids and
// leave a gap before issuing new ones, just as the Python migration does.
fn version_ids(c: &Obj<'_>, schema: &str, table: &str) -> PyResult<()> {
    let ddl = c.one("SELECT sql FROM sqlite_master WHERE name=?", (table,))?;
    if text(&ddl, "sql")?
        .to_ascii_uppercase()
        .contains("AUTOINCREMENT")
    {
        return Ok(());
    }
    let pattern = format!("EXISTS {table} ");
    let Some(stmt) = schema.split(';').find(|s| s.contains(&pattern)) else {
        return Err(db_error(
            c.py(),
            "MigrationError",
            "Нет схемы таблицы версий",
        )?);
    };
    let legacy = format!("{table}_legacy_ids");
    c.run(&format!("ALTER TABLE {table} RENAME TO {legacy}"), ())?;
    c.run(stmt, ())?;
    let fields = columns(c, &legacy)?
        .iter()
        .map(|k| format!("\"{}\"", k.replace('"', "\"\"")))
        .collect::<Vec<_>>()
        .join(", ");
    c.run(
        &format!("INSERT INTO {table} ({fields}) SELECT {fields} FROM {legacy}"),
        (),
    )?;
    c.run(&format!("DROP TABLE {legacy}"), ())?;
    c.run("DELETE FROM sqlite_sequence WHERE name=?", (table,))?;
    c.run(&format!("INSERT INTO sqlite_sequence SELECT ?, max(1099511627776, coalesce(max(id), 0)) FROM {table}"),
          (table,))?;
    Ok(())
}

#[pyfunction]
fn db_upgrade(c: &Obj<'_>, email: &str, now: &Obj<'_>) -> PyResult<()> {
    let store = c.py().import("appshelf.store")?;
    let target: i64 = store.getattr("SCHEMA_VERSION")?.extract()?;
    let version = c
        .one("PRAGMA user_version", ())?
        .get_item(0)?
        .extract::<i64>()?;
    if version >= target {
        return Ok(());
    }
    let schema: String = store.getattr("SCHEMA")?.extract()?;
    let legacy = match version {
        4.. => {
            create(c, &schema)?;
            add_columns(c, &store, &["V8_COLUMNS"])?;
            db_claim_state(
                c,
                &store.getattr("READABLE_BY_KEY")?.extract::<String>()?,
                "4",
            )?;
            false
        }
        2 | 3 => {
            if version == 2 {
                c.run(
                    "ALTER TABLE accounts ADD COLUMN shelf TEXT NOT NULL DEFAULT ''",
                    (),
                )?;
                c.run(
                    "ALTER TABLE accounts ADD COLUMN shelf_next TEXT NOT NULL DEFAULT ''",
                    (),
                )?;
            }
            add_columns(c, &store, &["V4_COLUMNS"])?;
            create(c, &schema)?;
            true
        }
        _ if c.exists(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='purchases'",
            (),
        )? =>
        {
            from_v1(c, &store, &schema, email, now)?;
            true
        }
        _ => {
            create(c, &schema)?;
            false
        }
    };
    if legacy {
        c.run(
            "UPDATE purchases SET source = CASE WHEN bundle_id='' AND name='App Store ' || app_id
               THEN 'manual' ELSE 'license' END WHERE refreshed_at=''",
            (),
        )?;
        c.run(
            "UPDATE accounts SET history_at=COALESCE((SELECT MAX(refreshed_at) FROM purchases p
               WHERE p.account_id=accounts.id), '')",
            (),
        )?;
    }
    c.run("CREATE TRIGGER IF NOT EXISTS android_upload_clients_cleanup AFTER DELETE ON android_uploads
           BEGIN DELETE FROM android_upload_clients WHERE upload_id=old.id; END", ())?;
    add_columns(c, &store, &["V9_COLUMNS", "V10_COLUMNS", "V14_COLUMNS"])?;
    for table in ["versions", "android_versions"] {
        version_ids(c, &schema, table)?;
    }
    c.run(&format!("PRAGMA user_version = {target}"), ())?;
    Ok(())
}
