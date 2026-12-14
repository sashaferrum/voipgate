(() => {
  const panel = document.getElementById("update-panel");
  const updateForm = document.getElementById("update-form");
  const confirmForm = document.getElementById("update-confirm-form");
  if (!panel || !updateForm || !confirmForm) return;

  const message = document.getElementById("update-message");
  const error = document.getElementById("update-error");
  const heading = document.getElementById("update-heading");
  const updateButton = updateForm.querySelector("button");
  const activeStatusPollMs = 5000;
  const pendingStatusPollMs = 30000;
  const errorStatusPollMs = 30000;
  let configured = panel.dataset.configured === "true";
  let refreshing = false;
  let updateSubmitted = false;
  let initialUpdateMessage = "";
  let observedRunning = false;
  let refreshTimer = null;
  let updateRunning = false;
  let updatePending = false;

  function showError(text) {
    error.textContent = text;
    error.hidden = !text;
  }

  function showMessage(text, url = "") {
    message.title = text;
    let commitUrl = "";
    try {
      const parsedUrl = new URL(url);
      if (parsedUrl.protocol === "https:" && parsedUrl.hostname === "github.com" &&
          !parsedUrl.username && !parsedUrl.password && !parsedUrl.port) {
        commitUrl = parsedUrl.href;
      }
    } catch {
      commitUrl = "";
    }
    if (!commitUrl) {
      message.textContent = text;
      return;
    }
    const success = "Успешное обновление";
    const linkedText = text.startsWith(success) ? success : text;
    const link = document.createElement("a");
    link.href = commitUrl;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.title = "Открыть коммит на GitHub";
    link.textContent = linkedText;
    message.replaceChildren(link, document.createTextNode(text.slice(linkedText.length)));
  }

  function scheduleStatusRefresh(delay) {
    if (refreshTimer !== null) {
      window.clearTimeout(refreshTimer);
      refreshTimer = null;
    }
    if (delay === null || document.visibilityState === "hidden") return;
    refreshTimer = window.setTimeout(() => {
      refreshTimer = null;
      refreshStatus();
    }, delay);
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
    heading.textContent = configured && typeof state.branch === "string" && state.branch && state.branch !== "main"
      ? `Обновление ПО (ветка ${state.branch})`
      : "Обновление ПО";
    if (updateSubmitted && state.running) observedRunning = true;
    if (
      updateSubmitted
      && !state.running
      && (observedRunning || (state.message && state.message !== initialUpdateMessage))
    ) {
      updateSubmitted = false;
    }
    if (state.message) showMessage(state.message, state.commit_url);
    else if (state.running || updateSubmitted) showMessage("Обновление выполняется…");
    else showMessage("Обновление не выполняется.");

    const stateError = state.error || state.configuration_error || "";
    showError(stateError);

    const running = Boolean(state.running);
    const pending = Boolean(state.pending);
    updateRunning = running;
    updatePending = pending;
    updateForm.hidden = pending && !running && !updateSubmitted;
    confirmForm.hidden = !pending || running || updateSubmitted;
    updateButton.disabled = !configured || running || pending || updateSubmitted;
    updateButton.textContent = "Обновить ПО";
    scheduleStatusRefresh(
      updateSubmitted || running
        ? activeStatusPollMs
        : pending
          ? pendingStatusPollMs
          : null,
    );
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
      scheduleStatusRefresh(
        updateSubmitted || updateRunning
          ? activeStatusPollMs
          : updatePending
            ? pendingStatusPollMs
            : errorStatusPollMs,
      );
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
      showMessage(form === updateForm
        ? "Запуск обновления…"
        : "Подтверждение обновления…");
      showError("");
      try {
        const response = await fetch(panel.dataset.actionUrl, {
          method: "POST",
          body: new FormData(form),
          credentials: "same-origin",
        });
        const result = await readJson(response);
        if (!response.ok) throw new Error(result.error || "Операция обновления не выполнена.");
        if (form === updateForm && result.unchanged) {
          updateSubmitted = false;
          updateButton.disabled = !configured || updateRunning || updatePending;
          showMessage(result.message || "Обновление не требуется.");
          scheduleStatusRefresh(2500);
          return;
        }
        await refreshStatus();
      } catch (requestError) {
        updateSubmitted = false;
        showMessage("Не удалось выполнить операцию обновления.");
        showError(requestError.message);
        button.disabled = false;
      }
    });
  }

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") refreshStatus();
    else scheduleStatusRefresh(null);
  });

  refreshStatus();
})();
