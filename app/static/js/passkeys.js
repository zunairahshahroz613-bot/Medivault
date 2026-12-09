(() => {
  const b64urlToBuffer = (value) => {
    const base64 = value.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((value.length + 3) % 4);
    const binary = atob(base64);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
    return bytes.buffer;
  };

  const bufferToB64url = (buffer) => {
    const bytes = new Uint8Array(buffer);
    let binary = "";
    bytes.forEach((byte) => { binary += String.fromCharCode(byte); });
    return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
  };

  const decodePublicKeyOptions = (options, registration = false) => {
    options.challenge = b64urlToBuffer(options.challenge);
    if (registration && options.user) options.user.id = b64urlToBuffer(options.user.id);
    const credentialList = registration ? options.excludeCredentials : options.allowCredentials;
    (credentialList || []).forEach((item) => { item.id = b64urlToBuffer(item.id); });
    return options;
  };

  const serializeCredential = (credential) => {
    const response = {
      clientDataJSON: bufferToB64url(credential.response.clientDataJSON),
    };
    if (credential.response.attestationObject) {
      response.attestationObject = bufferToB64url(credential.response.attestationObject);
      if (credential.response.getTransports) response.transports = credential.response.getTransports();
    } else {
      response.authenticatorData = bufferToB64url(credential.response.authenticatorData);
      response.signature = bufferToB64url(credential.response.signature);
      response.userHandle = credential.response.userHandle
        ? bufferToB64url(credential.response.userHandle)
        : null;
    }
    return {
      id: credential.id,
      rawId: bufferToB64url(credential.rawId),
      type: credential.type,
      authenticatorAttachment: credential.authenticatorAttachment,
      clientExtensionResults: credential.getClientExtensionResults(),
      response,
    };
  };

  const postJSON = async (url, body, csrfToken) => {
    const response = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken },
      body: JSON.stringify(body),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "The security check could not be completed.");
    return data;
  };

  const explainError = (error) => {
    if (error && error.name === "NotAllowedError") return "Device verification was cancelled or timed out. Try again.";
    if (error && error.name === "SecurityError") return "Passkeys require the correct secure website address. Contact the site administrator.";
    return error && error.message ? error.message : "Device verification failed. Nothing was changed.";
  };

  document.querySelectorAll("form").forEach((form) => {
    if (!form.classList.contains("webauthn-protected-form") && !form.querySelector("button[data-stepup-purpose]")) return;
    form.addEventListener("submit", async (event) => {
      if (form.dataset.passkeyConfirmed === "true") return;
      event.preventDefault();
      const purpose = form.dataset.stepupPurpose || event.submitter?.dataset.stepupPurpose;
      const csrf = form.querySelector('input[name="csrf_token"]')?.value;
      const grantField = form.querySelector('input[name="webauthn_grant"]');
      const button = event.submitter || form.querySelector('button[type="submit"]');
      const errorBox = form.querySelector(".webauthn-stepup-error");
      if (!purpose || !csrf || !grantField) {
        if (errorBox) errorBox.textContent = "Security confirmation is not configured for this action.";
        return;
      }
      if (!window.PublicKeyCredential || !navigator.credentials) {
        if (errorBox) errorBox.textContent = "This browser does not support device passkeys. Use a compatible, up-to-date browser.";
        return;
      }

      if (button) button.disabled = true;
      if (errorBox) errorBox.textContent = "Confirm your identity on your device…";
      try {
        const options = await postJSON("/auth/passkeys/step-up/options", { purpose }, csrf);
        const assertion = await navigator.credentials.get({ publicKey: decodePublicKeyOptions(options) });
        if (!assertion) throw new Error("No device credential was returned.");
        const result = await postJSON("/auth/passkeys/step-up/verify", serializeCredential(assertion), csrf);
        grantField.value = result.grant;
        form.dataset.passkeyConfirmed = "true";
        form.submit();
      } catch (error) {
        if (errorBox) errorBox.textContent = explainError(error);
        if (button) button.disabled = false;
      }
    });
  });

  const setupForm = document.getElementById("passkeySetupForm");
  if (setupForm) {
    setupForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const errorBox = document.getElementById("passkey-setup-error");
      const csrf = setupForm.querySelector('input[name="csrf_token"]')?.value;
      const password = setupForm.querySelector('input[name="current_password"]')?.value || "";
      const button = setupForm.querySelector('button[type="submit"]');
      if (!window.PublicKeyCredential || !navigator.credentials) {
        if (errorBox) errorBox.textContent = "This browser does not support passkeys. Use a compatible, up-to-date browser.";
        return;
      }
      if (button) button.disabled = true;
      if (errorBox) errorBox.textContent = "Follow your device prompt to register a passkey…";
      try {
        const options = await postJSON("/auth/passkeys/register/options", { password }, csrf);
        const credential = await navigator.credentials.create({ publicKey: decodePublicKeyOptions(options, true) });
        if (!credential) throw new Error("No device credential was returned.");
        await postJSON("/auth/passkeys/register/verify", serializeCredential(credential), csrf);
        window.location.reload();
      } catch (error) {
        if (errorBox) errorBox.textContent = explainError(error);
        if (button) button.disabled = false;
      }
    });
  }
})();
