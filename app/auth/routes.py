import hashlib
import hmac
import re
import secrets
import time
from datetime import timedelta

from flask import abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from app import limiter
from app.auth import auth_bp
from app.auth.forms import (
    AdminSetupForm,
    ForgotPasswordForm,
    LoginForm,
    RegisterForm,
    ResetPasswordForm,
)
from app.models import (
    DoctorProfile,
    PasswordResetToken,
    PatientProfile,
    User,
    UserPasskey,
    db,
    utcnow,
)
from app.services.audit import record_audit
from app.services.patient_id import generate_next_patient_uid
from app.services.step_up import issue_step_up_grant, purpose_is_allowed
from webauthn import (
    base64url_to_bytes,
    generate_authentication_options,
    generate_registration_options,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import bytes_to_base64url, options_to_json
from webauthn.helpers.structs import (
    AuthenticatorAttachment,
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    UserVerificationRequirement,
)

PORTAL_META = {
    "patient": {
        "title": "Patient Sign In",
        "subtitle": "View your records, medicines, and appointments.",
        "badge": "Patient Portal",
        "accent": "primary",
    },
    "doctor": {
        "title": "Doctor Sign In",
        "subtitle": "Manage consultations, prescriptions, and schedules.",
        "badge": "Doctor Portal",
        "accent": "teal",
    },
    "admin": {
        "title": "Admin Sign In",
        "subtitle": "Manage hospital staff, shifts, and account approvals.",
        "badge": "Admin Portal",
        "accent": "navy",
    },
}


DEMO_QUICKFILL_SPEC = {
    "patient": [
        ("liam.patient@medivault.health", "PatientVault!2026"),
        ("sophia.patient@medivault.health", "PatientVault!2026"),
    ],
    "doctor": [
        ("dr.chen@medivault.health", "DoctorVault!2026"),
        ("dr.pending@medivault.health", "DoctorVault!2026"),
    ],
    "admin": [
        ("admin@medivault.health", "AdminVault!2026"),
    ],
}


def _get_demo_quickfill_accounts(portal: str) -> list[dict]:
    if not current_app.config.get("DEMO_MODE", False):
        return []
    out = []
    for email, password in DEMO_QUICKFILL_SPEC.get(portal, []):
        u = User.query.filter_by(email=email).first()
        if not u or u.account_status == "suspended":
            continue
        if portal == "patient" and u.patient_profile:
            label = f"{u.full_name} ({u.patient_profile.patient_uid})"
            style = "outline-secondary"
        elif portal == "doctor" and u.doctor_profile:
            st = u.doctor_profile.approval_status.title()
            label = f"{u.full_name} ({st})"
            style = "outline-warning" if st == "Pending" else "outline-secondary"
        else:
            label = f"{u.full_name} (Admin)"
            style = "outline-secondary"
        out.append({"email": email, "password": password, "label": label, "style": style})
    return out


def _render_login(form, portal: str):
    return render_template(
        "auth/login.html",
        form=form,
        portal=portal,
        meta=PORTAL_META[portal],
        demo_accounts=_get_demo_quickfill_accounts(portal),
        admin_setup_available=(portal == "admin" and _admin_setup_is_available()),
    )


def _admin_setup_is_available() -> bool:
    """Expose Admin signup only while the operator-provisioned invite code is set."""
    return bool(current_app.config.get("ADMIN_SETUP_TOKEN"))


def redirect_for_user(user: User):
    if user.role == "patient":
        return redirect(url_for("patient.dashboard"))
    if user.role == "doctor":
        if user.doctor_profile and user.doctor_profile.approval_status == "approved" and user.account_status == "active":
            return redirect(url_for("doctor.dashboard"))
        return redirect(url_for("auth.pending_approval"))
    if user.role == "admin":
        return redirect(url_for("admin.dashboard"))
    return redirect(url_for("auth.login"))


def _webauthn_origin_and_rp_id():
    origin = current_app.config.get("WEBAUTHN_ORIGIN") or request.host_url.rstrip("/")
    rp_id = current_app.config.get("WEBAUTHN_RP_ID") or request.host.split(":", 1)[0]
    return origin, rp_id


def _pending_webauthn(flow: str):
    pending = session.pop("_webauthn_pending", None)
    if (
        not pending
        or pending.get("flow") != flow
        or pending.get("user_id") != current_user.id
        or pending.get("expires_at", 0) < int(time.time())
    ):
        return None
    return pending


def _normalize_biometric_method(raw_method) -> tuple[str, str]:
    if raw_method == "face_id":
        return "face_id", "Face ID"
    return "fingerprint", "Fingerprint"


def _order_passkeys_for_method(passkeys: list[UserPasskey], method: str) -> list[UserPasskey]:
    preferred = [p for p in passkeys if (p.auth_method or "fingerprint") == method]
    fallback = [p for p in passkeys if (p.auth_method or "fingerprint") != method]
    return preferred + fallback


def _phones_match(stored: str, supplied: str) -> bool:
    d_stored = re.sub(r"\D", "", stored or "")
    d_supplied = re.sub(r"\D", "", supplied or "")
    if len(d_supplied) < 7 or not d_stored:
        return False
    if d_stored == d_supplied:
        return True
    if len(d_stored) >= 10 and len(d_supplied) >= 10 and d_stored[-10:] == d_supplied[-10:]:
        return True
    return False


def _issue_password_reset_token(user: User) -> str:
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    # Invalidate older unused tokens for this user
    PasswordResetToken.query.filter_by(user_id=user.id, used_at=None).update({"used_at": utcnow()})
    row = PasswordResetToken(
        user_id=user.id,
        token_hash=token_hash,
        expires_at=utcnow() + timedelta(minutes=15),
    )
    db.session.add(row)
    db.session.commit()
    return raw_token


def _user_can_manage_security() -> bool:
    if current_user.role in ("admin", "patient"):
        return current_user.account_status == "active"
    if current_user.role == "doctor":
        return bool(
            current_user.account_status == "active"
            and current_user.doctor_profile
            and current_user.doctor_profile.approval_status == "approved"
        )
    return False


@auth_bp.route("/security", methods=["GET"])
@login_required
def security_settings():
    if current_user.role == "doctor" and not _user_can_manage_security():
        return redirect(url_for("auth.pending_approval"))
    if not _user_can_manage_security():
        abort(403)
    passkeys = (
        UserPasskey.query.filter_by(user_id=current_user.id)
        .order_by(UserPasskey.created_at.asc())
        .all()
    )
    face_id_count = sum(1 for p in passkeys if p.auth_method == "face_id")
    fingerprint_count = sum(1 for p in passkeys if p.auth_method != "face_id")
    return render_template(
        "auth/security.html",
        passkeys=passkeys,
        face_id_count=face_id_count,
        fingerprint_count=fingerprint_count,
    )


@auth_bp.route("/passkeys/register/options", methods=["POST"])
@login_required
@limiter.limit("10 per hour")
def passkey_registration_options():
    if not _user_can_manage_security():
        abort(403)
    payload = request.get_json(silent=True) or {}
    password = payload.get("password", "")
    auth_method, method_label = _normalize_biometric_method(payload.get("method"))
    if not isinstance(password, str) or not current_user.check_password(password):
        return jsonify(error=f"Enter your current password to set up {method_label}."), 403

    origin, rp_id = _webauthn_origin_and_rp_id()
    existing = UserPasskey.query.filter_by(user_id=current_user.id).all()
    options = generate_registration_options(
        rp_id=rp_id,
        rp_name="MediVault",
        user_id=str(current_user.id).encode("utf-8"),
        user_name=current_user.email,
        user_display_name=current_user.full_name,
        authenticator_selection=AuthenticatorSelectionCriteria(
            authenticator_attachment=AuthenticatorAttachment.PLATFORM,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(item.credential_id))
            for item in existing
        ],
    )
    session["_webauthn_pending"] = {
        "flow": "register",
        "user_id": current_user.id,
        "auth_method": auth_method,
        "challenge": bytes_to_base64url(options.challenge),
        "expires_at": int(time.time()) + 120,
        "origin": origin,
        "rp_id": rp_id,
    }
    return current_app.response_class(options_to_json(options), mimetype="application/json")


