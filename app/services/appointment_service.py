from datetime import date, datetime, time, timedelta
from sqlalchemy.exc import IntegrityError
from app.models import (
    Appointment,
    AppointmentSlotLock,
    DoctorProfile,
    Notification,
    PatientProfile,
    db,
)
from app.services.audit import record_audit
from app.services.shift_service import (
    _shift_applies_to_start_date,
    is_doctor_on_approved_leave,
    is_in_break_or_block,
)
from app.services.time_utils import format_hhmm_12h, get_tz_abbr, now_local, parse_hhmm


def _mins_to_hhmm(mins: int) -> str:
    return f"{mins // 60:02d}:{mins % 60:02d}"


def _time_to_mins(t: time) -> int:
    return t.hour * 60 + t.minute


def get_available_slots(
    doctor_id: int,
    target_date: date,
    check_dt: datetime | None = None,
    exclude_appointment_id: int | None = None,
) -> list[dict]:
    """Compute available appointment slots strictly within a doctor's active shifts on target_date."""
    check_dt = check_dt or now_local()
    doc = db.session.get(DoctorProfile, doctor_id)
    if not doc or doc.approval_status != "approved" or doc.user.account_status != "active":
        return []

    if target_date < check_dt.date():
        return []

    if is_doctor_on_approved_leave(doc.id, target_date):
        return []

    prev_date = target_date - timedelta(days=1)
    candidate_Windows = []  # (start_min, end_min, step_min, shift)

    for sh in doc.shifts:
        if not sh.is_active or sh.availability_status != "Active":
            continue
        s_min = _time_to_mins(parse_hhmm(sh.start_time))
        e_min = _time_to_mins(parse_hhmm(sh.end_time))
        step = max(15, sh.slot_duration_minutes or 30)

        if s_min < e_min:
            if _shift_applies_to_start_date(sh, target_date):
                candidate_Windows.append((s_min, e_min, step, sh))
        else:
            # Overnight shift: morning tail from yesterday + evening head starting today
            if _shift_applies_to_start_date(sh, prev_date) and not is_doctor_on_approved_leave(doc.id, prev_date):
                if e_min > 0:
                    candidate_Windows.append((0, e_min, step, sh))
            if _shift_applies_to_start_date(sh, target_date):
                candidate_Windows.append((s_min, 1440, step, sh))

    if not candidate_Windows:
        return []

    locked_query = AppointmentSlotLock.query.filter_by(
        doctor_id=doc.id, appointment_date=target_date
    )
    if exclude_appointment_id:
        locked_query = locked_query.filter(AppointmentSlotLock.appointment_id != exclude_appointment_id)
    locked_times = {lk.appointment_time for lk in locked_query.all()}

    now_mins = _time_to_mins(check_dt.time()) if target_date == check_dt.date() else -1
    slots_by_hhmm = {}

    for start_m, end_m, step, sh in candidate_Windows:
        cur = start_m
        while cur + step <= end_m:
            if target_date == check_dt.date() and cur <= now_mins:
                cur += step
                continue
            hhmm = _mins_to_hhmm(cur)
            slot_t = parse_hhmm(hhmm)
            if hhmm not in locked_times and not is_in_break_or_block(doc.id, target_date, slot_t, shift=sh):
                end_hhmm = _mins_to_hhmm(min(1439, cur + step))
                slots_by_hhmm[hhmm] = {
                    "time": hhmm,
                    "label": f"{format_hhmm_12h(hhmm)} {get_tz_abbr()}",
                    "end_time": end_hhmm,
                    "shift_type": sh.shift_type,
                    "department": sh.department or doc.department,
                }
            cur += step

    return [slots_by_hhmm[k] for k in sorted(slots_by_hhmm.keys())]


def get_available_dates_for_doctor(doctor_id: int, days_ahead: int = 14, check_dt: datetime | None = None) -> list[dict]:
    check_dt = check_dt or now_local()
    base = check_dt.date()
    out = []
    for offset in range(days_ahead):
        d = base + timedelta(days=offset)
        slots = get_available_slots(doctor_id, d, check_dt=check_dt)
        if slots:
            out.append({"date": d.isoformat(), "label": d.strftime("%a, %d %b %Y"), "slot_count": len(slots)})
    return out


