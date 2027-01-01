//! APK release notes and per-shelf rejection history, including legacy rows.
use super::*;
use pyo3::types::PyList;
use std::collections::{BTreeSet, HashSet};

exports!(
    db_set_pending_source,
    db_set_whats_new,
    db_copy_whats_new,
    db_rejected_apk,
    db_rejected_code,
    db_reject_pending
);

fn load<'py>(c: &Obj<'py>, tag: &str, sid: i64, package: &str) -> PyResult<Obj<'py>> {
    let row = c.one(
        "SELECT value FROM state WHERE key=?",
        (format!("android_{tag}:{sid}:{package}"),),
    )?;
    if row.is_none() {
        Ok(PyDict::new(c.py()).into_any())
    } else {
        json_load(&row.get_item("value")?)
    }
}

fn save(c: &Obj<'_>, tag: &str, sid: i64, package: &str, value: &str) -> PyResult<()> {
    c.run(
        "INSERT OR REPLACE INTO state(key, value) VALUES (?, ?)",
        (format!("android_{tag}:{sid}:{package}"), value),
    )?;
    Ok(())
}

#[pyfunction]
fn db_set_pending_source(
    c: &Obj<'_>,
    sid: i64,
    package: &str,
    v: &Obj<'_>,
    reference: &str,
    page: &str,
) -> PyResult<()> {
    let value = json_dump(
        c.py(),
        (v.get_item("sha256")?, reference, page),
        true,
        false,
    )?;
    save(c, "pending_source", sid, package, &value)
}

pub(super) fn version_note(notes: &Obj<'_>, version: &Obj<'_>) -> PyResult<String> {
    let code = number(version, "version_code")?.to_string();
    let default = notes.call_method1("get", (code, ""))?;
    notes
        .call_method1("get", (version.get_item("sha256")?, default))?
        .extract()
}

fn limited_text(s: &str, limit: usize) -> String {
    let clean = android::clean_text(s);
    let mut body = String::new();
    for line in clean.split('\n') {
        if !body.is_empty() && !body.ends_with("\n\n") {
            body.push('\n');
        }
        body.push_str(line.trim_end());
    }
    let body = body.trim();
    if let Some((end, _)) = body.char_indices().nth(limit) {
        format!("{}…", body[..end].trim_end())
    } else {
        body.to_owned()
    }
}

#[pyfunction]
fn db_set_whats_new(
    c: &Obj<'_>,
    sid: i64,
    package: &str,
    code: i64,
    value: &str,
    hash: &str,
    limit: usize,
) -> PyResult<()> {
    let value = limited_text(value, limit);
    if value.is_empty() {
        return Ok(());
    }
    let notes = load(c, "whatsnew", sid, package)?;
    let live = if hash.is_empty() {
        None
    } else {
        Some(
            c.all(
                "SELECT sha256 FROM android_versions WHERE shelf_id=? AND package=?",
                (sid, package),
            )?
            .iter()
            .map(|r| text(r, "sha256"))
            .collect::<PyResult<HashSet<_>>>()?,
        )
    };
    let code = code.to_string();
    if !hash.is_empty() {
        notes.call_method1("pop", (&code, c.py().None()))?;
    }
    let key = if hash.is_empty() { &code } else { hash };
    notes.set_item(key, value)?;
    // Numeric versionCode keys are the legacy format. A 64-digit hash is still
    // a hash and should survive as long as its APK is on the shelf.
    let mut numeric = Vec::new();
    for item in notes
        .call_method0("keys")?
        .try_iter()?
        .collect::<PyResult<Vec<_>>>()?
    {
        let k: String = item.extract()?;
        if k.chars().count() != 64 && item.call_method0("isdecimal")?.is_truthy()? {
            numeric.push(item);
        } else if k != key && live.as_ref().is_some_and(|set| !set.contains(&k)) {
            notes.del_item(item)?;
        }
    }
    if numeric.len() > 3 {
        let py = c.py();
        let sorted = PyList::new(py, numeric)?;
        let kwargs = PyDict::new(py);
        kwargs.set_item("key", py.import("builtins")?.getattr("int")?)?;
        sorted.call_method("sort", (), Some(&kwargs))?;
        for key in sorted.iter().take(sorted.len() - 3) {
            notes.del_item(key)?;
        }
    }
    save(
        c,
        "whatsnew",
        sid,
        package,
        &json_dump(c.py(), notes, false, false)?,
    )
}

