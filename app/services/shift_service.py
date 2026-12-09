import calendar
from datetime import date, datetime, time, timedelta
from app.models import DoctorAvailability, DoctorLeave, DoctorProfile, DoctorShift, User
from app.services.time_utils import format_hhmm_12h, get_tz_abbr, now_local, parse_hhmm

WEEKDAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

SHIFT_PRESETS = {
    "Morning": ("08:00", "14:00"),
    "Evening": ("14:00", "20:00"),
    "Night": ("20:00", "08:00"),
}


def weekday_str(d: date) -> str:
    return WEEKDAY_NAMES[d.weekday()]


def parse_working_days(days_raw: str | list[str]) -> list[str]:
    if isinstance(days_raw, list):
        items = days_raw
    else:
        items = [p.strip() for p in (days_raw or "").split(",")]
    cleaned = [d for d in WEEKDAY_NAMES if d in items]
    return cleaned or WEEKDAY_NAMES[:6]


def is_doctor_on_approved_leave(doctor_id: int, target_date: date) -> DoctorLeave | None:
    return DoctorLeave.query.filter(
        DoctorLeave.doctor_id == doctor_id,
        DoctorLeave.status == "Approved",
        DoctorLeave.start_date <= target_date,
        DoctorLeave.end_date >= target_date,
    ).first()


def _shift_applies_to_start_date(shift: DoctorShift, start_date: date) -> bool:
    if not shift.is_active or shift.availability_status != "Active":
        return False
    if start_date < shift.effective_from:
        return False
    if shift.effective_to and start_date > shift.effective_to:
        return False
    days = parse_working_days(shift.working_days)
    return weekday_str(start_date) in days


def _time_to_mins(t: time) -> int:
    return t.hour * 60 + t.minute


def _shift_weekly_intervals(start_hhmm: str, end_hhmm: str, working_days: list[str]) -> list[tuple[int, int]]:
    """Project a shift onto weekly minute intervals [0, 10080) to detect overlaps accurately, including overnight wrap."""
    s_min = _time_to_mins(parse_hhmm(start_hhmm))
    e_min = _time_to_mins(parse_hhmm(end_hhmm))
    dur = (e_min - s_min) if e_min > s_min else (1440 - s_min + e_min)
    if dur <= 0:
        dur = 1440

    intervals = []
    for day_name in working_days:
        day_idx = WEEKDAY_NAMES.index(day_name)
        start_abs = day_idx * 1440 + s_min
        end_abs = start_abs + dur
        if end_abs <= 10080:
            intervals.append((start_abs, end_abs))
        else:
            intervals.append((start_abs, 10080))
            intervals.append((0, end_abs - 10080))
    return intervals


def _date_ranges_overlap(a_start: date, a_end: date | None, b_start: date, b_end: date | None) -> bool:
    max_date = date(9999, 12, 31)
    a_e = a_end or max_date
    b_e = b_end or max_date
    return a_start <= b_e and b_start <= a_e


def validate_no_shift_overlap(
    doctor_id: int,
    start_time: str,
    end_time: str,
    working_days: list[str],
    effective_from: date,
    effective_to: date | None,
    exclude_shift_id: int | None = None,
) -> None:
    if effective_to and effective_to < effective_from:
        raise ValueError("Shift end date cannot be earlier than effective start date.")

    new_intervals = _shift_weekly_intervals(start_time, end_time, working_days)
    existing_shifts = DoctorShift.query.filter_by(doctor_id=doctor_id, is_active=True).all()

    for sh in existing_shifts:
        if exclude_shift_id and sh.id == exclude_shift_id:
            continue
        if not _date_ranges_overlap(effective_from, effective_to, sh.effective_from, sh.effective_to):
            continue
        sh_days = parse_working_days(sh.working_days)
        old_intervals = _shift_weekly_intervals(sh.start_time, sh.end_time, sh_days)
        for ns, ne in new_intervals:
            for os_, oe in old_intervals:
                if ns < oe and os_ < ne:
                    raise ValueError(
                        f"Shift overlaps with existing {sh.shift_type} shift "
                        f"({format_hhmm_12h(sh.start_time)} – {format_hhmm_12h(sh.end_time)} on {sh.working_days})."
                    )


def is_in_break_or_block(doctor_id: int, target_date: date, check_t: time, shift: DoctorShift | None = None) -> bool:
    c_min = _time_to_mins(check_t)
    if shift and shift.break_start and shift.break_end:
        bs = _time_to_mins(parse_hhmm(shift.break_start))
        be = _time_to_mins(parse_hhmm(shift.break_end))
        if bs < be and bs <= c_min < be:
            return True
        if be <= bs and (c_min >= bs or c_min < be):
            return True

    blocks = DoctorAvailability.query.filter(
        DoctorAvailability.doctor_id == doctor_id,
        DoctorAvailability.is_active.is_(True),
        DoctorAvailability.availability_type.in_(["break", "blocked"]),
    ).all()
    wday = weekday_str(target_date)
    for blk in blocks:
        applies = (blk.specific_date == target_date) or (not blk.specific_date and blk.day_of_week == wday)
        if not applies:
            continue
        bs = _time_to_mins(parse_hhmm(blk.start_time))
        be = _time_to_mins(parse_hhmm(blk.end_time))
        if bs <= c_min < be:
            return True
    return False


