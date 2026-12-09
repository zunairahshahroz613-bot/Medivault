from datetime import datetime, timedelta
from flask import abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import or_
from app.admin import admin_bp
from app.models import (
    Appointment,
    AuditLog,
    DoctorLeave,
    DoctorProfile,
    DoctorShift,
    HospitalEmergencyContact,
    MedicalRecord,
    Notification,
    PatientProfile,
    Prescription,
    User,
    db,
    utcnow,
)
from app.services.appointment_service import (
    get_available_slots,
    reschedule_appointment,
    update_appointment_lifecycle,
)
from app.services.audit import record_audit
from app.services.medication_service import (
    normalize_admin_times,
    parse_duration_days,
    snapshot_prescription_version,
    sync_prescription_schedules,
)
from app.services.security import role_required
from app.services.step_up import consume_step_up_grant
from app.services.seed import find_demo_and_test_accounts
from app.services.shift_service import (
    SHIFT_PRESETS,
    WEEKDAY_NAMES,
    get_currently_available_doctors,
    get_daily_roster,
    get_doctor_duty_status,
    get_monthly_roster,
    get_weekly_roster,
    parse_working_days,
    validate_no_shift_overlap,
)
from app.services.time_utils import now_local, parse_hhmm


@admin_bp.route("/dashboard")
@login_required
@role_required("admin")
def dashboard():
    ref_dt = now_local()
    total_patients = PatientProfile.query.count()
    approved_doctors = DoctorProfile.query.filter_by(approval_status="approved").count()
    pending_doctors = DoctorProfile.query.filter_by(approval_status="pending").all()
    suspended_users = User.query.filter_by(account_status="suspended").count()
    total_records = MedicalRecord.query.count()
    total_prescriptions = Prescription.query.count()
    total_appointments = Appointment.query.count()
    active_shifts = DoctorShift.query.filter_by(is_active=True).count()
    on_duty_now = get_currently_available_doctors(check_dt=ref_dt)
    pending_leaves = DoctorLeave.query.filter_by(status="Pending").all()
    recent_logs = AuditLog.query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(10).all()
    active_demo_accounts = [
        u for u in find_demo_and_test_accounts() if u.account_status == "active"
    ]

    return render_template(
        "admin/dashboard.html",
        total_patients=total_patients,
        approved_doctors=approved_doctors,
        pending_doctors=pending_doctors,
        suspended_users=suspended_users,
        total_records=total_records,
        total_prescriptions=total_prescriptions,
        total_appointments=total_appointments,
        active_shifts=active_shifts,
        on_duty_now=on_duty_now,
        pending_leaves=pending_leaves,
        recent_logs=recent_logs,
        active_demo_accounts=active_demo_accounts,
    )


@admin_bp.route("/doctors")
@login_required
@role_required("admin")
def doctors():
    ref_dt = now_local()
    status_filter = request.args.get("status", "all").lower()
    query = DoctorProfile.query.join(DoctorProfile.user)
    if status_filter in ("pending", "approved", "rejected"):
        query = query.filter(DoctorProfile.approval_status == status_filter)
    else:
        status_filter = "all"

    doctor_list = query.order_by(DoctorProfile.created_at.desc()).all()
    duty_map = {doc.id: get_doctor_duty_status(doc, check_dt=ref_dt) for doc in doctor_list}
    return render_template(
        "admin/doctors.html",
        doctors=doctor_list,
        duty_map=duty_map,
        status_filter=status_filter,
    )


@admin_bp.route("/doctors/<int:doctor_id>/update", methods=["POST"])
@login_required
@role_required("admin")
def update_doctor_info(doctor_id: int):
    doc = db.session.get(DoctorProfile, doctor_id)
    if not doc:
        abort(404)
    phone = (request.form.get("phone") or "").strip()
    department = (request.form.get("department") or "").strip()
    if phone:
        doc.phone = phone
    if department:
        doc.department = department
        for sh in doc.shifts:
            sh.department = department
    record_audit(
        "DOCTOR_PROFILE_UPDATED",
        "doctor_profile",
        doc.id,
        f"Admin updated {doc.user.full_name} (dept={doc.department}, phone={doc.phone}).",
    )
    db.session.commit()
    flash(f"Updated contact/department details for {doc.user.full_name}.", "success")
    return redirect(url_for("admin.doctors"))


