import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import gmail_cleanup.keep as keep_mod
import gmail_cleanup.unsubscribe_pass as up
from gmail_cleanup.inbox_reduce import phase_unsubscribe, phase_unsubscribe_send

ACCOUNT = "test@example.com"


def _candidates():
    return {
        "junk@example.com": {"mailto": "mailto:u@junk.com", "https": None, "count": 5},
        "crew@morningbrew.com": {"mailto": "mailto:u@brew.com", "https": None, "count": 3},
    }


def _fail_if_called(name):
    def fn(*args, **kwargs):
        raise AssertionError(f"{name} must not be called")
    return fn


def test_pending_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "BASE_DIR", tmp_path)
    up.write_pending(_candidates(), ACCOUNT)
    pending = up.load_pending(ACCOUNT)
    assert pending["account"] == ACCOUNT
    assert pending["candidates"] == _candidates()
    up.clear_pending(ACCOUNT)
    assert up.load_pending(ACCOUNT) == {}


def test_build_phase_writes_pending_and_never_sends(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "BASE_DIR", tmp_path)
    monkeypatch.setattr(up, "fetch_marketing_unsubscribes", lambda svc: _candidates())
    monkeypatch.setattr(up, "run_unsubscribe_mailto", _fail_if_called("run_unsubscribe_mailto"))
    monkeypatch.setattr(up, "run_unsubscribe_http", _fail_if_called("run_unsubscribe_http"))

    phase_unsubscribe(service=None, account=ACCOUNT)

    pending = up.load_pending(ACCOUNT)
    assert set(pending["candidates"]) == set(_candidates())


def test_send_phase_refilters_keep_list_and_sends_rest(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "BASE_DIR", tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / "gmail_cleanup").mkdir()
    # crew@ was added to the keep-list AFTER the pending file was generated
    monkeypatch.setattr(keep_mod, "load_keep_senders",
                        lambda path=None: frozenset({"crew@morningbrew.com"}))
    sent_maps = []

    def fake_mailto(service, unsub_map, dry_run):
        sent_maps.append(unsub_map)
        return {"sent": list(unsub_map), "failed": []}

    monkeypatch.setattr(up, "run_unsubscribe_mailto", fake_mailto)
    monkeypatch.setattr(up, "run_unsubscribe_http",
                        lambda unsub_map, dry_run: {"success": [], "needs_manual": [], "failed": []})

    up.write_pending(_candidates(), ACCOUNT)
    phase_unsubscribe_send(service=None, account=ACCOUNT, assume_yes=True)

    assert len(sent_maps) == 1
    assert set(sent_maps[0]) == {"junk@example.com"}  # keep-listed sender dropped
    assert up.load_pending(ACCOUNT) == {}  # cleared — no double-send
    results = json.loads((tmp_path / "gmail_cleanup" / "unsubscribe_results.json").read_text())
    assert results["mailto"]["sent"] == ["junk@example.com"]


def test_send_phase_aborts_without_confirmation(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "BASE_DIR", tmp_path)
    monkeypatch.setattr(keep_mod, "load_keep_senders", lambda path=None: frozenset())
    monkeypatch.setattr(up, "run_unsubscribe_mailto", _fail_if_called("run_unsubscribe_mailto"))
    monkeypatch.setattr(up, "run_unsubscribe_http", _fail_if_called("run_unsubscribe_http"))
    monkeypatch.setattr("builtins.input", lambda prompt: "n")

    up.write_pending(_candidates(), ACCOUNT)
    phase_unsubscribe_send(service=None, account=ACCOUNT, assume_yes=False)

    # Nothing sent, pending file untouched
    assert set(up.load_pending(ACCOUNT)["candidates"]) == set(_candidates())


class _FakeResp:
    def __init__(self, status_code):
        self.status_code = status_code


class _FakeRequests:
    def __init__(self, status_code=202):
        self.status_code = status_code
        self.posts = []
        self.gets = []

    def post(self, url, **kw):
        self.posts.append((url, kw))
        return _FakeResp(self.status_code)

    def get(self, url, **kw):
        self.gets.append((url, kw))
        return _FakeResp(200)


def test_one_click_sender_gets_rfc8058_post(monkeypatch):
    fake = _FakeRequests(status_code=202)
    monkeypatch.setattr(up, "_requests", fake)
    result = up.run_unsubscribe_http(
        {"a@x.com": {"mailto": None, "https": "https://x.com/u", "count": 1, "one_click": True}},
        dry_run=False,
    )
    assert result["success"] == ["a@x.com"]  # 202 counts: any 2xx
    url, kw = fake.posts[0]
    assert url == "https://x.com/u"
    assert kw["data"] == {"List-Unsubscribe": "One-Click"}
    assert "Mozilla" in kw["headers"]["User-Agent"]
    assert fake.gets == []  # never GET: prefetch-safe endpoints ignore it


def test_non_one_click_link_is_a_human_page(monkeypatch):
    # Regression: a GET on a landing page returned 200 and the sender was
    # ledgered as unsubscribed when nothing happened (public issue #1).
    fake = _FakeRequests()
    monkeypatch.setattr(up, "_requests", fake)
    result = up.run_unsubscribe_http(
        {"a@x.com": {"mailto": None, "https": "https://x.com/prefs", "count": 1, "one_click": False}},
        dry_run=False,
    )
    assert result["needs_manual"] == ["a@x.com"]
    assert result["success"] == []
    assert fake.posts == [] and fake.gets == []


def test_non_one_click_with_mailto_defers_to_mailto_path(monkeypatch):
    monkeypatch.setattr(up, "_requests", _FakeRequests())
    result = up.run_unsubscribe_http(
        {"a@x.com": {"mailto": "mailto:u@x.com", "https": "https://x.com/prefs", "count": 1, "one_click": False}},
        dry_run=False,
    )
    assert result == {"success": [], "needs_manual": [], "failed": []}


def test_old_pending_without_one_click_flag_still_loads(monkeypatch):
    monkeypatch.setattr(up, "_requests", _FakeRequests())
    result = up.run_unsubscribe_http(
        {"a@x.com": {"mailto": None, "https": "https://x.com/u", "count": 1}},
        dry_run=False,
    )
    assert result["needs_manual"] == ["a@x.com"]


def test_send_phase_with_no_pending_is_a_noop(tmp_path, monkeypatch):
    monkeypatch.setattr(up, "BASE_DIR", tmp_path)
    monkeypatch.setattr(up, "run_unsubscribe_mailto", _fail_if_called("run_unsubscribe_mailto"))
    phase_unsubscribe_send(service=None, account=ACCOUNT, assume_yes=True)
