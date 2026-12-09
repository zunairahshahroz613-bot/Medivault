import os
from datetime import datetime, timedelta
from flask import (
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)
from flask_login import current_user, login_required
from app.models import (
    Appointment,
    DoctorProfile,
    HospitalEmergencyContact,
    MedicalRecord,
    MedicalReport,
    MedicationDoseEvent,
    Notification,
    Prescription,
    User,
    db,
)
from app.patient import patient_bp
from app.services.appointment_service import (
    book_appointment,
    get_available_dates_for_doctor,
    get_available_slots,
    reschedule_appointment,
    update_appointment_lifecycle,
)
from app.services.audit import record_audit
from app.services.medication_service import (
    get_patient_daily_schedule,
    get_patient_weekly_schedule,
    record_dose_event,
)
from app.services.security import role_required
from app.services.shift_service import (
    get_currently_available_doctors,
    get_doctor_duty_status,
)
from app.services.time_utils import format_hhmm_12h, get_tz_abbr, get_tz_label, now_local, today_local


def _get_assigned_or_recent_doctor(patient) -> DoctorProfile | None:
    if patient.assigned_doctor and patient.assigned_doctor.approval_status == "approved":
        return patient.assigned_doctor
    latest_rx = Prescription.query.filter_by(patient_id=patient.id).order_by(Prescription.id.desc()).first()
    if latest_rx and latest_rx.doctor.approval_status == "approved":
        return latest_rx.doctor
    latest_rec = MedicalRecord.query.filter_by(patient_id=patient.id).order_by(MedicalRecord.id.desc()).first()
    if latest_rec and latest_rec.doctor.approval_status == "approved":
        return latest_rec.doctor
    return None


def _get_emergency_contact() -> HospitalEmergencyContact:
    contact = HospitalEmergencyContact.query.filter_by(is_primary=True).first()
    if not contact:
        contact = HospitalEmergencyContact.query.first()
    if not contact:
        contact = HospitalEmergencyContact(
            hospital_name="MediVault Super Specialty Hospital",
            emergency_phone="+91-11-2658-8500",
            ambulance_phone="+91-11-2658-8599",
            national_emergency_number=current_app.config.get("DEFAULT_EMERGENCY_NUMBER", "112"),
            emergency_address="24x7 Emergency & Trauma Wing, MediVault Campus",
        )
        db.session.add(contact)
        db.session.commit()
    return contact


@patient_bp.route("/dashboard")
@login_required
@role_required("patient")
def dashboard():
    patient = current_user.patient_profile
    ref_dt = now_local()
    today = ref_dt.date()

    records = MedicalRecord.query.filter_by(patient_id=patient.id).order_by(
        MedicalRecord.consultation_date.desc(), MedicalRecord.id.desc()
    ).all()
    prescriptions = Prescription.query.filter_by(patient_id=patient.id).order_by(
        Prescription.prescription_date.desc(), Prescription.id.desc()
    ).all()
    reports = MedicalReport.query.filter_by(patient_id=patient.id).order_by(
        MedicalReport.report_date.desc(), MedicalReport.id.desc()
    ).all()
    appointments = Appointment.query.filter_by(patient_id=patient.id).order_by(
        Appointment.appointment_date.asc(), Appointment.appointment_time.asc()
    ).all()

    upcoming_appointments = [
        a for a in appointments if a.appointment_date >= today and a.status in ("Scheduled", "Confirmed")
    ]

    daily_meds = get_patient_daily_schedule(patient, target_date=today, ref_dt=ref_dt, sync_notifications=True)
    assigned_doc = _get_assigned_or_recent_doctor(patient)
    assigned_duty = get_doctor_duty_status(assigned_doc, check_dt=ref_dt) if assigned_doc else None
    on_duty_doctors = get_currently_available_doctors(check_dt=ref_dt)
    emergency_contact = _get_emergency_contact()

    activity = []
    for rec in records[:4]:
        activity.append(
            {
                "date": rec.consultation_date,
                "kind": "Consultation",
                "title": rec.diagnosis,
                "subtitle": rec.doctor.user.full_name,
                "badge": "info",
            }
        )
    for rx in prescriptions[:4]:
        activity.append(
            {
                "date": rx.prescription_date,
                "kind": "Prescription",
                "title": f"{rx.medicine_name} ({rx.dosage})",
                "subtitle": f"{rx.frequency} · {rx.status}",
                "badge": "success",
            }
        )
    for rep in reports[:4]:
        activity.append(
            {
                "date": rep.report_date,
                "kind": "Report",
                "title": rep.title,
                "subtitle": rep.report_type,
                "badge": "primary",
            }
        )
    activity.sort(key=lambda item: item["date"], reverse=True)

    return render_template(
        "patient/dashboard.html",
        patient=patient,
        total_consultations=len(records),
        total_prescriptions=len(prescriptions),
        total_reports=len(reports),
        upcoming_appointments=upcoming_appointments,
        daily_meds=daily_meds,
        assigned_doctor=assigned_doc,
        assigned_duty=assigned_duty,
        on_duty_doctors=on_duty_doctors,
        emergency_contact=emergency_contact,
        recent_activity=activity[:6],
    )


