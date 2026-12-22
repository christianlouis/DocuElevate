// Projects of one document (#1564). Markup: components/file_projects.html
document.addEventListener("DOMContentLoaded", () => {
  const box = document.getElementById("file-projects");
  if (!box) return;
  const list = document.getElementById("file-projects-list");
  const add = document.getElementById("file-projects-add");
  const select = document.getElementById("file-projects-select");
  const save = document.getElementById("file-projects-save");
  const error = document.getElementById("file-projects-error");
  const placeholder = select.options[0];
  const fileId = Number(box.dataset.fileId);

  function button(label, action) {
    const node = document.createElement("button");
    node.type = "button";
    node.className = "rounded border border-gray-300 bg-white px-2 py-0.5 text-gray-900";
    node.textContent = label;
    node.addEventListener("click", action);
    return node;
  }

  function row(project) {
    const item = document.createElement("li");
    item.className = "flex flex-wrap items-center gap-2";
    const link = document.createElement("a");
    link.href = `/projects#project-${project.id}`;
    link.className = "text-blue-600 hover:underline";
    link.textContent = project.name;
    item.append(link);
    if (project.status === "suggested") {
      const note = document.createElement("span");
      note.className = "rounded-full bg-amber-100 px-2 py-0.5 text-xs font-medium text-amber-900";
      note.textContent = box.dataset.suggested;
      item.append(note, button(box.dataset.belongs, () => decide(project.id, true)));
    }
    item.append(button(box.dataset.belongsNot, () => decide(project.id, false)));
    return item;
  }

  async function load() {
    const response = await fetch(`/api/files/${fileId}/projects`);
    if (!response.ok) throw new Error();
    const data = await response.json();
    list.replaceChildren(...data.projects.map(row));
    if (!data.projects.length) {
      const none = document.createElement("li");
      none.textContent = box.dataset.none;
      list.append(none);
    }
    select.replaceChildren(
      placeholder,
      ...data.available.map((project) => new Option(project.name, String(project.id))),
    );
    select.value = "";
    add.hidden = !data.available.length;
  }

  async function run(action) {
    error.hidden = true;
    try {
      await action();
    } catch {
      error.hidden = false;
    }
  }

  function decide(projectId, belongs) {
    return run(async () => {
      const headers = { "Content-Type": "application/json" };
      const csrf = document.querySelector('meta[name="csrf-token"]');
      if (csrf && csrf.content) headers["X-CSRF-Token"] = csrf.content;
      const response = await fetch(`/api/projects/${projectId}/documents`, {
        method: "POST",
        headers,
        body: JSON.stringify({ file_ids: [fileId], belongs }),
      });
      if (!response.ok) throw new Error();
      await load();
    });
  }

  save.addEventListener("click", () => select.value && decide(Number(select.value), true));
  run(load);
});