@admin_bp.route("/doctors/<int:doctor_id>/approve", methods=["POST"])
@login_required
@role_required("admin")
def approve_doctor(doctor_id: int):
    doc = db.session.get(DoctorProfile, doctor_id)
    if not doc:
        abort(404)
    if doc.approval_status != "pending":
        flash("This doctor application is no longer pending approval.", "warning")
        return redirect(url_for("admin.doctors"))
    if not consume_step_up_grant(
        current_user.id,
        f"admin:approve-doctor:{doc.id}",
        request.form.get("webauthn_grant", ""),
    ):
        flash("Confirm this approval with your registered device passkey first.", "danger")
        next_url = request.form.get("next")
        if next_url and next_url.startswith("/admin/"):
            return redirect(next_url)
        return redirect(url_for("admin.doctors"))
    doc.approval_status = "approved"
    doc.approved_by_id = current_user.id
    doc.approved_at = utcnow()
    doc.rejection_reason = ""
    doc.user.account_status = "active"

    record_audit(
        "DOCTOR_APPROVED",
        "doctor_profile",
        doc.id,
        f"Admin approved Dr. {doc.user.full_name} ({doc.medical_reg_number}).",
    )
    db.session.commit()
    flash(f"Doctor account for {doc.user.full_name} has been approved.", "success")
    next_url = request.form.get("next")
    if next_url and next_url.startswith("/admin/"):
        return redirect(next_url)
    return redirect(url_for("admin.doctors"))


@admin_bp.route("/doctors/<int:doctor_id>/reject", methods=["POST"])
@login_required
@role_required("admin")
def reject_doctor(doctor_id: int):
    doc = db.session.get(DoctorProfile, doctor_id)
    if not doc:
        abort(404)
    reason = (request.form.get("reason") or "Credentials could not be verified.").strip()
    doc.approval_status = "rejected"
    doc.rejection_reason = reason
    doc.user.account_status = "rejected"

    record_audit(
        "DOCTOR_REJECTED",
        "doctor_profile",
        doc.id,
        f"Admin rejected {doc.user.full_name} ({doc.medical_reg_number}). Reason: {reason}",
    )
    db.session.commit()
    flash(f"Doctor application for {doc.user.full_name} rejected.", "warning")
    next_url = request.form.get("next")
    if next_url and next_url.startswith("/admin/"):
        return redirect(next_url)
    return redirect(url_for("admin.doctors"))


@admin_bp.route("/patients")
@login_required
@role_required("admin")
def patients():
    q = (request.args.get("q") or "").strip()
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
    patient_list = query.order_by(PatientProfile.patient_uid.asc()).all()
    approved_doctors = (
        DoctorProfile.query.filter_by(approval_status="approved")
        .join(DoctorProfile.user)
        .filter(User.account_status == "active")
        .order_by(User.full_name.asc())
        .all()
    )
    return render_template("admin/patients.html", patients=patient_list, doctors=approved_doctors, q=q)


@admin_bp.route("/patients/<int:patient_id>/assign-doctor", methods=["POST"])
@login_required
@role_required("admin")
def assign_patient_doctor(patient_id: int):
    patient = db.session.get(PatientProfile, patient_id)
    if not patient:
        abort(404)
    doc_id = request.form.get("assigned_doctor_id", type=int)
    if doc_id:
        doc = db.session.get(DoctorProfile, doc_id)
        if not doc or doc.approval_status != "approved":
            flash("Selected doctor is not approved.", "danger")
            return redirect(url_for("admin.patients"))
        patient.assigned_doctor_id = doc.id
        msg = f"Assigned {doc.user.full_name} to {patient.patient_uid}."
    else:
        patient.assigned_doctor_id = None
        msg = f"Cleared assigned doctor for {patient.patient_uid}."

    record_audit("PATIENT_DOCTOR_ASSIGNED", "patient_profile", patient.id, msg)
    db.session.commit()
    flash(msg, "success")
    return redirect(url_for("admin.patients"))


