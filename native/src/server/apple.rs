use pyo3::{prelude::*, types::PyDict};
use std::collections::{HashMap, HashSet};

type AppleStatus<'py> = (
    Bound<'py, PyDict>,
    HashSet<i64>,
    HashMap<&'static str, usize>,
    bool,
);

#[pyfunction]
fn apple_status<'py>(
    apps: Vec<Bound<'py, PyAny>>,
    updated: &Bound<'py, PyAny>,
    since: &Bound<'py, PyAny>,
) -> PyResult<AppleStatus<'py>> {
    let parse = since.getattr("fromisoformat")?;
    // The browser compares the serialized map against /api/status, including key order.
    let statuses = PyDict::new(since.py());
    let mut fresh = HashSet::new();
    let mut active = 0;
    let mut errors = 0;
    let mut checkable = false;
    for app in apps {
        let id = app.getattr("app_id")?.extract::<i64>()?;
        let status = app.getattr("status")?.extract::<String>()?;
        let current = app.getattr("current")?;
        if (!app.getattr("previous")?.is_none() || updated.contains(id)?)
            && !current.is_none()
            && parse
                .call1((current.get_item("downloaded_at")?,))?
                .ge(since)?
        {
            fresh.insert(id);
        }
        checkable |= !current.is_none() && matches!(status.as_str(), "ok" | "error");
        active += matches!(status.as_str(), "queued" | "downloading") as usize;
        errors += (matches!(status.as_str(), "error" | "nolicense")
            || app.getattr("check_result")?.eq("error")?) as usize;
        statuses.set_item(id.to_string(), status)?;
    }
    let counts = HashMap::from([
        ("recent", fresh.len()),
        ("errors", errors),
        ("active", active),
    ]);
    Ok((statuses, fresh, counts, checkable))
}

#[pyfunction]
fn blocked_rows<'py>(
    catalog: Vec<Bound<'py, PyAny>>,
    purchases: &Bound<'py, PyDict>,
    missing: &Bound<'py, PyAny>,
    failed: &Bound<'py, PyAny>,
    published: &Bound<'py, PyDict>,
    deferred: &Bound<'py, PyDict>,
) -> PyResult<Vec<Bound<'py, PyDict>>> {
    let mut items = Vec::with_capacity(catalog.len());
    for entry in catalog {
        let id = entry.get_item("id")?;
        let row = purchases.get_item(&id)?;
        let name = entry.get_item("name")?;
        let output = PyDict::new(entry.py());
        let status = if missing.contains(&id)? {
            "missing"
        } else if let Some(ref r) = row
            && !r.get_item("source")?.eq("manual")?
        {
            "owned"
        } else if failed.contains(&id)? {
            "failed"
        } else {
            "unknown"
        };
        output.set_item("id", &id)?;
        output.set_item("status", status)?;
        output.set_item("published", published.contains(&id)?)?;
        output.set_item("catalog_name", &name)?;
        output.set_item("deferred", deferred.call_method1("get", (&id, ""))?)?;
        let aliases = entry
            .call_method1("get", ("aliases", Vec::<String>::new()))?
            .extract::<Vec<String>>()?;
        output.set_item("aliases", aliases.join(" "))?;
        if let Some(r) = row {
            output.set_item(
                "name",
                if r.get_item("bundle_id")?.is_truthy()? {
                    r.get_item("name")?
                } else {
                    name
                },
            )?;
            output.set_item("version", r.get_item("version")?)?;
            output.set_item("version_at", r.get_item("version_at")?)?;
        } else {
            output.set_item("name", name)?;
            output.set_item("version", "")?;
            output.set_item("version_at", "")?;
        }
        items.push(output);
    }
    Ok(items)
}

#[pyfunction]
fn publish_batch<'py>(
    c: &Bound<'py, PyAny>,
    store: &Bound<'py, PyAny>,
    aid: i64,
    wanted: &Bound<'py, PyAny>,
    confirmed: bool,
    now: &Bound<'py, PyAny>,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let mut rows = Vec::new();
    for row in store.call_method1("list_purchases", (c, aid))?.try_iter()? {
        let row = row?;
        if wanted.contains(row.get_item("app_id")?)? && !row.get_item("published")?.is_truthy()? {
            rows.push(row);
        }
    }
    if confirmed {
        for row in &rows {
            store.call_method1("publish", (c, aid, row.get_item("app_id")?, now.call0()?))?;
        }
    }
    Ok(rows)
}