@patient_bp.route("/profile", methods=["GET", "POST"])
@login_required
@role_required("patient")
def profile():
    patient = current_user.patient_profile
    if request.method == "POST":
        phone = (request.form.get("phone") or "").strip()
        address = (request.form.get("address") or "").strip()
        emergency_contact = (request.form.get("emergency_contact") or "").strip()
        if not phone:
            flash("Contact number cannot be empty.", "danger")
            return redirect(url_for("patient.profile"))

        patient.phone = phone
        patient.address = address
        patient.emergency_contact = emergency_contact
        record_audit(
            "PATIENT_CONTACT_UPDATED",
            "patient_profile",
            patient.id,
            f"Patient {patient.patient_uid} updated contact details.",
        )
        db.session.commit()
        flash("Your contact information has been updated.", "success")
        return redirect(url_for("patient.profile"))

    assigned_doc = _get_assigned_or_recent_doctor(patient)
    return render_template("patient/profile.html", patient=patient, assigned_doctor=assigned_doc)


@patient_bp.route("/medical-history")
@login_required
@role_required("patient")
def medical_history():
    patient = current_user.patient_profile
    records = MedicalRecord.query.filter_by(patient_id=patient.id).order_by(
        MedicalRecord.consultation_date.desc(), MedicalRecord.id.desc()
    ).all()
    return render_template("patient/medical_history.html", patient=patient, records=records)


@patient_bp.route("/prescriptions")
@login_required
@role_required("patient")
def prescriptions():
    patient = current_user.patient_profile
    items = Prescription.query.filter_by(patient_id=patient.id).order_by(
        Prescription.prescription_date.desc(), Prescription.id.desc()
    ).all()
    return render_template("patient/prescriptions.html", patient=patient, prescriptions=items)


@patient_bp.route("/medicine-schedule")
@login_required
@role_required("patient")
def medicine_schedule():
    patient = current_user.patient_profile
    ref_dt = now_local()
    date_param = (request.args.get("date") or "").strip()
    try:
        selected_date = datetime.strptime(date_param, "%Y-%m-%d").date() if date_param else ref_dt.date()
    except ValueError:
        selected_date = ref_dt.date()

    daily = get_patient_daily_schedule(
        patient,
        target_date=selected_date,
        ref_dt=ref_dt,
        sync_notifications=(selected_date == ref_dt.date()),
    )
    weekly = get_patient_weekly_schedule(patient, anchor_date=selected_date, ref_dt=ref_dt)
    history_events = (
        MedicationDoseEvent.query.filter_by(patient_id=patient.id)
        .order_by(MedicationDoseEvent.scheduled_date.desc(), MedicationDoseEvent.scheduled_time.desc())
        .limit(40)
        .all()
    )

    return render_template(
        "patient/medicine_schedule.html",
        patient=patient,
        selected_date=selected_date,
        prev_date=selected_date - timedelta(days=1),
        next_date=selected_date + timedelta(days=1),
        today_date=ref_dt.date(),
        daily=daily,
        weekly=weekly,
        history_events=history_events,
    )


