"""Grovator serverless API: one AWS Lambda (HTTP API payload v2) + DynamoDB + S3.

Runs unchanged locally with an in-memory store (see local_server.py) so it can be tested without AWS.

DynamoDB single table (pk, sk, d = JSON string, ttl optional):
  USER#<email>   PROFILE          user profile + password hash
  USER#<email>   PROG#<course>    {last}
  SESSION#<sha>  S                {email, role}                 (ttl)
  LOGIN#<email>  F                {n}                           (ttl, lockout counter)
  COURSES        <course id>      course outline (meta + modules/lessons, no blocks)
  COURSE#<id>    <lesson id>      {blocks:[...]}
  STAT#<name>    N                counters (students, enrollments:<course>)
"""
import base64
import hashlib
import hmac
import html as htmllib
import json
import os
import re
import secrets
import time
import uuid
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlparse

SESSION_SECONDS = 14 * 24 * 3600
MAX_IMAGE = 20 * 1024 * 1024
MAX_VIDEO = 2 * 1024 * 1024 * 1024
IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
VIDEO_TYPES = {"video/mp4": "mp4"}


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        self.status, self.message = status, message


# ---------------------------------------------------------------- stores
class MemStore:
    """In-memory store (tests / local dev). Optionally persisted to a JSON file."""

    def __init__(self, path: str | None = None):
        self.path, self.items = path, {}
        if path and os.path.exists(path):
            self.items = {tuple(k.split("\u0000", 1)): v for k, v in json.load(open(path)).items()}

    def _save(self):
        if self.path:
            json.dump({"\u0000".join(k): v for k, v in self.items.items()}, open(self.path, "w"))

    def get(self, pk, sk):
        it = self.items.get((pk, sk))
        if it and it.get("ttl") and it["ttl"] < time.time():
            return None
        return json.loads(it["d"]) if it else None

    def put(self, pk, sk, data, ttl=None, if_absent=False):
        if if_absent and self.get(pk, sk) is not None:
            return False
        self.items[(pk, sk)] = {"d": json.dumps(data), "ttl": ttl}
        self._save()
        return True

    def delete(self, pk, sk):
        self.items.pop((pk, sk), None)
        self._save()

    def query(self, pk):
        return [(sk, json.loads(v["d"])) for (p, sk), v in sorted(self.items.items()) if p == pk]

    def incr(self, pk, sk, n=1):
        cur = (self.get(pk, sk) or {"n": 0})["n"] + n
        self.put(pk, sk, {"n": cur})
        return cur


class DynamoStore:
    def __init__(self, table: str):
        import boto3
        self.t = boto3.resource("dynamodb").Table(table)

    def get(self, pk, sk):
        it = self.t.get_item(Key={"pk": pk, "sk": sk}).get("Item")
        if it and it.get("ttl") and int(it["ttl"]) < time.time():
            return None
        if it and "d" not in it:  # counter item created by incr()
            return {"n": int(it["n_"])}
        return json.loads(it["d"]) if it else None

    def put(self, pk, sk, data, ttl=None, if_absent=False):
        item = {"pk": pk, "sk": sk, "d": json.dumps(data)}
        if ttl:
            item["ttl"] = int(ttl)
        kw = {"ConditionExpression": "attribute_not_exists(pk)"} if if_absent else {}
        try:
            self.t.put_item(Item=item, **kw)
            return True
        except self.t.meta.client.exceptions.ConditionalCheckFailedException:
            return False

    def delete(self, pk, sk):
        self.t.delete_item(Key={"pk": pk, "sk": sk})

    def query(self, pk):
        from boto3.dynamodb.conditions import Key
        out, kw = [], {"KeyConditionExpression": Key("pk").eq(pk)}
        while True:
            r = self.t.query(**kw)
            out += [(i["sk"], json.loads(i["d"])) for i in r["Items"]]
            if "LastEvaluatedKey" not in r:
                return out
            kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]

    def incr(self, pk, sk, n=1):
        r = self.t.update_item(Key={"pk": pk, "sk": sk}, UpdateExpression="ADD n_ :n", ExpressionAttributeValues={":n": n},
                               ReturnValues="UPDATED_NEW")
        return int(r["Attributes"]["n_"])


