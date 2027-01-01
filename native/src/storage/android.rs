//! Android shelves, application records and APK signature decisions.
use super::versions::{ANDROID_STATE, db_rotate_apk};
use super::*;

exports!(
    db_apk_name,
    db_build_label,
    db_app_name,
    db_ensure_shelf,
    db_ensure_public_shelf,
    db_finish_shelf_move,
    db_delete_android_shelf,
    db_put_app,
    db_set_name,
    db_set_paid,
    db_set_android_status,
    db_set_android_checked,
    db_set_etag,
    db_set_source,
    db_get_app,
    db_downloadable_version,
    db_android_checks,
    db_updated_packages,
    db_add_apk,
    db_has_candidate,
    db_choose_pending,
    db_pending,
    db_accept_pending,
    db_hide_pending,
    db_version_dir
);

#[pyfunction]
fn db_hide_pending(
    c: &Obj<'_>,
    root: &Obj<'_>,
    sid: i64,
    id: i64,
    valid: &Obj<'_>,
    pending: &Obj<'_>,
    token_hex: &Obj<'_>,
) -> PyResult<Option<(String, String)>> {
    let row = c.one(
        "SELECT package, version_code, dir FROM android_versions WHERE id=? AND shelf_id=?
                     AND role='pending'",
        (id, sid),
    )?;
    if row.is_none() {
        return Ok(None);
    }
    let old = text(&row, "dir")?;
    if pending.call_method1("search", (&old,))?.is_truthy()?
        || !valid.call_method1("fullmatch", (&old,))?.is_truthy()?
        || !root
            .call_method1("joinpath", (&old,))?
            .call_method0("is_dir")?
            .is_truthy()?
    {
        return Ok(None);
    }
    let token: String = token_hex.call1((16,))?.extract()?;
    let name = format!(
        "{}-{}-p{token}",
        text(&row, "package")?,
        number(&row, "version_code")?
    );
    if !valid.call_method1("fullmatch", (&name,))?.is_truthy()? {
        return Ok(None);
    }
    c.run("UPDATE android_versions SET dir=? WHERE id=?", (&name, id))?;
    Ok(Some((old, name)))
}

#[pyfunction]
fn db_apk_name(package: &str, version: &str) -> String {
    let v: String = version
        .chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-') {
                ch
            } else {
                '_'
            }
        })
        .collect();
    format!("{}-{}.apk", package, if v.is_empty() { "v" } else { &v })
}

#[pyfunction]
fn db_build_label(row: &Obj<'_>) -> PyResult<String> {
    let abis = text(row, "abis")?;
    let hash: String = text(row, "sha256")?.chars().take(10).collect();
    Ok(format!(
        "{} · код {} · {} · {}",
        text(row, "version_name")?,
        number(row, "version_code")?,
        if abis.is_empty() {
            "универсальная"
        } else {
            &abis
        },
        hash
    ))
}

pub(super) fn clean_text(s: &str) -> String {
    s.replace("\r\n", "\n")
        .replace('\r', "\n")
        .chars()
        .filter(|ch| {
            !matches!(ch, '\x00'..='\x08' | '\x0b'..='\x1f' | '\x7f'..='\u{9f}' |
                     '\u{200e}' | '\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
        })
        .collect()
}

#[pyfunction]
fn db_app_name(name: &str, package: &str) -> String {
    let value = clean_text(name)
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ");
    if value.is_empty() {
        package.to_owned()
    } else {
        value
    }
}

#[pyfunction]
fn db_ensure_shelf<'py>(c: &Obj<'py>, uid: i64, token: &str, now: &str) -> PyResult<Obj<'py>> {
    c.run(
        "INSERT OR IGNORE INTO android_shelves (user_id, shelf, created_at)
           SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM users WHERE id=?)",
        (uid, token, now, uid),
    )?;
    let shelf = c.one(
        "SELECT s.* FROM android_shelves s JOIN users u ON u.id=s.user_id WHERE s.user_id=?",
        (uid,),
    )?;
    if shelf.is_none() {
        return Err(db_error(c.py(), "AppGone", "участник удалён")?);
    }
    Ok(shelf)
}

#[pyfunction]
fn db_ensure_public_shelf<'py>(
    c: &Obj<'py>,
    token_hex: &Obj<'py>,
    now: &str,
) -> PyResult<Obj<'py>> {
    let query = "SELECT * FROM android_shelves WHERE user_id IS NULL";
    let row = c.one(query, ())?;
    if !row.is_none() {
        return Ok(row);
    }
    c.run(
        "INSERT INTO android_shelves (user_id, shelf, created_at) VALUES (NULL, ?, ?)",
        (token_hex.call1((16,))?, now),
    )?;
    c.one(query, ())
}

