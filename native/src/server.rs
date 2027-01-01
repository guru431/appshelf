use pyo3::prelude::*;

mod accounts;
mod apple;
mod auth;
mod nightly;
mod pin;
mod publication;
mod runtime;
mod settings;
mod uploads;
mod web;
mod worker;

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    auth::register(m)?;
    apple::register(m)?;
    accounts::register(m)?;
    runtime::register(m)?;
    pin::register(m)?;
    settings::register(m)?;
    nightly::register(m)?;
    publication::register(m)?;
    worker::register(m)?;
    web::register(m)?;
    uploads::register(m)?;
    Ok(())
}
