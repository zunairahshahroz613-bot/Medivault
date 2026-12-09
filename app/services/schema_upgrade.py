from sqlalchemy import inspect, text
from app.models import db


COLUMN_MIGRATIONS = {
    "patient_profiles": [
        ("assigned_doctor_id", "INTEGER"),
    ],
    "doctor_profiles": [
        ("department", " VARCHAR(120) NOT NULL DEFAULT 'General Medicine'"),
    ],
    "prescriptions": [
        ("administration_times", "VARCHAR(160) NOT NULL DEFAULT '08:00'"),
        ("start_date", "DATE"),
        ("end_date", "DATE"),
        ("version_number", "INTEGER NOT NULL DEFAULT 1"),
    ],
    "appointments": [
        ("end_time", "VARCHAR(10) DEFAULT ''"),
        ("department", "VARCHAR(120) DEFAULT ''"),
        ("rejection_reason", "VARCHAR(255) DEFAULT ''"),
        ("rescheduled_count", "INTEGER NOT NULL DEFAULT 0"),
    ],
    "user_passkeys": [
        ("auth_method", "VARCHAR(30) NOT NULL DEFAULT 'fingerprint'"),
        ("label", "VARCHAR(80) NOT NULL DEFAULT 'Fingerprint'"),
    ],
}


def ensure_schema_upgraded() -> None:
    """Create new tables and backfill new columns on existing SQLite/Postgres databases."""
    db.create_all()
    inspector = inspect(db.engine)
    existing_tables = set(inspector.get_table_names())

    for table_name, columns in COLUMN_MIGRATIONS.items():
        if table_name not in existing_tables:
            continue
        existing_cols = {c["name"] for c in inspector.get_columns(table_name)}
        for col_name, col_ddl in columns:
            if col_name not in existing_cols:
                db.session.execute(
                    text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_ddl}")
                )

    if "doctor_profiles" in existing_tables:
        db.session.execute(
            text(
                "UPDATE doctor_profiles SET department = specialization "
                "WHERE (department IS NULL OR department = '' OR department = 'General Medicine') "
                "AND specialization IS NOT NULL AND specialization != ''"
            )
        )
    db.session.commit()
