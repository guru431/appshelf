//! CgBI images use raw DEFLATE, BGR channel order and premultiplied alpha.
use super::{at, invalid};
use flate2::{Decompress, FlushDecompress, Status};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(pkg_cgbi, m)?)
}

fn paeth(left: u8, up: u8, corner: u8) -> u8 {
    let a = up as i16 - corner as i16;
    let b = left as i16 - corner as i16;
    let c = (a + b).abs();
    if a.abs() <= b.abs() && a.abs() <= c {
        left
    } else if b.abs() <= c {
        up
    } else {
        corner
    }
}

fn unfilter(data: &mut [u8], stride: usize, channels: usize) -> PyResult<()> {
    for base in (0..data.len()).step_by(stride) {
        let filter = data[base];
        if filter == 0 {
            continue;
        }
        for i in base + 1..base + stride {
            let has_left = i > base + channels;
            let left = if has_left { data[i - channels] } else { 0 };
            let up = if base > 0 { data[i - stride] } else { 0 };
            let prior = match filter {
                1 => left,
                2 => up,
                3 => ((left as u16 + up as u16) / 2) as u8,
                4 => {
                    let corner = if base > 0 && has_left {
                        data[i - stride - channels]
                    } else {
                        0
                    };
                    paeth(left, up, corner)
                }
                _ => return Err(invalid("неподдерживаемый фильтр иконки CgBI")),
            };
            data[i] = data[i].wrapping_add(prior);
        }
    }
    Ok(())
}

fn decode(raw: &[u8], max_pixels: u64) -> PyResult<(usize, usize, Vec<u8>)> {
    let mut header = &[][..];
    let mut compressed = Vec::new();
    let mut pos = 8;
    while raw.len().saturating_sub(pos) >= 8 {
        let n = u32::from_be_bytes(raw[pos..pos + 4].try_into().unwrap()) as usize;
        if raw.len() - pos < 12 || n > raw.len() - pos - 12 {
            return Err(invalid("обрезанный чанк иконки CgBI"));
        }
        let contents = &raw[pos + 8..pos + 8 + n];
        match &raw[pos + 4..pos + 8] {
            b"IHDR" => header = contents,
            b"IDAT" => compressed.extend_from_slice(contents),
            b"IEND" => break,
            _ => {}
        }
        pos += 12 + n;
    }
    let width = u32::from_be_bytes(at(header, 0, 4)?.try_into().unwrap()) as usize;
    let height = u32::from_be_bytes(at(header, 4, 4)?.try_into().unwrap()) as usize;
    let pixels = width as u64 * height as u64;
    if pixels == 0 || pixels > max_pixels.min(2048 * 2048) {
        return Err(invalid("размеры иконки IPA превышают предел"));
    }
    let channels = match &header[8..] {
        [8, 2, 0, 0, 0] => 3,
        [8, 6, 0, 0, 0] => 4,
        _ => return Err(invalid("неподдерживаемый формат иконки CgBI")),
    };
    let stride = 1 + width * channels;
    let expected = stride * height;
    let mut filtered = vec![0; expected + 1];
    let mut decoder = Decompress::new(false);
    if !matches!(
        decoder.decompress(&compressed, &mut filtered, FlushDecompress::Finish),
        Ok(Status::StreamEnd)
    ) || decoder.total_out() != expected as u64
    {
        return Err(invalid("неверный объём данных иконки CgBI"));
    }
    filtered.truncate(expected);
    unfilter(&mut filtered, stride, channels)?;
    let mut rgba = Vec::with_capacity(width * height * 4);
    for row in filtered.chunks_exact(stride) {
        for pixel in row[1..].chunks_exact(channels) {
            let alpha = pixel.get(3).copied().unwrap_or(255);
            for &channel in pixel[..3].iter().rev() {
                rgba.push(match alpha {
                    0 | 255 => channel,
                    _ => (channel as u16 * 255 / alpha as u16).min(255) as u8,
                });
            }
            rgba.push(alpha);
        }
    }
    Ok((width, height, rgba))
}

#[pyfunction]
fn pkg_cgbi<'py>(
    py: Python<'py>,
    raw: &[u8],
    max_pixels: u64,
) -> PyResult<(usize, usize, Bound<'py, PyBytes>)> {
    let (width, height, rgba) = py.detach(|| decode(raw, max_pixels))?;
    Ok((width, height, PyBytes::new(py, &rgba)))
}
