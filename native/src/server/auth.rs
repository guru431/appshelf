use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD as B64};
use hmac::{Hmac, Mac};
use pyo3::{exceptions::PyValueError, prelude::*};
use serde::Deserialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet, VecDeque};
use std::net::{IpAddr, Ipv6Addr};
use subtle::ConstantTimeEq;

fn same(a: &str, b: &str) -> bool {
    a.as_bytes().ct_eq(b.as_bytes()).into()
}

#[pyfunction]
fn mac(key: &[u8], message: &str) -> String {
    let mut tag = Hmac::<Sha256>::new_from_slice(key).expect("HMAC accepts any key length");
    tag.update(message.as_bytes());
    format!("{:x}", tag.finalize().into_bytes())
}

#[pyfunction]
fn auth_entry(key: &[u8], uid: i64, epoch: i64, expires: i64) -> String {
    let sig = mac(key, &format!("{uid}\0{epoch}\0{expires}"));
    format!("{uid}:{epoch}:{expires}:{sig}")
}

fn check_entry(key: &[u8], text: &str, now: i64) -> Option<(i64, i64)> {
    let mut fields = text.split(':');
    let uid = fields.next()?.trim().parse::<i64>().ok()?;
    let epoch = fields.next()?.trim().parse::<i64>().ok()?;
    let expires = fields.next()?.trim().parse::<i64>().ok()?;
    let sig = fields.next()?;
    if fields.next().is_some() || expires < now {
        return None;
    }
    same(sig, &mac(key, &format!("{uid}\0{epoch}\0{expires}"))).then_some((uid, epoch))
}

#[pyfunction]
fn signed_users<'py>(
    key: &[u8],
    value: &str,
    now: i64,
    get_user: &Bound<'py, PyAny>,
) -> PyResult<Vec<(Bound<'py, PyAny>, String)>> {
    let mut seen = HashSet::new();
    let mut users = Vec::new();
    for entry in value.split('|') {
        if let Some((uid, epoch)) = check_entry(key, entry, now) {
            let user = get_user.call1((uid,))?;
            if !user.is_none()
                && user.getattr("epoch")?.extract::<i64>()? == epoch
                && seen.insert(user.getattr("id")?.extract::<i64>()?)
            {
                users.push((user, entry.to_owned()));
            }
        }
    }
    Ok(users)
}

