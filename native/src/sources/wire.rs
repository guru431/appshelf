//! Schema-less protobuf primitives shared by the Google Play and APKPure decoders.
//! All length-delimited fields borrow the response until a Python result is materialized.
use pyo3::exceptions::{PyIndexError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyInt, PyList, PyString};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

const DEPTH: usize = 100;
const SHORT: &str = "обрезано";
type Result<T> = std::result::Result<T, &'static str>;

fn put(mut n: u64, out: &mut Vec<u8>) {
    while n >= 128 {
        out.push(n as u8 | 128);
        n >>= 7;
    }
    out.push(n as u8);
}

fn scalar(out: &mut Vec<u8>, n: u64, v: u64) {
    put(n << 3, out);
    put(v, out);
}
fn payload(out: &mut Vec<u8>, n: u64, v: &[u8]) {
    put((n << 3) | 2, out);
    put(v.len() as u64, out);
    out.extend_from_slice(v);
}

#[pyfunction]
fn src_device_config(
    libraries: Vec<String>,
    features: Vec<String>,
    platforms: Vec<String>,
    locales: Vec<String>,
    extensions: Vec<String>,
) -> Vec<u8> {
    let mut profile = Vec::new();
    for (i, v) in [3, 1, 1, 2, 0, 0, 420, 196610].into_iter().enumerate() {
        scalar(&mut profile, i as u64 + 1, v);
    }
    for (n, items) in [(9, &libraries), (10, &features), (11, &platforms)] {
        for item in items {
            payload(&mut profile, n, item.as_bytes());
        }
    }
    scalar(&mut profile, 12, 1080);
    scalar(&mut profile, 13, 2424);
    for (n, items) in [(14, locales), (15, extensions)] {
        for item in items {
            payload(&mut profile, n, item.as_bytes());
        }
    }
    let mut feature = Vec::new();
    for name in features {
        feature.clear();
        payload(&mut feature, 1, name.as_bytes());
        scalar(&mut feature, 2, 0);
        payload(&mut profile, 26, &feature);
    }
    profile
}

#[pyfunction]
fn src_checkin(info: &Bound<'_, PyDict>, now: u64, gms: u64, device: &[u8]) -> PyResult<Vec<u8>> {
    let field = |key: &str| info.as_any().get_item(key)?.extract::<String>();
    let mut build = Vec::new();
    for (n, key) in [(1, "fingerprint"), (2, "hardware"), (3, "brand")] {
        payload(&mut build, n, field(key)?.as_bytes());
    }
    payload(&mut build, 6, b"android-google");
    scalar(&mut build, 7, now);
    scalar(&mut build, 8, gms);
    payload(&mut build, 9, field("device")?.as_bytes());
    scalar(&mut build, 10, info.as_any().get_item("sdk")?.extract()?);
    for (n, key) in [(11, "model"), (12, "manufacturer"), (13, "product")] {
        payload(&mut build, n, field(key)?.as_bytes());
    }
    scalar(&mut build, 14, 0);
    let mut checkin = Vec::new();
    payload(&mut checkin, 1, &build);
    scalar(&mut checkin, 2, 0);
    payload(&mut checkin, 8, b"mobile-notroaming");
    scalar(&mut checkin, 9, 0);
    let mut request = Vec::new();
    scalar(&mut request, 2, 0);
    payload(&mut request, 4, &checkin);
    payload(&mut request, 6, b"en_US");
    payload(&mut request, 12, b"UTC");
    scalar(&mut request, 14, 3);
    payload(&mut request, 18, device);
    scalar(&mut request, 20, 0);
    Ok(request)
}

#[pyfunction]
fn src_auth_reply<'py>(py: Python<'py>, body: &[u8]) -> PyResult<Bound<'py, PyDict>> {
    let reply = PyDict::new(py);
    for line in String::from_utf8_lossy(body).split([
        '\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}', '\u{2029}',
    ]) {
        if let Some((name, value)) = line.split_once('=') {
            reply.set_item(name, value)?;
        }
    }
    Ok(reply)
}