#[pyfunction]
fn db_finish_shelf_move(c: &Obj<'_>, sid: i64) -> PyResult<()> {
    c.run("UPDATE android_shelves SET shelf=shelf_next, shelf_next='' WHERE id=? AND shelf_next != ''", (sid,))?;
    Ok(())
}

#[pyfunction]
fn db_delete_android_shelf(c: &Obj<'_>, sid: i64) -> PyResult<()> {
    for table in ["android_versions", "android_apps", "android_jobs"] {
        c.run(&format!("DELETE FROM {table} WHERE shelf_id=?"), (sid,))?;
    }
    c.run("DELETE FROM android_shelves WHERE id=?", (sid,))?;
    for tag in ANDROID_STATE {
        c.run(
            "DELETE FROM state WHERE key LIKE ?",
            (format!("android_{tag}:{sid}:%"),),
        )?;
    }
    Ok(())
}

#[pyfunction]
pub(super) fn db_get_app<'py>(c: &Obj<'py>, sid: i64, package: &str) -> PyResult<Obj<'py>> {
    c.one(
        "SELECT * FROM android_apps WHERE shelf_id=? AND package=?",
        (sid, package),
    )
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn db_put_app(
    c: &Obj<'_>,
    sid: i64,
    package: &str,
    name: &str,
    source: &str,
    reference: &str,
    now: &str,
    gid: Option<i64>,
    paid: bool,
) -> PyResult<()> {
    c.run("INSERT OR IGNORE INTO android_apps (shelf_id, package, name, source, source_ref, status, published_at,
           google_account_id, paid) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
          (sid,package,db_app_name(name,package),source,reference,now,gid,paid))?;
    Ok(())
}

#[pyfunction]
fn db_set_name(c: &Obj<'_>, sid: i64, package: &str, name: &str) -> PyResult<()> {
    c.run(
        "UPDATE android_apps SET name=? WHERE shelf_id=? AND package=?",
        (db_app_name(name, package), sid, package),
    )?;
    Ok(())
}

#[pyfunction]
fn db_set_paid(c: &Obj<'_>, sid: i64, package: &str, paid: bool) -> PyResult<()> {
    c.run(
        "UPDATE android_apps SET paid=? WHERE shelf_id=? AND package=?",
        (paid, sid, package),
    )?;
    Ok(())
}

#[pyfunction]
fn db_set_android_status(
    c: &Obj<'_>,
    sid: i64,
    package: &str,
    status: &str,
    error: Option<&str>,
) -> PyResult<()> {
    if error.is_none() && matches!(status, "queued" | "downloading") {
        c.run(
            "UPDATE android_apps SET status=? WHERE shelf_id=? AND package=?",
            (status, sid, package),
        )?;
    } else {
        c.run(
            "UPDATE android_apps SET status=?, last_error=? WHERE shelf_id=? AND package=?",
            (status, short_error(error.unwrap_or_default()), sid, package),
        )?;
    }
    Ok(())
}

#[pyfunction]
fn db_set_android_checked(
    c: &Obj<'_>,
    sid: i64,
    package: &str,
    now: &str,
    result: &str,
    etag: Option<&str>,
) -> PyResult<()> {
    c.run(
        "UPDATE android_apps SET checked_at=?, check_result=?, source_etag=COALESCE(?, source_etag)
           WHERE shelf_id=? AND package=?",
        (now, result, etag, sid, package),
    )?;
    Ok(())
}

#[pyfunction]
fn db_set_etag(c: &Obj<'_>, sid: i64, package: &str, etag: &str) -> PyResult<()> {
    c.run(
        "UPDATE android_apps SET source_etag=? WHERE shelf_id=? AND package=?",
        (etag, sid, package),
    )?;
    Ok(())
}

#[pyfunction]
fn db_set_source(
    c: &Obj<'_>,
    sid: i64,
    package: &str,
    source: &str,
    reference: &str,
    page: &str,
) -> PyResult<()> {
    c.run("UPDATE android_apps SET source=?, source_ref=?, source_page=?, source_etag='' WHERE shelf_id=? AND package=?",
          (source,reference,page,sid,package))?;
    Ok(())
}

#[pyfunction]
fn db_downloadable_version<'py>(
    c: &Obj<'py>,
    sid: i64,
    package: &str,
    id: i64,
) -> PyResult<Obj<'py>> {
    if id == 0 {
        c.one(
            "SELECT * FROM android_versions WHERE shelf_id=? AND package=? AND role='current'",
            (sid, package),
        )
    } else {
        c.one("SELECT * FROM android_versions WHERE id=? AND shelf_id=? AND package=? AND role IN ('current','previous','kept')",
              (id,sid,package))
    }
}

