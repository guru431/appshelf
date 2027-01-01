//! SQLite policies run on the caller's existing sqlite3.Connection. The Python
//! adapters own BEGIN IMMEDIATE, rollback and post-commit filesystem changes.
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};
use sha2::{Digest, Sha256};

macro_rules! exports {
    ($($name:ident),+ $(,)?) => {
        pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
            $(m.add_function(wrap_pyfunction!($name, m)?)?;)+
            Ok(())
        }
    };
}

mod accounts;
mod android;
mod catalog;
mod notes;
mod people;
mod queue;
mod records;
mod schema;
mod versions;
mod views;

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    people::register(m)?;
    accounts::register(m)?;
    records::register(m)?;
    queue::register(m)?;
    views::register(m)?;
    notes::register(m)?;
    android::register(m)?;
    catalog::register(m)?;
    versions::register(m)?;
    schema::register(m)?;
    Ok(())
}

type Obj<'py> = Bound<'py, PyAny>;

// No second DB handle, no serializing sqlite3.Row or reclassifying driver exceptions.
trait Sql<'py> {
    fn run(&self, sql: &str, params: impl IntoPyObject<'py>) -> PyResult<Obj<'py>>;

    fn one(&self, sql: &str, params: impl IntoPyObject<'py>) -> PyResult<Obj<'py>> {
        self.run(sql, params)?.call_method0("fetchone")
    }

    fn all(&self, sql: &str, params: impl IntoPyObject<'py>) -> PyResult<Vec<Obj<'py>>> {
        self.run(sql, params)?.call_method0("fetchall")?.extract()
    }

    fn exists(&self, sql: &str, params: impl IntoPyObject<'py>) -> PyResult<bool> {
        Ok(!self.one(sql, params)?.is_none())
    }

    fn changed(&self, sql: &str, params: impl IntoPyObject<'py>) -> PyResult<bool> {
        Ok(self
            .run(sql, params)?
            .getattr("rowcount")?
            .extract::<i64>()?
            > 0)
    }

    fn insert(&self, sql: &str, params: impl IntoPyObject<'py>) -> PyResult<i64> {
        self.run(sql, params)?.getattr("lastrowid")?.extract()
    }
}

impl<'py> Sql<'py> for Obj<'py> {
    fn run(&self, sql: &str, params: impl IntoPyObject<'py>) -> PyResult<Obj<'py>> {
        self.call_method1("execute", (sql, params))
    }
}

fn text(row: &Obj<'_>, key: &str) -> PyResult<String> {
    row.get_item(key)?.extract()
}

fn number(row: &Obj<'_>, key: &str) -> PyResult<i64> {
    row.get_item(key)?.extract()
}

fn flag(row: &Obj<'_>, key: &str) -> PyResult<bool> {
    row.get_item(key)?.is_truthy()
}

fn short_error(s: &str) -> String {
    s.chars().take(500).collect()
}

fn digest(s: &str) -> String {
    format!("{:x}", Sha256::digest(s.as_bytes()))
}

// State rows and confirmation hashes share Python's JSON wire format.
fn json_load<'py>(raw: &Obj<'py>) -> PyResult<Obj<'py>> {
    raw.py().import("json")?.call_method1("loads", (raw,))
}

fn json_dump<'py>(
    py: Python<'py>,
    value: impl IntoPyObject<'py>,
    ascii: bool,
    sorted: bool,
) -> PyResult<String> {
    let options = PyDict::new(py);
    options.set_item("ensure_ascii", ascii)?;
    options.set_item("sort_keys", sorted)?;
    py.import("json")?
        .call_method("dumps", (value,), Some(&options))?
        .extract()
}

fn db_error<'py>(py: Python<'py>, class: &str, arg: impl IntoPyObject<'py>) -> PyResult<PyErr> {
    let exc = py.import("appshelf.store")?.getattr(class)?.call1((arg,))?;
    Ok(PyErr::from_value(exc))
}