@patient_bp.route("/medications/dose", methods=["POST"])
@login_required
@role_required("patient")
def log_medication_dose():
    patient = current_user.patient_profile
    schedule_id = request.form.get("schedule_id", type=int)
    status = (request.form.get("status") or "").strip()
    date_str = (request.form.get("scheduled_date") or "").strip()
    notes = (request.form.get("notes") or "").strip()

    try:
        target_date = datetime.strptime(date_str, "%Y-%m-%d").date() if date_str else today_local()
    except ValueError:
        flash("Invalid dose date.", "danger")
        return redirect(url_for("patient.medicine_schedule"))

    try:
        ev = record_dose_event(patient, schedule_id, target_date, status, notes=notes)
        flash(
            f"Recorded {ev.prescription.medicine_name} ({format_hhmm_12h(ev.scheduled_time)}) as {status}.",
            "success" if status == "Taken" else "info",
        )
    except PermissionError:
        abort(403)
    except ValueError as exc:
        flash(str(exc), "danger")

    next_url = request.form.get("next")
    if next_url and next_url.startswith("/patient/"):
        return redirect(next_url)
    return redirect(url_for("patient.medicine_schedule", date=target_date.isoformat()))


@patient_bp.route("/reminders")
@login_required
@role_required("patient")
def reminders():
    patient = current_user.patient_profile
    ref_dt = now_local()
    daily = get_patient_daily_schedule(patient, target_date=ref_dt.date(), ref_dt=ref_dt, sync_notifications=True)

    upcoming_appts = (
        Appointment.query.filter(
            Appointment.patient_id == patient.id,
            Appointment.appointment_date >= ref_dt.date(),
            Appointment.status.in_(["Scheduled", "Confirmed"]),
        )
        .order_by(Appointment.appointment_date.asc(), Appointment.appointment_time.asc())
        .all()
    )

    notifications = (
        Notification.query.filter_by(user_id=current_user.id)
        .order_by(Notification.created_at.desc(), Notification.id.desc())
        .limit(30)
        .all()
    )

    return render_template(
        "patient/reminders.html",
        patient=patient,
        daily=daily,
        upcoming_appts=upcoming_appts,
        notifications=notifications,
        today_date=ref_dt.date(),
    )


@patient_bp.route("/notifications/mark-read", methods=["POST"])
@login_required
@role_required("patient")
def mark_notifications_read():
    Notification.query.filter_by(user_id=current_user.id, is_read=False).update({"is_read": True})
    db.session.commit()
    flash("All notifications marked as read.", "info")
    return redirect(url_for("patient.reminders"))


@patient_bp.route("/api/reminders")
@login_required
@role_required("patient")
def api_reminders():
    patient = current_user.patient_profile
    ref_dt = now_local()
    daily = get_patient_daily_schedule(patient, target_date=ref_dt.date(), ref_dt=ref_dt, sync_notifications=True)
    unread_count = Notification.query.filter_by(user_id=current_user.id, is_read=False).count()

    tz_abbr = get_tz_abbr()
    upcoming_payload = [
        {
            "key": f"{item['schedule_id']}-{ref_dt.date().isoformat()}",
            "medicine": item["medicine_name"],
            "dosage": item["dosage"],
            "time": item["scheduled_time_12h"],
            "time_with_tz": f"{item['scheduled_time_12h']} {tz_abbr}",
            "timezone": tz_abbr,
            "minutes_until": item.get("minutes_until", 0),
            "instructions": item["instructions"],
        }
        for item in daily["upcoming_reminders"]
        if item.get("minutes_until", 999) <= 60
    ]
    overdue_payload = [
        {
            "key": f"missed-{item['schedule_id']}-{ref_dt.date().isoformat()}",
            "medicine": item["medicine_name"],
            "dosage": item["dosage"],
            "time": item["scheduled_time_12h"],
            "time_with_tz": f"{item['scheduled_time_12h']} {tz_abbr}",
            "timezone": tz_abbr,
            "guidance": daily["missed_guidance"],
        }
        for item in daily["overdue_reminders"]
    ]
    return jsonify(
        {
            "timezone": get_tz_label(),
            "unread_count": unread_count,
            "upcoming_due_soon": upcoming_payload,
            "overdue": overdue_payload,
        }
    )


