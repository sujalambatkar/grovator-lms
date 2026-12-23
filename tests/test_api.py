import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))
os.environ.update(ADMIN_EMAIL="admin@example.com", ADMIN_PASSWORD="AdminPass12345", APP_SECRET="t")
import handler as h  # noqa: E402


@pytest.fixture(autouse=True)
def fresh():
    h.configure(h.MemStore(), h.LocalFiles())


def call(method, path, body=None, token=None):
    ev = {"requestContext": {"http": {"method": method}}, "rawPath": "/api" + path, "headers": {}, "body": json.dumps(body) if body is not None else ""}
    if token:
        ev["headers"]["Authorization"] = "Bearer " + token
    r = h.handler(ev)
    return r["statusCode"], json.loads(r["body"])


def admin():
    s, r = call("POST", "/login", {"email": "admin@example.com", "password": "AdminPass12345", "portal": "admin"})
    assert s == 200
    return r["token"]


def student(email="s@example.com"):
    s, r = call("POST", "/signup", {"name": "Stu Dent", "phone": "+91 98765-43210", "email": email, "password": "longenough1"})
    assert s == 200, r
    return r["token"]


def make_course(tok, publish=True):
    s, c = call("POST", "/admin/courses", {"title": "AI Workshop"}, tok)
    assert s == 200
    c["modules"] = [{"title": "Intro", "lessons": [
        {"title": "L1", "blocks": [{"type": "text", "html": "<p>Hello</p><script>alert(1)</script><a href='javascript:x'>x</a>"},
                                   {"type": "video", "video_url": "https://youtu.be/dQw4w9WgXcQ"},
                                   {"type": "embed", "url": "https://example.com/page"}]},
        {"title": "L2", "blocks": [{"type": "text", "html": "<b>Two</b>"}]}]}]
    if publish:
        c["status"] = "published"
    s, c = call("PUT", f"/admin/courses/{c['id']}", c, tok)
    assert s == 200, c
    return c


def test_signup_login_and_phone_validation():
    s, _ = call("POST", "/signup", {"name": "A B", "phone": "123", "email": "a@b.co", "password": "longenough1"})
    assert s == 422
    tok = student()
    assert call("GET", "/me", token=tok)[1]["user"]["phone"] == "+919876543210"
    assert call("POST", "/signup", {"name": "Stu", "phone": "9876543210", "email": "S@example.com", "password": "longenough1"})[0] == 409
    assert call("POST", "/login", {"email": "s@example.com", "password": "longenough1", "portal": "admin"})[0] == 401
    assert call("POST", "/login", {"email": "admin@example.com", "password": "AdminPass12345", "portal": "student"})[1]["user"]["role"] == "admin"


def test_lockout():
    student()
    for _ in range(5):
        assert call("POST", "/login", {"email": "s@example.com", "password": "bad"})[0] == 401
    assert call("POST", "/login", {"email": "s@example.com", "password": "longenough1"})[0] == 429


def test_requires_auth_and_roles():
    assert call("GET", "/courses")[0] == 401
    tok = student()
    for m, p in (("GET", "/admin/stats"), ("POST", "/admin/courses"), ("POST", "/admin/upload")):
        assert call(m, p, {}, tok)[0] == 403
    assert call("GET", "/admin/students", token=admin())[0] == 404


def test_admin_course_crud_sanitizes_and_validates():
    a = admin()
    c = make_course(a)
    html = c["modules"][0]["lessons"][0]["blocks"][0]["html"]
    assert "script" not in html and "javascript" not in html and "Hello" in html
    assert c["modules"][0]["lessons"][0]["blocks"][1]["video_id"] == "dQw4w9WgXcQ"
    c["modules"][0]["lessons"][0]["blocks"][2]["url"] = "http://insecure.example"
    assert call("PUT", f"/admin/courses/{c['id']}", c, a)[0] == 400
    s, d = call("POST", "/admin/courses", {"title": "Empty"}, a)
    d["status"] = "published"
    assert call("PUT", f"/admin/courses/{d['id']}", d, a)[0] == 400  # nothing to publish


def test_student_flow_auto_enroll_and_resume():
    a = admin()
    c = make_course(a)
    draft = make_course(a, publish=False)
    t = student()
    items = call("GET", "/courses", token=t)[1]["items"]
    assert [i["id"] for i in items] == [c["id"]] and items[0]["started"] is False
    assert call("GET", f"/courses/{draft['id']}", token=t)[0] == 404
    co = call("GET", f"/courses/{c['id']}", token=t)[1]
    assert "progress" not in co and co["last"] is None
    assert call("GET", "/courses", token=t)[1]["items"][0]["started"] is True
    l1, l2 = [l["id"] for l in co["modules"][0]["lessons"]]
    les = call("GET", f"/courses/{c['id']}/lessons/{l1}", token=t)[1]
    assert [b["type"] for b in les["blocks"]] == ["text", "video", "embed"]
    call("GET", f"/courses/{c['id']}/lessons/{l2}", token=t)
    assert call("GET", f"/courses/{c['id']}", token=t)[1]["last"] == l2   # resumes where they left off
    assert call("POST", f"/courses/{c['id']}/lessons/{l1}/complete", {}, t)[0] == 404
    st = call("GET", "/admin/stats", token=a)[1]
    assert st["enrollments"] == 1 and st["students"] == 1


