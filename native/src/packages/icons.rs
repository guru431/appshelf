//! Build SVG exclusively from a closed set of Android drawable primitives.
use super::{axml::pkg_resource_lookup, invalid};
use base64::{Engine, engine::general_purpose::STANDARD};
use pyo3::exceptions::{PyKeyError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyFloat, PyList, PyString, PyType};
use std::collections::HashMap;
use std::fmt::Write;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(pkg_drawable_svg, m)?)
}

type Node<'py> = (String, Bound<'py, PyDict>, Bound<'py, PyList>);
type Table<'py> = (
    Bound<'py, PyBytes>,
    Option<Bound<'py, PyBytes>>,
    Bound<'py, PyDict>,
);

struct Draw<'py> {
    archive: Bound<'py, PyAny>,
    load: Bound<'py, PyAny>,
    refs: Bound<'py, PyType>,
    table: Table<'py>,
    budget: Bound<'py, PyDict>,
    found: HashMap<u32, Bound<'py, PyAny>>,
    built: HashMap<String, (String, i64)>,
    stack: Vec<String>,
    max_svg: usize,
}

fn number(attrs: &Bound<'_, PyDict>, key: &str, default: f64) -> PyResult<f64> {
    let n: f64 = match attrs.get_item(key)? {
        Some(v) => attrs.py().get_type::<PyFloat>().call1((v,))?.extract()?,
        None => default,
    };
    if !n.is_finite() || n.abs() > 1e6 {
        return Err(invalid("invalid drawable coordinate"));
    }
    Ok(n)
}

fn color(v: &Bound<'_, PyAny>) -> PyResult<(String, f64)> {
    let value = v
        .extract::<u32>()
        .map_err(|_| invalid("unsupported drawable color"))?;
    Ok((
        format!("#{:06x}", value & 0x00ff_ffff),
        (value >> 24) as f64 / 255.0,
    ))
}

// This is the only XML attribute that contains free-form text from an APK.
fn escaped_path(out: &mut String, data: &str) {
    for ch in data.chars() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\t' => out.push_str("&#09;"),
            '\n' => out.push_str("&#10;"),
            '\r' => out.push_str("&#13;"),
            _ => out.push(ch),
        }
    }
}

impl<'py> Draw<'py> {
    fn spend(&self, kind: &str, amount: i64) -> PyResult<()> {
        let left = self
            .budget
            .as_any()
            .get_item(kind)?
            .extract::<i64>()?
            .saturating_sub(amount);
        self.budget.set_item(kind, left)?;
        if left < 0 {
            return Err(PyValueError::new_err(format!(
                "drawable {kind} budget exceeded"
            )));
        }
        Ok(())
    }

