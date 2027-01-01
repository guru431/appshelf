//! Normalize document fields and select archive entries. Plist and image codecs
//! remain Python adapters, as do the public immutable IpaInfo / ApkInfo objects.
use super::invalid;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PySet, PyString, PyTuple};
use regex::Regex;
use std::collections::BTreeSet;
use std::sync::LazyLock;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(pkg_apk_members, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_apk_fields, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_launcher_names, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_resource_label, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_ipa_plist, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_ipa_fields, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_ipa_icons, m)?)
}

#[pyfunction]
fn pkg_apk_members(names: &Bound<'_, PyList>) -> PyResult<(Option<String>, Vec<String>)> {
    static V1: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?i)^META-INF/[^/]+\.(RSA|DSA|EC)\n?$").unwrap());
    let mut first: Option<String> = None;
    let mut abis = BTreeSet::new();
    for entry in names {
        let name = entry.cast::<PyString>()?.to_str()?;
        if let Some((abi, _)) = name
            .strip_prefix("lib/")
            .and_then(|path| path.split_once('/'))
        {
            if !abi.is_empty() {
                abis.insert(abi.to_owned());
            }
        } else if V1.is_match(name) && first.as_deref().is_none_or(|old| name < old) {
            first = Some(name.to_owned());
        }
    }
    Ok((first, abis.into_iter().collect()))
}

fn attr_true(tag: &Bound<'_, PyDict>, key: &str) -> PyResult<bool> {
    let Some(value) = tag.get_item(key)? else {
        return Ok(false);
    };
    Ok((value.is_instance_of::<PyBool>() && value.is_truthy()?) || value.eq("true")?)
}

fn sdk<'py>(
    tag: &Bound<'py, PyDict>,
    key: &str,
    default: Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    if let Some(value) = tag.get_item(key)? {
        if value.is_exact_instance_of::<PyInt>() {
            return Ok(value);
        }
        if value.is_instance_of::<PyString>() && value.call_method0("isdigit")?.is_truthy()? {
            return tag.py().get_type::<PyInt>().call1((value,));
        }
    }
    Ok(default)
}

#[pyfunction]
fn pkg_apk_fields<'py>(
    manifest: &Bound<'py, PyDict>,
    versions: &Bound<'py, PyDict>,
    app: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyTuple>> {
    static PACKAGE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$").unwrap());
    let py = manifest.py();
    if manifest
        .get_item("split")?
        .unwrap_or_else(|| py.None().into_bound(py))
        .is_truthy()?
        || attr_true(manifest, "isFeatureSplit")?
    {
        return Err(invalid(
            "это часть набора split APK, а не целое приложение — браузер ставит только целый APK",
        ));
    }
    if manifest
        .get_item("requiredSplitTypes")?
        .unwrap_or_else(|| py.None().into_bound(py))
        .is_truthy()?
        || attr_true(app, "isSplitRequired")?
    {
        return Err(invalid(
            "приложению нужен набор файлов (split APK) — одним файлом из браузера не ставится",
        ));
    }
    let package = manifest
        .get_item("package")?
        .and_then(|v| v.extract::<String>().ok())
        .filter(|s| PACKAGE.is_match(s))
        .ok_or_else(|| invalid("в манифесте нет годного имени пакета"))?;
    let code = manifest
        .get_item("versionCode")?
        .filter(|v| v.is_exact_instance_of::<PyInt>())
        .and_then(|v| v.extract::<u32>().ok())
        .ok_or_else(|| invalid("в манифесте нет versionCode"))?;
    let major = match manifest.get_item("versionCodeMajor")? {
        None => 0,
        Some(v) => v
            .extract::<u32>()
            .ok()
            .filter(|&n| v.is_exact_instance_of::<PyInt>() && n < 1 << 31)
            .ok_or_else(|| invalid("в манифесте неверный versionCodeMajor"))?,
    };
    let code = ((major as u64) << 32) | code as u64;
    let min_sdk = sdk(
        versions,
        "minSdkVersion",
        1_u32.into_pyobject(py)?.into_any(),
    )?;
    let target_sdk = sdk(versions, "targetSdkVersion", min_sdk.clone())?;
    let version = manifest
        .get_item("versionName")?
        .and_then(|v| v.extract::<String>().ok())
        .unwrap_or_default();
    let label = app
        .get_item("label")?
        .and_then(|v| v.extract::<String>().ok())
        .unwrap_or_default();
    (
        package,
        code,
        version.chars().take(100).collect::<String>(),
        min_sdk,
        target_sdk,
        label.trim().chars().take(200).collect::<String>(),
    )
        .into_pyobject(py)
}

#[pyfunction]
fn pkg_launcher_names(names: &Bound<'_, PyList>) -> PyResult<(Vec<String>, Vec<String>)> {
    static MIPMAP: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^res/mipmap-[^/]+/ic_launcher\.(png|webp)\n?$").unwrap());
    static DRAWABLE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"^res/drawable-[^/]+/ic_launcher[^/]*\.(png|webp)\n?$").unwrap()
    });
    let (mut mipmap, mut drawable) = (Vec::new(), Vec::new());
    for name in names {
        let name = name.cast::<PyString>()?.to_str()?;
        if mipmap.len() < 32 && MIPMAP.is_match(name) {
            mipmap.push(name.to_owned());
        } else if drawable.len() < 32 && DRAWABLE.is_match(name) {
            drawable.push(name.to_owned());
        }
    }
    Ok((mipmap, drawable))
}

