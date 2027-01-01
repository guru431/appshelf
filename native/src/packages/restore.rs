//! Read-only inventory and disk-space planning for a resumable restore.
use super::invalid;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};
use regex::Regex;
use sha2::{Digest, Sha256};
use std::collections::{BTreeSet, HashSet};
use std::fs::{File, read_dir};
use std::io;
use std::path::{Component, PathBuf};
use std::sync::LazyLock;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(pkg_restore_inventory, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_restore_status, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_daily_rotation, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_restore_plan, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_build_digest, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_release_report, m)?)
}

type Status<'py> = (u64, u64, u64, u64, Bound<'py, PyDict>);

/// Only inspect file types and lengths; secrets never enter the result.
#[pyfunction]
fn pkg_restore_status<'py>(
    c: &Bound<'py, PyAny>,
    secrets: PathBuf,
    cookie_key: PathBuf,
    key_length: u64,
    optional: (Option<PathBuf>, Option<PathBuf>),
) -> PyResult<Status<'py>> {
    let py = c.py();
    let query = |sql: &str| -> PyResult<u64> {
        c.call_method1("execute", (sql,))?
            .call_method0("fetchone")?
            .get_item(0)?
            .extract()
    };
    let paths = [
        ("APPSHELF_SOURCES_CA", optional.0),
        ("APPSHELF_BACKUP_AGE_RECIPIENTS", optional.1),
    ];
    let result = py.detach(|| {
        let env = secrets
            .join("appshelf.env")
            .metadata()
            .is_ok_and(|m| m.is_file() && m.len() > 0);
        let key = cookie_key
            .metadata()
            .is_ok_and(|m| m.is_file() && m.len() == key_length);
        let mut result = vec![("appshelf.env", env), ("cookie-key", key)];
        for (setting, path) in paths {
            if let Some(path) = path {
                let ready = path.file_name().is_some_and(|name| {
                    secrets
                        .join(name)
                        .metadata()
                        .is_ok_and(|m| m.is_file() && m.len() > 0)
                });
                result.push((setting, ready));
            }
        }
        result
    });
    let files = PyDict::new(py);
    for (name, ready) in result {
        files.set_item(name, ready)?;
    }
    Ok((
        query("SELECT COUNT(*) FROM accounts")?,
        query("SELECT COUNT(*) FROM google_accounts WHERE play!='none'")?,
        query("SELECT COUNT(*) FROM users")?,
        query("PRAGMA user_version")?,
        files,
    ))
}

/// Plan only. The caller publishes and verifies the new snapshot before removing any older one.
#[pyfunction]
fn pkg_daily_rotation(
    py: Python<'_>,
    dest: PathBuf,
    current: String,
    encrypted: bool,
    keep: usize,
) -> PyResult<Vec<PathBuf>> {
    static DAILY: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^appshelf-\d{4}-\d{2}-\d{2}\.db$").unwrap());
    py.detach(move || {
        let suffix = if encrypted { ".age" } else { "" };
        let matches = |name: &str| {
            name.strip_suffix(suffix)
                .is_some_and(|stem| DAILY.is_match(stem))
        };
        if !matches(&current) {
            return Err(invalid("неверное имя ночного снимка"));
        }
        let mut existing = BTreeSet::new();
        for entry in read_dir(&dest)? {
            let entry = entry?;
            let Ok(name) = entry.file_name().into_string() else {
                continue;
            };
            if !matches(&name) {
                continue;
            }
            if !entry.file_type()?.is_file() {
                return Err(invalid(
                    "имя ночного снимка занято ссылкой или файлом неподдерживаемого типа",
                ));
            }
            existing.insert(name);
        }
        if existing.last().is_some_and(|last| last > &current) {
            return Err(invalid(
                "в каталоге уже есть снимок с более поздней датой — проверьте часы",
            ));
        }
        existing.insert(current);
        let retire = if keep == 0 {
            0
        } else {
            existing.len().saturating_sub(keep)
        };
        Ok(existing
            .into_iter()
            .take(retire)
            .map(|name| dest.join(name))
            .collect())
    })
}

type Rules<'py> = (
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
);

#[pyfunction]
fn pkg_restore_inventory<'py>(
    c: &Bound<'py, PyAny>,
    tokens: (Bound<'py, PyDict>, Bound<'py, PyDict>),
    rules: Rules<'py>,
    apk_name: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyDict>> {
    let files = PyDict::new(c.py());
    let (token_re, ipa_re, apk_re, package_re) = rules;
    for (android, table, column, owners, dir_re) in [
        (false, "versions", "account_id", tokens.0, ipa_re),
        (true, "android_versions", "shelf_id", tokens.1, apk_re),
    ] {
        let bad_row = || {
            invalid(if android {
                "некорректная запись APK в базе — сначала выполните appshelf check"
            } else {
                "некорректная запись IPA в базе — сначала выполните appshelf check"
            })
        };
        let rows = c.call_method1("execute", (format!("SELECT * FROM {table}"),))?;
        for row in rows.try_iter()? {
            let row = row?;
            let token = owners
                .get_item(row.get_item(column)?)?
                .ok_or_else(bad_row)?;
            let dir = row.get_item("dir")?;
            if token_re.call_method1("fullmatch", (&token,))?.is_none()
                || dir_re.call_method1("fullmatch", (&dir,))?.is_none()
            {
                return Err(bad_row());
            }
            let folder = token.extract::<PathBuf>()?.join(dir.extract::<PathBuf>()?);
            let name = if android {
                let package = row.get_item("package")?;
                if package_re.call_method1("fullmatch", (&package,))?.is_none() {
                    return Err(bad_row());
                }
                apk_name
                    .call1((package, row.get_item("version_name")?))?
                    .extract::<PathBuf>()?
            } else {
                PathBuf::from("app.ipa")
            };
            files.set_item(folder.join(name), row.get_item("sha256")?)?;
            files.set_item(folder.join("icon.png"), "")?;
            if !android {
                files.set_item(folder.join("manifest.plist"), "")?;
            }
        }
    }
    Ok(files)
}

