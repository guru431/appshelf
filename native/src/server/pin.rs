use pyo3::prelude::*;
use subtle::ConstantTimeEq;

type Attempt = (&'static str, i64, String, bool);

struct Window<'py> {
    key: String,
    now: Bound<'py, PyAny>,
    period: Bound<'py, PyAny>,
    limit: i64,
    count: i64,
    first: String,
    blocked: String,
}

impl<'py> Window<'py> {
    fn load(
        c: &Bound<'py, PyAny>,
        key: &str,
        t: &Bound<'py, PyAny>,
        period: &Bound<'py, PyAny>,
        limit: i64,
    ) -> PyResult<Self> {
        let row = c
            .call_method1(
                "execute",
                (
                    "SELECT first_at, count, blocked_until FROM pin_attempts WHERE key=?",
                    (key,),
                ),
            )?
            .call_method0("fetchone")?;
        let mut window = Self {
            key: key.to_owned(),
            now: t.clone(),
            period: period.clone(),
            limit,
            count: 0,
            first: t.call_method0("isoformat")?.extract()?,
            blocked: String::new(),
        };
        if !row.is_none() {
            let parse = t.getattr("fromisoformat")?;
            let until = row.get_item("blocked_until")?;
            if until.is_truthy()? && t.lt(parse.call1((&until,))?)? {
                window.blocked = until.extract()?;
            }
            let start = row.get_item("first_at")?;
            if t.lt(parse.call1((&start,))?.add(period)?)? {
                window.count = row.get_item("count")?.extract()?;
                window.first = start.extract()?;
            }
        }
        Ok(window)
    }

    fn fail(&mut self, c: &Bound<'_, PyAny>) -> PyResult<()> {
        self.count += 1;
        if self.count >= self.limit {
            self.blocked = self
                .now
                .add(&self.period)?
                .call_method0("isoformat")?
                .extract()?;
        }
        c.call_method1("execute",("INSERT INTO pin_attempts (key,count,first_at,blocked_until) VALUES (?,?,?,?) \
            ON CONFLICT(key) DO UPDATE SET count=excluded.count, first_at=excluded.first_at, blocked_until=excluded.blocked_until",
            (&self.key,self.count,&self.first,&self.blocked)))?;
        Ok(())
    }
}

#[pyfunction]
fn valid_pin(pin: &str) -> bool {
    pin.len() == 6 && pin.bytes().all(|b| b.is_ascii_digit())
}

#[pyfunction]
fn pin_attempt<'py>(
    c: &Bound<'py, PyAny>,
    key: &str,
    pin: &str,
    t: &Bound<'py, PyAny>,
    local: (i64, Bound<'py, PyAny>),
    global: (i64, Bound<'py, PyAny>),
    hash: &Bound<'py, PyAny>,
) -> PyResult<Attempt> {
    let now = t.call_method0("isoformat")?;
    let cutoff = t.sub(&local.1)?.call_method0("isoformat")?;
    c.call_method1(
        "execute",
        (
            "DELETE FROM pin_attempts WHERE key != 'all' AND blocked_until <= ? AND first_at <= ?",
            (now, cutoff),
        ),
    )?;
    let mut total = Window::load(c, "all", t, &global.1, global.0)?;
    if !total.blocked.is_empty() {
        return Ok(("closed", 0, total.blocked, false));
    }
    let mut address = Window::load(c, key, t, &local.1, local.0)?;
    if !address.blocked.is_empty() {
        return Ok(("ip_blocked", 0, address.blocked, false));
    }
    if !valid_pin(pin) {
        return Ok((
            "format",
            address.limit - address.count,
            String::new(),
            false,
        ));
    }
    let state = |key: &str| -> PyResult<String> {
        let row = c
            .call_method1("execute", ("SELECT value FROM state WHERE key=?", (key,)))?
            .call_method0("fetchone")?;
        if row.is_none() {
            Ok(String::new())
        } else {
            row.get_item(0)?.extract()
        }
    };
    let stored = state("pub_pin_hash")?;
    if stored.is_empty() {
        return Ok(("closed", 0, String::new(), false));
    }
    // hashlib uses OpenSSL's PBKDF2 and releases the interpreter while deriving the digest.
    let candidate = hash
        .call1((pin, state("pub_pin_salt")?))?
        .extract::<String>()?;
    if bool::from(candidate.as_bytes().ct_eq(stored.as_bytes())) {
        c.call_method1("execute", ("DELETE FROM pin_attempts WHERE key=?", (key,)))?;
        return Ok(("ok", address.limit, String::new(), false));
    }
    address.fail(c)?;
    total.fail(c)?;
    if !total.blocked.is_empty() {
        Ok(("closed", 0, total.blocked, true))
    } else if !address.blocked.is_empty() {
        Ok(("ip_blocked", 0, address.blocked, false))
    } else {
        Ok(("wrong", address.limit - address.count, String::new(), false))
    }
}

#[pyfunction]
fn pin_setting(
    c: &Bound<'_, PyAny>,
    store: &Bound<'_, PyAny>,
    salt: &str,
    digest: &str,
    now: &str,
    mail: &str,
) -> PyResult<()> {
    let key = "pub_pin_epoch";
    let old = store
        .call_method1("get_state", (c, key))?
        .extract::<String>()?;
    let epoch = if old.is_empty() {
        0
    } else {
        old.parse::<u64>()
            .map_err(|_| pyo3::exceptions::PyValueError::new_err("Invalid PIN epoch"))?
    };
    let next = epoch
        .checked_add(1)
        .ok_or_else(|| pyo3::exceptions::PyOverflowError::new_err("PIN epoch"))?
        .to_string();
    for (name, value) in [
        ("pub_pin_salt", salt),
        ("pub_pin_hash", digest),
        (key, &next),
        ("pub_pin_set_at", now),
        (mail, ""),
    ] {
        store.call_method1("set_state", (c, name, value))?;
    }
    c.call_method1("execute", ("DELETE FROM pin_attempts",))?;
    Ok(())
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(valid_pin, m)?)?;
    m.add_function(wrap_pyfunction!(pin_attempt, m)?)?;
    m.add_function(wrap_pyfunction!(pin_setting, m)?)?;
    Ok(())
}
