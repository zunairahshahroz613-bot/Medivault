import io
import re
import tempfile
import pytest
from app import create_app
from app.models import AuditLog, DoctorProfile, MedicalRecord, MedicalReport, PatientProfile, Prescription, User, db
from app.services.seed import create_admin_account
from app.services.step_up import issue_step_up_grant


@pytest.fixture()
def app():
    with tempfile.TemporaryDirectory() as tmpdir:
        class LocalTestConfig:
            TESTING = True
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmpdir}/test.db"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            SQLALCHEMY_ENGINE_OPTIONS = {}
            SECRET_KEY = "test-secret-key"
            WTF_CSRF_ENABLED = True
            WTF_CSRF_TIME_LIMIT = 3600
            SESSION_COOKIE_HTTPONLY = True
            SESSION_COOKIE_SAMESITE = "Lax"
            SESSION_COOKIE_SECURE = False
            UPLOAD_FOLDER = f"{tmpdir}/uploads"
            MAX_CONTENT_LENGTH = 5 * 1024 * 1024
            ALLOWED_REPORT_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "txt"}

        application = create_app(LocalTestConfig)
        with application.app_context():
            create_admin_account("Test Admin", "admin@medivault.health", "AdminPass!2026")
        yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def get_csrf(client, path):
    resp = client.get(path)
    html = resp.get_data(as_text=True)
    match = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html)
    assert match, f"CSRF token not found on {path}"
    return match.group(1)


def register_patient(client, name, email, phone="+1-555-0100"):
    csrf = get_csrf(client, "/auth/register")
    return client.post(
        "/auth/register",
        data={
            "csrf_token": csrf,
            "full_name": name,
            "email": email,
            "password": "Password!123",
            "confirm_password": "Password!123",
            "account_type": "patient",
            "phone": phone,
            "gender": "Female",
            "blood_group": "O+",
        },
        follow_redirects=True,
    )


def register_doctor(client, name, email, reg_no):
    csrf = get_csrf(client, "/auth/register")
    return client.post(
        "/auth/register",
        data={
            "csrf_token": csrf,
            "full_name": name,
            "email": email,
            "password": "Password!123",
            "confirm_password": "Password!123",
            "account_type": "doctor",
            "medical_reg_number": reg_no,
            "qualification": "MD",
            "specialization": "Cardiology",
            "hospital_affiliation": "MediVault General",
        },
        follow_redirects=True,
    )


def login_portal(client, portal, email, password):
    csrf = get_csrf(client, f"/auth/login/{portal}")
    return client.post(
        f"/auth/login/{portal}",
        data={"csrf_token": csrf, "email": email, "password": password},
        follow_redirects=True,
    )


def logout_user_client(client, current_page="/patient/dashboard"):
    csrf = get_csrf(client, current_page)
    return client.post("/auth/logout", data={"csrf_token": csrf}, follow_redirects=True)


def test_patient_registration_generates_sequential_ids_and_prevents_role_escalation(app, client):
    # Role escalation attempt via POST form manipulation
    csrf = get_csrf(client, "/auth/register")
    bad_resp = client.post(
        "/auth/register",
        data={
            "csrf_token": csrf,
            "full_name": "Evil Admin",
            "email": "evil@example.com",
            "password": "Password!123",
            "confirm_password": "Password!123",
            "account_type": "admin",
        },
        follow_redirects=True,
    )
    assert bad_resp.status_code == 200
    with app.app_context():
        assert User.query.filter_by(email="evil@example.com").first() is None

    # First patient -> MV-P0001
    r1 = register_patient(client, "Alice One", "alice@example.com")
    assert b"MV-P0001" in r1.data
    logout_user_client(client, "/patient/dashboard")

    # Second patient -> MV-P0002
    r2 = register_patient(client, "Bob Two", "bob@example.com")
    assert b"MV-P0002" in r2.data

    with app.app_context():
        uids = [p.patient_uid for p in PatientProfile.query.order_by(PatientProfile.id.asc()).all()]
        assert uids == ["MV-P0001", "MV-P0002"]


