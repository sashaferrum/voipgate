(() => {
  const bar = document.querySelector(".topbar-inner");
  const brand = bar.querySelector(".brand");
  const button = bar.querySelector(".menu-toggle");
  const nav = bar.querySelector("#main-nav");
  const logout = bar.querySelector("#logout-form");
  let collapsed = false;
  let open = false;
  let measuredWidth = -1;

  function updateMenu(forceMeasure = false) {
    if (forceMeasure || bar.clientWidth !== measuredWidth) {
      nav.hidden = false;
      logout.hidden = false;
      bar.classList.add("menu-measuring");
      const style = getComputedStyle(bar);
      const available = bar.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
      const required = brand.getBoundingClientRect().width + nav.getBoundingClientRect().width +
        logout.getBoundingClientRect().width + 2 * parseFloat(style.columnGap);
      bar.classList.remove("menu-measuring");

      const wasCollapsed = collapsed;
      collapsed = required > available;
      if (!collapsed || !wasCollapsed) open = false;
      measuredWidth = bar.clientWidth;
    }

    bar.classList.toggle("menu-collapsed", collapsed);
    button.hidden = !collapsed;
    button.setAttribute("aria-expanded", String(collapsed && open));
    nav.hidden = collapsed && !open;
    logout.hidden = collapsed && !open;
  }

  button.addEventListener("click", () => {
    open = !open;
    updateMenu();
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && collapsed && open) {
      open = false;
      updateMenu();
      button.focus();
    }
  });
  window.addEventListener("resize", () => updateMenu());
  if (document.fonts) document.fonts.ready.then(() => updateMenu(true));
  updateMenu(true);
})();
