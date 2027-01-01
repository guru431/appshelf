//! Android ResStringPool, ResXMLTree and ResTable_type readers.
use super::{at, dword, invalid, word};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyString, PyType};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(pkg_manifest, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_drawable_tree, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_resource_types, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_resource_lookup, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_type_entry, m)?)
}

fn byte(data: &[u8], p: usize) -> PyResult<u8> {
    data.get(p)
        .copied()
        .ok_or_else(|| invalid("truncated Android resource"))
}

fn len8(buf: &[u8], p: usize) -> PyResult<(usize, usize)> {
    let n = byte(buf, p)? as usize;
    if n & 0x80 == 0 {
        Ok((n, p + 1))
    } else {
        Ok((((n & 0x7f) << 8) | byte(buf, p + 1)? as usize, p + 2))
    }
}

fn len16(buf: &[u8], p: usize) -> PyResult<(usize, usize)> {
    let n = word(buf, p)? as usize;
    if n & 0x8000 == 0 {
        Ok((n, p + 2))
    } else {
        Ok((((n & 0x7fff) << 16) | word(buf, p + 2)? as usize, p + 4))
    }
}

fn pool_string(pool: &[u8], index: u32) -> PyResult<String> {
    let header = word(pool, 2)? as usize;
    let count = dword(pool, 8)?;
    if index >= count || header < 28 || count as usize > pool.len().saturating_sub(header) / 4 {
        return Err(invalid("нет строки в пуле"));
    }
    let base = dword(pool, 20)? as usize;
    if base < header + count as usize * 4 {
        return Err(invalid("invalid string pool"));
    }
    let strings = pool
        .get(base..)
        .ok_or_else(|| invalid("invalid string pool"))?;
    let pos = dword(pool, header + 4 * index as usize)? as usize;
    if dword(pool, 16)? & 0x100 != 0 {
        let (_, p) = len8(strings, pos)?;
        let (size, p) = len8(strings, p)?;
        return Ok(String::from_utf8_lossy(at(strings, p, size)?).into_owned());
    }
    let (size, p) = len16(strings, pos)?;
    let raw = at(strings, p, size * 2)?;
    let words = raw
        .as_chunks::<2>()
        .0
        .iter()
        .copied()
        .map(u16::from_le_bytes);
    Ok(char::decode_utf16(words)
        .map(|c| c.unwrap_or(char::REPLACEMENT_CHARACTER))
        .collect())
}

// Cache immutable Python strings: repeating a large string index in many attributes
// must not allocate a new copy for each occurrence.
struct Strings<'py>(Vec<Bound<'py, PyString>>);

impl<'py> Strings<'py> {
    fn parse(py: Python<'py>, chunk: &[u8], drawable_limit: Option<usize>) -> PyResult<Self> {
        let count = dword(chunk, 8)?;
        if drawable_limit.is_some() && count > 4096 {
            return Err(invalid("drawable string pool too large"));
        }
        let mut strings = Vec::new();
        let mut total = 0;
        for i in 0..count {
            let value = pool_string(chunk, i)?;
            total += value.chars().count();
            if total > drawable_limit.unwrap_or(chunk.len()) {
                return Err(invalid(if drawable_limit.is_some() {
                    "drawable strings too large"
                } else {
                    "строки пула длиннее самого пула"
                }));
            }
            strings.push(PyString::new(py, &value));
        }
        Ok(Self(strings))
    }

    fn get(&self, index: u32) -> PyResult<&Bound<'py, PyString>> {
        self.0
            .get(index as usize)
            .ok_or_else(|| invalid("invalid string index"))
    }

    fn attrs(
        &self,
        ext: &[u8],
        ref_type: &Bound<'py, PyType>,
        map: &[u8],
        names: Option<&Bound<'py, PyDict>>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let start = word(ext, 8)? as usize;
        let step = word(ext, 10)? as usize;
        let count = word(ext, 12)? as usize;
        let drawable = names.is_none();
        if (drawable && count > 64) || start < 20 || step < 20 || start + step * count > ext.len() {
            return Err(invalid("invalid Android attributes"));
        }
        let py = ref_type.py();
        let attrs = PyDict::new(py);
        for attr in ext[start..start + step * count].chunks_exact(step) {
            let index = dword(attr, 4)?;
            let raw = dword(attr, 8)?;
            let value = dword(attr, 16)?;
            let mapped = match names {
                Some(names) if (index as usize) < map.len() / 4 => {
                    names.get_item(dword(map, 4 * index as usize)?)?
                }
                _ => None,
            };
            let key = match mapped {
                Some(name) => name,
                None => self.get(index)?.clone().into_any(),
            };
            match attr[15] {
                0x01 => attrs.set_item(key, ref_type.call1((value,))?)?,
                0x03 => attrs.set_item(key, self.get(value)?)?,
                0x04 if drawable => attrs.set_item(key, f32::from_bits(value))?,
                0x12 => attrs.set_item(key, value != 0)?,
                0x10..=0x1f => attrs.set_item(key, value)?,
                _ if raw != u32::MAX => attrs.set_item(key, self.get(raw)?)?,
                _ => attrs.set_item(key, py.None())?,
            }
        }
        Ok(attrs)
    }
}

