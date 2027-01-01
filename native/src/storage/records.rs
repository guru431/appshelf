//! Row projections onto the existing immutable User, Account, GoogleAccount
//! and Shelf dataclasses. Field names and constructor order come from Python.
use super::*;

exports!(
    db_get_user,
    db_list_users,
    db_get_account,
    db_account_by_email,
    db_accounts_of,
    db_all_accounts,
    db_google_by_sub,
    db_get_google,
    db_google_of,
    db_shelf_for_user,
    db_public_shelf,
    db_get_shelf,
    db_shelf_by_token,
    db_all_shelves,
    db_set_shelf_next
);

#[derive(Copy, Clone)]
pub(super) enum Record {
    User,
    Apple,
    Google,
    Shelf,
}

impl Record {
    pub(super) fn project<'py>(self, rows: Vec<Obj<'py>>) -> PyResult<Vec<Obj<'py>>> {
        let Some(row) = rows.first() else {
            return Ok(Vec::new());
        };
        let (module, name) = match self {
            Self::User => ("appshelf.people", "User"),
            Self::Apple => ("appshelf.people", "Account"),
            Self::Google => ("appshelf.people", "GoogleAccount"),
            Self::Shelf => ("appshelf.android.db", "Shelf"),
        };
        let py = row.py();
        let class = py.import(module)?.getattr(name)?;
        let columns = class
            .getattr("__dataclass_fields__")?
            .try_iter()?
            .map(|field| field?.extract::<String>())
            .collect::<PyResult<Vec<_>>>()?;
        rows.iter()
            .map(|r| {
                let values = columns
                    .iter()
                    .map(|key| {
                        let value = r.get_item(key)?;
                        if key == "legacy_pub" {
                            Ok(value.is_truthy()?.into_pyobject(py)?.to_owned().into_any())
                        } else {
                            Ok(value)
                        }
                    })
                    .collect::<PyResult<Vec<_>>>()?;
                class.call1(PyTuple::new(py, values)?)
            })
            .collect()
    }

    fn one(self, row: Obj<'_>) -> PyResult<Obj<'_>> {
        if row.is_none() {
            Ok(row)
        } else {
            Ok(self.project(vec![row])?.remove(0))
        }
    }
}

#[pyfunction]
fn db_get_user<'py>(c: &Obj<'py>, uid: &Obj<'py>) -> PyResult<Obj<'py>> {
    Record::User.one(c.one("SELECT * FROM users WHERE id=?", (uid,))?)
}

#[pyfunction]
pub(super) fn db_list_users<'py>(c: &Obj<'py>) -> PyResult<Vec<Obj<'py>>> {
    Record::User.project(c.all("SELECT * FROM users ORDER BY id", ())?)
}

#[pyfunction]
fn db_get_account<'py>(c: &Obj<'py>, aid: &Obj<'py>) -> PyResult<Obj<'py>> {
    Record::Apple.one(c.one("SELECT * FROM accounts WHERE id=?", (aid,))?)
}

#[pyfunction]
fn db_account_by_email<'py>(c: &Obj<'py>, email: &str) -> PyResult<Obj<'py>> {
    Record::Apple.one(c.one(
        "SELECT * FROM accounts WHERE email=?",
        (people::db_normalize_email(c.py(), email)?,),
    )?)
}

#[pyfunction]
fn db_accounts_of<'py>(c: &Obj<'py>, uid: i64) -> PyResult<Vec<Obj<'py>>> {
    Record::Apple.project(c.all("SELECT * FROM accounts WHERE user_id=? ORDER BY id", (uid,))?)
}

#[pyfunction]
pub(super) fn db_all_accounts<'py>(c: &Obj<'py>) -> PyResult<Vec<Obj<'py>>> {
    Record::Apple.project(c.all("SELECT * FROM accounts ORDER BY id", ())?)
}

#[pyfunction]
fn db_google_by_sub<'py>(c: &Obj<'py>, sub: &Obj<'py>) -> PyResult<Obj<'py>> {
    Record::Google.one(c.one("SELECT * FROM google_accounts WHERE sub=?", (sub,))?)
}

#[pyfunction]
fn db_get_google<'py>(c: &Obj<'py>, gid: &Obj<'py>) -> PyResult<Obj<'py>> {
    Record::Google.one(c.one("SELECT * FROM google_accounts WHERE id=?", (gid,))?)
}

#[pyfunction]
fn db_google_of<'py>(c: &Obj<'py>, uid: i64) -> PyResult<Vec<Obj<'py>>> {
    Record::Google.project(c.all(
        "SELECT * FROM google_accounts WHERE user_id=? ORDER BY id",
        (uid,),
    )?)
}

#[pyfunction]
fn db_shelf_for_user<'py>(c: &Obj<'py>, uid: &Obj<'py>) -> PyResult<Obj<'py>> {
    Record::Shelf.one(c.one("SELECT * FROM android_shelves WHERE user_id=?", (uid,))?)
}

#[pyfunction]
fn db_public_shelf<'py>(c: &Obj<'py>) -> PyResult<Obj<'py>> {
    Record::Shelf.one(c.one("SELECT * FROM android_shelves WHERE user_id IS NULL", ())?)
}

#[pyfunction]
fn db_get_shelf<'py>(c: &Obj<'py>, sid: &Obj<'py>) -> PyResult<Obj<'py>> {
    Record::Shelf.one(c.one("SELECT * FROM android_shelves WHERE id=?", (sid,))?)
}

#[pyfunction]
fn db_shelf_by_token<'py>(c: &Obj<'py>, token: &str) -> PyResult<Obj<'py>> {
    Record::Shelf.one(c.one("SELECT * FROM android_shelves WHERE shelf=?", (token,))?)
}

#[pyfunction]
fn db_all_shelves<'py>(c: &Obj<'py>) -> PyResult<Vec<Obj<'py>>> {
    Record::Shelf.project(c.all("SELECT * FROM android_shelves ORDER BY id", ())?)
}

#[pyfunction]
fn db_set_shelf_next(c: &Obj<'_>, sid: i64, token: &str) -> PyResult<()> {
    c.run(
        "UPDATE android_shelves SET shelf_next=? WHERE id=?",
        (token, sid),
    )?;
    Ok(())
}
