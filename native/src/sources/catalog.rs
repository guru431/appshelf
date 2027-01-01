//! Signed F-Droid catalog normalization. Jar verification and atomic cache replacement
//! are deliberately outside the parser. v2 is consumed one package at a time.
use super::{PACKAGE, integer, py_integer, string};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};
use serde::de::{MapAccess, Visitor};
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::cmp::Reverse;
use std::collections::HashMap;
use std::fmt;
use std::io::Read;

const LANGS: [&str; 4] = ["ru", "ru-RU", "en-US", "en"];
const INVALID: &str = "каталог F-Droid ответил в неизвестном формате";

#[derive(FromPyObject, Serialize, Deserialize, Default)]
struct Build {
    name: String,
    code: i128,
    filename: String,
    sha256: String,
    signer: String,
    abis: Vec<String>,
    #[serde(default)]
    min_sdk: i128,
    #[serde(default)]
    target_sdk: i128,
}

#[derive(FromPyObject, Serialize, Deserialize, Default)]
struct App {
    package: String,
    name: String,
    upstream: String,
    suggested: i128,
    builds: Vec<Build>,
    #[serde(default)]
    whats_new: String,
    #[serde(default)]
    whats_new_version: String,
}

fn emit<'py>(
    apps: Vec<App>,
    app_type: &Bound<'py, PyAny>,
    build_type: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyDict>> {
    let py = app_type.py();
    let result = PyDict::new(py);
    for a in apps {
        let mut builds = Vec::with_capacity(a.builds.len());
        for b in a.builds {
            builds.push(build_type.call1((
                b.name,
                b.code,
                b.filename,
                b.sha256,
                b.signer,
                PyTuple::new(py, b.abis)?,
                b.min_sdk,
                b.target_sdk,
            ))?);
        }
        let app = app_type.call1((
            &a.package,
            a.name,
            a.upstream,
            a.suggested,
            PyTuple::new(py, builds)?,
            a.whats_new,
            a.whats_new_version,
        ))?;
        result.set_item(a.package, app)?;
    }
    Ok(result)
}

fn digest_ok(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
}
fn apk_ok(name: &str, hash: &str) -> bool {
    name.ends_with(".apk") && !name.contains(['/', '\\']) && digest_ok(hash)
}

#[pyfunction]
pub(super) fn src_build_ref(value: &str) -> PyResult<(&str, Option<u128>, &str)> {
    let mut parts = value.splitn(3, '@');
    let pkg = parts.next().unwrap_or_default();
    let version = parts.next();
    if !PACKAGE.is_match(pkg)
        || version
            .is_some_and(|s| s.is_empty() || s.len() > 20 || !s.bytes().all(|v| v.is_ascii_digit()))
    {
        return Err(PyValueError::new_err("не похоже на пакет и версию F-Droid"));
    }
    let digest = parts.next();
    if digest.is_some_and(|s| !digest_ok(s)) {
        return Err(PyValueError::new_err("неверный SHA-256 сборки F-Droid"));
    }
    Ok((
        pkg,
        version.and_then(|s| s.parse().ok()),
        digest.unwrap_or(""),
    ))
}

#[pyfunction]
fn src_arm_rank(abis: Vec<String>) -> u8 {
    arm_rank(&abis)
}
fn arm_rank(abis: &[String]) -> u8 {
    if abis.is_empty() {
        return 0;
    }
    if abis.iter().any(|a| a == "arm64-v8a") {
        1
    } else if abis.iter().any(|a| a == "armeabi-v7a" || a == "armeabi") {
        2
    } else {
        3
    }
}

#[derive(FromPyObject)]
struct Candidate {
    name: String,
    code: i128,
    sha256: String,
    abis: Vec<String>,
}

fn choose(builds: &[Candidate]) -> Vec<usize> {
    let mut ordered: Vec<_> = builds
        .iter()
        .enumerate()
        .map(|(i, b)| (i, b, b.rank()))
        .collect();
    ordered.sort_by_key(|(_, b, rank)| (Reverse(b.code), *rank));
    // Keep insertion order of version names, even if a later build has a better ABI.
    let mut seen = HashMap::new();
    let mut out: Vec<(usize, u8)> = Vec::new();
    for (i, b, rank) in ordered {
        if rank >= 3 {
            continue;
        }
        let idx = *seen.entry(&b.name).or_insert_with(|| {
            out.push((i, rank));
            out.len() - 1
        });
        if rank < out[idx].1 {
            out[idx] = (i, rank);
        }
    }
    out.sort_by_key(|&(i, _)| Reverse(builds[i].code));
    out.into_iter().map(|(i, _)| i).collect()
}
impl Candidate {
    fn rank(&self) -> u8 {
        arm_rank(&self.abis)
    }
}

