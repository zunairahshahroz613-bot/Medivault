import re
from app.models import PatientProfile

UID_PATTERN = re.compile(r"^MV-P(\d+)$")


def generate_next_patient_uid() -> str:
    """Generate sequential patient IDs in the format MV-P0001, MV-P0002, ..."""
    existing = PatientProfile.query.with_entities(PatientProfile.patient_uid).all()
    max_num = 0
    for (uid,) in existing:
        match = UID_PATTERN.match(uid or "")
        if match:
            max_num = max(max_num, int(match.group(1)))
    return f"MV-P{max_num + 1:04d}"
