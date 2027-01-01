use super::*;
use pyo3::exceptions::PyValueError;
use std::fmt::Write;

exports!(
    db_normalize_email,
    db_link_roles,
    db_create_user,
    db_bump_epoch,
    db_delete_user_row,
    db_owner_exists,
    db_has_apple,
    db_is_owner_account,
    db_create_account,
    db_mark_ready,
    db_drop_unready,
    db_move_apple_shelf,
    db_mark_login,
    db_set_expired,
    db_claim_mail,
    db_release_mail,
    db_create_google,
    db_mark_google_login,
    db_set_play,
    db_set_proxy,
    db_hash_token,
    db_create_link,
    db_active_invite,
    db_invite_active,
    db_invite_label,
    db_list_invites,
    db_invite_of,
    db_disable_invite,
    db_delete_invite,
    db_login_link,
    db_device_mac,
);

#[pyfunction]
pub(super) fn db_normalize_email(py: Python<'_>, email: &str) -> PyResult<String> {
    // Login keys already in SQLite must use the installed Python Unicode tables.
    if !email.is_ascii() {
        return email
            .into_pyobject(py)?
            .call_method0("strip")?
            .call_method0("lower")?
            .extract();
    }
    // Match str.strip() for the four ASCII information separators as well.
    Ok(email
        .trim_matches(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))
        .to_ascii_lowercase())
}

#[pyfunction]
fn db_owner_exists(c: &Obj<'_>) -> PyResult<bool> {
    c.exists("SELECT 1 FROM users WHERE role='owner'", ())
}

#[pyfunction]
fn db_create_user(
    c: &Obj<'_>,
    name: &str,
    role: &str,
    invite_id: &Obj<'_>,
    now: &str,
) -> PyResult<i64> {
    c.insert(
        "INSERT INTO users (name, role, invite_id, created_at) VALUES (?, ?, ?, ?)",
        (name, role, invite_id, now),
    )
}

#[pyfunction]
fn db_bump_epoch(c: &Obj<'_>, uid: i64) -> PyResult<()> {
    c.run("UPDATE users SET epoch=epoch+1 WHERE id=?", (uid,))?;
    c.run("DELETE FROM links WHERE user_id=? AND kind='login'", (uid,))?;
    Ok(())
}

#[pyfunction]
fn db_delete_user_row(c: &Obj<'_>, uid: i64) -> PyResult<()> {
    c.run("DELETE FROM users WHERE id=?", (uid,))?;
    Ok(())
}

#[pyfunction]
fn db_has_apple(c: &Obj<'_>, uid: i64) -> PyResult<bool> {
    c.exists("SELECT 1 FROM accounts WHERE user_id=?", (uid,))
}

#[pyfunction]
fn db_is_owner_account(c: &Obj<'_>, uid: i64) -> PyResult<bool> {
    c.exists("SELECT 1 FROM users WHERE id=? AND role='owner'", (uid,))
}

fn info_field(info: &Obj<'_>, name: &str) -> PyResult<String> {
    info.call_method1("get", (name, ""))?.str()?.extract()
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn db_create_account(
    c: &Obj<'_>,
    uid: i64,
    email: &str,
    info: &Obj<'_>,
    device_mac: &str,
    now: &str,
    session: &str,
    shelf: &str,
) -> PyResult<i64> {
    c.insert("INSERT INTO accounts (user_id, email, name, storefront, session, session_since,
                device_mac, last_login_at, created_at, shelf) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
             (uid, db_normalize_email(c.py(), email)?, info_field(info, "name")?, info_field(info, "storefront")?,
              session, now, device_mac, now, now, shelf))
}

#[pyfunction]
fn db_mark_ready(c: &Obj<'_>, aid: i64, now: &str) -> PyResult<bool> {
    c.run(
        "UPDATE accounts SET session='ok', session_since=? WHERE id=? AND session='none'",
        (now, aid),
    )?;
    c.exists("SELECT 1 FROM accounts WHERE id=?", (aid,))
}

#[pyfunction]
fn db_drop_unready(c: &Obj<'_>, aid: i64) -> PyResult<bool> {
    c.changed("DELETE FROM accounts WHERE id=? AND session='none'", (aid,))
}

#[pyfunction]
fn db_move_apple_shelf(c: &Obj<'_>, aid: i64, token: &str, finish: bool) -> PyResult<()> {
    let sql = if finish {
        "UPDATE accounts SET shelf=?, shelf_next='', legacy_pub=0 WHERE id=?"
    } else {
        "UPDATE accounts SET shelf_next=? WHERE id=?"
    };
    c.run(sql, (token, aid))?;
    Ok(())
}

