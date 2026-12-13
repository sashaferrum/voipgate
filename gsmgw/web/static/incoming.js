(() => {
  for (const card of document.querySelectorAll(".incoming-modem")) {
    const controls = card.querySelector(".incoming-controls");
    const search = controls.querySelector("input[type=search]");
    const count = controls.querySelector(".incoming-count");
    const clear = controls.querySelector(".incoming-clear");
    const rows = Array.from(card.querySelectorAll(".incoming-subscriber"));
    const noResults = card.querySelector(".incoming-no-results");

    function updateCount() {
      count.textContent = `Выбрано: ${rows.filter(row => row.querySelector("input").checked).length}`;
    }

    search.addEventListener("input", () => {
      const query = search.value.trim().toLocaleLowerCase();
      let visible = 0;
      for (const row of rows) {
        row.hidden = !row.textContent.toLocaleLowerCase().includes(query);
        if (!row.hidden) visible++;
      }
      noResults.hidden = !query || visible > 0;
    });

    card.addEventListener("change", updateCount);
    clear.addEventListener("click", () => {
      for (const row of rows) row.querySelector("input").checked = false;
      updateCount();
    });
    updateCount();
    controls.hidden = false;
  }
})();
