import re
from datetime import date, datetime, timedelta
from sqlalchemy.exc import IntegrityError
from app.models import (
    MedicationDoseEvent,
    MedicationSchedule,
    Notification,
    Prescription,
    PrescriptionVersion,
    db,
    utcnow,
)
from app.services.audit import record_audit
from app.services.time_utils import format_hhmm_12h, now_local, parse_hhmm

STANDARD_SLOT_TIMES = {"08:00", "09:00", "13:00", "14:00", "20:00", "21:00"}

MISSED_DOSE_GUIDANCE = (
    "Missed dose recorded. Follow your prescribing clinician's or medication label's "
    "instructions — do not take a double or replacement catch-up dose on your own."
)


def parse_duration_days(duration_str: str) -> int:
    text = (duration_str or "").strip().lower()
    match = re.search(r"(\d+)", text)
    if not match:
        return 7
    num = max(1, int(match.group(1)))
    if "week" in text:
        return num * 7
    if "month" in text:
        return num * 30
    return num


def normalize_admin_times(times_raw: str, frequency_str: str = "") -> list[str]:
    tokens = re.split(r"[,;\s]+", (times_raw or "").strip())
    valid = []
    for tok in tokens:
        if not tok:
            continue
        t = parse_hhmm(tok)
        hhmm = f"{t.hour:02d}:{t.minute:02d}"
        if hhmm not in valid:
            valid.append(hhmm)

    if valid:
        return sorted(valid)

    freq = (frequency_str or "").lower()
    if any(k in freq for k in ("three", "tid", "thrice", "3")):
        return ["08:00", "14:00", "21:00"]
    if any(k in freq for k in ("twice", "bid", "two", "2")):
        return ["08:00", "20:00"]
    if any(k in freq for k in ("night", "bedtime", "hs")):
        return ["21:00"]
    if "afternoon" in freq:
        return ["14:00"]
    return ["08:00"]


def classify_time_of_day(hhmm: str) -> str:
    t = parse_hhmm(hhmm)
    if 5 <= t.hour < 12:
        return "Morning"
    if 12 <= t.hour < 17:
        return "Afternoon"
    return "Night"


def snapshot_prescription_version(rx: Prescription, actor=None) -> PrescriptionVersion:
    ver = PrescriptionVersion(
        prescription_id=rx.id,
        version_number=rx.version_number or 1,
        medicine_name=rx.medicine_name,
        dosage=rx.dosage,
        frequency=rx.frequency,
        administration_times=rx.administration_times or "08:00",
        duration=rx.duration,
        start_date=rx.start_date or rx.prescription_date,
        end_date=rx.end_date,
        instructions=rx.instructions or "",
        status=rx.status,
        changed_by_id=actor.id if actor else None,
    )
    db.session.add(ver)
    rx.version_number = (rx.version_number or 1) + 1
    return ver


def sync_prescription_schedules(rx: Prescription) -> list[MedicationSchedule]:
    """Ensure MedicationSchedule rows match a Prescription while preserving past dose events."""
    start_d = rx.start_date or rx.prescription_date
    end_d = rx.end_date or (start_d + timedelta(days=max(0, parse_duration_days(rx.duration) - 1)))
    rx.start_date = start_d
    rx.end_date = end_d

    times = normalize_admin_times(rx.administration_times, rx.frequency)
    rx.administration_times = ",".join(times)
    active_flag = rx.status == "Active"

    existing_by_time = {s.scheduled_time: s for s in rx.schedules}
    result = []

    for hhmm in times:
        tod = classify_time_of_day(hhmm)
        is_custom = hhmm not in STANDARD_SLOT_TIMES
        if hhmm in existing_by_time:
            sched = existing_by_time.pop(hhmm)
            sched.time_of_day = tod
            sched.is_custom_time = is_custom
            sched.start_date = start_d
            sched.end_date = end_d
            sched.is_active = active_flag
        else:
            sched = MedicationSchedule(
                prescription_id=rx.id,
                patient_id=rx.patient_id,
                scheduled_time=hhmm,
                time_of_day=tod,
                is_custom_time=is_custom,
                start_date=start_d,
                end_date=end_d,
                is_active=active_flag,
            )
            db.session.add(sched)
        result.append(sched)

    # Retire schedules that were removed from administration_times
    for old_sched in existing_by_time.values():
        if old_sched.dose_events:
            old_sched.is_active = False
        else:
            db.session.delete(old_sched)

    db.session.flush()
    return result


