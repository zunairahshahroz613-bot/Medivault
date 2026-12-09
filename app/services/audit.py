from flask import has_request_context, request
from flask_login import current_user
from app.models import AuditLog, db


def record_audit(
    action: str,
    target_type: str,
    target_id: str | int = "",
    details: str = "",
    actor=None,
    commit: bool = False,
) -> AuditLog:
    user = actor
    if user is None and has_request_context() and getattr(current_user, "is_authenticated", False):
        user = current_user

    ip_addr = request.remote_addr if has_request_context() else "127.0.0.1"
    entry = AuditLog(
        actor_user_id=user.id if user else None,
        actor_email=user.email if user else "anonymous",
        actor_role=user.role if user else "guest",
        action=action,
        target_type=target_type,
        target_id=str(target_id) if target_id is not None else "",
        details=details,
        ip_address=ip_addr or "127.0.0.1",
    )
    db.session.add(entry)
    if commit:
        db.session.commit()
    return entry
