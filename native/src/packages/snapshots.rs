//! Compare snapshot contents without retaining archive paths or shelf tokens.
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};
use std::collections::{BTreeMap, BTreeSet, HashSet};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(pkg_snapshot_read, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_snapshot_compare, m)?)
}

#[pyfunction]
fn pkg_snapshot_read<'py>(c: &Bound<'py, PyAny>, side: &str) -> PyResult<Bound<'py, PyDict>> {
    let py = c.py();
    let result = PyDict::new(py);
    for (platform, table, owner, app, label) in [
        ("IPA", "versions", "account_id", "app_id", "version"),
        (
            "APK",
            "android_versions",
            "shelf_id",
            "package",
            "version_name",
        ),
    ] {
        let android = platform == "APK";
        if android
            && c.call_method1(
                "execute",
                ("SELECT 1 FROM sqlite_master WHERE type='table' AND name='android_versions'",),
            )?
            .call_method0("fetchone")?
            .is_none()
        {
            continue;
        }
        let mut required = BTreeSet::from([
            owner,
            app,
            label,
            "sha256",
            "size",
            "role",
            "pinned",
            if android {
                "source"
            } else {
                "external_version_id"
            },
        ]);
        for row in c
            .call_method1("execute", (format!("PRAGMA table_info({table})"),))?
            .try_iter()?
        {
            let field = row?.get_item("name")?.extract::<String>()?;
            required.remove(field.as_str());
        }
        if !required.is_empty() {
            let schema = c
                .call_method1("execute", ("PRAGMA user_version",))?
                .call_method0("fetchone")?
                .get_item(0)?
                .extract::<i64>()?;
            let fields = required.into_iter().collect::<Vec<_>>().join(", ");
            return Err(PyValueError::new_err(format!(
                "--{side} · схема версии {schema}, для сравнения в {table} нет полей {fields}"
            )));
        }
        for row in c
            .call_method1("execute", (format!("SELECT * FROM {table}"),))?
            .try_iter()?
        {
            let row = row?;
            let shelf = row.get_item(owner)?;
            let app_id = row.get_item(app)?.str()?;
            let digest = row.get_item("sha256")?;
            let size = row.get_item("size")?;
            let version = row.get_item(label)?;
            let identity = if digest.is_truthy()? {
                digest.str()?
            } else {
                let external = if android {
                    "".into_pyobject(py)?.into_any()
                } else {
                    row.get_item("external_version_id")?
                };
                (external, &version, &size).into_pyobject(py)?.str()?
            };
            let record = PyDict::new(py);
            record.set_item("platform", platform)?;
            record.set_item("shelf", &shelf)?;
            record.set_item("application", &app_id)?;
            record.set_item("version", version)?;
            record.set_item("sha256", digest)?;
            record.set_item("size", size)?;
            record.set_item("role", row.get_item("role")?)?;
            record.set_item("pinned", row.get_item("pinned")?.is_truthy()?)?;
            record.set_item("own_file", android && row.get_item("source")?.eq("upload")?)?;
            result.set_item((platform, shelf, app_id, identity), record)?;
        }
    }
    Ok(result)
}

type VersionKey = (String, i64, String, String);
type AppKey = (String, i64, String);
type Content = (Option<String>, String, i64);

#[derive(Default)]
struct Group {
    before: Vec<(Content, bool, bool)>,
    saved: HashSet<Content>,
    current: Option<String>,
    available: Vec<String>,
    pending: Vec<String>,
}

impl Group {
    fn append(&mut self, row: &Bound<'_, PyAny>, before: bool) -> PyResult<()> {
        let role: String = row.get_item("role")?.extract()?;
        let version: String = row.get_item("version")?.extract()?;
        if !matches!(role.as_str(), "current" | "previous" | "kept") {
            if !before {
                self.pending.push(version);
            }
            return Ok(());
        }
        let key = (
            row.get_item("sha256")?.extract()?,
            version.clone(),
            row.get_item("size")?.extract()?,
        );
        if before {
            self.before.push((
                key,
                row.get_item("pinned")?.is_truthy()?,
                row.get_item("own_file")?.is_truthy()?,
            ));
        } else {
            if role == "current" && self.current.is_none() {
                self.current = Some(version.clone());
            }
            self.available.push(version);
            self.saved.insert(key);
        }
        Ok(())
    }

    fn result<'py>(self, py: Python<'py>, key: AppKey) -> PyResult<Bound<'py, PyDict>> {
        let row = PyDict::new(py);
        row.set_item("platform", key.0)?;
        row.set_item("shelf", key.1)?;
        row.set_item("application", key.2)?;
        row.set_item("current", self.current)?;
        row.set_item("available", self.available)?;
        row.set_item("pending", self.pending)?;
        row.set_item(
            "lost_last_accepted",
            !self.before.is_empty() && self.saved.is_empty(),
        )?;
        let mut pinned = Vec::new();
        let mut uploads = Vec::new();
        for (content, pin, upload) in self.before {
            if self.saved.contains(&content) {
                continue;
            }
            if pin {
                pinned.push(content.1.clone());
            }
            if upload {
                uploads.push(content.1);
            }
        }
        row.set_item("lost_pinned", pinned)?;
        row.set_item("lost_uploads", uploads)?;
        Ok(row)
    }
}

#[pyfunction]
fn pkg_snapshot_compare<'py>(
    older: &Bound<'py, PyDict>,
    newer: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyDict>> {
    let py = older.py();
    let out = PyDict::new(py);
    let mut groups = BTreeMap::<AppKey, Group>::new();
    let changes = PyList::empty(py);
    for (records, other, phase) in [(older, newer, "removed"), (newer, older, "added")] {
        let before = phase == "removed";
        let mut keys = BTreeSet::new();
        // Keep version order from the original query within each application.
        for (key, row) in records {
            let version: VersionKey = key.extract()?;
            groups
                .entry((version.0.clone(), version.1, version.2.clone()))
                .or_default()
                .append(&row, before)?;
            keys.insert(version);
        }
        let unique = PyList::empty(py);
        let mut total = 0i128;
        for key in keys {
            let row = records.as_any().get_item(&key)?;
            match other.get_item(&key)? {
                None => {
                    total += row.get_item("size")?.extract::<i64>()? as i128;
                    unique.append(row)?;
                }
                Some(after) if before && !row.eq(&after)? => {
                    let change = PyDict::new(py);
                    change.set_item("before", row)?;
                    change.set_item("after", after)?;
                    changes.append(change)?;
                }
                _ => {}
            }
        }
        out.set_item(phase, unique)?;
        out.set_item(format!("{phase}_bytes"), total)?;
    }
    let apps = PyList::empty(py);
    for (key, group) in groups {
        apps.append(group.result(py, key)?)?;
    }
    out.set_item("applications", apps)?;
    out.set_item("changed", changes)?;
    Ok(out)
}