#[pyfunction]
fn db_mark_login(c: &Obj<'_>, aid: i64, info: &Obj<'_>, now: &str) -> PyResult<()> {
    c.run(
        "UPDATE accounts SET name=?, storefront=?, session='ok', session_since=?, last_login_at=?,
            expired_mail_sent='' WHERE id=?",
        (
            info_field(info, "name")?,
            info_field(info, "storefront")?,
            now,
            now,
            aid,
        ),
    )?;
    Ok(())
}

#[pyfunction]
fn db_set_expired(c: &Obj<'_>, aid: i64, now: &str) -> PyResult<()> {
    c.run("UPDATE accounts SET session='expired', session_since=? WHERE id=? AND session != 'expired'", (now, aid))?;
    Ok(())
}

#[pyfunction]
fn db_create_google(
    c: &Obj<'_>,
    uid: i64,
    sub: &str,
    email: &str,
    name: &str,
    now: &str,
) -> PyResult<i64> {
    c.insert(
        "INSERT INTO google_accounts (user_id, sub, email, name, created_at, last_login_at)
              VALUES (?, ?, ?, ?, ?, ?)",
        (uid, sub, email, name, now, now),
    )
}

#[pyfunction]
fn db_mark_google_login(c: &Obj<'_>, gid: i64, email: &str, name: &str, now: &str) -> PyResult<()> {
    c.run(
        "UPDATE google_accounts SET email=?, name=?, last_login_at=? WHERE id=?",
        (email, name, now, gid),
    )?;
    Ok(())
}

#[pyfunction]
fn db_set_play(c: &Obj<'_>, gid: i64, state: &str, now: &str, country: &str) -> PyResult<()> {
    match state {
        "ok" => c.run("UPDATE google_accounts SET play='ok', play_since=?, play_country=?, play_mail_sent=''
                       WHERE id=?", (now, country, gid))?,
        "expired" => c.run("UPDATE google_accounts SET play='expired', play_since=? WHERE id=? AND play='ok'",
                            (now, gid))?,
        _ => c.run("UPDATE google_accounts SET play='none', play_since=?, play_country='', play_mail_sent=''
                    WHERE id=?", (now, gid))?,
    };
    Ok(())
}

#[pyfunction]
fn db_set_proxy(c: &Obj<'_>, gid: i64, name: &str) -> PyResult<()> {
    c.run("UPDATE google_accounts SET proxy=? WHERE id=?", (name, gid))?;
    Ok(())
}

#[pyfunction]
fn db_claim_mail(c: &Obj<'_>, id: i64, now: &str, play: bool) -> PyResult<bool> {
    let sql = if play {
        "UPDATE google_accounts SET play_mail_sent=? WHERE id=? AND play='expired' AND play_mail_sent=''"
    } else {
        "UPDATE accounts SET expired_mail_sent=? WHERE id=? AND session='expired' AND expired_mail_sent=''"
    };
    c.changed(sql, (now, id))
}

#[pyfunction]
fn db_release_mail(c: &Obj<'_>, id: i64, play: bool) -> PyResult<()> {
    let sql = if play {
        "UPDATE google_accounts SET play_mail_sent='' WHERE id=?"
    } else {
        "UPDATE accounts SET expired_mail_sent='' WHERE id=?"
    };
    c.run(sql, (id,))?;
    Ok(())
}

#[pyfunction]
fn db_link_roles(c: &Obj<'_>, a: i64, b: i64, order: Vec<i64>) -> PyResult<Option<(i64, i64)>> {
    if a == b {
        return Ok(None);
    }
    let users = c.all(
        "SELECT id, role, EXISTS(SELECT 1 FROM accounts WHERE user_id=users.id) AS apple
                       FROM users WHERE id IN (?, ?)",
        (a, b),
    )?;
    let [first, second] = users.as_slice() else {
        return Ok(None);
    };
    let (left, right) = if number(first, "id")? == a {
        (first, second)
    } else {
        (second, first)
    };
    role_pair(left, right, &order)
}

pub(super) fn role_pair(
    left: &Obj<'_>,
    right: &Obj<'_>,
    order: &[i64],
) -> PyResult<Option<(i64, i64)>> {
    let (a, b) = (number(left, "id")?, number(right, "id")?);
    if a == b {
        return Ok(None);
    }
    // An Apple identity cannot move between users, even to the owner.
    let first_keeps = match (flag(left, "apple")?, flag(right, "apple")?) {
        (true, true) => return Ok(None),
        (true, false) => true,
        (false, true) => false,
        (false, false) => {
            let owners = (
                text(left, "role")? == "owner",
                text(right, "role")? == "owner",
            );
            if owners.0 != owners.1 {
                owners.0
            } else {
                let position = |uid| {
                    order
                        .iter()
                        .position(|&x| x == uid)
                        .ok_or_else(|| PyValueError::new_err(format!("{uid} is not in list")))
                };
                position(a)? < position(b)?
            }
        }
    };
    Ok(Some(if first_keeps { (a, b) } else { (b, a) }))
}

#[pyfunction]
fn db_hash_token(token: &str) -> String {
    digest(token)
}

#[pyfunction]
fn db_create_link(
    c: &Obj<'_>,
    kind: &str,
    token: &str,
    label: &str,
    user_id: &Obj<'_>,
    now: &str,
    expires: &str,
) -> PyResult<()> {
    c.run("INSERT INTO links (kind, token_hash, label, user_id, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
          (kind, digest(token), label, user_id, now, expires))?;
    Ok(())
}

#[pyfunction]
fn db_active_invite<'py>(c: &Obj<'py>, token: &str) -> PyResult<Obj<'py>> {
    if token.is_empty() {
        return Ok(c.py().None().into_bound(c.py()));
    }
    c.one(
        "SELECT * FROM links WHERE token_hash=? AND kind='invite' AND disabled_at=''",
        (digest(token),),
    )
}

