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
from sqlalchemy import or_
from app.doctor import doctor_bp
from app.models import (
    Appointment,
    DoctorAvailability,
    DoctorLeave,
    MedicalRecord,
    MedicalReport,
    Notification,
    PatientProfile,
    Prescription,
    User,
    db,
)
from app.services.appointment_service import (
    book_appointment,
    get_available_slots,
    update_appointment_lifecycle,
)
from app.services.audit import record_audit
from app.services.medication_service import (
    normalize_admin_times,
    parse_duration_days,
    snapshot_prescription_version,
    sync_prescription_schedules,
)
from app.services.security import role_required, save_report_file
from app.services.step_up import consume_step_up_grant
from app.services.shift_service import (
    WEEKDAY_NAMES,
    get_doctor_duty_status,
    get_doctor_shifts_on_date,
)
from app.services.time_utils import now_local, parse_hhmm


@doctor_bp.route("/dashboard")
@login_required
@role_required("doctor")
def dashboard():
    doctor = current_user.doctor_profile
    ref_dt = now_local()
    today = ref_dt.date()

    duty_info = get_doctor_duty_status(doctor, check_dt=ref_dt)
    total_patients = PatientProfile.query.count()
    total_consultations = MedicalRecord.query.filter_by(doctor_id=doctor.id).count()
    total_all_consultations = MedicalRecord.query.count()
    total_prescriptions = Prescription.query.filter_by(doctor_id=doctor.id).count()

    todays_appointments = (
        Appointment.query.filter(
            Appointment.doctor_id == doctor.id,
            Appointment.appointment_date == today,
            Appointment.status.in_(["Scheduled", "Confirmed"]),
        )
        .order_by(Appointment.appointment_time.asc())
        .all()
    )

    upcoming_appointments = (
        Appointment.query.filter(
            Appointment.doctor_id == doctor.id,
            Appointment.appointment_date >= today,
            Appointment.status.in_(["Scheduled", "Confirmed"]),
        )
        .order_by(Appointment.appointment_date.asc(), Appointment.appointment_time.asc())
        .limit(8)
        .all()
    )

    recent_records = (
        MedicalRecord.query.filter_by(doctor_id=doctor.id)
        .order_by(MedicalRecord.created_at.desc())
        .limit(6)
        .all()
    )

    return render_template(
        "doctor/dashboard.html",
        doctor=doctor,
        duty_info=duty_info,
        total_patients=total_patients,
        total_consultations=total_consultations,
        total_all_consultations=total_all_consultations,
        total_prescriptions=total_prescriptions,
        todays_appointments=todays_appointments,
        upcoming_appointments=upcoming_appointments,
        recent_records=recent_records,
        today_date=today,
    )


@doctor_bp.route("/patients")
@login_required
@role_required("doctor")
def patients():
    q = (request.args.get("q") or "").strip()
    sort_dir = request.args.get("sort", "asc").lower()
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 8

    query = PatientProfile.query.join(PatientProfile.user)
    if q:
        like_term = f"%{q}%"
        query = query.filter(
            or_(
                PatientProfile.patient_uid.ilike(like_term),
                User.full_name.ilike(like_term),
                User.email.ilike(like_term),
            )
        )

    if sort_dir == "desc":
        query = query.order_by(PatientProfile.patient_uid.desc())
    else:
        sort_dir = "asc"
        query = query.order_by(PatientProfile.patient_uid.asc())

    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    return render_template(
        "doctor/patients.html",
        pagination=pagination,
        patients=pagination.items,
        q=q,
        sort=sort_dir,
    )


@doctor_bp.route("/patients/<int:patient_id>")
@login_required
@role_required("doctor")
def patient_detail(patient_id: int):
    patient = db.session.get(PatientProfile, patient_id)
    if not patient:
        abort(404)

    record_audit(
        "PATIENT_CHART_VIEWED",
        "patient_profile",
        patient.id,
        f"Doctor viewed chart for {patient.patient_uid}.",
        commit=True,
    )
    today = now_local().date()
    return render_template(
        "doctor/patient_detail.html",
        patient=patient,
        records=patient.medical_records,
        prescriptions=patient.prescriptions,
        reports=patient.medical_reports,
        appointments=patient.appointments,
        recent_doses=patient.dose_events[:15],
        today_str=today.isoformat(),
        default_end_str=(today + timedelta(days=29)).isoformat(),
    )


