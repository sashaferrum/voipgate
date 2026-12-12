(() => {
  const panel = document.getElementById("update-panel");
  const updateForm = document.getElementById("update-form");
  const confirmForm = document.getElementById("update-confirm-form");
  if (!panel || !updateForm || !confirmForm) return;

  const message = document.getElementById("update-message");
  const error = document.getElementById("update-error");
  const revision = document.getElementById("update-revision");
  const revisionLabel = document.getElementById("update-revision-label");
  const commitLink = document.getElementById("update-commit-link");
  const revisionFallback = document.getElementById("update-revision-fallback");
  const updateButton = updateForm.querySelector("button");
  let configured = panel.dataset.configured === "true";
  let refreshing = false;
  let updateSubmitted = false;
  let initialUpdateMessage = "";
  let observedRunning = false;

  function showError(text) {
    error.textContent = text;
    error.hidden = !text;
  }

  async function readJson(response) {
    const contentType = response.headers.get("content-type") || "";
    if (!contentType.includes("application/json")) {
      if (response.redirected) {
        throw new Error("Сеанс завершён. Войдите в систему и повторите действие.");
      }
      throw new Error(
        `Сервер вернул неожиданный ответ вместо JSON (HTTP ${response.status}).`,
      );
    }
    try {
      return await response.json();
    } catch {
      throw new Error("Сервер вернул некорректный JSON.");
    }
  }

  function renderState(state) {
    configured = Boolean(state.configured);
    if (updateSubmitted && state.running) observedRunning = true;
    if (
      updateSubmitted
      && !state.running
      && (observedRunning || (state.message && state.message !== initialUpdateMessage))
    ) {
      updateSubmitted = false;
    }
    if (state.message) message.textContent = state.message;
    else if (state.running || updateSubmitted) message.textContent = "Обновление выполняется…";
    else message.textContent = "Обновление не выполняется.";

    const stateError = state.error || state.configuration_error || "";
    showError(stateError);
    if (state.revision) {
      revisionFallback.textContent = state.revision;
      let commitUrl = "";
      try {
        const parsedUrl = new URL(state.commit_url);
        if (parsedUrl.protocol === "https:" && parsedUrl.hostname === "github.com") {
          commitUrl = parsedUrl.href;
        }
      } catch {
        commitUrl = "";
      }
      if (commitUrl) {
        commitLink.href = commitUrl;
        commitLink.textContent = state.revision;
        commitLink.hidden = false;
        revisionFallback.hidden = true;
        revisionLabel.textContent = "Коммит на GitHub:";
      } else {
        commitLink.hidden = true;
        revisionFallback.hidden = false;
        revisionLabel.textContent = "Коммит:";
      }
      revision.hidden = false;
    } else {
      revision.hidden = true;
    }

    const running = Boolean(state.running);
    const pending = Boolean(state.pending);
    updateForm.hidden = pending;
    confirmForm.hidden = !pending || running || updateSubmitted;
    updateButton.disabled = !configured || running || pending || updateSubmitted;
    updateButton.textContent = running || updateSubmitted
      ? "Обновление выполняется…"
      : "Обновить ПО";
  }

  async function refreshStatus() {
    if (refreshing) return;
    refreshing = true;
    try {
      const response = await fetch(panel.dataset.statusUrl, {
        cache: "no-store",
        credentials: "same-origin",
      });
      const state = await readJson(response);
      if (!response.ok) throw new Error(state.error || "Не удалось получить состояние обновления.");
      renderState(state);
    } catch (requestError) {
      showError(`Не удалось обновить состояние: ${requestError.message}`);
    } finally {
      refreshing = false;
    }
  }

  for (const form of [updateForm, confirmForm]) {
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const button = form.querySelector("button");
      button.disabled = true;
      if (form === updateForm) {
        updateSubmitted = true;
        initialUpdateMessage = message.textContent;
        observedRunning = false;
      }
      message.textContent = form === updateForm
        ? "Запуск обновления…"
        : "Подтверждение обновления…";
      showError("");
      try {
        const response = await fetch(panel.dataset.actionUrl, {
          method: "POST",
          body: new FormData(form),
          credentials: "same-origin",
        });
        const result = await readJson(response);
        if (!response.ok) throw new Error(result.error || "Операция обновления не выполнена.");
        await refreshStatus();
      } catch (requestError) {
        updateSubmitted = false;
        message.textContent = "Не удалось выполнить операцию обновления.";
        showError(requestError.message);
        button.disabled = false;
      }
    });
  }

  refreshStatus();
  window.setInterval(refreshStatus, 3000);
})();