#[pyfunction]
fn src_choices(builds: Vec<Candidate>) -> Vec<usize> {
    choose(&builds)
}

#[pyfunction(signature=(builds,suggested,code,digest))]
fn src_select(
    builds: Vec<Candidate>,
    suggested: i128,
    code: Option<i128>,
    digest: &str,
) -> Option<usize> {
    if let Some(code) = code {
        return builds
            .iter()
            .enumerate()
            .filter(|(_, b)| b.code == code && (digest.is_empty() || digest == b.sha256))
            .min_by_key(|(_, b)| b.rank())
            .map(|(i, _)| i);
    }
    let wanted = builds
        .iter()
        .find(|b| b.code == suggested)
        .map(|b| b.name.as_str())
        .unwrap_or("");
    let choices = choose(&builds);
    choices
        .iter()
        .copied()
        .find(|&i| builds[i].name == wanted)
        .or_else(|| choices.first().copied())
}

#[pyfunction]
fn src_fd_candidates(suggested: i128, versions: Vec<(String, i128)>) -> Vec<i128> {
    let mut codes = vec![suggested];
    if let Some((wanted, _)) = versions.iter().find(|v| v.1 == suggested) {
        codes.extend(
            versions
                .iter()
                .filter(|(name, code)| name == wanted && *code != suggested)
                .map(|v| v.1),
        );
    }
    codes
}

#[pyfunction]
fn src_fd_recommended(codes: Vec<i128>, builds: Vec<Candidate>) -> Option<usize> {
    let order: HashMap<_, _> = codes
        .into_iter()
        .enumerate()
        .rev()
        .map(|(i, c)| (c, i))
        .collect();
    builds
        .iter()
        .enumerate()
        .filter_map(|(i, b)| Some((b.rank(), *order.get(&b.code)?, i)))
        .min()
        .map(|(_, _, i)| i)
}

#[pyfunction]
fn src_fd_search(
    apps: &Bound<'_, PyDict>,
    query: &str,
    all_architectures: bool,
) -> PyResult<Vec<String>> {
    let words: Vec<_> = query.split_whitespace().collect();
    let mut matches = Vec::new();
    for (pkg, app) in apps {
        let package: String = pkg.extract()?;
        let name: String = app.getattr("name")?.call_method0("casefold")?.extract()?;
        let lower = package.to_ascii_lowercase();
        if words
            .iter()
            .any(|word| !name.contains(word) && !lower.contains(word))
        {
            continue;
        }
        for b in app.getattr("builds")?.try_iter()? {
            if all_architectures || src_arm_rank(b?.getattr("abis")?.extract()?) < 3 {
                matches.push(((lower != query, name != query, name), package));
                break;
            }
        }
    }
    matches.sort_by(|a, b| a.0.cmp(&b.0));
    Ok(matches.into_iter().map(|(_, pkg)| pkg).collect())
}

fn v1_name(meta: &Bound<'_, PyDict>, pkg: &str) -> PyResult<String> {
    let fallback = string(meta, "name")?;
    let Some(localized) = meta.get_item("localized")?.filter(|v| !v.is_none()) else {
        return Ok(if fallback.is_empty() {
            pkg.to_owned()
        } else {
            fallback
        });
    };
    let names = localized.cast::<PyDict>()?;
    for lang in LANGS {
        if let Some(v) = names.get_item(lang)? {
            let name = string(v.cast::<PyDict>()?, "name")?;
            if !name.is_empty() {
                return Ok(name);
            }
        }
    }
    if !fallback.is_empty() {
        return Ok(fallback);
    }
    for (_, v) in names {
        let name = string(v.cast::<PyDict>()?, "name")?;
        if !name.is_empty() {
            return Ok(name);
        }
    }
    Ok(pkg.to_owned())
}

