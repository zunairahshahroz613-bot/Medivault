import io
import re
import tempfile
from datetime import datetime
import pytest
from app import create_app
from app.models import AuditLog, DoctorProfile, DoctorShift, PatientProfile, User, db
from app.services.seed import create_admin_account, seed_demo_data
from app.services.time_utils import format_dt_local
from config import ProductionConfig, normalize_database_url


def _get_csrf(client, path):
    resp = client.get(path, follow_redirects=True)
    match = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', resp.get_data(as_text=True))
    assert match
    return match.group(1)


def _login(client, portal, email, password):
    csrf = _get_csrf(client, f"/auth/login/{portal}")
    return client.post(
        f"/auth/login/{portal}",
        data={"csrf_token": csrf, "email": email, "password": password},
        follow_redirects=True,
    )


def test_shift_department_defaults_to_first_doctor_and_blocks_wrong_department():
    with tempfile.TemporaryDirectory() as tmpdir:
        class Cfg:
            TESTING = True
            ENV_MODE = "testing"
            DEMO_MODE = False
            RATELIMIT_ENABLED = False
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmpdir}/shift_dept.db"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            SQLALCHEMY_ENGINE_OPTIONS = {}
            SECRET_KEY = "test-secret-key-shift-dept"
            WTF_CSRF_ENABLED = True
            APP_TIMEZONE = "Asia/Kolkata"
            UPLOAD_FOLDER = f"{tmpdir}/uploads"
            MAX_CONTENT_LENGTH = 5 * 1024 * 1024
            ALLOWED_REPORT_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "txt"}

        app = create_app(Cfg)
        with app.app_context():
            create_admin_account("Admin", "admin@medivault.health", "AdminPass!2026")

            # Create Dr. Arjun Patel (Internal Medicine) and Dr. Maya Chen (Cardiology)
            u1 = User(full_name="Dr. Arjun Patel, MD", email="arjun@clinic.org", role="doctor", account_status="active")
            u1.set_password("DoctorPass!2026")
            u2 = User(full_name="Dr. Maya Chen, MD", email="maya@clinic.org", role="doctor", account_status="active")
            u2.set_password("DoctorPass!2026")
            db.session.add_all([u1, u2])
            db.session.flush()
            d1 = DoctorProfile(
                user_id=u1.id,
                medical_reg_number="MD-101",
                qualification="MD",
                specialization="Internal Medicine",
                department="Internal Medicine",
                approval_status="approved",
            )
            d2 = DoctorProfile(
                user_id=u2.id,
                medical_reg_number="MD-102",
                qualification="MD",
                specialization="Cardiology",
                department="Cardiology",
                approval_status="approved",
            )
            db.session.add_all([d1, d2])
            db.session.commit()
            arjun_id = d1.id

        client = app.test_client()
        _login(client, "admin", "admin@medivault.health", "AdminPass!2026")

        shifts_html = client.get("/admin/shifts").get_data(as_text=True)
        # First doctor alphabetically is Dr. Arjun Patel -> default department input MUST be Internal Medicine, NOT Cardiology
        assert 'id="admin-shift-department"' in shifts_html
        assert 'value="Internal Medicine"' in shifts_html
        assert 'data-department="Internal Medicine"' in shifts_html
        assert 'data-department="Cardiology"' in shifts_html

        # Attempting to assign Dr. Arjun Patel (Internal Medicine) to Cardiology shift is rejected
        csrf = _get_csrf(client, "/admin/shifts")
        bad_shift = client.post(
            "/admin/shifts",
            data={
                "csrf_token": csrf,
                "doctor_id": arjun_id,
                "shift_type": "Morning",
                "department": "Cardiology",
                "start_time": "08:00",
                "end_time": "14:00",
                "effective_from": "2026-12-10",
                "working_days": ["Mon", "Tue"],
            },
            follow_redirects=True,
        )
        assert b"Department mismatch" in bad_shift.data
        with app.app_context():
            assert DoctorShift.query.filter_by(doctor_id=arjun_id).count() == 0

        # Assigning to matching department (Internal Medicine) succeeds
        csrf2 = _get_csrf(client, "/admin/shifts")
        ok_shift = client.post(
            "/admin/shifts",
            data={
                "csrf_token": csrf2,
                "doctor_id": arjun_id,
                "shift_type": "Morning",
                "department": "Internal Medicine",
                "start_time": "08:00",
                "end_time": "14:00",
                "effective_from": "2026-12-10",
                "working_days": ["Mon", "Tue"],
            },
            follow_redirects=True,
        )
        assert b"Shift assigned to Dr. Arjun Patel" in ok_shift.data


