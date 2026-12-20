/* Shared browser behavior for dashboard.css. Load as a deferred classic script. */
(() => {
  const themes = [["system", "System"], ["light", "Light"], ["dark", "Dark"]];
  const terminalPalettes = [
    ["terminal", "Terminal"], ["tokyo-night", "Tokyo Night"], ["everforest", "Everforest"],
    ["rose-pine-moon", "Rosé Pine Moon"], ["solitude", "Solitude"], ["hackerman", "Hackerman"],
    ["ethereal", "Ethereal"], ["bloomberg", "Bloomberg"],
  ];
  const readingFonts = [
    ["theme", "Theme default"], ["jetbrains-mono", "JetBrainsMono"], ["plex-sans", "IBM Plex Sans"],
    ["plex-mono", "IBM Plex Mono"], ["bloomberg", "Bloomberg Prop Unicode N (local)"],
  ];

  function append(parent, tag, text = "") {
    const node = parent.ownerDocument.createElement(tag);
    node.textContent = text;
    parent.append(node);
    return node;
  }

  function addOptions(parent, choices) {
    for (const [value, label] of choices) {
      const option = append(parent, "option", label);
      option.value = value;
    }
  }

  function mountAppearance({themeSelect, readingSelect, readingPanel, storagePrefix}) {
    const document = themeSelect.ownerDocument;
    const root = document.documentElement;
    const themeKey = `${storagePrefix}-appearance`;
    const readingKey = `${storagePrefix}-terminal-reading-font`;

    function stored(key) {
      try { return document.defaultView.localStorage.getItem(key); } catch { return null; }
    }

    function store(key, value) {
      try { document.defaultView.localStorage.setItem(key, value); } catch {}
    }

    function applyTheme() {
      const value = themeSelect.value;
      const palette = terminalPalettes.some(([id]) => id === value);
      root.dataset.theme = palette ? "terminal" : value;
      if (palette && value !== "terminal") root.dataset.terminalPalette = value;
      else delete root.dataset.terminalPalette;
      if (readingPanel) readingPanel.hidden = !palette;
      store(themeKey, value);
    }

    themeSelect.replaceChildren();
    addOptions(themeSelect, themes);
    const group = append(themeSelect, "optgroup");
    group.label = "Terminal palettes";
    addOptions(group, terminalPalettes);
    themeSelect.value = stored(themeKey) || "system";
    if (themeSelect.selectedIndex === -1) themeSelect.value = "system";
    themeSelect.addEventListener("change", applyTheme);

    if (readingSelect) {
      readingSelect.replaceChildren();
      addOptions(readingSelect, readingFonts);
      readingSelect.value = stored(readingKey) || "theme";
      if (readingSelect.selectedIndex === -1) readingSelect.value = "theme";
      readingSelect.addEventListener("change", () => {
        root.dataset.terminalReadingFont = readingSelect.value;
        store(readingKey, readingSelect.value);
      });
    }
    root.dataset.terminalReadingFont = readingSelect?.value || "theme";
    applyTheme();
  }

  function bindSectionPicker(picker, {controls, mobileHost} = {}) {
    if (controls && mobileHost) {
      const placeholder = controls.ownerDocument.createComment("desktop workspace controls");
      controls.before(placeholder);
      const compact = picker.ownerDocument.defaultView.matchMedia("(max-width:780px)");
      function placeControls() {
        if (compact.matches) mobileHost.append(controls);
        else placeholder.after(controls);
      }
      compact.addEventListener("change", placeControls);
      placeControls();
    }
    const expanded = () => picker.getAttribute("aria-expanded") === "true";
    picker.addEventListener("click", () => picker.setAttribute("aria-expanded", String(!expanded())));
    picker.closest(".sidebar").addEventListener("keydown", event => {
      if (event.key === "Escape" && expanded()) {
        event.preventDefault();
        picker.setAttribute("aria-expanded", "false");
        picker.focus();
      }
    });
  }

  function bindDisclosure(button, panel) {
    function setExpanded(expanded) {
      if (!expanded && panel.contains(panel.ownerDocument.activeElement)) button.focus({preventScroll:true});
      button.setAttribute("aria-expanded", String(expanded));
      panel.hidden = !expanded;
    }
    button.addEventListener("click", () => setExpanded(panel.hidden));
    return setExpanded;
  }

  function closeDialogs(scope = document) {
    for (const dialog of scope.querySelectorAll("dialog[open]")) dialog.close();
  }

  function openDialog(dialog) {
    dialog.classList.add("dashboard-dialog");
    const Event = dialog.ownerDocument.defaultView.Event;
    function dismiss() {
      // Preserve the same cancel contract for Escape, the close button, and the backdrop.
      if (dialog.dispatchEvent(new Event("cancel", {cancelable: true}))) dialog.close();
    }
    if (!dialog.querySelector(":scope > .dialog-close")) {
      const close = append(dialog, "button", "×");
      close.type = "button";
      close.className = "dialog-close";
      close.setAttribute("aria-label", "Close");
      close.onclick = dismiss;
      dialog.prepend(close);
    }
    function isBackdrop(event) {
      if (event.target !== dialog) return false;
      const rect = dialog.getBoundingClientRect();
      return event.clientX < rect.left || event.clientX >= rect.right ||
        event.clientY < rect.top || event.clientY >= rect.bottom;
    }
    let startedOutside = false;
    dialog.onpointerdown = event => { startedOutside = event.button === 0 && isBackdrop(event); };
    dialog.onclick = event => { if (startedOutside && isBackdrop(event)) dismiss(); };
    dialog.showModal();
  }

  function updateMeter(row, value, max, display) {
    const known = Number.isFinite(max);
    const count = Number.isFinite(value) ? value : 0;
    const label = row.querySelector(".meter-heading strong");
    const text = display ?? (known ? `${count.toLocaleString()} / ${max.toLocaleString()}` : "");
    if (label.textContent !== text) label.textContent = text;
    const track = row.querySelector(".meter-track");
    const bar = row.querySelector("progress");
    track.toggleAttribute("data-indeterminate", !known);
    if (known) {
      bar.max = Math.max(1, max);
      bar.value = Math.min(bar.max, Math.max(0, count));
      track.style.setProperty("--fraction", String(bar.position));
    } else {
      bar.removeAttribute("value");
      bar.removeAttribute("max");
    }
  }

  function createMeter(parent, label, value, max, display) {
    const row = append(parent, "div");
    row.className = "meter";
    const heading = append(row, "div");
    heading.className = "meter-heading";
    append(heading, "span", label);
    append(heading, "strong");
    const track = append(row, "div");
    track.className = "meter-track";
    append(track, "progress").setAttribute("aria-label", label);
    const fill = append(track, "span");
    fill.className = "meter-fill";
    fill.setAttribute("aria-hidden", "true");
    updateMeter(row, value, max, display);
    return row;
  }

  window.DardaUI = Object.freeze({mountAppearance, bindSectionPicker, bindDisclosure, openDialog, closeDialogs, createMeter, updateMeter});
})();
