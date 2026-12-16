document.addEventListener("DOMContentLoaded", () => {
  const assessment = document.querySelector("[data-assessment-form]");
  if (assessment) {
    assessment.addEventListener("submit", (event) => {
      const payload = {};
      for (const field of assessment.querySelectorAll("[name]")) {
        if (field.name === "csrf_token" || field.name === "answers") continue;
        if ((field.type === "radio" || field.type === "checkbox") && !field.checked) continue;
        payload[field.name] = field.value;
      }
      assessment.querySelector("[data-answers-json]").value = JSON.stringify(payload);
    });
  }
  document.querySelectorAll("[data-progress-form] input[type=checkbox]").forEach((checkbox) => {
    checkbox.addEventListener("change", () => checkbox.form.requestSubmit());
  });
  const deletion = document.querySelector("[data-confirm-delete]");
  if (deletion) {
    deletion.addEventListener("submit", (event) => {
      if (deletion.elements.confirm.value !== "DELETE" ||
          !window.confirm("Permanently delete your account, applications, notifications, and stored CV files?")) {
        event.preventDefault();
      }
    });
  }
});