def test_demo_mode_gates_quickfill_and_seeding_and_timezones_are_consistent():
    with tempfile.TemporaryDirectory() as tmpdir:
        class SafeDefaultCfg:
            TESTING = True
            ENV_MODE = "development"
            DEMO_MODE = False
            RATELIMIT_ENABLED = False
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmpdir}/demo_gate.db"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            SQLALCHEMY_ENGINE_OPTIONS = {}
            SECRET_KEY = "safe-default-secret-key-test"
            WTF_CSRF_ENABLED = True
            APP_TIMEZONE = "Asia/Kolkata"
            UPLOAD_FOLDER = f"{tmpdir}/uploads"
            MAX_CONTENT_LENGTH = 5 * 1024 * 1024
            ALLOWED_REPORT_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "txt"}

        app = create_app(SafeDefaultCfg)
        client = app.test_client()

        # When DEMO_MODE is False, seed_demo_data() raises RuntimeError and login hides quick-fill buttons
        with app.app_context():
            with pytest.raises(RuntimeError):
                seed_demo_data()

        login_html = client.get("/auth/login/patient").get_data(as_text=True)
        assert "data-demo-email" not in login_html
        assert "data-demo-password" not in login_html

        # Enable DEMO_MODE explicitly -> seeding works and quick-fill displays with DEV / DEMO MODE badge
        app.config["DEMO_MODE"] = True
        with app.app_context():
            assert seed_demo_data() is True

        demo_login_html = client.get("/auth/login/doctor").get_data(as_text=True)
        assert "data-demo-email" in demo_login_html
        assert "DEV / DEMO MODE" in demo_login_html

        # Verify timezone formatting: UTC 10:00:00 -> 15:30:00 IST, and no '(UTC)' headers remain
        with app.app_context():
            formatted = format_dt_local(datetime(2026, 12, 9, 10, 0, 0), include_seconds=True)
            assert formatted == "2026-12-09 15:30:00 IST"

        _login(client, "admin", "admin@medivault.health", "AdminVault!2026")
        audit_html = client.get("/admin/audit-logs").get_data(as_text=True)
        assert "Timestamp (Asia/Kolkata (IST))" in audit_html
        assert "Timestamp (UTC)" not in audit_html
        assert "IST" in audit_html

        csrf_out = _get_csrf(client, "/admin/audit-logs")
        client.post("/auth/logout", data={"csrf_token": csrf_out}, follow_redirects=True)

        _login(client, "patient", "liam.patient@medivault.health", "PatientVault!2026")
        med_html = client.get("/patient/medicine-schedule").get_data(as_text=True)
        assert "Asia/Kolkata (IST)" in med_html
        assert "Recorded Timestamp (UTC)" not in med_html


