// The server owns the form validation, revisions and rendered state. A visit
// replaces the current view only after that same authenticated response arrives.
let generation = 0;
let pendingRead;
let pendingWrite;
let displayed = location.pathname + location.search;
const scrollPositions = new Map();
let entry = history.state?.reviewdEntry || 0;
let lastEntry = entry;
history.replaceState({...history.state, reviewdEntry: entry}, "");
history.scrollRestoration = "manual";
addEventListener("scroll", () => scrollPositions.set(entry, scrollY), {passive: true});

function pushEntry(url) {
  scrollPositions.set(entry, scrollY);
  entry = ++lastEntry;
  history.pushState({reviewdEntry: entry}, "", url);
}

function consoleRoute(url) {
  return url.origin === location.origin && !url.username && !url.password &&
    (["/", "/projets", "/configuration", "/configuration/gitlab", "/configuration/chatgpt"].includes(url.pathname) ||
     (url.pathname === "/fiche" && !url.searchParams.has("mr")));
}

function localError(form, message) {
  const notice = document.createElement("p");
  notice.className = "notice error";
  notice.setAttribute("role", "alert");
  notice.textContent = message;
  document.querySelectorAll(".notice.error").forEach(node => node.remove());
  if (form?.isConnected) form.after(notice);
  else document.querySelector("main .mast").after(notice);
}

const uncertain = () => document.documentElement.lang === "en"
  ? "Could not confirm the result. Refresh to check before trying again."
  : "Résultat non confirmé. Actualise pour vérifier avant de réessayer.";

function focusAfterSave(form, control) {
  if (!form || !control) return null;
  const inputs = form.elements;
  const action = inputs.namedItem("action")?.value;
  if (control.name === "language") {
    return () => {
      const chosen = document.querySelector(`.locale-links button[lang="${document.documentElement.lang}"]`);
      chosen?.focus({preventScroll: true});
      return chosen;
    };
  }
  if (action === "save-interval") {
    return () => {
      const clock = document.querySelector(".cadence-editor:not([hidden]) .clock");
      const next = clock || document.getElementById("edit-cadence");
      next?.focus({preventScroll: true});
      return next?.form || next;
    };
  }
  if (["enable-hook", "disable-hook"].includes(action)) {
    return () => {
      const next = document.querySelector('.project-options form:has(input[value="enable-hook"]) button, .project-options form:has(input[value="disable-hook"]) button');
      next?.focus({preventScroll: true});
      return next?.form;
    };
  }
  if (!["save-review-options", "save-routing", "pause-project", "resume-project"].includes(action)) return null;
  const monitoring = action === "pause-project" || action === "resume-project";
  const inOptions = !!form.closest(".project-options");
  const key = inputs.namedItem("key")?.value;
  const option = inputs.namedItem("option")?.value;
  const name = control.name;
  const value = control.value;
  return () => {
    for (const candidate of document.querySelectorAll("main form")) {
      const fields = candidate.elements;
      const other = fields.namedItem("action")?.value;
      if (monitoring ? !["pause-project", "resume-project"].includes(other) : other !== action) continue;
      if (fields.namedItem("key")?.value !== key || fields.namedItem("option")?.value !== option ||
          !!candidate.closest(".project-options") !== inOptions) continue;
      const field = name ? Array.from(fields).find(el => el.name === name && el.value === value)
                         : candidate.querySelector('button[role="switch"]');
      if (field) { field.focus({preventScroll: true}); return candidate; }
    }
    return null;
  };
}

