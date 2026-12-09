# MediVault – Smart Digital Healthcare Record Management System

MediVault is a full-stack digital healthcare records management platform built with **Python Flask**, **Flask-SQLAlchemy**, **Flask-Login**, **Flask-WTF (CSRF)**, **Werkzeug password hashing**, and **Bootstrap 5**.

## Features

- **Three Role-Based Portals**:
  - **Patient Portal**: Personal dashboard, profile & contact updates, read-only medical history, prescriptions, **Medicine Taking Schedule** (Morning / Afternoon / Night + custom times, weekly calendar, completion %, dose history), **Medicine & Appointment Reminders** (in-app + browser notifications, missed-dose clinical guidance), **Available On-Duty Doctors**, **Shift-Validated Appointment Booking & Rescheduling**, secure report downloads, and **Emergency Assistance** (`tel:` dialing to assigned doctor, on-duty doctors, hospital 24x7 emergency desk, and India `112`).
  - **Doctor Portal**: Dashboard metrics & live duty banner, searchable/sortable/paginated Patient Directory, Patient 360° Details & dose adherence view, Medical Record creation & editing, Prescription creation & editing (with schedule times, start/end dates, and preserved `PrescriptionVersion` history), Medical Report uploads, **Appointment Acceptance/Rejection/Completion**, and **My Duty Schedule & Availability Management**.
  - **Administrator Portal**: Physician credential verification (`Approve` / `Reject`), patient & doctor governance (`Suspend` / `Reactivate`, assign primary doctor), **Doctor Shift & Duty Management** (Morning/Evening/Night/Custom shifts, overlap prevention, Daily/Weekly/Monthly duty rosters, Doctor Leave management), **Appointment Management**, **Medication Management**, **Hospital Emergency Contact Settings**, and searchable **Audit Logs**.
- **Sequential Patient IDs**: Automatic unique IDs (`MV-P0001`, `MV-P0002`, ...) assigned on patient registration.
- **Security Controls**:
  - `Werkzeug` salted password hashing (`scrypt` / `pbkdf2`)
  - Session-based authentication via `Flask-Login` with `HttpOnly` & `SameSite=Lax` cookies
  - CSRF protection across all POST forms (`Flask-WTF`)
  - Strict server-side RBAC decorators and IDOR ownership verification
  - Doctor onboarding gated on Administrator approval
  - Secure file upload validation (extension allowlist & 5 MB size limit)
  - Immutable `AuditLog` entries for logins, approvals, record edits, and file downloads

## Project Structure

```text
MediVault/
├── app/
│   ├── __init__.py
│   ├── models.py
│   ├── auth/
│   ├── patient/
│   ├── doctor/
│   ├── admin/
│   ├── services/
│   ├── templates/
│   └── static/
├── tests/
├── instance/
├── config.py
├── requirements.txt
├── run.py
└── .env.example
```

## Quick Start

```bash
cd MediVault
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Optional: initialize demo data or create first admin via CLI
flask --app run.py create-admin
flask --app run.py seed-demo

# Start server (auto-seeds demo data on first run)
python run.py
```

Open `http://127.0.0.1:5050` in your browser.

### Deploying on Render

This repository includes a Render Blueprint ([render.yaml](render.yaml)), Gunicorn WSGI entrypoint ([wsgi.py](wsgi.py)), and [Procfile](Procfile):

1. Review any synthetic/demo accounts before going online:
   ```bash
   flask --app wsgi.py review-demo-accounts
   ```
2. Push the `MediVault` project to a private GitHub repository (do **not** commit `.env` or `instance/`).
3. In the **Render Dashboard**, click **New + → Blueprint** (or **Web Service**) and connect your repository:
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `gunicorn --workers 2 --threads 4 --timeout 60 --bind 0.0.0.0:$PORT wsgi:app`
   - **Environment Variables**:
     - `FLASK_ENV=production`
     - `SECRET_KEY=<strong random 64-char secret>`
     - `DATABASE_URL=<Render PostgreSQL connection string>`
     - `SESSION_COOKIE_SECURE=true`
     - `TRUST_PROXY_HEADERS=true`
     - `MEDIVAULT_DEMO_MODE=false`
     - `MEDIVAULT_AUTO_SEED=false`
     - `APP_TIMEZONE=Asia/Kolkata`
     - `ADMIN_SETUP_EMAIL=<email for the first administrator>`
     - `ADMIN_SETUP_TOKEN=<random secret of at least 32 characters>`
4. Open the Admin sign-in page. While no administrator exists, it shows **Create the first Admin account**. Enter the configured email, setup token, and a new password (at least 12 characters). The setup page closes automatically after the first administrator is created. Remove `ADMIN_SETUP_EMAIL` and `ADMIN_SETUP_TOKEN` from the Render environment afterward.

   On a paid Render plan, you can instead create the administrator in the Shell:
   ```bash
   flask --app wsgi.py create-admin
   ```
5. *(Optional for uploaded reports)*: On Render's Starter plan, mount a **Persistent Disk** (e.g. `/var/data`) and set `UPLOAD_FOLDER=/var/data/uploads` so uploaded medical reports persist across redeploys.

### Local Demo Mode

Demo quick-fill login buttons and synthetic demo seeding are **disabled by default**. To enable them locally during development/demos:

```bash
FLASK_ENV=development MEDIVAULT_DEMO_MODE=true python run.py
```

## Demo Credentials (Synthetic Data)

| Portal | Email | Password | Notes |
| --- | --- | --- | --- |
| Patient | `liam.patient@medivault.health` | `PatientVault!2026` | `MV-P0001` |
| Patient | `sophia.patient@medivault.health` | `PatientVault!2026` | `MV-P0002` |
| Doctor (Approved) | `dr.chen@medivault.health` | `DoctorVault!2026` | Cardiology |
| Doctor (Pending) | `dr.pending@medivault.health` | `DoctorVault!2026` | Blocked until Admin approves |
| Administrator | `admin@medivault.health` | `AdminVault!2026` | Full governance & audit |

## Running Tests

```bash
.venv/bin/pytest -v
```
