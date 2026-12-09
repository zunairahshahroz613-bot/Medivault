import os
import uuid
from datetime import date, timedelta
from flask import current_app
from app.models import (
    Appointment,
    AppointmentSlotLock,
    DoctorProfile,
    DoctorShift,
    HospitalEmergencyContact,
    MedicalRecord,
    MedicalReport,
    PatientProfile,
    Prescription,
    User,
    db,
    utcnow,
)
from app.services.audit import record_audit
from app.services.medication_service import sync_prescription_schedules
from app.services.patient_id import generate_next_patient_uid
from app.services.time_utils import today_local


def create_admin_account(full_name: str, email: str, password: str) -> User:
    clean_email = email.strip().lower()
    existing = User.query.filter_by(email=clean_email).first()
    if existing:
        if existing.role != "admin":
            raise ValueError(f"Email {clean_email} is already registered under role '{existing.role}'.")
        return existing

    admin = User(
        full_name=full_name.strip(),
        email=clean_email,
        role="admin",
        account_status="active",
    )
    admin.set_password(password)
    db.session.add(admin)
    db.session.flush()
    record_audit(
        "ADMIN_CREATED",
        "user",
        admin.id,
        f"Administrator account created for {clean_email}.",
        actor=admin,
    )
    db.session.commit()
    return admin


