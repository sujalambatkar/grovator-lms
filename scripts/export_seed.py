"""Export the course(s) from a local dev data folder into api/seed/ so they ship with the repo.

    python3 scripts/export_seed.py [path-to-.localdata]

Only course structure and the files the course uses are exported. Accounts and progress are never included."""
import json
import os
import shutil
import sys

root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
data = sys.argv[1] if len(sys.argv) > 1 else os.path.join(root, ".localdata")
seed = os.path.join(root, "api", "seed")
db = {tuple(k.split("\u0000", 1)): json.loads(v["d"]) for k, v in json.load(open(os.path.join(data, "db.json"))).items()}
courses = [c for (pk, _), c in db.items() if pk == "COURSES"]
if not courses:
    sys.exit("No course found to export.")
shutil.rmtree(seed, ignore_errors=True)
os.makedirs(os.path.join(seed, "files", "uploads"))
out, keys = [], set()
for c in courses:
    lessons = {sk: d for (pk, sk), d in db.items() if pk == f"COURSE#{c['id']}"}
    out.append({"course": c, "lessons": lessons})
    keys |= {c["thumb"]} if c.get("thumb") else set()
    keys |= {b["key"] for l in lessons.values() for b in l["blocks"] if b.get("key")}
for k in sorted(keys):
    shutil.copyfile(os.path.join(data, "files", k), os.path.join(seed, "files", k))
json.dump(out, open(os.path.join(seed, "courses.json"), "w"), indent=1, ensure_ascii=False)
print(f"Exported {len(out)} course(s), {len(keys)} files -> {os.path.normpath(seed)}")