function renderView(doc, url, mode, action, restoreFocus, error) {
  const route = url.pathname + url.search;
  const samePage = route === displayed;
  const sameLanguage = doc.documentElement.lang === document.documentElement.lang;
  const keepPosition = mode === "save" && samePage;
  const y = scrollY;
  const openSections = keepPosition ? Array.from(document.querySelectorAll("main details[open][id]:not([data-dialog])"), el => el.id) : [];
  // The review options share a revision within the section. Credential
  // routing also changes the revision used by the API key dialogs.
  const panel = action === "save-review-options" && ".project-options";
  const currentPanel = panel && document.querySelector(panel);
  const nextPanel = panel && doc.querySelector(panel);
  if (mode !== "pop" && url.href !== location.href) {
    if (mode === "save" && samePage) history.replaceState(history.state, "", url);
    else pushEntry(url);
  }
  displayed = route;
  document.title = doc.title;
  const errorNotice = doc.querySelector('main .notice[role="alert"]');
  if (keepPosition && sameLanguage && currentPanel && nextPanel) {
    document.querySelectorAll("main .notice").forEach(node => node.remove());
    currentPanel.replaceWith(nextPanel);
  } else {
    document.querySelectorAll("dialog.operator-dialog").forEach(node => node.remove());
    const main = document.querySelector("main");
    const draft = main.querySelector(".cadence-editor:not([hidden]) form");
    const editor = doc.querySelector(".cadence-editor");
    if (keepPosition && sameLanguage && draft && editor && action !== "save-interval") {
      editor.dataset.draft = "1";
      for (const name of ["interval", "clock", "revision"]) {
        editor.querySelector(`[name="${name}"]`).defaultValue = draft.elements.namedItem(name).value;
      }
    }
    main.replaceChildren(...doc.querySelector("main").childNodes);
    const nav = document.querySelector(".rail nav");
    if (!sameLanguage) {
      document.documentElement.lang = doc.documentElement.lang;
      for (const selector of [".rail", "#corner", ".app-footer"]) {
        document.querySelector(selector).replaceChildren(...doc.querySelector(selector).childNodes);
      }
    } else {
      const current = doc.querySelector(".rail nav [aria-current]")?.getAttribute("href");
      for (const link of nav.querySelectorAll("a")) {
        if (link.getAttribute("href") === current) link.setAttribute("aria-current", "page");
        else link.removeAttribute("aria-current");
      }
    }
    bindView();
  }
  for (const id of openSections) {
    const details = document.getElementById(id);
    if (details instanceof HTMLDetailsElement) details.open = true;
  }
  const focusedForm = keepPosition && restoreFocus?.();
  if (errorNotice && focusedForm) focusedForm.after(errorNotice);
  else if (errorNotice && !document.contains(errorNotice)) document.querySelector("main .mast").after(errorNotice);
  if (!focusedForm && !document.querySelector("dialog[open]")) focusDestination();
  if (mode === "pop") window.scrollTo(0, scrollPositions.get(entry) ?? 0);
  else if (keepPosition) window.scrollTo(0, y);
  else if (url.hash) document.getElementById(url.hash.slice(1))?.scrollIntoView();
  else window.scrollTo(0, 0);
  if (error && errorNotice && !focusedForm) errorNotice.scrollIntoView({block: "nearest"});
}

async function requestView(url, options, mode, sequence, context = {}) {
  const response = await fetch(url, {...options, credentials: "same-origin", mode: "same-origin",
                                     headers: {"X-Reviewd-View": "1"}, cache: "no-store"});
  if (context.action === "enable-hook" && options.method === "POST" && response.ok &&
      response.headers.get("Content-Disposition") === 'attachment; filename="reviewd-webhook.txt"') {
    const download = document.createElement("a");
    const address = URL.createObjectURL(await response.blob());
    download.href = address;
    download.download = "reviewd-webhook.txt";
    download.click();
    setTimeout(() => URL.revokeObjectURL(address), 1000);
    if (sequence === generation) await requestView(new URL(location.href), {}, mode, sequence, context);
    return;
  }
  const body = await response.text();
  if (sequence !== generation) return;
  const canonical = response.headers.get("Content-Location");
  if (!canonical || !response.headers.get("Content-Type")?.startsWith("text/html")) {
    if (!response.ok && response.headers.get("Content-Type")?.startsWith("text/plain") && body.length < 500) {
      localError(context.form, body.trim() || uncertain());
      return;
    }
    throw new Error("Unexpected console response");
  }
  const destination = new URL(options.method === "POST" && !response.redirected ? canonical : response.url, location.origin);
  if (!consoleRoute(destination)) throw new Error("Unexpected console route");
  if (mode !== "save") destination.hash = url.hash;
  else if (context.action === "enqueue" || context.action === "retry") {
    if (response.redirected) destination.hash = "review";
  } else if (context.action === "disable-hook" && destination.pathname === "/projets") destination.hash = "gitlab";
  else if (location.hash === "#gitlab" && destination.pathname === "/projets") destination.hash = "gitlab";
  const next = new DOMParser().parseFromString(body, "text/html");
  if (!next.querySelector("main .mast") || !next.querySelector(".rail nav")) throw new Error("Missing console view");
  if (!response.ok && mode === "save" && destination.pathname + destination.search !== displayed) {
    localError(context.form, next.querySelector('[role="alert"]')?.textContent || uncertain());
    return;
  }
  renderView(next, destination, mode, context.action, context.restoreFocus, !response.ok);
}