#[pyfunction]
fn src_fd_v1<'py>(
    data: &Bound<'py, PyDict>,
    app_type: &Bound<'py, PyAny>,
    build_type: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyDict>> {
    let mut apps = Vec::new();
    for meta in data
        .get_item("apps")?
        .ok_or_else(|| PyValueError::new_err(INVALID))?
        .try_iter()?
    {
        let meta = meta?.cast_into::<PyDict>()?;
        let package: String = meta
            .get_item("packageName")?
            .ok_or_else(|| PyValueError::new_err(INVALID))?
            .extract()?;
        if !PACKAGE.is_match(&package) {
            continue;
        }
        let mut builds = Vec::new();
        if let Some(versions) = data
            .get_item("packages")?
            .ok_or_else(|| PyValueError::new_err(INVALID))?
            .cast::<PyDict>()?
            .get_item(&package)?
        {
            for b in versions.try_iter()? {
                let b = b?.cast_into::<PyDict>()?;
                let filename: String = b.as_any().get_item("apkName")?.extract()?;
                let sha256: String = b.as_any().get_item("hash")?.extract()?;
                let signer = string(&b, "signer")?;
                if !apk_ok(&filename, &sha256)
                    || string(&b, "hashType")? != "sha256"
                    || !signer.is_empty() && !digest_ok(&signer)
                {
                    continue;
                }
                let abis = b
                    .get_item("nativecode")?
                    .filter(|v| !v.is_none())
                    .map(|v| v.extract())
                    .transpose()?
                    .unwrap_or_default();
                builds.push(Build {
                    name: b.as_any().get_item("versionName")?.str()?.extract()?,
                    code: py_integer(&b.as_any().get_item("versionCode")?)?,
                    filename,
                    sha256,
                    signer,
                    abis,
                    min_sdk: integer(&b, "minSdkVersion")?,
                    target_sdk: integer(&b, "targetSdkVersion")?,
                });
            }
        }
        apps.push(App {
            name: v1_name(&meta, &package)?,
            upstream: string(&meta, "sourceCode")?,
            suggested: integer(&meta, "suggestedVersionCode")?,
            package,
            builds,
            ..App::default()
        });
    }
    emit(apps, app_type, build_type)
}

pub(super) fn int(v: &Value) -> Option<i128> {
    v.as_i64()
        .map(Into::into)
        .or_else(|| v.as_u64().map(Into::into))
        .or_else(|| v.as_str()?.trim().parse().ok())
}
fn optional_int(v: &Value) -> Option<i128> {
    if v.is_null() || v.as_str() == Some("") {
        Some(0)
    } else {
        int(v)
    }
}
fn truthy(value: &Value) -> bool {
    match value {
        Value::Bool(v) => *v,
        Value::Null => false,
        Value::Number(v) => v.as_f64() != Some(0.0),
        Value::Array(v) => !v.is_empty(),
        Value::Object(v) => !v.is_empty(),
        Value::String(v) => !v.is_empty(),
    }
}
fn normalize(package: String, app: &Value) -> Option<App> {
    let meta = app.get("metadata")?.as_object()?;
    let preferred = meta.get("preferredSigner").filter(|v| truthy(v));
    let mut notes = HashMap::new();
    let mut builds = Vec::new();
    let mut suggested = None;
    if let Some(versions) = app.get("versions") {
        for version in versions.as_object()?.values() {
            if version.get("releaseChannels").is_some_and(truthy) {
                continue;
            }
            let file = &version["file"];
            let name = file["name"].as_str()?;
            let filename = name.strip_prefix('/').unwrap_or(name);
            let digest = file["sha256"].as_str()?;
            let m = &version["manifest"];
            m.as_object()?;
            let Some(signers) = m.get("signer") else {
                continue;
            };
            let Some(values) = signers.as_object()?.get("sha256") else {
                continue;
            };
            let [one] = values.as_array()?.as_slice() else {
                continue;
            };
            let signer = one.as_str()?;
            if !apk_ok(filename, digest) || !digest_ok(signer) {
                continue;
            }
            let code = int(&m["versionCode"])?;
            if truthy(&m["usesSdk"]) && !m["usesSdk"].is_object() {
                return None;
            }
            let name = m.get("versionName")?;
            let name = name
                .as_str()
                .map(str::to_owned)
                .unwrap_or_else(|| name.to_string());
            let abis = match m.get("nativecode") {
                None => Vec::new(),
                Some(abis) => abis
                    .as_array()?
                    .iter()
                    .map(|v| v.as_str().map(str::to_owned))
                    .collect::<Option<Vec<_>>>()?,
            };
            builds.push(Build {
                name,
                code,
                filename: filename.into(),
                sha256: digest.into(),
                signer: signer.into(),
                abis,
                min_sdk: optional_int(&m["usesSdk"]["minSdkVersion"])?,
                target_sdk: optional_int(&m["usesSdk"]["targetSdkVersion"])?,
            });
            if preferred.is_none_or(|v| v == signer) {
                suggested = Some(suggested.map_or(code, |s: i128| s.max(code)));
            }
            let text = LANGS.iter().find_map(|lang| {
                version["whatsNew"][*lang]
                    .as_str()
                    .filter(|s| !s.trim().is_empty())
            });
            notes.insert(code, text.unwrap_or_default());
        }
    }
    let suggested = suggested.unwrap_or(0);
    let whats_new = notes
        .get(&suggested)
        .copied()
        .unwrap_or_default()
        .to_owned();
    let whats_new_version = builds
        .iter()
        .find(|b| b.code == suggested && !whats_new.is_empty())
        .map(|b| b.name.clone())
        .unwrap_or_default();
    let names = match meta.get("name") {
        Some(v) => Some(v.as_object()?),
        None => None,
    };
    let name = LANGS
        .iter()
        .find_map(|lang| names?.get(*lang)?.as_str().filter(|s| !s.is_empty()))
        .or_else(|| names?.values().next()?.as_str())
        .unwrap_or(&package)
        .to_owned();
    Some(App {
        package,
        name,
        upstream: meta
            .get("sourceCode")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .into(),
        suggested,
        builds,
        whats_new,
        whats_new_version,
    })
}