@admin_bp.route("/users/<int:user_id>/status", methods=["POST"])
@login_required
@role_required("admin")
def toggle_user_status(user_id: int):
    target = db.session.get(User, user_id)
    if not target:
        abort(404)
    if target.id == current_user.id:
        flash("You cannot suspend your own active administrator account.", "danger")
        return redirect(request.referrer or url_for("admin.dashboard"))

    action = request.form.get("action", "suspend")
    if action == "suspend":
        target.account_status = "suspended"
        record_audit(
            "USER_SUSPENDED",
            "user",
            target.id,
            f"Admin suspended {target.role} account {target.email}.",
        )
        flash(f"Account {target.email} suspended.", "warning")
    elif action == "activate":
        if target.role == "doctor" and target.doctor_profile and target.doctor_profile.approval_status != "approved":
            flash("Doctor must be approved before activation.", "danger")
            return redirect(request.referrer or url_for("admin.doctors"))
        target.account_status = "active"
        record_audit(
            "USER_REACTIVATED",
            "user",
            target.id,
            f"Admin reactivated {target.role} account {target.email}.",
        )
        flash(f"Account {target.email} reactivated.", "success")

    db.session.commit()
    return redirect(request.referrer or url_for("admin.dashboard"))


# MODULE 5: DOCTOR SHIFT & DUTY MANAGEMENT
@admin_bp.route("/shifts", methods=["GET", "POST"])
@login_required
@role_required("admin")
def shifts():
    ref_dt = now_local()
    today = ref_dt.date()

    if request.method == "POST":
        doctor_id = request.form.get("doctor_id", type=int)
        shift_type = (request.form.get("shift_type") or "Morning").strip()
        start_t = (request.form.get("start_time") or "").strip()
        end_t = (request.form.get("end_time") or "").strip()
        days_list = request.form.getlist("working_days")
        days_csv = request.form.get("working_days_csv") or ""
        eff_from_str = (request.form.get("effective_from") or today.isoformat()).strip()
        eff_to_str = (request.form.get("effective_to") or "").strip()
        department = (request.form.get("department") or "").strip()
        slot_dur = request.form.get("slot_duration_minutes", 30, type=int)
        break_start = (request.form.get("break_start") or "").strip()
        break_end = (request.form.get("break_end") or "").strip()
        avail_status = (request.form.get("availability_status") or "Active").strip()

        doc = db.session.get(DoctorProfile, doctor_id)
        if not doc or doc.approval_status != "approved":
            flash("Please select an approved doctor.", "danger")
            return redirect(url_for("admin.shifts"))

        if shift_type in SHIFT_PRESETS and (not start_t or not end_t):
            start_t, end_t = SHIFT_PRESETS[shift_type]

        try:
            st = parse_hhmm(start_t)
            et = parse_hhmm(end_t)
            start_norm = f"{st.hour:02d}:{st.minute:02d}"
            end_norm = f"{et.hour:02d}:{et.minute:02d}"
            if break_start and break_end:
                bs = parse_hhmm(break_start)
                be = parse_hhmm(break_end)
                break_start = f"{bs.hour:02d}:{bs.minute:02d}"
                break_end = f"{be.hour:02d}:{be.minute:02d}"
            else:
                break_start = ""
                break_end = ""

            eff_from = datetime.strptime(eff_from_str, "%Y-%m-%d").date()
            eff_to = datetime.strptime(eff_to_str, "%Y-%m-%d").date() if eff_to_str else None
            working_days = parse_working_days(days_list if days_list else days_csv)

            validate_no_shift_overlap(
                doctor_id=doc.id,
                start_time=start_norm,
                end_time=end_norm,
                working_days=working_days,
                effective_from=eff_from,
                effective_to=eff_to,
            )

            expected_dept = (doc.department or doc.specialization or "General Medicine").strip()
            if department and department.lower() != expected_dept.lower():
                raise ValueError(
                    f"Department mismatch: {doc.user.full_name} belongs to '{expected_dept}', not '{department}'."
                )
            dept_val = expected_dept
            if not doc.department:
                doc.department = dept_val

            shift = DoctorShift(
                doctor_id=doc.id,
                shift_type=shift_type,
                start_time=start_norm,
                end_time=end_norm,
                working_days=",".join(working_days),
                effective_from=eff_from,
                effective_to=eff_to,
                department=dept_val,
                slot_duration_minutes=max(15, min(120, slot_dur or 30)),
                break_start=break_start,
                break_end=break_end,
                availability_status=avail_status if avail_status in ("Active", "Unavailable") else "Active",
                is_active=True,
                created_by_id=current_user.id,
            )
            db.session.add(shift)
            db.session.flush()
            db.session.add(
                Notification(
                    user_id=doc.user_id,
                    category="shift_assigned",
                    title=f"{shift_type} Shift Assigned",
                    message=f"{start_norm}–{end_norm} ({shift.working_days}) in {dept_val} starting {eff_from}.",
                    link_url="/doctor/duty-schedule",
                )
            )
            record_audit(
                "DOCTOR_SHIFT_CREATED",
                "doctor_shift",
                shift.id,
                f"Assigned {shift_type} shift ({start_norm}-{end_norm}, {shift.working_days}) to {doc.user.full_name}.",
            )
            db.session.commit()
            flash(f"Shift assigned to {doc.user.full_name}.", "success")
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "danger")
        return redirect(url_for("admin.shifts"))

    roster_mode = request.args.get("roster", "daily").lower()
    date_param = (request.args.get("date") or today.isoformat()).strip()
    try:
        anchor_date = datetime.strptime(date_param, "%Y-%m-%d").date()
    except ValueError:
        anchor_date = today

    daily_roster = get_daily_roster(anchor_date) if roster_mode == "daily" else None
    weekly_roster = get_weekly_roster(anchor_date) if roster_mode == "weekly" else None
    monthly_roster = get_monthly_roster(anchor_date.year, anchor_date.month) if roster_mode == "monthly" else None

    approved_doctors = (
        DoctorProfile.query.filter_by(approval_status="approved")
        .join(DoctorProfile.user)
        .filter(User.account_status == "active")
        .order_by(User.full_name.asc())
        .all()
    )
    all_shifts = DoctorShift.query.filter_by(is_active=True).order_by(
        DoctorShift.effective_from.desc(), DoctorShift.start_time.asc()
    ).all()
    all_leaves = DoctorLeave.query.order_by(DoctorLeave.start_date.desc()).limit(30).all()
    duty_map = {doc.id: get_doctor_duty_status(doc, check_dt=ref_dt) for doc in approved_doctors}

    return render_template(
        "admin/shifts.html",
        doctors=approved_doctors,
        duty_map=duty_map,
        shifts=all_shifts,
        leaves=all_leaves,
        roster_mode=roster_mode,
        anchor_date=anchor_date,
        daily_roster=daily_roster,
        weekly_roster=weekly_roster,
        monthly_roster=monthly_roster,
        weekdays=WEEKDAY_NAMES,
        today_str=today.isoformat(),
    )