#[pyfunction]
fn pkg_resource_label(values: &Bound<'_, PyList>) -> PyResult<String> {
    let mut best = String::new();
    let mut priority = 3;
    let blank = PySet::empty(values.py())?;
    for entry in values {
        let lang: String = entry.get_item(0)?.extract()?;
        let rank = match lang.as_str() {
            "ru" => 0,
            "" => 1,
            _ => 2,
        };
        if rank >= priority {
            continue;
        }
        let original = entry.get_item(2)?;
        if blank.contains(&original)? {
            continue;
        }
        let text = original.cast::<PyString>()?.to_str()?.trim();
        if text.is_empty() {
            blank.add(original)?;
        } else {
            best = text.chars().take(200).collect();
            priority = rank;
            if rank == 0 {
                break;
            }
        }
    }
    Ok(best)
}

#[pyfunction]
fn pkg_ipa_plist(names: &Bound<'_, PyList>) -> PyResult<Option<String>> {
    static INFO: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^Payload/[^/]+\.app/Info\.plist\n?$").unwrap());
    for name in names {
        let name = name.cast::<PyString>()?.to_str()?;
        if INFO.is_match(name) {
            return Ok(Some(name.to_owned()));
        }
    }
    Ok(None)
}

fn field(dict: &Bound<'_, PyDict>, key: &str, accept_empty: bool) -> PyResult<String> {
    match dict.get_item(key)? {
        Some(value) if accept_empty || value.is_truthy()? => value.str()?.extract(),
        _ => Ok(String::new()),
    }
}

fn families(info: &Bound<'_, PyDict>) -> PyResult<&'static str> {
    let Some(value) = info.get_item("UIDeviceFamily")? else {
        return Ok("iphone");
    };
    let error = || invalid("в Info.plist UIDeviceFamily должен содержать целые номера устройств");
    let (mut phone, mut pad) = (false, false);
    let mut include = |v: &Bound<'_, PyAny>| -> PyResult<()> {
        if !v.is_exact_instance_of::<PyInt>() {
            return Err(error());
        }
        phone |= v.eq(1)?;
        pad |= v.eq(2)?;
        Ok(())
    };
    if let Ok(items) = value.cast::<PyList>() {
        for v in items {
            include(&v)?;
        }
    } else {
        include(&value)?;
    }
    Ok(match (phone, pad) {
        (true, true) => "iphone,ipad",
        (false, true) => "ipad",
        _ => "iphone",
    })
}

#[pyfunction]
fn pkg_ipa_fields<'py>(
    info: &Bound<'py, PyDict>,
    meta: &Bound<'py, PyDict>,
    date: (u16, u8, u8),
) -> PyResult<Bound<'py, PyTuple>> {
    let py = info.py();
    let version = field(info, "CFBundleShortVersionString", false)?;
    if version.is_empty() {
        return Err(invalid("в Info.plist нет CFBundleShortVersionString"));
    }
    let bundle = field(info, "CFBundleIdentifier", false)?;
    if bundle.is_empty() {
        return Err(invalid("в Info.plist нет CFBundleIdentifier"));
    }
    let invalid_id = || invalid("в iTunesMetadata.plist нет itemId");
    let id = py
        .get_type::<PyInt>()
        .call1((meta.get_item("itemId")?.ok_or_else(invalid_id)?,))
        .map_err(|_| invalid_id())?;
    if !id.gt(0)? {
        return Err(invalid_id());
    }
    let external = field(meta, "softwareVersionExternalIdentifier", false)?;
    if external.is_empty() {
        return Err(invalid(
            "в iTunesMetadata.plist нет softwareVersionExternalIdentifier",
        ));
    }
    let families = families(info)?;
    let mut name = field(info, "CFBundleDisplayName", false)?;
    if name.is_empty() {
        name = field(info, "CFBundleName", false)?;
    }
    if name.is_empty() {
        name = field(meta, "itemName", false)?;
    }
    let (year, month, day) = date;
    let built = if year > 1980 {
        format!("{year:04}-{month:02}-{day:02}")
    } else {
        String::new()
    };
    (
        id,
        bundle,
        version,
        field(info, "CFBundleVersion", true)?,
        name,
        field(info, "MinimumOSVersion", true)?,
        families,
        external,
        built,
    )
        .into_pyobject(py)
}

#[pyfunction]
fn pkg_ipa_icons<'py>(entries: &Bound<'py, PyList>, limit: u64) -> PyResult<Bound<'py, PyList>> {
    static ICON: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^Payload/[^/]+\.app/AppIcon[^/]*\.png$").unwrap());
    let mut artwork = None;
    let mut icons = Vec::new();
    for entry in entries {
        let name = entry.getattr("filename")?;
        let name = name.cast::<PyString>()?.to_str()?;
        if name == "iTunesArtwork" {
            artwork = Some(entry);
        } else if ICON.is_match(name) {
            let size: u64 = entry.getattr("file_size")?.extract()?;
            if size <= limit {
                icons.push((size, entry));
            }
        }
    }
    icons.sort_by_key(|(size, _)| std::cmp::Reverse(*size));
    let out = PyList::empty(entries.py());
    if let Some(entry) = artwork {
        out.append(entry)?;
    }
    for (_, entry) in icons.into_iter().take(6) {
        out.append(entry)?;
    }
    Ok(out)
}