def test_production_hardening_csp_magic_bytes_db_url_and_rate_limiting():
    # PostgreSQL URL normalization for Render
    assert (
        normalize_database_url("postgres://u:p@dpg-host:5432/medivault")
        == "postgresql+psycopg2://u:p@dpg-host:5432/medivault"
    )
    assert (
        normalize_database_url("postgresql://u:p@dpg-host:5432/medivault")
        == "postgresql+psycopg2://u:p@dpg-host:5432/medivault"
    )

    # ProductionConfig refuses missing or placeholder SECRET_KEY
    class BadProdCfg(ProductionConfig):
        SECRET_KEY = ""
        SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"

    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        create_app(BadProdCfg)

    with tempfile.TemporaryDirectory() as tmpdir:
        class HardenedTestCfg:
            TESTING = True
            ENV_MODE = "testing"
            DEMO_MODE = True
            RATELIMIT_ENABLED = True
            RATELIMIT_STORAGE_URI = "memory://"
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmpdir}/hardened.db"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            SQLALCHEMY_ENGINE_OPTIONS = {}
            SECRET_KEY = "hardened-secret-key-for-testing-only"
            WTF_CSRF_ENABLED = True
            APP_TIMEZONE = "Asia/Kolkata"
            UPLOAD_FOLDER = f"{tmpdir}/uploads"
            MAX_CONTENT_LENGTH = 5 * 1024 * 1024
            ALLOWED_REPORT_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "txt"}

        app = create_app(HardenedTestCfg)
        with app.app_context():
            seed_demo_data()
            p1_id = PatientProfile.query.first().id

        client = app.test_client()

        # CSP header present and no inline <script> in doctor appointments page
        login_resp = client.get("/auth/login/doctor")
        assert "Content-Security-Policy" in login_resp.headers
        assert "script-src 'self'" in login_resp.headers["Content-Security-Policy"]

        _login(client, "doctor", "dr.chen@medivault.health", "DoctorVault!2026")
        doc_appts_html = client.get("/doctor/appointments").get_data(as_text=True)
        assert "<script>" not in doc_appts_html

        # Disguised binary uploaded with .pdf extension is blocked by magic-byte check
        csrf_up = _get_csrf(client, f"/doctor/patients/{p1_id}")
        fake_pdf = client.post(
            f"/doctor/patients/{p1_id}/reports",
            data={
                "csrf_token": csrf_up,
                "title": "Fake PDF",
                "report_type": "Lab Report",
                "report_date": "2026-12-09",
                "report_file": (io.BytesIO(b"<html>not a pdf</html>"), "disguised.pdf"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert b"does not match declared .pdf format" in fake_pdf.data

        # Valid %PDF- signature succeeds
        csrf_up2 = _get_csrf(client, f"/doctor/patients/{p1_id}")
        real_pdf = client.post(
            f"/doctor/patients/{p1_id}/reports",
            data={
                "csrf_token": csrf_up2,
                "title": "Valid ECG PDF",
                "report_type": "Diagnostic",
                "report_date": "2026-12-09",
                "report_file": (io.BytesIO(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"), "ecg.pdf"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert b"Medical report uploaded securely" in real_pdf.data

        csrf_out = _get_csrf(client, f"/doctor/patients/{p1_id}")
        client.post("/auth/logout", data={"csrf_token": csrf_out}, follow_redirects=True)

        # Login POST rate limiting triggers HTTP 429 after 10 attempts per minute
        statuses = []
        csrf_login = _get_csrf(client, "/auth/login/patient")
        for _ in range(12):
            r = client.post(
                "/auth/login/patient",
                data={"csrf_token": csrf_login, "email": "nobody@example.com", "password": "wrong"},
            )
            statuses.append(r.status_code)
        assert 429 in statuses


def test_forgot_password_all_three_portals_face_id_fingerprint_and_dark_bright_mode():
    with tempfile.TemporaryDirectory() as tmpdir:
        class FeatureTestCfg:
            TESTING = True
            ENV_MODE = "testing"
            DEMO_MODE = True
            RATELIMIT_ENABLED = False
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmpdir}/features.db"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            SQLALCHEMY_ENGINE_OPTIONS = {}
            SECRET_KEY = "feature-test-secret-key-medivault"
            ADMIN_SETUP_TOKEN = "admin-recovery-secret-token-1234567890"
            WTF_CSRF_ENABLED = True
            APP_TIMEZONE = "Asia/Kolkata"
            UPLOAD_FOLDER = f"{tmpdir}/uploads"
            MAX_CONTENT_LENGTH = 5 * 1024 * 1024
            ALLOWED_REPORT_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "txt"}

        app = create_app(FeatureTestCfg)
        with app.app_context():
            seed_demo_data()
            patient = PatientProfile.query.filter_by(patient_uid="MV-P0001").first()
            pat_email = patient.user.email
            pat_phone = patient.phone
            doctor = DoctorProfile.query.filter_by(approval_status="approved").first()
            doc_email = doctor.user.email
            doc_reg = doctor.medical_reg_number
            doc_spec = doctor.specialization

        client = app.test_client()

        # 1. Opening login screen has clean layout, Dark/Bright toggle, and Forgot Password link on all 3 portals
        for portal in ("patient", "doctor", "admin"):
            html = client.get(f"/auth/login/{portal}").get_data(as_text=True)
            assert f"/auth/forgot-password/{portal}" in html
            assert "data-theme-toggle" in html
            assert "/static/js/theme.js" in html
            assert "<script>" not in html  # Strict CSP compliance

        # 2. Patient Forgot Password -> Wrong phone blocked, valid Patient ID + Phone issues single-use reset token
        csrf_fp_pat = _get_csrf(client, "/auth/forgot-password/patient")
        bad_pat = client.post(
            "/auth/forgot-password/patient",
            data={
                "csrf_token": csrf_fp_pat,
                "email": pat_email,
                "patient_uid": "MV-P0001",
                "phone": "0000000000",
            },
            follow_redirects=True,
        )
        assert b"could not verify" in bad_pat.data

        csrf_fp_pat2 = _get_csrf(client, "/auth/forgot-password/patient")
        ok_pat = client.post(
            "/auth/forgot-password/patient",
            data={
                "csrf_token": csrf_fp_pat2,
                "email": pat_email,
                "patient_uid": "MV-P0001",
                "phone": pat_phone,
            },
            follow_redirects=False,
        )
        assert ok_pat.status_code == 302
        reset_path = ok_pat.headers["Location"]
        assert "/auth/reset-password/" in reset_path

        csrf_rst_pat = _get_csrf(client, reset_path)
        done_pat = client.post(
            reset_path,
            data={
                "csrf_token": csrf_rst_pat,
                "password": "NewPatientPass!99",
                "confirm_password": "NewPatientPass!99",
            },
            follow_redirects=True,
        )
        assert b"password has been updated" in done_pat.data

        # Single-use token cannot be reused
        reuse_resp = client.get(reset_path, follow_redirects=True)
        assert b"expired or was already used" in reuse_resp.data

        # Patient signs in with new password and can access Face ID & Fingerprint security page
        pat_dash = _login(client, "patient", pat_email, "NewPatientPass!99")
        assert b"MV-P0001" in pat_dash.data
        sec_pat = client.get("/auth/security").get_data(as_text=True)
        assert "Set up Face ID" in sec_pat
        assert "Set up Fingerprint" in sec_pat
        assert "data-theme-toggle" in sec_pat
        csrf_out = _get_csrf(client, "/auth/security")
        client.post("/auth/logout", data={"csrf_token": csrf_out}, follow_redirects=True)

        # 3. Doctor Forgot Password -> Verified with email + medical_reg_number + specialization
        csrf_fp_doc = _get_csrf(client, "/auth/forgot-password/doctor")
        ok_doc = client.post(
            "/auth/forgot-password/doctor",
            data={
                "csrf_token": csrf_fp_doc,
                "email": doc_email,
                "medical_reg_number": doc_reg,
                "specialization": doc_spec,
            },
            follow_redirects=False,
        )
        assert ok_doc.status_code == 302
        doc_reset_path = ok_doc.headers["Location"]
        csrf_rst_doc = _get_csrf(client, doc_reset_path)
        client.post(
            doc_reset_path,
            data={
                "csrf_token": csrf_rst_doc,
                "password": "NewDoctorPass!99",
                "confirm_password": "NewDoctorPass!99",
            },
            follow_redirects=True,
        )
        doc_dash = _login(client, "doctor", doc_email, "NewDoctorPass!99")
        assert b"Face ID" in doc_dash.data
        csrf_out_doc = _get_csrf(client, "/doctor/dashboard")
        client.post("/auth/logout", data={"csrf_token": csrf_out_doc}, follow_redirects=True)

        # 4. Admin Forgot Password -> Verified with ADMIN_SETUP_TOKEN recovery code
        csrf_fp_adm = _get_csrf(client, "/auth/forgot-password/admin")
        ok_adm = client.post(
            "/auth/forgot-password/admin",
            data={
                "csrf_token": csrf_fp_adm,
                "email": "admin@medivault.health",
                "recovery_code": "admin-recovery-secret-token-1234567890",
            },
            follow_redirects=False,
        )
        assert ok_adm.status_code == 302
        adm_reset_path = ok_adm.headers["Location"]
        csrf_rst_adm = _get_csrf(client, adm_reset_path)
        client.post(
            adm_reset_path,
            data={
                "csrf_token": csrf_rst_adm,
                "password": "NewAdminPass!2026",
                "confirm_password": "NewAdminPass!2026",
            },
            follow_redirects=True,
        )

        # Admin signs in with new password and sees BOTH Face ID and Fingerprint options on pending approvals & security
        adm_dash = _login(client, "admin", "admin@medivault.health", "NewAdminPass!2026").get_data(as_text=True)
        assert "Approve (Fingerprint)" in adm_dash
        assert "Approve (Face ID)" in adm_dash
        adm_docs = client.get("/admin/doctors").get_data(as_text=True)
        assert 'data-biometric-method="face_id"' in adm_docs
        assert 'data-biometric-method="fingerprint"' in adm_docs

        # Passkey registration options endpoint accepts method="face_id"
        csrf_sec = _get_csrf(client, "/auth/security")
        reg_opts = client.post(
            "/auth/passkeys/register/options",
            json={"password": "NewAdminPass!2026", "method": "face_id"},
            headers={"X-CSRFToken": csrf_sec},
        )
        assert reg_opts.status_code == 200
        assert "challenge" in reg_opts.get_json()

        with app.app_context():
            reset_audits = AuditLog.query.filter_by(action="PASSWORD_RESET_COMPLETED").count()
            assert reset_audits == 3