@admin_bp.route("/shifts/<int:shift_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("admin")
def edit_shift(shift_id: int):
    shift = db.session.get(DoctorShift, shift_id)
    if not shift:
        abort(404)

    if request.method == "POST":
        shift_type = (request.form.get("shift_type") or shift.shift_type).strip()
        start_t = (request.form.get("start_time") or shift.start_time).strip()
        end_t = (request.form.get("end_time") or shift.end_time).strip()
        days_list = request.form.getlist("working_days")
        days_csv = request.form.get("working_days_csv") or ""
        eff_from_str = (request.form.get("effective_from") or shift.effective_from.isoformat()).strip()
        eff_to_str = (request.form.get("effective_to") or "").strip()
        department = (request.form.get("department") or shift.department).strip()
        slot_dur = request.form.get("slot_duration_minutes", shift.slot_duration_minutes, type=int)
        break_start = (request.form.get("break_start") or "").strip()
        break_end = (request.form.get("break_end") or "").strip()
        avail_status = (request.form.get("availability_status") or "Active").strip()

        try:
            st = parse_hhmm(start_t)
            et = parse_hhmm(end_t)
            start_norm = f"{st.hour:02d}:{st.minute:02d}"
            end_norm = f"{et.hour:02d}:{et.minute:02d}"
            if break_start and break_end:
                bs = parse_hhmm(break_start)
                be = parse_hhmm(break_end)
                break_start = f"{bs.hour:02d}:{bs.minute:02d}"
                break_end = f"{be.hour:02d}:{be.minute:02d}"
            else:
                break_start = ""
                break_end = ""

            eff_from = datetime.strptime(eff_from_str, "%Y-%m-%d").date()
            eff_to = datetime.strptime(eff_to_str, "%Y-%m-%d").date() if eff_to_str else None
            working_days = parse_working_days(days_list if days_list else (days_csv or shift.working_days))

            validate_no_shift_overlap(
                doctor_id=shift.doctor_id,
                start_time=start_norm,
                end_time=end_norm,
                working_days=working_days,
                effective_from=eff_from,
                effective_to=eff_to,
                exclude_shift_id=shift.id,
            )

            expected_dept = (shift.doctor.department or shift.doctor.specialization or "General Medicine").strip()
            if department and department.lower() != expected_dept.lower():
                raise ValueError(
                    f"Department mismatch: {shift.doctor.user.full_name} belongs to '{expected_dept}', not '{department}'."
                )

            shift.shift_type = shift_type
            shift.start_time = start_norm
            shift.end_time = end_norm
            shift.working_days = ",".join(working_days)
            shift.effective_from = eff_from
            shift.effective_to = eff_to
            shift.department = expected_dept
            shift.slot_duration_minutes = max(15, min(120, slot_dur or 30))
            shift.break_start = break_start
            shift.break_end = break_end
            shift.availability_status = avail_status if avail_status in ("Active", "Unavailable") else "Active"

            record_audit(
                "DOCTOR_SHIFT_UPDATED",
                "doctor_shift",
                shift.id,
                f"Updated shift #{shift.id} for {shift.doctor.user.full_name} ({start_norm}-{end_norm}).",
            )
            db.session.commit()
            flash("Shift assignment updated.", "success")
            return redirect(url_for("admin.shifts"))
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "danger")

    return render_template("admin/edit_shift.html", shift=shift, weekdays=WEEKDAY_NAMES)