#[pyfunction]
fn src_device_valid(dev: &Bound<'_, PyDict>) -> PyResult<bool> {
    for key in ["gsf", "consistency", "email", "config_token"] {
        let Some(v) = dev.get_item(key)? else {
            return Ok(false);
        };
        let Ok(value) = v.cast::<PyString>() else {
            return Ok(false);
        };
        if !value.call_method0("isprintable")?.is_truthy()? {
            return Ok(false);
        }
        let text: String = value.extract()?;
        if key != "email" && !text.is_ascii()
            || matches!(key, "gsf" | "email") && text.trim().is_empty()
        {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
fn src_generation(master: &str, device_json: &str) -> String {
    let mut digest = Sha256::new();
    digest.update(master.as_bytes());
    digest.update(device_json.as_bytes());
    format!("{:x}", digest.finalize())
}

#[pyfunction]
fn src_varint(n: u64) -> Vec<u8> {
    let mut out = Vec::with_capacity(10);
    put(n, &mut out);
    out
}

fn write_fields(fields: &Bound<'_, PyAny>, out: &mut Vec<u8>, depth: usize) -> PyResult<()> {
    if depth > DEPTH {
        return Err(PyValueError::new_err(
            "слишком глубокая вложенность сообщений",
        ));
    }
    for field in fields.try_iter()? {
        let (num, val): (u64, Bound<'_, PyAny>) = field?.extract()?;
        if val.is_none() {
            continue;
        }
        if num > u64::MAX >> 3 {
            return Err(PyValueError::new_err("номер поля вне 0…2**61"));
        }
        if val.is_instance_of::<PyInt>() {
            scalar(out, num, val.extract()?);
            continue;
        }
        let nested;
        let text;
        let bytes = if let Ok(v) = val.cast::<PyBytes>() {
            v.as_bytes()
        } else if let Ok(v) = val.cast::<PyString>() {
            text = v.extract::<String>()?;
            text.as_bytes()
        } else {
            let mut msg = Vec::new();
            write_fields(&val, &mut msg, depth + 1)?;
            nested = msg;
            &nested
        };
        payload(out, num, bytes);
    }
    Ok(())
}

#[pyfunction]
fn src_encode(fields: &Bound<'_, PyAny>) -> PyResult<Vec<u8>> {
    let mut out = Vec::new();
    write_fields(fields, &mut out, 0)?;
    Ok(out)
}

// The original reader accepts ten bytes (including a non-canonical final byte).
// Accumulate in u128 so high bits cannot wrap and turn a bad length into a valid one.
fn read(data: &mut &[u8]) -> Result<u128> {
    let mut n = 0;
    for shift in (0..=63).step_by(7) {
        let (&byte, rest) = data.split_first().ok_or(SHORT)?;
        *data = rest;
        n |= ((byte & 127) as u128) << shift;
        if byte & 128 == 0 {
            return Ok(n);
        }
    }
    Err(SHORT)
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Field<'a> {
    Int(u128),
    Bytes(&'a [u8]),
}

impl<'a> Field<'a> {
    fn bytes(self) -> Result<&'a [u8]> {
        match self {
            Self::Bytes(b) => Ok(b),
            _ => Err("не строка"),
        }
    }
    fn text(self) -> Result<&'a str> {
        std::str::from_utf8(self.bytes()?).map_err(|_| "не строка")
    }
    fn number(self) -> Result<u128> {
        match self {
            Self::Int(n) => Ok(n),
            _ => Err("не число"),
        }
    }
    fn append(self, list: &Bound<'_, PyList>) -> PyResult<()> {
        match self {
            Self::Int(n) => list.append(n),
            Self::Bytes(b) => list.append(PyBytes::new(list.py(), b)),
        }
    }
}

fn next_key(data: &mut &[u8]) -> Result<(u128, u8)> {
    let key = read(data)?;
    if key >> 3 == 0 {
        return Err("поле 0");
    }
    Ok((key >> 3, (key & 7) as u8))
}

fn read_field<'a>(
    data: &mut &'a [u8],
    num: u128,
    wire: u8,
    depth: usize,
) -> Result<Option<Field<'a>>> {
    if depth > DEPTH {
        return Err("слишком глубокая вложенность групп");
    }
    match wire {
        0 => Ok(Some(Field::Int(read(data)?))),
        1 | 2 | 5 => {
            let len = match wire {
                1 => 8,
                5 => 4,
                _ => usize::try_from(read(data)?).map_err(|_| SHORT)?,
            };
            let (bytes, rest) = data.split_at_checked(len).ok_or(SHORT)?;
            *data = rest;
            if wire == 2 {
                return Ok(Some(Field::Bytes(bytes)));
            }
            let mut padded = [0; 8];
            padded[..len].copy_from_slice(bytes);
            Ok(Some(Field::Int(u64::from_le_bytes(padded) as u128)))
        }
        3 => loop {
            let (child, kind) = next_key(data)?;
            if kind == 4 {
                return if child == num {
                    Ok(None)
                } else {
                    Err("чужой конец группы")
                };
            }
            read_field(data, child, kind, depth + 1)?;
        },
        4 => Err("конец группы без начала"),
        6 => Err("неизвестный тип поля 6"),
        _ => Err("неизвестный тип поля 7"),
    }
}

// Always consume the entire message so a damaged trailing field is not silently discarded.
fn scan<'a, E: From<&'static str>>(
    mut data: &'a [u8],
    mut visit: impl FnMut(u128, Field<'a>) -> std::result::Result<(), E>,
) -> std::result::Result<(), E> {
    while !data.is_empty() {
        let (n, w) = next_key(&mut data)?;
        if let Some(value) = read_field(&mut data, n, w, 0)? {
            visit(n, value)?;
        }
    }
    Ok(())
}

#[pyfunction]
fn src_decode<'py>(py: Python<'py>, data: &[u8]) -> PyResult<Bound<'py, PyDict>> {
    let dict = PyDict::new(py);
    let mut fields = BTreeMap::new();
    scan::<Error>(data, |num, val| {
        let list = fields.entry(num).or_insert_with(|| PyList::empty(py));
        if list.is_empty() {
            dict.set_item(num, &*list)?;
        }
        val.append(list)?;
        Ok(())
    })
    .map_err(|err| err.0)?;
    Ok(dict)
}

