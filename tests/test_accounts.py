"""Uploads must go to the channel the person picked, and the app must show which channel that is."""
import json
import os
import sqlite3
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from modules import store as store_mod, webapp, youtube_uploader  # noqa: E402
from test_e2e import FakeGemini, rig, settle, status, transcript  # noqa: E402,F401
from test_server import wait_for  # noqa: E402


def signed_in(app, name, channel_id, title):
    aid = app.store.add_account(name, os.path.join(app.data_dir, "tokens", f"{name}.json"))
    os.makedirs(os.path.join(app.data_dir, "tokens"), exist_ok=True)
    json.dump({"refresh_token": "r", "client_id": "c"}, open(app.store.account(aid)["token_file"], "w"))
    app.store.set_account_channel(aid, channel_id, title)
    return aid


@pytest.fixture
def two(rig, monkeypatch):
    app, c, calls, tmp = rig
    first = app.store.accounts()[0]["id"]
    json.dump({"refresh_token": "r", "client_id": "c"}, open(app.store.account(first)["token_file"], "w"))
    app.store.set_account_channel(first, "UC_MAIN", "Main Channel")
    second = signed_in(app, "Gaming", "UC_GAME", "Rohit Gaming")
    used = []
    monkeypatch.setattr(webapp.pipeline, "get_service", lambda ctx: used.append(ctx.cfg.youtube_token_file) or object())
    return app, c, calls, used, first, second


def one_clip(c):
    r = c.j("POST", "/api/jobs", {"url": "https://youtu.be/fakevid1", "options": {"mode": "review", "clip_count": 1}})[1]
    settle(c, r["id"], "review")
    return r["id"]


def test_the_channel_picked_on_the_clip_is_the_one_used(two):
    app, c, calls, used, first, second = two
    jid = one_clip(c)                                                       # the job itself started with the first account
    assert c.j("POST", f"/api/jobs/{jid}/clips/clip1/upload", {"account": second})[0] == 202
    v = settle(c, jid, "done")
    assert used == [app.store.account(second)["token_file"]]
    clip = v["clips"][0]
    assert clip["status"] == "uploaded" and clip["uploaded_to"] == "Rohit Gaming" and clip["account"] == second


def test_without_a_pick_the_job_account_is_used_and_named(two):
    app, c, calls, used, first, second = two
    jid = one_clip(c)
    assert c.j("POST", f"/api/jobs/{jid}/clips/clip1/upload", {})[0] == 202
    v = settle(c, jid, "done")
    assert used == [app.store.account(first)["token_file"]] and v["clips"][0]["uploaded_to"] == "Main Channel"
    assert v["account_id"] == first


def test_a_job_started_for_the_second_channel_uploads_there_automatically(two):
    app, c, calls, used, first, second = two
    r = c.j("POST", "/api/jobs", {"url": "https://youtu.be/fakevid1", "options": {"mode": "auto", "clip_count": 1, "account": second}})[1]
    v = settle(c, r["id"], "done")
    assert used == [app.store.account(second)["token_file"]] and v["clips"][0]["uploaded_to"] == "Rohit Gaming"


def test_unknown_or_signed_out_accounts_are_refused_before_anything_is_queued(two):
    app, c, calls, used, first, second = two
    jid = one_clip(c)
    assert c.j("POST", f"/api/jobs/{jid}/clips/clip1/upload", {"account": 999})[0] == 400
    out = app.store.add_account("NotYet", os.path.join(app.data_dir, "tokens", "nope.json"))
    s, r = c.j("POST", f"/api/jobs/{jid}/clips/clip1/upload", {"account": out})
    assert s == 409 and "not signed in" in r["error"]
    assert status(c, jid)["clips"][0]["status"] == "rendered" and used == []


def test_two_accounts_on_the_same_channel_are_flagged(two):
    app, c, calls, used, first, second = two
    app.store.set_account_channel(second, "UC_MAIN", "Main Channel")
    a = {x["id"]: x for x in c.j("GET", "/api/accounts")[1]["accounts"]}
    assert a[first]["same_as"] == ["Gaming"] and a[second]["same_as"] == ["Default"]
    assert a[first]["channel"] == "Main Channel"


def test_sign_in_records_the_channel_and_warns_when_it_is_a_twin(two, monkeypatch):
    app, c, calls, used, first, second = two
    monkeypatch.setattr(youtube_uploader, "web_flow_finish", lambda flow, code, tf: {"id": "UC_MAIN", "title": "Main <b>Channel</b>"})
    app.flows["st1"] = (object(), second, time.time() + 600)
    s, resp, body = c.call("GET", "/oauth/callback?state=st1&code=x")
    page = body.decode()
    assert s == 200 and "Careful" in page and "Default" in page and "Main &lt;b&gt;Channel&lt;/b&gt;" in page      # escaped
    assert app.store.account(second)["channel_id"] == "UC_MAIN"
    monkeypatch.setattr(youtube_uploader, "web_flow_finish", lambda flow, code, tf: {"id": "UC_NEW", "title": "Fresh"})
    app.flows["st2"] = (object(), second, time.time() + 600)
    page = c.call("GET", "/oauth/callback?state=st2&code=x")[2].decode()
    assert "Fresh" in page and "Careful" not in page
    monkeypatch.setattr(youtube_uploader, "web_flow_finish", lambda flow, code, tf: None)             # name could not be read
    app.flows["st3"] = (object(), second, time.time() + 600)
    assert "could not be read" in c.call("GET", "/oauth/callback?state=st3&code=x")[2].decode()


def test_old_databases_get_the_channel_columns(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, token_file TEXT NOT NULL, created REAL NOT NULL)")
    con.execute("INSERT INTO accounts (name, token_file, created) VALUES ('Old', 't.json', 1)")
    con.commit()
    con.close()
    st = store_mod.Store(str(db))
    a = st.accounts()[0]
    assert a["name"] == "Old" and a["channel_id"] == "" and a["channel_title"] == ""
    st.set_account_channel(a["id"], "UC1", "T")
    assert st.account(a["id"])["channel_title"] == "T"


def test_sign_in_always_asks_which_google_account(tmp_path):
    pytest.importorskip("google_auth_oauthlib")
    secrets = tmp_path / "client_secret.json"
    secrets.write_text(json.dumps({"web": {"client_id": "id", "client_secret": "s", "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                                           "token_uri": "https://oauth2.googleapis.com/token", "redirect_uris": ["http://localhost:8000/oauth/callback"]}}))
    flow, url = youtube_uploader.web_flow(str(secrets), "http://localhost:8000/oauth/callback")
    assert "select_account" in url and "youtube.readonly" in url


def test_old_tokens_are_refreshed_with_the_scopes_they_already_have(tmp_path):
    pytest.importorskip("google.oauth2")
    secrets = tmp_path / "client_secret.json"
    secrets.write_text(json.dumps({"installed": {"client_id": "id", "client_secret": "s"}}))
    tok = tmp_path / "token.json"
    tok.write_text(json.dumps({"client_id": "id", "client_secret": "s", "refresh_token": "r", "token": "t", "token_uri": "https://x",
                               "scopes": ["https://www.googleapis.com/auth/youtube.upload"], "expiry": "2999-01-01T00:00:00Z"}))
    from modules.utilities import Config
    cfg = Config()
    cfg.youtube_client_secrets, cfg.youtube_token_file = str(secrets), str(tok)
    creds = youtube_uploader.load_credentials(cfg, interactive=False)
    assert list(creds.scopes) == ["https://www.googleapis.com/auth/youtube.upload"]          # not widened, so refresh still works