@auth_bp.route("/passkeys/register/verify", methods=["POST"])
@login_required
@limiter.limit("10 per hour")
def passkey_registration_verify():
    if not _user_can_manage_security():
        abort(403)
    pending = _pending_webauthn("register")
    credential = request.get_json(silent=True)
    if not pending or not isinstance(credential, dict):
        return jsonify(error="Biometric setup expired. Start again."), 400
    auth_method, method_label = _normalize_biometric_method(pending.get("auth_method"))
    try:
        verification = verify_registration_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(pending["challenge"]),
            expected_origin=pending["origin"],
            expected_rp_id=pending["rp_id"],
            require_user_verification=True,
        )
        credential_id = bytes_to_base64url(verification.credential_id)
        if UserPasskey.query.filter_by(credential_id=credential_id).first():
            return jsonify(error="This device biometric passkey is already registered."), 409
        passkey = UserPasskey(
            user_id=current_user.id,
            credential_id=credential_id,
            credential_public_key=bytes_to_base64url(verification.credential_public_key),
            sign_count=verification.sign_count,
            auth_method=auth_method,
            label=method_label,
        )
        db.session.add(passkey)
        record_audit(
            "PASSKEY_REGISTERED",
            "user",
            current_user.id,
            f"User registered {method_label} verification on this device.",
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Passkey registration verification failed")
        return jsonify(error=f"The device could not register {method_label}. Try again on a supported device and browser."), 400
    return jsonify(ok=True, method=auth_method, label=method_label)


@auth_bp.route("/passkeys/step-up/options", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def passkey_step_up_options():
    payload = request.get_json(silent=True) or {}
    purpose = payload.get("purpose", "")
    auth_method, method_label = _normalize_biometric_method(payload.get("method"))
    if not isinstance(purpose, str) or len(purpose) > 120 or not purpose_is_allowed(current_user, purpose):
        abort(403)
    passkeys = UserPasskey.query.filter_by(user_id=current_user.id).all()
    if not passkeys:
        return jsonify(error="Set up Face ID or Fingerprint in Security Settings before continuing."), 409
    ordered = _order_passkeys_for_method(passkeys, auth_method)
    origin, rp_id = _webauthn_origin_and_rp_id()
    options = generate_authentication_options(
        rp_id=rp_id,
        allow_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(item.credential_id))
            for item in ordered
        ],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    session["_webauthn_pending"] = {
        "flow": "step-up",
        "user_id": current_user.id,
        "method": auth_method,
        "method_label": method_label,
        "challenge": bytes_to_base64url(options.challenge),
        "purpose": purpose,
        "expires_at": int(time.time()) + 120,
        "origin": origin,
        "rp_id": rp_id,
    }
    return current_app.response_class(options_to_json(options), mimetype="application/json")


@auth_bp.route("/passkeys/step-up/verify", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def passkey_step_up_verify():
    pending = _pending_webauthn("step-up")
    credential = request.get_json(silent=True)
    if not pending or not isinstance(credential, dict):
        return jsonify(error="Biometric confirmation expired. Try again."), 400
    purpose = pending.get("purpose", "")
    method_label = pending.get("method_label", "Biometric")
    if not purpose_is_allowed(current_user, purpose):
        abort(403)
    credential_id = credential.get("id")
    passkey = UserPasskey.query.filter_by(
        user_id=current_user.id, credential_id=credential_id
    ).first()
    if not passkey:
        return jsonify(error="This device is not registered for your account."), 403
    try:
        verification = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(pending["challenge"]),
            expected_origin=pending["origin"],
            expected_rp_id=pending["rp_id"],
            credential_public_key=base64url_to_bytes(passkey.credential_public_key),
            credential_current_sign_count=passkey.sign_count,
            require_user_verification=True,
        )
        passkey.sign_count = verification.new_sign_count
        record_audit(
            "PASSKEY_STEP_UP_CONFIRMED",
            "security_action",
            current_user.id,
            f"{method_label} verification succeeded for {purpose}.",
        )
        token = issue_step_up_grant(current_user.id, purpose)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Passkey step-up verification failed")
        return jsonify(error="Biometric confirmation could not be verified. Nothing was changed."), 400
    return jsonify(ok=True, grant=token)


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
@auth_bp.route("/forgot-password/<portal>", methods=["GET", "POST"])
@limiter.limit("6 per 15 minutes", exempt_when=lambda: request.method != "POST")
def forgot_password(portal: str = "patient"):
    if portal not in PORTAL_META:
        portal = "patient"
    if current_user.is_authenticated:
        return redirect_for_user(current_user)

    form = ForgotPasswordForm()
    recovery_demo_mode = current_app.config.get("ENV_MODE") != "production"
    demo_admin_hint = bool(
        portal == "admin"
        and current_app.config.get("DEMO_MODE", False)
        and not current_app.config.get("ADMIN_SETUP_TOKEN")
    )

    # Knowledge-based answers such as a patient ID + phone number or a doctor's
    # registration details are not strong enough to reset real health accounts.
    # Keep that shortcut available only in local/demo environments; production
    # recovery must use a previously registered WebAuthn passkey.
    if request.method == "POST" and not recovery_demo_mode:
        flash(
            "For account safety, production password recovery requires a passkey already registered to your account. "
            "If you do not have one, contact your system administrator through a trusted channel.",
            "warning",
        )
        return render_template(
            "auth/forgot_password.html",
            form=form,
            portal=portal,
            meta=PORTAL_META[portal],
            demo_admin_hint=demo_admin_hint,
            recovery_demo_mode=False,
        )

    if form.validate_on_submit():
        email = form.email.data.strip().lower()
        user = User.query.filter_by(email=email, role=portal).first()
        verified = False

        if user and user.account_status not in ("suspended", "rejected"):
            if portal == "patient" and user.patient_profile:
                uid_input = (form.patient_uid.data or "").strip().upper()
                phone_input = (form.phone.data or "").strip()
                if (
                    uid_input
                    and uid_input == user.patient_profile.patient_uid.upper()
                    and _phones_match(user.patient_profile.phone, phone_input)
                ):
                    verified = True
            elif portal == "doctor" and user.doctor_profile and user.doctor_profile.approval_status != "rejected":
                reg_input = (form.medical_reg_number.data or "").strip().upper()
                spec_input = (form.specialization.data or "").strip().lower()
                if (
                    reg_input
                    and spec_input
                    and reg_input == user.doctor_profile.medical_reg_number.upper()
                    and spec_input == user.doctor_profile.specialization.strip().lower()
                ):
                    verified = True
            elif portal == "admin":
                supplied_code = (form.recovery_code.data or "").strip()
                configured_token = current_app.config.get("ADMIN_SETUP_TOKEN") or ""
                if configured_token and supplied_code and hmac.compare_digest(supplied_code, configured_token):
                    verified = True
                elif (
                    not configured_token
                    and current_app.config.get("DEMO_MODE", False)
                    and supplied_code
                    and hmac.compare_digest(supplied_code, "DEMO-ADMIN-RECOVERY")
                ):
                    verified = True

        if not verified:
            record_audit(
                "PASSWORD_RESET_FAILED",
                "user",
                email,
                f"Failed password recovery verification on {portal} portal.",
                commit=True,
            )
            flash("We could not verify those account recovery details. Check your entries and try again.", "danger")
            return render_template(
                "auth/forgot_password.html",
                form=form,
                portal=portal,
                meta=PORTAL_META[portal],
                demo_admin_hint=demo_admin_hint,
                recovery_demo_mode=recovery_demo_mode,
            )

        raw_token = _issue_password_reset_token(user)
        record_audit(
            "PASSWORD_RESET_VERIFIED",
            "user",
            user.id,
            f"Identity verified for password reset on {portal} portal.",
            actor=user,
            commit=True,
        )
        return redirect(url_for("auth.reset_password", token=raw_token, portal=portal))

    return render_template(
        "auth/forgot_password.html",
        form=form,
        portal=portal,
        meta=PORTAL_META[portal],
        demo_admin_hint=demo_admin_hint,
        recovery_demo_mode=recovery_demo_mode,
    )


@auth_bp.route("/passkeys/recovery/options", methods=["POST"])
@limiter.limit("10 per 15 minutes")
def passkey_recovery_options():
    payload = request.get_json(silent=True) or {}
    email = (payload.get("email") or "").strip().lower()
    portal = payload.get("portal") if payload.get("portal") in PORTAL_META else "patient"
    auth_method, method_label = _normalize_biometric_method(payload.get("method"))
    if not email:
        return jsonify(error="Enter your registered email address first."), 400

    user = User.query.filter_by(email=email, role=portal).first()
    if not user or user.account_status in ("suspended", "rejected"):
        return jsonify(error=f"No {method_label} passkey is available for that {portal} account. Use the verification form above."), 404

    passkeys = UserPasskey.query.filter_by(user_id=user.id).all()
    if not passkeys:
        return jsonify(error=f"No Face ID or Fingerprint passkey is set up on this account yet. Use the verification form above."), 404

    ordered = _order_passkeys_for_method(passkeys, auth_method)
    origin, rp_id = _webauthn_origin_and_rp_id()
    options = generate_authentication_options(
        rp_id=rp_id,
        allow_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(item.credential_id))
            for item in ordered
        ],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    session["_webauthn_recovery"] = {
        "user_id": user.id,
        "portal": portal,
        "method_label": method_label,
        "challenge": bytes_to_base64url(options.challenge),
        "expires_at": int(time.time()) + 120,
        "origin": origin,
        "rp_id": rp_id,
    }
    return current_app.response_class(options_to_json(options), mimetype="application/json")