struct Error(PyErr);
impl From<PyErr> for Error {
    fn from(err: PyErr) -> Self {
        Self(err)
    }
}
impl From<&'static str> for Error {
    fn from(msg: &'static str) -> Self {
        Self(PyValueError::new_err(msg))
    }
}

fn first<'a>(data: &'a [u8], num: u128) -> Result<Option<Field<'a>>> {
    let mut result = None;
    scan::<&'static str>(data, |n, v| {
        if result.is_none() && n == num {
            result = Some(v);
        }
        Ok(())
    })?;
    Ok(result)
}

#[pyfunction]
fn src_path<'py>(
    py: Python<'py>,
    mut data: &[u8],
    nums: Vec<u128>,
) -> PyResult<Bound<'py, PyList>> {
    let (&last, path) = nums
        .split_last()
        .ok_or_else(|| PyIndexError::new_err("tuple index out of range"))?;
    let list = PyList::empty(py);
    for &num in path {
        let Some(v) = first(data, num).map_err(PyValueError::new_err)? else {
            return Ok(list);
        };
        data = v
            .bytes()
            .map_err(|_| PyValueError::new_err(format!("поле {num} — не сообщение")))?;
    }
    scan::<Error>(data, |n, v| {
        if n == last {
            v.append(&list)?;
        }
        Ok(())
    })
    .map_err(|err| err.0)?;
    Ok(list)
}

