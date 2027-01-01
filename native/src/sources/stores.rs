//! Store records, strict update checks, and file metadata.
use super::{PACKAGE, integer, py_integer, string};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList};
use regex::Regex;
use std::sync::LazyLock;

type StoreApp = (
    i128,
    String,
    String,
    String,
    i128,
    String,
    i128,
    String,
    i128,
    String,
);
type GalleryApp = (
    String,
    String,
    String,
    String,
    i128,
    String,
    String,
    String,
    i128,
);

#[pyfunction]
fn src_rustore(record: &Bound<'_, PyDict>, strict: bool) -> PyResult<StoreApp> {
    let version = integer(record, "versionCode")?;
    if strict {
        let raw = record.as_any().get_item("versionCode")?;
        if version <= 0 || !raw.is_instance_of::<PyInt>() || raw.is_instance_of::<PyBool>() {
            return Err(PyValueError::new_err("versionCode"));
        }
    }
    let mut sig = string(record, "signature")?.to_ascii_lowercase();
    sig.retain(|c| c.is_ascii_hexdigit());
    if sig.len() != 64 {
        sig.clear();
    }
    let notes = record
        .get_item("whatsNew")?
        .and_then(|v| v.extract().ok())
        .unwrap_or_default();
    Ok((
        py_integer(&record.as_any().get_item("appId")?)?,
        record.as_any().get_item("packageName")?.str()?.extract()?,
        string(record, "appName")?,
        string(record, "versionName")?,
        version,
        sig,
        integer(record, "price")?,
        string(record, "iconUrl")?,
        integer(record, "fileSize")?,
        notes,
    ))
}

#[pyfunction]
fn src_rustore_apk(urls: &Bound<'_, PyList>) -> PyResult<String> {
    match urls.len() {
        0 => {
            return Err(PyValueError::new_err(
                "RuStore не предлагает единый APK для этого приложения — выберите другой источник или установите через RuStore",
            ));
        }
        1 => (),
        _ => {
            return Err(PyValueError::new_err(
                "RuStore отдаёт набор файлов, а не один APK",
            ));
        }
    }
    let url: String = urls
        .get_item(0)?
        .cast::<PyDict>()?
        .as_any()
        .get_item("url")?
        .extract()?;
    Ok(if let Some(stem) = url.strip_suffix(".zip") {
        format!("{stem}.apk")
    } else {
        url
    })
}

#[pyfunction]
fn src_gallery(resp: &Bound<'_, PyDict>, pkg: &str) -> PyResult<Option<GalleryApp>> {
    if !resp.as_any().get_item("rtnCode")?.eq(0)? {
        return Err(PyValueError::new_err("rtnCode"));
    }
    for entry in resp.as_any().get_item("list")?.cast::<PyList>()? {
        let Ok(rec) = entry.cast_into::<PyDict>() else {
            continue;
        };
        if !rec
            .get_item("package")?
            .is_some_and(|s| s.eq(pkg).unwrap_or(false))
        {
            continue;
        }
        let mut digest = string(&rec, "sha256")?.to_lowercase();
        if digest.chars().count() != 64 {
            digest.clear();
        }
        let mut url = string(&rec, "fullDownUrl")?;
        if url.is_empty() {
            url = rec.as_any().get_item("downurl")?.str()?.extract()?;
        }
        return Ok(Some((
            rec.as_any().get_item("id")?.str()?.extract()?,
            pkg.into(),
            string(&rec, "name")?,
            string(&rec, "version")?,
            py_integer(&rec.as_any().get_item("versionCode")?)?,
            url,
            digest,
            string(&rec, "icon")?,
            integer(&rec, "size")?,
        )));
    }
    Ok(None)
}

static APK_NAME: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^(.+)\.\d+\.apk$").unwrap());
#[pyfunction]
fn src_gallery_package(url: &str) -> Option<&str> {
    let (_, filename) = url.split('?').next()?.rsplit_once('/')?;
    let package = APK_NAME.captures(filename)?.get(1)?.as_str();
    PACKAGE.is_match(package).then_some(package)
}

type FdPackage = (i128, Vec<(String, i128)>);
#[pyfunction]
fn src_fd_package(raw: &[u8]) -> PyResult<FdPackage> {
    let bad = || PyValueError::new_err("F-Droid");
    let data: serde_json::Value = serde_json::from_slice(raw).map_err(|_| bad())?;
    let suggested = super::catalog::int(&data["suggestedVersionCode"]).ok_or_else(bad)?;
    let mut versions = Vec::new();
    for item in data["packages"].as_array().ok_or_else(bad)? {
        let name = item.get("versionName").ok_or_else(bad)?;
        let name = name
            .as_str()
            .map(str::to_owned)
            .unwrap_or_else(|| name.to_string());
        versions.push((
            name,
            super::catalog::int(&item["versionCode"]).ok_or_else(bad)?,
        ));
    }
    Ok((suggested, versions))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(src_rustore, m)?)?;
    m.add_function(wrap_pyfunction!(src_rustore_apk, m)?)?;
    m.add_function(wrap_pyfunction!(src_gallery, m)?)?;
    m.add_function(wrap_pyfunction!(src_gallery_package, m)?)?;
    m.add_function(wrap_pyfunction!(src_fd_package, m)?)?;
    Ok(())
}
