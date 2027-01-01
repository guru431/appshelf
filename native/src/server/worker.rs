use pyo3::{
    prelude::*,
    types::{PyDict, PyList},
};
use serde_json::Value;
use std::{collections::HashSet, path::PathBuf};

type NextJob<'py> = (&'static str, Bound<'py, PyAny>, String, usize, bool);

#[pyfunction]
fn take_job<'py>(
    c: &Bound<'py, PyAny>,
    apple: &Bound<'py, PyAny>,
    android: &Bound<'py, PyAny>,
    last: &str,
    count: usize,
    batch: usize,
) -> PyResult<NextJob<'py>> {
    let background = || apple.call1((c, ("check_removed",)));
    if count >= batch {
        let job = background()?;
        if !job.is_none() {
            return Ok(("apple", job, last.to_owned(), 0, true));
        }
    }
    let order = if last == "apple" {
        ["android", "apple"]
    } else {
        ["apple", "android"]
    };
    for platform in order {
        let job = if platform == "apple" {
            apple.call1((c, ("publish", "refresh_history")))?
        } else {
            android.call1((c,))?
        };
        if !job.is_none() {
            return Ok((platform, job, platform.to_owned(), count + 1, false));
        }
    }
    Ok(("apple", background()?, last.to_owned(), 0, false))
}

#[pyfunction]
fn merge_progress<'py>(
    prev: &Bound<'py, PyAny>,
    cur: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyDict>> {
    if !prev.is_truthy()? {
        return Ok(cur.clone());
    }
    let result = cur.copy()?;
    let base =
        prev.get_item("done")?.extract::<i64>()? - prev.get_item("errors")?.extract::<i64>()?;
    for k in ["done", "total", "added", "missing"] {
        let offset = if matches!(k, "done" | "total") {
            base
        } else {
            prev.get_item(k)?.extract()?
        };
        result.set_item(k, offset + cur.as_any().get_item(k)?.extract::<i64>()?)?;
    }
    Ok(result)
}

#[pyfunction]
fn version_dir_name(
    c: &Bound<'_, PyAny>,
    used: &Bound<'_, PyAny>,
    aid: i64,
    root: PathBuf,
    app: i64,
    version: &str,
    external: &str,
) -> PyResult<String> {
    let safe = |s: &str| {
        s.chars()
            .map(|ch| {
                if ch.is_ascii_alphanumeric() || "._-".contains(ch) {
                    ch
                } else {
                    '_'
                }
            })
            .collect::<String>()
    };
    let base = format!(
        "{app}-{}",
        if version.is_empty() {
            "v".into()
        } else {
            safe(version)
        }
    );
    let mut name = base.clone();
    let mut suffix = 1;
    while used.call1((c, aid, &name))?.is_truthy()? || root.join(&name).exists() {
        let n = if suffix == 1 {
            safe(external)
        } else {
            suffix.to_string()
        };
        name = format!("{base}-{n}");
        suffix += 1;
    }
    Ok(name)
}

#[pyfunction]
fn ipa_complete(py: Python<'_>, root: PathBuf, size: u64) -> bool {
    py.detach(move || {
        ["app.ipa", "icon.png", "manifest.plist"]
            .iter()
            .all(|name| {
                root.join(name).metadata().is_ok_and(|m| {
                    m.is_file()
                        && if *name == "app.ipa" {
                            m.len() == size
                        } else {
                            m.len() > 0
                        }
                })
            })
    })
}

#[pyfunction]
pub(super) fn upload_available(py: Python<'_>, payload: &str, strict: bool) -> bool {
    py.detach(|| {
        let Ok(value) = serde_json::from_str::<Value>(payload) else {
            return false;
        };
        let Some(path) = value["path"].as_str().filter(|s| !s.is_empty()) else {
            return false;
        };
        if strict {
            std::path::Path::new(path).is_file()
        } else {
            std::path::Path::new(path).exists()
        }
    })
}

#[pyfunction]
fn home_recovery(
    name: &str,
    deleted: &str,
    known: bool,
    buried: bool,
    exists: bool,
) -> &'static str {
    let aid = name.strip_prefix(deleted).unwrap_or(name);
    if name.starts_with(".new-") {
        return "temporary";
    }
    if aid.is_empty() || !aid.bytes().all(|c| c.is_ascii_digit()) {
        return "keep";
    }
    if name.starts_with(deleted) {
        if !known {
            "deleted"
        } else if exists {
            "temporary"
        } else {
            "restore"
        }
    } else if buried && !known {
        "deleted"
    } else {
        "keep"
    }
}

fn versions<'py>(c: &Bound<'py, PyAny>, sid: i64, pkg: &str) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let dict = c.py().import("builtins")?.getattr("dict")?;
    c.call_method1(
        "execute",
        (
            "SELECT * FROM android_versions WHERE shelf_id=? AND package=? ORDER BY id",
            (sid, pkg),
        ),
    )?
    .try_iter()?
    .map(|r| dict.call1((r?,)))
    .collect()
}

