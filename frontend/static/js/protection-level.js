// Change a document's protection level (#1577). Markup: components/protection_level.html
document.addEventListener("DOMContentLoaded", () => {
  const form = document.getElementById("protection-form");
  if (!form) return;
  const button = document.getElementById("protection-save");
  const error = document.getElementById("protection-error");

  button.addEventListener("click", async () => {
    const level = document.getElementById("protection-level").value;
    if (level === "E" && form.dataset.confirm && !window.confirm(form.dataset.confirm)) return;
    const headers = { "Content-Type": "application/json" };
    const csrf = document.querySelector('meta[name="csrf-token"]');
    if (csrf && csrf.content) headers["X-CSRF-Token"] = csrf.content;
    button.disabled = true;
    error.hidden = true;
    try {
      const response = await fetch(`/api/files/${form.dataset.fileId}/protection-level`, {
        method: "PUT",
        headers,
        body: JSON.stringify({ level }),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : form.dataset.failed);
      if (data.still_visible) window.location.reload();
      else window.location.assign("/files");
    } catch (failure) {
      button.disabled = false;
      error.textContent = failure.message || form.dataset.failed;
      error.hidden = false;
    }
  });
});
