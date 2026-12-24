// Emergency folder on the page of one document (#1543). Markup: components/emergency_document.html
document.addEventListener("DOMContentLoaded", () => {
  const box = document.getElementById("emergency-document");
  if (!box) return;
  const state = box.querySelector("[data-state]");
  const toggle = box.querySelector("[data-toggle]");
  const error = box.querySelector("[data-error]");
  let inside = false;

  async function call(method) {
    error.textContent = "";
    const headers = {};
    const csrf = document.querySelector('meta[name="csrf-token"]');
    if (csrf && csrf.content) headers["X-CSRF-Token"] = csrf.content;
    try {
      const response = await fetch(`/api/emergency-folder/documents/${box.dataset.fileId}`, { method, headers });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : box.dataset.failed);
      inside = data.inside;
      state.textContent = inside ? box.dataset.inside : box.dataset.outside;
      toggle.textContent = inside ? box.dataset.remove : box.dataset.add;
      toggle.hidden = false;
    } catch (problem) {
      error.textContent = problem.message || box.dataset.failed;
    }
  }

  toggle.addEventListener("click", () => call(inside ? "DELETE" : "PUT"));
  call("GET");
});