class LocalFiles:
    def get_url(self, key):
        return f"/files/{key}"

    def upload_target(self, key, content_type, max_bytes):
        return {"url": f"/api/local-upload/{key}", "method": "PUT", "fields": None}

    def put(self, key, data, content_type):
        p = os.path.join(os.environ.get("LOCAL_FILES", ".localdata/files"), key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)

    def delete(self, key):
        p = os.path.join(os.environ.get("LOCAL_FILES", ".localdata/files"), key)
        if os.path.exists(p):
            os.remove(p)


class S3Files:
    def __init__(self, bucket: str):
        import boto3
        from botocore.config import Config
        self.bucket = bucket
        self.s3 = boto3.client("s3", config=Config(signature_version="s3v4"))

    def get_url(self, key):
        return self.s3.generate_presigned_url("get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=6 * 3600)

    def upload_target(self, key, content_type, max_bytes):
        p = self.s3.generate_presigned_post(
            self.bucket, key, Fields={"Content-Type": content_type},
            Conditions=[{"Content-Type": content_type}, ["content-length-range", 1, max_bytes]], ExpiresIn=3600)
        return {"url": p["url"], "method": "POST", "fields": p["fields"]}

    def put(self, key, data, content_type):
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type)

    def delete(self, key):
        self.s3.delete_object(Bucket=self.bucket, Key=key)


store = None
files = None


def configure(s=None, f=None):
    global store, files
    store = s or (DynamoStore(os.environ["TABLE"]) if os.environ.get("TABLE") else MemStore())
    files = f or (S3Files(os.environ["BUCKET"]) if os.environ.get("BUCKET") else LocalFiles())


SEED_DIR = os.environ.get("SEED_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "seed")
MIME = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif", "mp4": "video/mp4"}


def install_seed():
    """First run only: install the course(s) bundled in api/seed/ so a fresh deployment is not empty.
    Skipped if any course already exists or if it was installed before (so deleting the sample course sticks)."""
    f = os.path.join(SEED_DIR, "courses.json")
    if not os.path.exists(f) or store.get("META#seed", "done") or store.query("COURSES"):
        return False
    from concurrent.futures import ThreadPoolExecutor
    items = json.load(open(f))
    keys = set()
    for it in items:
        c = it["course"]
        keys |= {c["thumb"]} if c.get("thumb") else set()
        keys |= {b["key"] for l in it["lessons"].values() for b in l["blocks"] if b.get("key")}

    def up(k):
        with open(os.path.join(SEED_DIR, "files", k), "rb") as fh:
            files.put(k, fh.read(), MIME.get(k.rsplit(".", 1)[-1], "application/octet-stream"))
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(up, sorted(keys)))
    for it in items:
        for lid, d in it["lessons"].items():
            store.put(f"COURSE#{it['course']['id']}", lid, d)
        store.put("COURSES", it["course"]["id"], it["course"])
    store.put("META#seed", "done", {"at": now()})
    return True


def cfg(name, default=""):
    return os.environ.get(name, default)


# ---------------------------------------------------------------- helpers
def now() -> int:
    return int(time.time())


def new_id() -> str:
    return uuid.uuid4().hex[:10]


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"s1${salt.hex()}${h.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        _, salt, h = stored.split("$")
        got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32)
        return hmac.compare_digest(got.hex(), h)
    except (ValueError, TypeError):
        return False


def normalize_phone(raw: str) -> str:
    s = re.sub(r"[\s\-().]", "", raw or "")
    if not re.fullmatch(r"\+?\d{10,15}", s):
        raise HttpError(422, "Enter a valid phone number (10 to 15 digits, optional +country code).")
    return s


EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")