#[derive(Deserialize)]
struct Catalog {
    #[serde(deserialize_with = "read_packages")]
    packages: Vec<App>,
}

fn read_packages<'de, D: Deserializer<'de>>(d: D) -> Result<Vec<App>, D::Error> {
    struct Packages;
    impl<'de> Visitor<'de> for Packages {
        type Value = Vec<App>;
        fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
            f.write_str("package map")
        }
        fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
            let mut apps = Vec::new();
            while let Some((key, value)) = map.next_entry::<String, Value>()? {
                if PACKAGE.is_match(&key) {
                    apps.push(
                        normalize(key, &value).ok_or_else(|| serde::de::Error::custom(INVALID))?,
                    );
                }
            }
            Ok(apps)
        }
    }
    d.deserialize_map(Packages)
}

#[pyfunction]
fn src_fd_v2<'py>(
    raw: &[u8],
    app_type: &Bound<'py, PyAny>,
    build_type: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyDict>> {
    let catalog = app_type
        .py()
        .detach(|| serde_json::from_slice::<Catalog>(raw))
        .map_err(|_| PyValueError::new_err(INVALID))?;
    emit(catalog.packages, app_type, build_type)
}

// Local cache JSON is shared with older Python-only installations. Preserve its schema and order.
struct Apps(Vec<App>);
impl Serialize for Apps {
    fn serialize<S: serde::Serializer>(&self, s: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeMap;
        let mut map = s.serialize_map(Some(self.0.len()))?;
        for app in &self.0 {
            map.serialize_entry(&app.package, app)?;
        }
        map.end()
    }
}
impl<'de> Deserialize<'de> for Apps {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct Records;
        impl<'de> Visitor<'de> for Records {
            type Value = Apps;
            fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
                f.write_str("cache map")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Apps, A::Error> {
                let mut apps = Vec::new();
                while let Some((key, value)) = map.next_entry::<String, App>()? {
                    if key != value.package {
                        return Err(serde::de::Error::custom(INVALID));
                    }
                    apps.push(value);
                }
                Ok(Apps(apps))
            }
        }
        d.deserialize_map(Records)
    }
}

#[derive(Deserialize)]
struct Saved {
    schema: u8,
    #[serde(default)]
    verified_entry: bool,
    repo: String,
    signer: String,
    timestamp: i128,
    checked_at: Option<f64>,
    apps: Option<Apps>,
}

