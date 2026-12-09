import re
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo
import pytest
from app import create_app
from app.models import (
    Appointment,
    DoctorProfile,
    MedicationDoseEvent,
    PatientProfile,
    Prescription,
    PrescriptionVersion,
    User,
    db,
)
from app.services.seed import create_admin_account
from app.services.step_up import issue_step_up_grant

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture()
def app():
    with tempfile.TemporaryDirectory() as tmpdir:
        class AdvTestConfig:
            TESTING = True
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmpdir}/adv.db"
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            SQLALCHEMY_ENGINE_OPTIONS = {}
            SECRET_KEY = "adv-test-secret"
            WTF_CSRF_ENABLED = True
            WTF_CSRF_TIME_LIMIT = 3600
            SESSION_COOKIE_HTTPONLY = True
            SESSION_COOKIE_SAMESITE = "Lax"
            SESSION_COOKIE_SECURE = False
            APP_TIMEZONE = "Asia/Kolkata"
            DEFAULT_EMERGENCY_NUMBER = "112"
            TEST_FROZEN_NOW = datetime(2026, 12, 10, 9, 0, tzinfo=IST)  # Thursday 09:00 AM IST
            UPLOAD_FOLDER = f"{tmpdir}/uploads"
            MAX_CONTENT_LENGTH = 5 * 1024 * 1024
            ALLOWED_REPORT_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "txt"}

        application = create_app(AdvTestConfig)
        with application.app_context():
            create_admin_account("Chief Admin", "admin@medivault.health", "AdminPass!2026")
        yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def get_csrf(client, path):
    resp = client.get(path, follow_redirects=True)
    html = resp.get_data(as_text=True)
    match = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html)
    assert match, f"CSRF token missing on {path}"
    return match.group(1)


def login_portal(client, portal, email, password):
    csrf = get_csrf(client, f"/auth/login/{portal}")
    return client.post(
        f"/auth/login/{portal}",
        data={"csrf_token": csrf, "email": email, "password": password},
        follow_redirects=True,
    )


def logout_from(client, page):
    csrf = get_csrf(client, page)
    return client.post("/auth/logout", data={"csrf_token": csrf}, follow_redirects=True)


def setup_approved_doctor_and_patients(app, client):
    # Register Patient 1 & Patient 2
    for name, email in [("Aarav Sharma", "aarav@example.com"), ("Priya Nair", "priya@example.com")]:
        csrf = get_csrf(client, "/auth/register")
        client.post(
            "/auth/register",
            data={
                "csrf_token": csrf,
                "full_name": name,
                "email": email,
                "password": "Password!123",
                "confirm_password": "Password!123",
                "account_type": "patient",
                "phone": "+91-98111-11222",
            },
            follow_redirects=True,
        )
        logout_from(client, "/patient/dashboard")

    # Register Doctor
    csrf = get_csrf(client, "/auth/register")
    client.post(
        "/auth/register",
        data={
            "csrf_token": csrf,
            "full_name": "Dr. Rohan Mehta",
            "email": "dr.mehta@example.com",
            "password": "Password!123",
            "confirm_password": "Password!123",
            "account_type": "doctor",
            "phone": "+91-98765-43210",
            "medical_reg_number": "MCI-554433",
            "qualification": "MBBS, MD",
            "specialization": "Cardiology",
            "hospital_affiliation": "MediVault Delhi",
        },
        follow_redirects=True,
    )

    # Admin approves doctor
    login_portal(client, "admin", "admin@medivault.health", "AdminPass!2026")
    with app.app_context():
        doc = DoctorProfile.query.filter_by(medical_reg_number="MCI-554433").first()
        doc_id = doc.id
        admin_id = User.query.filter_by(email="admin@medivault.health").first().id
        approve_grant = issue_step_up_grant(admin_id, f"admin:approve-doctor:{doc_id}")
        p1_id = PatientProfile.query.filter_by(patient_uid="MV-P0001").first().id
        p2_id = PatientProfile.query.filter_by(patient_uid="MV-P0002").first().id

    csrf = get_csrf(client, "/admin/doctors")
    client.post(
        f"/admin/doctors/{doc_id}/approve",
        data={"csrf_token": csrf, "webauthn_grant": approve_grant},
        follow_redirects=True,
    )
    logout_from(client, "/admin/doctors")
    return doc_id, p1_id, p2_id


