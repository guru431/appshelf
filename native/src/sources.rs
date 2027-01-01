//! Android source protocols. Transport, credential files and network policy stay in net.py.
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt};
use regex::Regex;
use std::sync::LazyLock;
mod catalog;
mod forum;
mod links;
mod releases;
mod search;
mod stores;
mod transport;
mod web;
mod wire;

static PACKAGE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$").unwrap());

// Use CPython's number coercion for JSON already decoded by net.Http or the v1 entry reader.
fn py_integer(v: &Bound<'_, PyAny>) -> PyResult<i128> {
    v.py().get_type::<PyInt>().call1((v,))?.extract()
}
fn integer(dict: &Bound<'_, PyDict>, key: &str) -> PyResult<i128> {
    match dict.get_item(key)? {
        Some(v) if v.is_truthy()? => py_integer(&v),
        _ => Ok(0),
    }
}
fn string(dict: &Bound<'_, PyDict>, key: &str) -> PyResult<String> {
    match dict.get_item(key)? {
        Some(v) if v.is_truthy()? => v.str()?.extract(),
        _ => Ok(String::new()),
    }
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    catalog::register(m)?;
    links::register(m)?;
    releases::register(m)?;
    stores::register(m)?;
    forum::register(m)?;
    search::register(m)?;
    transport::register(m)?;
    web::register(m)?;
    wire::register(m)?;
    Ok(())
}
