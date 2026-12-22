"""Regression tests for the December 2026 security audit. No network."""
import csv
import io
import json
from unittest import mock

import openpyxl
import pytest

import auth
from app import create_app
from config import DEV_SECRET_KEY
from form_schema import validate_submission
from forms_api import is_owner_user
from google_sheets import MAX_CELL, append_rows, sheet_row, write_headers
from models import Form, GoogleAccount, Permission, Submission, db
from test_google_sheets import (TestConfig, app, client, login,  # noqa: F401
                                make_account, make_form, make_submission)
from wiki_users import same_user


# --- sessions and login ----------------------------------------------------

@pytest.mark.parametrize("key", [DEV_SECRET_KEY, "", None])
def test_toolforge_refuses_public_secret_key(key):
    class Production(TestConfig):
        ON_TOOLFORGE = True
        SECRET_KEY = key

    with pytest.raises(RuntimeError):
        create_app(Production)
    Production.SECRET_KEY = "x" * 64
    assert create_app(Production)


def wikimedia_callback(client, query, profile, ok=True):
    with client.session_transaction() as sess:
        sess["oauth_state"] = "good"
        sess["left_over"] = "previous account"
    token = mock.Mock(ok=True)
    token.json.return_value = {"access_token": "t"}
    identity = mock.Mock(ok=ok)
    identity.json.return_value = profile
    with mock.patch("auth.requests.post", return_value=token), \
            mock.patch.object(auth.OAuth2Session, "get", return_value=identity):
        client.get("/login/wikimedia/callback?" + query)
    with client.session_transaction() as sess:
        return dict(sess)


@pytest.mark.parametrize("query", [
    "code=c", "code=c&state=bad", "code=c&state=%C3%A9"])
def test_login_rejects_wrong_state(client, query):
    sess = wikimedia_callback(client, query, {"username": "Mallory"})
    assert "username" not in sess and "oauth_state" not in sess


@pytest.mark.parametrize("profile,ok", [
    ({}, True), ({"username": None}, True), ([], True),
    ({"username": "Bob"}, False)])
def test_login_needs_a_username(client, profile, ok):
    assert "username" not in wikimedia_callback(
        client, "code=c&state=good", profile, ok)


def test_login_starts_a_clean_session(client):
    sess = wikimedia_callback(client, "code=c&state=good", {"username": "Bob"})
    assert sess["username"] == "Bob"
    assert "left_over" not in sess


@pytest.mark.parametrize("headers,blocked", [
    ({"Origin": "https://evil.example"}, True),
    ({"Origin": "null"}, True),
    ({"Sec-Fetch-Site": "cross-site"}, True),
    ({"Origin": "http://localhost"}, False),
    ({}, False)])
def test_cross_site_writes_are_blocked(client, headers, blocked):
    login(client)
    form = make_form()
    resp = client.post(f"/form/{form.id}/delete", headers=headers)
    assert (resp.status_code == 403) is blocked
    assert (Form.query.count() == 1) is blocked


def test_security_headers_and_cookie_flags(client):
    resp = client.get("/login")
    assert "frame-ancestors 'none'" in resp.headers["Content-Security-Policy"]
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    cookie = resp.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie


def test_close_does_not_redirect_to_another_site(client):
    login(client)
    form = make_form()
    resp = client.post(f"/form/{form.id}/close",
                       headers={"Referer": "https://evil.example/x"})
    assert resp.headers["Location"] == "/dashboard"


# --- who can do what -------------------------------------------------------

def test_similar_names_are_different_accounts(app):
    assert same_user("mdsShakil", "MdsShakil")
    assert same_user("A_b", "A b")
    assert not same_user("Mdsshakil", "MdsShakil")
    assert not same_user("Jose", "José")
    assert not same_user(None, None)
    app.config["OWNER_USERNAME"] = "MdsShakil"
    assert is_owner_user("MdsShakil")
    assert not is_owner_user("Mdsshakil")