@admin_bp.route("/shifts/<int:shift_id>/delete", methods=["POST"])
@login_required
@role_required("admin")
def delete_shift(shift_id: int):
    shift = db.session.get(DoctorShift, shift_id)
    if not shift:
        abort(404)
    doc_name = shift.doctor.user.full_name
    db.session.delete(shift)
    record_audit(
        "DOCTOR_SHIFT_DELETED",
        "doctor_shift",
        shift_id,
        f"Deleted shift #{shift_id} ({shift.shift_type} {shift.start_time}-{shift.end_time}) for {doc_name}.",
    )
    db.session.commit()
    flash(f"Removed shift assignment for {doc_name}.", "info")
    return redirect(url_for("admin.shifts"))


@admin_bp.route("/leaves", methods=["POST"])
@login_required
@role_required("admin")
def create_doctor_leave():
    doctor_id = request.form.get("doctor_id", type=int)
    s_str = (request.form.get("start_date") or "").strip()
    e_str = (request.form.get("end_date") or "").strip()
    reason = (request.form.get("reason") or "Approved Administrative Leave").strip()

    doc = db.session.get(DoctorProfile, doctor_id)
    if not doc:
        flash("Select a valid doctor.", "danger")
        return redirect(url_for("admin.shifts"))
    try:
        sd = datetime.strptime(s_str, "%Y-%m-%d").date()
        ed = datetime.strptime(e_str, "%Y-%m-%d").date()
        if ed < sd:
            raise ValueError("Leave end date cannot be earlier than start date.")
        lv = DoctorLeave(
            doctor_id=doc.id,
            start_date=sd,
            end_date=ed,
            reason=reason,
            status="Approved",
            approved_by_id=current_user.id,
        )
        db.session.add(lv)
        record_audit(
            "DOCTOR_LEAVE_APPROVED",
            "doctor_leave",
            doc.id,
            f"Admin recorded approved leave for {doc.user.full_name} ({sd} to {ed}).",
        )
        db.session.commit()
        flash(f"Leave recorded for {doc.user.full_name}.", "success")
    except ValueError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("admin.shifts"))