#[pyfunction]
fn link_conflicts<'py>(c: &Bound<'py, PyAny>, src: i64, dst: i64) -> PyResult<Bound<'py, PyList>> {
    let rows = PyList::empty(c.py());
    let apps = c.call_method1(
        "execute",
        (
            "SELECT a.* FROM android_apps a JOIN android_apps b ON a.package=b.package \
        WHERE a.shelf_id=? AND b.shelf_id=? ORDER BY a.package",
            (src, dst),
        ),
    )?;
    for app in apps.try_iter()? {
        let app = app?;
        let pkg = app.get_item("package")?.extract::<String>()?;
        let from = versions(c, src, &pkg)?;
        let kept = versions(c, dst, &pkg)?;
        let mut current = None;
        let mut seen = HashSet::new();
        for v in &kept {
            if current.is_none() && v.get_item("role")?.eq("current")? {
                current = Some(v);
            }
            seen.insert(v.get_item("sha256")?.extract::<String>()?);
        }
        let mut pinned = 0;
        for v in &from {
            let unique = seen.insert(v.get_item("sha256")?.extract::<String>()?);
            let accepted = if let Some(cur) = current {
                unique
                    && !matches!(
                        v.get_item("role")?.extract::<String>()?.as_str(),
                        "pending" | "candidate"
                    )
                    && v.get_item("signer")?.eq(cur.get_item("signer")?)?
                    && v.get_item("version_code")?
                        .le(cur.get_item("version_code")?)?
            } else {
                false
            };
            v.set_item("eligible", accepted)?;
            pinned += v.get_item("pinned")?.extract::<i64>()?;
        }
        let row = PyDict::new(c.py());
        row.set_item("package", pkg)?;
        row.set_item("name", app.get_item("name")?)?;
        row.set_item("paid", app.get_item("paid")?)?;
        row.set_item("current", current)?;
        row.set_item("count", from.len())?;
        row.set_item("pinned", pinned)?;
        row.set_item("versions", from)?;
        row.set_item("kept", kept)?;
        rows.append(row)?;
    }
    Ok(rows)
}

#[pyfunction]
fn link_selection(
    conflicts: Vec<Bound<'_, PyAny>>,
    selected: HashSet<i64>,
    pins: HashSet<i64>,
) -> PyResult<bool> {
    let mut eligible = HashSet::new();
    for app in conflicts {
        for v in app.get_item("versions")?.try_iter()? {
            let v = v?;
            if v.get_item("eligible")?.is_truthy()? {
                eligible.insert(v.get_item("id")?.extract::<i64>()?);
            }
        }
    }
    Ok(selected.is_subset(&eligible) && pins.is_subset(&eligible))
}

#[pyfunction]
fn merge_shelves(
    c: &Bound<'_, PyAny>,
    db: &Bound<'_, PyAny>,
    src: i64,
    dst: i64,
    copy: &Bound<'_, PyAny>,
) -> PyResult<()> {
    let packages = |id: i64| -> PyResult<Vec<String>> {
        c.call_method1(
            "execute",
            ("SELECT package FROM android_apps WHERE shelf_id=?", (id,)),
        )?
        .try_iter()?
        .map(|r| r?.get_item(0)?.extract())
        .collect()
    };
    let theirs: HashSet<_> = packages(dst)?.into_iter().collect();
    for pkg in packages(src)? {
        if theirs.contains(&pkg) {
            continue;
        }
        c.call_method1(
            "execute",
            (
                "UPDATE android_apps SET shelf_id=? WHERE shelf_id=? AND package=?",
                (dst, src, &pkg),
            ),
        )?;
        for key in [
            "_rejected_key",
            "pending_mail_key",
            "updated_key",
            "_whats_new_key",
            "_pending_source_key",
        ] {
            let f = db.getattr(key)?;
            c.call_method1(
                "execute",
                (
                    "UPDATE OR REPLACE state SET key=? WHERE key=?",
                    (f.call1((dst, &pkg))?, f.call1((src, &pkg))?),
                ),
            )?;
        }
        let rows = c
            .call_method1(
                "execute",
                (
                    "SELECT * FROM android_versions WHERE shelf_id=? AND package=?",
                    (src, &pkg),
                ),
            )?
            .call_method0("fetchall")?;
        for row in rows.try_iter()? {
            let row = row?;
            let dir = copy.call1((&row,))?;
            c.call_method1(
                "execute",
                (
                    "UPDATE android_versions SET shelf_id=?, dir=? WHERE id=?",
                    (dst, dir, row.get_item("id")?),
                ),
            )?;
        }
    }
    let placeholders = vec!["?"; theirs.len()].join(",");
    let args = PyList::new(c.py(), [dst, src])?;
    for pkg in theirs {
        args.append(pkg)?;
    }
    c.call_method1("execute",(format!("UPDATE android_jobs SET shelf_id=? WHERE shelf_id=? AND status='queued' AND package NOT IN ({placeholders})"),args))?;
    Ok(())
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(take_job, m)?)?;
    m.add_function(wrap_pyfunction!(merge_progress, m)?)?;
    m.add_function(wrap_pyfunction!(version_dir_name, m)?)?;
    m.add_function(wrap_pyfunction!(ipa_complete, m)?)?;
    m.add_function(wrap_pyfunction!(upload_available, m)?)?;
    m.add_function(wrap_pyfunction!(home_recovery, m)?)?;
    m.add_function(wrap_pyfunction!(link_conflicts, m)?)?;
    m.add_function(wrap_pyfunction!(link_selection, m)?)?;
    m.add_function(wrap_pyfunction!(merge_shelves, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_recover_known_or_buried_accounts() {
        assert_eq!(home_recovery("123", "gone-", false, false, false), "keep");
        assert_eq!(
            home_recovery("gone-123", "gone-", true, false, false),
            "restore"
        );
        assert_eq!(home_recovery("123", "gone-", false, true, false), "deleted");
    }
}