fn required<'a>(data: &'a [u8], n: u128) -> Result<Field<'a>> {
    first(data, n)?.ok_or("нет поля")
}
fn sub(data: &[u8], n: u128) -> Result<&[u8]> {
    required(data, n)?.bytes()
}
fn optional(data: &[u8], n: u128) -> Result<&[u8]> {
    first(data, n)?.unwrap_or(Field::Bytes(b"")).bytes()
}
fn text(data: &[u8], n: u128) -> Result<&str> {
    first(data, n)?.unwrap_or(Field::Bytes(b"")).text()
}
fn number(data: &[u8], n: u128) -> Result<u128> {
    first(data, n)?.unwrap_or(Field::Int(0)).number()
}
fn each<'a>(
    data: &'a [u8],
    n: u128,
    mut visitor: impl FnMut(&'a [u8]) -> Result<()>,
) -> Result<()> {
    scan(data, |key, value| {
        if key == n {
            visitor(value.bytes()?)?;
        }
        Ok(())
    })
}
fn count(data: &[u8], n: u128) -> Result<usize> {
    let mut count = 0;
    scan::<&'static str>(data, |key, _| {
        if key == n {
            count += 1;
        }
        Ok(())
    })?;
    Ok(count)
}

type PlayApp<'a> = (&'a str, &'a str, u128, &'a str, bool, bool, &'a str);

fn play_app(item: &[u8], listed: bool) -> Result<PlayApp<'_>> {
    let info = optional(item, 13)?;
    let info = if listed {
        optional(info, 1)?
    } else {
        sub(info, 1)?
    };
    let price = number(optional(item, 8)?, 1)?;
    let mut icon = None;
    scan::<&'static str>(item, |key, v| {
        if key == 10 && icon.is_none() && number(v.bytes()?, 1)? == 4 {
            icon = Some(text(v.bytes()?, 5)?);
        }
        Ok(())
    })?;
    let version = if listed {
        number(info, 3)?
    } else {
        required(info, 3)?.number()?
    };
    Ok((
        required(item, 1)?.text()?,
        text(item, 5)?,
        version,
        text(info, 4)?,
        price > 0,
        true,
        icon.unwrap_or(""),
    ))
}

#[pyfunction]
fn src_play_app(item: &[u8], listed: bool) -> PyResult<PlayApp<'_>> {
    play_app(item, listed).map_err(PyValueError::new_err)
}

fn purchases(data: &[u8]) -> Result<Vec<PlayApp<'_>>> {
    let mut page = Vec::new();
    let item = optional(optional(optional(data, 1)?, 1)?, 2)?;
    each(item, 11, |group| {
        let before = page.len();
        each(group, 11, |item| {
            page.push(play_app(item, true)?);
            Ok(())
        })?;
        if page.len() == before {
            page.push(play_app(group, true)?);
        }
        Ok(())
    })?;
    Ok(page)
}
#[pyfunction]
fn src_purchases(data: &[u8]) -> PyResult<Vec<PlayApp<'_>>> {
    purchases(data).map_err(PyValueError::new_err)
}

type Delivery<'a> = (&'a str, String, usize, usize, &'a str);
fn delivery(data: &[u8]) -> Result<(u128, Option<Delivery<'_>>)> {
    let resp = sub(sub(data, 1)?, 21)?;
    let code = number(resp, 1)?;
    if code != 1 {
        return Ok((code, None));
    }
    let add = sub(resp, 2)?;
    let mut cookies = Vec::new();
    each(add, 5, |cookie| {
        cookies.push(format!("{}={}", text(cookie, 1)?, text(cookie, 2)?));
        Ok(())
    })?;
    Ok((
        code,
        Some((
            required(add, 3)?.text()?,
            cookies.join("; "),
            count(add, 15)?,
            count(add, 4)?,
            text(add, 19)?,
        )),
    ))
}

