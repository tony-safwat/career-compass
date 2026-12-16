import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager

from app import create_app, make_questions
from career_logic import learning_plan, match_job, recommend_careers, skill_gap


@contextmanager
def database(path):
    connection = sqlite3.connect(path)
    try:
        yield connection
        connection.commit()
    finally:
        connection.close()


class ProductTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-session-secret",
            "DATABASE": os.path.join(self.root, "test.sqlite3"),
            "UPLOAD_FOLDER": os.path.join(self.root, "private"),
            "ASSESSMENT_MINUTES": 40,
        })
        self.client = self.app.test_client()
        self.client = self.register("company", "Workspace Owner", "owner@test.local", company="Northstar Test")

    def tearDown(self):
        self.tmp.cleanup()

    def token(self, client=None):
        client = client or self.client
        client.get("/")
        with client.session_transaction() as sess:
            return sess.get("csrf_token")

    def register(self, role, name, email, password="long-test-password-123", company=""):
        client = self.app.test_client()
        client.get(f"/register/{role}")
        token = self.token(client)
        data = {"name": name, "email": email, "password": password, "csrf_token": token}
        if role == "company":
            data["company_name"] = company
        response = client.post(f"/register/{role}", data=data, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        return client

    def login(self, role, email, password="long-test-password-123"):
        client = self.app.test_client()
        token = self.token(client)
        response = client.post("/login", data={"csrf_token": token, "email": email, "password": password})
        self.assertIn(response.status_code, (302, 303))
        return client

    def create_job(self, client=None):
        client = client or self.client
        token = self.token(client)
        response = client.post("/company/jobs/new", data={
            "csrf_token": token, "title": "Backend Engineer", "category": "Backend Developer",
            "location": "Remote", "description": "Build reliable APIs with a small team.",
            "required_skills": "Python, APIs, SQL", "experience_requirement": "API project",
        })
        self.assertEqual(response.status_code, 302)
        with database(self.app.config["DATABASE"]) as db:
            return db.execute("SELECT id FROM jobs ORDER BY id DESC LIMIT 1").fetchone()[0]

    def apply(self, candidate, job_id):
        response = candidate.post(f"/jobs/{job_id}/apply", data={
            "csrf_token": self.token(candidate), "share_profile": "yes", "share_cv": "yes",
        })
        self.assertEqual(response.status_code, 302)
        with database(self.app.config["DATABASE"]) as db:
            return db.execute("SELECT id FROM applications WHERE job_id=? ORDER BY id DESC LIMIT 1",
                              (job_id,)).fetchone()[0]

    def test_password_hashing_csrf_and_role_boundary(self):
        with database(self.app.config["DATABASE"]) as db:
            encoded = db.execute("SELECT password_hash FROM users WHERE email='owner@test.local'").fetchone()[0]
        self.assertNotEqual(encoded, "long-test-password-123")
        self.assertTrue(encoded.startswith("scrypt:"))
        candidate = self.register("candidate", "Robin Candidate", "robin@test.local")
        self.assertEqual(candidate.get("/admin").status_code, 403)
        self.assertEqual(candidate.get("/company").status_code, 403)
        self.assertEqual(candidate.post("/logout", data={}).status_code, 400)

    def test_login_rate_limit(self):
        client = self.app.test_client()
        for _ in range(5):
            client.post("/login", data={"csrf_token": self.token(client), "email": "nobody@test.local", "password": "wrong"})
        response = client.post("/login", data={"csrf_token": self.token(client), "email": "nobody@test.local", "password": "wrong"})
        self.assertIn(b"Too many sign-in attempts", response.data)

    def test_snapshot_and_resume_immutable_across_profile_edit(self):
        job_id = self.create_job()
        candidate = self.register("candidate", "Robin Candidate", "robin@test.local")
        token = self.token(candidate)
        response = candidate.post("/candidate/profile", data={
            "csrf_token": token, "skills": "Python, APIs", "experience": "Original project evidence",
            "desired_role": "Backend Developer", "cv_storage_consent": "yes",
            "resume": (io.BytesIO(b"%PDF-1.4\noriginal"), "original.pdf"),
        }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 302)
        application_id = self.apply(candidate, job_id)
        with database(self.app.config["DATABASE"]) as db:
            snapshot = json.loads(db.execute("SELECT profile_snapshot FROM applications WHERE id=?",
                                             (application_id,)).fetchone()[0])
        self.assertEqual(snapshot["skills"], "Python, APIs")
        resume_path = os.path.join(self.app.config["UPLOAD_FOLDER"], snapshot["resume_filename"])
        self.assertTrue(os.path.exists(resume_path))

        candidate.post("/candidate/profile", data={
            "csrf_token": self.token(candidate), "skills": "Changed skill", "experience": "Changed after application",
            "desired_role": "Data Analyst", "cv_storage_consent": "yes",
            "resume": (io.BytesIO(b"%PDF-1.4\nreplacement"), "replacement.pdf"),
        }, content_type="multipart/form-data")
        recruiter = self.login("company", "owner@test.local")
        detail = recruiter.get(f"/company/application/{application_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn(b"Original project evidence", detail.data)
        self.assertNotIn(b"Changed after application", detail.data)
        downloaded = recruiter.get(f"/assessment/{application_id}/resume")
        self.assertEqual(downloaded.data, b"%PDF-1.4\noriginal")
        downloaded.close()

    def test_upload_content_validation(self):
        candidate = self.register("candidate", "Robin Candidate", "robin@test.local")
        response = candidate.post("/candidate/profile", data={
            "csrf_token": self.token(candidate), "skills": "Python",
            "cv_storage_consent": "yes",
            "resume": (io.BytesIO(b"not actually a pdf"), "bad.pdf"),
        }, content_type="multipart/form-data", follow_redirects=True)
        self.assertIn(b"does not match PDF format", response.data)
        with database(self.app.config["DATABASE"]) as db:
            self.assertIsNone(db.execute("SELECT resume_filename FROM candidate_profiles").fetchone()[0])

    def test_cv_storage_requires_explicit_consent(self):
        candidate = self.register("candidate", "Robin Candidate", "robin@test.local")
        response = candidate.post("/candidate/profile", data={
            "csrf_token": self.token(candidate), "skills": "Python",
            "resume": (io.BytesIO(b"%PDF-1.4\nprivate"), "resume.pdf"),
        }, content_type="multipart/form-data", follow_redirects=True)
        self.assertIn(b"Consent is required to store this CV", response.data)
        with database(self.app.config["DATABASE"]) as db:
            self.assertIsNone(db.execute("SELECT resume_filename FROM candidate_profiles").fetchone()[0])

    def test_assessment_has_ten_questions_and_submission_is_immutable(self):
        job_id = self.create_job()
        candidate = self.register("candidate", "Robin Candidate", "robin@test.local")
        application_id = self.apply(candidate, job_id)
        started = candidate.get(f"/assessment/{application_id}")
        self.assertEqual(started.status_code, 200)
        questions = make_questions("Backend Developer")
        self.assertEqual(sum(q["category"] == "technical" for q in questions), 7)
        self.assertEqual(sum(q["category"] == "behavioral" for q in questions), 3)
        for q in questions:
            response = candidate.post(f"/assessment/{application_id}", data={
                "csrf_token": self.token(candidate), "question_id": q["id"],
                "answer": ("0" if q["kind"] == "multiple_choice" else
                           "I clarify context, test evidence, and explain tradeoff and result."),
            })
            self.assertEqual(response.status_code, 302)
        result = candidate.get(f"/assessment/{application_id}")
        self.assertEqual(result.status_code, 200)
        self.assertIn(b"assessment report", result.data.lower())
        denied = candidate.post(f"/assessment/{application_id}", data={
            "csrf_token": self.token(candidate), "question_id": "t1", "answer": "modified",
        })
        self.assertEqual(denied.status_code, 200)  # submitted session renders immutable report
        with database(self.app.config["DATABASE"]) as db:
            count = db.execute("SELECT count(*) FROM assessment_answers").fetchone()[0]
            status = db.execute("SELECT status FROM assessment_sessions").fetchone()[0]
        self.assertEqual(count, 10)
        self.assertEqual(status, "submitted")

    def test_assessment_rejects_missing_answers_and_expired_submission(self):
        job_id = self.create_job()
        candidate = self.register("candidate", "Robin Candidate", "robin@test.local")
        application_id = self.apply(candidate, job_id)
        candidate.get(f"/assessment/{application_id}")
        response = candidate.post(f"/assessment/{application_id}", data={
            "csrf_token": self.token(candidate), "question_id": "t99", "answer": "0",
        })
        self.assertEqual(response.status_code, 400)
        with database(self.app.config["DATABASE"]) as db:
            db.execute("UPDATE assessment_sessions SET deadline_at='2000-01-01T00:00:00+00:00'")
        response = candidate.post(f"/assessment/{application_id}", data={
            "csrf_token": self.token(candidate),
            "question_id": "t1", "answer": "0",
        })
        self.assertEqual(response.status_code, 302)
        with database(self.app.config["DATABASE"]) as db:
            self.assertEqual(db.execute("SELECT status FROM assessment_sessions").fetchone()[0], "expired")

    def test_rubric_correction_is_audited_and_visible_to_candidate(self):
        job_id = self.create_job()
        candidate = self.register("candidate", "Robin Candidate", "robin@test.local")
        application_id = self.apply(candidate, job_id)
        questions = make_questions("Backend Developer")
        for question in questions:
            candidate.post(f"/assessment/{application_id}", data={
                "csrf_token": self.token(candidate), "question_id": question["id"],
                "answer": "0" if question["kind"] == "multiple_choice" else
                "I clarify context, test evidence, and explain tradeoff and result.",
            })
        recruiter = self.login("company", "owner@test.local")
        with database(self.app.config["DATABASE"]) as db:
            session_id = db.execute("SELECT id FROM assessment_sessions WHERE application_id=?",
                                    (application_id,)).fetchone()[0]
        response = recruiter.post(f"/company/assessment/{session_id}/review", data={
            "csrf_token": self.token(recruiter), "question_id": "t1", "score": "55",
            "reason": "Human review found the answer explanation incomplete.",
        })
        self.assertEqual(response.status_code, 302)
        report = candidate.get(f"/assessment/{application_id}")
        self.assertIn(b"55/100", report.data)
        with database(self.app.config["DATABASE"]) as db:
            row = db.execute("SELECT old_score,new_score,reason FROM evaluation_reviews").fetchone()
        self.assertEqual(row[1], 55)
        self.assertIn("Human review", row[2])

    def test_assessment_uses_question_snapshot_after_admin_edits_template(self):
        runner = self.app.test_cli_runner()
        self.assertEqual(runner.invoke(args=["seed-demo"]).exit_code, 0)
        job_id = self.create_job()
        candidate = self.register("candidate", "Robin Candidate", "robin@test.local")
        application_id = self.apply(candidate, job_id)
        initial = candidate.get(f"/assessment/{application_id}")
        self.assertIn(b"production system", initial.data)
        with database(self.app.config["DATABASE"]) as db:
            template_id, raw = db.execute(
                "SELECT id,questions_json FROM assessment_templates WHERE role='Backend Developer'"
            ).fetchone()
        questions = json.loads(raw)
        questions[0]["prompt"] = "Changed template question must not affect the open session."
        admin = self.login("admin", "admin@careercompass.local", "CompassAdmin!26")
        response = admin.post(f"/admin/template/{template_id}", data={
            "csrf_token": self.token(admin), "time_limit_minutes": "50", "active": "yes",
            "questions_json": json.dumps(questions),
        })
        self.assertEqual(response.status_code, 302)
        still_open = candidate.get(f"/assessment/{application_id}")
        self.assertIn(b"production system", still_open.data)
        self.assertNotIn(b"Changed template question", still_open.data)
        another_candidate = self.register("candidate", "Second Candidate", "second@test.local")
        second_application = self.apply(another_candidate, job_id)
        same_job_assessment = another_candidate.get(f"/assessment/{second_application}")
        self.assertIn(b"production system", same_job_assessment.data)
        self.assertNotIn(b"Changed template question", same_job_assessment.data)

    def test_recruiter_notes_are_private_status_is_audited_and_cross_company_is_blocked(self):
        job_id = self.create_job()
        candidate = self.register("candidate", "Robin Candidate", "robin@test.local")
        application_id = self.apply(candidate, job_id)
        recruiter = self.login("company", "owner@test.local")
        response = recruiter.post(f"/company/application/{application_id}/note",
                                  data={"csrf_token": self.token(recruiter), "body": "Private interview context"})
        self.assertEqual(response.status_code, 302)
        response = recruiter.post(f"/company/application/{application_id}/status",
                                  data={"csrf_token": self.token(recruiter), "status": "Shortlisted"})
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(b"Private interview context", candidate.get("/candidate").data)
        with database(self.app.config["DATABASE"]) as db:
            self.assertTrue(db.execute("SELECT 1 FROM audit_logs WHERE action='application_status_changed'").fetchone())
        second = self.register("company", "Other Owner", "other@test.local", company="Other Ltd")
        self.assertEqual(second.get(f"/company/application/{application_id}").status_code, 404)

    def test_export_and_account_deletion_remove_private_files_and_data(self):
        job_id = self.create_job()
        candidate = self.register("candidate", "Robin Candidate", "robin@test.local")
        candidate.post("/candidate/profile", data={
            "csrf_token": self.token(candidate), "skills": "Python",
            "cv_storage_consent": "yes",
            "resume": (io.BytesIO(b"%PDF-1.4\nresume"), "candidate.pdf"),
        }, content_type="multipart/form-data")
        application_id = self.apply(candidate, job_id)
        exported = candidate.get("/candidate/export")
        self.assertIn(b"candidate_email", exported.data)
        with database(self.app.config["DATABASE"]) as db:
            snap = json.loads(db.execute("SELECT profile_snapshot FROM applications WHERE id=?",
                                         (application_id,)).fetchone()[0])
            original = db.execute("SELECT resume_filename FROM candidate_profiles").fetchone()[0]
        candidate.post("/candidate/delete", data={"csrf_token": self.token(candidate), "confirm": "DELETE"})
        with database(self.app.config["DATABASE"]) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM applications").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM users WHERE email='robin@test.local'").fetchone()[0], 0)
        self.assertFalse(os.path.exists(os.path.join(self.app.config["UPLOAD_FOLDER"], original)))
        self.assertFalse(os.path.exists(os.path.join(self.app.config["UPLOAD_FOLDER"], snap["resume_filename"])))

    def test_documented_legal_hold_blocks_deletion_and_expiry_cleanup(self):
        runner = self.app.test_cli_runner()
        self.assertEqual(runner.invoke(args=["seed-demo"]).exit_code, 0)
        job_id = self.create_job()
        candidate = self.register("candidate", "Robin Candidate", "robin@test.local")
        application_id = self.apply(candidate, job_id)
        admin = self.login("admin", "admin@careercompass.local", "CompassAdmin!26")
        response = admin.post(f"/admin/application/{application_id}/hold", data={
            "csrf_token": self.token(admin), "hold": "yes", "reason": "Documented demo hold for verification.",
        })
        self.assertEqual(response.status_code, 302)
        denied = candidate.post("/candidate/delete", data={
            "csrf_token": self.token(candidate), "confirm": "DELETE",
        })
        self.assertEqual(denied.status_code, 409)
        with database(self.app.config["DATABASE"]) as db:
            db.execute("UPDATE applications SET created_at='2000-01-01T00:00:00+00:00' WHERE id=?",
                       (application_id,))
        purge = runner.invoke(args=["purge-expired"])
        self.assertEqual(purge.exit_code, 0, purge.output)
        with database(self.app.config["DATABASE"]) as db:
            self.assertTrue(db.execute("SELECT 1 FROM applications WHERE id=? AND legal_hold=1",
                                       (application_id,)).fetchone())

    def test_admin_demo_seed_and_management_are_role_protected(self):
        runner = self.app.test_cli_runner()
        result = runner.invoke(args=["seed-demo"])
        self.assertEqual(result.exit_code, 0, result.output)
        admin = self.login("admin", "admin@careercompass.local", "CompassAdmin!26")
        response = admin.get("/admin")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Assessment template management", response.data)
        candidate = self.login("candidate", "avery@candidate.local", "CompassCandidate!26")
        self.assertEqual(candidate.get("/admin").status_code, 403)
        self.assertEqual(candidate.get("/candidate").status_code, 200)
        self.assertEqual(candidate.get("/candidate/career").status_code, 200)
        recruiter = self.login("company", "recruiter@careercompass.local", "CompassRecruiter!26")
        self.assertEqual(recruiter.get("/company").status_code, 200)
        self.assertEqual(recruiter.get("/company/jobs").status_code, 200)
        with database(self.app.config["DATABASE"]) as db:
            self.assertGreaterEqual(db.execute("SELECT count(*) FROM users WHERE role='candidate'").fetchone()[0], 3)
            self.assertGreaterEqual(db.execute("SELECT count(*) FROM assessment_templates").fetchone()[0], 7)

    def test_deterministic_matching_gap_and_roadmap(self):
        gap = skill_gap("Python,SQL", "Python, SQL, Security")
        self.assertEqual(gap["demonstrated"], ["Python", "SQL"])
        self.assertEqual(gap["missing"], ["Security"])
        result = match_job({"skills": "Python, SQL", "experience": "Built API project"},
                           {"required_skills": "Python,SQL,Security", "experience_requirement": "API project"})
        self.assertEqual(result["score"], 67)
        self.assertEqual(len(recommend_careers("Python,SQL")), 5)
        self.assertTrue(learning_plan("Python", "Backend Developer"))
        self.assertEqual(learning_plan("Python", "No Such Role"), [])

    def test_security_headers_and_anonymous_public_jobs(self):
        response = self.client.get("/")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertEqual(self.client.get("/jobs").status_code, 200)


if __name__ == "__main__":
    unittest.main()
