import hmac
import time

from flask import abort, current_app, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from app import limiter
from app.auth import auth_bp
from app.auth.forms import AdminSetupForm, LoginForm, RegisterForm
from app.models import DoctorProfile, PatientProfile, User, UserPasskey, db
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
        "title": "Patient Portal Sign In",
        "subtitle": "Access your personal health records, prescriptions, reports, and appointments.",
        "badge": "Patient Access",
        "accent": "primary",
    },
    "doctor": {
        "title": "Doctor Portal Sign In",
        "subtitle": "Approved physicians can manage patient consultations, prescriptions, and reports.",
        "badge": "Clinician Access",
        "accent": "teal",
    },
    "admin": {
        "title": "Administrator Portal Sign In",
        "subtitle": "Verify physician credentials, manage user accounts, and review system audit trails.",
        "badge": "HIM Security",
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


@auth_bp.route("/security", methods=["GET"])
@login_required
def security_settings():
    if current_user.role not in ("admin", "doctor"):
        abort(403)
    passkeys = UserPasskey.query.filter_by(user_id=current_user.id).order_by(UserPasskey.created_at.asc()).all()
    return render_template("auth/security.html", passkeys=passkeys)


@auth_bp.route("/passkeys/register/options", methods=["POST"])
@login_required
@limiter.limit("10 per hour")
def passkey_registration_options():
    if current_user.role not in ("admin", "doctor"):
        abort(403)
    payload = request.get_json(silent=True) or {}
    password = payload.get("password", "")
    if not isinstance(password, str) or not current_user.check_password(password):
        return jsonify(error="Enter your current password to set up a passkey."), 403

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
    if current_user.role not in ("admin", "doctor"):
        abort(403)
    pending = _pending_webauthn("register")
    credential = request.get_json(silent=True)
    if not pending or not isinstance(credential, dict):
        return jsonify(error="Passkey setup expired. Start again."), 400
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
            return jsonify(error="This passkey is already registered."), 409
        passkey = UserPasskey(
            user_id=current_user.id,
            credential_id=credential_id,
            credential_public_key=bytes_to_base64url(verification.credential_public_key),
            sign_count=verification.sign_count,
        )
        db.session.add(passkey)
        record_audit(
            "PASSKEY_REGISTERED",
            "user",
            current_user.id,
            "User registered a platform passkey for sensitive action confirmation.",
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Passkey registration verification failed")
        return jsonify(error="The device could not register this passkey. Try again on a supported device and browser."), 400
    return jsonify(ok=True)


@auth_bp.route("/passkeys/step-up/options", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def passkey_step_up_options():
    payload = request.get_json(silent=True) or {}
    purpose = payload.get("purpose", "")
    if not isinstance(purpose, str) or len(purpose) > 120 or not purpose_is_allowed(current_user, purpose):
        abort(403)
    passkeys = UserPasskey.query.filter_by(user_id=current_user.id).all()
    if not passkeys:
        return jsonify(error="Set up a passkey in Security Settings before continuing."), 409
    origin, rp_id = _webauthn_origin_and_rp_id()
    options = generate_authentication_options(
        rp_id=rp_id,
        allow_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(item.credential_id))
            for item in passkeys
        ],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    session["_webauthn_pending"] = {
        "flow": "step-up",
        "user_id": current_user.id,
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
            f"Passkey user verification succeeded for {purpose}.",
        )
        token = issue_step_up_grant(current_user.id, purpose)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Passkey step-up verification failed")
        return jsonify(error="Biometric confirmation could not be verified. Nothing was changed."), 400
    return jsonify(ok=True, grant=token)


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