#[pyfunction]
fn src_delivery(data: &[u8]) -> PyResult<(u128, Option<Delivery<'_>>)> {
    delivery(data).map_err(PyValueError::new_err)
}

fn pure_text(data: &[u8], num: u128) -> Result<String> {
    match first(data, num)? {
        None => Ok(String::new()),
        Some(Field::Int(n)) => Ok(n.to_string()),
        Some(v) => Ok(v.text()?.to_owned()),
    }
}

type PureApp = (
    String,
    String,
    i128,
    &'static str,
    String,
    String,
    i128,
    String,
    String,
);
fn pure(body: &[u8], package: &str) -> Result<Option<PureApp>> {
    let mut result = None;
    let entries = optional(optional(body, 1)?, 7)?;
    scan::<&'static str>(entries, |key, val| {
        if key != 2 || result.is_some() {
            return Ok(());
        }
        let app = sub(sub(val.bytes()?, 3)?, 2)?;
        if pure_text(app, 4)? != package {
            return Ok(());
        }
        let asset = sub(app, 24)?;
        let kind = match sub(asset, 8)? {
            b"APK" => "apk",
            b"XAPK" => "xapk",
            _ => return Err("формат файла"),
        };
        let icon = match first(optional(optional(app, 27)?, 1)?, 1)? {
            Some(v @ Field::Bytes(_)) => v.text()?.to_owned(),
            _ => String::new(),
        };
        let code = pure_text(app, 5)?.trim().parse().map_err(|_| "не число")?;
        let size = match first(asset, 4)? {
            None => 0,
            Some(v) => match v {
                Field::Int(n) => n as i128,
                _ => v.text()?.trim().parse().map_err(|_| "не число")?,
            },
        };
        result = Some((
            pure_text(app, 1)?,
            pure_text(app, 6)?,
            code,
            kind,
            pure_text(asset, 9)?,
            pure_text(asset, 3)?.to_lowercase(),
            size,
            icon,
            pure_text(app, 10)?,
        ));
        Ok(())
    })?;
    Ok(result)
}

#[pyfunction]
fn src_pure(body: &[u8], package: &str) -> PyResult<Option<PureApp>> {
    pure(body, package).map_err(PyValueError::new_err)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(src_device_config, m)?)?;
    m.add_function(wrap_pyfunction!(src_checkin, m)?)?;
    m.add_function(wrap_pyfunction!(src_auth_reply, m)?)?;
    m.add_function(wrap_pyfunction!(src_device_valid, m)?)?;
    m.add_function(wrap_pyfunction!(src_generation, m)?)?;
    m.add_function(wrap_pyfunction!(src_varint, m)?)?;
    m.add_function(wrap_pyfunction!(src_encode, m)?)?;
    m.add_function(wrap_pyfunction!(src_decode, m)?)?;
    m.add_function(wrap_pyfunction!(src_path, m)?)?;
    m.add_function(wrap_pyfunction!(src_play_app, m)?)?;
    m.add_function(wrap_pyfunction!(src_purchases, m)?)?;
    m.add_function(wrap_pyfunction!(src_delivery, m)?)?;
    m.add_function(wrap_pyfunction!(src_pure, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn wire_boundaries() {
        for n in [0, 127, 128, u64::MAX] {
            let bytes = src_varint(n);
            assert_eq!(read(&mut bytes.as_slice()), Ok(n as u128));
        }
        assert_eq!(
            first(&[11; 10000], 1),
            Err("слишком глубокая вложенность групп")
        );
        assert_eq!(
            first(
                &[
                    8, 1, 18, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0x02
                ],
                1
            ),
            Err(SHORT)
        );
        assert_eq!(first(&[11, 20], 1), Err("чужой конец группы"));
    }
}
