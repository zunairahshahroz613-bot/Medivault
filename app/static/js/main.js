document.addEventListener("DOMContentLoaded", () => {
  // Registration dynamic account_type switcher (Patient vs Doctor)
  const accountTypeSelect = document.getElementById("account_type");
  const patientSection = document.getElementById("patient-fields-section");
  const doctorSection = document.getElementById("doctor-fields-section");

  function syncRoleSections() {
    if (!accountTypeSelect || !patientSection || !doctorSection) return;
    const isDoctor = accountTypeSelect.value === "doctor";
    patientSection.classList.toggle("d-none", isDoctor);
    doctorSection.classList.toggle("d-none", !isDoctor);
  }
  if (accountTypeSelect) {
    accountTypeSelect.addEventListener("change", syncRoleSections);
    syncRoleSections();
  }

  // Demo quick-fill buttons on login screen
  document.querySelectorAll("[data-demo-email]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const emailInput = document.getElementById("email");
      const passInput = document.getElementById("password");
      if (emailInput && passInput) {
        emailInput.value = btn.dataset.demoEmail;
        passInput.value = btn.dataset.demoPassword;
        emailInput.focus();
      }
    });
  });

  // Synchronize Department field with selected Doctor in Admin Shift Management
  const shiftDoctorSelect = document.getElementById("admin-shift-doctor");
  const shiftDeptInput = document.getElementById("admin-shift-department");
  function syncShiftDoctorDepartment() {
    if (!shiftDoctorSelect || !shiftDeptInput) return;
    const selectedOpt = shiftDoctorSelect.options[shiftDoctorSelect.selectedIndex];
    if (selectedOpt && selectedOpt.dataset.department !== undefined) {
      shiftDeptInput.value = selectedOpt.dataset.department;
    }
  }
  if (shiftDoctorSelect && shiftDeptInput) {
    shiftDoctorSelect.addEventListener("change", syncShiftDoctorDepartment);
    syncShiftDoctorDepartment();
  }

  // Shift preset auto-filler in Admin Shift Management
  const shiftTypeSelect = document.getElementById("admin-shift-type");
  const shiftStartInput = document.getElementById("admin-shift-start");
  const shiftEndInput = document.getElementById("admin-shift-end");
  if (shiftTypeSelect && shiftStartInput && shiftEndInput) {
    const presets = {
      Morning: ["08:00", "14:00"],
      Evening: ["14:00", "20:00"],
      Night: ["20:00", "08:00"],
    };
    shiftTypeSelect.addEventListener("change", () => {
      const pair = presets[shiftTypeSelect.value];
      if (pair) {
        shiftStartInput.value = pair[0];
        shiftEndInput.value = pair[1];
      }
    });
  }

  // Dynamic Appointment Slot Loader (Patient Appointment Booking & Rescheduling)
  async function loadDoctorSlots(doctorId, dateStr, dateSelectEl, slotSelectEl, excludeApptId = "") {
    if (!doctorId || !slotSelectEl) return;
    slotSelectEl.innerHTML = '<option value="">Loading available slots...</option>';
    try {
      const params = new URLSearchParams();
      if (dateStr) params.set("date", dateStr);
      if (excludeApptId) params.set("exclude_appointment_id", excludeApptId);
      const resp = await fetch(`/patient/api/doctors/${doctorId}/slots?${params.toString()}`, {
        credentials: "same-origin",
      });
      if (!resp.ok) throw new Error("Could not load slots");
      const data = await resp.json();

      if (dateSelectEl && Array.isArray(data.available_dates)) {
        if (data.available_dates.length === 0) {
          dateSelectEl.innerHTML = '<option value="">No shift dates available (next 14 days)</option>';
        } else {
          dateSelectEl.innerHTML = data.available_dates
            .map(
              (d) =>
                `<option value="${d.date}" ${d.date === data.selected_date ? "selected" : ""}>${d.label} (${d.slot_count} slots)</option>`
            )
            .join("");
        }
      }

      if (!data.slots || data.slots.length === 0) {
        slotSelectEl.innerHTML = '<option value="">No available working shift slots on this date</option>';
      } else {
        slotSelectEl.innerHTML = data.slots
          .map(
            (s) =>
              `<option value="${s.time}">${s.label} (${s.shift_type} Shift · ${s.department})</option>`
          )
          .join("");
      }
    } catch {
      slotSelectEl.innerHTML = '<option value="">Unable to load slots</option>';
    }
  }

  const bookDocSelect = document.getElementById("appt-doctor-select");
  const bookDateSelect = document.getElementById("appt-date-select");
  const bookSlotSelect = document.getElementById("appt-slot-select");

  if (bookDocSelect && bookDateSelect && bookSlotSelect) {
    bookDocSelect.addEventListener("change", () => {
      loadDoctorSlots(bookDocSelect.value, "", bookDateSelect, bookSlotSelect);
    });
    bookDateSelect.addEventListener("change", () => {
      loadDoctorSlots(bookDocSelect.value, bookDateSelect.value, null, bookSlotSelect);
    });
  }

  // Doctor portal own-shift slot loader (moved from inline script for strict CSP)
  const docApptDate = document.getElementById("doc-appt-date");
  const docApptSlot = document.getElementById("doc-appt-slot");
  if (docApptDate && docApptSlot) {
    docApptDate.addEventListener("change", async (e) => {
      try {
        const resp = await fetch(`/doctor/api/slots?date=${encodeURIComponent(e.target.value)}`, {
          credentials: "same-origin",
        });
        if (!resp.ok) return;
        const data = await resp.json();
        if (!data.slots || !data.slots.length) {
          docApptSlot.innerHTML = '<option value="">No available shift slots on this date</option>';
        } else {
          docApptSlot.innerHTML = data.slots
            .map((s) => `<option value="${s.time}">${s.label} (${s.shift_type})</option>`)
            .join("");
        }
      } catch {
        // Ignore transient network errors
      }
    });
  }

  // Reschedule modal dynamic slot loader
  document.querySelectorAll("[data-reschedule-doctor]").forEach((modalEl) => {
    const docId = modalEl.dataset.rescheduleDoctor;
    const apptId = modalEl.dataset.rescheduleAppt;
    const dateInput = modalEl.querySelector(".reschedule-date-input");
    const slotSelect = modalEl.querySelector(".reschedule-slot-select");
    if (dateInput && slotSelect) {
      modalEl.addEventListener("shown.bs.modal", () => {
        loadDoctorSlots(docId, dateInput.value, null, slotSelect, apptId);
      });
      dateInput.addEventListener("change", () => {
        loadDoctorSlots(docId, dateInput.value, null, slotSelect, apptId);
      });
    }
  });

  // Browser Notification Opt-In & Live Patient Reminder Poller
  const notifBtn = document.getElementById("enable-browser-notifications-btn");
  const notifStatus = document.getElementById("browser-notif-status");

  function refreshNotifPermissionUI() {
    if (!notifStatus) return;
    if (!("Notification" in window)) {
      notifStatus.textContent = "Unsupported in this browser";
      if (notifBtn) notifBtn.disabled = true;
      return;
    }
    const perm = Notification.permission;
    if (perm === "granted") {
      notifStatus.textContent = "Browser Notifications Enabled";
      notifStatus.className = "badge bg-success-subtle text-success-emphasis";
      if (notifBtn) notifBtn.classList.add("d-none");
    } else if (perm === "denied") {
      notifStatus.textContent = "Blocked in Browser Settings";
      notifStatus.className = "badge bg-danger-subtle text-danger-emphasis";
    } else {
      notifStatus.textContent = "Permission Not Granted Yet";
      notifStatus.className = "badge bg-secondary-subtle text-secondary-emphasis";
    }
  }

  if (notifBtn) {
    notifBtn.addEventListener("click", async () => {
      if ("Notification" in window) {
        const perm = await Notification.requestPermission();
        refreshNotifPermissionUI();
        if (perm === "granted") {
          new Notification("MediVault Medicine Reminders Active", {
            body: "You will receive browser alerts at your prescribed medication times.",
          });
        }
      }
    });
  }
  refreshNotifPermissionUI();

  async function pollPatientReminders() {
    if (document.body.dataset.userRole !== "patient") return;
    try {
      const resp = await fetch("/patient/api/reminders", { credentials: "same-origin" });
      if (!resp.ok) return;
      const data = await resp.json();

      document.querySelectorAll(".mv-unread-badge").forEach((el) => {
        if (data.unread_count > 0) {
          el.textContent = data.unread_count;
          el.classList.remove("d-none");
        } else {
          el.classList.add("d-none");
        }
      });

      if ("Notification" in window && Notification.permission === "granted") {
        (data.upcoming_due_soon || []).forEach((item) => {
          const storageKey = `mv_notified_${item.key}`;
          if (!sessionStorage.getItem(storageKey)) {
            sessionStorage.setItem(storageKey, "1");
            new Notification(`Medicine Reminder: ${item.medicine} (${item.dosage})`, {
              body: `Scheduled for ${item.time}. ${item.instructions || "Take as prescribed."}`,
            });
          }
        });
      }
    } catch {
      // Ignore transient network errors
    }
  }

  if (document.body.dataset.userRole === "patient") {
    pollPatientReminders();
    setInterval(pollPatientReminders, 60000);
  }

  // Loading state on form submit buttons
  document.querySelectorAll("form").forEach((form) => {
    form.addEventListener("submit", () => {
      const submitBtn = form.querySelector("button[type='submit'], input[type='submit']");
      if (submitBtn && !submitBtn.dataset.noLoading) {
        submitBtn.disabled = true;
        if (submitBtn.tagName === "BUTTON") {
          submitBtn.dataset.origText = submitBtn.innerHTML;
          submitBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-2" aria-hidden="true"></span>Processing...';
        }
      }
    });
  });
});
