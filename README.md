# Grovator LMS

A small learning platform for running a workshop: landing page, sign in, course catalog, lesson player and an admin panel. The whole front end is **one file, `index.html`**. The back end is one Python Lambda with DynamoDB and S3, so it costs almost nothing when idle.

**It ships with a ready-made course** ("Future Innovators: AI, IoT & Robotics Workshop", 7 lessons, 88 slides). On first run the app installs it automatically. Rename it or edit anything from the admin panel.

## Quick start (no AWS needed)

Requirements: Python 3.10+ and `pip install pytest` (only to run tests).

```bash
git clone <this repo> && cd <this repo>
python3 api/local_server.py
```

Open http://localhost:8090

| Who | How to sign in |
|---|---|
| Admin | `admin@example.com` / `AdminPass12345` (local default only) at `#/admin-login` or the normal sign-in page |
| Students | Created by the admin (see below). There is no public sign-up. |

Local data lives in `.localdata/` (git-ignored). Delete that folder to reset everything; the bundled course is re-installed.

## Everyday use

1. Sign in as admin, open **Students**, paste one line per student: `email, password, name` (name optional). New emails get an account, existing ones get a new password. The list below the form keeps every ID and password, with **Change password** and **Delete** buttons.
2. Give each student their email and password.
3. Students sign in, see the catalog, and open the course (they are enrolled automatically).
4. **Courses** lets you create, edit, publish or delete courses. Lessons can hold text, images, YouTube/Vimeo links, MP4 uploads and embedded pages. "Slide images (many)" uploads a whole exported slide deck in filename order.

## Project layout

```
index.html            built single-file front end (generated, but committed so you can use it directly)
src/index.template.html  the source you edit
build.py              src/ + logo  ->  index.html      (run after editing src/)
api/handler.py        the whole back end (Lambda handler; also used by the local server)
api/local_server.py   local dev server: serves index.html + the API on port 8090
api/seed/             the bundled course (courses.json + images), installed on first run
scripts/export_seed.py  re-export a course from .localdata into api/seed/
template.yaml         AWS SAM stack (DynamoDB, S3, Lambda, API Gateway, CloudFront)
tests/                API tests
```

## Change the default course

Edit it in the admin panel, then export it so new clones get your version:

```bash
python3 scripts/export_seed.py       # reads .localdata, rewrites api/seed/
```

## Tests

```bash
pip install pytest
python3 -m pytest -q tests
```

## Deploy to AWS (SAM)

Needs an AWS account, the AWS CLI and the SAM CLI. **This stack has not been deployed by the author yet: do a dry run in a throwaway account/stack before relying on it.**

```bash
sam build && sam deploy --guided     # asks for AdminEmail, AdminPassword, AppSecret
python3 build.py
aws s3 cp index.html s3://<SiteBucketName>/index.html --cache-control "no-cache"
```

The stack outputs `SiteUrl` (CloudFront, HTTPS). CloudFront serves `index.html` from a private bucket and forwards `/api/*` to API Gateway, so the site and API share one origin. The first request after deploy installs the bundled course (about 90 files) into S3. Choose a strong `AdminPassword`: the local default is for development only.

## How it works

* **Accounts:** email + password (scrypt). Session tokens are stored hashed in DynamoDB for 14 days. Five wrong passwords lock an email for 15 minutes.
* **Admin account:** created from `AdminEmail` / `AdminPassword` the first time it signs in.
* **Files:** the browser uploads straight to S3 (presigned POST with size and type limits). Lessons return 6-hour download links only to signed-in users.
* **Data:** one DynamoDB table (`pk`, `sk`, `d`). Locally the same code runs against a JSON file.
* **Scale:** DynamoDB on-demand plus Lambda. API Gateway is throttled at 100 requests/s (burst 200) in `template.yaml`; raise it for bigger crowds.

## Known limitations

* The admin's Students list keeps a readable copy of each password you hand out. Fine for a short event; delete the accounts afterwards.
* No password-reset email, no self-service password change, no email verification.
* The sign-up endpoint (`POST /signup`) still exists on the server although the UI no longer links to it. Remove the route in `api/handler.py` if you want accounts to be admin-created only.
* Embedded pages only show if the other site allows framing; otherwise use the "Open in new tab" link.
* Uploads are validated by declared type and size, not by file content.

## Licence

MIT, see `LICENSE`. The bundled workshop slides and logo belong to their respective owners.