@auth_bp.route("/passkeys/recovery/verify", methods=["POST"])
@limiter.limit("10 per 15 minutes")
def passkey_recovery_verify():
    pending = session.pop("_webauthn_recovery", None)
    credential = request.get_json(silent=True)
    if not pending or not isinstance(credential, dict) or pending.get("expires_at", 0) < int(time.time()):
        return jsonify(error="Biometric verification expired. Try again."), 400

    user = db.session.get(User, int(pending["user_id"]))
    if not user or user.account_status in ("suspended", "rejected"):
        return jsonify(error="Account recovery could not be completed."), 403

    passkey = UserPasskey.query.filter_by(
        user_id=user.id, credential_id=credential.get("id")
    ).first()
    if not passkey:
        return jsonify(error="This device passkey does not match the account."), 403

    method_label = pending.get("method_label", "Biometric")
    portal = pending.get("portal", user.role)
    try:
        verification = verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(pending["challenge"]),
            expected_origin=pending["origin"],
            expected_rp_id=pending["rp_id"],
            credential_public_key=base64url_to_bytes(passkey.credential_public_key),
            credential_current_sign_count=passkey.sign_count,
            require_user_verification=True,
        )
        passkey.sign_count = verification.new_sign_count
        raw_token = _issue_password_reset_token(user)
        record_audit(
            "PASSWORD_RESET_BIOMETRIC_VERIFIED",
            "user",
            user.id,
            f"{method_label} verification succeeded for password recovery.",
            actor=user,
            commit=True,
        )
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Biometric password recovery verification failed")
        return jsonify(error=f"{method_label} verification could not be completed."), 400

    return jsonify(ok=True, reset_url=url_for("auth.reset_password", token=raw_token, portal=portal))