def test_loose_database_collation_grants_nothing(client, app):
    """NOCASE stands in for MariaDB's case- and accent-insensitive default."""
    for table, column in (("permission", "username"),
                          ("google_account", "wikimedia_username")):
        ddl = db.session.execute(db.text(
            "SELECT sql FROM sqlite_master WHERE name = :t"),
            {"t": table}).scalar()
        db.session.execute(db.text(f"DROP TABLE {table}"))
        db.session.execute(db.text(ddl.replace(
            f"{column} VARCHAR(255)", f"{column} VARCHAR(255) COLLATE NOCASE")))
    db.session.commit()
    form = make_form("JaneDoe")
    make_account("JaneDoe")
    assert Permission.query.filter_by(username="Janedoe").count() == 1
    assert GoogleAccount.query.filter_by(
        wikimedia_username="Janedoe").count() == 1

    login(client, "Janedoe")
    assert client.get(f"/form/{form.id}/submissions").status_code == 302
    assert client.get(f"/form/{form.id}/export/json").status_code == 302
    assert form.title.encode() not in client.get("/dashboard").data
    from google_auth import _account_for
    assert _account_for("Janedoe") is None
    login(client, "JaneDoe")
    assert client.get(f"/form/{form.id}/submissions").status_code == 200


@pytest.mark.parametrize("role,status", [
    ("viewer", 403), ("editor", 200), (None, 403)])
def test_viewers_cannot_delete_responses(client, role, status):
    form = make_form()
    sub = make_submission(form)
    if role:
        db.session.add(Permission(form_id=form.id, username="Bob", role=role))
        db.session.commit()
    login(client, "Bob")
    page = client.get(f"/form/{form.id}/submissions").data
    assert (b'aria-label="Delete response"' in page) is (role == "editor")
    resp = client.delete(f"/api/form/{form.id}/submission/{sub.id}")
    assert resp.status_code == status
    assert Submission.query.count() == (0 if status == 200 else 1)


# --- hostile answers -------------------------------------------------------

@pytest.mark.parametrize("value", [
    "nan", "inf", "-Infinity", float("nan"), float("inf"), 10 ** 400])
@pytest.mark.parametrize("ftype", ["number", "scale", "nps"])
def test_non_finite_numbers_are_rejected(value, ftype):
    schema = {"fields": [{"id": "a", "key": "a", "type": ftype}]}
    data, errors = validate_submission(schema, {"a": value})
    assert errors and not data


def test_stored_nan_does_not_break_results_page(client):
    login(client)
    form = make_form()
    sub = make_submission(form)
    sub.data = '{"rating": NaN}'
    db.session.commit()
    html = client.get(f"/form/{form.id}/submissions").get_data(as_text=True)
    payload = html.split('id="respData">')[1].split("</script>")[0]
    json.loads(payload, parse_constant=lambda c: pytest.fail(c))


def test_checkbox_answers_are_bounded():
    schema = {"fields": [{"id": "a", "key": "a", "type": "checkbox",
                          "options": ["A"], "allow_other": True}]}
    assert validate_submission(schema, {"a": ["A", "mine"]})[0]
    assert validate_submission(schema, {"a": [str(i) for i in range(500)]})[1]


def test_sheets_receive_raw_bounded_values():
    service = mock.MagicMock()
    append_rows(service, "id", "Responses", [["=1+1"]])
    write_headers(service, "id", "Responses", ["=1+1"])
    values = service.spreadsheets().values()
    assert values.append.call_args.kwargs["valueInputOption"] == "RAW"
    assert values.update.call_args.kwargs["valueInputOption"] == "RAW"
    row = sheet_row(mock.Mock(), {"q": "x" * (MAX_CELL + 1)},
                    ["ID", "Submitted At", "Submitted By", "q"], False)
    assert len(row[-1]) == MAX_CELL


def test_exports_never_contain_formulas(client):
    login(client)
    form = make_form()
    evil = '=HYPERLINK("https://evil.example","x")'
    make_submission(form, {"Name": evil, "Rating": -5, "Likes": "a\x01b"})
    make_submission(form, {"Name": "+880 1711-000000", "@SUM(1)": "@SUM(1)"})

    rows = list(csv.reader(io.StringIO(
        client.get(f"/form/{form.id}/export/csv").get_data(as_text=True))))
    assert rows[1][3:5] == ["'" + evil, "-5"]
    assert rows[2][3] == "+880 1711-000000"
    assert rows[0][-1] == rows[2][-1] == "'@SUM(1)"

    resp = client.get(f"/form/{form.id}/export/excel")
    sheet = openpyxl.load_workbook(io.BytesIO(resp.data)).active
    cell = sheet.cell(row=2, column=4)
    assert (cell.value, cell.data_type) == (evil, "s")
    assert sheet.cell(row=2, column=6).value == "ab"
    assert sheet.cell(row=1, column=1).font.bold
