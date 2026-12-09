import hashlib
import secrets
from datetime import timedelta

from flask import current_app
from sqlalchemy import update

from app.models import DoctorProfile, Prescription, StepUpGrant, db, utcnow


def purpose_is_allowed(user, purpose: str) -> bool:
    """Only allow a signed-in user to confirm one of the protected actions."""
    parts = purpose.split(":")
    if len(parts) != 3 or parts[1] not in {"approve-doctor", "edit-prescription"}:
        return False
    role, action, raw_id = parts
    if not raw_id.isdigit() or role != user.role:
        return False

    if role == "admin" and action == "approve-doctor":
        doctor = db.session.get(DoctorProfile, int(raw_id))
        return bool(doctor and doctor.approval_status == "pending")
    if role == "admin" and action == "edit-prescription":
        return db.session.get(Prescription, int(raw_id)) is not None
    if role == "doctor" and action == "edit-prescription":
        rx = db.session.get(Prescription, int(raw_id))
        return bool(rx and user.doctor_profile and rx.doctor_id == user.doctor_profile.id)
    return False


def issue_step_up_grant(user_id: int, purpose: str) -> str:
    token = secrets.token_urlsafe(32)
    grant = StepUpGrant(
        user_id=user_id,
        purpose=purpose,
        token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
        expires_at=utcnow() + timedelta(seconds=current_app.config.get("WEBAUTHN_GRANT_TTL_SECONDS", 120)),
    )
    db.session.add(grant)
    db.session.commit()
    return token


def consume_step_up_grant(user_id: int, purpose: str, token: str) -> bool:
    if not token or len(token) > 256:
        return False
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    result = db.session.execute(
        update(StepUpGrant)
        .where(
            StepUpGrant.user_id == user_id,
            StepUpGrant.purpose == purpose,
            StepUpGrant.token_hash == token_hash,
            StepUpGrant.consumed_at.is_(None),
            StepUpGrant.expires_at > utcnow(),
        )
        .values(consumed_at=utcnow())
    )
    return result.rowcount == 1