def test_scenarios_1_to_5_medication_schedule_reminders_dose_tracking_and_versioning(app, client):
    doc_id, p1_id, _ = setup_approved_doctor_and_patients(app, client)

    # Scenario 1: Doctor creates a prescription with administration times & start/end dates
    login_portal(client, "doctor", "dr.mehta@example.com", "Password!123")
    csrf = get_csrf(client, f"/doctor/patients/{p1_id}")
    rx_resp = client.post(
        f"/doctor/patients/{p1_id}/prescriptions",
        data={
            "csrf_token": csrf,
            "medicine_name": "Metoprolol Succinate",
            "dosage": "25 mg",
            "frequency": "Twice daily",
            "preset_times": ["08:00"],
            "administration_times": "10:00, 21:30",  # Morning 08:00 + Custom 10:00 + Night 21:30
            "duration": "14 days",
            "start_date": "2026-12-10",
            "end_date": "2026-12-23",
            "prescription_date": "2026-12-10",
            "instructions": "Take with breakfast and before sleep.",
        },
        follow_redirects=True,
    )
    assert b"Metoprolol Succinate" in rx_resp.data

    with app.app_context():
        rx = Prescription.query.filter_by(patient_id=p1_id).first()
        rx_id = rx.id
        assert rx.administration_times == "08:00,10:00,21:30"
        sched_map = {s.scheduled_time: s.id for s in rx.schedules}
        assert set(sched_map.keys()) == {"08:00", "10:00", "21:30"}

    # Doctor updates prescription -> preserves PrescriptionVersion v1
    with app.app_context():
        doc_user_id = User.query.filter_by(email="dr.mehta@example.com").first().id
        rx_grant = issue_step_up_grant(doc_user_id, f"doctor:edit-prescription:{rx_id}")

    csrf_edit = get_csrf(client, f"/doctor/prescriptions/{rx_id}/edit")
    client.post(
        f"/doctor/prescriptions/{rx_id}/edit",
        data={
            "csrf_token": csrf_edit,
            "webauthn_grant": rx_grant,
            "medicine_name": "Metoprolol Succinate",
            "dosage": "50 mg",
            "frequency": "Twice daily",
            "administration_times": "08:00,10:00,21:30",
            "duration": "14 days",
            "start_date": "2026-12-10",
            "end_date": "2026-12-23",
            "prescription_date": "2026-12-10",
            "status": "Active",
            "instructions": "Titrated to 50 mg.",
        },
        follow_redirects=True,
    )
    logout_from(client, f"/doctor/patients/{p1_id}")

    with app.app_context():
        versions = PrescriptionVersion.query.filter_by(prescription_id=rx_id).all()
        assert len(versions) == 1
        assert versions[0].dosage == "25 mg"

    # Scenario 2 & 3: Patient automatically sees medicine in schedule & receives upcoming + missed reminders
    # Frozen clock is 09:00 AM IST -> 08:00 AM (>30m ago) is Missed (with clinician/label guidance),
    # 10:00 AM (in 60m) is Upcoming!
    login_portal(client, "patient", "aarav@example.com", "Password!123")
    sched_page = client.get("/patient/medicine-schedule")
    assert sched_page.status_code == 200
    assert b"Metoprolol Succinate" in sched_page.data
    assert b"50 mg" in sched_page.data
    assert b"Custom Time" in sched_page.data
    assert b"do not take a double or replacement catch-up dose" in sched_page.data

    rem_api = client.get("/patient/api/reminders")
    assert rem_api.status_code == 200
    rem_json = rem_api.get_json()
    assert any(item["medicine"] == "Metoprolol Succinate" and item["time"] == "10:00 AM" for item in rem_json["upcoming_due_soon"])
    assert any(item["medicine"] == "Metoprolol Succinate" and item["time"] == "08:00 AM" for item in rem_json["overdue"])

    # Scenario 4 & 5: Patient marks 10:00 AM dose as Taken -> dose event appears in medication history
    csrf_med = get_csrf(client, "/patient/medicine-schedule")
    dose_resp = client.post(
        "/patient/medications/dose",
        data={
            "csrf_token": csrf_med,
            "schedule_id": sched_map["10:00"],
            "scheduled_date": "2026-12-10",
            "status": "Taken",
        },
        follow_redirects=True,
    )
    assert b"Recorded Metoprolol Succinate (10:00 AM) as Taken" in dose_resp.data
    assert b"33%" in dose_resp.data  # 1 of 3 scheduled doses taken

    with app.app_context():
        ev = MedicationDoseEvent.query.filter_by(schedule_id=sched_map["10:00"]).first()
        assert ev is not None
        assert ev.status == "Taken"