#[pyfunction]
fn db_android_checks<'py>(c: &Obj<'py>) -> PyResult<Vec<Obj<'py>>> {
    c.all("SELECT * FROM android_apps WHERE status IN ('ok','error') AND (source IN ('rustore','link','appgallery',
           'fdroid','fdroid_archive','izzy','github','codeberg','gitlab','apkpure')
           OR source='play' AND google_account_id IN (SELECT id FROM google_accounts WHERE play='ok'))
           ORDER BY shelf_id, package", ())
}

#[pyfunction]
fn db_updated_packages(c: &Obj<'_>, sid: i64) -> PyResult<std::collections::HashSet<String>> {
    c.all(
        "SELECT v.package FROM android_versions v JOIN state s ON s.key=? || v.package
           AND s.value=CAST(v.version_code AS TEXT) WHERE v.shelf_id=? AND v.role='current'",
        (format!("android_updated:{sid}:"), sid),
    )?
    .iter()
    .map(|r| text(r, "package"))
    .collect()
}

#[pyfunction]
fn db_version_dir(
    c: &Obj<'_>,
    sid: i64,
    root: &Obj<'_>,
    package: &str,
    code: i64,
) -> PyResult<String> {
    let base = format!("{package}-{code}");
    let mut name = base.clone();
    let mut counter = 1u64;
    while c.exists(
        "SELECT 1 FROM android_versions WHERE shelf_id=? AND dir=?",
        (sid, &name),
    )? || root
        .call_method1("joinpath", (&name,))?
        .call_method0("exists")?
        .is_truthy()?
    {
        counter += 1;
        name = format!("{base}-{counter}");
    }
    Ok(name)
}

#[pyfunction]
fn db_add_apk(
    c: &Obj<'_>,
    sid: i64,
    package: &str,
    v: &Obj<'_>,
    now: &str,
    keep_history: bool,
) -> PyResult<(&'static str, Vec<String>)> {
    let app = db_get_app(c, sid, package)?;
    if app.is_none() {
        return Err(db_error(c.py(), "AppGone", package)?);
    }
    let old_signer = text(&app, "signer")?;
    let signer: String = v.getattr("signer")?.extract()?;
    let code: i64 = v.getattr("version_code")?.extract()?;
    let mut old = Vec::new();
    let role = if !old_signer.is_empty() && old_signer != signer {
        if db_has_candidate(c, sid, package)? {
            let error = c
                .py()
                .import("appshelf.android.db")?
                .getattr("PendingUnavailable")?
                .call0()?;
            return Err(PyErr::from_value(error));
        }
        if c.exists(
            "SELECT 1 FROM android_versions WHERE shelf_id=? AND package=? AND role='pending'",
            (sid, package),
        )? {
            // Older versions treated every role except pending as downloadable.
            schema::db_set_state(c, "schema_readable_by", "14")?;
            "candidate"
        } else {
            "pending"
        }
    } else {
        let current = db_downloadable_version(c, sid, package, 0)?;
        if !current.is_none() && code <= number(&current, "version_code")? {
            "kept"
        } else {
            old = db_rotate_apk(c, sid, package, code, keep_history)?;
            c.run(
                "UPDATE android_apps SET signer=? WHERE shelf_id=? AND package=?",
                (&signer, sid, package),
            )?;
            if !current.is_none() {
                db_set_android_checked(c, sid, package, now, "updated", None)?;
            }
            "current"
        }
    };
    let params = PyDict::new(c.py());
    for name in [
        "version_name",
        "version_code",
        "min_sdk",
        "target_sdk",
        "abis",
        "signer",
        "source",
        "size",
        "sha256",
        "dir",
        "signature_verified",
        "rotation_min_sdk",
        "provenance",
    ] {
        params.set_item(name, v.getattr(name)?)?;
    }
    params.set_item("shelf_id", sid)?;
    params.set_item("package", package)?;
    params.set_item("downloaded_at", now)?;
    params.set_item("role", role)?;
    c.run("INSERT INTO android_versions (shelf_id, package, version_name, version_code, min_sdk, target_sdk,
           abis, signer, source, size, sha256, dir, downloaded_at, role, signature_verified, rotation_min_sdk, provenance)
           VALUES (:shelf_id, :package, :version_name, :version_code, :min_sdk, :target_sdk, :abis, :signer, :source,
                   :size, :sha256, :dir, :downloaded_at, :role, :signature_verified, :rotation_min_sdk, :provenance)", params)?;
    let error = if role == "kept" {
        text(&app, "last_error")?
    } else {
        String::new()
    };
    db_set_android_status(c, sid, package, "ok", Some(&error))?;
    if matches!(role, "pending" | "candidate") {
        db_set_android_checked(c, sid, package, now, "pending", None)?;
    }
    Ok((role, old))
}