@admin_bp.route("/leaves/<int:leave_id>/status", methods=["POST"])
@login_required
@role_required("admin")
def update_leave_status(leave_id: int):
    lv = db.session.get(DoctorLeave, leave_id)
    if not lv:
        abort(404)
    new_status = (request.form.get("status") or "").strip()
    if new_status in ("Approved", "Rejected"):
        lv.status = new_status
        lv.approved_by_id = current_user.id
        record_audit(
            f"DOCTOR_LEAVE_{new_status.upper()}",
            "doctor_leave",
            lv.id,
            f"Leave #{lv.id} for {lv.doctor.user.full_name} marked {new_status}.",
        )
        db.session.commit()
        flash(f"Leave marked {new_status}.", "info")
    return redirect(url_for("admin.shifts"))


# MODULE 3 (ADMIN): APPOINTMENT MANAGEMENT
@admin_bp.route("/appointments", methods=["GET", "POST"])
@login_required
@role_required("admin")
def appointments():
    ref_dt = now_local()
    if request.method == "POST":
        appt_id = request.form.get("appointment_id", type=int)
        action = request.form.get("action", "status")
        appt = db.session.get(Appointment, appt_id)
        if not appt:
            abort(404)

        try:
            if action == "reschedule":
                nd = datetime.strptime((request.form.get("new_date") or "").strip(), "%Y-%m-%d").date()
                nt = (request.form.get("new_time") or "").strip()
                reschedule_appointment(appt, nd, nt, check_dt=ref_dt)
                flash(f"Appointment #{appt.id} rescheduled to {nd} {nt}.", "success")
            else:
                new_status = (request.form.get("status") or "").strip()
                update_appointment_lifecycle(appt, new_status, reason="Updated by Administrator.")
                flash(f"Appointment #{appt.id} updated to {new_status}.", "success")
        except ValueError as exc:
            flash(str(exc), "danger")
        return redirect(url_for("admin.appointments"))

    doctor_id = request.args.get("doctor_id", type=int)
    status_filter = (request.args.get("status") or "").strip()
    date_filter = (request.args.get("date") or "").strip()

    query = Appointment.query
    if doctor_id:
        query = query.filter_by(doctor_id=doctor_id)
    if status_filter:
        query = query.filter_by(status=status_filter)
    if date_filter:
        try:
            df = datetime.strptime(date_filter, "%Y-%m-%d").date()
            query = query.filter_by(appointment_date=df)
        except ValueError:
            pass

    items = query.order_by(Appointment.appointment_date.desc(), Appointment.appointment_time.desc()).limit(100).all()
    approved_doctors = (
        DoctorProfile.query.filter_by(approval_status="approved")
        .join(DoctorProfile.user)
        .order_by(User.full_name.asc())
        .all()
    )
    availability_preview = []
    if doctor_id:
        preview_d = ref_dt.date()
        if date_filter:
            try:
                preview_d = datetime.strptime(date_filter, "%Y-%m-%d").date()
            except ValueError:
                pass
        availability_preview = get_available_slots(doctor_id, preview_d, check_dt=ref_dt)

    return render_template(
        "admin/appointments.html",
        appointments=items,
        doctors=approved_doctors,
        selected_doctor_id=doctor_id,
        status_filter=status_filter,
        date_filter=date_filter,
        availability_preview=availability_preview,
        today_str=ref_dt.date().isoformat(),
    )


# MODULE 1 & 2 (ADMIN): MEDICATION MANAGEMENT
@admin_bp.route("/medications")
@login_required
@role_required("admin")
def medications():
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
    items = query.order_by(Prescription.updated_at.desc(), Prescription.id.desc()).limit(80).all()
    return render_template("admin/medications.html", prescriptions=items, q=q)