@patient_bp.route("/available-doctors")
@login_required
@role_required("patient")
def available_doctors():
    ref_dt = now_local()
    on_duty = get_currently_available_doctors(check_dt=ref_dt)
    all_approved = (
        DoctorProfile.query.filter_by(approval_status="approved")
        .join(DoctorProfile.user)
        .filter(User.account_status == "active")
        .order_by(User.full_name.asc())
        .all()
    )
    directory = [
        {"doctor": doc, "duty": get_doctor_duty_status(doc, check_dt=ref_dt)}
        for doc in all_approved
    ]
    return render_template(
        "patient/available_doctors.html",
        on_duty=on_duty,
        directory=directory,
        ref_dt=ref_dt,
    )


@patient_bp.route("/emergency")
@login_required
@role_required("patient")
def emergency():
    patient = current_user.patient_profile
    ref_dt = now_local()
    assigned_doc = _get_assigned_or_recent_doctor(patient)
    assigned_duty = get_doctor_duty_status(assigned_doc, check_dt=ref_dt) if assigned_doc else None
    on_duty_doctors = get_currently_available_doctors(check_dt=ref_dt)
    emergency_contact = _get_emergency_contact()

    return render_template(
        "patient/emergency.html",
        patient=patient,
        assigned_doctor=assigned_doc,
        assigned_duty=assigned_duty,
        on_duty_doctors=on_duty_doctors,
        emergency_contact=emergency_contact,
        ref_dt=ref_dt,
    )


@patient_bp.route("/reports")
@login_required
@role_required("patient")
def reports():
    patient = current_user.patient_profile
    items = MedicalReport.query.filter_by(patient_id=patient.id).order_by(
        MedicalReport.report_date.desc(), MedicalReport.id.desc()
    ).all()
    return render_template("patient/reports.html", patient=patient, reports=items)


@patient_bp.route("/reports/<int:report_id>/download")
@login_required
@role_required("patient")
def download_report(report_id: int):
    patient = current_user.patient_profile
    report = db.session.get(MedicalReport, report_id)
    if not report:
        abort(404)
    if report.patient_id != patient.id:
        record_audit(
            "UNAUTHORIZED_REPORT_ACCESS",
            "medical_report",
            report_id,
            f"Blocked patient {patient.patient_uid} from downloading report #{report_id}.",
            commit=True,
        )
        abort(403)

    upload_dir = current_app.config["UPLOAD_FOLDER"]
    if not os.path.exists(os.path.join(upload_dir, report.stored_filename)):
        flash("Report file could not be located on server.", "danger")
        return redirect(url_for("patient.reports"))

    record_audit(
        "PATIENT_REPORT_DOWNLOADED",
        "medical_report",
        report.id,
        f"Patient {patient.patient_uid} downloaded '{report.title}'.",
        commit=True,
    )
    return send_from_directory(
        upload_dir,
        report.stored_filename,
        as_attachment=True,
        download_name=report.original_filename,
    )


@patient_bp.route("/api/doctors/<int:doctor_id>/slots")
@login_required
@role_required("patient")
def api_doctor_slots(doctor_id: int):
    ref_dt = now_local()
    date_str = (request.args.get("date") or "").strip()
    exclude_id = request.args.get("exclude_appointment_id", type=int)

    doc = db.session.get(DoctorProfile, doctor_id)
    if not doc or doc.approval_status != "approved" or doc.user.account_status != "active":
        return jsonify({"dates": [], "slots": []}), 404

    available_dates = get_available_dates_for_doctor(doc.id, days_ahead=14, check_dt=ref_dt)
    target_date = ref_dt.date()
    if date_str:
        try:
            target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"error": "Invalid date format"}), 400
    elif available_dates:
        target_date = datetime.strptime(available_dates[0]["date"], "%Y-%m-%d").date()

    slots = get_available_slots(doc.id, target_date, check_dt=ref_dt, exclude_appointment_id=exclude_id)
    return jsonify(
        {
            "doctor_id": doc.id,
            "doctor_name": doc.user.full_name,
            "specialization": doc.specialization,
            "department": doc.department,
            "selected_date": target_date.isoformat(),
            "available_dates": available_dates,
            "slots": slots,
        }
    )