def get_doctor_duty_status(doctor: DoctorProfile, check_dt: datetime | None = None) -> dict:
    """Calculate real-time on-duty status for a doctor, handling overnight shifts and approved leave."""
    check_dt = check_dt or now_local()
    d_today = check_dt.date()
    d_prev = d_today - timedelta(days=1)
    t_now = check_dt.time()
    now_min = _time_to_mins(t_now)

    if doctor.approval_status != "approved" or doctor.user.account_status != "active":
        return {
            "is_on_duty": False,
            "status_label": "Inactive",
            "current_shift": None,
            "shift_timing": "Not Active",
            "department": doctor.department,
        }

    leave_today = is_doctor_on_approved_leave(doctor.id, d_today)
    if leave_today:
        return {
            "is_on_duty": False,
            "status_label": "On Leave",
            "current_shift": None,
            "shift_timing": f"Leave until {leave_today.end_date}",
            "department": doctor.department,
        }

    active_shift = None
    for sh in doctor.shifts:
        if not sh.is_active or sh.availability_status != "Active":
            continue
        s_min = _time_to_mins(parse_hhmm(sh.start_time))
        e_min = _time_to_mins(parse_hhmm(sh.end_time))

        if s_min < e_min:
            # Same-day shift
            if _shift_applies_to_start_date(sh, d_today) and s_min <= now_min < e_min:
                active_shift = sh
                break
        else:
            # Overnight shift (e.g. 20:00 -> 08:00)
            if now_min >= s_min and _shift_applies_to_start_date(sh, d_today):
                active_shift = sh
                break
            if now_min < e_min and _shift_applies_to_start_date(sh, d_prev):
                if not is_doctor_on_approved_leave(doctor.id, d_prev):
                    active_shift = sh
                    break

    if not active_shift:
        return {
            "is_on_duty": False,
            "status_label": "Off Duty",
            "current_shift": None,
            "shift_timing": "No active shift right now",
            "department": doctor.department,
        }

    timing_str = f"{format_hhmm_12h(active_shift.start_time)} – {format_hhmm_12h(active_shift.end_time)} {get_tz_abbr()}"
    if is_in_break_or_block(doctor.id, d_today, t_now, shift=active_shift):
        return {
            "is_on_duty": False,
            "status_label": "On Break",
            "current_shift": active_shift,
            "shift_timing": timing_str,
            "department": active_shift.department or doctor.department,
        }

    return {
        "is_on_duty": True,
        "status_label": "On Duty",
        "current_shift": active_shift,
        "shift_timing": timing_str,
        "department": active_shift.department or doctor.department,
    }


def get_currently_available_doctors(check_dt: datetime | None = None) -> list[dict]:
    check_dt = check_dt or now_local()
    doctors = (
        DoctorProfile.query.filter_by(approval_status="approved")
        .join(DoctorProfile.user)
        .filter(User.account_status == "active")
        .order_by(User.full_name.asc())
        .all()
    )
    results = []
    for doc in doctors:
        duty = get_doctor_duty_status(doc, check_dt=check_dt)
        if duty["is_on_duty"]:
            results.append({"doctor": doc, "duty": duty})
    return results


def get_doctor_shifts_on_date(doctor: DoctorProfile, target_date: date) -> list[dict]:
    """Return all shifts active for a doctor on target_date (start-of-shift date)."""
    if is_doctor_on_approved_leave(doctor.id, target_date):
        return []
    entries = []
    for sh in doctor.shifts:
        if _shift_applies_to_start_date(sh, target_date):
            entries.append(
                {
                    "shift": sh,
                    "shift_type": sh.shift_type,
                    "timing": f"{format_hhmm_12h(sh.start_time)} – {format_hhmm_12h(sh.end_time)} {get_tz_abbr()}",
                    "department": sh.department or doctor.department,
                    "is_overnight": _time_to_mins(parse_hhmm(sh.end_time)) <= _time_to_mins(parse_hhmm(sh.start_time)),
                }
            )
    entries.sort(key=lambda x: x["shift"].start_time)
    return entries


def get_daily_roster(target_date: date) -> list[dict]:
    doctors = (
        DoctorProfile.query.filter_by(approval_status="approved")
        .join(DoctorProfile.user)
        .filter(User.account_status == "active")
        .order_by(User.full_name.asc())
        .all()
    )
    roster = []
    for doc in doctors:
        leave = is_doctor_on_approved_leave(doc.id, target_date)
        shifts = [] if leave else get_doctor_shifts_on_date(doc, target_date)
        roster.append({"doctor": doc, "leave": leave, "shifts": shifts})
    return roster


def get_weekly_roster(anchor_date: date) -> dict:
    monday = anchor_date - timedelta(days=anchor_date.weekday())
    days = [monday + timedelta(days=i) for i in range(7)]
    doctors = (
        DoctorProfile.query.filter_by(approval_status="approved")
        .join(DoctorProfile.user)
        .filter(User.account_status == "active")
        .order_by(User.full_name.asc())
        .all()
    )
    rows = []
    for doc in doctors:
        cells = []
        for d in days:
            leave = is_doctor_on_approved_leave(doc.id, d)
            shifts = [] if leave else get_doctor_shifts_on_date(doc, d)
            cells.append({"date": d, "leave": leave, "shifts": shifts})
        rows.append({"doctor": doc, "cells": cells})
    return {"week_start": monday, "week_end": days[-1], "days": days, "rows": rows}


def get_monthly_roster(year: int, month: int) -> dict:
    _, num_days = calendar.monthrange(year, month)
    days = [date(year, month, d) for d in range(1, num_days + 1)]
    summary = []
    for d in days:
        daily = get_daily_roster(d)
        on_duty_entries = [r for r in daily if r["shifts"]]
        on_leave_entries = [r for r in daily if r["leave"]]
        summary.append(
            {
                "date": d,
                "weekday": weekday_str(d),
                "assigned": on_duty_entries,
                "on_leave": on_leave_entries,
            }
        )
    return {"year": year, "month": month, "month_name": calendar.month_name[month], "days": summary}