@admin_bp.route("/medications/<int:rx_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("admin")
def edit_medication(rx_id: int):
    rx = db.session.get(Prescription, rx_id)
    if not rx:
        abort(404)

    if request.method == "POST":
        medicine = (request.form.get("medicine_name") or "").strip()
        dosage = (request.form.get("dosage") or "").strip()
        frequency = (request.form.get("frequency") or "").strip()
        duration = (request.form.get("duration") or "").strip()
        status = (request.form.get("status") or "Active").strip()
        start_str = (request.form.get("start_date") or "").strip()
        end_str = (request.form.get("end_date") or "").strip()
        times_raw = (request.form.get("administration_times") or "").strip()

        try:
            start_d = datetime.strptime(start_str, "%Y-%m-%d").date() if start_str else (rx.start_date or rx.prescription_date)
            end_d = (
                datetime.strptime(end_str, "%Y-%m-%d").date()
                if end_str
                else start_d + timedelta(days=max(0, parse_duration_days(duration) - 1))
            )
            if end_d < start_d:
                raise ValueError("End date cannot be earlier than start date.")
            norm_times = ",".join(normalize_admin_times(times_raw, frequency))
        except ValueError as exc:
            flash(f"Invalid medication schedule: {exc}", "danger")
            return redirect(url_for("admin.edit_medication", rx_id=rx.id))

        if not consume_step_up_grant(
            current_user.id,
            f"admin:edit-prescription:{rx.id}",
            request.form.get("webauthn_grant", ""),
        ):
            flash("Confirm this prescription change with your registered device passkey first.", "danger")
            return redirect(url_for("admin.edit_medication", rx_id=rx.id))

        snapshot_prescription_version(rx, actor=current_user)
        rx.medicine_name = medicine
        rx.dosage = dosage
        rx.frequency = frequency
        rx.administration_times = norm_times
        rx.duration = duration
        rx.start_date = start_d
        rx.end_date = end_d
        rx.instructions = (request.form.get("instructions") or "").strip()
        rx.status = status if status in ("Active", "Completed", "Discontinued") else rx.status
        sync_prescription_schedules(rx)

        record_audit(
            "ADMIN_PRESCRIPTION_UPDATED",
            "prescription",
            rx.id,
            f"Admin updated Rx #{rx.id} (v{rx.version_number}) for {rx.patient.patient_uid}.",
        )
        db.session.commit()
        flash(f"Medication updated (Version {rx.version_number}) and patient schedule synced.", "success")
        return redirect(url_for("admin.medications"))

    return render_template("admin/edit_medication.html", rx=rx)


# MODULE 4 (ADMIN): EMERGENCY CONTACT SETTINGS
@admin_bp.route("/emergency-settings", methods=["GET", "POST"])
@login_required
@role_required("admin")
def emergency_settings():
    contact = HospitalEmergencyContact.query.filter_by(is_primary=True).first()
    if not contact:
        contact = HospitalEmergencyContact.query.first()
    if not contact:
        contact = HospitalEmergencyContact(is_primary=True)
        db.session.add(contact)
        db.session.commit()

    if request.method == "POST":
        hospital_name = (request.form.get("hospital_name") or "").strip()
        emergency_phone = (request.form.get("emergency_phone") or "").strip()
        ambulance_phone = (request.form.get("ambulance_phone") or "").strip()
        national_num = (request.form.get("national_emergency_number") or "112").strip()
        address = (request.form.get("emergency_address") or "").strip()
        disclaimer = (request.form.get("warning_disclaimer") or "").strip()

        if not hospital_name or not emergency_phone or not national_num:
            flash("Hospital name, emergency phone, and national emergency number are required.", "danger")
            return redirect(url_for("admin.emergency_settings"))

        contact.hospital_name = hospital_name
        contact.emergency_phone = emergency_phone
        contact.ambulance_phone = ambulance_phone
        contact.national_emergency_number = national_num
        contact.emergency_address = address
        if disclaimer:
            contact.warning_disclaimer = disclaimer
        contact.updated_by_id = current_user.id

        record_audit(
            "EMERGENCY_CONTACTS_UPDATED",
            "hospital_emergency_contact",
            contact.id,
            f"Updated hospital emergency contact ({emergency_phone}, national={national_num}).",
        )
        db.session.commit()
        flash("Hospital emergency contact settings saved.", "success")
        return redirect(url_for("admin.emergency_settings"))

    return render_template("admin/emergency_settings.html", contact=contact)


@admin_bp.route("/audit-logs")
@login_required
@role_required("admin")
def audit_logs():
    q = (request.args.get("q") or "").strip()
    page = max(1, request.args.get("page", 1, type=int))
    query = AuditLog.query
    if q:
        like_term = f"%{q}%"
        query = query.filter(
            or_(
                AuditLog.action.ilike(like_term),
                AuditLog.actor_email.ilike(like_term),
                AuditLog.details.ilike(like_term),
            )
        )
    pagination = query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).paginate(
        page=page, per_page=20, error_out=False
    )
    return render_template("admin/audit_logs.html", pagination=pagination, logs=pagination.items, q=q)
