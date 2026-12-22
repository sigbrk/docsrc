/* Shared browser behavior for dashboard.css. Load as a deferred classic script. */
(() => {
  const themes = [["system", "System"], ["light", "Light"], ["dark", "Dark"]];
  const terminalPalettes = [
    ["solarized", "Solarized"], ["tokyo-night", "Tokyo Night"], ["everforest", "Everforest"],
    ["rose-pine-moon", "Rosé Pine Moon"], ["solitude", "Solitude"], ["hackerman", "Hackerman"],
    ["ethereal", "Ethereal"], ["bloomberg", "Bloomberg"], ["terminal", "Terminal"],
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

  function mountAppearance({themeSelect, layoutSelect, readingSelect, readingPanel, storagePrefix, defaultTheme = "system"}) {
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
      if (palette) root.dataset.terminalPalette = value;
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

    if (layoutSelect) {
      const key = `${storagePrefix}-layout`;
      layoutSelect.replaceChildren();
      addOptions(layoutSelect, [["standard", "Standard"], ["console", "Console"]]);
      layoutSelect.value = stored(key) === "console" ? "console" : "standard";
      const applyLayout = () => { root.dataset.dashboardLayout = layoutSelect.value; };
      applyLayout();
      layoutSelect.addEventListener("change", () => {
        applyLayout();
        store(key, layoutSelect.value);
      });
    }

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

  // Only move the tab strip. scrollIntoView would also move the document.
  function bindTabVisibility(tabs) {
    function revealSelected() {
      if (tabs.scrollWidth <= tabs.clientWidth) return;
      const selected = tabs.querySelector('[role="tab"][aria-selected="true"]');
      if (!selected) return;
      const strip = tabs.getBoundingClientRect(), tab = selected.getBoundingClientRect();
      if (tab.left < strip.left || tab.right > strip.right)
        tabs.scrollLeft += (tab.left + tab.right - strip.left - strip.right) / 2;
    }
    new ResizeObserver(revealSelected).observe(tabs);
    return revealSelected;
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

  const labels = new Intl.Collator(undefined, {numeric:true, sensitivity:"base"});
  function cellValue(row, name, index) {
    const cell = row.cells[index];
    if (!cell) return null;
    if (cell.dataset.sortValue !== undefined) return cell.dataset.sortValue;
    const time = cell.querySelector("time[datetime]");
    return time ? Date.parse(time.dateTime) : cell.textContent.trim();
  }

  // Re-sort the original snapshot each time, including on ties and on reset.
  // A renderer can sort the full data set before applying a display limit.
  function bindTableSort(table, {
    order = [], multiple = false, onChange, value = cellValue,
    rows = [...table.tBodies[0].rows], render,
  } = {}) {
    table.classList.add("sortable-table");
    const show = render ?? (sorted => table.tBodies[0].replaceChildren(...sorted));
    const columns = new Map();
    for (const th of table.tHead.rows[0].cells) {
      const name = th.textContent.trim();
      if (!name || th.childElementCount) continue;
      th.scope = "col";
      th.textContent = "";
      const button = append(th, "button", name);
      button.type = "button";
      button.className = "table-sort";
      const indicator = append(button, "span");
      indicator.setAttribute("aria-hidden", "true");
      columns.set(name, {th, button, indicator});
      button.addEventListener("click", event => {
        const add = multiple && event.shiftKey;
        const i = order.findIndex(([key]) => key === name);
        const dir = order[i]?.[1];
        const next = add ? order.filter(([key]) => key !== name) : [];
        if (dir !== 1) next.splice(add && i >= 0 ? i : next.length, 0, [name, dir === -1 ? 1 : -1]);
        apply(next);
      });
    }
    function apply(next, initial = false) {
      order = next;
      for (const [name, {th, button, indicator}] of columns) {
        const i = order.findIndex(([key]) => key === name);
        const dir = order[i]?.[1];
        if (i === 0) th.setAttribute("aria-sort", dir === 1 ? "ascending" : "descending");
        else th.removeAttribute("aria-sort");
        indicator.textContent = dir ? (dir === 1 ? "↑" : "↓") + (order.length > 1 ? i + 1 : "") : "";
        button.title = (dir === 1 ? "Restore default order" : "Sort by " + name + (dir ? " ascending" : " descending")) +
          (multiple ? ". Shift-click to combine columns." : "");
      }
      if (order.length) {
        const keyed = rows.map(row => ({row, values:order.map(([name]) => {
          const key = value(row, name, columns.get(name)?.th.cellIndex);
          return key === "" || key === "—" || Number.isNaN(key) ? null : key;
        })}));
        keyed.sort((a, b) => {
          for (const [i, [, direction]] of order.entries()) {
            const x = a.values[i], y = b.values[i];
            if (x == null && y == null) continue;
            if (x == null || y == null) return x == null ? 1 : -1;
            const diff = typeof x === "number" && typeof y === "number" ? x - y : labels.compare(x, y);
            if (diff) return direction * diff;
          }
          return 0;
        });
        show(keyed.map(entry => entry.row));
      } else if (render || !initial) show(rows);
      if (!initial) onChange?.(order);
    }
    apply(order, true);
    return () => apply([]);
  }

  // Input order determines sibling order. Keep each subtree together even
  // when a sort puts the children before their parent.
  function renderTableTree(body, rows, {path, matches, render}) {
    const children = new Map();
    const visible = new Set();
    const parentPath = key => key.substring(0, key.lastIndexOf("/"));
    for (const row of rows) {
      const key = path(row);
      const parent = parentPath(key);
      if (!children.has(parent)) children.set(parent, []);
      children.get(parent).push(row);
      if (!matches || matches.has(row)) {
        let current = key;
        while (current && !visible.has(current)) {
          visible.add(current);
          current = parentPath(current);
        }
      }
    }
    const fragment = body.ownerDocument.createDocumentFragment();
    const columns = body.closest("table").tHead.rows[0].cells.length;
    function addGuide(entry, kind) {
      const line = append(entry, "span");
      line.className = "tree-guide " + kind;
      line.setAttribute("aria-hidden", "true");
    }
    function branch(parent, guides) {
      const siblings = children.get(parent)?.filter(row => visible.has(path(row))) || [];
      siblings.forEach((item, index) => {
        const key = path(item);
        const leaf = key.slice(key.lastIndexOf("/") + 1);
        const last = index === siblings.length - 1;
        const row = append(fragment, "tr");
        const cell = append(row, "td");
        cell.className = "tree-cell";
        const entry = append(cell, "div");
        entry.className = "tree-entry";
        for (const guide of guides) addGuide(entry, guide);
        if (parent) addGuide(entry, last ? "ends" : "forks");
        const label = append(entry, "div");
        label.className = "tree-label";
        label.title = key;
        if (!matches || matches.has(item)) render(row, label, item, leaf);
        else {
          cell.colSpan = columns;
          label.classList.add("tree-context");
          label.textContent = leaf;
        }
        if (children.get(key)?.some(row => visible.has(path(row)))) {
          label.dataset.branch = "";
          branch(key, parent ? [...guides, last ? "blank" : "continues"] : []);
        }
      });
    }
    branch("", []);
    body.replaceChildren(fragment);
  }

  // Keep a single focusable control at the end of the reader toolbar.
  function setReaderFullscreen(button, full) {
    const label = full ? "Exit fullscreen" : "Enter fullscreen";
    if (button.getAttribute("aria-label") === label && button.querySelector("svg")) return;
    button.setAttribute("aria-label", label);
    button.title = label + (full ? " (Esc)" : " (Enter)");
    const svg = button.ownerDocument.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    svg.classList.add("reader-fullscreen-icon");
    const path = svg.ownerDocument.createElementNS(svg.namespaceURI, "path");
    path.setAttribute("d", full ?
      "M3 9h6V3 M15 3v6h6 M21 15h-6v6 M9 21v-6H3" :
      "M3 9V3h6 M15 3h6v6 M21 15v6h-6 M9 21H3v-6");
    svg.append(path);
    button.replaceChildren(svg);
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

  function fitTextarea(textarea) {
    textarea.classList.add("fit-textarea");
    if (!textarea.placeholder) textarea.placeholder = " ";
  }

  function shortcutFromEvent(event) {
    const {key} = event;
    if (event.isComposing || !key || ["Alt", "AltGraph", "Control", "Meta", "Shift", "CapsLock", "NumLock",
      "ScrollLock", "Fn", "Tab", "Dead", "Process", "Unidentified"].includes(key)) return null;
    const letter = key.toLowerCase() !== key.toUpperCase();
    // Use the typed symbol for shortcuts such as ?, which already imply Shift.
    const shift = event.shiftKey && (key.length > 1 || key === " " || letter);
    const name = key === " " ? "Space" : key === "+" ? "Plus" : letter && key.length === 1 ? key.toLowerCase() : key;
    return [event.ctrlKey && "Control", event.altKey && "Alt", event.metaKey && "Meta", shift && "Shift", name]
      .filter(Boolean).join("+");
  }

  function captureViewScroll(root, {selector, key, inset = 0}) {
    const y = window.scrollY;
    const anchors = y ? [...root.querySelectorAll(selector)].map(element => {
      const rect = element.getBoundingClientRect();
      return {key:key(element), offset:rect.top - inset, bottom:rect.bottom, height:rect.height};
    }).filter(anchor => anchor.key && anchor.height && anchor.bottom > inset && anchor.offset + inset < window.innerHeight)
      .sort((a, b) => {
        const above = a.offset <= 0, otherAbove = b.offset <= 0;
        if (above !== otherAbove) return above ? -1 : 1;
        return above ? b.offset - a.offset : a.offset - b.offset;
      }).slice(0, 4).map(({key, offset}) => ({key, offset})) : [];
    return {y, anchors};
  }

  function restoreViewScroll(root, position, inset = 0) {
    let top = position?.y ?? 0;
    for (const anchor of position?.anchors ?? []) {
      const rect = root.querySelector(anchor.key)?.getBoundingClientRect();
      if (!rect?.height || rect.height <= -anchor.offset) continue;
      top = window.scrollY + rect.top - inset - anchor.offset;
      break;
    }
    window.scrollTo({top, behavior:"instant"});
  }

  window.DardaUI = Object.freeze({bindTableSort, renderTableTree, bindSplitPane, setReaderFullscreen, mountAppearance, bindSectionPicker, bindTabVisibility, bindDisclosure, bindSearchSuggestions, openDialog, closeDialogs, createMeter, updateMeter, fitTextarea, shortcutFromEvent, captureViewScroll, restoreViewScroll});
})();