def book_appointment(
    patient: PatientProfile,
    doctor_id: int,
    target_date: date,
    slot_time: str,
    visit_type: str,
    reason: str,
    notes: str = "",
    initial_status: str = "Scheduled",
    check_dt: datetime | None = None,
) -> Appointment:
    check_dt = check_dt or now_local()
    available = {s["time"]: s for s in get_available_slots(doctor_id, target_date, check_dt=check_dt)}
    if slot_time not in available:
        raise ValueError(
            "Selected time slot is outside the doctor's available working shift, on leave/break, or already booked."
        )

    slot_meta = available[slot_time]
    doc = db.session.get(DoctorProfile, doctor_id)

    try:
        appt = Appointment(
            patient_id=patient.id,
            doctor_id=doc.id,
            appointment_date=target_date,
            appointment_time=slot_time,
            end_time=slot_meta["end_time"],
            visit_type=visit_type if visit_type in ("In-Person", "Telehealth") else "In-Person",
            department=slot_meta["department"],
            reason=reason.strip(),
            status=initial_status,
            notes=notes.strip(),
        )
        db.session.add(appt)
        db.session.flush()

        lock = AppointmentSlotLock(
            appointment_id=appt.id,
            doctor_id=doc.id,
            appointment_date=target_date,
            appointment_time=slot_time,
        )
        db.session.add(lock)

        db.session.add(
            Notification(
                user_id=patient.user_id,
                category="appointment_reminder",
                title=f"Appointment Scheduled with {doc.user.full_name}",
                message=f"{target_date} at {format_hhmm_12h(slot_time)} ({appt.visit_type}) · {appt.reason}",
                link_url="/patient/appointments",
            )
        )
        db.session.add(
            Notification(
                user_id=doc.user_id,
                category="appointment_update",
                title=f"New Appointment Request · {patient.patient_uid}",
                message=f"{patient.user.full_name} booked {target_date} at {format_hhmm_12h(slot_time)}.",
                link_url="/doctor/appointments",
            )
        )
        record_audit(
            "APPOINTMENT_BOOKED",
            "appointment",
            appt.id,
            f"Booked {target_date} {slot_time} for {patient.patient_uid} with {doc.user.full_name}.",
        )
        db.session.commit()
        return appt
    except IntegrityError as exc:
        db.session.rollback()
        raise ValueError("That appointment slot was just booked by another request. Please pick another slot.") from exc


def reschedule_appointment(
    appt: Appointment,
    new_date: date,
    new_time: str,
    check_dt: datetime | None = None,
) -> Appointment:
    if appt.status in ("Completed", "Cancelled", "Rejected"):
        raise ValueError("Completed, cancelled, or rejected appointments cannot be rescheduled.")

    check_dt = check_dt or now_local()
    available = {
        s["time"]: s
        for s in get_available_slots(
            appt.doctor_id, new_date, check_dt=check_dt, exclude_appointment_id=appt.id
        )
    }
    if new_time not in available:
        raise ValueError("Target reschedule slot is unavailable or outside doctor working hours.")

    old_slot = f"{appt.appointment_date} {appt.appointment_time}"
    slot_meta = available[new_time]

    try:
        appt.appointment_date = new_date
        appt.appointment_time = new_time
        appt.end_time = slot_meta["end_time"]
        appt.status = "Scheduled"
        appt.rescheduled_count = (appt.rescheduled_count or 0) + 1

        if appt.slot_lock:
            appt.slot_lock.appointment_date = new_date
            appt.slot_lock.appointment_time = new_time
        else:
            db.session.add(
                AppointmentSlotLock(
                    appointment_id=appt.id,
                    doctor_id=appt.doctor_id,
                    appointment_date=new_date,
                    appointment_time=new_time,
                )
            )

        db.session.add(
            Notification(
                user_id=appt.patient.user_id,
                category="appointment_reminder",
                title="Appointment Rescheduled",
                message=f"Moved to {new_date} at {format_hhmm_12h(new_time)} with {appt.doctor.user.full_name}.",
                link_url="/patient/appointments",
            )
        )
        record_audit(
            "APPOINTMENT_RESCHEDULED",
            "appointment",
            appt.id,
            f"Rescheduled appointment #{appt.id} from {old_slot} to {new_date} {new_time}.",
        )
        db.session.commit()
        return appt
    except IntegrityError as exc:
        db.session.rollback()
        raise ValueError("Target slot is already booked. Please choose another time.") from exc


def update_appointment_lifecycle(appt: Appointment, new_status: str, reason: str = "") -> Appointment:
    allowed = ("Scheduled", "Confirmed", "Rejected", "Completed", "Cancelled")
    if new_status not in allowed:
        raise ValueError("Invalid appointment status.")

    appt.status = new_status
    if reason:
        appt.rejection_reason = reason

    # Release the slot lock when cancelled or rejected so other patients can book
    if new_status in ("Cancelled", "Rejected") and appt.slot_lock:
        db.session.delete(appt.slot_lock)

    db.session.add(
        Notification(
            user_id=appt.patient.user_id,
            category="appointment_update",
            title=f"Appointment {new_status}",
            message=(
                f"Your appointment on {appt.appointment_date} at {format_hhmm_12h(appt.appointment_time)} "
                f"with {appt.doctor.user.full_name} is now {new_status}."
                + (f" Note: {reason}" if reason else "")
            ),
            link_url="/patient/appointments",
        )
    )
    record_audit(
        f"APPOINTMENT_{new_status.upper()}",
        "appointment",
        appt.id,
        f"Appointment #{appt.id} ({appt.patient.patient_uid}) updated to {new_status}.",
    )
    db.session.commit()
    return appt