@doctor_bp.route("/consultations")
@login_required
@role_required("doctor")
def consultations():
    q = (request.args.get("q") or "").strip()
    mine_only = request.args.get("mine", "0") == "1"
    query = MedicalRecord.query.join(MedicalRecord.patient).join(PatientProfile.user)
    if mine_only:
        query = query.filter(MedicalRecord.doctor_id == current_user.doctor_profile.id)
    if q:
        like = f"%{q}%"
        query = query.filter(
            or_(
                MedicalRecord.diagnosis.ilike(like),
                PatientProfile.patient_uid.ilike(like),
                User.full_name.ilike(like),
            )
        )
    records = query.order_by(MedicalRecord.consultation_date.desc(), MedicalRecord.id.desc()).limit(50).all()
    return render_template("doctor/consultations.html", records=records, q=q, mine_only=mine_only)


@doctor_bp.route("/prescriptions")
@login_required
@role_required("doctor")
def prescriptions_list():
    q = (request.args.get("q") or "").strip()
    query = Prescription.query.join(Prescription.patient).join(PatientProfile.user)
    if q:
        like = f"%{q}%"
        query = query.filter(
            or_(
                Prescription.medicine_name.ilike(like),
                PatientProfile.patient_uid.ilike(like),
                User.full_name.ilike(like),
            )
        )
    items = query.order_by(Prescription.prescription_date.desc(), Prescription.id.desc()).limit(50).all()
    return render_template("doctor/prescriptions.html", prescriptions=items, q=q)


@doctor_bp.route("/patients/<int:patient_id>/records", methods=["POST"])
@login_required
@role_required("doctor")
def add_medical_record(patient_id: int):
    patient = db.session.get(PatientProfile, patient_id)
    if not patient:
        abort(404)
    doctor = current_user.doctor_profile

    diagnosis = (request.form.get("diagnosis") or "").strip()
    symptoms = (request.form.get("symptoms") or "").strip()
    observations = (request.form.get("clinical_observations") or "").strip()
    treatment = (request.form.get("treatment") or "").strip()
    notes = (request.form.get("consultation_notes") or "").strip()
    date_str = (request.form.get("consultation_date") or "").strip()

    if not diagnosis or not date_str:
        flash("Diagnosis and consultation date are required.", "danger")
        return redirect(url_for("doctor.patient_detail", patient_id=patient.id))

    try:
        consult_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        flash("Invalid consultation date.", "danger")
        return redirect(url_for("doctor.patient_detail", patient_id=patient.id))

    rec = MedicalRecord(
        patient_id=patient.id,
        doctor_id=doctor.id,
        diagnosis=diagnosis,
        symptoms=symptoms,
        clinical_observations=observations,
        treatment=treatment,
        consultation_notes=notes,
        consultation_date=consult_date,
    )
    if not patient.assigned_doctor_id:
        patient.assigned_doctor_id = doctor.id

    db.session.add(rec)
    db.session.flush()
    record_audit(
        "MEDICAL_RECORD_CREATED",
        "medical_record",
        rec.id,
        f"Added record '{diagnosis}' for {patient.patient_uid}.",
    )
    db.session.commit()
    flash("Medical record added successfully.", "success")
    return redirect(url_for("doctor.patient_detail", patient_id=patient.id))