def _create_notification_once(user_id: int, category: str, title: str, message: str, link_url: str, dedupe_key: str):
    if Notification.query.filter_by(dedupe_key=dedupe_key).first():
        return None
    try:
        with db.session.begin_nested():
            n = Notification(
                user_id=user_id,
                category=category,
                title=title,
                message=message,
                link_url=link_url,
                dedupe_key=dedupe_key,
            )
            db.session.add(n)
            db.session.flush()
            return n
    except IntegrityError:
        return None


def compute_dose_status(sched: MedicationSchedule, target_date: date, event: MedicationDoseEvent | None, ref_dt: datetime) -> str:
    if event:
        return event.status
    t = parse_hhmm(sched.scheduled_time)
    dose_dt = datetime.combine(target_date, t, tzinfo=ref_dt.tzinfo)
    # Mark Missed if more than 30 minutes past scheduled administration time
    if ref_dt > dose_dt + timedelta(minutes=30):
        return "Missed"
    return "Pending"


def get_patient_daily_schedule(patient, target_date: date | None = None, ref_dt: datetime | None = None, sync_notifications: bool = False) -> dict:
    ref_dt = ref_dt or now_local()
    target_date = target_date or ref_dt.date()

    schedules = (
        MedicationSchedule.query.join(MedicationSchedule.prescription)
        .filter(
            MedicationSchedule.patient_id == patient.id,
            MedicationSchedule.is_active.is_(True),
            Prescription.status == "Active",
            MedicationSchedule.start_date <= target_date,
            MedicationSchedule.end_date >= target_date,
        )
        .order_by(MedicationSchedule.scheduled_time.asc())
        .all()
    )

    events = MedicationDoseEvent.query.filter_by(
        patient_id=patient.id, scheduled_date=target_date
    ).all()
    event_by_sched = {e.schedule_id: e for e in events}

    sections = {"Morning": [], "Afternoon": [], "Night": []}
    stats = {"total": 0, "taken": 0, "skipped": 0, "missed": 0, "pending": 0, "completion_pct": 0}
    upcoming_reminders = []
    overdue_reminders = []

    for sched in schedules:
        ev = event_by_sched.get(sched.id)
        status = compute_dose_status(sched, target_date, ev, ref_dt)

        # Persist Missed dose event for today/past dates so missed dose history is preserved
        if status == "Missed" and ev is None and target_date <= ref_dt.date():
            try:
                with db.session.begin_nested():
                    ev = MedicationDoseEvent(
                        schedule_id=sched.id,
                        prescription_id=sched.prescription_id,
                        patient_id=patient.id,
                        scheduled_date=target_date,
                        scheduled_time=sched.scheduled_time,
                        status="Missed",
                        notes="Auto-recorded after scheduled window elapsed.",
                    )
                    db.session.add(ev)
                    db.session.flush()
            except IntegrityError:
                ev = MedicationDoseEvent.query.filter_by(
                    schedule_id=sched.id, scheduled_date=target_date
                ).first()
                if ev:
                    status = ev.status

        rx = sched.prescription
        item = {
            "schedule_id": sched.id,
            "prescription_id": rx.id,
            "medicine_name": rx.medicine_name,
            "dosage": rx.dosage,
            "frequency": rx.frequency,
            "scheduled_time": sched.scheduled_time,
            "scheduled_time_12h": format_hhmm_12h(sched.scheduled_time),
            "time_of_day": sched.time_of_day,
            "is_custom_time": sched.is_custom_time,
            "instructions": rx.instructions,
            "doctor_name": rx.doctor.user.full_name,
            "start_date": sched.start_date,
            "end_date": sched.end_date,
            "status": status,
            "event": ev,
            "scheduled_date": target_date,
        }
        bucket = sched.time_of_day if sched.time_of_day in sections else "Morning"
        sections[bucket].append(item)

        stats["total"] += 1
        key = status.lower()
        if key in stats:
            stats[key] += 1

        if target_date == ref_dt.date():
            dose_dt = datetime.combine(target_date, parse_hhmm(sched.scheduled_time), tzinfo=ref_dt.tzinfo)
            if status == "Pending":
                mins_until = int((dose_dt - ref_dt).total_seconds() // 60)
                item["minutes_until"] = mins_until
                upcoming_reminders.append(item)
                if sync_notifications and mins_until <= 120:
                    _create_notification_once(
                        user_id=patient.user_id,
                        category="medication_reminder",
                        title=f"Upcoming Dose: {rx.medicine_name} ({rx.dosage})",
                        message=(
                            f"Scheduled at {format_hhmm_12h(sched.scheduled_time)}. "
                            f"Instructions: {rx.instructions or 'Take as prescribed.'}"
                        ),
                        link_url="/patient/medicine-schedule",
                        dedupe_key=f"med-rem-{sched.id}-{target_date.isoformat()}",
                    )
            elif status == "Missed":
                overdue_reminders.append(item)
                if sync_notifications:
                    _create_notification_once(
                        user_id=patient.user_id,
                        category="missed_dose",
                        title=f"Missed Dose Alert: {rx.medicine_name}",
                        message=(
                            f"Your {format_hhmm_12h(sched.scheduled_time)} dose of {rx.medicine_name} "
                            f"({rx.dosage}) was missed. {MISSED_DOSE_GUIDANCE}"
                        ),
                        link_url="/patient/reminders",
                        dedupe_key=f"med-miss-{sched.id}-{target_date.isoformat()}",
                    )

    if sync_notifications:
        db.session.commit()

    if stats["total"] > 0:
        stats["completion_pct"] = round((stats["taken"] / stats["total"]) * 100)

    return {
        "date": target_date,
        "sections": sections,
        "stats": stats,
        "upcoming_reminders": upcoming_reminders,
        "overdue_reminders": overdue_reminders,
        "missed_guidance": MISSED_DOSE_GUIDANCE,
    }


def get_patient_weekly_schedule(patient, anchor_date: date | None = None, ref_dt: datetime | None = None) -> dict:
    ref_dt = ref_dt or now_local()
    anchor = anchor_date or ref_dt.date()
    monday = anchor - timedelta(days=anchor.weekday())
    days = []
    total_week = 0
    taken_week = 0

    for offset in range(7):
        d = monday + timedelta(days=offset)
        daily = get_patient_daily_schedule(patient, target_date=d, ref_dt=ref_dt, sync_notifications=False)
        all_items = (
            daily["sections"]["Morning"]
            + daily["sections"]["Afternoon"]
            + daily["sections"]["Night"]
        )
        all_items.sort(key=lambda x: x["scheduled_time"])
        total_week += daily["stats"]["total"]
        taken_week += daily["stats"]["taken"]
        days.append(
            {
                "date": d,
                "weekday": d.strftime("%a"),
                "label": d.strftime("%d %b"),
                "is_today": d == ref_dt.date(),
                "doses": all_items,
                "stats": daily["stats"],
            }
        )

    week_pct = round((taken_week / total_week) * 100) if total_week > 0 else 0
    return {
        "week_start": monday,
        "week_end": monday + timedelta(days=6),
        "days": days,
        "total_scheduled": total_week,
        "total_taken": taken_week,
        "completion_pct": week_pct,
    }


def record_dose_event(patient, schedule_id: int, target_date: date, status: str, notes: str = "") -> MedicationDoseEvent:
    if status not in ("Taken", "Skipped"):
        raise ValueError("Invalid dose action. Allowed values: Taken, Skipped.")

    sched = db.session.get(MedicationSchedule, schedule_id)
    if not sched or sched.patient_id != patient.id:
        raise PermissionError("Unauthorized access to medication schedule.")

    if not (sched.start_date <= target_date <= sched.end_date):
        raise ValueError("Selected date is outside this prescription's active schedule.")

    ev = MedicationDoseEvent.query.filter_by(
        schedule_id=sched.id, scheduled_date=target_date
    ).first()
    if ev:
        ev.status = status
        ev.action_at = utcnow()
        ev.notes = notes or f"Marked {status} by patient."
    else:
        ev = MedicationDoseEvent(
            schedule_id=sched.id,
            prescription_id=sched.prescription_id,
            patient_id=patient.id,
            scheduled_date=target_date,
            scheduled_time=sched.scheduled_time,
            status=status,
            action_at=utcnow(),
            notes=notes or f"Marked {status} by patient.",
        )
        db.session.add(ev)

    record_audit(
        f"MEDICATION_DOSE_{status.upper()}",
        "medication_dose_event",
        sched.id,
        f"Patient {patient.patient_uid} marked {sched.prescription.medicine_name} ({sched.scheduled_time} on {target_date}) as {status}.",
    )
    db.session.commit()
    return ev
