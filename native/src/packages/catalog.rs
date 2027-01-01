//! Removed-app catalogue. Keep Apple calls and SQLite writes in the adapters;
//! eligibility, resume order, rechecks and progress are one state machine.
use super::invalid;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PySet};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(pkg_removed_terms, m)?)?;
    m.add_function(wrap_pyfunction!(pkg_removed_check, m)?)
}

#[pyfunction]
fn pkg_removed_terms<'py>(apps: &Bound<'py, PyList>) -> PyResult<Bound<'py, PyDict>> {
    let output = PyDict::new(apps.py());
    for app in apps {
        let mut text: String = app.get_item("name")?.call_method0("casefold")?.extract()?;
        if let Some(aliases) = app.cast::<PyDict>()?.get_item("aliases")? {
            for alias in aliases.try_iter()? {
                text.push(' ');
                text.push_str(&alias?.extract::<String>()?);
            }
        }
        output.set_item(app.get_item("id")?, text)?;
    }
    Ok(output)
}

#[derive(Default)]
struct Progress {
    total: usize,
    done: usize,
    added: usize,
    missing: usize,
    failed: Vec<i64>,
}

impl Progress {
    fn report(&self, callback: &Bound<'_, PyAny>, cursor: Option<usize>) -> PyResult<()> {
        if callback.is_none() {
            return Ok(());
        }
        let event = PyDict::new(callback.py());
        event.set_item("total", self.total)?;
        event.set_item("done", self.done)?;
        event.set_item("added", self.added)?;
        event.set_item("missing", self.missing)?;
        event.set_item("errors", self.failed.len())?;
        event.set_item("failed", &self.failed)?;
        if let Some(position) = cursor {
            event.set_item("cursor", position)?;
        }
        callback.call1((event,))?;
        Ok(())
    }
}

enum Action {
    Query { new: bool },
    Refresh,
}

type Adapters<'py> = (Bound<'py, PyAny>, Bound<'py, PyAny>, Bound<'py, PyAny>);

#[pyfunction]
fn pkg_removed_check(
    apps: &Bound<'_, PyList>,
    rows: &Bound<'_, PyDict>,
    skip: &Bound<'_, PySet>,
    options: (bool, usize),
    adapters: Adapters<'_>,
    stop: &Bound<'_, PyAny>,
    progress: &Bound<'_, PyAny>,
) -> PyResult<Option<(usize, usize, usize)>> {
    let (full, cursor) = options;
    let (allowed, query, refresh) = adapters;
    let mut state = Progress::default();
    let mut plan = Vec::new();
    for (index, app) in apps.iter().enumerate() {
        let id = app.get_item("id")?.extract::<i64>()?;
        let source = rows
            .get_item(id)?
            .map(|row| row.get_item("source")?.extract::<String>())
            .transpose()?;
        let action = match source.as_deref() {
            None | Some("manual") if !skip.contains(id)? => {
                if allowed.call1((id,))?.is_truthy()? {
                    state.total += 1;
                }
                Action::Query {
                    new: source.is_none(),
                }
            }
            Some(kind) if full && kind != "daap" && kind != "manual" => Action::Refresh,
            _ => continue,
        };
        plan.push((index, id, action));
    }
    state.report(progress, Some(cursor))?;
    let pivot = plan.partition_point(|(index, _, _)| *index < cursor);
    plan.rotate_left(pivot);
    for (index, id, action) in plan {
        // A previous attempt can have changed retry eligibility since the count.
        if !allowed.call1((id,))?.is_truthy()? {
            continue;
        }
        let Action::Query { new } = action else {
            refresh.call1((id, ""))?;
            continue;
        };
        if stop.call0()?.is_truthy()? {
            state.report(progress, Some(index))?;
            return Ok(None);
        }
        state.done += 1;
        let outcome = query.call1((apps.get_item(index)?, new))?;
        let (kind, result): (String, Bound<'_, PyAny>) = outcome.extract()?;
        match kind.as_str() {
            "missing" => state.missing += usize::from(result.is_truthy()?),
            "error" => state.failed.push(id),
            "licensed" => state.added += usize::from(new),
            _ => return Err(invalid("unexpected licence result")),
        }
        state.report(progress, Some(index + 1))?;
        if kind == "licensed" {
            // Report the committed license even if the subsequent version request fails.
            refresh.call1((id, result))?;
        } else if kind == "error" && !result.is_none() {
            return Err(PyErr::from_value(result));
        }
    }
    state.report(progress, None)?;
    Ok(Some((state.added, state.missing, state.failed.len())))
}