async function visit(url, mode) {
  const sequence = ++generation;
  pendingRead?.abort();
  const reader = new AbortController();
  pendingRead = reader;
  if (pendingWrite) await pendingWrite;
  if (sequence !== generation) return;
  try {
    await requestView(url, {signal: reader.signal}, mode, sequence);
  } catch (err) {
    if (sequence === generation && err.name !== "AbortError") location.assign(url);
  } finally {
    if (pendingRead === reader) pendingRead = null;
    if (sequence === generation) document.dispatchEvent(new Event("reviewd:render"));
  }
}

document.addEventListener("click", event => {
  if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.shiftKey || event.ctrlKey || event.altKey) return;
  const link = event.target.closest("a[href]");
  if (!link || link.target && link.target !== "_self" || link.hasAttribute("download")) return;
  const url = new URL(link.href);
  if (!consoleRoute(url) || url.hash.startsWith("#/")) return;
  if (url.pathname + url.search === displayed && url.hash) {
    const destination = document.getElementById(url.hash.slice(1));
    if (!destination || pendingRead || pendingWrite) return;
    event.preventDefault();
    if (location.href !== url.href) pushEntry(url);
    focusDestination();
    if (!document.querySelector("dialog[open]")) destination.scrollIntoView();
    return;
  }
  event.preventDefault();
  visit(url, "push");
});

let fragmentPosition;
addEventListener("popstate", event => {
  scrollPositions.set(entry, scrollY);
  fragmentPosition = scrollPositions.get(event.state?.reviewdEntry);
  if (event.state?.reviewdEntry == null) {
    entry = ++lastEntry;
    history.replaceState({...event.state, reviewdEntry: entry}, "");
  } else {
    entry = event.state.reviewdEntry;
    lastEntry = Math.max(lastEntry, entry);
  }
  if (location.pathname + location.search !== displayed || pendingWrite || pendingRead) {
    visit(new URL(location.href), "pop");
  }
});

addEventListener("hashchange", () => {
  if (!focusDestination || pendingRead || pendingWrite || location.pathname + location.search !== displayed) return;
  focusDestination();
  if (fragmentPosition !== undefined) window.scrollTo(0, fragmentPosition);
  fragmentPosition = undefined;
});

document.addEventListener("submit", event => {
  const form = event.target;
  const button = event.submitter;
  const action = form.elements.namedItem("action")?.value;
  if (event.defaultPrevented || form.method !== "post" || !action) return;
  const url = new URL(button?.getAttribute("formaction") || form.getAttribute("action"), location.href);
  if (url.origin !== location.origin || !["/settings", "/language"].includes(url.pathname)) return;
  event.preventDefault();
  if (pendingWrite) return;
  const sequence = ++generation;
  pendingRead?.abort();
  const body = new URLSearchParams(new FormData(form));
  if (button?.name) body.append(button.name, button.value);
  const control = button || document.activeElement;
  const restoreFocus = focusAfterSave(form, control);
  if (form.hasAttribute("data-autosubmit")) {
    form.querySelectorAll("input:checked, input[type=checkbox], input[type=radio]").forEach(el => { el.checked = el.defaultChecked; });
  }
  const controls = Array.from(document.querySelectorAll('form[method="post"] button:enabled, form[data-autosubmit] input:not([type="hidden"]):enabled'));
  for (const el of controls) el.disabled = true;
  form.setAttribute("aria-busy", "true");
  pendingWrite = requestView(url, {method: "POST", body}, "save", sequence, {action, form, restoreFocus})
    .catch(() => { if (sequence === generation) localError(form, uncertain()); })
    .finally(() => {
      pendingWrite = null;
      form.removeAttribute("aria-busy");
      for (const el of controls) if (el.isConnected) el.disabled = false;
      if (sequence === generation && control?.isConnected && document.activeElement === document.body)
        control.focus({preventScroll: true});
      if (sequence === generation) document.dispatchEvent(new Event("reviewd:render"));
    });
});