#[pyfunction]
fn db_invite_active(c: &Obj<'_>, id: i64) -> PyResult<bool> {
    c.exists(
        "SELECT 1 FROM links WHERE id=? AND kind='invite' AND disabled_at=''",
        (id,),
    )
}

#[pyfunction]
fn db_invite_label(c: &Obj<'_>, id: i64) -> PyResult<String> {
    let row = c.one("SELECT label FROM links WHERE id=?", (id,))?;
    if row.is_none() {
        Ok(String::new())
    } else {
        text(&row, "label")
    }
}

#[pyfunction]
fn db_list_invites<'py>(c: &Obj<'py>) -> PyResult<Vec<Obj<'py>>> {
    c.all(
        "SELECT l.*, (SELECT COUNT(*) FROM users u WHERE u.invite_id=l.id) AS joined
           FROM links l WHERE l.kind='invite' ORDER BY l.id DESC",
        (),
    )
}

#[pyfunction]
fn db_invite_of<'py>(c: &Obj<'py>, uid: i64) -> PyResult<Obj<'py>> {
    c.one(
        "SELECT l.*, (SELECT COUNT(*) FROM users x WHERE x.invite_id=l.id) AS joined
           FROM users u JOIN links l ON l.id=u.invite_id WHERE u.id=? AND l.kind='invite'",
        (uid,),
    )
}

#[pyfunction]
fn db_disable_invite(c: &Obj<'_>, id: i64, now: &str) -> PyResult<()> {
    c.run(
        "UPDATE links SET disabled_at=? WHERE id=? AND kind='invite' AND disabled_at=''",
        (now, id),
    )?;
    Ok(())
}

#[pyfunction]
fn db_delete_invite(c: &Obj<'_>, id: i64) -> PyResult<()> {
    c.run("UPDATE users SET invite_id=NULL WHERE invite_id=?", (id,))?;
    c.run("DELETE FROM links WHERE id=? AND kind='invite'", (id,))?;
    Ok(())
}

#[pyfunction]
fn db_login_link(c: &Obj<'_>, token: &str, now: &str, consume: bool) -> PyResult<Option<i64>> {
    if token.is_empty() {
        return Ok(None);
    }
    let row = c.one("SELECT id, user_id FROM links WHERE token_hash=? AND kind='login' AND used_at='' AND expires_at>?",
                    (digest(token), now))?;
    if row.is_none() {
        return Ok(None);
    }
    if consume {
        c.run(
            "UPDATE links SET used_at=? WHERE id=?",
            (now, number(&row, "id")?),
        )?;
    }
    row.get_item("user_id")?.extract()
}

#[pyfunction]
fn db_device_mac(raw: &[u8], prefixes: Vec<String>) -> PyResult<String> {
    let (&index, tail) = raw
        .split_first()
        .ok_or_else(|| PyValueError::new_err("empty device identifier"))?;
    if prefixes.is_empty() {
        return Err(PyValueError::new_err("no device prefixes"));
    }
    let mut mac = prefixes[usize::from(index) % prefixes.len()].clone();
    for byte in tail {
        let _ = write!(mac, ":{byte:02X}");
    }
    Ok(mac)
}