#[pyfunction]
pub(super) fn db_has_candidate(c: &Obj<'_>, sid: i64, package: &str) -> PyResult<bool> {
    c.exists(
        "SELECT 1 FROM android_versions WHERE shelf_id=? AND package=? AND role='candidate'",
        (sid, package),
    )
}

pub(super) fn clear_pending(c: &Obj<'_>, sid: i64, package: &str) -> PyResult<()> {
    c.run(
        "DELETE FROM state WHERE key IN (?,?)",
        (
            format!("android_pending:{sid}:{package}"),
            format!("android_pending_source:{sid}:{package}"),
        ),
    )?;
    Ok(())
}

#[pyfunction]
fn db_choose_pending(
    c: &Obj<'_>,
    sid: i64,
    package: &str,
    pending_id: &Obj<'_>,
    candidate_id: &Obj<'_>,
    replace: bool,
    intact: &Obj<'_>,
) -> PyResult<Option<Vec<String>>> {
    let mut pending = None;
    let mut candidate = None;
    for row in c.all("SELECT * FROM android_versions WHERE shelf_id=? AND package=? AND role IN ('pending','candidate')",
                     (sid,package))? {
        if text(&row,"role")? == "pending" { pending = Some(row); } else { candidate = Some(row); }
    }
    let (Some(pending), Some(candidate)) = (pending, candidate) else {
        return Ok(None);
    };
    if !pending.get_item("id")?.eq(pending_id)? || !candidate.get_item("id")?.eq(candidate_id)? {
        return Ok(None);
    }
    let (keep, remove) = if replace {
        (candidate, pending)
    } else {
        (pending, candidate)
    };
    if !intact.call1((&keep,))?.is_truthy()? {
        return Ok(None);
    }
    c.run(
        "DELETE FROM android_versions WHERE id=?",
        (number(&remove, "id")?,),
    )?;
    if replace {
        c.run(
            "UPDATE android_versions SET role='pending' WHERE id=?",
            (number(&keep, "id")?,),
        )?;
        clear_pending(c, sid, package)?;
    }
    Ok(Some(vec![text(&remove, "dir")?]))
}

#[pyfunction]
fn db_pending<'py>(
    c: &Obj<'py>,
    sid: i64,
    package: &str,
    expected: &Obj<'py>,
) -> PyResult<Option<Obj<'py>>> {
    let row = c.one(
        "SELECT * FROM android_versions WHERE shelf_id=? AND package=? AND role='pending'",
        (sid, package),
    )?;
    if row.is_none()
        || db_has_candidate(c, sid, package)?
        || (!expected.is_none() && !expected.eq((number(&row, "id")?, text(&row, "sha256")?))?)
    {
        return Ok(None);
    }
    Ok(Some(row))
}

#[pyfunction]
fn db_accept_pending(
    c: &Obj<'_>,
    sid: i64,
    package: &str,
    p: &Obj<'_>,
    now: &str,
    root: &Obj<'_>,
    rename: bool,
) -> PyResult<(String, Vec<String>)> {
    let current = db_downloadable_version(c, sid, package, 0)?;
    let code = number(p, "version_code")?;
    let promote = current.is_none() || code > number(&current, "version_code")?;
    let mut old = Vec::new();
    if promote {
        old = db_rotate_apk(c, sid, package, code, false)?;
        c.run(
            "UPDATE android_apps SET signer=? WHERE shelf_id=? AND package=?",
            (text(p, "signer")?, sid, package),
        )?;
        let source = c.one(
            "SELECT value FROM state WHERE key=?",
            (format!("android_pending_source:{sid}:{package}"),),
        )?;
        if !source.is_none() {
            let raw = json_load(&source.get_item("value")?)?;
            let [digest, attachment, page] = raw.extract::<[String; 3]>()?;
            let app = db_get_app(c, sid, package)?;
            if digest == text(p, "sha256")?
                && text(&app, "source")? == "fourpda"
                && text(p, "source")? == "fourpda"
            {
                db_set_source(c, sid, package, "fourpda", &attachment, &page)?;
            }
        }
    }
    let name = if rename {
        db_version_dir(c, sid, root, package, code)?
    } else {
        text(p, "dir")?
    };
    let role = if promote { "current" } else { "kept" };
    c.run(
        "UPDATE android_versions SET role=?, dir=?, available_at=? WHERE id=?",
        (
            role,
            &name,
            if promote { now } else { "" },
            number(p, "id")?,
        ),
    )?;
    let provenance = text(if promote { p } else { &current }, "provenance")?;
    db_set_android_status(c, sid, package, "ok", Some(&provenance))?;
    let checked = if now.is_empty() {
        text(p, "downloaded_at")?
    } else {
        now.to_owned()
    };
    db_set_android_checked(c, sid, package, &checked, "accepted", None)?;
    clear_pending(c, sid, package)?;
    Ok((name, old))
}