type Loaded<'py> = (i128, Option<f64>, Option<Bound<'py, PyDict>>);
#[pyfunction]
fn src_fd_load<'py>(
    raw: &[u8],
    repo: &str,
    signer: &str,
    app_type: &Bound<'py, PyAny>,
    build_type: &Bound<'py, PyAny>,
) -> PyResult<Loaded<'py>> {
    let saved = app_type
        .py()
        .detach(|| serde_json::from_slice::<Saved>(raw))
        .map_err(|_| PyValueError::new_err(INVALID))?;
    if saved.schema != 1 || saved.repo != repo || saved.signer != signer {
        return Err(PyValueError::new_err(INVALID));
    }
    if !saved.verified_entry {
        return Ok((saved.timestamp, None, None));
    }
    let apps = saved.apps.ok_or_else(|| PyValueError::new_err(INVALID))?;
    let checked = saved
        .checked_at
        .ok_or_else(|| PyValueError::new_err(INVALID))?;
    Ok((
        saved.timestamp,
        Some(checked),
        Some(emit(apps.0, app_type, build_type)?),
    ))
}

#[derive(Serialize)]
struct Cache<'a> {
    schema: u8,
    verified_entry: bool,
    repo: &'a str,
    signer: &'a str,
    timestamp: i128,
    checked_at: f64,
    apps: Apps,
}
#[pyfunction]
fn src_fd_cache(
    apps: &Bound<'_, PyDict>,
    repo: &str,
    signer: &str,
    timestamp: i128,
    checked_at: f64,
) -> PyResult<Vec<u8>> {
    let mut records = Vec::with_capacity(apps.len());
    for (key, value) in apps {
        let app: App = value.extract()?;
        if key.extract::<String>()? != app.package {
            return Err(PyValueError::new_err(INVALID));
        }
        records.push(app);
    }
    let cache = Cache {
        schema: 1,
        verified_entry: true,
        repo,
        signer,
        timestamp,
        checked_at,
        apps: Apps(records),
    };
    apps.py()
        .detach(move || serde_json::to_vec(&cache))
        .map_err(|_| PyValueError::new_err(INVALID))
}

#[pyfunction]
fn src_fd_verified<'py>(
    data: &[u8],
    gzip: bool,
    limit: u64,
    size: usize,
    digest: &str,
    app_type: &Bound<'py, PyAny>,
    build_type: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyDict>> {
    let catalog = app_type.py().detach(|| {
        let mut buffer = Vec::new();
        let body = if gzip {
            flate2::read::MultiGzDecoder::new(data)
                .take(limit.saturating_add(1))
                .read_to_end(&mut buffer)
                .map_err(|_| PyValueError::new_err("сжатый каталог F-Droid повреждён"))?;
            buffer.as_slice()
        } else {
            data
        };
        if body.len() != size || format!("{:x}", Sha256::digest(body)) != digest {
            return Err(PyValueError::new_err(
                "каталог F-Droid не совпал с SHA-256 подписанного entry",
            ));
        }
        serde_json::from_slice::<Catalog>(body)
            .map_err(|_| PyValueError::new_err("каталог F-Droid v2 ответил в неизвестном формате"))
    })?;
    emit(catalog.packages, app_type, build_type)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(src_build_ref, m)?)?;
    m.add_function(wrap_pyfunction!(src_arm_rank, m)?)?;
    m.add_function(wrap_pyfunction!(src_choices, m)?)?;
    m.add_function(wrap_pyfunction!(src_select, m)?)?;
    m.add_function(wrap_pyfunction!(src_fd_candidates, m)?)?;
    m.add_function(wrap_pyfunction!(src_fd_search, m)?)?;
    m.add_function(wrap_pyfunction!(src_fd_v1, m)?)?;
    m.add_function(wrap_pyfunction!(src_fd_v2, m)?)?;
    m.add_function(wrap_pyfunction!(src_fd_cache, m)?)?;
    m.add_function(wrap_pyfunction!(src_fd_verified, m)?)?;
    m.add_function(wrap_pyfunction!(src_fd_load, m)?)?;
    m.add_function(wrap_pyfunction!(src_fd_recommended, m)?)?;
    Ok(())
}