def test_doctor_pending_blocked_until_admin_approves_and_full_clinical_crud(app, client):
    # Seed 2 patients
    register_patient(client, "Liam First", "liam@example.com")
    logout_user_client(client, "/patient/dashboard")
    register_patient(client, "Sophia Second", "sophia@example.com")
    logout_user_client(client, "/patient/dashboard")

    # Register doctor -> pending
    reg_doc = register_doctor(client, "Dr. Strange", "doc@example.com", "MD-112233")
    assert b"PENDING" in reg_doc.data

    # Pending doctor logs in -> blocked from /doctor/dashboard and /doctor/patients
    login_portal(client, "doctor", "doc@example.com", "Password!123")
    dash = client.get("/doctor/dashboard", follow_redirects=False)
    assert dash.status_code == 302
    assert "/auth/pending-approval" in dash.headers["Location"]
    pat_dir = client.get("/doctor/patients", follow_redirects=False)
    assert pat_dir.status_code == 302
    assert "/auth/pending-approval" in pat_dir.headers["Location"]
    logout_user_client(client, "/auth/pending-approval")

    # Admin logs in and approves doctor
    admin_dash = login_portal(client, "admin", "admin@medivault.health", "AdminPass!2026")
    assert b"Dr. Strange" in admin_dash.data

    with app.app_context():
        doc_profile = DoctorProfile.query.filter_by(medical_reg_number="MD-112233").first()
        doc_id = doc_profile.id
        admin_user_id = User.query.filter_by(email="admin@medivault.health").first().id
        approve_grant = issue_step_up_grant(admin_user_id, f"admin:approve-doctor:{doc_id}")
        p1_id = PatientProfile.query.filter_by(patient_uid="MV-P0001").first().id
        p2_id = PatientProfile.query.filter_by(patient_uid="MV-P0002").first().id

    # Without biometric step-up grant, approval is blocked
    csrf = get_csrf(client, "/admin/doctors")
    blocked_approve = client.post(
        f"/admin/doctors/{doc_id}/approve",
        data={"csrf_token": csrf},
        follow_redirects=True,
    )
    assert b"Face ID or Fingerprint" in blocked_approve.data

    csrf = get_csrf(client, "/admin/doctors")
    approve_resp = client.post(
        f"/admin/doctors/{doc_id}/approve",
        data={"csrf_token": csrf, "webauthn_grant": approve_grant},
        follow_redirects=True,
    )
    assert b"approved" in approve_resp.data.lower()
    logout_user_client(client, "/admin/doctors")

    # Approved doctor logs in and uses Patient Directory search & clinical CRUD
    doc_dash = login_portal(client, "doctor", "doc@example.com", "Password!123")
    assert b"Dr. Strange" in doc_dash.data

    search_resp = client.get("/doctor/patients?q=MV-P0001")
    assert b"Liam First" in search_resp.data
    assert b"Sophia Second" not in search_resp.data

    # Add medical record
    csrf_detail = get_csrf(client, f"/doctor/patients/{p1_id}")
    rec_resp = client.post(
        f"/doctor/patients/{p1_id}/records",
        data={
            "csrf_token": csrf_detail,
            "diagnosis": "Hypertension",
            "symptoms": "Headache",
            "clinical_observations": "BP 142/90",
            "treatment": "Lifestyle + ACE inhibitor",
            "consultation_notes": "Follow up in 2 weeks",
            "consultation_date": "2026-12-09",
        },
        follow_redirects=True,
    )
    assert b"Hypertension" in rec_resp.data

    with app.app_context():
        rec = MedicalRecord.query.filter_by(patient_id=p1_id).first()
        rec_id = rec.id

    # Edit medical record -> creates AuditLog
    csrf_edit_rec = get_csrf(client, f"/doctor/records/{rec_id}/edit")
    edit_rec_resp = client.post(
        f"/doctor/records/{rec_id}/edit",
        data={
            "csrf_token": csrf_edit_rec,
            "diagnosis": "Stage 1 Essential Hypertension",
            "symptoms": "Mild headache",
            "clinical_observations": "BP 138/86",
            "treatment": "Lisinopril 10mg",
            "consultation_notes": "Updated after repeat reading",
            "consultation_date": "2026-12-09",
        },
        follow_redirects=True,
    )
    assert b"Stage 1 Essential Hypertension" in edit_rec_resp.data

    # Add & edit prescription
    csrf_detail2 = get_csrf(client, f"/doctor/patients/{p1_id}")
    rx_resp = client.post(
        f"/doctor/patients/{p1_id}/prescriptions",
        data={
            "csrf_token": csrf_detail2,
            "medicine_name": "Lisinopril",
            "dosage": "10 mg",
            "frequency": "Once daily",
            "duration": "30 days",
            "instructions": "Take every morning",
            "prescription_date": "2026-12-09",
        },
        follow_redirects=True,
    )
    assert b"Lisinopril" in rx_resp.data

    with app.app_context():
        rx_id = Prescription.query.filter_by(patient_id=p1_id).first().id
        doc_user_id = User.query.filter_by(email="doc@example.com").first().id
        rx_edit_grant = issue_step_up_grant(doc_user_id, f"doctor:edit-prescription:{rx_id}")

    csrf_edit_rx = get_csrf(client, f"/doctor/prescriptions/{rx_id}/edit")
    edit_rx_resp = client.post(
        f"/doctor/prescriptions/{rx_id}/edit",
        data={
            "csrf_token": csrf_edit_rx,
            "webauthn_grant": rx_edit_grant,
            "medicine_name": "Lisinopril",
            "dosage": "20 mg",
            "frequency": "Once daily",
            "duration": "90 days",
            "status": "Active",
            "instructions": "Increased dosage",
            "prescription_date": "2026-12-09",
        },
        follow_redirects=True,
    )
    assert b"20 mg" in edit_rx_resp.data

    # Upload medical report (invalid extension rejected, valid txt accepted)
    csrf_rep = get_csrf(client, f"/doctor/patients/{p1_id}")
    bad_upload = client.post(
        f"/doctor/patients/{p1_id}/reports",
        data={
            "csrf_token": csrf_rep,
            "title": "Malicious Script",
            "report_type": "Lab Report",
            "report_date": "2026-12-09",
            "report_file": (io.BytesIO(b"bad"), "payload.exe"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert b"Invalid file type" in bad_upload.data

    csrf_rep2 = get_csrf(client, f"/doctor/patients/{p1_id}")
    good_upload = client.post(
        f"/doctor/patients/{p1_id}/reports",
        data={
            "csrf_token": csrf_rep2,
            "title": "Lipid Panel",
            "report_type": "Lab Report",
            "report_date": "2026-12-09",
            "notes": "Fasting lipids",
            "report_file": (io.BytesIO(b"Total Cholesterol: 185 mg/dL"), "lipid.txt"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert b"Lipid Panel" in good_upload.data
    logout_user_client(client, f"/doctor/patients/{p1_id}")

    # Verify audit logs recorded all edits and uploads
    with app.app_context():
        actions = {a.action for a in AuditLog.query.all()}
        assert {"DOCTOR_APPROVED", "MEDICAL_RECORD_CREATED", "MEDICAL_RECORD_UPDATED", "PRESCRIPTION_CREATED", "PRESCRIPTION_UPDATED", "MEDICAL_REPORT_UPLOADED"}.issubset(actions)
        report_id = MedicalReport.query.filter_by(patient_id=p1_id).first().id

    # Patient 2 cannot download Patient 1's report or access Doctor/Admin portals
    login_portal(client, "patient", "sophia@example.com", "Password!123")
    idor_resp = client.get(f"/patient/reports/{report_id}/download")
    assert idor_resp.status_code == 403
    assert client.get("/doctor/dashboard").status_code == 403
    assert client.get("/admin/dashboard").status_code == 403
    logout_user_client(client, "/patient/dashboard")

    # Patient 1 CAN download their own report
    login_portal(client, "patient", "liam@example.com", "Password!123")
    own_dl = client.get(f"/patient/reports/{report_id}/download")
    assert own_dl.status_code == 200
    assert b"Total Cholesterol: 185" in own_dl.data
    assert client.get(f"/doctor/patients/{p2_id}").status_code == 403


def test_csrf_protection_enforced_on_mutations(app, client):
    register_patient(client, "CSRF Test", "csrf@example.com")
    resp = client.post("/patient/profile", data={"phone": "555-9999"})
    assert resp.status_code == 400