def test_scenarios_6_to_13_shifts_availability_booking_double_booking_emergency_and_rbac(app, client):
    doc_id, p1_id, p2_id = setup_approved_doctor_and_patients(app, client)

    # Scenario 8: Admin assigns a Morning shift (08:00 - 14:00) to Dr. Rohan Mehta & configures emergency settings
    login_portal(client, "admin", "admin@medivault.health", "AdminPass!2026")
    csrf_sh = get_csrf(client, "/admin/shifts")
    sh_resp = client.post(
        "/admin/shifts",
        data={
            "csrf_token": csrf_sh,
            "doctor_id": doc_id,
            "shift_type": "Morning",
            "department": "Cardiology",
            "start_time": "08:00",
            "end_time": "14:00",
            "effective_from": "2026-12-01",
            "slot_duration_minutes": "30",
            "working_days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
        },
        follow_redirects=True,
    )
    assert b"Shift assigned to Dr. Rohan Mehta" in sh_resp.data

    # Overlapping shift assignment for same doctor is rejected
    csrf_sh2 = get_csrf(client, "/admin/shifts")
    overlap_resp = client.post(
        "/admin/shifts",
        data={
            "csrf_token": csrf_sh2,
            "doctor_id": doc_id,
            "shift_type": "Custom",
            "department": "Cardiology",
            "start_time": "12:00",
            "end_time": "16:00",
            "effective_from": "2026-12-01",
            "working_days": ["Thu"],
        },
        follow_redirects=True,
    )
    assert b"Shift overlaps with existing Morning shift" in overlap_resp.data

    # Verify Daily, Weekly, and Monthly duty rosters render
    assert client.get("/admin/shifts?roster=daily&date=2026-12-10").status_code == 200
    assert client.get("/admin/shifts?roster=weekly&date=2026-12-10").status_code == 200
    assert client.get("/admin/shifts?roster=monthly&date=2026-12-10").status_code == 200

    # Admin updates Hospital Emergency Contacts (including India 112)
    csrf_em = get_csrf(client, "/admin/emergency-settings")
    em_resp = client.post(
        "/admin/emergency-settings",
        data={
            "csrf_token": csrf_em,
            "hospital_name": "MediVault AIIMS Trauma Wing",
            "emergency_phone": "+91-11-2659-4404",
            "ambulance_phone": "+91-11-2659-4405",
            "national_emergency_number": "112",
            "emergency_address": "Ansari Nagar, New Delhi",
            "warning_disclaimer": "Does not replace emergency medical services.",
        },
        follow_redirects=True,
    )
    assert b"Hospital emergency contact settings saved" in em_resp.data
    logout_from(client, "/admin/emergency-settings")

    # Scenario 9 & 10: At 09:00 AM IST (inside 08:00-14:00 shift), Patient 1 sees doctor as On Duty
    # and can initiate tel: call to doctor's registered number, hospital emergency, and 112!
    login_portal(client, "patient", "aarav@example.com", "Password!123")
    avail_page = client.get("/patient/available-doctors")
    assert avail_page.status_code == 200
    assert b"Dr. Rohan Mehta" in avail_page.data
    assert b"On Duty" in avail_page.data

    emerg_page = client.get("/patient/emergency")
    assert emerg_page.status_code == 200
    assert b"tel:+91-98765-43210" in emerg_page.data
    assert b"tel:+91-11-2659-4404" in emerg_page.data
    assert b"tel:112" in emerg_page.data
    assert b"Does not replace emergency medical services" in emerg_page.data

    # Scenario 6: Patient 1 books an appointment within the doctor's shift (10:30 AM on 2026-12-10)
    slots_json = client.get(f"/patient/api/doctors/{doc_id}/slots?date=2026-12-10").get_json()
    slot_times = [s["time"] for s in slots_json["slots"]]
    assert "10:30" in slot_times
    assert "16:00" not in slot_times  # Outside 08:00-14:00 morning shift!

    csrf_appt = get_csrf(client, "/patient/appointments")
    outside_shift = client.post(
        "/patient/appointments",
        data={
            "csrf_token": csrf_appt,
            "action": "book",
            "doctor_id": doc_id,
            "appointment_date": "2026-12-10",
            "appointment_time": "16:00",
            "visit_type": "In-Person",
            "reason": "Outside shift attempt",
        },
        follow_redirects=True,
    )
    assert b"outside the doctor&#39;s available working shift" in outside_shift.data or b"outside the doctor's available working shift" in outside_shift.data

    csrf_appt2 = get_csrf(client, "/patient/appointments")
    book_ok = client.post(
        "/patient/appointments",
        data={
            "csrf_token": csrf_appt2,
            "action": "book",
            "doctor_id": doc_id,
            "appointment_date": "2026-12-10",
            "appointment_time": "10:30",
            "visit_type": "In-Person",
            "reason": "Chest discomfort evaluation",
        },
        follow_redirects=True,
    )
    assert b"Appointment booked successfully" in book_ok.data

    # Scenario 13: Patients cannot change prescriptions, doctor shifts, or emergency settings
    assert client.get("/admin/shifts").status_code == 403
    assert client.post("/admin/shifts", data={}).status_code in (400, 403)
    assert client.get("/admin/emergency-settings").status_code == 403
    assert client.get("/doctor/duty-schedule").status_code == 403
    assert client.get("/admin/medications").status_code == 403
    logout_from(client, "/patient/dashboard")

    # Scenario 12: Patient 2 attempts to double-book the same 10:30 AM slot -> Prevented!
    login_portal(client, "patient", "priya@example.com", "Password!123")
    csrf_p2 = get_csrf(client, "/patient/appointments")
    double_book = client.post(
        "/patient/appointments",
        data={
            "csrf_token": csrf_p2,
            "action": "book",
            "doctor_id": doc_id,
            "appointment_date": "2026-12-10",
            "appointment_time": "10:30",
            "visit_type": "In-Person",
            "reason": "Duplicate slot attempt",
        },
        follow_redirects=True,
    )
    assert b"already booked" in double_book.data or b"outside the doctor" in double_book.data
    logout_from(client, "/patient/dashboard")

    # Scenario 7: Doctor sees the appointment on their dashboard & appointments page, and accepts it
    login_portal(client, "doctor", "dr.mehta@example.com", "Password!123")
    doc_appts = client.get("/doctor/appointments")
    assert b"Aarav Sharma" in doc_appts.data
    assert b"Chest discomfort evaluation" in doc_appts.data

    with app.app_context():
        appt_id = Appointment.query.filter_by(patient_id=p1_id).first().id

    csrf_acc = get_csrf(client, "/doctor/appointments")
    acc_resp = client.post(
        f"/doctor/appointments/{appt_id}/status",
        data={"csrf_token": csrf_acc, "status": "Confirmed"},
        follow_redirects=True,
    )
    assert b"Confirmed" in acc_resp.data
    assert client.get("/doctor/duty-schedule").status_code == 200
    logout_from(client, "/doctor/dashboard")

    # Scenario 11: Advance clock to 14:15 PM IST (after 08:00-14:00 Morning shift ends)
    # -> Doctor becomes Off Duty / unavailable!
    app.config["TEST_FROZEN_NOW"] = datetime(2026, 12, 10, 14, 15, tzinfo=IST)
    login_portal(client, "patient", "aarav@example.com", "Password!123")
    after_shift = client.get("/patient/available-doctors")
    html_after = after_shift.get_data(as_text=True)
    assert "Doctors On Duty Right Now (0)" in html_after
    assert "Off Duty" in html_after
    logout_from(client, "/patient/dashboard")

    # Bonus Overnight Shift & Leave check: Admin assigns Night shift (20:00 - 08:00)
    login_portal(client, "admin", "admin@medivault.health", "AdminPass!2026")
    csrf_night = get_csrf(client, "/admin/shifts")
    night_resp = client.post(
        "/admin/shifts",
        data={
            "csrf_token": csrf_night,
            "doctor_id": doc_id,
            "shift_type": "Night",
            "department": "Cardiology",
            "start_time": "20:00",
            "end_time": "08:00",
            "effective_from": "2026-12-01",
            "working_days": ["Thu"],  # Starts Thursday 20:00 -> Friday 08:00
        },
        follow_redirects=True,
    )
    assert b"Shift assigned" in night_resp.data
    logout_from(client, "/admin/shifts")

    # Friday 02:30 AM IST (overnight continuation from Thursday night shift!) -> On Duty!
    app.config["TEST_FROZEN_NOW"] = datetime(2026, 12, 11, 2, 30, tzinfo=IST)
    login_portal(client, "patient", "aarav@example.com", "Password!123")
    overnight_html = client.get("/patient/available-doctors").get_data(as_text=True)
    assert "Doctors On Duty Right Now (1)" in overnight_html
    assert "Cardiology" in overnight_html