struct Chunk<'a> {
    kind: u16,
    header: usize,
    data: &'a [u8],
}

impl<'a> Chunk<'a> {
    fn next(data: &'a [u8], pos: &mut usize) -> PyResult<Option<Self>> {
        if data.len().saturating_sub(*pos) < 8 {
            return Ok(None);
        }
        let kind = word(data, *pos)?;
        let header = word(data, *pos + 2)? as usize;
        let size = dword(data, *pos + 4)? as usize;
        if header < 8 || header > size {
            return Err(invalid("узел таблицы ресурсов"));
        }
        let data = at(data, *pos, size)?;
        *pos += size;
        Ok(Some(Self { kind, header, data }))
    }

    fn body(&self) -> &'a [u8] {
        &self.data[self.header..]
    }
}

#[pyfunction]
fn pkg_manifest<'py>(
    data: &[u8],
    names: &Bound<'py, PyDict>,
    ref_type: &Bound<'py, PyType>,
) -> PyResult<Bound<'py, PyDict>> {
    if word(data, 0)? != 3 {
        return Err(invalid("не AXML"));
    }
    let py = names.py();
    let mut pos = word(data, 2)? as usize;
    let mut pool = Strings(Vec::new());
    let mut map = &[][..];
    let out = PyDict::new(py);
    while let Some(chunk) = Chunk::next(data, &mut pos)? {
        match chunk.kind {
            1 => pool = Strings::parse(py, chunk.data, None)?,
            0x180 => map = chunk.body(),
            0x102 => {
                let ext = chunk.body();
                let tag = pool.get(dword(ext, 4)?)?;
                if matches!(tag.to_str()?, "manifest" | "uses-sdk" | "application")
                    && !out.contains(tag)?
                {
                    out.set_item(tag, pool.attrs(ext, ref_type, map, Some(names))?)?;
                }
            }
            _ => {}
        }
    }
    Ok(out)
}

#[pyfunction]
fn pkg_drawable_tree<'py>(
    raw: &[u8],
    ref_type: &Bound<'py, PyType>,
    max_nodes: usize,
    max_svg: usize,
) -> PyResult<Bound<'py, PyAny>> {
    if word(raw, 0)? != 3 {
        return Err(invalid("not compiled XML"));
    }
    let py = ref_type.py();
    let mut pos = 8;
    let mut nodes = 0;
    let mut pool = Strings(Vec::new());
    let mut stack: Vec<Bound<'py, PyList>> = Vec::new();
    let mut root = None;
    while let Some(chunk) = Chunk::next(raw, &mut pos)? {
        match chunk.kind {
            1 => pool = Strings::parse(py, chunk.data, Some(max_svg))?,
            0x102 => {
                nodes += 1;
                if nodes > max_nodes || stack.len() >= 32 {
                    return Err(invalid("drawable tree too large"));
                }
                let ext = chunk.body();
                let tag = pool.get(dword(ext, 4)?)?;
                let attrs = pool.attrs(ext, ref_type, &[], None)?;
                let children = PyList::empty(py);
                let node = (tag, attrs, &children).into_pyobject(py)?;
                if let Some(parent) = stack.last() {
                    parent.append(node)?;
                } else if root.is_none() {
                    root = Some(node.into_any());
                } else {
                    return Err(invalid("multiple drawable roots"));
                }
                stack.push(children);
            }
            0x103 => {
                stack.pop().ok_or_else(|| invalid("unbalanced drawable"))?;
            }
            _ => {}
        }
    }
    root.filter(|_| stack.is_empty())
        .ok_or_else(|| invalid("incomplete drawable"))
}

type TypeChunk = (usize, usize, usize);

