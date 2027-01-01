//! Account-page read models. Mutations still re-check the live rows under
//! the server's transaction and file locks, even after a successful preview.
use super::records::Record;
use super::*;
use std::collections::HashMap;

exports!(
    db_owner_here,
    db_find_signed,
    db_last_owner_apple,
    db_created_link,
    db_admin_people,
    db_admin_review,
    db_account_groups,
    db_play_proxy,
    db_google_unchanged
);

type Data<'py> = Bound<'py, PyDict>;
type Groups<'py> = Vec<Data<'py>>;

fn attr_id(obj: &Obj<'_>, name: &str) -> PyResult<i64> {
    obj.getattr(name)?.extract()
}

#[pyfunction]
fn db_owner_here(users: &Obj<'_>, uid: &Obj<'_>) -> PyResult<bool> {
    for user in users.try_iter()? {
        let user = user?;
        if (uid.is_none() || user.getattr("id")?.eq(uid)?) && user.getattr("role")?.eq("owner")? {
            return Ok(true);
        }
    }
    Ok(false)
}

#[pyfunction]
fn db_find_signed<'py>(items: &Obj<'py>, id: &Obj<'py>) -> PyResult<Option<Obj<'py>>> {
    for item in items.try_iter()? {
        let item = item?;
        if item.getattr("id")?.eq(id)? {
            return Ok(Some(item));
        }
    }
    Ok(None)
}

#[pyfunction]
fn db_last_owner_apple(users: &Obj<'_>, accounts: &Obj<'_>, uid: &Obj<'_>) -> PyResult<bool> {
    if !db_owner_here(users, uid)? {
        return Ok(false);
    }
    let mut count = 0;
    for account in accounts.try_iter()? {
        if account?.getattr("user_id")?.eq(uid)? {
            count += 1;
        }
    }
    Ok(count == 1)
}

#[pyfunction]
fn db_created_link(py: Python<'_>, base: &str, cookie: &str) -> PyResult<String> {
    let Some((prefix, token)) = cookie.split_once(':') else {
        return Ok(String::new());
    };
    if !matches!(prefix, "join" | "l") || token.is_empty() {
        return Ok(String::new());
    }
    let rest = token.replace(['_', '-'], "");
    if !rest.is_empty()
        && !rest
            .into_pyobject(py)?
            .call_method0("isalnum")?
            .is_truthy()?
    {
        return Ok(String::new());
    }
    Ok(format!("{base}/{prefix}/{token}"))
}

fn google_groups<'py>(
    c: &Obj<'py>,
    users: Option<&[i64]>,
) -> PyResult<HashMap<i64, Vec<Obj<'py>>>> {
    let rows = if let Some(ids) = users {
        let marks = vec!["?"; ids.len()].join(",");
        c.all(
            &format!("SELECT * FROM google_accounts WHERE user_id IN ({marks}) ORDER BY id"),
            ids,
        )?
    } else {
        c.all("SELECT * FROM google_accounts ORDER BY id", ())?
    };
    let mut groups = HashMap::<i64, Vec<Obj<'py>>>::new();
    for account in Record::Google.project(rows)? {
        groups
            .entry(attr_id(&account, "user_id")?)
            .or_default()
            .push(account);
    }
    Ok(groups)
}

#[pyfunction]
fn db_admin_people<'py>(c: &Obj<'py>) -> PyResult<(Groups<'py>, i64)> {
    let mut android = HashMap::<Option<i64>, i64>::new();
    let mut sizes = HashMap::new();
    for row in c.all(
        "SELECT s.user_id, SUM(v.size) AS size FROM android_shelves s
                      JOIN android_versions v ON v.shelf_id=s.id GROUP BY s.user_id",
        (),
    )? {
        android.insert(row.get_item("user_id")?.extract()?, number(&row, "size")?);
    }
    for row in c.all(
        "SELECT account_id,SUM(size) AS size FROM versions GROUP BY account_id",
        (),
    )? {
        sizes.insert(number(&row, "account_id")?, number(&row, "size")?);
    }
    let mut groups = HashMap::<i64, Groups<'py>>::new();
    for account in records::db_all_accounts(c)? {
        let row = PyDict::new(c.py());
        row.set_item(
            "size",
            sizes.get(&attr_id(&account, "id")?).copied().unwrap_or(0),
        )?;
        row.set_item("a", &account)?;
        groups
            .entry(attr_id(&account, "user_id")?)
            .or_default()
            .push(row);
    }
    let mut google = google_groups(c, None)?;
    let mut people = Vec::new();
    for user in records::db_list_users(c)? {
        let uid = attr_id(&user, "id")?;
        let person = PyDict::new(c.py());
        person.set_item("user", user)?;
        person.set_item("accounts", groups.remove(&uid).unwrap_or_default())?;
        person.set_item(
            "android_size",
            android.get(&Some(uid)).copied().unwrap_or(0),
        )?;
        person.set_item("google", google.remove(&uid).unwrap_or_default())?;
        people.push(person);
    }
    Ok((people, android.get(&None).copied().unwrap_or(0)))
}

