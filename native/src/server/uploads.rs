use pyo3::{
    prelude::*,
    types::{PyDict, PyInt},
};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::fs::File;
use std::io::{self, Read, Write};
use std::path::PathBuf;

fn hex(s: &str, n: usize) -> bool {
    s.len() == n
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

#[pyfunction]
fn upload_metadata(payload: &Bound<'_, PyAny>, max: u64) -> PyResult<Option<(u16, &'static str)>> {
    let bad = Some((400, "Неверные сведения о файле"));
    let Ok(data) = payload.cast::<PyDict>() else {
        return Ok(bad);
    };
    let size = data
        .get_item("size")?
        .filter(|s| s.is_exact_instance_of::<PyInt>())
        .and_then(|s| s.extract::<u64>().ok());
    if !size.is_some_and(|s| (1..=max).contains(&s)) {
        return Ok(Some((413, "Выберите непустой APK до 1 ГБ")));
    }
    let text = |key| -> PyResult<Option<String>> {
        Ok(match data.get_item(key)? {
            Some(field) => field.extract::<String>().ok(),
            None => Some(String::new()),
        })
    };
    if !text("client_id")?.is_some_and(|v| hex(&v, 32))
        || !text("fingerprint")?.is_some_and(|v| hex(&v, 64))
        || !text("package")?.is_some_and(|v| v.chars().count() <= 200)
    {
        return Ok(bad);
    }
    if text("name")?.is_none()
        || !text("filename")?.is_some_and(|v| (1..=255).contains(&v.chars().count()))
    {
        return Ok(Some((400, "Неверное имя файла")));
    }
    Ok(None)
}

fn part_size(size: u64, index: u64, chunk: u64) -> Option<u64> {
    let remaining = size.checked_sub(index.checked_mul(chunk)?)?;
    (remaining > 0 && chunk > 0).then_some(remaining.min(chunk))
}

#[pyfunction]
fn upload_received(size: u64, parts: &str, chunk: u64) -> PyResult<u64> {
    let map: HashMap<u64, String> = serde_json::from_str(parts)
        .map_err(|_| pyo3::exceptions::PyValueError::new_err("Invalid upload parts"))?;
    Ok(map
        .into_keys()
        .filter_map(|i| part_size(size, i, chunk))
        .sum())
}

#[pyfunction]
fn upload_quota(
    rows: Vec<(bool, u64)>,
    size: u64,
    user_max: u64,
    total_max: u64,
    resuming: bool,
) -> &'static str {
    let (mut count, mut mine, mut total) = (0, size, size);
    for (own, reserved) in rows {
        total = total.saturating_add(reserved);
        if own {
            count += 1;
            mine = mine.saturating_add(reserved);
        }
    }
    if (!resuming && count >= 2) || mine > user_max {
        "user"
    } else if total > total_max {
        "server"
    } else {
        ""
    }
}

#[pyfunction]
fn check_part(
    py: Python<'_>,
    size: u64,
    index: &Bound<'_, PyAny>,
    chunk: u64,
    raw: &[u8],
    digest: &str,
) -> u16 {
    if index
        .extract::<u64>()
        .ok()
        .and_then(|i| part_size(size, i, chunk))
        != Some(raw.len() as u64)
    {
        return 400;
    }
    if !hex(digest, 64) || py.detach(|| format!("{:x}", Sha256::digest(raw))) != digest {
        return 422;
    }
    200
}

// The caller holds the transfer reservation and publishes the file only after sync_all.
fn assemble(
    folder: PathBuf,
    size: u64,
    chunk: u64,
    mut parts: HashMap<String, String>,
) -> io::Result<Option<u64>> {
    if chunk == 0 || size == 0 || size.div_ceil(chunk) != parts.len() as u64 {
        return Err(io::Error::from(io::ErrorKind::InvalidInput));
    }
    let mut output = File::create_new(folder.join("assembled.tmp"))?;
    let mut data = Vec::new();
    for index in 0..size.div_ceil(chunk) {
        let path = folder.join(format!("{index}.part"));
        if !path.is_file() {
            return Ok(Some(index));
        }
        let len = part_size(size, index, chunk).unwrap();
        data.clear();
        File::open(path)?
            .take(len.saturating_add(1))
            .read_to_end(&mut data)?;
        if data.len() as u64 != len
            || parts.remove(&index.to_string()) != Some(format!("{:x}", Sha256::digest(&data)))
        {
            return Ok(Some(index));
        }
        output.write_all(&data)?;
    }
    output.sync_all()?;
    Ok(None)
}

#[pyfunction]
fn assemble_upload(
    py: Python<'_>,
    folder: PathBuf,
    size: u64,
    chunk: u64,
    parts: HashMap<String, String>,
) -> PyResult<Option<u64>> {
    Ok(py.detach(move || assemble(folder, size, chunk, parts))?)
}

#[pyfunction]
fn request_length(value: &str, limit: u64) -> (u16, u64) {
    if value.is_empty() || !value.bytes().all(|b| b.is_ascii_digit()) {
        return (400, 0);
    }
    match value.parse::<u64>() {
        Ok(n) if n <= limit && n < 10_000_000_000 => (200, n),
        _ => (413, 0),
    }
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(upload_metadata, m)?)?;
    m.add_function(wrap_pyfunction!(upload_received, m)?)?;
    m.add_function(wrap_pyfunction!(upload_quota, m)?)?;
    m.add_function(wrap_pyfunction!(check_part, m)?)?;
    m.add_function(wrap_pyfunction!(assemble_upload, m)?)?;
    m.add_function(wrap_pyfunction!(request_length, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn upload_boundaries() {
        assert_eq!(part_size(5, 1, 4), Some(1));
        assert_eq!(part_size(5, 2, 4), None);
        assert_eq!(part_size(5, u64::MAX, 4), None);
        assert_eq!(
            upload_quota(vec![(true, 1), (true, 2)], 1, 4, 4, false),
            "user"
        );
        assert_eq!(upload_quota(vec![(true, 1), (true, 2)], 1, 4, 4, true), "");
        assert_eq!(request_length("0004", 4), (200, 4));
        assert_eq!(request_length("+4", 4), (400, 0));
        assert_eq!(request_length("18446744073709551616", 4), (413, 0));
    }
}
