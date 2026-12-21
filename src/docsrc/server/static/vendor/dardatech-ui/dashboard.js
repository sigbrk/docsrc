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

  function mountAppearance({themeSelect, readingSelect, readingPanel, storagePrefix, defaultTheme = "system"}) {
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
    addOptions(themeSelect, [...themes, ...terminalPalettes]);
    themeSelect.value = stored(themeKey) || defaultTheme;
    if (themeSelect.selectedIndex === -1) themeSelect.value = defaultTheme;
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

  function bindSearchSuggestions(input, list, {suggest, choose}) {
    let matches = [], active = -1;
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-autocomplete", "list");
    input.setAttribute("aria-controls", list.id);
    list.setAttribute("role", "listbox");

    function close() {
      matches = [];
      active = -1;
      list.hidden = true;
      list.replaceChildren();
      input.setAttribute("aria-expanded", "false");
      input.removeAttribute("aria-activedescendant");
    }

    function refresh() {
      close();
      if (input.ownerDocument.activeElement !== input || !input.value.trim()) return;
      matches = suggest(input.value.trim());
      matches.forEach(({label, detail}, index) => {
        const row = append(list, "li");
        row.id = `${list.id}-${index}`;
        row.setAttribute("role", "option");
        row.setAttribute("aria-selected", "false");
        append(row, "span", label);
        if (detail) append(row, "span", detail).className = "search-suggestion-detail";
        row.addEventListener("mousedown", event => event.preventDefault());
        row.addEventListener("click", () => select(index));
      });
      list.hidden = !matches.length;
      input.setAttribute("aria-expanded", String(!list.hidden));
    }

    function select(index) {
      const match = matches[index];
      close();
      choose(match);
      input.focus({preventScroll:true});
    }

    input.addEventListener("focus", refresh);
    input.addEventListener("input", refresh);
    input.addEventListener("blur", close);
    input.addEventListener("keydown", event => {
      if (event.isComposing) return;
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        if (list.hidden) refresh();
        if (!matches.length) return;
        event.preventDefault();
        const offset = event.key === "ArrowDown" ? 1 : -1;
        active = active < 0 && offset < 0 ? matches.length - 1 : (active + offset + matches.length) % matches.length;
        for (const [index, option] of [...list.children].entries()) {
          option.setAttribute("aria-selected", String(index === active));
        }
        const option = list.children[active];
        input.setAttribute("aria-activedescendant", option.id);
        option.scrollIntoView({block:"nearest", inline:"nearest"});
      } else if (event.key === "Enter" && active >= 0) {
        event.preventDefault();
        select(active);
      } else if (event.key === "Escape" && !list.hidden) {
        event.preventDefault();
        close();
      }
    });
    close();
    return {refresh, close};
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
    let close = dialog.querySelector(":scope > button.dialog-close");
    if (!close) {
      close = append(dialog, "button", "×");
      close.type = "button";
      close.className = "dialog-close";
      close.setAttribute("aria-label", "Close");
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
    dialog.onclick = event => {
      if (!event.defaultPrevented && dialog.open &&
          (close.contains(event.target) || (startedOutside && isBackdrop(event)))) dismiss();
    };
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

  // Pointer and keyboard resizing share the same bounds and storage format.
  function bindSplitPane(container, handle, storageKey) {
    const win = container.ownerDocument.defaultView;
    let width = 41;
    function resize(value) {
      width = Math.min(60, Math.max(27, Math.round(value)));
      container.style.setProperty("--list-width", width + "%");
      handle.setAttribute("aria-valuenow", String(width));
      handle.setAttribute("aria-valuetext", width + "%");
    }
    function save() {
      try { win.localStorage.setItem(storageKey, String(width)); } catch {}
    }
    handle.tabIndex = 0;
    handle.setAttribute("role", "separator");
    handle.setAttribute("aria-orientation", "vertical");
    handle.setAttribute("aria-valuemin", "27");
    handle.setAttribute("aria-valuemax", "60");
    try { width = Number(win.localStorage.getItem(storageKey)) || width; } catch {}
    resize(width);
    handle.addEventListener("keydown", event => {
      const value = {ArrowLeft:width-2, ArrowRight:width+2, Home:27, End:60}[event.key];
      if (typeof value !== "number") return;
      event.preventDefault();
      resize(value);
      save();
    });
    handle.addEventListener("pointerdown", event => {
      if (event.button === 0) handle.setPointerCapture(event.pointerId);
    });
    handle.addEventListener("pointermove", event => {
      if (!handle.hasPointerCapture(event.pointerId)) return;
      const box = container.getBoundingClientRect();
      if (box.width) resize(100 * (event.clientX - box.left) / box.width);
    });
    handle.addEventListener("lostpointercapture", save);
    handle.addEventListener("dblclick", () => { resize(41); save(); });
  }

  window.DardaUI = Object.freeze({bindSplitPane, mountAppearance, bindSectionPicker, bindDisclosure, bindSearchSuggestions, openDialog, closeDialogs, createMeter, updateMeter});
})();