type Space = (usize, i128, i128, i128, i128);

#[pyfunction]
fn pkg_restore_plan<'py>(
    files: &Bound<'py, PyDict>,
    source: PathBuf,
    archive: PathBuf,
    database_size: u64,
    sha256: &Bound<'py, PyAny>,
) -> PyResult<(Bound<'py, PyList>, Space)> {
    let py = files.py();
    let remaining = PyList::empty(py);
    let (mut total, mut reused, mut growth, mut peak) = (database_size as i128, 0, 0, 0);
    for (relative, digest) in files {
        let relative = relative.extract::<PathBuf>()?;
        if relative
            .components()
            .any(|part| !matches!(part, Component::Normal(_)))
        {
            return Err(invalid("некорректный путь в наборе восстановления"));
        }
        let src = source.join(&relative).into_pyobject(py)?;
        let target = archive.join(&relative).into_pyobject(py)?;
        // Preserve pathlib normalization, including non-existent or UNC destinations.
        if !src.call_method0("is_file")?.is_truthy()? || !src.call_method0("resolve")?.eq(&src)? {
            return Err(invalid(
                "файл архива недоступен или изменился — повторите подготовку",
            ));
        }
        if !target.call_method0("resolve")?.eq(&target)? {
            return Err(invalid(
                "в рабочем каталоге набора обнаружен посторонний объект",
            ));
        }
        let present = target.call_method0("is_file")?.is_truthy()?;
        if !present && target.call_method0("exists")?.is_truthy()? {
            return Err(invalid(
                "в рабочем каталоге набора обнаружен посторонний объект",
            ));
        }
        let size = src
            .call_method0("stat")?
            .getattr("st_size")?
            .extract::<u64>()? as i128;
        total += size;
        let expected = if digest.is_truthy()? {
            digest
        } else {
            sha256.call1((&src,))?
        };
        let old_size = if present {
            target
                .call_method0("stat")?
                .getattr("st_size")?
                .extract::<u64>()? as i128
        } else {
            0
        };
        if present && old_size == size && sha256.call1((&target,))?.eq(&expected)? {
            reused += size;
            continue;
        }
        remaining.append((src, target, expected))?;
        // The old file is still present while the replacement is being verified.
        peak = peak.max(growth + size);
        growth += size - old_size;
    }
    peak = peak.max(growth + database_size as i128);
    Ok((
        remaining,
        (files.len() + 1, total, reused, total - reused, peak),
    ))
}

#[pyfunction]
fn pkg_build_digest(py: Python<'_>, parts: Vec<PathBuf>) -> PyResult<String> {
    Ok(py.detach(move || -> io::Result<_> {
        let mut digest = Sha256::new();
        for path in parts {
            io::copy(&mut File::open(path)?, &mut digest)?;
        }
        Ok(format!("{:x}", digest.finalize()))
    })?)
}

fn release_size(directory: PathBuf) -> io::Result<u128> {
    let mut stack = vec![directory];
    let mut total = 0u128;
    while let Some(folder) = stack.pop() {
        for entry in read_dir(folder)? {
            let entry = entry?;
            let kind = entry.file_type()?;
            if kind.is_dir() {
                stack.push(entry.path());
            } else if kind.is_file() {
                total += entry.metadata()?.len() as u128;
            }
        }
    }
    Ok(total)
}

#[pyfunction]
fn pkg_release_report<'py>(
    py: Python<'py>,
    folders: Vec<PathBuf>,
    current: PathBuf,
    running: HashSet<String>,
    complete: bool,
    now: f64,
) -> PyResult<Bound<'py, PyDict>> {
    let mut releases = py.detach(move || -> io::Result<_> {
        let mut releases = Vec::new();
        for folder in folders {
            let time = folder.metadata()?.modified()?;
            let timestamp = time
                .duration_since(std::time::UNIX_EPOCH)
                .map_or_else(|e| -e.duration().as_secs_f64(), |d| d.as_secs_f64());
            let name = folder
                .file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .into_owned();
            let active = folder == current;
            releases.push((timestamp, name, active, release_size(folder)?));
        }
        Ok(releases)
    })?;
    releases.sort_by(|a, b| b.0.total_cmp(&a.0).then_with(|| b.1.cmp(&a.1)));
    let active = releases.iter().find(|row| row.2).map(|row| row.0);
    let previous = releases
        .iter()
        .position(|row| !row.2 && active.is_none_or(|t| row.0 <= t));
    let output = PyDict::new(py);
    let list = PyList::empty(py);
    let mut total = 0u128;
    for (i, (time, name, active, size)) in releases.into_iter().enumerate() {
        let entry = PyDict::new(py);
        entry.set_item("release", &name)?;
        entry.set_item("size", size)?;
        entry.set_item("age_days", ((now - time) / 86400.0).floor().max(0.0) as u64)?;
        entry.set_item("current", active)?;
        entry.set_item("previous_candidate", Some(i) == previous)?;
        entry.set_item(
            "in_use",
            if running.contains(&name) {
                Some(true)
            } else {
                complete.then_some(false)
            },
        )?;
        list.append(entry)?;
        total += size;
    }
    output.set_item("size", total)?;
    output.set_item("releases", list)?;
    Ok(output)
}