/// The outer package walk is streamed by _chunks. Group the (much more numerous)
/// ResTable_type chunks once by package and resource type.
#[pyfunction]
fn pkg_resource_types<'py>(
    data: &[u8],
    chunks: &Bound<'py, PyAny>,
) -> PyResult<(Option<Bound<'py, PyBytes>>, Bound<'py, PyDict>)> {
    let py = chunks.py();
    let mut pool = None;
    let mut types = std::collections::BTreeMap::new();
    for chunk in chunks.try_iter()? {
        let (kind, header, start, end): (u16, usize, usize, usize) = chunk?.extract()?;
        let body = data
            .get(start..end)
            .ok_or_else(|| invalid("invalid resource chunk"))?;
        if kind == 1 && pool.is_none() {
            pool = Some(PyBytes::new(py, body));
        } else if kind == 0x200 && pool.is_some() {
            let package = dword(body, 8)?;
            let mut pos = header;
            while let Some(inner) = Chunk::next(body, &mut pos)? {
                if inner.kind == 0x201 {
                    if inner.header < 20 || inner.data.len() < 36 {
                        return Err(invalid("truncated resource type"));
                    }
                    let key = (package, byte(inner.data, 8)?);
                    let end = start + pos;
                    types.entry(key).or_insert_with(Vec::new).push((
                        inner.header,
                        end - inner.data.len(),
                        end,
                    ));
                }
            }
        }
    }
    let out = PyDict::new(py);
    for (key, value) in types {
        out.set_item(key, value)?;
    }
    Ok((pool, out))
}

/// Handle sparse pairs, 16-bit offsets and compact entries without materializing the table.
#[pyfunction]
fn pkg_type_entry(t: &[u8], header: u16, index: u32) -> PyResult<Option<(u8, u32)>> {
    let flags = byte(t, 9)?;
    let count = dword(t, 12)? as usize;
    let entries = dword(t, 16)? as usize;
    let (header, index) = (header as usize, index as usize);
    let stride = if flags & 1 == 0 && flags & 2 != 0 {
        2
    } else {
        4
    };
    if count > t.len().saturating_sub(header) / stride || entries < header + count * stride {
        return Err(invalid("invalid resource index"));
    }
    let off = if flags & 1 != 0 {
        let (mut lo, mut hi) = (0, count);
        while lo < hi {
            let mid = lo + (hi - lo) / 2;
            if (word(t, header + 4 * mid)? as usize) < index {
                lo = mid + 1;
            } else {
                hi = mid;
            }
        }
        if lo == count || word(t, header + 4 * lo)? as usize != index {
            return Ok(None);
        }
        word(t, header + 4 * lo + 2)? as usize * 4
    } else if index >= count {
        return Ok(None);
    } else if flags & 2 != 0 {
        let off = word(t, header + 2 * index)?;
        if off == u16::MAX {
            return Ok(None);
        }
        off as usize * 4
    } else {
        let off = dword(t, header + 4 * index)?;
        if off == u32::MAX {
            return Ok(None);
        }
        off as usize
    };
    let entry = t
        .get(entries..)
        .and_then(|b| b.get(off..))
        .ok_or_else(|| invalid("invalid resource entry"))?;
    let size = word(entry, 0)? as usize;
    let flags = word(entry, 2)?;
    if flags & 8 != 0 {
        return Ok(Some(((flags >> 8) as u8, dword(entry, 4)?)));
    }
    if flags & 1 != 0 {
        return Ok(None);
    }
    Ok(Some((byte(entry, size + 3)?, dword(entry, size + 4)?)))
}

#[pyfunction]
pub(super) fn pkg_resource_lookup<'py>(
    data: &[u8],
    pool: Option<&[u8]>,
    chunks: Vec<TypeChunk>,
    res_id: u32,
    ref_type: &Bound<'py, PyType>,
) -> PyResult<Bound<'py, PyList>> {
    let py = ref_type.py();
    let out = PyList::empty(py);
    let mut strings = std::collections::HashMap::new();
    let mut total = 0;
    for (header, start, end) in chunks {
        let chunk = data
            .get(start..end)
            .ok_or_else(|| invalid("invalid resource type"))?;
        let Some((kind, value)) = pkg_type_entry(chunk, header as u16, res_id & 0xffff)? else {
            continue;
        };
        let resolved = match kind {
            1 => ref_type.call1((value,))?,
            3 => {
                if let std::collections::hash_map::Entry::Vacant(slot) = strings.entry(value) {
                    let pool = pool.ok_or_else(|| invalid("missing resource strings"))?;
                    let text = pool_string(pool, value)?;
                    total += text.chars().count();
                    if total > pool.len() {
                        return Err(invalid("строки пула длиннее самого пула"));
                    }
                    slot.insert(PyString::new(py, &text));
                }
                strings[&value].clone().into_any()
            }
            0x1c..=0x1f => value.into_pyobject(py)?.into_any(),
            _ => continue,
        };
        let lang: String = at(chunk, 28, 2)?
            .iter()
            .map(|&b| {
                if b.is_ascii() {
                    char::from(b)
                } else {
                    char::REPLACEMENT_CHARACTER
                }
            })
            .collect();
        out.append((lang.trim_end_matches('\0'), word(chunk, 34)?, resolved))?;
    }
    Ok(out)
}
