//! Readers for untrusted archive metadata. Keep archive limits in the callers.
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

mod axml;
mod catalog;
mod cgbi;
mod checks;
mod icons;
mod metadata;
mod restore;
mod signing;
mod snapshots;
mod zip;

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    axml::register(m)?;
    catalog::register(m)?;
    cgbi::register(m)?;
    checks::register(m)?;
    icons::register(m)?;
    metadata::register(m)?;
    restore::register(m)?;
    signing::register(m)?;
    snapshots::register(m)?;
    zip::register(m)
}

fn invalid(reason: &'static str) -> PyErr {
    PyValueError::new_err(reason)
}

// All lengths and offsets originate in untrusted binary files.
fn at(data: &[u8], offset: usize, length: usize) -> PyResult<&[u8]> {
    data.get(offset..)
        .and_then(|b| b.get(..length))
        .ok_or_else(|| invalid("truncated binary metadata"))
}

fn word(data: &[u8], offset: usize) -> PyResult<u16> {
    Ok(u16::from_le_bytes(at(data, offset, 2)?.try_into().unwrap()))
}

fn dword(data: &[u8], offset: usize) -> PyResult<u32> {
    Ok(u32::from_le_bytes(at(data, offset, 4)?.try_into().unwrap()))
}

fn qword(data: &[u8], offset: usize) -> PyResult<u64> {
    Ok(u64::from_le_bytes(at(data, offset, 8)?.try_into().unwrap()))
}

fn read_at<'py>(file: &Bound<'py, PyAny>, pos: u64, size: u64) -> PyResult<Bound<'py, PyBytes>> {
    file.call_method1("seek", (pos,))?;
    let bytes = file.call_method1("read", (size,))?.cast_into::<PyBytes>()?;
    if bytes.as_bytes().len() as u64 != size {
        return Err(invalid("truncated binary metadata"));
    }
    Ok(bytes)
}

fn zip_tail<'py>(file: &Bound<'py, PyAny>) -> PyResult<(u64, Bound<'py, PyBytes>)> {
    let size: u64 = file.call_method1("seek", (0, 2))?.extract()?;
    let tail_len = size.min(65535 + 22);
    Ok((size, read_at(file, size - tail_len, tail_len)?))
}
