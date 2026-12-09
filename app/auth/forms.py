from flask_wtf import FlaskForm
from wtforms import DateField, PasswordField, SelectField, StringField, SubmitField, TextAreaField
from wtforms.validators import DataRequired, Email, EqualTo, Length, Optional


class LoginForm(FlaskForm):
    email = StringField("Email Address", validators=[DataRequired(), Email(), Length(max=180)])
    password = PasswordField("Password", validators=[DataRequired()])
    submit = SubmitField("Sign In")


class RegisterForm(FlaskForm):
    full_name = StringField("Full Name", validators=[DataRequired(), Length(min=2, max=120)])
    email = StringField("Email Address", validators=[DataRequired(), Email(), Length(max=180)])
    password = PasswordField(
        "Password",
        validators=[
            DataRequired(),
            Length(min=8, max=128, message="Password must be at least 8 characters."),
        ],
    )
    confirm_password = PasswordField(
        "Confirm Password",
        validators=[
            DataRequired(),
            EqualTo("password", message="Passwords must match."),
        ],
    )
    account_type = SelectField(
        "Account Type",
        choices=[("patient", "Patient"), ("doctor", "Doctor")],
        validators=[DataRequired()],
    )

    # Patient-specific fields
    phone = StringField("Contact Number", validators=[Optional(), Length(max=30)])
    date_of_birth = DateField("Date of Birth", validators=[Optional()])
    gender = SelectField(
        "Gender",
        choices=[
            ("Prefer not to say", "Prefer not to say"),
            ("Female", "Female"),
            ("Male", "Male"),
            ("Non-Binary", "Non-Binary"),
            ("Other", "Other"),
        ],
        validators=[Optional()],
    )
    blood_group = SelectField(
        "Blood Group",
        choices=[
            ("Unknown", "Unknown"),
            ("O+", "O+"),
            ("O-", "O-"),
            ("A+", "A+"),
            ("A-", "A-"),
            ("B+", "B+"),
            ("B-", "B-"),
            ("AB+", "AB+"),
            ("AB-", "AB-"),
        ],
        validators=[Optional()],
    )
    address = StringField("Home Address", validators=[Optional(), Length(max=255)])
    emergency_contact = StringField("Emergency Contact", validators=[Optional(), Length(max=160)])
    allergies = TextAreaField("Known Allergies", validators=[Optional(), Length(max=500)])

    # Doctor-specific fields
    medical_reg_number = StringField(
        "Medical Registration Number", validators=[Optional(), Length(max=60)]
    )
    qualification = StringField("Qualification", validators=[Optional(), Length(max=120)])
    specialization = StringField("Specialization", validators=[Optional(), Length(max=120)])
    hospital_affiliation = StringField(
        "Hospital / Clinic Affiliation", validators=[Optional(), Length(max=160)]
    )

    submit = SubmitField("Create Account")


class AdminSetupForm(FlaskForm):
    """Admin signup, gated by an operator-configured invitation code."""

    full_name = StringField("Full Name", validators=[DataRequired(), Length(min=2, max=120)])
    email = StringField("Administrator Email", validators=[DataRequired(), Email(), Length(max=180)])
    setup_code = PasswordField("Admin Invitation Code", validators=[DataRequired(), Length(min=32, max=256)])
    password = PasswordField(
        "Administrator Password",
        validators=[DataRequired(), Length(min=12, max=128, message="Use at least 12 characters.")],
    )
    confirm_password = PasswordField(
        "Confirm Password",
        validators=[DataRequired(), EqualTo("password", message="Passwords must match.")],
    )
    submit = SubmitField("Create Admin Account")


class ForgotPasswordForm(FlaskForm):
    """Portal-specific identity verification for self-service password recovery."""

    email = StringField("Registered Email Address", validators=[DataRequired(), Email(), Length(max=180)])
    # Patient verification fields
    patient_uid = StringField("Patient ID", validators=[Optional(), Length(max=20)])
    phone = StringField("Registered Phone Number", validators=[Optional(), Length(max=30)])
    # Doctor verification fields
    medical_reg_number = StringField("Medical Registration Number", validators=[Optional(), Length(max=60)])
    specialization = StringField("Specialization", validators=[Optional(), Length(max=120)])
    # Admin verification field
    recovery_code = PasswordField("Admin Invitation / Recovery Code", validators=[Optional(), Length(max=256)])
    submit = SubmitField("Verify & Continue")


class ResetPasswordForm(FlaskForm):
    """Set a new password using a verified single-use reset token."""

    password = PasswordField(
        "New Password",
        validators=[
            DataRequired(),
            Length(min=8, max=128, message="Password must be at least 8 characters."),
        ],
    )
    confirm_password = PasswordField(
        "Confirm New Password",
        validators=[
            DataRequired(),
            EqualTo("password", message="Passwords must match."),
        ],
    )
    submit = SubmitField("Save New Password")
