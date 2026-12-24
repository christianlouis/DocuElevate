// Passkeys (#1710): translate between the server's JSON and what the browser expects, and the button on the sign-in page.
(function () {
  'use strict';

  function toBytes(text) {
    const plain = atob(text.replace(/-/g, '+').replace(/_/g, '/'));
    return Uint8Array.from(plain, (char) => char.charCodeAt(0));
  }

  function toText(buffer) {
    const plain = Array.from(new Uint8Array(buffer), (byte) => String.fromCharCode(byte)).join('');
    return btoa(plain).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }

  const descriptors = (list) => (list || []).map((one) => ({ ...one, id: toBytes(one.id) }));

  function answer(credential, fields) {
    const response = {};
    for (const field of fields) if (credential.response[field]) response[field] = toText(credential.response[field]);
    return { id: credential.id, rawId: toText(credential.rawId), type: credential.type, response, clientExtensionResults: {} };
  }

  const passkey = {
    /** Browsers offer passkeys only over HTTPS or on localhost. */
    supported() {
      return Boolean(window.isSecureContext && window.PublicKeyCredential && navigator.credentials);
    },

    async create(options) {
      const credential = await navigator.credentials.create({
        publicKey: {
          ...options,
          challenge: toBytes(options.challenge),
          user: { ...options.user, id: toBytes(options.user.id) },
          excludeCredentials: descriptors(options.excludeCredentials),
        },
      });
      return answer(credential, ['clientDataJSON', 'attestationObject']);
    },

    async get(options) {
      const credential = await navigator.credentials.get({
        publicKey: { ...options, challenge: toBytes(options.challenge), allowCredentials: descriptors(options.allowCredentials) },
      });
      return answer(credential, ['clientDataJSON', 'authenticatorData', 'signature', 'userHandle']);
    },
  };
  window.docuPasskey = passkey;

  /** The sign-in page: get a challenge, let the device sign it, then send the ordinary form. */
  async function signIn(form) {
    const button = form.querySelector('button');
    const problem = form.querySelector('[data-passkey-problem]');
    button.disabled = true;
    problem.hidden = true;
    try {
      const response = await fetch('/api/auth/passkey/options', {
        method: 'POST',
        headers: { 'X-CSRF-Token': form.elements.csrf_token.value },
      });
      if (!response.ok) throw new Error(String(response.status));
      form.elements.credential.value = JSON.stringify(await passkey.get(await response.json()));
      form.submit();
    } catch {
      problem.hidden = false;
      button.disabled = false;
    }
  }

  function prepare() {
    const form = document.querySelector('[data-passkey-login]');
    if (!form || !passkey.supported()) return;
    form.hidden = false;
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      signIn(form);
    });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', prepare);
  else prepare();
})();