@auth_bp.route("/reset-password/<token>", methods=["GET", "POST"])
@limiter.limit("10 per 15 minutes", exempt_when=lambda: request.method != "POST")
def reset_password(token: str):
    if current_user.is_authenticated:
        return redirect_for_user(current_user)

    portal = request.args.get("portal", "patient")
    if portal not in PORTAL_META:
        portal = "patient"

    token_hash = hashlib.sha256((token or "").encode("utf-8")).hexdigest()
    reset_row = PasswordResetToken.query.filter_by(token_hash=token_hash).first()
    if not reset_row or reset_row.used_at is not None or reset_row.expires_at <= utcnow():
        flash("That password reset session has expired or was already used. Verify your account again.", "warning")
        return redirect(url_for("auth.forgot_password", portal=portal))

    user = db.session.get(User, reset_row.user_id)
    if not user or user.account_status in ("suspended", "rejected"):
        flash("Password reset is unavailable for this account.", "danger")
        return redirect(url_for("auth.login", portal=portal))

    form = ResetPasswordForm()
    if form.validate_on_submit():
        user.set_password(form.password.data)
        reset_row.used_at = utcnow()
        record_audit(
            "PASSWORD_RESET_COMPLETED",
            "user",
            user.id,
            f"Password reset completed for {user.role} account.",
            actor=user,
            commit=True,
        )
        flash("Your password has been updated. Sign in with your new password.", "success")
        return redirect(url_for("auth.login", portal=user.role))

    return render_template(
        "auth/reset_password.html",
        form=form,
        token=token,
        portal=user.role,
        user_email=user.email,
    )