#[pyfunction]
fn db_copy_whats_new(
    c: &Obj<'_>,
    source: i64,
    target: i64,
    package: &str,
    v: &Obj<'_>,
    limit: usize,
) -> PyResult<()> {
    let note = version_note(&load(c, "whatsnew", source, package)?, v)?;
    if !note.is_empty() {
        db_set_whats_new(
            c,
            target,
            package,
            number(v, "version_code")?,
            &note,
            &text(v, "sha256")?,
            limit,
        )?;
    }
    Ok(())
}

#[derive(Default)]
pub(super) struct Rejected {
    pub hashes: BTreeSet<String>,
    codes: BTreeSet<(String, i64)>,
}

pub(super) fn rejected(c: &Obj<'_>, sid: i64, package: &str) -> PyResult<Rejected> {
    let state = load(c, "rejected", sid, package)?;
    let (hashes, codes) = if state.is_instance_of::<PyList>() {
        (state, PyList::empty(c.py()).into_any())
    } else {
        (
            state.call_method1("get", ("sha256", PyList::empty(c.py())))?,
            state.call_method1("get", ("codes", PyList::empty(c.py())))?,
        )
    };
    let mut rejected = Rejected {
        hashes: hashes.extract::<Vec<String>>()?.into_iter().collect(),
        ..Default::default()
    };
    for code in codes.try_iter()? {
        let code = code?;
        rejected
            .codes
            .insert((code.get_item(0)?.extract()?, code.get_item(1)?.extract()?));
    }
    Ok(rejected)
}

#[pyfunction]
fn db_rejected_apk(c: &Obj<'_>, sid: i64, package: &str, hash: &str) -> PyResult<bool> {
    Ok(rejected(c, sid, package)?.hashes.contains(hash))
}

#[pyfunction]
fn db_rejected_code(
    c: &Obj<'_>,
    sid: i64,
    package: &str,
    source: &str,
    code: i64,
) -> PyResult<bool> {
    Ok(rejected(c, sid, package)?
        .codes
        .contains(&(source.to_owned(), code)))
}

#[pyfunction]
fn db_reject_pending(
    c: &Obj<'_>,
    sid: i64,
    package: &str,
    id: i64,
    expected: Option<&str>,
) -> PyResult<Option<Vec<String>>> {
    let row = c.one(
        "SELECT dir, sha256, source, version_code FROM android_versions
                     WHERE id=? AND shelf_id=? AND package=? AND role='pending'",
        (id, sid, package),
    )?;
    if row.is_none() || android::db_has_candidate(c, sid, package)? {
        return Ok(None);
    }
    let hash = text(&row, "sha256")?;
    if expected.is_some_and(|value| value != hash) {
        return Ok(None);
    }
    c.run("UPDATE android_apps SET check_result='rejected', last_error='' WHERE shelf_id=? AND package=?", (sid,package))?;
    let code = number(&row, "version_code")?;
    let mut blocked = rejected(c, sid, package)?;
    blocked.hashes.insert(hash.clone());
    blocked.codes.insert((text(&row, "source")?, code));
    let state = PyDict::new(c.py());
    state.set_item("sha256", blocked.hashes.into_iter().collect::<Vec<_>>())?;
    state.set_item("codes", blocked.codes.into_iter().collect::<Vec<_>>())?;
    save(
        c,
        "rejected",
        sid,
        package,
        &json_dump(c.py(), state, true, false)?,
    )?;
    c.run("DELETE FROM android_versions WHERE id=?", (id,))?;
    android::clear_pending(c, sid, package)?;
    let notes = load(c, "whatsnew", sid, package)?;
    for key in [hash, code.to_string()] {
        notes.call_method1("pop", (key, c.py().None()))?;
    }
    save(
        c,
        "whatsnew",
        sid,
        package,
        &json_dump(c.py(), notes, false, false)?,
    )?;
    Ok(Some(vec![text(&row, "dir")?]))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn release_text_is_limited_by_codepoints_and_normalized_before_display() {
        assert_eq!(
            limited_text(" 🌏\r\n\r\n\n\u{202e}новое \t\n", 4),
            "🌏\n\nн…"
        );
        assert_eq!(limited_text(" a\u{0001}\t \n b \n", 50), "a\n b");
    }
}