#[pyfunction]
fn db_admin_review<'py>(
    c: &Obj<'py>,
    uid: i64,
    invite: &Obj<'py>,
) -> PyResult<(String, Option<Data<'py>>)> {
    let mut emails = Vec::new();
    for row in c.all(
        "SELECT email FROM accounts WHERE user_id=? ORDER BY id",
        (uid,),
    )? {
        emails.push(text(&row, "email")?);
    }
    for row in c.all(
        "SELECT email FROM google_accounts WHERE user_id=? ORDER BY id",
        (uid,),
    )? {
        emails.push(format!("Google {}", text(&row, "email")?));
    }
    let option = if invite.is_none() || flag(invite, "disabled_at")? {
        None
    } else {
        let count = number(invite, "joined")? - 1;
        let mut message = format!(
            "Отключить приглашение «{}» — по нему можно зарегистрироваться снова",
            text(invite, "label")?
        );
        if count != 0 {
            message.push_str(&format!(
                " (им пришли ещё {count}: для новых участников создайте другое)"
            ));
        }
        let data = PyDict::new(c.py());
        data.set_item("name", "disable_invite")?;
        data.set_item("checked", count == 0)?;
        data.set_item("text", message)?;
        Some(data)
    };
    Ok((emails.join(", "), option))
}

fn link_options<'py>(
    c: &Obj<'py>,
    users: &[Obj<'py>],
    ids: &[i64],
    label: &Obj<'py>,
) -> PyResult<Groups<'py>> {
    if ids.len() < 2 {
        return Ok(Vec::new());
    }
    let marks = vec!["?"; ids.len()].join(",");
    let mut rows = HashMap::new();
    for row in c.all(
        &format!(
            "SELECT id, role, EXISTS(SELECT 1 FROM accounts WHERE user_id=users.id) AS apple
                              FROM users WHERE id IN ({marks})"
        ),
        ids,
    )? {
        rows.insert(number(&row, "id")?, row);
    }
    let mut labels = HashMap::new();
    let mut options = Vec::new();
    for (i, a) in ids.iter().enumerate() {
        let Some(left) = rows.get(a) else {
            continue;
        };
        for b in &ids[i + 1..] {
            let Some(right) = rows.get(b) else {
                continue;
            };
            let Some((keep, gone)) = people::role_pair(left, right, ids)? else {
                continue;
            };
            if labels.is_empty() {
                for (id, user) in ids.iter().zip(users) {
                    labels.insert(*id, label.call1((c, user))?);
                }
            }
            let option = PyDict::new(c.py());
            option.set_item("keep", keep)?;
            option.set_item("gone", gone)?;
            option.set_item("keep_label", &labels[&keep])?;
            option.set_item("gone_label", &labels[&gone])?;
            options.push(option);
        }
    }
    Ok(options)
}

#[pyfunction]
fn db_account_groups<'py>(
    c: &Obj<'py>,
    users: Vec<Obj<'py>>,
    accounts: Vec<Obj<'py>>,
    relogin: &Obj<'py>,
    label: &Obj<'py>,
) -> PyResult<(Groups<'py>, Groups<'py>)> {
    let ids = users
        .iter()
        .map(|u| attr_id(u, "id"))
        .collect::<PyResult<Vec<_>>>()?;
    let mut google = google_groups(c, Some(&ids))?;
    let account_ids = accounts
        .iter()
        .map(|a| attr_id(a, "id"))
        .collect::<PyResult<Vec<_>>>()?;
    let marks = vec!["?"; account_ids.len()].join(",");
    let mut versions = HashMap::<i64, Vec<Obj<'py>>>::new();
    for row in c.all(
        &format!("SELECT account_id,role,size,pinned FROM versions WHERE account_id IN ({marks})"),
        account_ids,
    )? {
        versions
            .entry(number(&row, "account_id")?)
            .or_default()
            .push(row);
    }
    let mut grouped = HashMap::<i64, Groups<'py>>::new();
    for account in accounts {
        let rows = versions
            .remove(&attr_id(&account, "id")?)
            .unwrap_or_default();
        let size = rows.iter().try_fold(0i128, |size, row| -> PyResult<i128> {
            Ok(size + i128::from(number(row, "size")?))
        })?;
        let space = versions::db_version_space(rows.into_pyobject(c.py())?.as_any())?;
        let row = PyDict::new(c.py());
        row.set_item("a", &account)?;
        row.set_item("size", size)?;
        row.set_item("space", space)?;
        row.set_item("relogin", relogin.call1((&account, "/apple"))?)?;
        grouped
            .entry(attr_id(&account, "user_id")?)
            .or_default()
            .push(row);
    }
    let mut groups = Vec::new();
    for (user, id) in users.iter().zip(&ids) {
        let data = PyDict::new(c.py());
        data.set_item("user", user)?;
        data.set_item("rows", grouped.remove(id).unwrap_or_default())?;
        data.set_item("google", google.remove(id).unwrap_or_default())?;
        groups.push(data);
    }
    Ok((groups, link_options(c, &users, &ids, label)?))
}

#[pyfunction]
fn db_play_proxy(owner: bool, proxy: &str, names: &Obj<'_>) -> PyResult<(String, u16)> {
    if !owner && !proxy.is_empty() {
        return Ok((String::new(), 403));
    }
    let name =
        proxy.trim_matches(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c));
    if !name.is_empty() && !names.contains(name)? {
        return Ok((String::new(), 400));
    }
    Ok((name.to_owned(), 0))
}

#[pyfunction]
fn db_google_unchanged(fresh: &Obj<'_>, current: &Obj<'_>) -> PyResult<bool> {
    for key in ["sub", "email", "proxy", "play", "play_since"] {
        if !fresh.getattr(key)?.eq(current.getattr(key)?)? {
            return Ok(false);
        }
    }
    Ok(true)
}