@auth_bp.route("/login", methods=["GET", "POST"])
@auth_bp.route("/login/<portal>", methods=["GET", "POST"])
@limiter.limit("10 per minute", exempt_when=lambda: request.method != "POST")
def login(portal: str = "patient"):
    if portal not in PORTAL_META:
        portal = "patient"

    if current_user.is_authenticated:
        return redirect_for_user(current_user)

    form = LoginForm()
    if form.validate_on_submit():
        email = form.email.data.strip().lower()
        user = User.query.filter_by(email=email).first()

        if not user or not user.check_password(form.password.data):
            record_audit(
                "LOGIN_FAILED",
                "session",
                email,
                f"Invalid credentials on {portal} portal.",
                commit=True,
            )
            flash("Invalid email address or password.", "danger")
            return _render_login(form, portal)

        if user.account_status == "suspended":
            record_audit(
                "LOGIN_BLOCKED_SUSPENDED",
                "user",
                user.id,
                "Suspended account attempted login.",
                actor=user,
                commit=True,
            )
            flash("This account has been suspended by an administrator.", "danger")
            return _render_login(form, portal)

        if user.account_status == "rejected" or (
            user.role == "doctor" and user.doctor_profile and user.doctor_profile.approval_status == "rejected"
        ):
            record_audit(
                "LOGIN_BLOCKED_REJECTED",
                "user",
                user.id,
                "Rejected doctor account attempted login.",
                actor=user,
                commit=True,
            )
            flash("Your doctor registration was not approved. Please contact administration.", "danger")
            return _render_login(form, portal)

        if user.role != portal:
            flash(
                f"This account belongs to the {user.role.title()} portal. Switched to the {user.role.title()} sign-in view.",
                "warning",
            )
            return redirect(url_for("auth.login", portal=user.role))

        login_user(user)
        record_audit(
            "LOGIN_SUCCESS",
            "session",
            user.id,
            f"Signed in via {portal} portal.",
            actor=user,
            commit=True,
        )

        if user.role == "doctor" and (
            not user.doctor_profile or user.doctor_profile.approval_status != "approved"
        ):
            return redirect(url_for("auth.pending_approval"))

        flash(f"Welcome back, {user.full_name}.", "success")
        return redirect_for_user(user)

    return _render_login(form, portal)