class _Clean(HTMLParser):
    ALLOWED = {"p", "br", "strong", "b", "em", "i", "u", "ul", "ol", "li", "h2", "h3", "h4", "blockquote", "code", "pre", "a", "hr"}
    VOID = {"br", "hr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.stack, self.skip = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "iframe", "object", "embed", "template"):
            self.skip += 1
            return
        if self.skip or tag not in self.ALLOWED:
            return
        extra = ""
        if tag == "a":
            href = dict(attrs).get("href") or ""
            if re.match(r"^(https?://|mailto:)", href.strip(), re.I):
                extra = f' href="{htmllib.escape(href.strip(), quote=True)}" target="_blank" rel="noopener noreferrer"'
        self.out.append(f"<{tag}{extra}>")
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in ("script", "style", "iframe", "object", "embed", "template"):
            self.skip = max(0, self.skip - 1)
            return
        if not self.skip and tag in self.stack:
            while self.stack:
                t = self.stack.pop()
                self.out.append(f"</{t}>")
                if t == tag:
                    break

    def handle_data(self, data):
        if not self.skip:
            self.out.append(htmllib.escape(data))


def clean_html(raw: str) -> str:
    p = _Clean()
    p.feed(raw or "")
    p.close()
    p.out += [f"</{t}>" for t in reversed(p.stack)]
    return "".join(p.out)


def parse_video(url: str) -> dict:
    u = urlparse((url or "").strip())
    host = (u.hostname or "").lower().removeprefix("www.")
    if u.scheme not in ("http", "https"):
        raise HttpError(400, "Enter a full YouTube or Vimeo link.")
    if host in ("youtube.com", "m.youtube.com", "youtube-nocookie.com", "youtu.be"):
        vid = None
        if host == "youtu.be":
            vid = u.path.lstrip("/").split("/")[0]
        elif u.path == "/watch":
            vid = (parse_qs(u.query).get("v") or [None])[0]
        else:
            m = re.match(r"^/(embed|shorts|live|v)/([\w-]{6,20})", u.path)
            vid = m.group(2) if m else None
        if vid and re.fullmatch(r"[\w-]{6,20}", vid):
            return {"provider": "youtube", "video_id": vid}
    if host in ("vimeo.com", "player.vimeo.com"):
        m = re.search(r"/(?:video/)?(\d{5,12})(?:/([0-9a-f]{6,20}))?", u.path)
        if m:
            out = {"provider": "vimeo", "video_id": m.group(1)}
            h = m.group(2) or (parse_qs(u.query).get("h") or [None])[0]
            if h and re.fullmatch(r"[0-9a-f]{6,20}", h):
                out["hash"] = h
            return out
    raise HttpError(400, "That doesn't look like a YouTube or Vimeo link.")


KEY_RE = re.compile(r"^uploads/[a-f0-9]{32}\.(jpg|png|webp|gif|mp4)$")


def clean_block(b: dict) -> dict:
    t, out = b.get("type"), {"id": str(b.get("id") or new_id())[:20], "type": b.get("type")}
    out["id"] = re.sub(r"[^\w-]", "", out["id"]) or new_id()
    if t == "text":
        out["html"] = clean_html(str(b.get("html", "")))[:40000]
        if not re.sub(r"<[^>]+>|\s", "", out["html"]):
            raise HttpError(400, "A text block is empty.")
    elif t == "image":
        key = str(b.get("key", ""))
        if not KEY_RE.match(key) or key.endswith(".mp4"):
            raise HttpError(400, "An image block has no uploaded image.")
        out.update(key=key, alt=str(b.get("alt") or "Slide")[:300], caption=str(b.get("caption", ""))[:500])
    elif t == "video":
        out["title"] = str(b.get("title", ""))[:200]
        if b.get("key"):
            if not KEY_RE.match(str(b["key"])) or not str(b["key"]).endswith(".mp4"):
                raise HttpError(400, "Upload an MP4 file first.")
            out.update(provider="upload", key=b["key"])
        else:
            out.update(parse_video(str(b.get("video_url", ""))), video_url=str(b.get("video_url", "")).strip()[:500])
    elif t == "embed":
        u = urlparse(str(b.get("url", "")).strip())
        if u.scheme != "https" or not u.netloc:
            raise HttpError(400, "Embedded links must be full https:// addresses.")
        out.update(url=str(b["url"]).strip()[:1000], title=str(b.get("title", ""))[:200],
                   open_mode="new_tab" if b.get("open_mode") == "new_tab" else "inline")
    else:
        raise HttpError(400, "Unknown content block type.")
    return out


def block_keys(blocks) -> set:
    return {b["key"] for b in blocks if b.get("key")}


def with_urls(blocks):
    out = []
    for b in blocks:
        b = dict(b)
        if b.get("key"):
            b["src"] = files.get_url(b["key"])
        out.append(b)
    return out


# ---------------------------------------------------------------- auth
def user_key(email):
    return f"USER#{email}"


def make_session(user) -> str:
    token = secrets.token_urlsafe(32)
    store.put(f"SESSION#{hashlib.sha256(token.encode()).hexdigest()}", "S", {"email": user["email"], "role": user["role"]},
              ttl=now() + SESSION_SECONDS)
    return token


def public_user(u):
    return {"email": u["email"], "name": u["name"], "phone": u.get("phone"), "role": u["role"]}


def current_user(req, required=True):
    auth = req["headers"].get("authorization", "")
    token = auth[7:] if auth.lower().startswith("bearer ") else ""
    s = store.get(f"SESSION#{hashlib.sha256(token.encode()).hexdigest()}", "S") if token else None
    u = store.get(user_key(s["email"]), "PROFILE") if s else None
    if not u and required:
        raise HttpError(401, "Please log in.")
    return u


def require_admin(req):
    u = current_user(req)
    if u["role"] != "admin":
        raise HttpError(403, "Admins only.")
    return u


def r_signup(req, body):
    name, email = str(body.get("name", "")).strip(), str(body.get("email", "")).strip().lower()
    pw = str(body.get("password", ""))
    if len(name) < 2 or len(name) > 100:
        raise HttpError(422, "Enter your full name.")
    if not EMAIL_RE.match(email):
        raise HttpError(422, "Enter a valid email address.")
    if len(pw) < 8 or len(pw) > 200:
        raise HttpError(422, "Password must be at least 8 characters.")
    u = {"email": email, "name": name, "phone": normalize_phone(body.get("phone", "")), "role": "student",
         "pw": hash_password(pw), "created": now()}
    if not store.put(user_key(email), "PROFILE", u, if_absent=True):
        raise HttpError(409, "An account with this email already exists. Try logging in.")
    store.incr("STAT#students", "N")
    return {"token": make_session(u), "user": public_user(u)}


def r_login(req, body):
    email, pw, portal = str(body.get("email", "")).strip().lower(), str(body.get("password", "")), body.get("portal", "student")
    fails = store.get(f"LOGIN#{email}", "F") or {"n": 0}
    if fails["n"] >= 5:
        raise HttpError(429, "Too many wrong attempts. Try again in 15 minutes.")
    u = store.get(user_key(email), "PROFILE")
    if not u and cfg("ADMIN_EMAIL") and email == cfg("ADMIN_EMAIL").lower() and cfg("ADMIN_PASSWORD") \
            and hmac.compare_digest(pw, cfg("ADMIN_PASSWORD")):
        u = {"email": email, "name": cfg("ADMIN_NAME", "Administrator"), "role": "admin", "pw": hash_password(pw), "created": now()}
        store.put(user_key(email), "PROFILE", u)
    ok = bool(u) and check_password(pw, u["pw"]) and (portal != "admin" or u["role"] == "admin")
    if not ok:
        store.put(f"LOGIN#{email}", "F", {"n": fails["n"] + 1}, ttl=now() + 900)
        raise HttpError(401, "Wrong email or password.")
    store.delete(f"LOGIN#{email}", "F")
    return {"token": make_session(u), "user": public_user(u)}


def r_logout(req, body):
    auth = req["headers"].get("authorization", "")
    if auth.lower().startswith("bearer "):
        store.delete(f"SESSION#{hashlib.sha256(auth[7:].encode()).hexdigest()}", "S")
    return {"ok": True}


def r_me(req, body):
    return {"user": public_user(current_user(req))}


# ---------------------------------------------------------------- courses
def course_outline(cid):
    c = store.get("COURSES", cid)
    if not c:
        raise HttpError(404, "Course not found.")
    return c


def lesson_count(c):
    return sum(len(m["lessons"]) for m in c["modules"])


def card(c, user):
    out = {"id": c["id"], "title": c["title"], "short": c.get("short", ""), "level": c.get("level", ""),
           "instructor": c.get("instructor", ""), "status": c["status"], "lessons": lesson_count(c),
           "thumb": files.get_url(c["thumb"]) if c.get("thumb") else None}
    if user["role"] == "student":
        p = store.get(user_key(user["email"]), f"PROG#{c['id']}")
        out.update(started=bool(p), last=(p or {}).get("last"))
    return out


def r_courses(req, body):
    u = current_user(req)
    cs = [c for _, c in store.query("COURSES")]
    if not cs and install_seed():
        cs = [c for _, c in store.query("COURSES")]
    if u["role"] != "admin":
        cs = [c for c in cs if c["status"] == "published"]
    cs.sort(key=lambda c: c.get("created", 0), reverse=True)
    return {"items": [card(c, u) for c in cs]}


def r_course(req, body, cid):
    u = current_user(req)
    c = course_outline(cid)
    if c["status"] != "published" and u["role"] != "admin":
        raise HttpError(404, "Course not found.")
    p = None
    if u["role"] == "student":
        # open access: the first time a logged-in student opens a published course they are enrolled
        if store.put(user_key(u["email"]), f"PROG#{cid}", {"last": None}, if_absent=True):
            store.incr("STAT#enrollments", cid)
        p = store.get(user_key(u["email"]), f"PROG#{cid}")
    out = {"id": c["id"], "title": c["title"], "short": c.get("short", ""), "description": c.get("description", ""),
           "preview": u["role"] == "admin", "last": (p or {}).get("last"),
           "modules": [{"id": m["id"], "title": m["title"], "lessons": [{"id": l["id"], "title": l["title"]}
                                                                          for l in m["lessons"]]} for m in c["modules"]]}
    return out


def r_lesson(req, body, cid, lid):
    u = current_user(req)
    c = course_outline(cid)
    if c["status"] != "published" and u["role"] != "admin":
        raise HttpError(404, "Course not found.")
    if not any(l["id"] == lid for m in c["modules"] for l in m["lessons"]):
        raise HttpError(404, "Lesson not found.")
    if u["role"] == "student":
        p = store.get(user_key(u["email"]), f"PROG#{cid}")
        if p is None:  # lesson opened directly: enroll as well
            r_course(req, None, cid)
            p = store.get(user_key(u["email"]), f"PROG#{cid}")
        if p.get("last") != lid:
            p["last"] = lid
            store.put(user_key(u["email"]), f"PROG#{cid}", p)
    return {"id": lid, "blocks": with_urls((store.get(f"COURSE#{cid}", lid) or {"blocks": []})["blocks"])}


# ---------------------------------------------------------------- admin
def full_course(cid):
    c = course_outline(cid)
    out = json.loads(json.dumps(c))
    for m in out["modules"]:
        for l in m["lessons"]:
            l["blocks"] = with_urls((store.get(f"COURSE#{cid}", l["id"]) or {"blocks": []})["blocks"])
    out["thumb_url"] = files.get_url(c["thumb"]) if c.get("thumb") else None
    return out


def r_admin_course_get(req, body, cid):
    require_admin(req)
    return full_course(cid)


def r_admin_create(req, body):
    require_admin(req)
    title = str(body.get("title", "")).strip()
    if len(title) < 3:
        raise HttpError(422, "Enter a course title (at least 3 characters).")
    c = {"id": new_id(), "title": title[:200], "short": "", "description": "", "level": "All levels", "instructor": "",
         "status": "draft", "thumb": None, "modules": [], "created": now()}
    store.put("COURSES", c["id"], c)
    return full_course(c["id"])


def r_admin_save(req, body, cid):
    require_admin(req)
    old = course_outline(cid)
    title = str(body.get("title", "")).strip()
    if len(title) < 3:
        raise HttpError(422, "Enter a course title (at least 3 characters).")
    status = "published" if body.get("status") == "published" else "draft"
    thumb = body.get("thumb") or None
    if thumb and not (KEY_RE.match(str(thumb)) and not str(thumb).endswith(".mp4")):
        raise HttpError(400, "Invalid thumbnail.")
    mods_in = body.get("modules") or []
    if len(mods_in) > 60:
        raise HttpError(400, "Too many modules.")
    modules, lessons = [], {}
    seen = set()
    for m in mods_in:
        ls = []
        for l in (m.get("lessons") or [])[:200]:
            lid = re.sub(r"[^\w-]", "", str(l.get("id") or "")) or new_id()
            if lid in seen:
                lid = new_id()
            seen.add(lid)
            blocks = [clean_block(b) for b in (l.get("blocks") or [])[:400]]
            ids = set()
            for b in blocks:
                if b["id"] in ids:
                    b["id"] = new_id()
                ids.add(b["id"])
            lessons[lid] = blocks
            ls.append({"id": lid, "title": str(l.get("title", "Untitled lesson")).strip()[:200] or "Untitled lesson"})
        mid = re.sub(r"[^\w-]", "", str(m.get("id") or "")) or new_id()
        modules.append({"id": mid, "title": str(m.get("title", "Untitled module")).strip()[:200] or "Untitled module", "lessons": ls})
    if status == "published" and not any(lessons.values()):
        raise HttpError(400, "Add content to at least one lesson before publishing.")
    c = {"id": cid, "title": title[:200], "short": str(body.get("short", ""))[:300], "description": str(body.get("description", ""))[:5000],
         "level": str(body.get("level", "All levels"))[:40], "instructor": str(body.get("instructor", ""))[:100], "status": status,
         "thumb": thumb, "modules": modules, "created": old.get("created", now())}
    old_keys = {old["thumb"]} if old.get("thumb") else set()
    for _, d in store.query(f"COURSE#{cid}"):
        old_keys |= block_keys(d["blocks"])
    existing = dict(store.query(f"COURSE#{cid}"))
    for lid, blocks in lessons.items():
        if existing.get(lid) != {"blocks": blocks}:
            store.put(f"COURSE#{cid}", lid, {"blocks": blocks})
    for lid in set(existing) - set(lessons):
        store.delete(f"COURSE#{cid}", lid)
    store.put("COURSES", cid, c)
    new_keys = ({thumb} if thumb else set()).union(*[block_keys(b) for b in lessons.values()]) if lessons else ({thumb} if thumb else set())
    for k in old_keys - new_keys:
        files.delete(k)
    return full_course(cid)


def r_admin_delete(req, body, cid):
    require_admin(req)
    c = course_outline(cid)
    keys = {c["thumb"]} if c.get("thumb") else set()
    for lid, d in store.query(f"COURSE#{cid}"):
        keys |= block_keys(d["blocks"])
        store.delete(f"COURSE#{cid}", lid)
    store.delete("COURSES", cid)
    for k in keys:
        files.delete(k)
    return {"ok": True}


def r_admin_upload(req, body):
    require_admin(req)
    ct, size = str(body.get("content_type", "")), int(body.get("size") or 0)
    if ct in IMAGE_TYPES:
        ext, mx = IMAGE_TYPES[ct], MAX_IMAGE
    elif ct in VIDEO_TYPES:
        ext, mx = VIDEO_TYPES[ct], MAX_VIDEO
    else:
        raise HttpError(400, "Only JPG, PNG, WebP, GIF images and MP4 videos can be uploaded.")
    if size <= 0 or size > mx:
        raise HttpError(413, f"File must be between 1 byte and {mx // (1024 * 1024)} MB.")
    key = f"uploads/{uuid.uuid4().hex}.{ext}"
    return {"key": key, "url_preview": files.get_url(key), **files.upload_target(key, ct, mx)}


def r_admin_stats(req, body):
    require_admin(req)
    cs = [c for _, c in store.query("COURSES")]
    rows = []
    for c in cs:
        enr = (store.get("STAT#enrollments", c["id"]) or {"n": 0})["n"]
        rows.append({"id": c["id"], "title": c["title"], "status": c["status"], "enrolled": enr})
    return {"students": (store.get("STAT#students", "N") or {"n": 0})["n"],
            "courses": len(cs), "published": sum(1 for c in cs if c["status"] == "published"),
            "lessons": sum(lesson_count(c) for c in cs), "enrollments": sum(r["enrolled"] for r in rows), "courses_stats": rows}


def r_admin_users(req, body):
    """Create student accounts or reset passwords. Body: {"users": [{"email","password","name"?}, ...]} (max 1000)."""
    require_admin(req)
    rows = body.get("users")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 1000:
        raise HttpError(422, "Send between 1 and 1000 accounts.")
    out = []
    for r in rows:
        email, pw = str(r.get("email", "")).strip().lower(), str(r.get("password", ""))
        res = {"email": email}
        if not EMAIL_RE.match(email):
            res["error"] = "Not a valid email."
        elif len(pw) < 8 or len(pw) > 200:
            res["error"] = "Password must be at least 8 characters."
        else:
            u = store.get(user_key(email), "PROFILE")
            if u:
                u["pw"] = hash_password(pw)
                store.put(user_key(email), "PROFILE", u)
                res["status"] = "password changed"
            else:
                name = str(r.get("name", "")).strip()[:100] or email.split("@")[0]
                store.put(user_key(email), "PROFILE", {"email": email, "name": name, "phone": "", "role": "student",
                                                         "pw": hash_password(pw), "created": now()})
                store.incr("STAT#students", "N")
                res["status"] = "created"
            store.delete(f"LOGIN#{email}", "F")  # clears any lockout
            prof = store.get(user_key(email), "PROFILE")
            # admin-visible copy of the password the admin handed out (shown on the Students page)
            store.put("ROSTER", email, {"email": email, "name": prof["name"], "password": pw, "created": prof.get("created", now())})
        out.append(res)
    return {"results": out}


def r_admin_users_list(req, body):
    require_admin(req)
    return {"items": sorted((d for _, d in store.query("ROSTER")), key=lambda d: d["email"])}


def r_admin_user_delete(req, body):
    require_admin(req)
    email = str(body.get("email", "")).strip().lower()
    u = store.get(user_key(email), "PROFILE")
    if not u or u["role"] != "student":
        raise HttpError(404, "No student with that email.")
    for sk, _ in store.query(user_key(email)):
        if sk.startswith("PROG#"):
            store.incr("STAT#enrollments", sk[5:], -1)
        store.delete(user_key(email), sk)
    store.delete("ROSTER", email)
    store.delete(f"LOGIN#{email}", "F")
    store.incr("STAT#students", "N", -1)
    return {"ok": True}


ROUTES = [
    ("POST", r"/signup", r_signup), ("POST", r"/login", r_login), ("POST", r"/logout", r_logout), ("GET", r"/me", r_me),
    ("GET", r"/courses", r_courses), ("GET", r"/courses/(\w+)", r_course),
    ("GET", r"/courses/(\w+)/lessons/([\w-]+)", r_lesson), 
    ("GET", r"/admin/stats", r_admin_stats), ("POST", r"/admin/users", r_admin_users), ("GET", r"/admin/users", r_admin_users_list),
    ("POST", r"/admin/users/delete", r_admin_user_delete), ("POST", r"/admin/courses", r_admin_create),
    ("GET", r"/admin/courses/(\w+)", r_admin_course_get), ("PUT", r"/admin/courses/(\w+)", r_admin_save),
    ("DELETE", r"/admin/courses/(\w+)", r_admin_delete), ("POST", r"/admin/upload", r_admin_upload),
]


def respond(status, body, headers=None):
    h = {"content-type": "application/json", "cache-control": "no-store", "x-content-type-options": "nosniff"}
    h.update(headers or {})
    return {"statusCode": status, "headers": h, "body": json.dumps(body)}


def handler(event, context=None):
    if store is None:
        configure()
    http = event.get("requestContext", {}).get("http", {})
    method, path = http.get("method", event.get("httpMethod", "GET")), event.get("rawPath", event.get("path", "/"))
    path = path[4:] if path.startswith("/api/") else path
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode()
    try:
        body = json.loads(raw) if raw else {}
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        return respond(400, {"detail": "Invalid request."})
    req = {"headers": headers}
    try:
        for m, pat, fn in ROUTES:
            mt = re.fullmatch(pat, path.rstrip("/") or "/")
            if m == method and mt:
                return respond(200, fn(req, body, *mt.groups()))
        return respond(404, {"detail": "Not found."})
    except HttpError as e:
        return respond(e.status, {"detail": e.message})
    except (TypeError, ValueError, KeyError):
        return respond(400, {"detail": "Invalid request."})
