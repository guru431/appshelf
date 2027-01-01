//! Protocol framing for the existing vetted HTTPS transport. Socket creation,
//! TLS verification, address checks and deadlines remain owned by net.Http.
use base64::{Engine as _, engine::general_purpose::STANDARD};
use percent_encoding::{NON_ALPHANUMERIC, utf8_percent_encode};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};

#[pyfunction]
fn src_target(path: &str, query: &str) -> String {
    const SAFE: &percent_encoding::AsciiSet = &NON_ALPHANUMERIC
        .remove(b'/')
        .remove(b'%')
        .remove(b':')
        .remove(b'@')
        .remove(b'!')
        .remove(b'?')
        .remove(b'$')
        .remove(b'&')
        .remove(b'\'')
        .remove(b'(')
        .remove(b')')
        .remove(b'*')
        .remove(b'+')
        .remove(b',')
        .remove(b';')
        .remove(b'=')
        .remove(b'-')
        .remove(b'.')
        .remove(b'_')
        .remove(b'~')
        .remove(b'[')
        .remove(b']');
    let mut target = if path.is_empty() {
        "/".to_owned()
    } else {
        utf8_percent_encode(path, SAFE).to_string()
    };
    if !query.is_empty() {
        target.push('?');
        target.push_str(&utf8_percent_encode(query, SAFE).to_string());
    }
    target
}

#[pyfunction]
fn src_redirect<'py>(
    from: (&str, u16),
    to: (&str, u16),
    status: u16,
    method: &str,
    headers: &Bound<'py, PyDict>,
) -> PyResult<(Bound<'py, PyDict>, bool)> {
    let filtered = if from == to {
        headers.clone()
    } else {
        let out = PyDict::new(headers.py());
        for (k, v) in headers {
            let name: String = k.extract()?;
            if !name.eq_ignore_ascii_case("authorization") && !name.eq_ignore_ascii_case("cookie") {
                out.set_item(k, v)?;
            }
        }
        out
    };
    Ok((filtered, matches!(status, 301..=303) && method == "POST"))
}

fn send(sock: &Bound<'_, PyAny>, data: &[u8]) -> PyResult<()> {
    sock.call_method1("sendall", (PyBytes::new(sock.py(), data),))?;
    Ok(())
}
fn recv(sock: &Bound<'_, PyAny>, n: usize) -> PyResult<Vec<u8>> {
    let mut result = Vec::with_capacity(n);
    while result.len() < n {
        let chunk = sock.call_method1("recv", (n - result.len(),))?;
        let bytes = chunk.cast::<PyBytes>()?.as_bytes();
        if bytes.is_empty() {
            return Err(PyValueError::new_err("оборвал соединение"));
        }
        result.extend_from_slice(bytes);
    }
    Ok(result)
}

fn socks(
    sock: &Bound<'_, PyAny>,
    host: &Bound<'_, PyAny>,
    port: u16,
    user: &str,
    password: &str,
) -> PyResult<()> {
    send(
        sock,
        if user.is_empty() {
            b"\x05\x01\x00"
        } else {
            b"\x05\x02\x00\x02"
        },
    )?;
    let greeting = recv(sock, 2)?;
    match greeting.as_slice() {
        [5, 0] => (),
        [5, 2] if !user.is_empty() => {
            let mut auth = vec![1];
            for v in [user, password] {
                auth.push(
                    v.len()
                        .try_into()
                        .map_err(|_| PyValueError::new_err("слишком длинный логин или пароль"))?,
                );
                auth.extend_from_slice(v.as_bytes());
            }
            send(sock, &auth)?;
            if recv(sock, 2)?[1] != 0 {
                return Err(PyValueError::new_err("не принял логин и пароль"));
            }
        }
        _ => return Err(PyValueError::new_err("не принял способ входа")),
    }
    let encoded = host
        .call_method1("encode", ("idna",))
        .map_err(|_| PyValueError::new_err("имя узла не кодируется IDNA"))?;
    let name = encoded.cast::<PyBytes>()?.as_bytes();
    if !(1..=255).contains(&name.len()) {
        return Err(PyValueError::new_err("имя узла слишком длинное или пустое"));
    }
    let mut request = vec![5, 1, 0, 3, name.len() as u8];
    request.extend_from_slice(name);
    request.extend_from_slice(&port.to_be_bytes());
    send(sock, &request)?;
    let header = recv(sock, 4)?;
    if header[0] != 5 || header[1] != 0 {
        return Err(PyValueError::new_err(format!(
            "отказал в соединении (код {})",
            header[1]
        )));
    }
    let addr_len = match header[3] {
        1 => 4,
        4 => 16,
        3 => recv(sock, 1)?[0] as usize,
        _ => return Err(PyValueError::new_err("ответил непонятно")),
    };
    recv(sock, addr_len + 2)?;
    Ok(())
}

#[pyfunction]
fn src_proxy(
    sock: &Bound<'_, PyAny>,
    host: &Bound<'_, PyAny>,
    port: u16,
    user: &str,
    password: &str,
    socks5: bool,
) -> PyResult<()> {
    if socks5 {
        return socks(sock, host, port, user, password);
    }
    let host: String = host.extract()?;
    let auth = if user.is_empty() {
        String::new()
    } else {
        let token = STANDARD.encode(format!("{user}:{password}"));
        format!("Proxy-Authorization: Basic {token}\r\n")
    };
    let request = format!("CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n{auth}\r\n");
    send(sock, request.as_bytes())?;
    // Do not eat the first TLS record along with the last proxy header.
    let mut head = Vec::new();
    while !head.ends_with(b"\r\n\r\n") {
        head.extend(recv(sock, 1)?);
        if head.len() > 16384 {
            return Err(PyValueError::new_err("ответил непонятно"));
        }
    }
    let status = head.split(|b| *b == b'\r').next().unwrap_or_default();
    let mut fields = status
        .split(u8::is_ascii_whitespace)
        .filter(|s| !s.is_empty());
    let protocol = fields.next().unwrap_or_default();
    let code = fields.next().unwrap_or(b"?");
    if !protocol.starts_with(b"HTTP/") || code != b"200" {
        let text: String = code.iter().copied().map(char::from).collect();
        return Err(PyValueError::new_err(format!("ответил {text}")));
    }
    Ok(())
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(src_target, m)?)?;
    m.add_function(wrap_pyfunction!(src_redirect, m)?)?;
    m.add_function(wrap_pyfunction!(src_proxy, m)?)?;
    Ok(())
}
