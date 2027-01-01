//! Certificate metadata only. Acceptance still requires the AOSP verifier.
use super::{at, dword, invalid, qword, read_at, zip_tail};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use regex::Regex;
use sha2::{Digest, Sha256};
use std::sync::LazyLock;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(pkg_block_cert, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_signer, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_verifier_result, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_rotation, m)?)
}

fn lp(buf: &[u8]) -> PyResult<(&[u8], &[u8])> {
    let len = dword(buf, 0)? as usize;
    let value = at(buf, 4, len)?;
    Ok((value, &buf[4 + len..]))
}

fn block_cert(block: &[u8]) -> PyResult<Option<&[u8]>> {
    let mut pairs = &block[8..block.len() - 24];
    let (mut v3, mut v2) = (None, None);
    while pairs.len() >= 12 {
        let n = qword(pairs, 0)?;
        if n < 4 || n > (pairs.len() - 8) as u64 {
            return Err(invalid("пара блока подписи"));
        }
        let next = n as usize + 8;
        let value = Some(&pairs[12..next]);
        match dword(pairs, 8)? {
            0xf05368c0 if v3.is_none() => v3 = value,
            0x7109871a if v2.is_none() => v2 = value,
            _ => {}
        }
        pairs = &pairs[next..];
    }
    let Some(pair) = v3.or(v2) else {
        return Ok(None);
    };
    let (signers, _) = lp(pair)?;
    let (signer, _) = lp(signers)?;
    let (signed, _) = lp(signer)?;
    let (_, after_digests) = lp(signed)?;
    let (certs, _) = lp(after_digests)?;
    Ok(Some(lp(certs)?.0))
}

fn read_block<'py>(file: &Bound<'py, PyAny>, limit: u64) -> PyResult<Option<Bound<'py, PyBytes>>> {
    let (size, bytes) = zip_tail(file)?;
    let tail = bytes.as_bytes();
    let Some(end) = tail.windows(4).rposition(|sig| sig == b"PK\x05\x06") else {
        return Ok(None);
    };
    let cd = dword(tail, end + 16)? as u64;
    if cd < 32 || cd > size {
        return Ok(None);
    }
    let footer = read_at(file, cd - 24, 24)?;
    if footer.as_bytes().get(8..) != Some(&b"APK Sig Block 42"[..]) {
        return Ok(None);
    }
    let length = qword(footer.as_bytes(), 0)?;
    if length < 24 || length > limit.min(cd - 8) {
        return Err(invalid("размер блока подписи"));
    }
    let bytes = read_at(file, cd - length - 8, length + 8)?;
    let block = bytes.as_bytes();
    if block.len() as u64 != length + 8 || qword(block, 0)? != length {
        return Err(invalid("размеры блока подписи не сходятся"));
    }
    Ok(Some(bytes))
}

#[pyfunction]
fn pkg_block_cert<'py>(
    file: &Bound<'py, PyAny>,
    limit: u64,
) -> PyResult<Option<Bound<'py, PyBytes>>> {
    let Some(block) = read_block(file, limit)? else {
        return Ok(None);
    };
    Ok(block_cert(block.as_bytes())?.map(|cert| PyBytes::new(file.py(), cert)))
}

#[pyfunction]
fn pkg_signer(file: &Bound<'_, PyAny>, pkcs7: &[u8], limit: u64) -> PyResult<Option<String>> {
    let block = read_block(file, limit)?;
    let raw = block.as_ref().map(|b| b.as_bytes());
    file.py().detach(|| {
        let cert = match raw.map(block_cert).transpose()?.flatten() {
            None if !pkcs7.is_empty() => pkcs7_cert(pkcs7)?,
            other => other,
        };
        Ok(cert.map(|cert| format!("{:x}", Sha256::digest(cert))))
    })
}

// Return the tag, content and remainder. Each nested reader sees only the
// contents of its enclosing element, never the trailing data.
fn tlv(der: &[u8]) -> PyResult<(u8, &[u8], &[u8])> {
    let header = at(der, 0, 2)?;
    let (start, length) = if header[1] < 128 {
        (2, header[1] as usize)
    } else {
        let n = (header[1] & 127) as usize;
        if !(1..=4).contains(&n) {
            return Err(invalid("длина DER"));
        }
        let length = at(der, 2, n)?
            .iter()
            .fold(0usize, |v, &b| (v << 8) | b as usize);
        (2 + n, length)
    };
    let content = at(der, start, length)?;
    Ok((header[0], content, &der[start + length..]))
}

fn pkcs7_cert(der: &[u8]) -> PyResult<Option<&[u8]>> {
    let (_, info, _) = tlv(der)?;
    let (_, _, after_oid) = tlv(info)?;
    let (_, explicit, _) = tlv(after_oid)?;
    let (_, mut signed, _) = tlv(explicit)?;
    while !signed.is_empty() {
        let (tag, content, rest) = tlv(signed)?;
        if tag == 0xa0 {
            if content.is_empty() {
                return Ok(None);
            }
            let (_, _, trailing) = tlv(content)?;
            return Ok(Some(&content[..content.len() - trailing.len()]));
        }
        signed = rest;
    }
    Ok(None)
}

type Lineage = Vec<(String, bool)>;
type Ranges = Vec<(u64, u64, String)>;

#[pyfunction]
fn pkg_verifier_result(lines: Vec<String>) -> PyResult<(Lineage, Ranges)> {
    static SIGNER: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"^signer ([0-9]{1,10}) ([0-9]{1,10}) ([0-9a-f]{64})$").unwrap()
    });
    static ANCESTOR: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"^ancestor (true|false) ([0-9a-f]{64})$").unwrap());
    let mut lineage = Lineage::new();
    let mut ranges = Ranges::new();
    for line in lines {
        if let Some(m) = SIGNER.captures(&line) {
            ranges.push((
                m[1].parse().unwrap(),
                m[2].parse().unwrap(),
                m[3].to_owned(),
            ));
        } else if let Some(m) = ANCESTOR.captures(&line) {
            lineage.push((m[2].to_owned(), &m[1] == "true"));
        } else {
            return Err(invalid("invalid signer record"));
        }
    }
    ranges.sort_unstable();
    if ranges.is_empty()
        || ranges.iter().any(|(lo, hi, _)| lo > hi)
        || ranges.windows(2).any(|pair| pair[0].1 >= pair[1].0)
    {
        return Err(invalid("invalid signer ranges"));
    }
    Ok((lineage, ranges))
}

#[pyfunction]
fn pkg_rotation(lineage: Lineage, ranges: Ranges, old: &str, new: &str) -> u64 {
    let Some(((last, _), ancestors)) = lineage.split_last() else {
        return 0;
    };
    if last != new
        || !ancestors
            .iter()
            .any(|(key, verified)| key == old && *verified)
    {
        return 0;
    }
    ranges
        .into_iter()
        .find(|(_, hi, key)| *hi >= 28 && key == new)
        .map_or(0, |(lo, _, _)| lo.max(28))
}
