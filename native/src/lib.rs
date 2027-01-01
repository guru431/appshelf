use pyo3::prelude::*;
use sha1::Sha1;
use sha2::{Digest, Sha256};
use std::{fs::File, io, path::PathBuf};

mod packages;
mod server;
mod sources;
mod storage;

fn digest_file(path: PathBuf, sha1: bool) -> io::Result<String> {
    let mut stream = File::open(path)?;
    if sha1 {
        let mut digest = Sha1::new();
        io::copy(&mut stream, &mut digest)?;
        Ok(format!("{:x}", digest.finalize()))
    } else {
        let mut digest = Sha256::new();
        io::copy(&mut stream, &mut digest)?;
        Ok(format!("{:x}", digest.finalize()))
    }
}

#[pyfunction(signature = (path, sha1=false))]
fn file_digest(py: Python<'_>, path: PathBuf, sha1: bool) -> PyResult<String> {
    Ok(py.detach(move || digest_file(path, sha1))?)
}

#[pymodule]
fn _appshelf(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("API_VERSION", 1)?;
    m.add("SOURCE_ID", option_env!("APPSHELF_SOURCE_ID").unwrap_or(""))?;
    m.add_function(wrap_pyfunction!(file_digest, m)?)?;
    packages::register(m)?;
    server::register(m)?;
    sources::register(m)?;
    storage::register(m)?;
    Ok(())
}
