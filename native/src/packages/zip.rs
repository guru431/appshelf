use super::{dword, invalid, qword, read_at, word, zip_tail};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(pkg_zip_directory, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_zip_read, m)?)
}

/// Match zipfile's search for the end of central directory before allocating ZipInfo objects.
#[pyfunction]
fn pkg_zip_directory(file: &Bound<'_, PyAny>) -> PyResult<Option<(u64, u64)>> {
    let (size, bytes) = zip_tail(file)?;
    let tail = bytes.as_bytes();
    let Some(last) = tail.len().checked_sub(22) else {
        return Ok(None);
    };
    let end = if tail[last..].starts_with(b"PK\x05\x06") && tail.ends_with(&[0, 0]) {
        last
    } else {
        match tail.windows(4).rposition(|sig| sig == b"PK\x05\x06") {
            Some(end) if end <= last => end,
            _ => return Ok(None),
        }
    };
    if end + word(tail, end + 20)? as usize != last {
        return Err(invalid("invalid ZIP comment length"));
    }
    // zipfile versions differ in which ZIP64 record takes precedence. Bound
    // both the locator's offset and the fixed position before the locator.
    let offset = size - tail.len() as u64 + end as u64;
    if offset >= 76 {
        let locator = read_at(file, offset - 20, 20)?;
        if locator.as_bytes().starts_with(b"PK\x06\x07") {
            let record = offset - 76;
            let relative = qword(locator.as_bytes(), 8)?;
            let mut limits = None;
            for pos in [relative, record] {
                if pos <= record {
                    let bytes = read_at(file, pos, 56)?;
                    let data = bytes.as_bytes();
                    if data.starts_with(b"PK\x06\x06") {
                        let (entries, size) = limits.unwrap_or((0u64, 0u64));
                        limits = Some((entries.max(qword(data, 32)?), size.max(qword(data, 40)?)));
                    }
                }
                if relative == record {
                    break;
                }
            }
            if limits.is_some() {
                return Ok(limits);
            }
        }
    }
    Ok(Some((
        word(tail, end + 10)? as u64,
        dword(tail, end + 12)? as u64,
    )))
}

/// zipfile continues to enforce CRC, local header, overlap and compression checks.
/// Fill the bounded final object directly, checking the actual stream length too.
#[pyfunction]
fn pkg_zip_read<'py>(
    stream: &Bound<'py, PyAny>,
    expected: usize,
    limit: usize,
) -> PyResult<Bound<'py, PyBytes>> {
    if expected > limit {
        return Err(invalid("oversized ZIP member"));
    }
    PyBytes::new_with(stream.py(), expected, |out| {
        let mut used = 0;
        loop {
            let part =
                stream.call_method1("read", ((limit - used).saturating_add(1).min(65536),))?;
            let chunk = part.cast::<PyBytes>()?.as_bytes();
            if chunk.is_empty() {
                return if used == expected {
                    Ok(())
                } else {
                    Err(invalid("invalid ZIP member size"))
                };
            }
            if chunk.len() > limit - used {
                return Err(invalid("oversized ZIP member"));
            }
            if chunk.len() > expected - used {
                return Err(invalid("invalid ZIP member size"));
            }
            out[used..used + chunk.len()].copy_from_slice(chunk);
            used += chunk.len();
        }
    })
}