def test_upload_validation_and_file_cleanup():
    a = admin()
    assert call("POST", "/admin/upload", {"content_type": "image/svg+xml", "size": 10}, a)[0] == 400
    assert call("POST", "/admin/upload", {"content_type": "image/png", "size": 99 * 1024 * 1024}, a)[0] == 413
    s, up = call("POST", "/admin/upload", {"content_type": "image/png", "size": 100}, a)
    assert s == 200 and up["key"].startswith("uploads/") and up["method"] == "PUT"
    s, c = call("POST", "/admin/courses", {"title": "With image"}, a)
    c["modules"] = [{"title": "M", "lessons": [{"title": "L", "blocks": [{"type": "image", "key": up["key"], "alt": "x"}]}]}]
    s, c = call("PUT", f"/admin/courses/{c['id']}", c, a)
    assert s == 200 and c["modules"][0]["lessons"][0]["blocks"][0]["src"]
    c["modules"][0]["lessons"][0]["blocks"][0]["key"] = "uploads/../../etc/passwd"
    assert call("PUT", f"/admin/courses/{c['id']}", c, a)[0] == 400
    assert call("DELETE", f"/admin/courses/{c['id']}", token=a)[0] == 200
    assert call("GET", f"/admin/courses/{c['id']}", token=a)[0] == 404


def test_bundled_course_is_installed_once(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_FILES", str(tmp_path))
    h.configure(h.MemStore(), h.LocalFiles())
    a = admin()
    items = call("GET", "/courses", token=a)[1]["items"]
    assert len(items) == 1 and items[0]["lessons"] >= 1 and items[0]["status"] == "published"
    cid = items[0]["id"]
    full = call("GET", f"/admin/courses/{cid}", token=a)[1]
    first = full["modules"][0]["lessons"][0]["blocks"][0]
    assert first["src"].startswith("/files/") and (tmp_path / first["key"]).exists()
    # editing names/descriptions works on the bundled course
    full["title"], full["modules"][0]["title"] = "My renamed course", "Renamed module"
    assert call("PUT", f"/admin/courses/{cid}", full, a)[0] == 200
    assert call("GET", "/courses", token=a)[1]["items"][0]["title"] == "My renamed course"
    # a deleted sample course does not come back
    assert call("DELETE", f"/admin/courses/{cid}", token=a)[0] == 200
    assert call("GET", "/courses", token=a)[1]["items"] == []


def test_admin_creates_and_resets_accounts():
    a = admin()
    row = {"email": "stu@example.com", "password": "oldpassword1", "name": "Stu Dent"}
    assert call("POST", "/admin/users", {"users": [row]}, "bad")[0] == 401
    stok = call("POST", "/admin/users", {"users": [row]}, a)[1] and call("POST", "/login", {"email": "stu@example.com", "password": "oldpassword1"})[1]["token"]
    assert call("GET", "/me", token=stok)[1]["user"]["name"] == "Stu Dent"
    assert call("POST", "/admin/users", {"users": [row]}, stok)[0] == 403
    r = call("POST", "/admin/users", {"users": [dict(row, password="newpassword1"), {"email": "nope", "password": "x"}, {"email": "b@example.com", "password": "password123"}]}, a)[1]["results"]
    assert [x.get("status") or "err" for x in r] == ["password changed", "err", "created"]
    assert call("POST", "/login", {"email": "stu@example.com", "password": "oldpassword1"})[0] == 401
    assert call("POST", "/login", {"email": "stu@example.com", "password": "newpassword1"})[0] == 200
    assert call("POST", "/login", {"email": "b@example.com", "password": "password123"})[0] == 200
    assert call("GET", "/admin/stats", token=a)[1]["students"] == 2


def test_roster_list_and_delete():
    a = admin()
    call("POST", "/admin/users", {"users": [{"email": "r1@example.com", "password": "password111", "name": "R One"},
                                            {"email": "r2@example.com", "password": "password222"}]}, a)
    items = call("GET", "/admin/users", token=a)[1]["items"]
    assert [(i["email"], i["password"]) for i in items] == [("r1@example.com", "password111"), ("r2@example.com", "password222")]
    call("POST", "/admin/users", {"users": [{"email": "r1@example.com", "password": "changed12345"}]}, a)
    assert call("GET", "/admin/users", token=a)[1]["items"][0]["password"] == "changed12345"
    tok = call("POST", "/login", {"email": "r1@example.com", "password": "changed12345"})[1]["token"]
    assert call("GET", "/admin/users", token=tok)[0] == 403
    assert call("POST", "/admin/users/delete", {"email": "r1@example.com"}, tok)[0] == 403
    assert call("POST", "/admin/users/delete", {"email": "r1@example.com"}, a)[0] == 200
    assert call("GET", "/me", token=tok)[0] == 401
    assert call("POST", "/login", {"email": "r1@example.com", "password": "changed12345"})[0] == 401
    assert [i["email"] for i in call("GET", "/admin/users", token=a)[1]["items"]] == ["r2@example.com"]
    assert call("POST", "/admin/users/delete", {"email": "admin@example.com"}, a)[0] == 404
    assert call("GET", "/admin/stats", token=a)[1]["students"] == 1
