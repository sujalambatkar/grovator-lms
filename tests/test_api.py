import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))
os.environ.update(ADMIN_EMAIL="admin@example.com", ADMIN_PASSWORD="AdminPass12345")
import handler as h  # noqa: E402


@pytest.fixture(autouse=True)
def fresh():
    h.configure(h.MemStore(), h.LocalFiles())


def call(method, path, body=None, key=None):
    ev = {"requestContext": {"http": {"method": method}}, "rawPath": "/api" + path, "headers": {}, "body": json.dumps(body) if body is not None else ""}
    if key:
        ev["headers"]["X-Admin-Key"] = key
    r = h.handler(ev)
    return r["statusCode"], json.loads(r["body"])


ADMIN = "AdminPass12345"


def make_course(publish=True):
    s, c = call("POST", "/admin/courses", {"title": "AI Workshop"}, ADMIN)
    assert s == 200
    c["modules"] = [{"title": "Intro", "lessons": [
        {"title": "L1", "blocks": [{"type": "text", "html": "<p>Hello</p><script>alert(1)</script><a href='javascript:x'>x</a>"},
                                   {"type": "video", "video_url": "https://youtu.be/dQw4w9WgXcQ"},
                                   {"type": "embed", "url": "https://example.com/page"}]},
        {"title": "L2", "blocks": [{"type": "text", "html": "<b>Two</b>"}]}]}]
    if publish:
        c["status"] = "published"
    s, c = call("PUT", f"/admin/courses/{c['id']}", c, ADMIN)
    assert s == 200, c
    return c


def test_no_accounts_or_sessions_remain():
    for m, p in (("POST", "/login"), ("POST", "/signup"), ("GET", "/me"), ("POST", "/logout"), ("GET", "/admin/users")):
        assert call(m, p, {})[0] == 404


def test_admin_routes_need_the_admin_key():
    for m, p in (("GET", "/admin/stats"), ("POST", "/admin/courses"), ("POST", "/admin/upload"), ("GET", "/admin/check")):
        assert call(m, p, {})[0] == 401
        assert call(m, p, {}, "wrong")[0] == 401
    assert call("GET", "/admin/check", None, ADMIN)[0] == 200


def test_admin_locked_when_no_password_configured(monkeypatch):
    monkeypatch.delenv("ADMIN_PASSWORD")
    assert call("GET", "/admin/stats", None, "")[0] == 401


def test_admin_course_crud_sanitizes_and_validates():
    c = make_course()
    html = c["modules"][0]["lessons"][0]["blocks"][0]["html"]
    assert "script" not in html and "javascript" not in html and "Hello" in html
    assert c["modules"][0]["lessons"][0]["blocks"][1]["video_id"] == "dQw4w9WgXcQ"
    c["modules"][0]["lessons"][0]["blocks"][2]["url"] = "http://insecure.example"
    assert call("PUT", f"/admin/courses/{c['id']}", c, ADMIN)[0] == 400
    s, d = call("POST", "/admin/courses", {"title": "Empty"}, ADMIN)
    d["status"] = "published"
    assert call("PUT", f"/admin/courses/{d['id']}", d, ADMIN)[0] == 400  # nothing to publish


def test_students_read_published_courses_without_login():
    c = make_course()
    draft = make_course(publish=False)
    items = call("GET", "/courses")[1]["items"]
    assert [i["id"] for i in items] == [c["id"]]
    assert call("GET", f"/courses/{draft['id']}")[0] == 404
    co = call("GET", f"/courses/{c['id']}")[1]
    l1, l2 = [l["id"] for l in co["modules"][0]["lessons"]]
    assert [b["type"] for b in call("GET", f"/courses/{c['id']}/lessons/{l1}")[1]["blocks"]] == ["text", "video", "embed"]
    assert call("GET", f"/courses/{draft['id']}/lessons/x")[0] == 404
    assert call("GET", f"/courses/{c['id']}/lessons/nope")[0] == 404


def test_upload_validation_and_file_cleanup():
    assert call("POST", "/admin/upload", {"content_type": "image/svg+xml", "size": 10}, ADMIN)[0] == 400
    assert call("POST", "/admin/upload", {"content_type": "image/png", "size": 99 * 1024 * 1024}, ADMIN)[0] == 413
    s, up = call("POST", "/admin/upload", {"content_type": "image/png", "size": 100}, ADMIN)
    assert s == 200 and up["key"].startswith("uploads/") and up["method"] == "PUT"
    s, c = call("POST", "/admin/courses", {"title": "With image"}, ADMIN)
    c["modules"] = [{"title": "M", "lessons": [{"title": "L", "blocks": [{"type": "image", "key": up["key"], "alt": "x"}]}]}]
    s, c = call("PUT", f"/admin/courses/{c['id']}", c, ADMIN)
    assert s == 200 and c["modules"][0]["lessons"][0]["blocks"][0]["src"]
    c["modules"][0]["lessons"][0]["blocks"][0]["key"] = "uploads/../../etc/passwd"
    assert call("PUT", f"/admin/courses/{c['id']}", c, ADMIN)[0] == 400
    assert call("DELETE", f"/admin/courses/{c['id']}", None, ADMIN)[0] == 200
    assert call("GET", f"/admin/courses/{c['id']}", None, ADMIN)[0] == 404


def test_bundled_course_is_installed_once(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_FILES", str(tmp_path))
    h.configure(h.MemStore(), h.LocalFiles())
    items = call("GET", "/courses")[1]["items"]
    assert len(items) == 1 and items[0]["lessons"] >= 1 and items[0]["status"] == "published"
    cid = items[0]["id"]
    full = call("GET", f"/admin/courses/{cid}", None, ADMIN)[1]
    first = full["modules"][0]["lessons"][0]["blocks"][0]
    assert first["src"].startswith("/files/") and (tmp_path / first["key"]).exists()
    full["title"] = "My renamed course"
    assert call("PUT", f"/admin/courses/{cid}", full, ADMIN)[0] == 200
    assert call("GET", "/courses")[1]["items"][0]["title"] == "My renamed course"
    assert call("DELETE", f"/admin/courses/{cid}", None, ADMIN)[0] == 200
    assert call("GET", "/courses")[1]["items"] == []   # a deleted sample course does not come back
