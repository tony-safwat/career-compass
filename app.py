from __future__ import annotations

import base64
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import time
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

from flask import (
    Flask, abort, flash, g, make_response, redirect, render_template, request,
    session, url_for, send_from_directory,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from career_logic import learning_plan, match_job, recommend_careers, score_answer, skill_gap

BASE_DIR = Path(__file__).resolve().parent
MAX_RESUME_SIZE = 5 * 1024 * 1024
STAGES = ("Applied", "Under Review", "Assessment Pending", "Assessment Completed",
          "Shortlisted", "Interview", "Accepted", "Rejected")
ROLE_SKILLS = {
    "Frontend Developer": ["JavaScript", "HTML", "CSS", "Accessibility", "React"],
    "Backend Developer": ["Python", "APIs", "SQL", "Testing", "Security"],
    "Full-stack Developer": ["JavaScript", "Python", "APIs", "SQL", "Testing"],
    "Data Analyst": ["SQL", "Python", "Statistics", "Data visualization", "Communication"],
    "AI Engineer": ["Python", "Statistics", "Machine learning", "Data preparation", "Evaluation"],
    "Cybersecurity Analyst": ["Networking", "Linux", "Threat analysis", "Incident response", "Scripting"],
    "Product Designer": ["Research", "Interaction design", "Prototyping", "Accessibility", "Figma"],
}
BEHAVIORAL = [
    ("Describe a time you worked through an ambiguous task. What steps did you take?",
     ["context", "action", "result"]),
    ("How do you respond when a teammate disagrees with your approach?",
     ["listen", "evidence", "tradeoff"]),
    ("Describe a mistake or setback and what you changed afterward.",
     ["ownership", "learning", "change"]),
]


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(value=None):
    return (value or now()).isoformat()


def make_questions(role):
    questions = []
    skills = ROLE_SKILLS.get(role, ROLE_SKILLS["Full-stack Developer"])
    for index in range(7):
        skill = skills[index % len(skills)]
        if index == 0:
            questions.append({
                "id": f"t{index+1}", "kind": "multiple_choice", "category": "technical",
                "prompt": f"Which practice is most appropriate when applying {skill} in a production system?",
                "choices": ["Validate inputs and test expected behavior", "Skip tests to ship faster",
                            "Store secrets in source code", "Ignore accessibility and errors"],
                "correct_choice": "0", "rubric_keywords": [],
                "competency": skill, "required_level": "Foundational",
            })
        else:
            questions.append({
                "id": f"t{index+1}", "kind": "short_answer" if index % 2 else "scenario",
                "category": "technical",
                "prompt": f"Explain how you would approach a role-related task involving {skill}. Include a decision and how you would verify the result.",
                "choices": [], "correct_choice": "", "rubric_keywords": [skill, "test", "tradeoff"],
                "competency": skill, "required_level": "Applied",
            })
    for index, (prompt, terms) in enumerate(BEHAVIORAL, 1):
        questions.append({
            "id": f"b{index}", "kind": "scenario", "category": "behavioral",
            "prompt": prompt, "choices": [], "correct_choice": "", "rubric_keywords": terms,
            "competency": ("Communication", "Collaboration", "Learning")[(index - 1) % 3],
            "required_level": "Applied",
        })
    return questions


def valid_assessment_questions(questions):
    if not isinstance(questions, list) or len(questions) != 10:
        return False
    if sum(isinstance(q, dict) and q.get("category") == "technical" for q in questions) != 7:
        return False
    if sum(isinstance(q, dict) and q.get("category") == "behavioral" for q in questions) != 3:
        return False
    ids = []
    for question in questions:
        if not isinstance(question, dict):
            return False
        qid, prompt, kind = question.get("id"), question.get("prompt"), question.get("kind")
        if (not isinstance(qid, str) or not qid or len(qid) > 40
                or not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 1200
                or kind not in ("multiple_choice", "short_answer", "scenario")
                or question.get("category") not in ("technical", "behavioral")):
            return False
        ids.append(qid)
        if kind == "multiple_choice":
            choices = question.get("choices")
            correct = str(question.get("correct_choice", ""))
            if (not isinstance(choices, list) or not 2 <= len(choices) <= 8
                    or not all(isinstance(choice, str) and 0 < len(choice) <= 500 for choice in choices)
                    or correct not in [str(i) for i in range(len(choices))]):
                return False
        keywords = question.get("rubric_keywords", [])
        if not isinstance(keywords, list) or not all(isinstance(item, str) and len(item) <= 80 for item in keywords):
            return False
    return len(ids) == len(set(ids))


def assessment_category_scores(answers, questions):
    categories = {"technical": [], "behavioral": []}
    question_categories = {q["id"]: q["category"] for q in questions}
    for answer in answers:
        category = question_categories.get(answer["question_id"])
        if category in categories:
            categories[category].append(answer["score"])
    return {
        category: round(sum(scores) / len(scores)) if scores else None
        for category, scores in categories.items()
    }


def db_conn():
    if "db" not in g:
        g.db = sqlite3.connect(current_app_config("DATABASE"))
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


def current_app_config(key):
    from flask import current_app
    return current_app.config[key]


def initialize_database(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('candidate','company','admin')),
          name TEXT NOT NULL, email TEXT NOT NULL UNIQUE COLLATE NOCASE,
          password_hash TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS candidate_profiles(
          user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
          phone TEXT NOT NULL DEFAULT '', location TEXT NOT NULL DEFAULT '',
          education TEXT NOT NULL DEFAULT '', experience TEXT NOT NULL DEFAULT '',
          skills TEXT NOT NULL DEFAULT '', desired_role TEXT NOT NULL DEFAULT '',
          resume_filename TEXT, resume_original_name TEXT, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS companies(
          id INTEGER PRIMARY KEY, owner_user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
          name TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS jobs(
          id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
          title TEXT NOT NULL, category TEXT NOT NULL, location TEXT NOT NULL DEFAULT '',
          description TEXT NOT NULL, required_skills TEXT NOT NULL, experience_requirement TEXT NOT NULL DEFAULT '',
          education_requirement TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'Open',
          assessment_template_id INTEGER REFERENCES assessment_templates(id),
          assessment_questions_json TEXT, assessment_time_limit INTEGER,
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS applications(
          id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
          candidate_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          status TEXT NOT NULL DEFAULT 'Applied', created_at TEXT NOT NULL, consent_at TEXT NOT NULL,
          profile_snapshot TEXT NOT NULL, legal_hold INTEGER NOT NULL DEFAULT 0,
          legal_hold_reason TEXT NOT NULL DEFAULT '', UNIQUE(job_id,candidate_id)
        );
        CREATE TABLE IF NOT EXISTS assessment_templates(
          id INTEGER PRIMARY KEY, role TEXT NOT NULL UNIQUE, time_limit_minutes INTEGER NOT NULL,
          questions_json TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS assessment_sessions(
          id INTEGER PRIMARY KEY, application_id INTEGER NOT NULL UNIQUE REFERENCES applications(id) ON DELETE CASCADE,
          template_id INTEGER NOT NULL REFERENCES assessment_templates(id),
          started_at TEXT NOT NULL, deadline_at TEXT NOT NULL, submitted_at TEXT,
          status TEXT NOT NULL DEFAULT 'in_progress', total_score INTEGER,
          current_question_index INTEGER NOT NULL DEFAULT 0, question_started_at TEXT,
          template_snapshot TEXT
        );
        CREATE TABLE IF NOT EXISTS assessment_answers(
          id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES assessment_sessions(id) ON DELETE CASCADE,
          question_id TEXT NOT NULL, answer TEXT NOT NULL, score INTEGER NOT NULL,
          evidence TEXT NOT NULL, explanation TEXT NOT NULL, rubric TEXT NOT NULL,
          duration_seconds INTEGER NOT NULL DEFAULT 0,
          UNIQUE(session_id,question_id)
        );
        CREATE TABLE IF NOT EXISTS evaluation_reviews(
          id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES assessment_sessions(id) ON DELETE CASCADE,
          reviewer_id INTEGER NOT NULL REFERENCES users(id), question_id TEXT NOT NULL,
          old_score INTEGER NOT NULL, new_score INTEGER NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS recruiter_notes(
          id INTEGER PRIMARY KEY, application_id INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
          author_id INTEGER NOT NULL REFERENCES users(id), body TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS application_events(
          id INTEGER PRIMARY KEY, application_id INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
          actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
          event_type TEXT NOT NULL, old_status TEXT, new_status TEXT,
          message TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS audit_logs(
          id INTEGER PRIMARY KEY, actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
          action TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id INTEGER,
          details TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS notifications(
          id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          message TEXT NOT NULL, href TEXT NOT NULL, created_at TEXT NOT NULL, read_at TEXT
        );
        CREATE TABLE IF NOT EXISTS login_attempts(
          id INTEGER PRIMARY KEY, identity TEXT NOT NULL, attempted_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS roadmap_progress(
          user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          role TEXT NOT NULL, objective TEXT NOT NULL, completed_at TEXT,
          PRIMARY KEY(user_id,role,objective)
        );
        CREATE TABLE IF NOT EXISTS content_reports(
          id INTEGER PRIMARY KEY, reporter_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
          job_id INTEGER REFERENCES jobs(id) ON DELETE CASCADE, reason TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS app_settings(
          key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_jobs_company_status ON jobs(company_id,status,created_at);
        CREATE INDEX IF NOT EXISTS ix_app_candidate_created ON applications(candidate_id,created_at);
        CREATE INDEX IF NOT EXISTS ix_app_job_status ON applications(job_id,status,created_at);
        CREATE INDEX IF NOT EXISTS ix_notifications_user ON notifications(user_id,read_at,created_at);
        CREATE INDEX IF NOT EXISTS ix_audit_created ON audit_logs(created_at);
        """)
        session_columns = {row[1] for row in db.execute("PRAGMA table_info(assessment_sessions)")}
        if "current_question_index" not in session_columns:
            db.execute("ALTER TABLE assessment_sessions ADD COLUMN current_question_index INTEGER NOT NULL DEFAULT 0")
        if "question_started_at" not in session_columns:
            db.execute("ALTER TABLE assessment_sessions ADD COLUMN question_started_at TEXT")
        if "template_snapshot" not in session_columns:
            db.execute("ALTER TABLE assessment_sessions ADD COLUMN template_snapshot TEXT")
        job_columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
        if "assessment_template_id" not in job_columns:
            db.execute("ALTER TABLE jobs ADD COLUMN assessment_template_id INTEGER REFERENCES assessment_templates(id)")
        if "assessment_questions_json" not in job_columns:
            db.execute("ALTER TABLE jobs ADD COLUMN assessment_questions_json TEXT")
        if "assessment_time_limit" not in job_columns:
            db.execute("ALTER TABLE jobs ADD COLUMN assessment_time_limit INTEGER")
        answer_columns = {row[1] for row in db.execute("PRAGMA table_info(assessment_answers)")}
        if "duration_seconds" not in answer_columns:
            db.execute("ALTER TABLE assessment_answers ADD COLUMN duration_seconds INTEGER NOT NULL DEFAULT 0")
        application_columns = {row[1] for row in db.execute("PRAGMA table_info(applications)")}
        if "legal_hold" not in application_columns:
            db.execute("ALTER TABLE applications ADD COLUMN legal_hold INTEGER NOT NULL DEFAULT 0")
        if "legal_hold_reason" not in application_columns:
            db.execute("ALTER TABLE applications ADD COLUMN legal_hold_reason TEXT NOT NULL DEFAULT ''")
        db.commit()


def audit(action, entity_type, entity_id=None, details=""):
    db_conn().execute(
        "INSERT INTO audit_logs(actor_id,action,entity_type,entity_id,details,created_at) VALUES(?,?,?,?,?,?)",
        (session.get("user_id"), action, entity_type, entity_id, details[:1000], iso()),
    )


def notify(user_id, message, href):
    db_conn().execute(
        "INSERT INTO notifications(user_id,message,href,created_at) VALUES(?,?,?,?)",
        (user_id, message[:300], href, iso()),
    )


def application_event(application_id, event_type, message="", old_status=None, new_status=None):
    db_conn().execute(
        "INSERT INTO application_events(application_id,actor_id,event_type,old_status,new_status,message,created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (application_id, session.get("user_id"), event_type, old_status, new_status, message[:500], iso()),
    )


def user_by_id(user_id):
    if not user_id:
        return None
    return db_conn().execute(
        "SELECT id,role,name,email,active FROM users WHERE id=?", (user_id,)
    ).fetchone()


def login_required(*roles):
    def decorator(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            user = user_by_id(session.get("user_id"))
            if not user or not user["active"]:
                session.clear()
                return redirect(url_for("login"))
            if roles and user["role"] not in roles:
                abort(403)
            g.user = user
            return fn(*args, **kwargs)
        return wrapped
    return decorator


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    instance = Path(app.instance_path)
    instance.mkdir(parents=True, exist_ok=True)
    secret = os.environ.get("CAREER_COMPASS_SECRET")
    if not secret:
        secret_file = instance / "secret.key"
        if not secret_file.exists():
            secret_file.write_text(secrets.token_hex(32), encoding="utf-8")
        secret = secret_file.read_text(encoding="utf-8").strip()
    app.config.update(
        SECRET_KEY=secret, DATABASE=str(instance / "career_compass.sqlite3"),
        UPLOAD_FOLDER=str(instance / "private_uploads"), MAX_CONTENT_LENGTH=MAX_RESUME_SIZE + 128 * 1024,
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "").lower() == "true",
        ASSESSMENT_MINUTES=45,
    )
    if test_config:
        app.config.update(test_config)
    Path(app.config["UPLOAD_FOLDER"]).mkdir(parents=True, exist_ok=True)
    initialize_database(app.config["DATABASE"])
    with closing(sqlite3.connect(app.config["DATABASE"])) as initial_db:
        for role in ROLE_SKILLS:
            initial_db.execute(
                "INSERT OR IGNORE INTO assessment_templates(role,time_limit_minutes,questions_json,updated_at) VALUES(?,?,?,?)",
                (role, app.config["ASSESSMENT_MINUTES"], json.dumps(make_questions(role)), iso()),
            )
        initial_db.commit()

    @app.before_request
    def csrf_protect():
        if request.method == "POST":
            token = request.form.get("csrf_token", "")
            if not token or not secrets.compare_digest(token, session.get("csrf_token", "")):
                abort(400, "Invalid or expired form token.")

    @app.context_processor
    def common_context():
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        user = user_by_id(session.get("user_id"))
        notifications = []
        if user:
            notifications = db_conn().execute(
                "SELECT * FROM notifications WHERE user_id=? ORDER BY created_at DESC LIMIT 5",
                (user["id"],),
            ).fetchall()
        return {"csrf_token": session["csrf_token"], "viewer": user, "notifications": notifications}

    @app.after_request
    def headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Content-Security-Policy", "default-src 'self'; style-src 'self'; img-src 'self' data:")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        return response

    @app.teardown_appcontext
    def close_db(_error=None):
        connection = g.pop("db", None)
        if connection:
            connection.close()

    @app.errorhandler(413)
    def too_large(_error):
        flash("Resume exceeds the 5 MB limit.", "error")
        destination = "candidate_profile" if session.get("user_id") else "jobs"
        return redirect(url_for(destination))

    @app.get("/")
    def landing():
        return render_template("landing.html")

    @app.route("/register/<role>", methods=["GET", "POST"])
    def register(role):
        if role not in ("candidate", "company"):
            abort(404)
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            company_name = request.form.get("company_name", "").strip()
            valid_email = bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email))
            if not name or len(name) > 120 or not valid_email or len(email) > 254 or len(password) < 12:
                flash("Enter a valid name and email. Passwords must be at least 12 characters.", "error")
            elif role == "company" and (not company_name or len(company_name) > 160):
                flash("Company name is required (160 characters maximum).", "error")
            else:
                db = db_conn()
                try:
                    cur = db.execute("INSERT INTO users(role,name,email,password_hash,created_at) VALUES(?,?,?,?,?)",
                                     (role, name, email, generate_password_hash(password), iso()))
                    uid = cur.lastrowid
                    if role == "candidate":
                        db.execute("INSERT INTO candidate_profiles(user_id,updated_at) VALUES(?,?)", (uid, iso()))
                    else:
                        db.execute("INSERT INTO companies(owner_user_id,name,created_at) VALUES(?,?,?)",
                                   (uid, company_name, iso()))
                    db.commit()
                except sqlite3.IntegrityError:
                    flash("That email is already registered.", "error")
                else:
                    session.clear()
                    session.update(user_id=uid, csrf_token=secrets.token_urlsafe(32))
                    return redirect(url_for("candidate_dashboard" if role == "candidate" else "recruiter_dashboard"))
        return render_template("auth.html", mode="register", role=role)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            ip = request.remote_addr or "unknown"
            key = f"{ip}:{email}"[:350]
            db = db_conn()
            cutoff = int(time.time()) - 900
            db.execute("DELETE FROM login_attempts WHERE attempted_at<?", (cutoff,))
            count = db.execute("SELECT count(*) FROM login_attempts WHERE identity=? AND attempted_at>=?",
                               (key, cutoff)).fetchone()[0]
            if count >= 5:
                flash("Too many sign-in attempts. Try again in 15 minutes.", "error")
                return render_template("auth.html", mode="login", role="")
            user = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
            if not user or not user["active"] or not check_password_hash(user["password_hash"], password):
                db.execute("INSERT INTO login_attempts(identity,attempted_at) VALUES(?,?)", (key, int(time.time())))
                db.commit()
                flash("Email or password is incorrect.", "error")
            else:
                db.execute("DELETE FROM login_attempts WHERE identity=?", (key,))
                db.commit()
                session.clear()
                session.update(user_id=user["id"], csrf_token=secrets.token_urlsafe(32))
                target = {"candidate": "candidate_dashboard", "company": "recruiter_dashboard", "admin": "admin_dashboard"}[user["role"]]
                return redirect(url_for(target))
        return render_template("auth.html", mode="login", role="")

    @app.post("/logout")
    @login_required()
    def logout():
        session.clear()
        return redirect(url_for("landing"))

    @app.get("/candidate")
    @login_required("candidate")
    def candidate_dashboard():
        db = db_conn()
        profile = db.execute("SELECT * FROM candidate_profiles WHERE user_id=?", (g.user["id"],)).fetchone()
        apps = db.execute(
            "SELECT a.*,j.title,j.category,j.location,c.name company_name,s.id session_id,s.status assessment_status,s.total_score "
            "FROM applications a JOIN jobs j ON j.id=a.job_id JOIN companies c ON c.id=j.company_id "
            "LEFT JOIN assessment_sessions s ON s.application_id=a.id WHERE a.candidate_id=? ORDER BY a.created_at DESC",
            (g.user["id"],),
        ).fetchall()
        events = db.execute(
            "SELECT e.*,j.title FROM application_events e JOIN applications a ON a.id=e.application_id "
            "JOIN jobs j ON j.id=a.job_id WHERE a.candidate_id=? ORDER BY e.created_at DESC LIMIT 20",
            (g.user["id"],),
        ).fetchall()
        open_jobs = db.execute(
            "SELECT j.*,c.name company_name FROM jobs j JOIN companies c ON c.id=j.company_id "
            "WHERE j.status='Open' ORDER BY j.created_at DESC", ()
        ).fetchall()
        recommendations = []
        for job in open_jobs:
            result = match_job(dict(profile), dict(job))
            recommendations.append({**dict(job), **result})
        recommendations.sort(key=lambda j: (-j["score"], j["title"]))
        return render_template(
            "candidate_dashboard.html", profile=profile, applications=apps,
            completion=profile_completion(profile), recommendations=recommendations[:5],
            careers=recommend_careers(profile["skills"]), events=events,
        )

    def profile_completion(profile):
        fields = ["phone", "location", "education", "experience", "skills", "desired_role", "resume_filename"]
        return round(sum(bool(profile[key]) for key in fields) * 100 / len(fields))

    @app.route("/candidate/profile", methods=["GET", "POST"])
    @login_required("candidate")
    def candidate_profile():
        db = db_conn()
        profile = db.execute("SELECT * FROM candidate_profiles WHERE user_id=?", (g.user["id"],)).fetchone()
        if request.method == "POST":
            values = {k: request.form.get(k, "").strip() for k in
                      ("phone", "location", "education", "experience", "skills", "desired_role")}
            limits = {"phone": 60, "location": 120, "education": 3000, "experience": 5000, "skills": 1200, "desired_role": 120}
            if any(len(values[k]) > limit for k, limit in limits.items()):
                flash("One or more fields exceed the allowed length.", "error")
                return redirect(url_for("candidate_profile"))
            if values["desired_role"] and values["desired_role"] not in ROLE_SKILLS:
                flash("Choose a supported role from the list.", "error")
                return redirect(url_for("candidate_profile"))
            upload = request.files.get("resume")
            filename, original = profile["resume_filename"], profile["resume_original_name"]
            if upload and upload.filename:
                if request.form.get("cv_storage_consent") != "yes":
                    flash("Consent is required to store this CV. You may save your profile without uploading it.", "error")
                    return redirect(url_for("candidate_profile"))
                error = validate_upload(upload)
                if error:
                    flash(error, "error")
                    return redirect(url_for("candidate_profile"))
                original = secure_filename(upload.filename)[:160]
                filename = secrets.token_hex(16) + Path(original).suffix.lower()
                upload.save(Path(app.config["UPLOAD_FOLDER"]) / filename)
            db.execute("UPDATE candidate_profiles SET phone=?,location=?,education=?,experience=?,skills=?,desired_role=?,resume_filename=?,resume_original_name=?,updated_at=? WHERE user_id=?",
                       (*values.values(), filename, original, iso(), g.user["id"]))
            db.commit()
            if upload and upload.filename and profile["resume_filename"]:
                (Path(app.config["UPLOAD_FOLDER"]) / profile["resume_filename"]).unlink(missing_ok=True)
            flash("Profile saved. Existing applications retain their submitted snapshot.", "success")
            return redirect(url_for("candidate_profile"))
        return render_template("candidate_profile.html", profile=profile)

    @app.get("/candidate/resume")
    @login_required("candidate")
    def own_resume():
        profile = db_conn().execute("SELECT * FROM candidate_profiles WHERE user_id=?", (g.user["id"],)).fetchone()
        if not profile["resume_filename"]:
            abort(404)
        return send_from_directory(app.config["UPLOAD_FOLDER"], profile["resume_filename"],
                                  as_attachment=True, download_name=profile["resume_original_name"])

    @app.get("/jobs")
    def jobs():
        rows = db_conn().execute("SELECT j.*,c.name company_name FROM jobs j JOIN companies c ON c.id=j.company_id WHERE j.status='Open' ORDER BY j.created_at DESC").fetchall()
        profile = None
        if session.get("user_id"):
            user = user_by_id(session["user_id"])
            if user and user["role"] == "candidate":
                profile = db_conn().execute("SELECT * FROM candidate_profiles WHERE user_id=?", (user["id"],)).fetchone()
        listed = []
        for row in rows:
            item = dict(row)
            item["match"] = match_job(dict(profile), item) if profile else None
            listed.append(item)
        return render_template("jobs.html", jobs=listed)

    @app.post("/jobs/<int:job_id>/apply")
    @login_required("candidate")
    def apply(job_id):
        db = db_conn()
        job = db.execute("SELECT j.*,c.name company_name FROM jobs j JOIN companies c ON c.id=j.company_id WHERE j.id=? AND j.status='Open'", (job_id,)).fetchone()
        if not job:
            abort(404)
        profile = db.execute("SELECT * FROM candidate_profiles WHERE user_id=?", (g.user["id"],)).fetchone()
        if request.form.get("share_profile") != "yes" or request.form.get("share_cv") != "yes":
            flash("Confirm both profile sharing and CV sharing (if available) to apply.", "error")
            return redirect(url_for("jobs"))
        snapshot = {k: profile[k] for k in ("phone", "location", "education", "experience", "skills", "desired_role", "resume_original_name")}
        snapshot.update(candidate_name=g.user["name"], candidate_email=g.user["email"], cv_shared=bool(profile["resume_filename"]))
        copied_resume = None
        if profile["resume_filename"]:
            source = Path(app.config["UPLOAD_FOLDER"]) / profile["resume_filename"]
            copied_resume = f"application-{secrets.token_hex(16)}{source.suffix.lower()}"
            shutil.copyfile(source, Path(app.config["UPLOAD_FOLDER"]) / copied_resume)
        snapshot["resume_filename"] = copied_resume
        try:
            cur = db.execute("INSERT INTO applications(job_id,candidate_id,status,created_at,consent_at,profile_snapshot) VALUES(?,?,'Applied',?,?,?)",
                             (job_id, g.user["id"], iso(), iso(), json.dumps(snapshot)))
            application_id = cur.lastrowid
            application_event(application_id, "submitted", "Application submitted.", None, "Applied")
            notify(g.user["id"], f"Application submitted: {job['title']}", url_for("candidate_dashboard"))
            audit("application_submitted", "application", application_id, f"job={job_id}; profile and CV sharing consented")
            db.commit()
        except sqlite3.IntegrityError:
            if copied_resume:
                (Path(app.config["UPLOAD_FOLDER"]) / copied_resume).unlink(missing_ok=True)
            flash("You already applied to this job.", "error")
            return redirect(url_for("jobs"))
        flash("Application submitted. Your profile and CV snapshot are preserved for this application.", "success")
        return redirect(url_for("candidate_dashboard"))

    @app.get("/candidate/career")
    @login_required("candidate")
    def career_intelligence():
        profile = db_conn().execute("SELECT * FROM candidate_profiles WHERE user_id=?", (g.user["id"],)).fetchone()
        roles = list(ROLE_SKILLS)
        target = request.args.get("role", profile["desired_role"] or roles[0])
        if target not in roles:
            target = roles[0]
        gap = skill_gap(profile["skills"], ROLE_SKILLS[target])
        progress = db_conn().execute(
            "SELECT objective,completed_at FROM roadmap_progress WHERE user_id=? AND role=?",
            (g.user["id"], target),
        ).fetchall()
        progress_map = {row["objective"]: bool(row["completed_at"]) for row in progress}
        return render_template("career.html", recommendations=recommend_careers(profile["skills"]),
                               gap=gap, roadmap=learning_plan(profile["skills"], target),
                               roles=roles, selected_role=target, progress_map=progress_map)

    @app.post("/candidate/career/progress")
    @login_required("candidate")
    def save_roadmap_progress():
        role = request.form.get("role", "")
        objective = request.form.get("objective", "")
        completed = request.form.get("completed") == "yes"
        if role not in ROLE_SKILLS:
            abort(400)
        profile = db_conn().execute("SELECT skills FROM candidate_profiles WHERE user_id=?", (g.user["id"],)).fetchone()
        allowed = {x["objective"] for x in learning_plan(profile["skills"], role)}
        if objective not in allowed:
            abort(400)
        db_conn().execute(
            "INSERT INTO roadmap_progress(user_id,role,objective,completed_at) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id,role,objective) DO UPDATE SET completed_at=excluded.completed_at",
            (g.user["id"], role, objective, iso() if completed else None),
        )
        db_conn().commit()
        return redirect(url_for("career_intelligence", role=role))

    @app.route("/assessment/<int:application_id>", methods=["GET", "POST"])
    @login_required("candidate")
    def assessment(application_id):
        db = db_conn()
        application = db.execute("SELECT a.*,j.category,j.title,j.assessment_template_id,"
                                 "j.assessment_questions_json,j.assessment_time_limit "
                                 "FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.id=? AND a.candidate_id=?",
                                 (application_id, g.user["id"])).fetchone()
        if not application:
            abort(404)
        row = db.execute("SELECT * FROM assessment_sessions WHERE application_id=?", (application_id,)).fetchone()
        if not row:
            template = (db.execute("SELECT * FROM assessment_templates WHERE id=? AND active=1",
                                   (application["assessment_template_id"],)).fetchone()
                        if application["assessment_template_id"] else None)
            if not template:
                template = db.execute("SELECT * FROM assessment_templates WHERE role=? AND active=1",
                                      (application["category"],)).fetchone()
            if not template:
                flash("No assessment template is available for this role.", "error")
                return redirect(url_for("candidate_dashboard"))
            question_snapshot = application["assessment_questions_json"] or template["questions_json"]
            time_limit = application["assessment_time_limit"] or template["time_limit_minutes"]
            started = now()
            deadline = started + timedelta(minutes=time_limit)
            cur = db.execute("INSERT INTO assessment_sessions(application_id,template_id,started_at,deadline_at,question_started_at,template_snapshot) VALUES(?,?,?,?,?,?)",
                             (application_id, template["id"], iso(started), iso(deadline), iso(started),
                              question_snapshot))
            row = db.execute("SELECT * FROM assessment_sessions WHERE id=?", (cur.lastrowid,)).fetchone()
            changed = db.execute("UPDATE applications SET status='Assessment Pending' WHERE id=? AND status='Applied'", (application_id,))
            if changed.rowcount:
                application_event(application_id, "status_changed", "Assessment started.", "Applied", "Assessment Pending")
            audit("assessment_started", "assessment_session", row["id"], f"application={application_id}")
            notify(g.user["id"], f"Assessment available: {application['title']}",
                   url_for("assessment", application_id=application_id))
            db.commit()
        template = db.execute("SELECT * FROM assessment_templates WHERE id=?", (row["template_id"],)).fetchone()
        questions = json.loads(row["template_snapshot"] or template["questions_json"])
        if row["submitted_at"]:
            answers = db.execute("SELECT * FROM assessment_answers WHERE session_id=? ORDER BY id", (row["id"],)).fetchall()
            total_duration = max(0, int((datetime.fromisoformat(row["submitted_at"]) -
                                         datetime.fromisoformat(row["started_at"])).total_seconds()))
            return render_template("assessment_result.html", application=application, session=row,
                                   answers=answers, questions=questions,
                                   total_duration_seconds=total_duration,
                                   category_scores=assessment_category_scores(answers, questions))
        if row["status"] == "expired" or now() > datetime.fromisoformat(row["deadline_at"]):
            if row["status"] != "expired":
                db.execute("UPDATE assessment_sessions SET status='expired' WHERE id=?", (row["id"],))
                audit("assessment_expired", "assessment_session", row["id"])
                db.commit()
            flash("Assessment deadline passed; contact the recruiter to request a review.", "error")
            return redirect(url_for("candidate_dashboard"))
        if request.method == "POST":
            index = row["current_question_index"]
            if index < 0 or index >= len(questions):
                abort(400, "Assessment question state is invalid.")
            question = questions[index]
            question_id = request.form.get("question_id", "")
            answer = request.form.get("answer", "").strip()
            if question_id != question["id"]:
                abort(400, "This question is not the current assessment question.")
            if not answer or len(answer) > 4000:
                abort(400, "Provide an answer up to 4,000 characters.")
            if question["kind"] == "multiple_choice" and answer not in [str(i) for i in range(len(question["choices"]))]:
                abort(400, "Invalid multiple-choice answer.")
            started_at = datetime.fromisoformat(row["question_started_at"] or row["started_at"])
            duration = max(0, min(10800, int((now() - started_at).total_seconds())))
            scored = score_answer(question, answer)
            db.execute(
                "INSERT INTO assessment_answers(session_id,question_id,answer,score,evidence,explanation,rubric,duration_seconds) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (row["id"], question["id"], answer, scored["score"], scored["evidence"],
                 scored["explanation"], scored["rubric"], duration),
            )
            next_index = index + 1
            if next_index < len(questions):
                db.execute("UPDATE assessment_sessions SET current_question_index=?,question_started_at=? WHERE id=? AND submitted_at IS NULL",
                           (next_index, iso(), row["id"]))
                db.commit()
                return redirect(url_for("assessment", application_id=application_id))
            scores = [r["score"] for r in db.execute(
                "SELECT score FROM assessment_answers WHERE session_id=?", (row["id"],)
            ).fetchall()]
            total = round(sum(scores) / len(scores)) if scores else 0
            submitted = iso()
            db.execute("UPDATE assessment_sessions SET submitted_at=?,status='submitted',total_score=?,current_question_index=? WHERE id=? AND submitted_at IS NULL",
                       (submitted, total, next_index, row["id"]))
            db.execute("UPDATE applications SET status='Assessment Completed' WHERE id=?", (application_id,))
            notify(g.user["id"], f"Assessment submitted: {application['title']}", url_for("candidate_dashboard"))
            audit("assessment_submitted", "assessment_session", row["id"], f"score={total}")
            application_event(application_id, "assessment_completed", "Assessment submitted.",
                              None, "Assessment Completed")
            db.commit()
            return redirect(url_for("assessment", application_id=application_id))
        return render_template("assessment.html", application=application, session=row,
                               question=questions[row["current_question_index"]],
                               question_number=row["current_question_index"] + 1,
                               total_questions=len(questions))

    @app.get("/assessment/<int:application_id>/resume")
    @login_required("company", "admin")
    def application_resume(application_id):
        db = db_conn()
        row = db.execute("SELECT a.profile_snapshot,j.company_id FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (application_id,)).fetchone()
        if not row:
            abort(404)
        if g.user["role"] == "company":
            company = db.execute("SELECT id FROM companies WHERE owner_user_id=?", (g.user["id"],)).fetchone()
            if not company or company["id"] != row["company_id"]:
                abort(404)
        snapshot = json.loads(row["profile_snapshot"])
        filename = snapshot.get("resume_filename")
        if not filename:
            abort(404)
        return send_from_directory(app.config["UPLOAD_FOLDER"], filename, as_attachment=True,
                                  download_name=snapshot.get("resume_original_name") or "resume")

    @app.get("/company")
    @login_required("company")
    def recruiter_dashboard():
        db = db_conn()
        company = db.execute("SELECT * FROM companies WHERE owner_user_id=?", (g.user["id"],)).fetchone()
        stats = db.execute("SELECT count(DISTINCT j.id) jobs,count(a.id) applicants,"
                           "sum(CASE WHEN a.status='Applied' THEN 1 ELSE 0 END) new,"
                           "sum(CASE WHEN a.status='Assessment Pending' THEN 1 ELSE 0 END) pending,"
                           "sum(CASE WHEN a.status='Assessment Completed' THEN 1 ELSE 0 END) completed,"
                           "sum(CASE WHEN a.status='Shortlisted' THEN 1 ELSE 0 END) shortlisted,"
                           "sum(CASE WHEN a.status='Interview' THEN 1 ELSE 0 END) interview,"
                           "sum(CASE WHEN a.status='Rejected' THEN 1 ELSE 0 END) rejected "
                           "FROM jobs j LEFT JOIN applications a ON a.job_id=j.id WHERE j.company_id=?",
                           (company["id"],)).fetchone()
        trends = db.execute(
            "SELECT substr(a.created_at,1,10) day,count(*) count FROM applications a "
            "JOIN jobs j ON j.id=a.job_id WHERE j.company_id=? "
            "AND a.created_at>=? GROUP BY day ORDER BY day",
            (company["id"], iso(now() - timedelta(days=30))),
        ).fetchall()
        performance = db.execute(
            "SELECT j.id,j.title,j.status,count(a.id) applicants,"
            "sum(CASE WHEN s.status='submitted' THEN 1 ELSE 0 END) completed "
            "FROM jobs j LEFT JOIN applications a ON a.job_id=j.id "
            "LEFT JOIN assessment_sessions s ON s.application_id=a.id "
            "WHERE j.company_id=? GROUP BY j.id ORDER BY applicants DESC,j.created_at DESC LIMIT 8",
            (company["id"],),
        ).fetchall()
        return render_template("recruiter_dashboard.html", company=company, stats=stats,
                               trends=trends, performance=performance)

    @app.route("/company/jobs/new", methods=["GET", "POST"])
    @login_required("company")
    def create_job():
        if request.method == "POST":
            title = request.form.get("title", "").strip()
            category = request.form.get("category", "")
            description = request.form.get("description", "").strip()
            skills = request.form.get("required_skills", "").strip()
            if not title or len(title) > 160 or category not in ROLE_SKILLS or not description or len(description) > 8000 or not skills or len(skills) > 1200:
                flash("Complete valid job details and choose a supported role category.", "error")
            else:
                company = db_conn().execute("SELECT id FROM companies WHERE owner_user_id=?", (g.user["id"],)).fetchone()
                assessment_template = db_conn().execute(
                    "SELECT * FROM assessment_templates WHERE role=? AND active=1", (category,)
                ).fetchone()
                if not assessment_template:
                    flash("No active assessment template exists for this role.", "error")
                    return render_template("job_form.html", roles=list(ROLE_SKILLS))
                cur = db_conn().execute(
                    "INSERT INTO jobs(company_id,title,category,location,description,required_skills,"
                    "experience_requirement,education_requirement,assessment_template_id,"
                    "assessment_questions_json,assessment_time_limit,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (company["id"], title, category, request.form.get("location", "")[:120],
                     description, skills, request.form.get("experience_requirement", "")[:500],
                     request.form.get("education_requirement", "")[:500],
                     assessment_template["id"], assessment_template["questions_json"],
                     assessment_template["time_limit_minutes"], iso()),
                )
                posted_job = db_conn().execute("SELECT * FROM jobs WHERE id=?", (cur.lastrowid,)).fetchone()
                for candidate_profile in db_conn().execute("SELECT * FROM candidate_profiles").fetchall():
                    match = match_job(dict(candidate_profile), dict(posted_job))
                    if match["gap"]["demonstrated"] or match["gap"]["partial"]:
                        notify(candidate_profile["user_id"],
                               f"New role may overlap with skills you listed: {title}",
                               url_for("jobs"))
                db_conn().commit()
                audit("job_created", "job", cur.lastrowid)
                db_conn().commit()
                return redirect(url_for("recruiter_jobs"))
        return render_template("job_form.html", roles=list(ROLE_SKILLS))

    @app.get("/company/jobs")
    @login_required("company")
    def recruiter_jobs():
        company = db_conn().execute("SELECT id FROM companies WHERE owner_user_id=?", (g.user["id"],)).fetchone()
        rows = db_conn().execute("SELECT j.*,count(a.id) applicants FROM jobs j LEFT JOIN applications a ON a.job_id=j.id WHERE j.company_id=? GROUP BY j.id ORDER BY j.created_at DESC",
                                 (company["id"],)).fetchall()
        return render_template("recruiter_jobs.html", jobs=rows)

    @app.get("/company/jobs/<int:job_id>/applicants")
    @login_required("company")
    def applicants(job_id):
        db = db_conn()
        company = db.execute("SELECT id FROM companies WHERE owner_user_id=?", (g.user["id"],)).fetchone()
        job = db.execute("SELECT * FROM jobs WHERE id=? AND company_id=?", (job_id, company["id"])).fetchone()
        if not job:
            abort(404)
        search = request.args.get("q", "").strip()[:100]
        status = request.args.get("status", "")
        sort = request.args.get("sort", "newest")
        order_by = {
            "newest": "a.created_at DESC",
            "oldest": "a.created_at ASC",
            "name": "u.name COLLATE NOCASE ASC",
            "status": "a.status COLLATE NOCASE ASC, a.created_at DESC",
            "score": "s.total_score DESC, a.created_at DESC",
        }.get(sort, "a.created_at DESC")
        page = max(1, min(100000, request.args.get("page", 1, type=int)))
        where, params = ["a.job_id=?"], [job_id]
        if search:
            where.append("(u.name LIKE ? OR u.email LIKE ? OR p.skills LIKE ?)")
            params.extend([f"%{search}%"] * 3)
        if status in STAGES:
            where.append("a.status=?")
            params.append(status)
        count = db.execute("SELECT count(*) FROM applications a JOIN users u ON u.id=a.candidate_id JOIN candidate_profiles p ON p.user_id=u.id WHERE " + " AND ".join(where), params).fetchone()[0]
        rows = db.execute("SELECT a.*,u.name,u.email,s.id session_id,s.status assessment_status,s.total_score FROM applications a JOIN users u ON u.id=a.candidate_id LEFT JOIN assessment_sessions s ON s.application_id=a.id WHERE " + " AND ".join(where) + " ORDER BY " + order_by + " LIMIT 20 OFFSET ?",
                           (*params, (page-1)*20)).fetchall()
        return render_template("applicants.html", job=job, applications=rows, stages=STAGES,
                               q=search, status=status, sort=sort, page=page,
                               pages=max(1, (count+19)//20), count=count)

    @app.get("/company/application/<int:application_id>")
    @login_required("company")
    def application_detail(application_id):
        db = db_conn()
        company = db.execute("SELECT id FROM companies WHERE owner_user_id=?", (g.user["id"],)).fetchone()
        row = db.execute("SELECT a.*,j.title,j.category,j.id job_id FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.id=? AND j.company_id=?",
                         (application_id, company["id"])).fetchone()
        if not row:
            abort(404)
        snap = json.loads(row["profile_snapshot"])
        sess = db.execute("SELECT * FROM assessment_sessions WHERE application_id=?", (application_id,)).fetchone()
        answers = []
        if sess:
            qmap = {}
            if sess["template_snapshot"]:
                qmap = {q["id"]: q for q in json.loads(sess["template_snapshot"])}
            elif sess["template_id"]:
                tpl = db.execute("SELECT questions_json FROM assessment_templates WHERE id=?", (sess["template_id"],)).fetchone()
                qmap = {q["id"]: q for q in json.loads(tpl["questions_json"])}
            for ans in db.execute("SELECT * FROM assessment_answers WHERE session_id=? ORDER BY id", (sess["id"],)).fetchall():
                answers.append({**dict(ans), "question": qmap.get(ans["question_id"], {})})
        notes = db.execute("SELECT n.*,u.name author FROM recruiter_notes n JOIN users u ON u.id=n.author_id WHERE application_id=? ORDER BY n.created_at DESC", (application_id,)).fetchall()
        reviews = []
        if sess:
            reviews = db.execute(
                "SELECT r.*,u.name reviewer_name FROM evaluation_reviews r JOIN users u ON u.id=r.reviewer_id "
                "WHERE r.session_id=? ORDER BY r.id DESC", (sess["id"],)
            ).fetchall()
        return render_template("application_detail.html", application=row, snapshot=snap,
                               assessment=sess, answers=answers, notes=notes, reviews=reviews, stages=STAGES)

    @app.post("/company/application/<int:application_id>/status")
    @login_required("company")
    def update_status(application_id):
        db = db_conn()
        company = db.execute("SELECT id FROM companies WHERE owner_user_id=?", (g.user["id"],)).fetchone()
        approw = db.execute("SELECT a.*,j.company_id FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.id=? AND j.company_id=?", (application_id, company["id"])).fetchone()
        if not approw:
            abort(404)
        status = request.form.get("status", "")
        if status not in STAGES:
            abort(400)
        previous = approw["status"]
        db.execute("UPDATE applications SET status=? WHERE id=?", (status, application_id))
        application_event(application_id, "status_changed", "Recruiter updated the application stage.",
                          previous, status)
        audit("application_status_changed", "application", application_id, f"{previous} -> {status}")
        db.execute("INSERT INTO notifications(user_id,message,href,created_at) VALUES(?,?,?,?)",
                   (approw["candidate_id"], f"Application status updated to {status}.",
                    url_for("candidate_dashboard"), iso()))
        db.commit()
        return redirect(url_for("application_detail", application_id=application_id))

    @app.post("/company/application/<int:application_id>/note")
    @login_required("company")
    def recruiter_note(application_id):
        db = db_conn()
        company = db.execute("SELECT id FROM companies WHERE owner_user_id=?", (g.user["id"],)).fetchone()
        allowed = db.execute("SELECT 1 FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.id=? AND j.company_id=?", (application_id, company["id"])).fetchone()
        body = request.form.get("body", "").strip()
        if not allowed:
            abort(404)
        if not body or len(body) > 2000:
            abort(400)
        db.execute("INSERT INTO recruiter_notes(application_id,author_id,body,created_at) VALUES(?,?,?,?)",
                   (application_id, g.user["id"], body, iso()))
        audit("recruiter_note_added", "application", application_id)
        db.commit()
        return redirect(url_for("application_detail", application_id=application_id))

    @app.post("/company/assessment/<int:session_id>/review")
    @login_required("company")
    def review_assessment(session_id):
        db = db_conn()
        company = db.execute("SELECT id FROM companies WHERE owner_user_id=?", (g.user["id"],)).fetchone()
        row = db.execute("SELECT s.*,j.company_id FROM assessment_sessions s JOIN applications a ON a.id=s.application_id JOIN jobs j ON j.id=a.job_id WHERE s.id=? AND j.company_id=?",
                         (session_id, company["id"])).fetchone()
        if not row:
            abort(404)
        qid = request.form.get("question_id", "")
        try:
            new_score = int(request.form.get("score", ""))
        except ValueError:
            abort(400)
        reason = request.form.get("reason", "").strip()
        answer = db.execute("SELECT * FROM assessment_answers WHERE session_id=? AND question_id=?", (session_id, qid)).fetchone()
        if not answer or not reason or len(reason) > 1000 or not 0 <= new_score <= 100:
            abort(400)
        db.execute("INSERT INTO evaluation_reviews(session_id,reviewer_id,question_id,old_score,new_score,reason,created_at) VALUES(?,?,?,?,?,?,?)",
                   (session_id, g.user["id"], qid, answer["score"], new_score, reason, iso()))
        db.execute("UPDATE assessment_answers SET score=? WHERE id=?", (new_score, answer["id"]))
        db.execute("UPDATE assessment_sessions SET total_score=(SELECT round(avg(score)) FROM assessment_answers WHERE session_id=?) WHERE id=?", (session_id, session_id))
        audit("evaluation_corrected", "assessment_session", session_id, f"question={qid}; {answer['score']}->{new_score}; reason={reason}")
        db.commit()
        return redirect(request.referrer or url_for("recruiter_dashboard"))

    @app.get("/candidate/export")
    @login_required("candidate")
    def export_data():
        db = db_conn()
        profile = dict(db.execute("SELECT * FROM candidate_profiles WHERE user_id=?", (g.user["id"],)).fetchone())
        files = {}
        if profile.get("resume_filename"):
            path = Path(app.config["UPLOAD_FOLDER"]) / profile["resume_filename"]
            if path.is_file():
                files["current_resume"] = {
                    "filename": profile.get("resume_original_name") or "resume",
                    "content_base64": base64.b64encode(path.read_bytes()).decode("ascii"),
                }
        applications = []
        rows = db.execute(
            "SELECT a.id,a.status,a.created_at,a.consent_at,a.profile_snapshot,j.title,j.category "
            "FROM applications a JOIN jobs j ON j.id=a.job_id WHERE candidate_id=? ORDER BY a.created_at",
            (g.user["id"],),
        ).fetchall()
        for approw in rows:
            application = dict(approw)
            snapshot = json.loads(application["profile_snapshot"])
            filename = snapshot.get("resume_filename")
            if filename:
                path = Path(app.config["UPLOAD_FOLDER"]) / Path(filename).name
                if path.is_file():
                    files[f"application_{application['id']}_resume"] = {
                        "filename": snapshot.get("resume_original_name") or "resume",
                        "content_base64": base64.b64encode(path.read_bytes()).decode("ascii"),
                    }
            assessment = db.execute(
                "SELECT id,status,started_at,deadline_at,submitted_at,total_score,template_snapshot "
                "FROM assessment_sessions WHERE application_id=?", (application["id"],)
            ).fetchone()
            application["assessment"] = dict(assessment) if assessment else None
            if assessment:
                application["answers"] = [dict(row) for row in db.execute(
                    "SELECT question_id,answer,score,evidence,explanation,rubric,duration_seconds "
                    "FROM assessment_answers WHERE session_id=? ORDER BY id", (assessment["id"],)
                ).fetchall()]
            applications.append(application)
        events = [dict(row) for row in db.execute(
            "SELECT e.event_type,e.old_status,e.new_status,e.message,e.created_at,j.title "
            "FROM application_events e JOIN applications a ON a.id=e.application_id "
            "JOIN jobs j ON j.id=a.job_id WHERE a.candidate_id=? ORDER BY e.created_at",
            (g.user["id"],),
        ).fetchall()]
        notifications = [dict(row) for row in db.execute(
            "SELECT message,href,created_at,read_at FROM notifications WHERE user_id=? ORDER BY created_at",
            (g.user["id"],),
        ).fetchall()]
        progress = [dict(row) for row in db.execute(
            "SELECT role,objective,completed_at FROM roadmap_progress WHERE user_id=?",
            (g.user["id"],),
        ).fetchall()]
        payload = json.dumps({
            "account": {"name": g.user["name"], "email": g.user["email"]},
            "profile": profile, "applications": applications, "activity": events,
            "notifications": notifications, "learning_progress": progress, "files": files,
        }, ensure_ascii=False, indent=2)
        response = make_response(payload)
        response.headers["Content-Type"] = "application/json; charset=utf-8"
        response.headers["Content-Disposition"] = "attachment; filename=career-compass-export.json"
        return response

    @app.post("/candidate/delete")
    @login_required("candidate")
    def delete_account():
        if request.form.get("confirm") != "DELETE":
            abort(400, "Type DELETE to confirm account removal.")
        db = db_conn()
        uid = g.user["id"]
        if db.execute("SELECT 1 FROM applications WHERE candidate_id=? AND legal_hold=1", (uid,)).fetchone():
            abort(409, "An application is subject to a documented legal hold. Held records cannot be deleted until an administrator releases the hold; contact the platform administrator.")
        profile = db.execute("SELECT resume_filename FROM candidate_profiles WHERE user_id=?", (uid,)).fetchone()
        appfiles = db.execute("SELECT profile_snapshot FROM applications WHERE candidate_id=?", (uid,)).fetchall()
        filenames = {profile["resume_filename"]} if profile and profile["resume_filename"] else set()
        for row in appfiles:
            snap = json.loads(row["profile_snapshot"])
            if snap.get("resume_filename"):
                filenames.add(snap["resume_filename"])
        audit("candidate_account_deleted", "user", uid, "Candidate account and related application data deleted by request")
        db.execute("DELETE FROM users WHERE id=?", (uid,))
        db.commit()
        for filename in filenames:
            (Path(app.config["UPLOAD_FOLDER"]) / Path(filename).name).unlink(missing_ok=True)
        session.clear()
        return redirect(url_for("landing"))

    @app.post("/notifications/read")
    @login_required()
    def mark_notifications_read():
        db_conn().execute("UPDATE notifications SET read_at=? WHERE user_id=? AND read_at IS NULL", (iso(), g.user["id"]))
        db_conn().commit()
        return redirect(request.referrer or url_for("landing"))

    @app.get("/company/compare")
    @login_required("company")
    def compare_candidates():
        job_id = request.args.get("job", type=int)
        ids = request.args.getlist("application", type=int)[:4]
        company = db_conn().execute("SELECT id FROM companies WHERE owner_user_id=?", (g.user["id"],)).fetchone()
        if not job_id or len(ids) < 2:
            flash("Select a job and at least two applicants to compare.", "error")
            return redirect(url_for("recruiter_jobs"))
        placeholders = ",".join("?" for _ in ids)
        rows = db_conn().execute(f"SELECT a.*,u.name,s.total_score,s.status assessment_status,j.required_skills FROM applications a JOIN jobs j ON j.id=a.job_id JOIN users u ON u.id=a.candidate_id LEFT JOIN assessment_sessions s ON s.application_id=a.id WHERE j.company_id=? AND a.job_id=? AND a.id IN ({placeholders})",
                                 (company["id"], job_id, *ids)).fetchall()
        if len(rows) != len(ids):
            abort(404)
        compared = []
        for row in rows:
            snapshot = json.loads(row["profile_snapshot"])
            compared.append({
                **dict(row), "snapshot": snapshot,
                "skills": skill_gap(snapshot.get("skills"), row["required_skills"]),
            })
        return render_template("compare.html", applications=compared)

    @app.get("/admin")
    @login_required("admin")
    def admin_dashboard():
        db = db_conn()
        stats = {
            "users": db.execute("SELECT count(*) FROM users").fetchone()[0],
            "companies": db.execute("SELECT count(*) FROM companies").fetchone()[0],
            "jobs": db.execute("SELECT count(*) FROM jobs").fetchone()[0],
            "applications": db.execute("SELECT count(*) FROM applications").fetchone()[0],
            "assessments": db.execute("SELECT count(*) FROM assessment_sessions").fetchone()[0],
        }
        users = db.execute("SELECT id,role,name,email,active,created_at FROM users ORDER BY id DESC LIMIT 30").fetchall()
        logs = db.execute("SELECT l.*,u.name actor_name FROM audit_logs l LEFT JOIN users u ON u.id=l.actor_id ORDER BY l.id DESC LIMIT 50").fetchall()
        templates = db.execute("SELECT id,role,time_limit_minutes,active,questions_json FROM assessment_templates ORDER BY role").fetchall()
        jobs = db.execute("SELECT j.id,j.title,j.status,c.name company_name FROM jobs j JOIN companies c ON c.id=j.company_id ORDER BY j.id DESC LIMIT 50").fetchall()
        reports = db.execute("SELECT r.*,j.title job_title FROM content_reports r LEFT JOIN jobs j ON j.id=r.job_id ORDER BY r.id DESC LIMIT 30").fetchall()
        settings = {r["key"]: r["value"] for r in db.execute("SELECT key,value FROM app_settings")}
        settings.setdefault("application_retention_days", "365")
        held_apps = db.execute(
            "SELECT a.id,a.status,a.legal_hold,a.legal_hold_reason,u.name candidate_name,j.title "
            "FROM applications a JOIN users u ON u.id=a.candidate_id JOIN jobs j ON j.id=a.job_id "
            "ORDER BY a.created_at DESC LIMIT 50"
        ).fetchall()
        return render_template("admin_dashboard.html", stats=stats, users=users, logs=logs,
                               templates=templates, jobs=jobs, reports=reports, settings=settings,
                               held_apps=held_apps)

    @app.post("/admin/settings/retention")
    @login_required("admin")
    def admin_retention():
        try:
            days = int(request.form.get("application_retention_days", ""))
        except ValueError:
            abort(400)
        if days < 30 or days > 3650:
            abort(400, "Retention period must be between 30 and 3650 days.")
        db_conn().execute("INSERT INTO app_settings(key,value,updated_at) VALUES('application_retention_days',?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                          (str(days), iso()))
        audit("retention_policy_changed", "setting", None, f"application_retention_days={days}")
        db_conn().commit()
        return redirect(url_for("admin_dashboard"))

    @app.post("/admin/application/<int:application_id>/hold")
    @login_required("admin")
    def admin_application_hold(application_id):
        db = db_conn()
        approw = db.execute("SELECT legal_hold FROM applications WHERE id=?", (application_id,)).fetchone()
        if not approw:
            abort(404)
        hold = request.form.get("hold") == "yes"
        reason = request.form.get("reason", "").strip()
        if hold and (not reason or len(reason) > 1000):
            abort(400, "A documented reason is required for a legal hold.")
        db.execute("UPDATE applications SET legal_hold=?,legal_hold_reason=? WHERE id=?",
                   (1 if hold else 0, reason if hold else "", application_id))
        audit("application_legal_hold_changed", "application", application_id,
              f"hold={int(hold)}; reason={reason}")
        db.commit()
        return redirect(url_for("admin_dashboard"))

    @app.post("/admin/user/<int:user_id>/active")
    @login_required("admin")
    def admin_toggle_user(user_id):
        if user_id == g.user["id"]:
            abort(400)
        db = db_conn()
        row = db.execute("SELECT active FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            abort(404)
        active = 0 if row["active"] else 1
        db.execute("UPDATE users SET active=? WHERE id=?", (active, user_id))
        audit("user_activation_changed", "user", user_id, f"active={active}")
        db.commit()
        return redirect(url_for("admin_dashboard"))

    @app.post("/admin/job/<int:job_id>/status")
    @login_required("admin")
    def admin_job_status(job_id):
        status = request.form.get("status")
        if status not in ("Open", "Paused", "Closed"):
            abort(400)
        db = db_conn()
        if not db.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
            abort(404)
        db.execute("UPDATE jobs SET status=? WHERE id=?", (status, job_id))
        audit("admin_job_status_changed", "job", job_id, status)
        db.commit()
        return redirect(url_for("admin_dashboard"))

    @app.post("/admin/template/<int:template_id>")
    @login_required("admin")
    def admin_update_template(template_id):
        db = db_conn()
        template = db.execute("SELECT * FROM assessment_templates WHERE id=?", (template_id,)).fetchone()
        if not template:
            abort(404)
        try:
            minutes = int(request.form.get("time_limit_minutes", ""))
        except ValueError:
            abort(400)
        active = 1 if request.form.get("active") == "yes" else 0
        raw_questions = request.form.get("questions_json", "").strip()
        if not 5 <= minutes <= 180:
            abort(400, "Time limit must be between 5 and 180 minutes.")
        if raw_questions:
            try:
                questions = json.loads(raw_questions)
            except ValueError:
                abort(400, "Question data must be valid JSON.")
            if not valid_assessment_questions(questions):
                abort(400, "Template must contain 7 technical and 3 behavioral valid questions.")
            raw_questions = json.dumps(questions)
        else:
            raw_questions = template["questions_json"]
        db.execute("UPDATE assessment_templates SET time_limit_minutes=?,active=?,questions_json=?,updated_at=? WHERE id=?",
                   (minutes, active, raw_questions, iso(), template_id))
        audit("assessment_template_updated", "assessment_template", template_id,
              f"minutes={minutes}; active={active}")
        db.commit()
        return redirect(url_for("admin_dashboard"))

    @app.post("/jobs/<int:job_id>/report")
    @login_required()
    def report_job(job_id):
        reason = request.form.get("reason", "").strip()
        if not reason or len(reason) > 1000:
            abort(400)
        if not db_conn().execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
            abort(404)
        db_conn().execute("INSERT INTO content_reports(reporter_id,job_id,reason,created_at) VALUES(?,?,?,?)",
                          (g.user["id"], job_id, reason, iso()))
        audit("job_reported", "job", job_id)
        db_conn().commit()
        flash("Report submitted for administrative review.", "success")
        return redirect(url_for("jobs"))

    @app.post("/admin/report/<int:report_id>")
    @login_required("admin")
    def admin_resolve_report(report_id):
        status = request.form.get("status")
        if status not in ("reviewed", "dismissed"):
            abort(400)
        db = db_conn()
        if not db.execute("SELECT 1 FROM content_reports WHERE id=?", (report_id,)).fetchone():
            abort(404)
        db.execute("UPDATE content_reports SET status=? WHERE id=?", (status, report_id))
        audit("content_report_resolved", "content_report", report_id, status)
        db.commit()
        return redirect(url_for("admin_dashboard"))

    @app.cli.command("seed-demo")
    def seed_demo():
        """Create idempotent local demo accounts and sample hiring data."""
        db = sqlite3.connect(app.config["DATABASE"])
        db.row_factory = sqlite3.Row
        def ensure_user(role, name, email, password):
            existing = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
            if existing:
                return existing["id"]
            cur = db.execute("INSERT INTO users(role,name,email,password_hash,created_at) VALUES(?,?,?,?,?)",
                             (role, name, email, generate_password_hash(password), iso()))
            return cur.lastrowid
        admin_id = ensure_user("admin", "Demo Administrator", "admin@careercompass.local", "CompassAdmin!26")
        company_user = ensure_user("company", "Demo Recruiter", "recruiter@careercompass.local", "CompassRecruiter!26")
        company = db.execute("SELECT id FROM companies WHERE owner_user_id=?", (company_user,)).fetchone()
        if not company:
            company_id = db.execute("INSERT INTO companies(owner_user_id,name,created_at) VALUES(?,?,?)",
                                    (company_user, "Northstar Demo Labs", iso())).lastrowid
        else:
            company_id = company["id"]
        for role in ROLE_SKILLS:
            db.execute("INSERT OR IGNORE INTO assessment_templates(role,time_limit_minutes,questions_json,updated_at) VALUES(?,?,?,?)",
                       (role, app.config["ASSESSMENT_MINUTES"], json.dumps(make_questions(role)), iso()))
        demo_roles = ["Frontend Developer", "Backend Developer", "Data Analyst"]
        samples = [
            ("Avery Demo", "avery@candidate.local", "JavaScript, HTML, CSS, React", "Frontend Developer"),
            ("Jordan Demo", "jordan@candidate.local", "Python, SQL, Statistics", "Data Analyst"),
            ("Casey Demo", "casey@candidate.local", "Python, APIs, SQL, Testing", "Backend Developer"),
        ]
        candidate_ids = []
        for name, email, skills, desired in samples:
            uid = ensure_user("candidate", name, email, "CompassCandidate!26")
            candidate_ids.append(uid)
            db.execute("INSERT OR IGNORE INTO candidate_profiles(user_id,skills,desired_role,experience,updated_at) VALUES(?,?,?,?,?)",
                       (uid, skills, desired, "Demo project experience with documented work.", iso()))
        for index, role in enumerate(demo_roles):
            existing = db.execute("SELECT id FROM jobs WHERE company_id=? AND title=?", (company_id, role)).fetchone()
            template_for_role = db.execute("SELECT * FROM assessment_templates WHERE role=?", (role,)).fetchone()
            if existing:
                job_id = existing["id"]
                db.execute(
                    "UPDATE jobs SET assessment_template_id=COALESCE(assessment_template_id,?),"
                    "assessment_questions_json=COALESCE(assessment_questions_json,?),"
                    "assessment_time_limit=COALESCE(assessment_time_limit,?) WHERE id=?",
                    (template_for_role["id"], template_for_role["questions_json"],
                     template_for_role["time_limit_minutes"], job_id),
                )
            else:
                job_id = db.execute("INSERT INTO jobs(company_id,title,category,location,description,required_skills,assessment_template_id,assessment_questions_json,assessment_time_limit,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                    (company_id, role, role, "Remote", f"Demo vacancy for a {role}. This is fictional sample data.",
                                     ", ".join(ROLE_SKILLS[role]), template_for_role["id"],
                                     template_for_role["questions_json"], template_for_role["time_limit_minutes"],
                                     iso())).lastrowid
            if not db.execute("SELECT 1 FROM applications WHERE job_id=? AND candidate_id=?", (job_id, candidate_ids[index])).fetchone():
                uid = candidate_ids[index]
                prof = db.execute("SELECT * FROM candidate_profiles WHERE user_id=?", (uid,)).fetchone()
                snap = {k: prof[k] for k in ("phone","location","education","experience","skills","desired_role","resume_original_name")}
                snap.update(candidate_name=samples[index][0], candidate_email=samples[index][1], cv_shared=False, resume_filename=None)
                status = ("Under Review", "Assessment Pending", "Shortlisted")[index]
                db.execute("INSERT INTO applications(job_id,candidate_id,status,created_at,consent_at,profile_snapshot) VALUES(?,?,?,?,?,?)",
                           (job_id, uid, status, iso(), iso(), json.dumps(snap)))
                application_id = db.execute(
                    "SELECT id FROM applications WHERE job_id=? AND candidate_id=?",
                    (job_id, uid),
                ).fetchone()["id"]
                if index == 1:
                    template = db.execute(
                        "SELECT * FROM assessment_templates WHERE role=?", (role,)
                    ).fetchone()
                    sess_id = db.execute(
                        "INSERT INTO assessment_sessions(application_id,template_id,started_at,deadline_at,submitted_at,status,total_score,template_snapshot) "
                        "VALUES(?,?,?,?,?,'submitted',0,?)",
                        (application_id, template["id"], iso(),
                         iso(now() + timedelta(minutes=45)), iso(), template["questions_json"]),
                    ).lastrowid
                    demo_scores = []
                    for question in json.loads(template["questions_json"]):
                        demo_answer = (question["correct_choice"] if question["kind"] == "multiple_choice"
                                       else "DEMO RESPONSE: " + " ".join(question.get("rubric_keywords", [])) +
                                       "; clarify context, explain tradeoffs, and review the result.")
                        scored = score_answer(question, demo_answer)
                        demo_scores.append(scored["score"])
                        db.execute(
                            "INSERT INTO assessment_answers(session_id,question_id,answer,score,evidence,explanation,rubric) "
                            "VALUES(?,?,?,?,?,?,?)",
                            (sess_id, question["id"], "DEMO RESPONSE (fictional): " + demo_answer,
                             scored["score"], scored["evidence"], scored["explanation"], scored["rubric"]),
                        )
                    db.execute("UPDATE assessment_sessions SET total_score=? WHERE id=?",
                               (round(sum(demo_scores) / len(demo_scores)), sess_id))
                    db.execute("UPDATE applications SET status='Assessment Completed' WHERE id=?",
                               (application_id,))
            demo_app = db.execute(
                "SELECT id,status FROM applications WHERE job_id=? AND candidate_id=?",
                (job_id, candidate_ids[index]),
            ).fetchone()
            if not db.execute("SELECT 1 FROM application_events WHERE application_id=?",
                              (demo_app["id"],)).fetchone():
                db.execute(
                    "INSERT INTO application_events(application_id,actor_id,event_type,old_status,new_status,message,created_at) "
                    "VALUES(?,?,'submitted',NULL,'Applied','Fictional demo application event.',?)",
                    (demo_app["id"], candidate_ids[index], iso()),
                )
            if index == 1 and not db.execute(
                "SELECT 1 FROM assessment_sessions WHERE application_id=?", (demo_app["id"],)
            ).fetchone():
                template = db.execute("SELECT * FROM assessment_templates WHERE role=?", (role,)).fetchone()
                sess_id = db.execute(
                    "INSERT INTO assessment_sessions(application_id,template_id,started_at,deadline_at,submitted_at,status,total_score,template_snapshot) "
                    "VALUES(?,?,?,?,?,'submitted',0,?)",
                    (demo_app["id"], template["id"], iso(),
                     iso(now() + timedelta(minutes=45)), iso(), template["questions_json"]),
                ).lastrowid
                demo_scores = []
                for question in json.loads(template["questions_json"]):
                    answer = (question["correct_choice"] if question["kind"] == "multiple_choice"
                              else "DEMO RESPONSE: " + " ".join(question.get("rubric_keywords", [])) +
                              "; clarify context, explain tradeoffs, and review the result.")
                    scored = score_answer(question, answer)
                    demo_scores.append(scored["score"])
                    db.execute(
                        "INSERT INTO assessment_answers(session_id,question_id,answer,score,evidence,explanation,rubric) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (sess_id, question["id"], "DEMO RESPONSE (fictional): " + answer,
                         scored["score"], scored["evidence"], scored["explanation"], scored["rubric"]),
                    )
                db.execute("UPDATE assessment_sessions SET total_score=? WHERE id=?",
                           (round(sum(demo_scores) / len(demo_scores)), sess_id))
                db.execute("UPDATE applications SET status='Assessment Completed' WHERE id=?",
                           (demo_app["id"],))
        db.execute(
            "INSERT OR IGNORE INTO app_settings(key,value,updated_at) VALUES('application_retention_days','365',?)",
            (iso(),),
        )
        db.commit()
        db.close()
        print("Demo data ready. Demo credentials are documented in README.md.")

    @app.cli.command("init-assessments")
    def init_assessments():
        db = sqlite3.connect(app.config["DATABASE"])
        for role in ROLE_SKILLS:
            db.execute("INSERT OR IGNORE INTO assessment_templates(role,time_limit_minutes,questions_json,updated_at) VALUES(?,?,?,?)",
                       (role, app.config["ASSESSMENT_MINUTES"], json.dumps(make_questions(role)), iso()))
        db.commit()
        db.close()
        print("Assessment templates initialized.")

    @app.cli.command("purge-expired")
    def purge_expired():
        """Delete application snapshots after the configured local retention period."""
        db = sqlite3.connect(app.config["DATABASE"])
        db.row_factory = sqlite3.Row
        setting = db.execute("SELECT value FROM app_settings WHERE key='application_retention_days'").fetchone()
        days = int(setting["value"]) if setting else 365
        cutoff = iso(now() - timedelta(days=days))
        rows = db.execute("SELECT id,profile_snapshot FROM applications WHERE created_at<? AND legal_hold=0", (cutoff,)).fetchall()
        files = set()
        for row in rows:
            snap = json.loads(row["profile_snapshot"])
            if snap.get("resume_filename"):
                files.add(snap["resume_filename"])
        db.execute("DELETE FROM applications WHERE created_at<? AND legal_hold=0", (cutoff,))
        held = db.execute("SELECT count(*) FROM applications WHERE created_at<? AND legal_hold=1", (cutoff,)).fetchone()[0]
        db.commit()
        db.close()
        for filename in files:
            (Path(app.config["UPLOAD_FOLDER"]) / Path(filename).name).unlink(missing_ok=True)
        print(f"Purged {len(rows)} expired applications using {days}-day retention; {held} held applications were retained.")

    return app


def validate_upload(upload):
    name = secure_filename(upload.filename or "")
    ext = Path(name).suffix.lower()
    if ext not in {".pdf", ".docx", ".txt"}:
        return "Upload a PDF, DOCX, or TXT file."
    data = upload.stream.read(MAX_RESUME_SIZE + 1)
    upload.stream.seek(0)
    if not data or len(data) > MAX_RESUME_SIZE:
        return "File must be non-empty and no larger than 5 MB."
    if ext == ".pdf" and not data.startswith(b"%PDF-"):
        return "File content does not match PDF format."
    if ext == ".docx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                entries = archive.infolist()
                names = {entry.filename for entry in entries}
                expanded = sum(entry.file_size for entry in entries)
                if (len(entries) > 1000 or expanded > 25 * 1024 * 1024
                        or "[Content_Types].xml" not in names
                        or "word/document.xml" not in names or archive.testzip()):
                    return "File content does not match DOCX format."
        except (zipfile.BadZipFile, OSError):
            return "File content does not match DOCX format."
    if ext == ".txt":
        try:
            data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return "Text file must be valid UTF-8."
    return None


app = create_app()

if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