#[pyfunction]
fn edit_session(
    signed: Vec<(Bound<'_, PyAny>, String)>,
    uid: i64,
    fresh: Option<String>,
) -> PyResult<String> {
    let mut entries = Vec::with_capacity(signed.len() + 1);
    let mut replacement = fresh;
    for (user, value) in signed {
        if user.getattr("id")?.extract::<i64>()? == uid {
            entries.extend(replacement.take());
        } else {
            entries.push(value);
        }
    }
    entries.extend(replacement);
    Ok(entries.join("|"))
}

#[pyfunction]
fn guest_cookie(key: &[u8], epoch: i64, expires: i64) -> String {
    let tag = mac(key, &format!("pub\0{epoch}\0{expires}"));
    format!("{epoch}:{expires}:{tag}")
}

#[pyfunction]
fn guest_ok(key: &[u8], value: &str, epoch: i64, now: f64) -> bool {
    let mut parts = value.split(':');
    let (Some(e), Some(until), Some(tag), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return false;
    };
    if e.len() > 9
        || until.len() > 12
        || !e.bytes().chain(until.bytes()).all(|b| b.is_ascii_digit())
    {
        return false;
    }
    let Ok(expires) = until.parse::<i64>() else {
        return false;
    };
    e.parse::<i64>() == Ok(epoch)
        && now < expires as f64
        && same(tag, &mac(key, &format!("pub\0{epoch}\0{expires}")))
}

#[pyfunction]
fn client_key(forwarded: Option<&str>, peer: Option<&str>) -> String {
    let raw = forwarded
        .and_then(|s| s.rsplit(',').next())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .or_else(|| peer.filter(|s| !s.is_empty()))
        .unwrap_or("local");
    match raw.split('%').next().unwrap_or("").parse::<IpAddr>() {
        Ok(IpAddr::V4(a)) => format!("ip:{a}"),
        Ok(IpAddr::V6(a)) => match a.to_ipv4_mapped() {
            Some(ip) => format!("ip:{ip}"),
            None => format!(
                "ip:{}/64",
                Ipv6Addr::from(u128::from(a) & (u128::MAX << 64))
            ),
        },
        Err(_) => format!("ip:{}", raw.chars().take(64).collect::<String>()),
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Flow {
    state: String,
    nonce: String,
    verifier: String,
    next: String,
    add_uid: Option<i64>,
    expires: i64,
}

#[pyfunction]
fn google_cookie(key: &[u8], json: &[u8]) -> String {
    let payload = B64.encode(json);
    let sig = mac(key, &format!("google\0{payload}"));
    format!("{payload}.{sig}")
}

type GoogleFlow = (String, String, String, String, Option<i64>, i64);

#[pyfunction]
fn google_flow(key: &[u8], value: &str, now: i64) -> Option<GoogleFlow> {
    let (payload, sig) = value.split_once('.')?;
    if !same(sig, &mac(key, &format!("google\0{payload}"))) {
        return None;
    }
    let flow: Flow = serde_json::from_slice(&B64.decode(payload).ok()?).ok()?;
    (now < flow.expires).then_some((
        flow.state,
        flow.nonce,
        flow.verifier,
        flow.next,
        flow.add_uid,
        flow.expires,
    ))
}

#[pyfunction]
fn google_auth_url(
    base: &str,
    client: &str,
    redirect: &str,
    state: &str,
    nonce: &str,
    verifier: &str,
) -> String {
    let challenge = B64.encode(Sha256::digest(verifier.as_bytes()));
    let query = url::form_urlencoded::Serializer::new(String::new())
        .extend_pairs([
            ("client_id", client),
            ("redirect_uri", redirect),
            ("response_type", "code"),
            ("scope", "openid email profile"),
            ("prompt", "select_account"),
            ("state", state),
            ("nonce", nonce),
            ("code_challenge", &challenge),
            ("code_challenge_method", "S256"),
        ])
        .finish();
    format!("{base}?{query}")
}

#[pyfunction]
fn google_claims(
    token: &str,
    client: &str,
    nonce: &str,
    now: i64,
) -> PyResult<(String, String, String)> {
    let mut parts = token.split('.');
    let (Some(_), Some(payload), Some(_), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return Err(PyValueError::new_err("id_token — не JWT"));
    };
    let p: Value = B64
        .decode(payload.trim_end_matches('='))
        .ok()
        .and_then(|b| serde_json::from_slice(&b).ok())
        .filter(Value::is_object)
        .ok_or_else(|| PyValueError::new_err("id_token не разбирается"))?;
    let sub = p["sub"].as_str().unwrap_or_default();
    let email = p["email"].as_str().unwrap_or_default();
    let checks = [
        (
            matches!(
                p["iss"].as_str(),
                Some("https://accounts.google.com" | "accounts.google.com")
            ),
            "чужой издатель",
        ),
        (p["aud"].as_str() == Some(client), "чужая аудитория"),
        (p["exp"].as_f64().is_some_and(|t| t > now as f64), "истёк"),
        (
            p["nonce"].as_str().is_some_and(|v| same(v, nonce)),
            "не тот nonce",
        ),
        (p["email_verified"] == true, "адрес не подтверждён Google"),
        ((1..=255).contains(&sub.chars().count()), "нет sub"),
        ((1..=320).contains(&email.chars().count()), "нет адреса"),
    ];
    for (ok, why) in checks {
        if !ok {
            return Err(PyValueError::new_err(format!("id_token: {why}")));
        }
    }
    Ok((
        sub.to_owned(),
        email.to_owned(),
        p["name"]
            .as_str()
            .unwrap_or("")
            .trim()
            .chars()
            .take(200)
            .collect(),
    ))
}

#[pyclass]
struct LoginAttempts {
    failures: VecDeque<f64>,
    #[pyo3(get)]
    emails: HashMap<String, Vec<f64>>,
}

#[pymethods]
impl LoginAttempts {
    #[new]
    fn new() -> Self {
        Self {
            failures: VecDeque::new(),
            emails: HashMap::new(),
        }
    }

    #[getter]
    fn failures(&self) -> Vec<f64> {
        self.failures.iter().copied().collect()
    }

    fn fail(&mut self, now: f64) {
        self.failures.push_back(now);
    }

    fn blocked(&mut self, now: f64, window: f64, limit: usize) -> bool {
        while self
            .failures
            .front()
            .is_some_and(|first| now - first > window)
        {
            self.failures.pop_front();
        }
        self.failures.len() >= limit
    }

    fn email_fail(&mut self, email: String, now: f64, window: f64) {
        self.emails
            .retain(|_, v| v.last().is_some_and(|last| now - last < window));
        self.emails.entry(email).or_default().push(now);
    }

    fn email_wait(&mut self, email: &str, now: f64, window: f64, limit: usize) -> f64 {
        let Some(times) = self.emails.get_mut(email) else {
            return 0.0;
        };
        times.retain(|x| now - x < window);
        if times.is_empty() {
            self.emails.remove(email);
        } else if times.len() >= limit {
            return window - (now - times[0]);
        }
        0.0
    }
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<LoginAttempts>()?;
    m.add_function(wrap_pyfunction!(mac, m)?)?;
    m.add_function(wrap_pyfunction!(auth_entry, m)?)?;
    m.add_function(wrap_pyfunction!(signed_users, m)?)?;
    m.add_function(wrap_pyfunction!(edit_session, m)?)?;
    m.add_function(wrap_pyfunction!(guest_cookie, m)?)?;
    m.add_function(wrap_pyfunction!(guest_ok, m)?)?;
    m.add_function(wrap_pyfunction!(client_key, m)?)?;
    m.add_function(wrap_pyfunction!(google_cookie, m)?)?;
    m.add_function(wrap_pyfunction!(google_flow, m)?)?;
    m.add_function(wrap_pyfunction!(google_auth_url, m)?)?;
    m.add_function(wrap_pyfunction!(google_claims, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn expiry_boundaries() {
        let key = b"demo";
        let entry = auth_entry(key, 1, 2, 10);
        assert_eq!(check_entry(key, &entry, 10), Some((1, 2)));
        assert_eq!(check_entry(key, &entry, 11), None);
        let guest = guest_cookie(key, 1, 10);
        assert!(guest_ok(key, &guest, 1, 9.999));
        assert!(!guest_ok(key, &guest, 1, 10.0));
        assert!(!guest_ok(key, &guest, 2, 9.999));
    }
}