@doctor_bp.route("/records/<int:record_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("doctor")
def edit_medical_record(record_id: int):
    rec = db.session.get(MedicalRecord, record_id)
    if not rec:
        abort(404)

    if request.method == "POST":
        diagnosis = (request.form.get("diagnosis") or "").strip()
        date_str = (request.form.get("consultation_date") or "").strip()
        if not diagnosis or not date_str:
            flash("Diagnosis and consultation date are required.", "danger")
            return redirect(url_for("doctor.edit_medical_record", record_id=rec.id))
        try:
            consult_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            flash("Invalid consultation date.", "danger")
            return redirect(url_for("doctor.edit_medical_record", record_id=rec.id))

        old_diag = rec.diagnosis
        rec.diagnosis = diagnosis
        rec.symptoms = (request.form.get("symptoms") or "").strip()
        rec.clinical_observations = (request.form.get("clinical_observations") or "").strip()
        rec.treatment = (request.form.get("treatment") or "").strip()
        rec.consultation_notes = (request.form.get("consultation_notes") or "").strip()
        rec.consultation_date = consult_date

        record_audit(
            "MEDICAL_RECORD_UPDATED",
            "medical_record",
            rec.id,
            f"Updated record #{rec.id} for {rec.patient.patient_uid} (Diagnosis: '{old_diag}' -> '{diagnosis}').",
        )
        db.session.commit()
        flash("Medical record updated and logged in audit trail.", "success")
        return redirect(url_for("doctor.patient_detail", patient_id=rec.patient_id))

    return render_template("doctor/edit_record.html", record=rec, patient=rec.patient)


def _extract_admin_times_from_form(form, frequency: str) -> str:
    presets = form.getlist("preset_times")
    custom_raw = (form.get("administration_times") or "").strip()
    combined = ",".join(presets + ([custom_raw] if custom_raw else []))
    times = normalize_admin_times(combined, frequency)
    return ",".join(times)


@doctor_bp.route("/patients/<int:patient_id>/prescriptions", methods=["POST"])
@login_required
@role_required("doctor")
def add_prescription(patient_id: int):
    patient = db.session.get(PatientProfile, patient_id)
    if not patient:
        abort(404)
    doctor = current_user.doctor_profile

    medicine = (request.form.get("medicine_name") or "").strip()
    dosage = (request.form.get("dosage") or "").strip()
    frequency = (request.form.get("frequency") or "").strip()
    duration = (request.form.get("duration") or "").strip()
    instructions = (request.form.get("instructions") or request.form.get("special_instructions") or "").strip()
    rx_date_str = (request.form.get("prescription_date") or "").strip()
    start_str = (request.form.get("start_date") or rx_date_str).strip()
    end_str = (request.form.get("end_date") or "").strip()

    if not medicine or not dosage or not frequency or not duration or not start_str:
        flash("Medicine name, dosage, frequency, duration, and date are required.", "danger")
        return redirect(url_for("doctor.patient_detail", patient_id=patient.id))

    try:
        start_d = datetime.strptime(start_str, "%Y-%m-%d").date()
        rx_date = datetime.strptime(rx_date_str, "%Y-%m-%d").date() if rx_date_str else start_d
        if end_str:
            end_d = datetime.strptime(end_str, "%Y-%m-%d").date()
        else:
            end_d = start_d + timedelta(days=max(0, parse_duration_days(duration) - 1))
        if end_d < start_d:
            raise ValueError("End date cannot be earlier than start date.")
        admin_times = _extract_admin_times_from_form(request.form, frequency)
    except ValueError as exc:
        flash(f"Invalid prescription schedule: {exc}", "danger")
        return redirect(url_for("doctor.patient_detail", patient_id=patient.id))

    rx = Prescription(
        patient_id=patient.id,
        doctor_id=doctor.id,
        medicine_name=medicine,
        dosage=dosage,
        frequency=frequency,
        administration_times=admin_times,
        duration=duration,
        start_date=start_d,
        end_date=end_d,
        instructions=instructions,
        prescription_date=rx_date,
        status="Active",
        version_number=1,
    )
    if not patient.assigned_doctor_id:
        patient.assigned_doctor_id = doctor.id

    db.session.add(rx)
    db.session.flush()
    sync_prescription_schedules(rx)

    db.session.add(
        Notification(
            user_id=patient.user_id,
            category="medication_reminder",
            title=f"New Prescription: {medicine} ({dosage})",
            message=f"Dr. {current_user.full_name.replace('Dr. ', '')} prescribed {medicine} ({frequency} at {admin_times}). Added to your Medicine Schedule.",
            link_url="/patient/medicine-schedule",
        )
    )
    record_audit(
        "PRESCRIPTION_CREATED",
        "prescription",
        rx.id,
        f"Prescribed {medicine} ({dosage}, {frequency}, times={admin_times}, {start_d}..{end_d}) for {patient.patient_uid}.",
    )
    db.session.commit()
    flash("Prescription issued and synced to the patient's medicine schedule.", "success")
    return redirect(url_for("doctor.patient_detail", patient_id=patient.id))


@doctor_bp.route("/prescriptions/<int:rx_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("doctor")
def edit_prescription(rx_id: int):
    rx = db.session.get(Prescription, rx_id)
    if not rx:
        abort(404)
    if not current_user.doctor_profile or rx.doctor_id != current_user.doctor_profile.id:
        abort(403)

    if request.method == "POST":
        medicine = (request.form.get("medicine_name") or "").strip()
        dosage = (request.form.get("dosage") or "").strip()
        frequency = (request.form.get("frequency") or "").strip()
        duration = (request.form.get("duration") or "").strip()
        status = (request.form.get("status") or "Active").strip()
        rx_date_str = (request.form.get("prescription_date") or "").strip()
        start_str = (request.form.get("start_date") or rx_date_str).strip()
        end_str = (request.form.get("end_date") or "").strip()

        if not medicine or not dosage or not frequency or not duration or not start_str:
            flash("All prescription core fields are required.", "danger")
            return redirect(url_for("doctor.edit_prescription", rx_id=rx.id))
        if status not in ("Active", "Completed", "Discontinued"):
            flash("Invalid prescription status.", "danger")
            return redirect(url_for("doctor.edit_prescription", rx_id=rx.id))

        try:
            start_d = datetime.strptime(start_str, "%Y-%m-%d").date()
            rx_date = datetime.strptime(rx_date_str, "%Y-%m-%d").date() if rx_date_str else start_d
            end_d = (
                datetime.strptime(end_str, "%Y-%m-%d").date()
                if end_str
                else start_d + timedelta(days=max(0, parse_duration_days(duration) - 1))
            )
            if end_d < start_d:
                raise ValueError("End date cannot be earlier than start date.")
            admin_times = _extract_admin_times_from_form(request.form, frequency)
        except ValueError as exc:
            flash(f"Invalid schedule values: {exc}", "danger")
            return redirect(url_for("doctor.edit_prescription", rx_id=rx.id))

        if not consume_step_up_grant(
            current_user.id,
            f"doctor:edit-prescription:{rx.id}",
            request.form.get("webauthn_grant", ""),
        ):
            flash("Confirm this prescription change with your registered device passkey first.", "danger")
            return redirect(url_for("doctor.edit_prescription", rx_id=rx.id))

        # Snapshot previous prescription version before modifying
        snapshot_prescription_version(rx, actor=current_user)

        rx.medicine_name = medicine
        rx.dosage = dosage
        rx.frequency = frequency
        rx.administration_times = admin_times
        rx.duration = duration
        rx.start_date = start_d
        rx.end_date = end_d
        rx.instructions = (request.form.get("instructions") or "").strip()
        rx.prescription_date = rx_date
        rx.status = status

        sync_prescription_schedules(rx)
        db.session.add(
            Notification(
                user_id=rx.patient.user_id,
                category="medication_reminder",
                title=f"Prescription Updated: {medicine}",
                message=f"Updated to {dosage}, {frequency} ({admin_times}) · Status: {status}.",
                link_url="/patient/medicine-schedule",
            )
        )
        record_audit(
            "PRESCRIPTION_UPDATED",
            "prescription",
            rx.id,
            f"Updated Rx #{rx.id} (v{rx.version_number}: {medicine} {dosage}, times={admin_times}, status={status}) for {rx.patient.patient_uid}.",
        )
        db.session.commit()
        flash(f"Prescription updated (Version {rx.version_number}) and patient schedule synced.", "success")
        return redirect(url_for("doctor.patient_detail", patient_id=rx.patient_id))

    return render_template("doctor/edit_prescription.html", rx=rx, patient=rx.patient)


@doctor_bp.route("/patients/<int:patient_id>/reports", methods=["POST"])
@login_required
@role_required("doctor")
def upload_report(patient_id: int):
    patient = db.session.get(PatientProfile, patient_id)
    if not patient:
        abort(404)
    doctor = current_user.doctor_profile

    title = (request.form.get("title") or "").strip()
    report_type = (request.form.get("report_type") or "Lab Report").strip()
    date_str = (request.form.get("report_date") or "").strip()
    notes = (request.form.get("notes") or "").strip()
    file = request.files.get("report_file")

    if not title or not date_str or not file or not file.filename:
        flash("Report title, date, and file attachment are required.", "danger")
        return redirect(url_for("doctor.patient_detail", patient_id=patient.id))

    try:
        rep_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        orig_name, stored_name, mime_type, file_size = save_report_file(file)
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("doctor.patient_detail", patient_id=patient.id))

    report = MedicalReport(
        patient_id=patient.id,
        uploaded_by_id=current_user.id,
        doctor_id=doctor.id,
        title=title,
        report_type=report_type,
        report_date=rep_date,
        notes=notes,
        original_filename=orig_name,
        stored_filename=stored_name,
        mime_type=mime_type,
        file_size=file_size,
    )
    db.session.add(report)
    db.session.flush()
    record_audit(
        "MEDICAL_REPORT_UPLOADED",
        "medical_report",
        report.id,
        f"Uploaded '{title}' ({orig_name}) for {patient.patient_uid}.",
    )
    db.session.commit()
    flash("Medical report uploaded securely.", "success")
    return redirect(url_for("doctor.patient_detail", patient_id=patient.id))


@doctor_bp.route("/reports/<int:report_id>/download")
@login_required
@role_required("doctor")
def download_report(report_id: int):
    report = db.session.get(MedicalReport, report_id)
    if not report:
        abort(404)
    upload_dir = current_app.config["UPLOAD_FOLDER"]
    if not os.path.exists(os.path.join(upload_dir, report.stored_filename)):
        flash("Report file could not be located.", "danger")
        return redirect(url_for("doctor.patient_detail", patient_id=report.patient_id))

    record_audit(
        "DOCTOR_REPORT_DOWNLOADED",
        "medical_report",
        report.id,
        f"Doctor downloaded report '{report.title}' for {report.patient.patient_uid}.",
        commit=True,
    )
    return send_from_directory(
        upload_dir,
        report.stored_filename,
        as_attachment=True,
        download_name=report.original_filename,
    )


@doctor_bp.route("/api/slots")
@login_required
@role_required("doctor")
def api_own_slots():
    ref_dt = now_local()
    date_str = (request.args.get("date") or ref_dt.date().isoformat()).strip()
    try:
        target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return jsonify({"slots": []}), 400
    slots = get_available_slots(current_user.doctor_profile.id, target_date, check_dt=ref_dt)
    return jsonify({"date": target_date.isoformat(), "slots": slots})


@doctor_bp.route("/appointments", methods=["GET", "POST"])
@login_required
@role_required("doctor")
def appointments():
    doctor = current_user.doctor_profile
    ref_dt = now_local()
    today = ref_dt.date()

    if request.method == "POST":
        patient_id = request.form.get("patient_id", type=int)
        date_str = (request.form.get("appointment_date") or "").strip()
        time_str = (request.form.get("appointment_time") or "").strip()
        visit_type = (request.form.get("visit_type") or "In-Person").strip()
        reason = (request.form.get("reason") or "").strip()
        notes = (request.form.get("notes") or "").strip()

        patient = db.session.get(PatientProfile, patient_id)
        if not patient or not date_str or not time_str or not reason:
            flash("Patient, date, available slot time, and reason are required.", "danger")
            return redirect(url_for("doctor.appointments"))
        try:
            appt_date = datetime.strptime(date_str, "%Y-%m-%d").date()
            book_appointment(
                patient=patient,
                doctor_id=doctor.id,
                target_date=appt_date,
                slot_time=time_str,
                visit_type=visit_type,
                reason=reason,
                notes=notes,
                initial_status="Confirmed",
                check_dt=ref_dt,
            )
            flash("Appointment scheduled and confirmed.", "success")
        except ValueError as exc:
            flash(str(exc), "danger")
        return redirect(url_for("doctor.appointments"))

    all_patients = PatientProfile.query.order_by(PatientProfile.patient_uid.asc()).all()
    appts = Appointment.query.filter_by(doctor_id=doctor.id).order_by(
        Appointment.appointment_date.asc(), Appointment.appointment_time.asc()
    ).all()
    todays_appts = [a for a in appts if a.appointment_date == today]
    upcoming_appts = [a for a in appts if a.appointment_date >= today and a.status in ("Scheduled", "Confirmed")]
    past_appts = [a for a in reversed(appts) if a not in upcoming_appts]
    initial_slots = get_available_slots(doctor.id, today, check_dt=ref_dt)

    return render_template(
        "doctor/appointments.html",
        doctor=doctor,
        todays_appointments=todays_appts,
        upcoming_appointments=upcoming_appts,
        past_appointments=past_appts,
        patients=all_patients,
        initial_slots=initial_slots,
        today_str=today.isoformat(),
    )


@doctor_bp.route("/appointments/<int:appt_id>/status", methods=["POST"])
@login_required
@role_required("doctor")
def update_appointment_status(appt_id: int):
    appt = db.session.get(Appointment, appt_id)
    if not appt:
        abort(404)
    if appt.doctor_id != current_user.doctor_profile.id:
        abort(403)

    new_status = (request.form.get("status") or "").strip()
    reason = (request.form.get("reason") or "").strip()
    try:
        update_appointment_lifecycle(appt, new_status, reason=reason)
        flash(f"Appointment marked as {new_status}.", "success")
    except ValueError as exc:
        flash(str(exc), "danger")

    next_url = request.form.get("next")
    if next_url and next_url.startswith("/doctor/"):
        return redirect(next_url)
    return redirect(url_for("doctor.appointments"))


@doctor_bp.route("/duty-schedule", methods=["GET", "POST"])
@login_required
@role_required("doctor")
def duty_schedule():
    doctor = current_user.doctor_profile
    ref_dt = now_local()
    today = ref_dt.date()

    if request.method == "POST":
        form_type = request.form.get("form_type", "availability")
        if form_type == "availability":
            avail_type = request.form.get("availability_type", "break")
            date_str = (request.form.get("specific_date") or "").strip()
            day_of_week = (request.form.get("day_of_week") or "").strip()
            start_t = (request.form.get("start_time") or "").strip()
            end_t = (request.form.get("end_time") or "").strip()
            notes = (request.form.get("notes") or "").strip()
            try:
                st = parse_hhmm(start_t)
                et = parse_hhmm(end_t)
                if et <= st:
                    raise ValueError("Block end time must be after start time.")
                spec_date = datetime.strptime(date_str, "%Y-%m-%d").date() if date_str else None
                if not spec_date and day_of_week not in WEEKDAY_NAMES:
                    raise ValueError("Specify either a specific date or a recurring weekday.")
                blk = DoctorAvailability(
                    doctor_id=doctor.id,
                    specific_date=spec_date,
                    day_of_week="" if spec_date else day_of_week,
                    start_time=f"{st.hour:02d}:{st.minute:02d}",
                    end_time=f"{et.hour:02d}:{et.minute:02d}",
                    availability_type=avail_type if avail_type in ("break", "blocked") else "break",
                    notes=notes,
                )
                db.session.add(blk)
                record_audit(
                    "DOCTOR_AVAILABILITY_UPDATED",
                    "doctor_availability",
                    doctor.id,
                    f"Added {blk.availability_type} ({blk.start_time}-{blk.end_time}).",
                )
                db.session.commit()
                flash("Availability block saved.", "success")
            except ValueError as exc:
                flash(str(exc), "danger")

        elif form_type == "leave":
            s_str = (request.form.get("start_date") or "").strip()
            e_str = (request.form.get("end_date") or "").strip()
            reason = (request.form.get("reason") or "").strip()
            try:
                sd = datetime.strptime(s_str, "%Y-%m-%d").date()
                ed = datetime.strptime(e_str, "%Y-%m-%d").date()
                if ed < sd:
                    raise ValueError("Leave end date cannot be before start date.")
                lv = DoctorLeave(
                    doctor_id=doctor.id,
                    start_date=sd,
                    end_date=ed,
                    reason=reason or "Personal / Medical Leave",
                    status="Pending",
                )
                db.session.add(lv)
                record_audit(
                    "DOCTOR_LEAVE_REQUESTED",
                    "doctor_leave",
                    doctor.id,
                    f"Requested leave {sd} to {ed}.",
                )
                db.session.commit()
                flash("Leave request submitted for administrator approval.", "info")
            except ValueError as exc:
                flash(str(exc), "danger")

        return redirect(url_for("doctor.duty_schedule"))

    duty_info = get_doctor_duty_status(doctor, check_dt=ref_dt)
    todays_shifts = get_doctor_shifts_on_date(doctor, today)
    weekly_days = []
    for i in range(7):
        d = today + timedelta(days=i)
        weekly_days.append(
            {
                "date": d,
                "weekday": d.strftime("%A"),
                "shifts": get_doctor_shifts_on_date(doctor, d),
            }
        )

    blocks = DoctorAvailability.query.filter_by(doctor_id=doctor.id, is_active=True).order_by(
        DoctorAvailability.id.desc()
    ).all()

    return render_template(
        "doctor/duty_schedule.html",
        doctor=doctor,
        duty_info=duty_info,
        todays_shifts=todays_shifts,
        weekly_days=weekly_days,
        all_shifts=doctor.shifts,
        leaves=doctor.leaves,
        blocks=blocks,
        weekdays=WEEKDAY_NAMES,
        today_str=today.isoformat(),
    )


@doctor_bp.route("/availability/<int:block_id>/delete", methods=["POST"])
@login_required
@role_required("doctor")
def delete_availability_block(block_id: int):
    blk = db.session.get(DoctorAvailability, block_id)
    if not blk or blk.doctor_id != current_user.doctor_profile.id:
        abort(403)
    db.session.delete(blk)
    record_audit("DOCTOR_AVAILABILITY_REMOVED", "doctor_availability", block_id, "Removed availability block.")
    db.session.commit()
    flash("Availability block removed.", "info")
    return redirect(url_for("doctor.duty_schedule"))