type Registration = (&'static str, i64, i64, Option<Py<PyAny>>);

#[pyfunction]
fn register_apple(
    c: &Bound<'_, PyAny>,
    people: &Bound<'_, PyAny>,
    intent: &Bound<'_, PyAny>,
    info: &Bound<'_, PyAny>,
    signed: &Bound<'_, PyAny>,
    name: &str,
    now: &str,
) -> PyResult<Registration> {
    let invite = intent.getattr("invite_id")?;
    let owner = intent.getattr("owner")?.is_truthy()?;
    if !invite.is_none()
        && !people
            .call_method1("invite_active", (c, &invite))?
            .is_truthy()?
    {
        return Ok(("expired", 0, 0, None));
    }
    if owner && people.call_method1("owner_exists", (c,))?.is_truthy()? {
        return Ok(("taken", 0, 0, None));
    }
    let adder = intent.getattr("user_id")?;
    let mut person = None;
    if !adder.is_none() {
        for user in signed.call0()?.try_iter()? {
            let item = user?.get_item(0)?;
            if item.getattr("id")?.eq(&adder)? {
                person = Some(item.unbind());
                break;
            }
        }
        if person.is_none() {
            return Ok(("signed_out", 0, 0, None));
        }
    }
    let role = people.getattr(if owner { "OWNER" } else { "MEMBER" })?;
    let uid = people
        .call_method1("create_user", (c, name, role, invite, now))?
        .extract::<i64>()?;
    let kwargs = PyDict::new(c.py());
    kwargs.set_item("session", "none")?;
    let aid = people
        .call_method(
            "create_account",
            (
                c,
                uid,
                intent.getattr("email")?,
                info,
                intent.getattr("device_mac")?,
                now,
            ),
            Some(&kwargs),
        )?
        .extract::<i64>()?;
    Ok(("ok", aid, uid, person))
}

#[pyfunction]
fn register_google(
    c: &Bound<'_, PyAny>,
    people: &Bound<'_, PyAny>,
    claims: &Bound<'_, PyAny>,
    now: &str,
    adder: Option<i64>,
    callbacks: (Bound<'_, PyAny>, Bound<'_, PyAny>),
    cookie: &str,
) -> PyResult<(Option<i64>, String)> {
    let (signed, label_for) = callbacks;
    let mut origin = None;
    if let Some(id) = adder {
        for pair in signed.call0()?.try_iter()? {
            let item = pair?.get_item(0)?;
            if item.getattr("id")?.eq(id)? {
                origin = Some(item);
                break;
            }
        }
    }
    let (invite, how) = if let Some(user) = origin {
        let label = label_for.call1((c, user))?;
        (
            None,
            format!("добавлен из панели участника {}", label.str()?),
        )
    } else {
        let entry = people.call_method1("active_invite", (c, cookie))?;
        if entry.is_none() {
            let reason = if adder.is_some() {
                "signed_out"
            } else if cookie.is_empty() {
                "unknown"
            } else {
                "expired"
            };
            return Ok((None, reason.into()));
        }
        (
            Some(entry.get_item("id")?),
            format!("приглашение «{}»", entry.get_item("label")?.str()?),
        )
    };
    let email = claims.getattr("email")?;
    let name = claims.getattr("name")?;
    let display = if name.is_truthy()? { &name } else { &email };
    let uid = people
        .call_method1(
            "create_user",
            (c, display, people.getattr("MEMBER")?, invite, now),
        )?
        .extract::<i64>()?;
    people.call_method1(
        "create_google",
        (c, uid, claims.getattr("sub")?, email, name, now),
    )?;
    Ok((Some(uid), how))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(apple_status, m)?)?;
    m.add_function(wrap_pyfunction!(blocked_rows, m)?)?;
    m.add_function(wrap_pyfunction!(publish_batch, m)?)?;
    m.add_function(wrap_pyfunction!(register_apple, m)?)?;
    m.add_function(wrap_pyfunction!(register_google, m)?)?;
    Ok(())
}