def _write_demo_report(upload_dir: str, title: str, body: str) -> tuple[str, str, str, int]:
    os.makedirs(upload_dir, exist_ok=True)
    stored = f"{uuid.uuid4().hex}.txt"
    full_path = os.path.join(upload_dir, stored)
    content = f"MEDIVAULT CLINICAL DIAGNOSTIC REPORT\n{'=' * 42}\nTitle: {title}\n\n{body}\n"
    with open(full_path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return f"{title.lower().replace(' ', '_')}.txt", stored, "text/plain", os.path.getsize(full_path)


DEMO_EMAIL_DOMAINS = ("@medivault.health", "@example.com")


def find_demo_and_test_accounts() -> list[User]:
    """Return existing synthetic/demo or test accounts for pre-deployment review (non-destructive)."""
    all_users = User.query.order_by(User.role.asc(), User.id.asc()).all()
    return [
        u for u in all_users if any(u.email.lower().endswith(dom) for dom in DEMO_EMAIL_DOMAINS)
    ]


def seed_demo_data() -> bool:
    """Populate demonstration records if DEMO_MODE is active and the DB has no clinical records yet."""
    if not current_app.config.get("DEMO_MODE", False):
        raise RuntimeError(
            "Synthetic demo seeding is disabled outside development/demo mode. "
            "Set FLASK_ENV=development and MEDIVAULT_DEMO_MODE=true for local demo seeding."
        )

    admin = create_admin_account(
        "Marcus Vance (HIM Admin)",
        os.environ.get("ADMIN_EMAIL", "admin@medivault.health"),
        os.environ.get("ADMIN_PASSWORD", "AdminVault!2026"),
    )

    if DoctorProfile.query.first() is not None or PatientProfile.query.first() is not None:
        ensure_extended_demo_data(admin)
        return False

    today = date.today()
    upload_dir = current_app.config["UPLOAD_FOLDER"]

    # Approved doctors
    doc1_user = User(
        full_name="Dr. Maya Chen, MD",
        email="dr.chen@medivault.health",
        role="doctor",
        account_status="active",
    )
    doc1_user.set_password("DoctorVault!2026")
    db.session.add(doc1_user)
    db.session.flush()

    doc1 = DoctorProfile(
        user_id=doc1_user.id,
        medical_reg_number="MD-948210",
        qualification="MD, FACC",
        specialization="Cardiology",
        hospital_affiliation="MediVault Heart & Vascular Institute",
        phone="+1 (555) 201-4400",
        approval_status="approved",
        approved_by_id=admin.id,
        approved_at=utcnow(),
    )
    db.session.add(doc1)

    doc2_user = User(
        full_name="Dr. Arjun Patel, MD",
        email="dr.patel@medivault.health",
        role="doctor",
        account_status="active",
    )
    doc2_user.set_password("DoctorVault!2026")
    db.session.add(doc2_user)
    db.session.flush()

    doc2 = DoctorProfile(
        user_id=doc2_user.id,
        medical_reg_number="MD-812405",
        qualification="MD, Internal Medicine",
        specialization="Internal Medicine",
        hospital_affiliation="MediVault General Hospital",
        phone="+1 (555) 201-4422",
        approval_status="approved",
        approved_by_id=admin.id,
        approved_at=utcnow(),
    )
    db.session.add(doc2)

    # Pending doctor awaiting Admin approval
    pending_user = User(
        full_name="Dr. Elena Rostova, MD",
        email="dr.pending@medivault.health",
        role="doctor",
        account_status="pending",
    )
    pending_user.set_password("DoctorVault!2026")
    db.session.add(pending_user)
    db.session.flush()

    db.session.add(
        DoctorProfile(
            user_id=pending_user.id,
            medical_reg_number="MD-774102",
            qualification="MD, PhD Neurology",
            specialization="Neurology",
            hospital_affiliation="MediVault Neurosciences Center",
            phone="+1 (555) 201-4499",
            approval_status="pending",
        )
    )

    # Patients with sequential MV-P0001..MV-P0004 IDs
    patients_spec = [
        (
            "Liam Henderson",
            "liam.patient@medivault.health",
            date(1979, 4, 18),
            "Male",
            "O+",
            "+1 (555) 234-8910",
            "742 Cedar Grove Ave, Boston, MA",
            "Claire Henderson · +1 (555) 234-8911",
            "Penicillin, Shellfish",
        ),
        (
            "Sophia Alverez",
            "sophia.patient@medivault.health",
            date(1991, 9, 3),
            "Female",
            "A-",
            "+1 (555) 489-1204",
            "192 Harbor View Rd, Cambridge, MA",
            "Mateo Alverez · +1 (555) 489-1299",
            "Sulfa Drugs, Latex",
        ),
        (
            "Eleanor Brooks",
            "eleanor.patient@medivault.health",
            date(1958, 12, 14),
            "Female",
            "B+",
            "+1 (555) 612-7740",
            "88 Willow Creek Ln, Brookline, MA",
            "Hannah Brooks · +1 (555) 612-7745",
            "Aspirin, NSAIDs",
        ),
        (
            "Noah Takahashi",
            "noah.patient@medivault.health",
            date(2002, 6, 27),
            "Male",
            "AB+",
            "+1 (555) 790-3321",
            "510 Commonwealth Ave, Boston, MA",
            "Kenji Takahashi · +1 (555) 790-3300",
            "No Known Drug Allergies",
        ),
    ]

    patient_profiles = []
    for name, email, dob, gender, blood, phone, addr, emergency, allergies in patients_spec:
        u = User(full_name=name, email=email, role="patient", account_status="active")
        u.set_password("PatientVault!2026")
        db.session.add(u)
        db.session.flush()
        uid = generate_next_patient_uid()
        p = PatientProfile(
            user_id=u.id,
            patient_uid=uid,
            date_of_birth=dob,
            gender=gender,
            blood_group=blood,
            phone=phone,
            address=addr,
            emergency_contact=emergency,
            allergies=allergies,
        )
        db.session.add(p)
        db.session.flush()
        patient_profiles.append(p)

    p1, p2, p3, p4 = patient_profiles

    # Medical Records
    db.session.add_all(
        [
            MedicalRecord(
                patient_id=p1.id,
                doctor_id=doc1.id,
                diagnosis="Essential Hypertension (Stage 1)",
                symptoms="Occasional morning occipital headache, mild exertional fatigue",
                clinical_observations="BP 136/86 mmHg, HR 74 bpm regular, normal S1/S2 without murmur.",
                treatment="Continue Lisinopril 10 mg daily, low-sodium DASH diet, home BP log.",
                consultation_notes="Reviewed fasting lipid panel; LDL improved from baseline.",
                consultation_date=today - timedelta(days=5),
            ),
            MedicalRecord(
                patient_id=p1.id,
                doctor_id=doc2.id,
                diagnosis="Mixed Hyperlipidemia",
                symptoms="Asymptomatic; detected on routine annual screening",
                clinical_observations="BMI 26.4, no xanthomas, peripheral pulses 2+ bilaterally.",
                treatment="Atorvastatin 20 mg nightly; repeat lipid panel in 12 weeks.",
                consultation_notes="Discussed dietary fiber intake and aerobic exercise 150 min/week.",
                consultation_date=today - timedelta(days=28),
            ),
            MedicalRecord(
                patient_id=p2.id,
                doctor_id=doc2.id,
                diagnosis="Mild Persistent Asthma",
                symptoms="Nocturnal dry cough, wheezing during cold-weather runs",
                clinical_observations="Mild end-expiratory wheezes bilaterally; SpO2 99% on room air.",
                treatment="Albuterol HFA PRN prior to exercise; avoid triggers.",
                consultation_notes="Demonstrated spacer technique; asthma action plan updated.",
                consultation_date=today - timedelta(days=12),
            ),
            MedicalRecord(
                patient_id=p3.id,
                doctor_id=doc2.id,
                diagnosis="Type 2 Diabetes Mellitus without Complications",
                symptoms="Stable glycemic control, no polyuria or paresthesia",
                clinical_observations="BP 126/78 mmHg, monofilament foot exam intact bilaterally.",
                treatment="Metformin ER 500 mg twice daily with meals.",
                consultation_notes="HbA1c 6.9%; continue annual retinal and nephropathy screening.",
                consultation_date=today - timedelta(days=18),
            ),
        ]
    )

    # Prescriptions
    db.session.add_all(
        [
            Prescription(
                patient_id=p1.id,
                doctor_id=doc1.id,
                medicine_name="Lisinopril",
                dosage="10 mg",
                frequency="Once daily (morning)",
                duration="90 days",
                instructions="Take with or without food. Monitor home blood pressure daily.",
                prescription_date=today - timedelta(days=5),
                status="Active",
            ),
            Prescription(
                patient_id=p1.id,
                doctor_id=doc1.id,
                medicine_name="Atorvastatin",
                dosage="20 mg",
                frequency="Once daily (bedtime)",
                duration="90 days",
                instructions="Avoid excessive grapefruit juice. Report unexplained muscle aches.",
                prescription_date=today - timedelta(days=28),
                status="Active",
            ),
            Prescription(
                patient_id=p2.id,
                doctor_id=doc2.id,
                medicine_name="Albuterol Sulfate HFA",
                dosage="90 mcg/actuation",
                frequency="2 puffs every 4-6 hours PRN",
                duration="60 days",
                instructions="Use 15 minutes before exercise or for acute wheezing.",
                prescription_date=today - timedelta(days=12),
                status="Active",
            ),
            Prescription(
                patient_id=p3.id,
                doctor_id=doc2.id,
                medicine_name="Metformin ER",
                dosage="500 mg",
                frequency="Twice daily with meals",
                duration="90 days",
                instructions="Take with breakfast and dinner to reduce GI discomfort.",
                prescription_date=today - timedelta(days=18),
                status="Active",
            ),
        ]
    )

    # Appointments
    db.session.add_all(
        [
            Appointment(
                patient_id=p1.id,
                doctor_id=doc1.id,
                appointment_date=today + timedelta(days=2),
                appointment_time="10:00",
                visit_type="In-Person",
                reason="Cardiology blood pressure & ECG follow-up",
                status="Confirmed",
                notes="Bring 2-week home blood pressure log.",
            ),
            Appointment(
                patient_id=p1.id,
                doctor_id=doc2.id,
                appointment_date=today - timedelta(days=28),
                appointment_time="14:30",
                visit_type="In-Person",
                reason="Annual preventive physical & lipid panel review",
                status="Completed",
                notes="Completed routine metabolic & lipid screening.",
            ),
            Appointment(
                patient_id=p2.id,
                doctor_id=doc2.id,
                appointment_date=today + timedelta(days=4),
                appointment_time="11:30",
                visit_type="Telehealth",
                reason="Asthma symptom check & spirometry follow-up",
                status="Scheduled",
                notes="Video visit link available 10 minutes prior.",
            ),
            Appointment(
                patient_id=p3.id,
                doctor_id=doc2.id,
                appointment_date=today + timedelta(days=1),
                appointment_time="09:30",
                visit_type="In-Person",
                reason="Quarterly HbA1c & diabetes care review",
                status="Confirmed",
                notes="Fasting blood draw scheduled 30 min prior.",
            ),
            Appointment(
                patient_id=p4.id,
                doctor_id=doc1.id,
                appointment_date=today + timedelta(days=5),
                appointment_time="15:00",
                visit_type="In-Person",
                reason="Pre-participation athletic cardiac clearance",
                status="Scheduled",
                notes="",
            ),
        ]
    )

    # Sample Medical Reports
    r1_orig, r1_stored, r1_mime, r1_size = _write_demo_report(
        upload_dir,
        "Lipid and Metabolic Panel",
        "Patient: Liam Henderson (MV-P0001)\n"
        "Total Cholesterol: 208 mg/dL (Desirable < 200)\n"
        "LDL Cholesterol: 126 mg/dL (Target < 100)\n"
        "HDL Cholesterol: 54 mg/dL (Normal > 40)\n"
        "Serum Creatinine: 0.94 mg/dL (Normal 0.70 - 1.30)\n"
        "Potassium: 4.2 mmol/L (Normal 3.5 - 5.1)\n",
    )
    r2_orig, r2_stored, r2_mime, r2_size = _write_demo_report(
        upload_dir,
        "Pulmonary Spirometry Summary",
        "Patient: Sophia Alverez (MV-P0002)\n"
        "FEV1: 92% predicted\n"
        "FVC: 97% predicted\n"
        "FEV1/FVC Ratio: 0.81 (Normal)\n"
        "Impression: Well-preserved baseline ventilatory function.",
    )
    r3_orig, r3_stored, r3_mime, r3_size = _write_demo_report(
        upload_dir,
        "Quarterly HbA1c Lab Report",
        "Patient: Eleanor Brooks (MV-P0003)\n"
        "Hemoglobin A1c: 6.9% (Target < 7.0%)\n"
        "Fasting Glucose: 124 mg/dL\n"
        "eGFR: > 60 mL/min/1.73m2",
    )

    db.session.add_all(
        [
            MedicalReport(
                patient_id=p1.id,
                uploaded_by_id=doc1_user.id,
                doctor_id=doc1.id,
                title="Comprehensive Lipid & Metabolic Panel",
                report_type="Lab Report",
                report_date=today - timedelta(days=5),
                notes="LDL trending down on Atorvastatin 20 mg.",
                original_filename=r1_orig,
                stored_filename=r1_stored,
                mime_type=r1_mime,
                file_size=r1_size,
            ),
            MedicalReport(
                patient_id=p2.id,
                uploaded_by_id=doc2_user.id,
                doctor_id=doc2.id,
                title="Pulmonary Function & Spirometry",
                report_type="Diagnostic",
                report_date=today - timedelta(days=12),
                notes="Baseline spirometry normal.",
                original_filename=r2_orig,
                stored_filename=r2_stored,
                mime_type=r2_mime,
                file_size=r2_size,
            ),
            MedicalReport(
                patient_id=p3.id,
                uploaded_by_id=doc2_user.id,
                doctor_id=doc2.id,
                title="Quarterly HbA1c & Renal Screening",
                report_type="Lab Report",
                report_date=today - timedelta(days=18),
                notes="Glycemic target met.",
                original_filename=r3_orig,
                stored_filename=r3_stored,
                mime_type=r3_mime,
                file_size=r3_size,
            ),
        ]
    )

    record_audit(
        "DEMO_SEED_INITIALIZED",
        "system",
        "seed",
        "Initialized demo doctors (2 approved, 1 pending) and 4 patients (MV-P0001..MV-P0004).",
        actor=admin,
    )
    db.session.commit()
    ensure_extended_demo_data(admin)
    return True


def ensure_extended_demo_data(admin: User | None = None) -> None:
    """Idempotently backfill shifts, medication schedules, assigned doctors, slot locks, and emergency contacts."""
    today = today_local()

    if HospitalEmergencyContact.query.first() is None:
        db.session.add(
            HospitalEmergencyContact(
                hospital_name="MediVault Super Specialty Hospital",
                emergency_phone="+91-11-2658-8500",
                ambulance_phone="+91-11-2658-8599",
                national_emergency_number="112",
                emergency_address="24x7 Emergency & Trauma Center, MediVault Campus, New Delhi",
                is_primary=True,
                updated_by_id=admin.id if admin else None,
            )
        )

    doc1 = DoctorProfile.query.filter_by(medical_reg_number="MD-948210").first()
    doc2 = DoctorProfile.query.filter_by(medical_reg_number="MD-812405").first()

    if doc1:
        doc1.department = "Cardiology"
        if not doc1.phone:
            doc1.phone = "+91-98100-44100"
        if not doc1.shifts:
            db.session.add(
                DoctorShift(
                    doctor_id=doc1.id,
                    shift_type="Morning",
                    start_time="08:00",
                    end_time="14:00",
                    working_days="Mon,Tue,Wed,Thu,Fri,Sat,Sun",
                    effective_from=today - timedelta(days=30),
                    effective_to=None,
                    department="Cardiology",
                    slot_duration_minutes=30,
                    break_start="11:30",
                    break_end="12:00",
                    availability_status="Active",
                    created_by_id=admin.id if admin else None,
                )
            )

    if doc2:
        doc2.department = "Internal Medicine"
        if not doc2.phone:
            doc2.phone = "+91-98100-44200"
        if not doc2.shifts:
            db.session.add(
                DoctorShift(
                    doctor_id=doc2.id,
                    shift_type="Evening",
                    start_time="14:00",
                    end_time="20:00",
                    working_days="Mon,Tue,Wed,Thu,Fri,Sat,Sun",
                    effective_from=today - timedelta(days=30),
                    effective_to=None,
                    department="Internal Medicine",
                    slot_duration_minutes=30,
                    break_start="17:00",
                    break_end="17:30",
                    availability_status="Active",
                    created_by_id=admin.id if admin else None,
                )
            )

    # Assign primary doctors to demo patients if unset
    for idx, pat in enumerate(PatientProfile.query.order_by(PatientProfile.id.asc()).all()):
        if not pat.assigned_doctor_id:
            if idx % 2 == 0 and doc1:
                pat.assigned_doctor_id = doc1.id
            elif doc2:
                pat.assigned_doctor_id = doc2.id

    # Sync schedules for all existing prescriptions so Medicine Schedule & Reminders work immediately
    sample_times_map = {
        "Lisinopril": "08:00",
        "Atorvastatin": "21:00",
        "Albuterol Sulfate HFA": "08:00,14:00,20:00",
        "Metformin ER": "08:30,20:30",
    }
    for rx in Prescription.query.all():
        if not rx.start_date:
            rx.start_date = rx.prescription_date
        if not rx.end_date or rx.end_date < today:
            rx.end_date = today + timedelta(days=60)
        if not rx.schedules:
            if rx.medicine_name in sample_times_map:
                rx.administration_times = sample_times_map[rx.medicine_name]
            sync_prescription_schedules(rx)

    # Backfill active AppointmentSlotLocks
    for appt in Appointment.query.filter(Appointment.status.in_(["Scheduled", "Confirmed"])).all():
        if not appt.slot_lock:
            exists = AppointmentSlotLock.query.filter_by(
                doctor_id=appt.doctor_id,
                appointment_date=appt.appointment_date,
                appointment_time=appt.appointment_time,
            ).first()
            if not exists:
                db.session.add(
                    AppointmentSlotLock(
                        appointment_id=appt.id,
                        doctor_id=appt.doctor_id,
                        appointment_date=appt.appointment_date,
                        appointment_time=appt.appointment_time,
                    )
                )

    db.session.commit()
