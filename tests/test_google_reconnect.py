"""Tests for recovering from a dead Google token, and for queue fairness.

All Google calls are mocked, as in test_google_sheets.py.
"""

import json
from datetime import datetime, timedelta
from unittest import mock

import pytest

import google_auth
import sync_worker
from google_sheets import SCOPES, SheetsError, _wrap_http_error
from google_tokens import decrypt_refresh_token, encrypt_refresh_token
from models import (GoogleAccount, SheetSync, Submission, SyncQueue, db,
                    ensure_schema_upgrades)
from test_google_sheets import (TOKEN_KEY, app, client, login,  # noqa: F401
                                make_account, make_form, make_submission,
                                make_sync)

AUTH_ERROR = "auth: Google account unavailable"


def queue(form, **kwargs):
    row = SyncQueue(form_id=form.id,
                    submission_id=make_submission(form).id, **kwargs)
    db.session.add(row)
    db.session.commit()
    return row


def stop(sync, status, error=None):
    sync.status, sync.last_error = status, error
    db.session.commit()


def reconnect(client):
    with client.session_transaction() as sess:
        sess["google_oauth_state"] = "s"
    resp = mock.Mock(ok=True)
    resp.json.return_value = {
        "refresh_token": "rt-new", "scope": " ".join(SCOPES)}
    with mock.patch("google_auth.requests.post", return_value=resp):
        return client.get("/google/callback?state=s&code=c")


def run_worker(app, service_error=None):
    with mock.patch("sync_worker._service_for", side_effect=service_error), \
            mock.patch("sync_worker.get_sheet_titles",
                       return_value=["Responses"]), \
            mock.patch("sync_worker.append_rows") as append:
        sync_worker.run_sync_worker(app)
    return append


def test_only_drive_file_scope_is_requested():
    assert SCOPES == ["https://www.googleapis.com/auth/drive.file"]


def test_dead_token_offers_reconnect_and_reconnect_restarts_sync(client, app):
    login(client)
    form = make_form()
    make_account()
    make_sync(form)
    queue(form)
    run_worker(app, SheetsError("auth", "invalid_grant"))
    assert SheetSync.query.first().status == "error"
    assert GoogleAccount.query.first().needs_reconnect is True

    page = client.get(f"/form/{form.id}/submissions").data
    assert b"Reconnect Google" in page
    assert b"Resume sync" not in page
    assert client.get(
        f"/form/{form.id}/sheets/status").get_json()["needs_reconnect"]

    reconnect(client)
    account = GoogleAccount.query.first()
    assert not account.needs_reconnect
    assert decrypt_refresh_token(
        account.encrypted_refresh_token, TOKEN_KEY) == "rt-new"
    sync = SheetSync.query.first()
    assert (sync.status, sync.last_error) == ("active", None)
    assert sync.spreadsheet_id == "sheet-abc"
    assert b"Reconnect Google" not in client.get(
        f"/form/{form.id}/submissions").data
    assert run_worker(app).call_count == 1
    assert SyncQueue.query.first().status == "sent"


def test_sync_broken_before_upgrade_also_offers_reconnect(client, app):
    login(client)
    form = make_form()
    make_account()  # needs_reconnect is NULL, as on existing rows
    stop(make_sync(form), "error", AUTH_ERROR)
    assert b"Reconnect Google" in client.get(
        f"/form/{form.id}/submissions").data
    resp = client.post(f"/form/{form.id}/sheets/resume")
    assert "/google/connect" in resp.headers["Location"]
    assert SheetSync.query.first().status == "error"


@pytest.mark.parametrize("status,error", [
    ("paused", None), ("disconnected", None),
    ("error", "not_found: Could not read spreadsheet")])
def test_reconnect_leaves_other_stopped_syncs_alone(
        client, app, status, error):
    login(client)
    make_account()
    stop(make_sync(make_form()), status, error)
    reconnect(client)
    assert SheetSync.query.first().status == status