@patient_bp.route("/appointments", methods=["GET", "POST"])
@login_required
@role_required("patient")
def appointments():
    patient = current_user.patient_profile
    ref_dt = now_local()
    today = ref_dt.date()

    approved_doctors = (
        DoctorProfile.query.filter_by(approval_status="approved")
        .join(DoctorProfile.user)
        .filter(User.account_status == "active")
        .order_by(User.full_name.asc())
        .all()
    )

    if request.method == "POST":
        action = request.form.get("action", "book")

        if action == "cancel":
            appt_id = request.form.get("appointment_id", type=int)
            appt = db.session.get(Appointment, appt_id)
            if not appt:
                abort(404)
            if appt.patient_id != patient.id:
                abort(403)
            if appt.status in ("Scheduled", "Confirmed"):
                update_appointment_lifecycle(appt, "Cancelled", reason="Cancelled by patient.")
                flash("Appointment cancelled and slot released.", "info")
            return redirect(url_for("patient.appointments"))

        if action == "reschedule":
            appt_id = request.form.get("appointment_id", type=int)
            appt = db.session.get(Appointment, appt_id)
            if not appt:
                abort(404)
            if appt.patient_id != patient.id:
                abort(403)
            new_date_str = (request.form.get("new_date") or "").strip()
            new_time = (request.form.get("new_time") or "").strip()
            try:
                new_date = datetime.strptime(new_date_str, "%Y-%m-%d").date()
                reschedule_appointment(appt, new_date, new_time, check_dt=ref_dt)
                flash(
                    f"Appointment rescheduled to {new_date} at {format_hhmm_12h(new_time)}.",
                    "success",
                )
            except ValueError as exc:
                flash(str(exc), "danger")
            return redirect(url_for("patient.appointments"))

        # Book new appointment strictly within doctor's available shifts & unlocked slots
        doctor_id = request.form.get("doctor_id", type=int)
        appt_date_str = (request.form.get("appointment_date") or "").strip()
        appt_time = (request.form.get("appointment_time") or "").strip()
        visit_type = (request.form.get("visit_type") or "In-Person").strip()
        reason = (request.form.get("reason") or "").strip()

        if not doctor_id or not appt_date_str or not appt_time or not reason:
            flash("Please choose a doctor, available date, available time slot, and reason.", "danger")
            return redirect(url_for("patient.appointments"))

        try:
            appt_date = datetime.strptime(appt_date_str, "%Y-%m-%d").date()
            book_appointment(
                patient=patient,
                doctor_id=doctor_id,
                target_date=appt_date,
                slot_time=appt_time,
                visit_type=visit_type,
                reason=reason,
                check_dt=ref_dt,
            )
            flash("Appointment booked successfully within the doctor's available duty slot.", "success")
        except ValueError as exc:
            flash(str(exc), "danger")
        return redirect(url_for("patient.appointments"))

    preselect_doc_id = request.args.get("doctor_id", type=int)
    if not preselect_doc_id and approved_doctors:
        preselect_doc_id = approved_doctors[0].id

    initial_dates = []
    initial_slots = []
    selected_date_str = today.isoformat()
    if preselect_doc_id:
        initial_dates = get_available_dates_for_doctor(preselect_doc_id, days_ahead=14, check_dt=ref_dt)
        if initial_dates:
            selected_date_str = initial_dates[0]["date"]
        sel_d = datetime.strptime(selected_date_str, "%Y-%m-%d").date()
        initial_slots = get_available_slots(preselect_doc_id, sel_d, check_dt=ref_dt)

    all_appts = Appointment.query.filter_by(patient_id=patient.id).order_by(
        Appointment.appointment_date.desc(), Appointment.appointment_time.desc()
    ).all()
    upcoming = [
        a for a in all_appts if a.appointment_date >= today and a.status in ("Scheduled", "Confirmed")
    ]
    previous = [a for a in all_appts if a not in upcoming]

    return render_template(
        "patient/appointments.html",
        patient=patient,
        upcoming_appointments=upcoming,
        previous_appointments=previous,
        doctors=approved_doctors,
        preselect_doc_id=preselect_doc_id,
        initial_dates=initial_dates,
        initial_slots=initial_slots,
        selected_date_str=selected_date_str,
        today_str=today.isoformat(),
    )
