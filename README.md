# Career Compass

A local-first Flask/SQLite recruitment and career-intelligence MVP. It has separate candidate, company, and administrator portals. Recommendation and answer-scoring logic is deterministic Python; there is no external AI service and no automated hiring decision.

## Run locally

Requires Python 3.10+.

```powershell
cd D:\Desktop\000
py -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:CAREER_COMPASS_SECRET = "set-a-long-random-secret-for-this-install"
& .\.venv\Scripts\python.exe -m flask --app app seed-demo
& .\.venv\Scripts\python.exe app.py
```

Open `http://127.0.0.1:5000`. A stable local secret is also generated inside the ignored `instance/secret.key` if `CAREER_COMPASS_SECRET` is omitted. For HTTPS deployment, set `COOKIE_SECURE=true`; this MVP is not production-hardened.

SQLite and private uploads live under `instance/`. Uploaded files are validated by extension and basic file structure, capped at 5 MB, and served as downloads. Validation is not malware scanning or document sanitization.

## Demo accounts

Run `flask --app app seed-demo` to create fictional sample accounts and data. The command is idempotent for the seeded identities.

| Portal | Email | Password |
|---|---|---|
| Administrator | `admin@careercompass.local` | `CompassAdmin!26` |
| Company recruiter | `recruiter@careercompass.local` | `CompassRecruiter!26` |
| Candidate: Avery Demo | `avery@candidate.local` | `CompassCandidate!26` |
| Candidate: Jordan Demo | `jordan@candidate.local` | `CompassCandidate!26` |
| Candidate: Casey Demo | `casey@candidate.local` | `CompassCandidate!26` |

These are public demo credentials. Never expose a demo instance to the internet or reuse them in deployment.

## Product workflows

### Candidate

Register or sign in, maintain profile details and a private CV (with explicit storage consent), browse open roles, inspect transparent skill overlap, and submit separate profile/CV sharing consent. CVs are not parsed or sent to an AI service. Submission preserves a profile snapshot and copies the exact CV file for that application. The dashboard shows applications, assessments, history, and deterministic job/career suggestions. Candidates can review completed rubrics, export JSON, track roadmap milestones, and delete their account and stored files.

### Company / recruiter

Create a company workspace, publish role-specific jobs, search/filter/sort/paginate applicants, compare up to four applicants using consistent criteria, inspect submitted profile snapshots and CVs, review assessment answers, add private notes, and manage the application lifecycle. Status changes and score corrections are audit logged and candidates receive status notifications.

### Administrator

Review platform counts, accounts, jobs, role-specific ten-question templates, reports and recent audit activity. Admins can disable/enable accounts, moderate reported jobs, change job states, configure rubric templates and configure application retention.

## Assessment and matching boundaries

- Each role has a configurable 45-minute default assessment: 7 role-related and 3 professional scenario questions. An administrator may change the limit (5–180 minutes) and edit the question JSON while preserving the 7/3 structure. Each job pins its template snapshot at publication so candidates applying to the same job receive consistent criteria; open assessment sessions also preserve their question snapshot.
- Questions are served one at a time. The server enforces the deadline, current question, one-time answer storage, and immutable final submission. Server elapsed time is stored per question, shown as context, and never affects the score.
- Multiple-choice scoring uses a keyed answer. Text scoring is a documented lexical/completeness rubric aid. It does not establish technical ability, communication quality, personality, intelligence, or job performance. Recruiters must review evidence and can correct a score with a required reason; corrections are auditable.
- “Demonstrated” in the career gap tool means listed in the candidate profile, not independently verified. Matching scores are required-skill text overlap and do not rank candidates or predict suitability. Experience/education notes are textual explanations only.
- CV parsing, extracted-skill claims, video analysis, LLM evaluation, job simulation, and adaptive tests are not implemented. The product does not pretend deterministic rules are AI.
- Current company workspaces have one owner account. Multi-member company workspaces and permissions are a later phase.

## Privacy, security, and retention

The app uses Werkzeug password hashing, CSRF tokens, role-checked routes, company ownership checks, secure session cookie settings, basic security headers, private upload paths, and database-backed login throttling. Candidate export is JSON and includes profile/application records, answers, activity, notifications, progress, and uploaded CV contents encoded in the export. Candidate deletion removes profile, applications, assessment data, notifications, and associated resume copies; a minimal administrative deletion audit event remains with its user reference detached. A documented legal hold blocks candidate account deletion until an administrator releases it; held applications are excluded from expiry cleanup.

Admins configure an application-retention period (default 365 days, allowed range 30–3650). To explicitly remove expired application snapshots and their copied CV files, run:

```powershell
& .\.venv\Scripts\python.exe -m flask --app app purge-expired
```

This is an operator-triggered cleanup, not a scheduled retention service. Confirm legal holds, backups, and applicable recordkeeping requirements before running it. Do not add production candidate data before a formal privacy/security review, backup policy, and operational retention schedule are in place.

## Tests

```powershell
& .\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Tests cover role boundaries, hashing, CSRF, throttling, upload validation, immutable snapshots and CV copies, assessment timing/state/immutability, company isolation, private notes, exports/deletion, demo seeding, and deterministic career logic.

## Project structure

```text
app.py                 Flask routes, SQLite schema, access control and workflows
career_logic.py        Local transparent match, skill-gap, roadmap and rubric functions
templates/             Candidate, recruiter, admin and public Jinja pages
static/app.css         Responsive shared visual system and focus states
static/app.js          Small progressive-enhancement behaviors
tests/test_app.py      Flask integration and business-logic tests
instance/              Runtime database, stable local secret and private uploads (ignored)
```

## Known limitations / next steps

This is a local MVP, not an enterprise hiring system. Before production, add versioned migrations, a PostgreSQL deployment path, transactional email/notifications, robust email validation and verification, password reset, multi-member companies, operational monitoring, malware scanning, configurable lawful retention/holds, accessibility testing with assistive technology, and fairness/privacy review. Assessment rubrics and demo questions require validation by job-domain experts. No legal or compliance suitability is implied.
