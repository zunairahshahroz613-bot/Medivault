import os
import uuid
from functools import wraps
from flask import abort, current_app, flash, redirect, url_for
from flask_login import current_user, logout_user
from werkzeug.utils import secure_filename


def role_required(*roles):
    """Server-side RBAC decorator verifying active user session and allowed role."""
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                return redirect(url_for("auth.login"))
            if current_user.account_status == "suspended":
                logout_user()
                flash("Your account has been suspended. Contact an administrator.", "danger")
                return redirect(url_for("auth.login"))
            if current_user.account_status == "rejected":
                logout_user()
                flash("Your registration request was not approved.", "danger")
                return redirect(url_for("auth.login"))
            if current_user.role not in roles:
                abort(403)
            if current_user.role == "doctor":
                profile = current_user.doctor_profile
                if (
                    not profile
                    or profile.approval_status != "approved"
                    or current_user.account_status != "active"
                ):
                    return redirect(url_for("auth.pending_approval"))
            if current_user.role == "patient" and not current_user.patient_profile:
                abort(403)
            return view_func(*args, **kwargs)

        return wrapped

    return decorator


def allowed_report_file(filename: str) -> bool:
    if not filename or "." not in filename:
        return False
    ext = filename.rsplit(".", 1)[1].lower()
    return ext in current_app.config.get("ALLOWED_REPORT_EXTENSIONS", {"pdf", "png", "jpg", "jpeg", "txt"})


def _verify_file_signature(file_path: str, ext: str) -> bool:
    """Inspect magic bytes / encoding so disguised binaries cannot be uploaded under safe extensions."""
    with open(file_path, "rb") as fh:
        head = fh.read(4096)
    if not head:
        return False
    if ext == "pdf":
        return head.startswith(b"%PDF-")
    if ext == "png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in ("jpg", "jpeg"):
        return head.startswith(b"\xff\xd8\xff")
    if ext == "txt":
        if b"\x00" in head:
            return False
        try:
            with open(file_path, "r", encoding="utf-8") as tfh:
                tfh.read(65536)
            return True
        except UnicodeDecodeError:
            return False
    return False


def save_report_file(file_storage) -> tuple[str, str, str, int]:
    """Validate extension, magic bytes, and non-zero size before saving outside static folder."""
    original = secure_filename(file_storage.filename or "")
    if not original or not allowed_report_file(original):
        raise ValueError("Invalid file type. Allowed formats: PDF, PNG, JPG, JPEG, TXT.")

    upload_dir = current_app.config["UPLOAD_FOLDER"]
    os.makedirs(upload_dir, exist_ok=True)

    ext = original.rsplit(".", 1)[1].lower()
    stored_name = f"{uuid.uuid4().hex}.{ext}"
    dest_path = os.path.join(upload_dir, stored_name)
    file_storage.save(dest_path)

    file_size = os.path.getsize(dest_path)
    if file_size == 0:
        os.remove(dest_path)
        raise ValueError("Uploaded file is empty.")

    if not _verify_file_signature(dest_path, ext):
        os.remove(dest_path)
        raise ValueError(f"Uploaded file content does not match declared .{ext} format.")

    mime_map = {
        "pdf": "application/pdf",
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "txt": "text/plain",
    }
    return original, stored_name, mime_map.get(ext, "application/octet-stream"), file_size
