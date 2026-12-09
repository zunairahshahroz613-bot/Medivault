from datetime import datetime, timezone
from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

db = SQLAlchemy()


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(180), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), nullable=False, index=True)  # patient, doctor, admin
    account_status = db.Column(
        db.String(20), nullable=False, default="active", index=True
    )  # active, pending, rejected, suspended
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    patient_profile = db.relationship(
        "PatientProfile",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )
    doctor_profile = db.relationship(
        "DoctorProfile",
        back_populates="user",
        uselist=False,
        foreign_keys="DoctorProfile.user_id",
        cascade="all, delete-orphan",
    )
    notifications = db.relationship(
        "Notification",
        back_populates="user",
        cascade="all, delete-orphan",
        order_by="Notification.created_at.desc(), Notification.id.desc()",
    )

    def set_password(self, raw_password: str) -> None:
        self.password_hash = generate_password_hash(raw_password)

    def check_password(self, raw_password: str) -> bool:
        return check_password_hash(self.password_hash, raw_password)

    @property
    def is_active(self) -> bool:
        return self.account_status in ("active", "pending")


class UserPasskey(db.Model):
    """Public WebAuthn credential data; biometric templates stay on the user's device."""
    __tablename__ = "user_passkeys"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    credential_id = db.Column(db.String(1024), nullable=False, unique=True)
    credential_public_key = db.Column(db.Text, nullable=False)
    sign_count = db.Column(db.Integer, nullable=False, default=0)
    auth_method = db.Column(db.String(30), nullable=False, default="fingerprint")  # face_id, fingerprint
    label = db.Column(db.String(80), nullable=False, default="Fingerprint")
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class PasswordResetToken(db.Model):
    """Single-use, short-lived password reset token."""
    __tablename__ = "password_reset_tokens"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    used_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class StepUpGrant(db.Model):
    """Single-use, short-lived authorization for one sensitive form submission."""
    __tablename__ = "step_up_grants"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    purpose = db.Column(db.String(120), nullable=False)
    token_hash = db.Column(db.String(64), nullable=False, unique=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    consumed_at = db.Column(db.DateTime, nullable=True)


class PatientProfile(db.Model):
    __tablename__ = "patient_profiles"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    patient_uid = db.Column(db.String(20), unique=True, nullable=False, index=True)
    assigned_doctor_id = db.Column(
        db.Integer, db.ForeignKey("doctor_profiles.id", ondelete="SET NULL"), nullable=True
    )
    date_of_birth = db.Column(db.Date, nullable=True)
    gender = db.Column(db.String(30), default="Prefer not to say")
    blood_group = db.Column(db.String(10), default="Unknown")
    phone = db.Column(db.String(30), nullable=False, default="")
    address = db.Column(db.String(255), default="")
    emergency_contact = db.Column(db.String(160), default="")
    allergies = db.Column(db.Text, default="None recorded")
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    user = db.relationship("User", back_populates="patient_profile")
    assigned_doctor = db.relationship("DoctorProfile", foreign_keys=[assigned_doctor_id])
    medical_records = db.relationship(
        "MedicalRecord",
        back_populates="patient",
        cascade="all, delete-orphan",
        order_by="MedicalRecord.consultation_date.desc(), MedicalRecord.id.desc()",
    )
    prescriptions = db.relationship(
        "Prescription",
        back_populates="patient",
        cascade="all, delete-orphan",
        order_by="Prescription.prescription_date.desc(), Prescription.id.desc()",
    )
    medication_schedules = db.relationship(
        "MedicationSchedule",
        back_populates="patient",
        cascade="all, delete-orphan",
        order_by="MedicationSchedule.scheduled_time.asc()",
    )
    dose_events = db.relationship(
        "MedicationDoseEvent",
        back_populates="patient",
        cascade="all, delete-orphan",
        order_by="MedicationDoseEvent.scheduled_date.desc(), MedicationDoseEvent.scheduled_time.desc()",
    )
    appointments = db.relationship(
        "Appointment",
        back_populates="patient",
        cascade="all, delete-orphan",
        order_by="Appointment.appointment_date.desc(), Appointment.appointment_time.desc()",
    )
    medical_reports = db.relationship(
        "MedicalReport",
        back_populates="patient",
        cascade="all, delete-orphan",
        order_by="MedicalReport.report_date.desc(), MedicalReport.id.desc()",
    )


class DoctorProfile(db.Model):
    __tablename__ = "doctor_profiles"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    medical_reg_number = db.Column(db.String(60), unique=True, nullable=False)
    qualification = db.Column(db.String(120), nullable=False)
    specialization = db.Column(db.String(120), nullable=False)
    department = db.Column(db.String(120), nullable=False, default="General Medicine")
    hospital_affiliation = db.Column(db.String(160), default="MediVault General Hospital")
    phone = db.Column(db.String(30), default="")
    approval_status = db.Column(
        db.String(20), nullable=False, default="pending", index=True
    )  # pending, approved, rejected
    approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    rejection_reason = db.Column(db.String(255), default="")
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    user = db.relationship("User", back_populates="doctor_profile", foreign_keys=[user_id])
    approved_by = db.relationship("User", foreign_keys=[approved_by_id])
    medical_records = db.relationship("MedicalRecord", back_populates="doctor")
    prescriptions = db.relationship("Prescription", back_populates="doctor")
    appointments = db.relationship("Appointment", back_populates="doctor")
    medical_reports = db.relationship("MedicalReport", back_populates="doctor")
    shifts = db.relationship(
        "DoctorShift",
        back_populates="doctor",
        cascade="all, delete-orphan",
        order_by="DoctorShift.effective_from.desc(), DoctorShift.start_time.asc()",
    )
    availabilities = db.relationship(
        "DoctorAvailability",
        back_populates="doctor",
        cascade="all, delete-orphan",
    )
    leaves = db.relationship(
        "DoctorLeave",
        back_populates="doctor",
        cascade="all, delete-orphan",
        order_by="DoctorLeave.start_date.desc()",
    )


class MedicalRecord(db.Model):
    __tablename__ = "medical_records"

    id = db.Column(db.Integer, primary_key=True)
    patient_id = db.Column(
        db.Integer, db.ForeignKey("patient_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    doctor_id = db.Column(
        db.Integer, db.ForeignKey("doctor_profiles.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    diagnosis = db.Column(db.String(200), nullable=False)
    symptoms = db.Column(db.Text, nullable=False, default="")
    clinical_observations = db.Column(db.Text, nullable=False, default="")
    treatment = db.Column(db.Text, nullable=False, default="")
    consultation_notes = db.Column(db.Text, nullable=False, default="")
    consultation_date = db.Column(db.Date, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    patient = db.relationship("PatientProfile", back_populates="medical_records")
    doctor = db.relationship("DoctorProfile", back_populates="medical_records")


class Prescription(db.Model):
    __tablename__ = "prescriptions"

    id = db.Column(db.Integer, primary_key=True)
    patient_id = db.Column(
        db.Integer, db.ForeignKey("patient_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    doctor_id = db.Column(
        db.Integer, db.ForeignKey("doctor_profiles.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    medicine_name = db.Column(db.String(160), nullable=False)
    dosage = db.Column(db.String(80), nullable=False)
    frequency = db.Column(db.String(120), nullable=False)
    administration_times = db.Column(db.String(160), nullable=False, default="08:00")
    duration = db.Column(db.String(80), nullable=False)
    start_date = db.Column(db.Date, nullable=True)
    end_date = db.Column(db.Date, nullable=True)
    instructions = db.Column(db.Text, default="")
    prescription_date = db.Column(db.Date, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="Active")
    version_number = db.Column(db.Integer, nullable=False, default=1)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    patient = db.relationship("PatientProfile", back_populates="prescriptions")
    doctor = db.relationship("DoctorProfile", back_populates="prescriptions")
    schedules = db.relationship(
        "MedicationSchedule",
        back_populates="prescription",
        cascade="all, delete-orphan",
        order_by="MedicationSchedule.scheduled_time.asc()",
    )
    versions = db.relationship(
        "PrescriptionVersion",
        back_populates="prescription",
        cascade="all, delete-orphan",
        order_by="PrescriptionVersion.version_number.desc()",
    )


class PrescriptionVersion(db.Model):
    """Immutable history of previous prescription revisions."""
    __tablename__ = "prescription_versions"

    id = db.Column(db.Integer, primary_key=True)
    prescription_id = db.Column(
        db.Integer, db.ForeignKey("prescriptions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version_number = db.Column(db.Integer, nullable=False)
    medicine_name = db.Column(db.String(160), nullable=False)
    dosage = db.Column(db.String(80), nullable=False)
    frequency = db.Column(db.String(120), nullable=False)
    administration_times = db.Column(db.String(160), nullable=False, default="08:00")
    duration = db.Column(db.String(80), nullable=False)
    start_date = db.Column(db.Date, nullable=True)
    end_date = db.Column(db.Date, nullable=True)
    instructions = db.Column(db.Text, default="")
    status = db.Column(db.String(20), nullable=False)
    changed_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    changed_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    prescription = db.relationship("Prescription", back_populates="versions")
    changed_by = db.relationship("User", foreign_keys=[changed_by_id])


class MedicationSchedule(db.Model):
    __tablename__ = "medication_schedules"

    id = db.Column(db.Integer, primary_key=True)
    prescription_id = db.Column(
        db.Integer, db.ForeignKey("prescriptions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    patient_id = db.Column(
        db.Integer, db.ForeignKey("patient_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    scheduled_time = db.Column(db.String(10), nullable=False)  # HH:MM (24h)
    time_of_day = db.Column(db.String(20), nullable=False, default="Morning")  # Morning, Afternoon, Night
    is_custom_time = db.Column(db.Boolean, nullable=False, default=False)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    prescription = db.relationship("Prescription", back_populates="schedules")
    patient = db.relationship("PatientProfile", back_populates="medication_schedules")
    dose_events = db.relationship(
        "MedicationDoseEvent",
        back_populates="schedule",
        cascade="all, delete-orphan",
    )


class MedicationDoseEvent(db.Model):
    __tablename__ = "medication_dose_events"
    __table_args__ = (
        db.UniqueConstraint("schedule_id", "scheduled_date", name="uq_schedule_dose_date"),
    )

    id = db.Column(db.Integer, primary_key=True)
    schedule_id = db.Column(
        db.Integer, db.ForeignKey("medication_schedules.id", ondelete="CASCADE"), nullable=False, index=True
    )
    prescription_id = db.Column(
        db.Integer, db.ForeignKey("prescriptions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    patient_id = db.Column(
        db.Integer, db.ForeignKey("patient_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    scheduled_date = db.Column(db.Date, nullable=False, index=True)
    scheduled_time = db.Column(db.String(10), nullable=False)
    status = db.Column(db.String(20), nullable=False)  # Taken, Skipped, Missed
    action_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    notes = db.Column(db.String(255), default="")

    schedule = db.relationship("MedicationSchedule", back_populates="dose_events")
    prescription = db.relationship("Prescription")
    patient = db.relationship("PatientProfile", back_populates="dose_events")


class Notification(db.Model):
    __tablename__ = "notifications"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    category = db.Column(db.String(40), nullable=False, index=True)
    title = db.Column(db.String(180), nullable=False)
    message = db.Column(db.Text, nullable=False)
    link_url = db.Column(db.String(255), default="")
    scheduled_for = db.Column(db.DateTime, nullable=True)
    is_read = db.Column(db.Boolean, nullable=False, default=False, index=True)
    dedupe_key = db.Column(db.String(140), unique=True, nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    user = db.relationship("User", back_populates="notifications")


class DoctorShift(db.Model):
    __tablename__ = "doctor_shifts"

    id = db.Column(db.Integer, primary_key=True)
    doctor_id = db.Column(
        db.Integer, db.ForeignKey("doctor_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    shift_type = db.Column(db.String(30), nullable=False)  # Morning, Evening, Night, Custom
    start_time = db.Column(db.String(10), nullable=False)  # HH:MM
    end_time = db.Column(db.String(10), nullable=False)    # HH:MM (if <= start_time -> overnight)
    working_days = db.Column(
        db.String(60), nullable=False, default="Mon,Tue,Wed,Thu,Fri,Sat"
    )
    effective_from = db.Column(db.Date, nullable=False, index=True)
    effective_to = db.Column(db.Date, nullable=True, index=True)
    department = db.Column(db.String(120), nullable=False, default="General Medicine")
    slot_duration_minutes = db.Column(db.Integer, nullable=False, default=30)
    break_start = db.Column(db.String(10), default="")
    break_end = db.Column(db.String(10), default="")
    availability_status = db.Column(
        db.String(20), nullable=False, default="Active"
    )  # Active, Unavailable
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    doctor = db.relationship("DoctorProfile", back_populates="shifts")


class DoctorAvailability(db.Model):
    """Doctor-managed or Admin-managed slot blocks, breaks, or custom availability windows."""
    __tablename__ = "doctor_availabilities"

    id = db.Column(db.Integer, primary_key=True)
    doctor_id = db.Column(
        db.Integer, db.ForeignKey("doctor_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    specific_date = db.Column(db.Date, nullable=True, index=True)
    day_of_week = db.Column(db.String(10), default="")  # Mon..Sun when recurring
    start_time = db.Column(db.String(10), nullable=False)
    end_time = db.Column(db.String(10), nullable=False)
    availability_type = db.Column(
        db.String(20), nullable=False, default="break"
    )  # break, blocked, custom_open
    slot_duration_minutes = db.Column(db.Integer, nullable=False, default=30)
    notes = db.Column(db.String(200), default="")
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    doctor = db.relationship("DoctorProfile", back_populates="availabilities")


class DoctorLeave(db.Model):
    __tablename__ = "doctor_leaves"

    id = db.Column(db.Integer, primary_key=True)
    doctor_id = db.Column(
        db.Integer, db.ForeignKey("doctor_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    start_date = db.Column(db.Date, nullable=False, index=True)
    end_date = db.Column(db.Date, nullable=False, index=True)
    reason = db.Column(db.String(255), nullable=False, default="")
    status = db.Column(
        db.String(20), nullable=False, default="Approved", index=True
    )  # Pending, Approved, Rejected
    approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    doctor = db.relationship("DoctorProfile", back_populates="leaves")
    approved_by = db.relationship("User", foreign_keys=[approved_by_id])


class Appointment(db.Model):
    __tablename__ = "appointments"

    id = db.Column(db.Integer, primary_key=True)
    patient_id = db.Column(
        db.Integer, db.ForeignKey("patient_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    doctor_id = db.Column(
        db.Integer, db.ForeignKey("doctor_profiles.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    appointment_date = db.Column(db.Date, nullable=False, index=True)
    appointment_time = db.Column(db.String(10), nullable=False)
    end_time = db.Column(db.String(10), default="")
    visit_type = db.Column(db.String(30), nullable=False, default="In-Person")
    department = db.Column(db.String(120), default="")
    reason = db.Column(db.String(255), nullable=False)
    status = db.Column(
        db.String(20), nullable=False, default="Scheduled"
    )  # Scheduled, Confirmed, Rejected, Completed, Cancelled
    notes = db.Column(db.Text, default="")
    rejection_reason = db.Column(db.String(255), default="")
    rescheduled_count = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    patient = db.relationship("PatientProfile", back_populates="appointments")
    doctor = db.relationship("DoctorProfile", back_populates="appointments")
    slot_lock = db.relationship(
        "AppointmentSlotLock",
        back_populates="appointment",
        uselist=False,
        cascade="all, delete-orphan",
    )


class AppointmentSlotLock(db.Model):
    """Database-level unique lock preventing simultaneous double booking of active slots."""
    __tablename__ = "appointment_slot_locks"
    __table_args__ = (
        db.UniqueConstraint(
            "doctor_id", "appointment_date", "appointment_time", name="uq_doctor_date_time_slot"
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    appointment_id = db.Column(
        db.Integer, db.ForeignKey("appointments.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    doctor_id = db.Column(
        db.Integer, db.ForeignKey("doctor_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    appointment_date = db.Column(db.Date, nullable=False, index=True)
    appointment_time = db.Column(db.String(10), nullable=False)

    appointment = db.relationship("Appointment", back_populates="slot_lock")


class HospitalEmergencyContact(db.Model):
    __tablename__ = "hospital_emergency_contacts"

    id = db.Column(db.Integer, primary_key=True)
    hospital_name = db.Column(db.String(180), nullable=False, default="MediVault Central Hospital")
    emergency_phone = db.Column(db.String(40), nullable=False, default="+91-11-2658-8500")
    ambulance_phone = db.Column(db.String(40), nullable=False, default="+91-11-2658-8599")
    national_emergency_number = db.Column(db.String(20), nullable=False, default="112")
    emergency_address = db.Column(
        db.String(255), nullable=False, default="24x7 Trauma & Emergency Wing, MediVault Campus"
    )
    warning_disclaimer = db.Column(
        db.Text,
        nullable=False,
        default=(
            "This telephone directory connects you to hospital phones and does NOT replace "
            "emergency medical services or automatically dispatch an ambulance. In a medical "
            "emergency in India, dial 112 immediately."
        ),
    )
    is_primary = db.Column(db.Boolean, nullable=False, default=True)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)


class MedicalReport(db.Model):
    __tablename__ = "medical_reports"

    id = db.Column(db.Integer, primary_key=True)
    patient_id = db.Column(
        db.Integer, db.ForeignKey("patient_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    uploaded_by_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    doctor_id = db.Column(
        db.Integer, db.ForeignKey("doctor_profiles.id", ondelete="SET NULL"), nullable=True
    )
    title = db.Column(db.String(180), nullable=False)
    report_type = db.Column(db.String(60), nullable=False, default="Lab Report")
    report_date = db.Column(db.Date, nullable=False)
    notes = db.Column(db.Text, default="")
    original_filename = db.Column(db.String(255), nullable=False)
    stored_filename = db.Column(db.String(255), nullable=False)
    mime_type = db.Column(db.String(120), nullable=False, default="application/octet-stream")
    file_size = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    patient = db.relationship("PatientProfile", back_populates="medical_reports")
    doctor = db.relationship("DoctorProfile", back_populates="medical_reports")
    uploaded_by = db.relationship("User", foreign_keys=[uploaded_by_id])


class AuditLog(db.Model):
    __tablename__ = "audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    actor_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    actor_email = db.Column(db.String(180), nullable=False, default="anonymous")
    actor_role = db.Column(db.String(30), nullable=False, default="guest")
    action = db.Column(db.String(80), nullable=False, index=True)
    target_type = db.Column(db.String(60), nullable=False)
    target_id = db.Column(db.String(60), default="")
    details = db.Column(db.Text, default="")
    ip_address = db.Column(db.String(64), default="127.0.0.1")
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False, index=True)
