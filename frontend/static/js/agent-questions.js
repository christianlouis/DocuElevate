// Answer or dismiss the questions of connected assistants (#1563). Markup: attention/questions.html
document.addEventListener("DOMContentLoaded", () => {
  const page = document.getElementById("agent-questions");
  if (!page) return;

  async function send(form, body) {
    const error = form.querySelector('[role="alert"]');
    const buttons = form.querySelectorAll("button");
    const headers = { "Content-Type": "application/json" };
    const csrf = document.querySelector('meta[name="csrf-token"]');
    if (csrf && csrf.content) headers["X-CSRF-Token"] = csrf.content;
    buttons.forEach((button) => { button.disabled = true; });
    error.hidden = true;
    try {
      const response = await fetch(`/api/attention/items/${form.dataset.itemId}/answer`, {
        method: "POST",
        headers,
        body: JSON.stringify(body),
      });
      // 409: answered in another window meanwhile, so the question is done here as well.
      if (!response.ok && response.status !== 409) throw new Error(String(response.status));
      const next = form.nextElementSibling;
      form.remove();
      const field = next && next.querySelector("input, textarea");
      if (field) field.focus();
      if (!page.querySelector(".agent-question")) {
        document.getElementById("agent-questions-empty").hidden = false;
      }
    } catch (failure) {
      buttons.forEach((button) => { button.disabled = false; });
      error.textContent = page.dataset.failed;
      error.hidden = false;
    }
  }

  page.querySelectorAll(".agent-question").forEach((form) => {
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const picked = form.querySelector('input[name="answer"]:checked');
      const text = form.querySelector("textarea").value.trim();
      if (!picked && !text) {
        const error = form.querySelector('[role="alert"]');
        error.textContent = page.dataset.missing;
        error.hidden = false;
        return;
      }
      send(form, { answer_key: picked ? picked.value : "own_words", text: text || null });
    });
    form.querySelector("[data-dismiss]").addEventListener("click", () => send(form, { answer_key: "dismiss" }));
    form.querySelectorAll("[data-later]").forEach((button) => {
      button.addEventListener("click", () => send(form, { answer_key: button.dataset.later }));
    });
  });
});