    fn resource(&self, id: u32) -> PyResult<Bound<'py, PyAny>> {
        let (data, pool, types) = &self.table;
        let chunks = types
            .as_any()
            .get_item((id >> 24, (id >> 16) & 255))
            .map_err(|_| invalid("missing drawable resource"))?;
        self.spend("chunks", chunks.len()? as i64)?;
        let values = pkg_resource_lookup(
            data.as_bytes(),
            pool.as_ref().map(|p| p.as_bytes()),
            chunks.extract()?,
            id,
            &self.refs,
        )?;
        let mut best = None;
        let mut priority = None;
        for entry in values {
            let rank = (
                entry.get_item(0)?.is_truthy()?,
                std::cmp::Reverse(entry.get_item(1)?.extract::<u16>()?),
            );
            if priority.is_none_or(|old| rank < old) {
                best = Some(entry.get_item(2)?);
                priority = Some(rank);
            }
        }
        let value = best.ok_or_else(|| invalid("missing drawable resource"))?;
        // A ZIP member name cannot exceed 65535 bytes. Do not retain oversized
        // strings in the per-reference cache across thousands of lookups.
        if value.is_instance_of::<PyString>() && value.len()? > u16::MAX as usize {
            return Err(invalid("invalid drawable filename"));
        }
        Ok(value)
    }

    fn resolve(&mut self, mut value: Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        let mut chain = Vec::new();
        while value.is_instance(&self.refs)? {
            self.spend("steps", 1)?;
            let id: u32 = value.getattr("id")?.extract()?;
            if chain.len() >= 8 || chain.contains(&id) {
                return Err(invalid("drawable resource cycle"));
            }
            chain.push(id);
            if let Some(resolved) = self.found.get(&id) {
                value = resolved.clone();
            } else {
                value = self.resource(id)?;
                self.found.insert(id, value.clone());
            }
        }
        Ok(value)
    }

    fn path(&mut self, attrs: &Bound<'py, PyDict>, out: &mut String) -> PyResult<()> {
        for (attr, expected) in [
            ("trimPathStart", 0),
            ("trimPathEnd", 1),
            ("trimPathOffset", 0),
        ] {
            if let Some(v) = attrs.get_item(attr)?
                && !v.eq(expected)?
            {
                return Err(invalid("trimmed vector paths unsupported"));
            }
        }
        let data = attrs
            .get_item("pathData")?
            .ok_or_else(|| invalid("invalid drawable path"))?;
        let data = data
            .cast::<PyString>()
            .map_err(|_| invalid("invalid drawable path"))?
            .to_str()?;
        out.push_str("<path d=\"");
        escaped_path(out, data);
        out.push('"');
        for paint in ["fill", "stroke"] {
            if let Some(value) = attrs.get_item(format!("{paint}Color"))? {
                let (rgb, alpha) = color(&self.resolve(value)?)?;
                let opacity = alpha * number(attrs, &format!("{paint}Alpha"), 1.0)?;
                write!(out, " {paint}=\"{rgb}\" {paint}-opacity=\"{opacity}\"").unwrap();
            } else {
                write!(out, " {paint}=\"none\"").unwrap();
            }
        }
        write!(
            out,
            " stroke-width=\"{}\"",
            number(attrs, "strokeWidth", 0.0)?
        )
        .unwrap();
        for (attr, name, values) in [
            (
                "strokeLineCap",
                "stroke-linecap",
                ["butt", "round", "square"],
            ),
            (
                "strokeLineJoin",
                "stroke-linejoin",
                ["miter", "round", "bevel"],
            ),
        ] {
            let index = match attrs.get_item(attr)? {
                Some(v) => v
                    .extract::<usize>()
                    .map_err(|_| invalid("invalid drawable stroke"))?,
                None => 0,
            };
            let value = values
                .get(index)
                .ok_or_else(|| invalid("invalid drawable stroke"))?;
            write!(out, " {name}=\"{value}\"").unwrap();
        }
        let fill = match attrs.get_item("fillType")? {
            Some(v) if v.eq(1)? => "evenodd",
            _ => "nonzero",
        };
        write!(
            out,
            " stroke-miterlimit=\"{}\" fill-rule=\"{fill}\" />",
            number(attrs, "strokeMiterLimit", 4.0)?
        )
        .unwrap();
        Ok(())
    }

    fn children(&mut self, nodes: &Bound<'py, PyList>, out: &mut String) -> PyResult<()> {
        for node in nodes {
            let (tag, attrs, nested): Node<'py> = node.extract()?;
            self.spend("steps", 1)?;
            let len = match attrs.get_item("pathData")? {
                Some(v) => v.str()?.len()?,
                None => 0,
            };
            self.spend("svg", 256 + len as i64)?;
            match tag.as_str() {
                "group" => {
                    let px = number(&attrs, "pivotX", 0.0)?;
                    let py = number(&attrs, "pivotY", 0.0)?;
                    let tx = number(&attrs, "translateX", 0.0)? + px;
                    let ty = number(&attrs, "translateY", 0.0)? + py;
                    let sx = number(&attrs, "scaleX", 1.0)?;
                    let sy = number(&attrs, "scaleY", 1.0)?;
                    let rot = number(&attrs, "rotation", 0.0)?;
                    write!(out, "<g transform=\"translate({tx} {ty}) rotate({rot}) scale({sx} {sy}) translate({} {})\">", -px, -py).unwrap();
                    self.children(&nested, out)?;
                    out.push_str("</g>");
                }
                "path" if nested.is_empty() => self.path(&attrs, out)?,
                _ => return Err(invalid("unsupported vector element")),
            }
            if out.len() > self.max_svg {
                return Err(invalid("vector paths too large"));
            }
        }
        Ok(())
    }

    fn file(&mut self, name: &str) -> PyResult<String> {
        let info = self
            .archive
            .call_method1("getinfo", (name,))
            .map_err(|err| {
                if err.is_instance_of::<PyKeyError>(self.archive.py()) {
                    invalid("missing drawable file")
                } else {
                    err
                }
            })?;
        self.spend("files", info.getattr("file_size")?.extract()?)?;
        let item = self.load.call1((info,))?;
        if let Ok(png) = item.cast::<PyBytes>() {
            let data = png.as_bytes();
            let prefix = "data:image/png;base64,";
            self.spend("svg", (prefix.len() + 4 * data.len().div_ceil(3)) as i64)?;
            return Ok(format!(
                "<image width=\"108\" height=\"108\" href=\"{prefix}{}\" />",
                STANDARD.encode(data)
            ));
        }
        let (tag, attrs, nodes): Node<'py> = item.extract()?;
        match tag.as_str() {
            "vector" => {
                let width = number(&attrs, "viewportWidth", 0.0)?;
                let height = number(&attrs, "viewportHeight", 0.0)?;
                if !(0.0 < width && width <= 4096.0 && 0.0 < height && height <= 4096.0) {
                    return Err(invalid("invalid vector viewport"));
                }
                let mut out = format!(
                    "<svg width=\"108\" height=\"108\" viewBox=\"0 0 {width} {height}\"><g opacity=\"{}\">",
                    number(&attrs, "alpha", 1.0)?
                );
                self.children(&nodes, &mut out)?;
                out.push_str("</g></svg>");
                Ok(out)
            }
            "adaptive-icon" => {
                let mut layers = HashMap::new();
                for node in nodes {
                    let (key, attrs, _): Node<'py> = node.extract()?;
                    layers.insert(key, attrs);
                }
                let mut out =
                    String::from("<svg width=\"108\" height=\"108\" viewBox=\"18 18 72 72\">");
                for key in ["background", "foreground"] {
                    let layer = layers
                        .get(key)
                        .ok_or_else(|| invalid("missing drawable layer"))?;
                    let value = layer
                        .get_item("drawable")?
                        .ok_or_else(|| invalid("missing drawable layer"))?;
                    out.push_str(&self.drawable(value)?);
                }
                out.push_str("</svg>");
                Ok(out)
            }
            _ => Err(invalid("unsupported drawable")),
        }
    }

    fn drawable(&mut self, value: Bound<'py, PyAny>) -> PyResult<String> {
        self.spend("steps", 1)?;
        self.spend("svg", 256)?;
        let value = self.resolve(value)?;
        if value.is_instance_of::<pyo3::types::PyInt>() {
            let (paint, alpha) = color(&value)?;
            return Ok(format!(
                "<rect width=\"108\" height=\"108\" fill=\"{paint}\" opacity=\"{alpha}\" />"
            ));
        }
        let name = value
            .extract::<String>()
            .map_err(|_| invalid("drawable file cycle"))?;
        if self.stack.len() >= 8 || self.stack.contains(&name) {
            return Err(invalid("drawable file cycle"));
        }
        if let Some((svg, cost)) = self.built.get(&name) {
            self.spend("svg", *cost)?;
            return Ok(svg.clone());
        }
        let before: i64 = self.budget.as_any().get_item("svg")?.extract()?;
        self.stack.push(name.clone());
        let svg = self.file(&name)?;
        self.stack.pop();
        if svg.len() > self.max_svg {
            return Err(invalid("vector paths too large"));
        }
        let after: i64 = self.budget.as_any().get_item("svg")?.extract()?;
        self.built.insert(name, (svg.clone(), before - after));
        Ok(svg)
    }
}

#[pyfunction]
fn pkg_drawable_svg<'py>(
    archive: Bound<'py, PyAny>,
    name: Bound<'py, PyAny>,
    table: Table<'py>,
    budget: Bound<'py, PyDict>,
    load: Bound<'py, PyAny>,
    refs: Bound<'py, PyType>,
    settings: (usize, usize),
) -> PyResult<String> {
    let (size, max_svg) = settings;
    let mut draw = Draw {
        archive,
        table,
        load,
        refs,
        budget,
        max_svg,
        found: HashMap::new(),
        built: HashMap::new(),
        stack: Vec::new(),
    };
    let svg = format!(
        "<svg xmlns=\"http://www.w3.org/2000/svg\" width=\"{size}\" height=\"{size}\" viewBox=\"0 0 108 108\">{}</svg>",
        draw.drawable(name)?
    );
    if svg.len() > max_svg {
        return Err(invalid("vector paths too large"));
    }
    Ok(svg)
}