@auth_bp.route("/admin-setup", methods=["GET", "POST"])
@limiter.limit("10 per hour", exempt_when=lambda: request.method != "POST")
def admin_setup():
    """Create an Admin account using an operator-provisioned invitation code."""
    if current_user.is_authenticated:
        return redirect_for_user(current_user)

    if not _admin_setup_is_available():
        abort(404)

    form = AdminSetupForm()
    if form.validate_on_submit():
        setup_token = current_app.config["ADMIN_SETUP_TOKEN"]
        supplied_email = form.email.data.strip().lower()

        if not hmac.compare_digest(form.setup_code.data, setup_token):
            flash("The setup details could not be verified.", "danger")
            return render_template("auth/admin_setup.html", form=form)

        if User.query.filter_by(email=supplied_email).first():
            flash("An account with that email already exists. Use a different email address.", "danger")
            return render_template("auth/admin_setup.html", form=form)

        try:
            admin = User(
                full_name=form.full_name.data.strip(),
                email=supplied_email,
                role="admin",
                account_status="active",
            )
            admin.set_password(form.password.data)
            db.session.add(admin)
            db.session.flush()
            record_audit(
                "ADMIN_CREATED",
                "user",
                admin.id,
                "Administrator account created using the protected signup invitation code.",
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
            flash("Admin account could not be created. Check the details and try again.", "danger")
            return render_template("auth/admin_setup.html", form=form)

        flash("Admin account created. Sign in to the Admin portal.", "success")
        return redirect(url_for("auth.login", portal="admin"))

    return render_template("auth/admin_setup.html", form=form)


@auth_bp.route("/register", methods=["GET", "POST"])
@limiter.limit("6 per minute", exempt_when=lambda: request.method != "POST")
def register():
    if current_user.is_authenticated:
        return redirect_for_user(current_user)

    form = RegisterForm()
    if form.validate_on_submit():
        # Strictly reject any attempt to supply 'admin' or arbitrary role
        account_type = form.account_type.data
        if account_type not in ("patient", "doctor"):
            flash("Invalid account type selected.", "danger")
            return render_template("auth/register.html", form=form)

        email = form.email.data.strip().lower()
        if User.query.filter_by(email=email).first():
            flash("An account with that email address already exists.", "danger")
            return render_template("auth/register.html", form=form)

        if account_type == "patient":
            if not (form.phone.data or "").strip():
                flash("Contact number is required for patient registration.", "danger")
                return render_template("auth/register.html", form=form)

            try:
                user = User(
                    full_name=form.full_name.data.strip(),
                    email=email,
                    role="patient",
                    account_status="active",
                )
                user.set_password(form.password.data)
                db.session.add(user)
                db.session.flush()

                patient_uid = generate_next_patient_uid()
                profile = PatientProfile(
                    user_id=user.id,
                    patient_uid=patient_uid,
                    date_of_birth=form.date_of_birth.data,
                    gender=form.gender.data or "Prefer not to say",
                    blood_group=form.blood_group.data or "Unknown",
                    phone=form.phone.data.strip(),
                    address=(form.address.data or "").strip(),
                    emergency_contact=(form.emergency_contact.data or "").strip(),
                    allergies=(form.allergies.data or "").strip() or "None recorded",
                )
                db.session.add(profile)
                db.session.flush()
                record_audit(
                    "PATIENT_REGISTERED",
                    "patient_profile",
                    profile.id,
                    f"Self-registered patient {patient_uid} ({email}).",
                    actor=user,
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
                flash("Could not complete registration. Please verify your entries and try again.", "danger")
                return render_template("auth/register.html", form=form)

            login_user(user)
            flash(
                f"Registration successful! Your unique Patient ID is {patient_uid}.",
                "success",
            )
            return redirect(url_for("patient.dashboard"))

        # Doctor registration -> always PENDING admin approval
        med_reg = (form.medical_reg_number.data or "").strip().upper()
        qual = (form.qualification.data or "").strip()
        spec = (form.specialization.data or "").strip()
        if not med_reg or not qual or not spec:
            flash(
                "Medical registration number, qualification, and specialization are required for doctor registration.",
                "danger",
            )
            return render_template("auth/register.html", form=form)

        if DoctorProfile.query.filter_by(medical_reg_number=med_reg).first():
            flash("That Medical Registration Number is already registered.", "danger")
            return render_template("auth/register.html", form=form)

        try:
            user = User(
                full_name=form.full_name.data.strip(),
                email=email,
                role="doctor",
                account_status="pending",
            )
            user.set_password(form.password.data)
            db.session.add(user)
            db.session.flush()

            doc_profile = DoctorProfile(
                user_id=user.id,
                medical_reg_number=med_reg,
                qualification=qual,
                specialization=spec,
                department=spec,
                hospital_affiliation=(form.hospital_affiliation.data or "").strip()
                or "MediVault General Hospital",
                phone=(form.phone.data or "").strip(),
                approval_status="pending",
            )
            db.session.add(doc_profile)
            db.session.flush()
            record_audit(
                "DOCTOR_REGISTERED_PENDING",
                "doctor_profile",
                doc_profile.id,
                f"Doctor registration submitted ({med_reg}, {spec}) awaiting admin approval.",
                actor=user,
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
            flash("Could not submit doctor registration. Please verify your entries.", "danger")
            return render_template("auth/register.html", form=form)

        flash(
            "Doctor account submitted! Your account is PENDING administrator approval before clinical access is granted.",
            "info",
        )
        return redirect(url_for("auth.login", portal="doctor"))

    return render_template("auth/register.html", form=form)


@auth_bp.route("/pending-approval")
@login_required
def pending_approval():
    if current_user.role != "doctor":
        return redirect_for_user(current_user)
    if (
        current_user.doctor_profile
        and current_user.doctor_profile.approval_status == "approved"
        and current_user.account_status == "active"
    ):
        return redirect(url_for("doctor.dashboard"))
    return render_template("auth/pending_approval.html", doctor=current_user.doctor_profile)


@auth_bp.route("/logout", methods=["POST"])
@login_required
def logout():
    record_audit(
        "LOGOUT",
        "session",
        current_user.id,
        "User signed out.",
        actor=current_user,
        commit=True,
    )
    logout_user()
    flash("You have been signed out securely.", "info")
    return redirect(url_for("auth.login"))