def test_late_failure_of_old_token_does_not_flag_new_one(client, app):
    login(client)
    form = make_form()
    make_account()
    make_sync(form)
    queue(form)

    def reconnected_meanwhile(_username):
        GoogleAccount.query.first().encrypted_refresh_token = (
            encrypt_refresh_token("rt-new", TOKEN_KEY))
        db.session.commit()
        raise SheetsError("auth", "invalid_grant")

    run_worker(app, reconnected_meanwhile)
    assert not GoogleAccount.query.first().needs_reconnect
    assert SheetSync.query.first().status == "active"


def test_stopped_form_does_not_block_other_forms(client, app):
    broken = make_form("Broken")
    stop(make_sync(broken, "Broken"), "error", AUTH_ERROR)
    for _ in range(sync_worker.MAX_ROWS_PER_RUN):
        queue(broken)
    healthy = make_form("Healthy")
    make_account("Healthy")
    make_sync(healthy, "Healthy")
    queue(healthy)
    run_worker(app)
    assert SyncQueue.query.filter_by(form_id=healthy.id).one().status == "sent"
    waiting = SyncQueue.query.filter_by(form_id=broken.id).all()
    assert {(r.status, r.attempts) for r in waiting} == {("pending", 0)}


def test_rows_of_stopped_sync_expire_and_resume_requeues(client, app):
    login(client)
    form = make_form()
    make_account()
    stop(make_sync(form), "paused")
    old = queue(form, created_at=datetime.utcnow() - timedelta(days=8))
    recent = queue(form)
    run_worker(app)
    assert (old.status, recent.status) == ("failed", "pending")

    client.post(f"/form/{form.id}/sheets/resume")
    db.session.refresh(old)
    assert old.status == "pending"
    assert datetime.utcnow() - old.created_at < timedelta(minutes=1)
    run_worker(app)
    db.session.expire_all()
    assert {r.status for r in SyncQueue.query.all()} == {"sent"}


def test_expiry_keeps_old_rows_of_active_syncs(app):
    form = make_form()
    make_sync(form)
    queue(form, created_at=datetime.utcnow() - timedelta(days=8))
    assert sync_worker.expire_inactive(datetime.utcnow()) == 0


def test_new_sheet_gets_responses_already_sent_to_old_sheet(client, app):
    login(client)
    form = make_form()
    make_account()
    stop(make_sync(form), "disconnected")
    queue(form, status="sent")
    with mock.patch("google_auth._service_for"), \
            mock.patch("google_auth.create_spreadsheet",
                       return_value=("sheet-new", "u")), \
            mock.patch("google_auth.write_headers"):
        client.post(f"/form/{form.id}/sheets/connect")
    assert SheetSync.query.one().spreadsheet_id == "sheet-new"
    assert SyncQueue.query.one().status == "pending"


def test_create_sheet_with_dead_token_asks_to_reconnect(client, app):
    login(client)
    form = make_form()
    make_account()
    with mock.patch("google_auth._service_for",
                    side_effect=SheetsError("auth", "invalid_grant")):
        resp = client.post(f"/form/{form.id}/sheets/connect",
                           follow_redirects=True)
    assert b"Reconnect Google" in resp.data
    resp = client.post(f"/form/{form.id}/sheets/connect")
    assert "/google/connect" in resp.headers["Location"]


@pytest.mark.parametrize("body,kind", [
    ({"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}, "quota"),
    ({"error": {"status": "PERMISSION_DENIED",
                "details": [{"reason": "RATE_LIMIT_EXCEEDED"}]}}, "quota"),
    ({"error": {"status": "PERMISSION_DENIED"}}, "forbidden"),
    ([], "forbidden")])
def test_403_is_quota_only_with_a_rate_limit_reason(body, kind):
    exc = mock.Mock(content=json.dumps(body).encode())
    exc.resp.status = 403
    assert _wrap_http_error(exc).kind == kind


def test_schema_upgrade_adds_needs_reconnect_to_existing_table(app):
    make_account()
    db.session.execute(db.text(
        "ALTER TABLE google_account DROP COLUMN needs_reconnect"))
    db.session.commit()
    ensure_schema_upgrades()
    ensure_schema_upgrades()
    assert GoogleAccount.query.one().needs_reconnect is None
