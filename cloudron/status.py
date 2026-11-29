"""Cloudron ProxyAuth and SCIM protect the Reviewd operator interface."""

import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

ICON = Path(__file__).with_name("icon.png")
APP_DIR = Path(__file__).resolve().parent
if not (APP_DIR / "CloudronManifest.json").is_file():
    APP_DIR = APP_DIR.parent  # local checkout
SOCKET = "/run/reviewd-operator.sock"
APP_ORIGIN = os.environ.get("CLOUDRON_APP_ORIGIN", "")
PROXY_IP = os.environ.get("CLOUDRON_PROXY_IP", "")
SCIM_ORIGIN = os.environ.get("CLOUDRON_SCIM_ORIGIN", "")
SCIM_TOKEN = os.environ.get("CLOUDRON_SCIM_TOKEN", "")
CSRF_KEY = secrets.token_bytes(32)
WEBHOOK = "/gitlab/webhook"
# The browser never sends bookmark fragments to the server.
LEGACY_BOOKMARK = r"""const destinations = {
  "#/projets": "/projets", "#gitlab": "/projets#gitlab",
  "#/configuration": "/configuration", "#/connexions": "/configuration",
  "#/service/gitlab": "/configuration/gitlab", "#/service/chatgpt": "/configuration/chatgpt",
  "#chatgpt": "/configuration/chatgpt", "#cadence": "/configuration#cadence"
};
function openOldBookmark() {
  if (location.pathname !== "/") return;
  const fragment = location.hash;
  if (/^#\/fiche\/\d+(?:\/acces)?$/.test(fragment)) location.replace("/fiche/ancien-lien");
  else if (Object.hasOwn(destinations, fragment)) location.replace(destinations[fragment]);
}
addEventListener("hashchange", openOldBookmark);
openOldBookmark();"""
UI_SCRIPT = r"""const themeCookie = document.cookie.match(/(?:^|;\s*)reviewd_theme=(system|light|dark)(?:;|$)/);
const initialTheme = themeCookie ? themeCookie[1] : "system";
const colorScheme = matchMedia("(prefers-color-scheme: dark)");
let selectedTheme = initialTheme;
function paintTheme() {
  document.documentElement.dataset.theme = selectedTheme;
  document.documentElement.dataset.mode = selectedTheme === "system" ? (colorScheme.matches ? "dark" : "light") : selectedTheme;
}
paintTheme();
colorScheme.addEventListener("change", paintTheme);
let focusDestination;
function bindView() {
  const today = document.querySelector(".today");
  if (today) today.textContent = new Intl.DateTimeFormat(document.documentElement.lang, {
    weekday: "long", day: "numeric", month: "long", year: "numeric", timeZone: "UTC"
  }).format(new Date(today.dateTime + "T00:00:00Z"));
  document.querySelector(`.iconswitch input[value="${selectedTheme}"]`).checked = true;
  document.querySelectorAll("[data-usage-period]").forEach(button => {
    button.addEventListener("click", () => {
      const usage = button.closest(".usage");
      usage.querySelectorAll("[data-usage-period]").forEach(item => item.setAttribute("aria-pressed", String(item === button)));
      usage.querySelectorAll("[data-usage-values]").forEach(item => { item.hidden = item.dataset.usageValues !== button.dataset.usagePeriod; });
    });
  });
  const dialogs = new Map();
  document.querySelectorAll("details[data-dialog]").forEach(details => {
    const content = details.querySelector(":scope > .dialog-body");
    const summary = details.querySelector(":scope > summary");
    if (!content || !summary || typeof HTMLDialogElement === "undefined") return;
    const dialog = document.createElement("dialog");
    const heading = content.querySelector("h2[id]");
    if (heading) dialog.setAttribute("aria-labelledby", heading.id);
    dialog.className = "operator-dialog";
    dialog.append(content);
    document.body.append(dialog);
    let opener = summary;
    let closeButtons = content.querySelectorAll("[data-dialog-close]");
    if (!closeButtons.length) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "act";
      button.dataset.dialogClose = "";
      button.textContent = details.dataset.closeLabel || (document.documentElement.lang === "en" ? "Close" : "Fermer");
      const submit = content.querySelector('form button:not([type]), form button[type="submit"]');
      if (submit && content.querySelectorAll("form").length === 1) {
        const actions = document.createElement("div");
        actions.className = "actions";
        submit.before(actions);
        actions.append(button, submit);
      } else content.append(button);
      closeButtons = [button];
    }
    closeButtons.forEach(button => { button.hidden = false; button.addEventListener("click", () => dialog.close()); });
    const keyField = dialog.querySelector('input[name="api_key"]:enabled');
    const keySubmit = keyField?.form.querySelector('button[type="submit"]');
    const updateKeySubmit = () => { keySubmit.disabled = !keyField.value.trim(); };
    if (keySubmit) keyField.addEventListener("input", updateKeySubmit);
    const open = source => {
      opener = source || document.querySelector(`[data-dialog-open="${details.dataset.dialog}"]`) || summary;
      if (keySubmit) updateKeySubmit();
      if (!dialog.open) dialog.showModal();
      const first = dialog.querySelector('input:not([type="hidden"]):not([disabled]), button:not([disabled])');
      if (first) first.focus();
      if (first?.matches("input[data-select-on-open]")) first.select();
    };
    const start = source => {
      const catalog = content.querySelector("form[data-catalog-search]");
      if (details.dataset.autoload === "1" && catalog) {
        details.dataset.autoload = "0";
        open(source);
        catalog.requestSubmit();
        return;
      }
      open(source);
    };
    dialog.addEventListener("close", () => {
      dialog.querySelectorAll('input[type="password"]').forEach(input => { input.value = ""; });
      details.open = false;
      if (opener?.isConnected) opener.focus();
    });
    dialog.querySelectorAll('a[href="/projets#gitlab"]').forEach(link => {
      link.addEventListener("click", () => dialog.close());
    });
    summary.addEventListener("click", event => { event.preventDefault(); start(summary); });
    document.querySelectorAll("[data-dialog-open]").forEach(link => {
      if (link.dataset.dialogOpen === details.dataset.dialog) link.addEventListener("click", event => { event.preventDefault(); start(link); });
    });
    const sources = content.querySelectorAll("[data-enroll-source]");
    const showSource = () => {
      const chosen = content.querySelector("[data-enroll-source]:checked")?.value;
      content.querySelectorAll("[data-enroll-variant]").forEach(item => { item.hidden = item.dataset.enrollVariant !== chosen; });
    };
    if (sources.length) { sources.forEach(input => input.addEventListener("change", showSource)); showSource(); }
    dialogs.set(details.id, start);
    if (details.open) { details.open = false; start(); }
  });
  const editor = document.querySelector(".cadence-editor");
  if (editor) {
    const toggle = document.getElementById("edit-cadence");
    const seconds = editor.querySelector('[name="interval"]');
    const clock = editor.querySelector(".clock");
    const slider = editor.querySelector('[type="range"]');
    const format = value => Math.floor(value / 60) + ":" + String(value % 60).padStart(2, "0");
    function displaySeconds() {
      clock.value = seconds.value && Number.isInteger(Number(seconds.value)) ? format(Number(seconds.value)) : seconds.value;
      slider.value = seconds.value;
    }
    function readClock() {
      const value = clock.value.trim();
      const match = /^(\d{1,3}):([0-5]\d)$/.exec(value);
      seconds.value = match ? String(Number(match[1]) * 60 + Number(match[2])) : (/^\d+$/.test(value) ? value : "");
      const valid = seconds.value !== "" && Number(seconds.value) >= 60 && Number(seconds.value) <= 3600;
      clock.setCustomValidity(valid ? "" : clock.dataset.error);
      clock.setAttribute("aria-invalid", String(!valid));
      slider.value = seconds.value;
      if (valid) {
        slider.style.setProperty("--fill", `${100 * (Number(seconds.value) - 60) / 3540}%`);
        slider.setAttribute("aria-valuetext", format(Number(seconds.value)));
      }
    }
    if (!clock.defaultValue) displaySeconds();
    seconds.type = "hidden";
    seconds.parentElement.hidden = true;
    clock.disabled = false;
    editor.querySelector(".clock-controls").hidden = false;
    readClock();
    const showEditor = open => {
      toggle.setAttribute("aria-expanded", String(open));
      toggle.closest(".cadence-summary").hidden = open;
      editor.hidden = !open;
      clock.disabled = !open;
    };
    toggle.hidden = false;
    showEditor(editor.dataset.draft === "1" || location.hash === "#cadence");
    toggle.addEventListener("click", () => {
      showEditor(editor.hidden);
      if (!editor.hidden) slider.focus();
    });
    clock.addEventListener("input", readClock);
    slider.addEventListener("input", () => { seconds.value = slider.value; displaySeconds(); readClock(); });
  }
  focusDestination = () => {
    const section = location.hash ? document.getElementById(location.hash.slice(1)) : null;
    if (section && dialogs.has(section.id)) { dialogs.get(section.id)(); return; }
    for (let container = section?.closest("details"); container; container = container.parentElement?.closest("details")) container.open = true;
    if (section instanceof HTMLDetailsElement) section.open = true;
    if (section?.id === "chatgpt") { const details = section.querySelector("details"); if (details) details.open = true; }
    if (section?.id === "review" || section?.id === "review-tools") section.scrollIntoView({block: "start"});
    const destination = (section && (section.matches("h2,h3") ? section : section.querySelector("h2,summary"))) || document.querySelector("main h1");
    if (destination) { destination.setAttribute("tabindex", "-1"); destination.focus({preventScroll: true}); }
  };
}
addEventListener("DOMContentLoaded", () => {
  bindView();
  if (location.hash) requestAnimationFrame(focusDestination);
  else focusDestination();
  document.addEventListener("change", event => {
    if (event.target.matches(".iconswitch input")) {
      selectedTheme = event.target.value;
      paintTheme();
      document.cookie = `reviewd_theme=${selectedTheme}; Path=/; Max-Age=31536000; Secure; SameSite=Lax`;
    }
    if (event.target.matches("form[data-autosubmit] input")) event.target.form.requestSubmit();
  });
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape") return;
    if (document.querySelector("dialog[open]")) return;
    const details = document.activeElement.closest("details[open]");
    if (details) {
      details.open = false;
      details.querySelector(":scope > summary").focus();
      event.preventDefault();
    } else {
      const back = document.querySelector("[data-escape-return]");
      if (back) { back.click(); event.preventDefault(); }
    }
  });
});""" + "\n" + Path(__file__).with_name("navigation.js").read_text(encoding="utf-8")
LANGUAGE = ContextVar("reviewd_language", default="fr")
CURRENT_OPERATOR = ContextVar("reviewd_operator", default="")


def tr(fr, en):
    """Translate operator-owned labels, leaving values from GitLab untouched."""
    return en if LANGUAGE.get() == "en" else fr


# Only exact, operator-owned service messages are translated. Unknown messages
# pass through unchanged; they may contain data returned by GitLab.
SERVICE_ERRORS_EN = {
    "Le jeton GitLab de ce projet a expiré. Renouvelle-le avant de reprendre.": "This project's GitLab token has expired. Renew it before resuming.",
    "Le jeton GitLab de ce projet est révoqué. Renouvelle-le avant de reprendre.": "This project's GitLab token has been revoked. Renew it before resuming.",
    "Termine la connexion ChatGPT avant de surveiller ce projet.": "Finish signing in to ChatGPT before monitoring this project.",
    "Vérifie l’accès Codex avant de surveiller ce projet.": "Check the Codex connection before monitoring this project.",
    "Impossible de vérifier la fiche GitLab. Vérifie l’accès au projet.": "Could not verify the GitLab project card. Check project access.",
    "Impossible de charger les MR. Vérifie le jeton et l’accès au projet GitLab.": "Could not load MRs. Check the token and GitLab project access.",
    "La file est pleine ou la MR n’est plus accessible. Actualise avant de réessayer.": "The queue is full or the MR is no longer accessible. Refresh before retrying.",
    "Impossible d’activer la commande. Vérifie l’accès au projet GitLab.": "Could not enable the command. Check GitLab project access.",
    "Vérifie l’adresse GitLab, le chemin du projet privé et le jeton de son bot.": "Check the GitLab address, private project path and bot token.",
    "GitLab n’a pas confirmé le nouveau jeton du même bot pour ce projet.": "GitLab did not confirm the new token for the same bot on this project.",
    "GitLab n’a pas confirmé l’accès à ce projet privé. Vérifie le jeton choisi et réessaie.": "GitLab did not confirm access to this private project. Check the selected token and retry.",
    "L’intervalle n’a pas pu être enregistré. Vérifie la valeur et réessaie.": "The interval could not be saved. Check the value and retry.",
    "Vérifie l’adresse GitLab et le jeton du bot de groupe.": "Check the GitLab address and group bot token.",
    "Impossible de charger les projets. Vérifie le jeton partagé et l’accès à GitLab.": "Could not load projects. Check the shared token and GitLab access.",
    "La sélection a changé ou dépasse la limite de projets. Recharge la liste.": "The selection changed or exceeds the project limit. Reload the list.",
    "Retire les projets qui utilisent le jeton partagé avant de le retirer.": "Remove the projects using the shared token before removing it.",
    "La session ChatGPT n’a pas pu être vérifiée. Réessaie ou reconnecte-la.": "The ChatGPT session could not be verified. Retry or reconnect it.",
    "Codex n’a pas pu déconnecter la session ChatGPT.": "Codex could not disconnect the ChatGPT session.",
    "L’action n’a pas pu être effectuée.": "The action could not be completed.",
    "Le projet ou l’instance GitLab a changé. Ouvre sa fiche actuelle avant de réessayer.": "The project or GitLab instance changed. Open its current card before retrying.",
    "Les dix places sont occupées. Retire un projet avant de réessayer.": "All ten slots are occupied. Remove a project before retrying.",
    "Le projet est déjà inscrit ou son chemin est déjà utilisé.": "The project is already enrolled or its path is already in use.",
    "Le jeton de groupe est absent ou a changé. Actualise et vérifie l’accès avant de réessayer.": "The group token is missing or changed. Refresh and check access before retrying.",
    "Ce jeton dédié a changé depuis l’ouverture de la fiche. Vérifie son état avant de réessayer.": "This project token changed since the card was opened. Check its status before retrying.",
    "L’inscription n’a pas pu être effectuée.": "The enrollment could not be completed.",
    "Une revue à la demande est en cours. Réessaie après sa fin.": "A requested review is running. Retry after it finishes.",
    "Ce projet ne fait plus partie de la sélection.": "This project is no longer in the selection.",
    "Une publication GitLab est en cours. Réessaie après sa fin.": "A GitLab publication is in progress. Retry after it finishes.",
    "La sélection de collecte a changé. Vérifie son état avant de réessayer.": "The collection selection changed. Check its status before retrying.",
    "Vérifie les publications GitLab en attente avant de reprendre.": "Check pending GitLab publications before resuming.",
    "L’usage Codex inclus est indisponible ou n’a pas pu être vérifié.": "Included Codex usage is unavailable or could not be verified.",
    "Confirme la reprise après restauration avant de demander une revue.": "Confirm resumption after restore before requesting a review.",
    "Attends la confirmation de l’arrêt de la revue précédente avant de réessayer.": "Wait for confirmation that the previous review stopped before retrying.",
    "Termine la connexion ChatGPT avant de demander une revue.": "Finish connecting ChatGPT before requesting a review.",
    "Vérifie la connexion ChatGPT avant de relancer une revue.": "Check the ChatGPT connection before retrying a review.",
    "Vérifie les publications GitLab après la restauration avant de reprendre.": "Check GitLab publications after the restore before resuming.",
    "La sélection GitLab a changé. Actualise les projets à surveiller.": "The GitLab selection changed. Refresh the projects to monitor.",
    "Vérifie le jeton de chaque projet GitLab sélectionné.": "Check the token for each selected GitLab project.",
    "La collecte est déjà activée.": "Collection is already active.",
    "Reviewd n’a pas pu terminer l’action. Vérifie les réglages et réessaie.": "Reviewd could not complete the action. Check the settings and retry.",
}
SERVICE_ERRORS_FR = {
    "Another login is active or the one-minute cooldown has not elapsed.": "Une autre connexion est active ou le délai d’une minute n’est pas écoulé.",
    "OpenAI did not start device authorization in time.": "OpenAI n’a pas démarré l’autorisation de l’appareil à temps.",
    "OpenAI device authorization could not start. Check the device code setting in ChatGPT Security.": "L’autorisation de l’appareil OpenAI n’a pas pu démarrer. Vérifie le réglage du code d’appareil dans la sécurité ChatGPT.",
    "Pause polling before changing credentials or enrollment.": "Suspends la collecte avant de modifier les accès ou les inscriptions.",
    "A review or account operation is already running.": "Une revue ou une opération sur le compte est déjà en cours.",
    "No device authorization is pending for this operator.": "Aucune autorisation d’appareil n’est en attente pour cet opérateur.",
}


def service_error(message):
    return (SERVICE_ERRORS_EN if LANGUAGE.get() == "en" else SERVICE_ERRORS_FR).get(message, message)


def installed_versions():
    """Read package metadata; never execute the build scripts at runtime."""
    try:
        manifest = json.loads((APP_DIR / "CloudronManifest.json").read_text())
        package, reviewd = (str(manifest[key]) for key in ("version", "upstreamVersion"))
    except (OSError, ValueError, KeyError, TypeError):
        package = reviewd = "—"
    try:
        codex = str(json.loads((APP_DIR / "codex" / "codex-package.json").read_text())["version"])
    except (OSError, ValueError, KeyError, TypeError):
        codex = "—"
    return package, reviewd, codex
LEGACY_NOTICE = "Lien de fiche ambigu. Cet ancien index ne précise ni l’instance GitLab ni le projet. Ouvre la fiche depuis les projets inscrits."
UNBOUND_HISTORY = "Identité GitLab non vérifiable pour cet historique ancien."
REASONS = {
    "published": "Publiée dans GitLab",
    "already-reviewed": "Cette révision a déjà été revue",
    "interrupted": "Revue interrompue",
    "unavailable": "Le service de revue n’a pas pu démarrer. Vérifie la session ChatGPT.",
    "revision": "La MR ou sa révision GitLab est indisponible ou a changé.",
    "gitlab-target": "MR ou projet GitLab introuvable.",
    "gitlab-access": "GitLab a refusé l’accès. Vérifie le jeton et les droits du projet.",
    "gitlab-rate": "Limite GitLab atteinte. Réessaie dans quelques minutes.",
    "gitlab-unavailable": "GitLab est momentanément inaccessible.",
    "review-failed": "La revue a échoué. Vérifie ChatGPT et réessaie.",
    "publication-uncertain": "GitLab n’a pas confirmé la publication. La relance vérifiera les commentaires existants.",
    "expiry-unknown": "Date d’expiration indisponible dans GitLab.",
    "identity": "Identité GitLab à vérifier.",
    "bot": "Bot GitLab manquant.",
    "group-missing": "Jeton de groupe déconnecté.",
    "group-access": "Jeton de groupe refusé par GitLab. Vérifie ou renouvelle le jeton.",
    "token-missing": "Jeton dédié manquant.",
    "token-expired": "Jeton GitLab expiré.",
    "token-revoked": "GitLab signale que le jeton est inactif ou révoqué.",
    "outside": "Projet hors sélection de collecte.",
    "restore": "Reprise à confirmer après restauration.",
    "global-pause": "Collecte globale suspendue.",
    "chatgpt": "Connexion ChatGPT à vérifier.",
    "quota": "Usage Codex inclus indisponible.",
    "poller-stopped": "Collecteur arrêté. Nouvelle tentative prévue.",
    "awaiting-scan": "En attente d’un passage GitLab du collecteur actif.",
}
REASONS_EN = {
    "published": "Published in GitLab", "already-reviewed": "This revision was already reviewed",
    "interrupted": "Review interrupted", "unavailable": "The review service could not start. Check the ChatGPT session.",
    "revision": "The GitLab MR or revision is unavailable or has changed.",
    "gitlab-target": "GitLab MR or project not found.",
    "gitlab-access": "GitLab denied access. Check the token and project permissions.",
    "gitlab-rate": "GitLab rate limit reached. Try again in a few minutes.",
    "gitlab-unavailable": "GitLab is temporarily unavailable.",
    "review-failed": "The review failed. Check ChatGPT and try again.",
    "publication-uncertain": "GitLab did not confirm publication. A retry will check existing comments.",
    "expiry-unknown": "GitLab did not provide an expiry date.", "identity": "Check GitLab identity.",
    "bot": "GitLab bot missing.", "group-missing": "Group token disconnected.",
    "group-access": "GitLab rejected the group token. Check or renew it.", "token-missing": "Project token missing.",
    "token-expired": "GitLab token expired.", "token-revoked": "GitLab reports the token is inactive or revoked.",
    "outside": "Project outside the collection selection.", "restore": "Confirm resumption after restore.",
    "global-pause": "Collection paused globally.", "chatgpt": "Check the ChatGPT connection.",
    "quota": "Included Codex usage unavailable.", "poller-stopped": "Collector stopped. A retry is scheduled.",
    "awaiting-scan": "Waiting for a GitLab scan by the active collector.",
}


def reason(key, default=""):
    return (REASONS_EN if LANGUAGE.get() == "en" else REASONS).get(key, default)


def auth_label(auth):
    fr, mood = AUTH_LABELS[auth]
    en = {"connected": "Connected", "disconnected": "Disconnected", "authorizing": "Connecting",
          "expired": "Connection needs attention"}[auth]
    return tr(fr, en), mood
ACTIONS = {"connect", "cancel", "refresh", "disconnect", "save", "remove", "remove-project", "reenroll", "enable", "pause",
           "pause-project", "resume-project", "renew-project", "save-review-options", "save-origin",
           "save-routing", "save-api-key", "remove-api-key", "check-gitlab",
           "save-shared", "remove-shared", "browse-projects", "enroll-projects",
           "list-mrs", "enqueue", "retry", "enable-hook", "disable-hook", "confirm-restore",
           "verify-legacy-enrollment", "retire-legacy-enrollment", "save-interval"}
PROJECT_ACTIONS = {"reenroll", "renew-project", "pause-project", "resume-project", "remove-project", "save-review-options"}
AUTH_LABELS = {
    "connected": ("Connecté", ""),
    "disconnected": ("Déconnecté", "idle"),
    "authorizing": ("Connexion en cours", "attention"),
    "expired": ("Connexion à vérifier", "attention"),
}
PAGES = {
    "/": "Accueil",
    "/projets": "Projets",
    "/configuration": "Configuration",
    "/configuration/gitlab": "GitLab",
    "/configuration/chatgpt": "ChatGPT",
}
ACTION_PAGES = {
    **dict.fromkeys({"save-routing", "save-api-key", "remove-api-key", "save-interval"}, "/configuration"),
    **dict.fromkeys({"connect", "cancel", "refresh", "disconnect"}, "/configuration/chatgpt"),
    **dict.fromkeys({"save-origin", "save-shared", "remove-shared", "check-gitlab"}, "/configuration/gitlab"),
    **dict.fromkeys({"list-mrs", "enqueue", "retry"}, "/"),
}
SPECIAL_RESULTS = {"browse-projects", "list-mrs", "enqueue", "retry", "enable-hook", "disable-hook", "verify-legacy-enrollment"}

COMPAT_STYLE = """
:root {
    color-scheme: light;
    --ground: #f7f7f5; --paper: #fff; --ink: #232527; --muted: #575b5e; --line: #d6d7d5;
    --rail: #eeefed; --nav: #dedfda; --accent: #724d19; --mark: #262729; --mark-ink: #e5bf85;
    --live: #f8f1e3; --live-ink: #2e281f; --live-rule: #d6c6ab; --tile: #eff0ed;
    --ok: #365f44; --danger: #982e25; --control: #767a77;
}
:root[data-theme=dark] {
    color-scheme: dark;
    --ground: #191b1e; --paper: #222529; --ink: #f2f1ec; --muted: #b3b5b5; --line: #414449;
    --rail: #141619; --nav: #333639; --accent: #e0bc87; --mark: #e5bf85; --mark-ink: #262421;
    --live: #32302d; --live-ink: #fff7eb; --live-rule: #696055; --tile: #303236;
    --ok: #a3c9af; --danger: #ffb4a7; --control: #858a90;
}
@media (prefers-color-scheme: dark) {
    :root:not([data-theme=light]) {
        color-scheme: dark;
        --ground: #191b1e; --paper: #222529; --ink: #f2f1ec; --muted: #b3b5b5; --line: #414449;
        --rail: #141619; --nav: #333639; --accent: #e0bc87; --mark: #e5bf85; --mark-ink: #262421;
        --live: #32302d; --live-ink: #fff7eb; --live-rule: #696055; --tile: #303236;
        --ok: #a3c9af; --danger: #ffb4a7; --control: #858a90;
    }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--ground); color: var(--ink); font: 15px/1.45 Inter, -apple-system, BlinkMacSystemFont, "Helvetica Neue", sans-serif; }
h1, h2, h3, p, dt, dd, dl { margin: 0; overflow-wrap: anywhere; }
h1 { font-size: clamp(36px, 3.4vw, 56px); line-height: 1.02; letter-spacing: -.047em; }
h1:focus, h2[tabindex="-1"]:focus { outline: none; }
h2 { font-size: 20px; line-height: 1.18; letter-spacing: -.035em; }
h3 { font-size: 16px; }
a { color: var(--accent); text-underline-offset: 3px; }
a, li, summary, code { overflow-wrap: anywhere; }
svg { width: 24px; height: 24px; flex: none; vertical-align: middle; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 3px; }
.frame { display: grid; grid-template-columns: 220px minmax(0, 1fr); min-height: 100svh; }
.rail { background: var(--rail); border-right: 1px solid var(--line); display: flex; flex-direction: column; position: sticky; top: 0; height: 100svh; padding: 32px 16px 22px; }
.brand { display: inline-flex; align-self: flex-start; align-items: center; gap: 12px; margin-left: 8px; font-size: 31px; line-height: 1; font-weight: 700; letter-spacing: -1.35px; color: var(--ink); text-decoration: none; }
.mark { width: 46px; height: 46px; display: grid; place-items: center; border-radius: 10px; background: var(--mark); color: var(--mark-ink); }
.mark svg { width: 32px; height: 32px; stroke-width: 2.25; }
.rail nav { display: grid; gap: 6px; margin-top: 49px; }
.rail nav a { min-height: 49px; display: flex; align-items: center; gap: 14px; padding: 10px 15px; border-radius: 6px; color: var(--muted); font-weight: 600; text-decoration: none; }
.rail nav svg { width: 25px; height: 25px; }
.rail nav a:hover, .rail nav [aria-current=page] { background: var(--nav); color: var(--ink); }
.rail nav [aria-current=page] { box-shadow: inset 3px 0 var(--accent); }
.operator { border-top: 1px solid var(--line); display: flex; align-items: center; gap: 10px; margin-top: auto; padding: 18px 5px 0; font-size: 13px; }
.avatar { width: 36px; height: 36px; display: grid; place-items: center; border: 1px solid var(--control); border-radius: 50%; }
.avatar svg { width: 17px; height: 17px; }
.page-column { display: flex; flex-direction: column; min-width: 0; }
main { width: 100%; max-width: 1420px; margin: 0 auto; padding: clamp(26px,3vw,46px) clamp(23px,3.5vw,60px) 30px; flex: 1 0 auto; min-width: 0; }
.mast, .section-head, .actions, .row, .brand-line { display: flex; align-items: center; gap: 10px; }
.mast, .section-head, .row { justify-content: space-between; }
.mast { flex-wrap: wrap; margin-bottom: 26px; align-items: flex-end; gap: 8px 16px; }
.mast > div, .row > *, .minw { min-width: 0; }
.caption, .empty, time, .event-meta, .hint { color: var(--muted); }
.caption { font-size: 14px; margin-top: 4px; }
.watch { display: grid; justify-items: end; gap: 2px; font-size: 12px; color: var(--muted); }
.metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 100px), 1fr)); border-block: 1px solid var(--line); padding: 15px 0; margin: 0 0 27px; }
.metric { min-width: 0; padding: 1px 20px; border-left: 1px solid var(--line); }
.metric:first-child { border: 0; padding-left: 0; }
.metric dt { font-size: 13px; color: var(--muted); font-weight: 600; }
.metric dd { font-size: clamp(29px,3vw,45px); line-height: 1.15; font-weight: 700; letter-spacing: -.055em; font-variant-numeric: tabular-nums; }
.dashboard, .pair { display: grid; grid-template-columns: minmax(0,1.18fr) minmax(0,1fr); gap: 20px; align-items: stretch; }
.pair { grid-template-columns: repeat(2,minmax(0,1fr)); gap: 16px; }
.panel { min-width: 0; padding: 18px; background: var(--paper); border: 1px solid var(--line); border-radius: 8px; }
.section-head { flex-wrap: wrap; margin-bottom: 12px; }
.section-head > a, .live-foot a, .more { font-size: 13px; font-weight: 600; color: var(--accent); text-decoration: none; }
.section-head > a:hover, .live-foot a:hover, .more:hover { text-decoration: underline; }
.section-head a svg, .live-foot svg, .more svg { width: 16px; height: 16px; }
.live { display: flex; flex-direction: column; min-width: 0; min-height: 238px; border: 1px solid var(--live-rule); border-radius: 8px; padding: 22px 25px 17px; background: var(--live); color: var(--live-ink); }
.live-label { font-size: 14px; font-weight: 650; display: flex; align-items: center; gap: 8px; color: var(--accent); }
.live-label svg { width: 22px; height: 22px; }
.live h2 { font-size: clamp(23px,2.3vw,36px); letter-spacing: -.045em; margin: 4px 0 16px; }
.live .ref { margin-top: 17px; font: 12px/1.4 ui-monospace, monospace; }
.live-foot { border-top: 1px solid var(--live-rule); margin-top: auto; padding-top: 13px; display: flex; align-items: baseline; justify-content: space-between; gap: 8px; flex-wrap: wrap; font-size: 12px; }
.live-foot a { color: var(--live-ink); }
.chip { display: inline-flex; align-items: center; gap: 7px; font-size: 12px; font-weight: 600; color: var(--ok); }
.chip::before { content: ""; flex: none; width: 7px; height: 7px; border-radius: 50%; background: currentColor; }
.chip.idle { color: var(--muted); }.chip.attention { color: var(--accent); }
.repositories, .stream { list-style: none; padding: 0; margin: 0; }
.row { padding: 10px 0; border-top: 1px solid var(--line); flex-wrap: wrap; }
.row strong { display: block; overflow-wrap: anywhere; }
.event-meta, .hint, .empty { font-size: 13px; }.hint { margin: 5px 0; }
.project-icon, .provider-icon { display: grid; place-items: center; flex: none; }
.project-icon { width: 42px; height: 42px; background: var(--tile); border: 1px solid var(--line); color: var(--muted); border-radius: 6px; }
.project-icon svg { width: 27px; height: 27px; }.provider-icon svg { width: 33px; height: 33px; }
.project-name { display: flex; align-items: center; gap: 11px; min-width: 0; }
.project-name > div { min-width: 0; overflow-wrap: anywhere; }.project-name a, .history-row a { color: var(--ink); text-decoration: none; font-weight: 600; }
.project-name a:hover, .history-row a:hover { text-decoration: underline; }
.project-list .row { flex-wrap: nowrap; justify-content: flex-start; }.project-list .chip { margin-left: auto; }
.history-panel, .after, .section-title { margin: 24px 0 0; }.section-title { margin-bottom: 12px; }
.history-row { display: grid; grid-template-columns: minmax(80px,.7fr) minmax(90px,.85fr) minmax(100px,1.4fr) minmax(85px,auto); gap: 12px; align-items: baseline; padding: 10px 2px; border-bottom: 1px solid var(--line); font-size: 13px; overflow-wrap: anywhere; }
.history-row > * { min-width: 0; }.history-row time { font-size: 12px; }.history-row > :last-child { text-align: right; }.history-heading { color: var(--muted); font-size: 11px; font-weight: 650; }
.history-table { width: 100%; border-collapse: collapse; table-layout: fixed; }
.history-table tr { display: table-row; }.history-table th, .history-table td { text-align: left; padding: 8px 4px; vertical-align: top; }
.history-table th:first-child { width: 21%; }.history-table th:nth-child(2) { width: 20%; }.history-table th:last-child { width: 21%; }
.row-details { width: 100%; }.row-details details { margin: 0; padding: 0; border: 0; }.row-details summary { font-weight: 500; font-size: 12px; }
.activity-summary .metrics { grid-template-columns: repeat(2,minmax(0,1fr)); border: 0; gap: 12px 0; margin: 0; padding: 0; }
.activity-summary .metric:nth-child(odd) { padding-left: 0; border: 0; }
.today { display: inline-block; }.today::first-letter { text-transform: uppercase; }.live > h2 { margin-top: 12px; }
.service-card { position: relative; }.service-card .more::after { content: ""; position: absolute; inset: 0; border-radius: 8px; }
.service-card:focus-within { outline: 2px solid var(--accent); outline-offset: 2px; }
.service-card h2, .service-disclosure h2 { margin: 0; }.service-disclosure { border: 0; padding: 0; margin: 0; }
.service-disclosure > summary { display: block; list-style: none; color: var(--ink); }.service-disclosure > summary::-webkit-details-marker { display: none; }
.service-disclosure .card-foot, .service-card .card-foot { margin-top: 14px; }
.service-disclosure .caption { display: block; margin-top: 12px; }.service-title { font-size: 20px; letter-spacing: -.035em; }
.service-disclosure[open] > summary { padding-bottom: 12px; margin-bottom: 12px; border-bottom: 1px solid var(--line); }
.project-actions { display: flex; gap: 9px; align-items: center; flex-wrap: wrap; }
.project-actions .pause-inline { background: transparent; color: var(--accent); padding: 5px 0; display: inline-flex; gap: 7px; align-items: center; }
.pause-inline::before { content: ""; width: 26px; height: 15px; border-radius: 12px; background: radial-gradient(circle at 18px 50%, var(--paper) 4px, transparent 5px), var(--accent); }
.project-actions .more { color: var(--muted); }
.section-title + .pair, .after { margin-bottom: 12px; }
.section-head .action-link { color: var(--mark-ink); }
.actions { flex-wrap: wrap; margin-top: 10px; }
input, select, button { font: inherit; }label { display: block; font-weight: 600; }
input:not([type=radio]):not([type=checkbox]):not([type=hidden]):not([type=range]), select { width: 100%; margin: 5px 0 10px; border: 1px solid var(--control); background: var(--paper); color: var(--ink); padding: 8px 10px; border-radius: 5px; }
button, .action-link { display: inline-block; border: 1px solid transparent; border-radius: 5px; padding: 8px 12px; font-size: 13px; line-height: 1.25; font-weight: 600; color: var(--mark-ink); background: var(--mark); cursor: pointer; text-decoration: none; }
button:hover, .action-link:hover { filter: brightness(.94); }button.secondary { color: var(--ink); border-color: var(--line); background: var(--paper); }button.danger { color: var(--danger); border-color: var(--line); background: var(--paper); }
fieldset { min-width: 0; border: 1px solid var(--line); border-radius: 5px; margin: 8px 0; padding: 8px 12px; }legend { font-weight: 600; }
.choice { display: grid; grid-template-columns: auto 1fr; gap: 8px; align-items: start; overflow-wrap: anywhere; padding: 4px; }.choice input { accent-color: var(--accent); }
details { border-top: 1px solid var(--line); margin-top: 10px; padding-top: 9px; }summary { cursor: pointer; color: var(--accent); font-weight: 600; font-size: 14px; }details form { margin-top: 10px; }
.notice { background: var(--live); border-left: 3px solid var(--accent); padding: 12px 16px; margin-bottom: 16px; }.notice.error { border-color: var(--danger); }
.back { display: inline-block; margin-bottom: 18px; font-weight: 600; text-decoration: none; }
.code { display: inline-block; padding: 3px 7px; font: 600 16px/1.5 ui-monospace,monospace; background: var(--tile); }.hook-value { overflow-wrap: anywhere; user-select: all; }
.footer { border-top: 1px solid var(--line); padding: 12px max(126px,env(safe-area-inset-right)) 12px clamp(23px,3.5vw,60px); min-height: 58px; display: flex; align-items: center; }
.versions { display: flex; gap: 4px 15px; flex-wrap: wrap; color: var(--muted); font-size: 11px; }.versions span { white-space: nowrap; }
.theme-control { display: flex; gap: 1px; position: fixed; bottom: max(12px,env(safe-area-inset-bottom)); right: max(12px,env(safe-area-inset-right)); z-index: 4; padding: 3px; margin: 0; border: 1px solid var(--line); border-radius: 20px; background: var(--tile); }
.theme-control label { position: relative; cursor: pointer; }.theme-control input { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; opacity: 0; cursor: pointer; }.theme-control svg { width: 16px; height: 16px; }
.theme-control label span { display: grid; place-items: center; width: 29px; height: 27px; border-radius: 16px; color: var(--muted); }
.theme-control input:checked + span { color: var(--accent); background: var(--paper); box-shadow: 0 0 0 1px var(--control); }
.theme-control input:focus-visible + span { outline: 2px solid var(--accent); }
.language { display: flex; align-items: center; gap: 4px; color: var(--muted); }.language svg { width: 15px; height: 15px; }
.language button { color: var(--muted); background: transparent; padding: 6px 4px; }.language [aria-pressed=true] { color: var(--ink); text-decoration: underline 2px var(--accent); text-underline-offset: 5px; }
.sr-only { position: absolute; clip-path: inset(50%); width: 1px; height: 1px; overflow: hidden; white-space: nowrap; }
.cadence-summary, .cadence-read, .card-foot { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.cadence-read { justify-content: flex-end; }.cadence-read b { font-variant-numeric: tabular-nums; }.clock-controls { display: grid; grid-template-columns: 1fr auto; gap: 10px; align-items: center; margin: 10px 0; }
#cadence-form > label, .clock-controls { grid-column: 1 / -1; }
.cancel-cadence { justify-self: end; padding: 7px; color: var(--muted); font-size: 13px; text-decoration: none; }
.cadence-summary:has(+ .cadence-editor:not([hidden])) #edit-cadence { display: none; }
.clock-controls input[type=range] { min-width: 65px; width: 100%; accent-color: var(--accent); }.clock-controls input.clock:not([type=hidden]) { width: 6ch; font: 24px/1.2 ui-monospace,monospace; padding: 2px 0; border: 0; border-bottom: 1px dashed var(--control); border-radius: 0; text-align: right; background: transparent; }
[hidden] { display: none !important; }
@media(max-width:1030px) { .frame { grid-template-columns: 175px minmax(0,1fr); }.rail { padding-inline: 10px; }.brand { font-size: 27px; gap: 8px; }main { padding: 26px 22px; }.dashboard { gap: 14px; }.live { padding-inline: 18px; } }
@media(min-width:701px) and (max-width:825px) { .frame { grid-template-columns: 152px minmax(0,1fr); }.dashboard,.pair { grid-template-columns: 1fr; }.live { min-height: auto; }.rail nav a { gap: 8px; padding-inline: 9px; } }
@media(max-width:700px) {
    .frame { display: flex; flex-direction: column; }.page-column { flex: 1; }.rail { position: static; height: auto; padding: 12px 15px 8px; border: 0; border-bottom: 1px solid var(--line); }.rail nav { display: flex; gap: 4px; margin-top: 9px; }.rail nav a { min-width: 0; justify-content: center; min-height: 42px; flex: auto; white-space: nowrap; padding: 6px 3px; gap: 5px; font-size: 13px; }.rail nav svg { width: 21px; height: 21px; }.rail nav [aria-current=page] { box-shadow: inset 0 -2px var(--accent); }
    .brand { font-size: 23px; gap: 8px; margin: 0; }.mark { width: 36px; height: 36px; }.mark svg { width: 26px; height: 26px; }.operator { display: none; }
    main { padding: 22px 17px 26px; }.mast { gap: 8px; margin-bottom: 18px; }.mast h1 { font-size: 34px; }.caption { font-size: 12px; }.watch { justify-items: start; }.dashboard,.pair { grid-template-columns: 1fr; gap: 14px; }.live { min-height: 0; padding: 16px 18px; }.metrics { grid-template-columns: repeat(3,minmax(0,1fr)); gap: 8px 0; padding: 11px 0; margin-bottom: 18px; }.metric { padding-inline: 9px; }.metric dt { font-size: 11px; }.metric dd { font-size: 28px; }.panel { padding: 15px; }.history-row { grid-template-columns: minmax(54px,.65fr) minmax(48px,.6fr) minmax(70px,1fr) minmax(50px,.65fr); gap: 4px; font-size: 12px; }.history-row .chip,.history-row time { font-size: 11px; }.footer { padding-left: 16px; min-height: 64px; }.theme-control label span { width: 30px; height: 30px; }
}
"""

CARBONE_STYLE = COMPAT_STYLE + Path(__file__).with_name("carbone.css").read_text(encoding="utf-8")


# Fixed artwork from the approved Carbone prototype; values never come from GitLab.
ICONS = {
    "server": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<rect width="20" height="8" x="2" y="2" rx="2" ry="2" />'
        '<rect width="20" height="8" x="2" y="14" rx="2" ry="2" />'
        '<line x1="6" x2="6.01" y1="6" y2="6" />'
        '<line x1="6" x2="6.01" y1="18" y2="18" />'
        '</svg>'),
    "app-window": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="2" y="4" width="20" height="16" rx="2" />'
        '<path d="M10 4v4" />'
        '<path d="M2 8h20" />'
        '<path d="M6 4v4" />'
        '</svg>'),
    "book-open": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M12 7v14" />'
        '<path d="M3 18a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h5a4 4 0 0 1 4 4 4 4 0 0 1 4-4h5a1 1 0 0 1 1 1v13a1 1 0 0 1-1 1h-6a3 3 0 0 0-3 3 3 3 0 0 0-3-3z" />'
        '</svg>'),
    "branch": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="18" cy="18" r="3" />'
        '<circle cx="6" cy="6" r="3" />'
        '<path d="M13 6h3a2 2 0 0 1 2 2v7" />'
        '<line x1="6" x2="6" y1="9" y2="21" />'
        '</svg>'),
    "overview": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<rect width="7" height="9" x="3" y="3" rx="1" />'
        '<rect width="7" height="5" x="14" y="3" rx="1" />'
        '<rect width="7" height="9" x="14" y="12" rx="1" />'
        '<rect width="7" height="5" x="3" y="16" rx="1" />'
        '</svg>'),
    "projects": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="12" cy="13" r="2" />'
        '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z" />'
        '<path d="M14 13h3" />'
        '<path d="M7 13h3" />'
        '</svg>'),
    "connections": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M12 22v-5" />'
        '<path d="M15 8V2" />'
        '<path d="M17 8a1 1 0 0 1 1 1v4a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V9a1 1 0 0 1 1-1z" />'
        '<path d="M9 8V2" />'
        '</svg>'),
    "activity": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M22 12h-2.48a2 2 0 0 0-1.93 1.46l-2.35 8.36a.25.25 0 0 1-.48 0L9.24 2.18a.25.25 0 0 0-.48 0l-2.35 8.36A2 2 0 0 1 4.49 12H2" />'
        '</svg>'),
    "next": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="m9 18 6-6-6-6" />'
        '</svg>'),
    "done": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M21.801 10A10 10 0 1 1 17 3.335" />'
        '<path d="m9 11 3 3L22 4" />'
        '</svg>'),
    "light": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="12" cy="12" r="4" />'
        '<path d="M12 2v2" />'
        '<path d="M12 20v2" />'
        '<path d="m4.93 4.93 1.41 1.41" />'
        '<path d="m17.66 17.66 1.41 1.41" />'
        '<path d="M2 12h2" />'
        '<path d="M20 12h2" />'
        '<path d="m6.34 17.66-1.41 1.41" />'
        '<path d="m19.07 4.93-1.41 1.41" />'
        '</svg>'),
    "dark": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<path d="M20.985 12.486a9 9 0 1 1-9.473-9.472c.405-.022.617.46.402.803a6 6 0 0 0 8.268 8.268c.344-.215.825-.004.803.401" />'
        '</svg>'),
    "system": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<path stroke-linecap="round" stroke-linejoin="round" d="M9 17.25v1.007a3 3 0 0 1-.879 2.122L7.5 21h9l-.621-.621A3 3 0 0 1 15 18.257V17.25m6-12V15a2.25 2.25 0 0 1-2.25 2.25H5.25A2.25 2.25 0 0 1 3 15V5.25m18 0A2.25 2.25 0 0 0 18.75 3H5.25A2.25 2.25 0 0 0 3 5.25m18 0V12a2.25 2.25 0 0 1-2.25 2.25H5.25A2.25 2.25 0 0 1 3 12V5.25"/>'
        '</svg>'),
    "globe": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">'
        '<circle cx="12" cy="12" r="9"/>'
        '<ellipse cx="12" cy="12" rx="4" ry="9"/>'
        '<path d="M3 12h18"/>'
        '</svg>'),
    "gitlab": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 16 16" fill="currentColor">'
        '<path d="m15.734 6.1-.022-.058L13.534.358a.57.57 0 0 0-.563-.356.6.6 0 0 0-.328.122.6.6 0 0 0-.193.294l-1.47 4.499H5.025l-1.47-4.5A.572.572 0 0 0 2.47.358L.289 6.04l-.022.057A4.044 4.044 0 0 0 1.61 10.77l.007.006.02.014 3.318 2.485 1.64 1.242 1 .755a.67.67 0 0 0 .814 0l1-.755 1.64-1.242 3.338-2.5.009-.007a4.05 4.05 0 0 0 1.34-4.668Z"/>'
        '</svg>'),
    "chatgpt": (
        '<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="currentColor">'
        '<g fill="none" transform="translate(2 2) scale(0.111111) translate(0 0)">'
        '<g>'
        '<g>'
        '<path fill="currentColor" d="M75.91 73.628V62.232c0-.96.36-1.68 1.199-2.16l22.912-13.194c3.119-1.8 6.838-2.639 10.676-2.639 14.394 0 23.511 11.157 23.511 23.032 0 .839 0 1.799-.12 2.758l-23.752-13.914c-1.439-.84-2.879-.84-4.318 0L75.91 73.627Zm53.499 44.383v-27.23c0-1.68-.72-2.88-2.159-3.719L97.142 69.55l9.836-5.638c.839-.48 1.559-.48 2.399 0l22.912 13.195c6.598 3.839 11.035 11.995 11.035 19.912 0 9.116-5.397 17.513-13.915 20.992v.001Zm-60.577-23.99-9.836-5.758c-.84-.48-1.2-1.2-1.2-2.16v-26.39c0-12.834 9.837-22.55 23.152-22.55 5.039 0 9.716 1.679 13.676 4.678L70.993 55.516c-1.44.84-2.16 2.039-2.16 3.719v34.787-.002Zm21.173 12.234L75.91 98.339V81.546l14.095-7.917 14.094 7.917v16.793l-14.094 7.916Zm9.056 36.467c-5.038 0-9.716-1.68-13.675-4.678l23.631-13.676c1.439-.839 2.159-2.038 2.159-3.718V85.863l9.956 5.757c.84.48 1.2 1.2 1.2 2.16v26.389c0 12.835-9.957 22.552-23.27 22.552v.001Zm-28.43-26.75L47.72 102.778c-6.599-3.84-11.036-11.996-11.036-19.913 0-9.236 5.518-17.513 14.034-20.992v27.35c0 1.68.72 2.879 2.16 3.718l29.989 17.393-9.837 5.638c-.84.48-1.56.48-2.399 0Zm-1.318 19.673c-13.555 0-23.512-10.196-23.512-22.792 0-.959.12-1.919.24-2.879l23.63 13.675c1.44.84 2.88.84 4.32 0l30.108-17.392v11.395c0 .96-.361 1.68-1.2 2.16l-22.912 13.194c-3.119 1.8-6.837 2.639-10.675 2.639Zm29.748 14.274c14.515 0 26.63-10.316 29.39-23.991 13.434-3.479 22.071-16.074 22.071-28.91 0-8.396-3.598-16.553-10.076-22.43.6-2.52.96-5.039.96-7.557 0-17.153-13.915-29.99-29.989-29.99-3.239 0-6.358.48-9.477 1.56-5.398-5.278-12.835-8.637-20.992-8.637-14.515 0-26.63 10.316-29.39 23.991-13.434 3.48-22.07 16.074-22.07 28.91 0 8.396 3.598 16.553 10.075 22.431-.6 2.519-.96 5.038-.96 7.556 0 17.154 13.915 29.989 29.99 29.989 3.238 0 6.357-.479 9.476-1.559 5.397 5.278 12.835 8.637 20.992 8.637Z" />'
        '</g>'
        '</g>'
        '</g>'
        '</svg>'),
}


def csp_hash(content):
    return base64.b64encode(hashlib.sha256(content.encode()).digest()).decode()


CSP = (f"default-src 'none'; script-src 'sha256-{csp_hash(LEGACY_BOOKMARK)}' 'sha256-{csp_hash(UI_SCRIPT)}'; "
       f"style-src 'sha256-{csp_hash(CARBONE_STYLE)}'; font-src data:; img-src 'self'; connect-src 'self'; "
       "frame-ancestors 'none'; form-action 'self'; base-uri 'none'")


VIEW_ASSETS = f"<style>{CARBONE_STYLE}</style>\n<script>{UI_SCRIPT}</script>"


def layout(page, title, content, *, caption="", status="", back=""):
    username = CURRENT_OPERATOR.get()
    parts = re.findall(r"[A-Za-z0-9]+", username)
    initials = "".join(p[0] for p in parts[:2]) if len(parts) > 1 else username[:2]
    labels = {"/": tr("Accueil", "Home"), "/projets": tr("Projets", "Projects"),
              "/configuration": tr("Configuration", "Settings")}
    nav_icons = {"/": "overview", "/projets": "projects", "/configuration": "connections"}
    navigation = "".join(
        f'<a href="{path}"{" aria-current=page" if page == path else ""}>{ICONS[nav_icons[path]]}{label}</a>'
        for path, label in labels.items()
    )
    # Only the old entry point needs the bookmark bridge.
    legacy_script = f"<script>{LEGACY_BOOKMARK}</script>" if page == "/" else ""
    package, reviewd, codex = (escape(value) for value in installed_versions())
    theme_label = tr("Apparence", "Appearance")
    theme_options = "".join(
        f'<label title="{label}"><input type="radio" name="theme" value="{key}" aria-label="{label}"'
        f'{" checked" if key == "system" else ""}><span>{ICONS[key]}</span></label>'
        for key, label in (("light", tr("Clair", "Light")), ("dark", tr("Sombre", "Dark")),
                           ("system", tr("Système", "System")))
    )
    return f"""<!doctype html>
<html lang="{LANGUAGE.get()}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Reviewd · {title}</title>
<link rel="icon" href="/icon.png">
{VIEW_ASSETS}
{legacy_script}
</head>
<body>
<div id="corner"><fieldset class="iconswitch" aria-label="{theme_label}">{theme_options}</fieldset></div>
<div class="frame">
<aside class="rail">
  <a class="wordmark" href="/" aria-label="{tr('Reviewd, accueil', 'Reviewd home')}"><span class="logo">{ICONS["branch"]}</span>Reviewd</a>
  <nav aria-label="Application">{navigation}</nav>
  <div class="operator"><span class="avatar" aria-hidden="true">{escape(initials.upper()) or "O"}</span><div><b>{tr("Opérateur", "Operator")}</b><small>{escape(username)}</small></div></div>
</aside>
<div class="page-column">
<main>
  {back}
  <header class="mast"><div><h1 tabindex="-1">{title}</h1>{caption}</div><div class="mast-tools">{status}</div></header>
  {content}
 </main>
  <footer class="app-footer"><div class="footer-inner"><div class="version-row" role="group" aria-label="{tr('Versions du paquet', 'Package versions')}">
    <span>{tr('Paquet Cloudron', 'Cloudron package')} <b>{package}</b></span><span>Reviewd <b>{reviewd}</b></span><span>Codex CLI <b>{codex}</b></span>
  </div></div></footer>
</div>
</div>
</body>
</html>
""".encode()


def admin_user(client, headers):
    users = headers.get_all("X-Remote-User", [])
    if (os.environ.get("CLOUDRON_PROXY_AUTH") != "1" or not PROXY_IP or not SCIM_TOKEN
            or client != PROXY_IP or len(users) != 1 or not re.fullmatch(r"[A-Za-z0-9.-]{1,128}", users[0])):
        return None
    endpoint = urlsplit(SCIM_ORIGIN)
    if endpoint.scheme != "http" or endpoint.hostname != PROXY_IP or not endpoint.port:
        return None
    ipaddress.ip_address(PROXY_IP)
    username = users[0]
    query = urlencode({"filter": f'userName eq "{username}"', "count": 2})
    conn = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=3)
    try:
        conn.request("GET", f"/v2/Users?{query}", headers={"Authorization": f"Bearer {SCIM_TOKEN}"})
        response = conn.getresponse()
        if response.status != 200:
            return None
        raw = response.read(65537)
        if len(raw) > 65536:
            return None
        users = json.loads(raw)
        if users.get("totalResults") != 1 or len(users.get("Resources", [])) != 1:
            return None
        person = users["Resources"][0]
        if person.get("userName") == username and person.get("active") is True and any(
            role.get("value") == "admin" for role in person.get("roles", [])
        ):
            return person["id"]
    finally:
        conn.close()
    return None


def csrf(user, stamp=None, *, target=""):
    stamp = int(time.time()) if stamp is None else stamp
    payload = f"{stamp}:{user}:reenroll:{target}" if target else f"{stamp}:{user}"
    mac = hmac.new(CSRF_KEY, payload.encode(), hashlib.sha256).hexdigest()
    return f"{stamp}.{mac}"


def valid_csrf(user, token, *, target=""):
    if not re.fullmatch(r"[0-9]{1,12}\.[0-9a-f]{64}", token):
        return False
    stamp = int(token.split(".", 1)[0])
    return 0 <= time.time() - stamp <= 900 and hmac.compare_digest(token, csrf(user, stamp, target=target))


def operator(action, user, values=None):
    request = {"action": action, "user": user, "values": values or {}}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(16)
        client.connect(SOCKET)
        client.sendall(json.dumps(request).encode() + b"\n")
        with client.makefile("rb") as stream:
            result = json.loads(stream.readline(32768))
    if not isinstance(result, dict):
        raise ValueError("Invalid operator response")
    return result


def form(token, action, label, fields="", variant="", *, form_id=""):
    style = f' class="{variant}"' if variant else ""
    form_attr = f' id="{form_id}"' if form_id else ""
    return (f'<form method="post" action="/settings"{form_attr}><input type="hidden" name="csrf" value="{token}">'
            f'<input type="hidden" name="action" value="{action}">{fields}'
            f'<button{style}>{label}</button></form>')


def project_options(repos):
    return "".join(f'<option value="{escape(repo["key"], quote=True)}">{escape(repo["slug"])}</option>'
                   for repo in repos if repo["key"])


def enrollment_draft(values):
    # A pasted GitLab URL can itself include a secret. Refill only paths and
    # URLs without user information, query parameters or fragments.
    return {name: value for name in ("origin", "slug", "credential")
            if (value := values.get(name, "")) and not any(char in value for char in "@?#")}


def card_url(key, iid=None, history_page=None):
    params = {"project": key}
    if iid is not None:
        params["mr"] = iid
    if history_page is not None:
        params["historique"] = history_page
    return "/fiche?" + urlencode(params)


def project_link(repo, slug):
    label = escape(slug)
    if repo and repo.get("key"):
        return f'<a href="{escape(card_url(repo["key"]), quote=True)}">{label}</a>'
    return label


def project_name(repo, subtitle):
    slug = escape(repo["slug"])
    name = escape(str(repo.get("display_name") or repo["slug"]))
    if repo["key"]:
        name = f'<a href="{escape(card_url(repo["key"]), quote=True)}" aria-label="{slug}">{name}</a>'
    return (f'<div class="project-name"><span class="project-icon">{ICONS["projects"]}</span>'
            f'<div><strong>{name}</strong><p class="event-meta">{subtitle}</p></div></div>')


def mr_link(repo, iid):
    label = f"MR !{iid}"
    if repo and not repo.get("archived"):
        return f'<a href="{escape(card_url(repo["key"], iid), quote=True)}">{label}</a>'
    return label


def occurred(stamp, *, short=False):
    if not stamp:
        return ""
    stamp = stamp.replace(" ", "T")
    full = escape(stamp.replace("T", " · ")[:18]) + " UTC"
    text = escape(stamp[11:16]) if short and stamp[:10] == datetime.now(timezone.utc).date().isoformat() else full
    return f'<time datetime="{escape(stamp)}Z" title="{full}">{text}</time>'


def credential_checked(stamp, *, time_only=False):
    """Display a real UTC check time in the operator's language."""
    try:
        value = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return tr("Non communiquée", "Not provided")
    months_fr = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre")
    months_en = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")
    clock = value.strftime("%H:%M")
    date = (f'{value.day} {months_fr[value.month - 1]}' if LANGUAGE.get() == "fr"
            else f'{months_en[value.month - 1]} {value.day}')
    text = clock if time_only else f'{date} · {clock}'
    return f'<time datetime="{value.isoformat()}Z" title="{value:%Y-%m-%d %H:%M:%S} UTC">{text}</time>'


def request_fields(name, iid=None):
    fields = f'<input type="hidden" name="name" value="{escape(name, quote=True)}">'
    return fields + (f'<input type="hidden" name="iid" value="{iid}">' if iid is not None else "")


def retry_form(token, repo, iid, kind, event):
    fields = (request_fields(repo["key"], iid)
              + f'<input type="hidden" name="kind" value="{kind}">'
              + f'<input type="hidden" name="event" value="{int(event["id"])}">')
    return form(token, "retry", tr("Relancer", "Retry"), fields, "secondary")


def request_panel(state, token, mrs, *, show_request=True):
    repos = [repo for repo in state["repos"] if repo["key"] and repo["bot"] and repo["token_configured"]]
    access = state.get("codex_access")
    enabled = (bool(access.get("effective")) if access is not None else state["auth"] == "connected") and not state["recovery_check"]
    content = ""
    if show_request and repos and enabled:
        options = project_options(repos)
        content = form(token, "list-mrs", tr("Voir les MR ouvertes", "View open MRs"),
                       f'<label>{tr("Projet", "Project")}<select name="name">{options}</select></label>', "secondary")
    elif show_request:
        content = f'<p class="hint">{tr("Configure un accès Codex et un projet GitLab pour demander une revue.", "Configure a Codex credential and a GitLab project to request a review.")}</p>'
        if state["recovery_check"]:
            content = f'<p class="hint">{tr("Confirme d’abord la reprise après restauration dans les réglages GitLab.", "Confirm resumption after restore in the GitLab settings first.")}</p>'
    if show_request and mrs and enabled:
        content += f'<h3>{escape(mrs["slug"])}</h3>'
        fields = request_fields(mrs["key"])
        if mrs["choices"]:
            choices = "".join(f'<option value="{int(mr["iid"])}">!{int(mr["iid"])} · {escape(mr["title"])}</option>'
                              for mr in mrs["choices"])
            content += form(token, "enqueue", tr("Demander une revue", "Request a review"),
                            fields + f'<label>Merge request<select name="iid">{choices}</select></label>')
        else:
            content += f'<p class="hint">{tr("Aucune MR ouverte et prête à relire sur cette page.", "No open MR ready for review on this page.")}</p>'
        controls = ""
        if mrs["page"] > 1:
            controls += form(token, "list-mrs", tr("Page précédente", "Previous page"),
                             fields + f'<input type="hidden" name="page" value="{mrs["page"] - 1}">', "secondary")
        if mrs["has_next"]:
            controls += form(token, "list-mrs", tr("Page suivante", "Next page"),
                             fields + f'<input type="hidden" name="page" value="{mrs["page"] + 1}">', "secondary")
        if controls:
            content += f'<div class="actions">{controls}</div>'
    manual = state["activity"]["manual"]
    if manual:
        rows = []
        for event in manual:
            slug, iid, status = event["slug"], int(event["iid"]), event["status"]
            repo = event["project"]
            if status in {"queued", "running"}:
                description = tr("En file d’attente", "Queued") if status == "queued" else tr("En cours", "In progress")
            else:
                description = reason(status, tr("À vérifier", "Needs attention"))
            retry = retry_form(token, repo, iid, "request", event) if repo and event.get("retry_eligible") else ""
            if not repo:
                description += " · " + tr(UNBOUND_HISTORY, "GitLab identity cannot be verified for this older history.")
            rows.append(f'<li class="row"><div><strong>{project_link(repo, slug)}</strong>'
                        f'<p class="event-meta">{mr_link(repo, iid)} · {occurred(event["finished_at"] or event["created_at"])}</p>'
                        f'<p class="hint">{description}</p></div>{retry}</li>')
        content += f'<details open><summary>{tr("Dernières demandes", "Recent requests")}</summary><ul class="stream">' + "".join(rows) + '</ul></details>'
    return f'<section class="panel" id="review"><div class="section-head"><h2>{tr("Revue à la demande", "Review on request")}</h2></div>{content}</section>'


def activity_cards(state, token, *, header_action=""):
    activity = state["activity"]
    metrics = "".join(
        f'<div class="metric"><dt>{label}</dt><dd>{activity[key]}</dd></div>'
        for key, label in (("completed", tr("Terminées", "Completed")), ("running", tr("En cours", "In progress")),
                           ("queued", tr("En attente", "Queued")), ("attention", tr("À vérifier", "Needs attention")))
    )
    rows = []
    for event in activity["recent"]:
        if event["status"] == "running":
            continue
        repo, reference = event["project"], int(event["pr_id"])
        date = occurred(event["finished_at"] or event["created_at"], short=True)
        status, mood = {
            "success": (tr("Terminée", "Completed"), ""), "running": (tr("En cours", "In progress"), "idle"),
        }.get(event["status"], (tr("À vérifier", "Needs attention"), "attention"))
        explanation_reason = reason(event["reason"], tr("Revue interrompue", "Review interrupted") if event["status"] == "interrupted" else "")
        explanation = "".join(f'<p class="hint">{message}</p>'
                              for message in (explanation_reason, tr(UNBOUND_HISTORY, "GitLab identity cannot be verified for this older history.") if not repo else "") if message)
        retry = ""
        if repo and event.get("retry_eligible"):
            retry = retry_form(token, repo, reference, "review", event)
        title = escape(str(event.get("title") or f"Merge request !{reference}"))
        if repo and repo.get("key"):
            title = f'<a class="rowlink" href="{escape(card_url(repo["key"], reference), quote=True)}"><b>{title}</b></a>'
        else:
            title = f'<b>{title}</b>'
        project = escape(str((repo or {}).get("display_name") or event["slug"]))
        rows.append(f'<div class="histrow" role="row"><span role="cell">{date}</span><span role="cell">{title}{explanation}</span>'
                    f'<span class="repo" role="cell">{project} <span class="mr">!{reference}</span></span>'
                    f'<div class="result {mood}" role="cell" aria-label="{status}">{ICONS["done"] if not mood else ICONS["activity"]}<span>{status}</span>{retry}</div></div>')
    columns = (tr("Heure", "Time"), "Merge request", tr("Projet", "Project"), tr("État", "Status"))
    headers = "".join(f'<span role="columnheader">{column}</span>' for column in columns)
    history = (f'<div role="table"><div class="histrow histhead" role="row">{headers}</div>{"".join(rows)}</div>' if rows else
               f'<p class="empty">{tr("Aucune revue enregistrée.", "No reviews recorded.")}</p>')
    return (f'<dl class="metrics" aria-label="{tr("Statistiques des revues", "Review statistics")}">{metrics}</dl>',
            f'<section class="history"><div class="sect"><h2>{tr("Dernières revues", "Recent reviews")}</h2>{header_action}</div>{history}</section>')


def uncertain_publications(activity, *, project_card=False):
    events = activity.get("publications_uncertain", [])
    page = int(activity.get("publications_page", 1))
    if not events:
        if project_card or page <= 1:
            return ""
        return (f'<section class="panel" id="publications"><h2>{tr("Publications à vérifier", "Publications to check")}</h2>'
                f'<p class="hint">{tr("Aucune publication à vérifier sur cette page.", "No publications to check on this page.")}</p>'
                f'<a href="/#publications">{tr("Revenir à la première page", "Return to the first page")}</a></section>')
    rows = []
    for event in events:
        repo, iid = event["project"], int(event["iid"])
        warning = f' · {tr(UNBOUND_HISTORY, "GitLab identity cannot be verified for this older history.")}' if not repo else ""
        revision = escape(str(event["revision"]))
        rows.append(f'<li>{project_link(repo, event["slug"])} · {mr_link(repo, iid)}{warning}'
                    f'<br>{tr("Révision enregistrée", "Recorded revision")} · <code>{revision}</code></li>')
    links = []
    if project_card and activity["uncertain"] > len(events):
        links.append(f'<a href="/#publications">{tr("Voir toutes les publications à vérifier sur l’accueil", "See all publications to check on the home page")}</a>')
    elif not project_card:
        if page > 1:
            links.append(f'<a href="/?publications={page - 1}#publications">{tr("Page précédente", "Previous page")}</a>')
        if activity["uncertain"] > page * 6:
            links.append(f'<a href="/?publications={page + 1}#publications">{tr("Page suivante", "Next page")}</a>')
    controls = f'<nav class="actions" aria-label="{tr("Pages des publications", "Publication pages")}">{"".join(links)}</nav>' if links else ""
    return (f'<section class="panel" id="publications"><h2>{tr("Publications à vérifier", "Publications to check")}</h2>'
            f'<p class="hint">{tr("GitLab n’a pas confirmé ces publications.", "GitLab did not confirm these publications.")}</p><ul>{"".join(rows)}</ul>{controls}</section>')


def chatgpt_panel(state, token, *, expanded=False):
    auth = state["auth"]
    name, mood = auth_label(auth)
    actions = ""
    if state["usage_allowed"] is not None:
        usage = (tr("Usage Codex inclus disponible.", "Included Codex usage available.") if state["usage_allowed"]
                 else tr("Usage Codex inclus indisponible.", "Included Codex usage unavailable."))
        actions = (f'<span class="sr-only">{usage}</span>' if state["armed"] and state["usage_allowed"] else f'<p class="hint">{usage}</p>')
    elif auth == "connected":
        actions = f'<p class="hint">{tr("Usage Codex inclus à vérifier.", "Check included Codex usage.")}</p>'
    device = state["device"]
    if device:
        actions += (f'<p>{tr("Saisis le code", "Enter the code")} <code class="code">' + escape(device["code"]) + f'</code> {tr("chez OpenAI.", "at OpenAI.")}</p>'
                    f'<p class="hint">{tr("En attente de l’autorisation. Reviewd attend l’autorisation pendant 15 minutes au maximum.", "Waiting for authorization. Reviewd waits for authorization for up to 15 minutes.")}</p>'
                    f'<p class="hint">{tr("Utilise ta passkey chez OpenAI si elle est proposée.", "Use your passkey at OpenAI if offered.")}</p>'
                    '<div class="actions"><a href="https://auth.openai.com/codex/device" target="_blank" '
                    f'rel="noopener noreferrer">{tr("Ouvrir OpenAI", "Open OpenAI")}</a><a href="/configuration/chatgpt">{tr("Vérifier le statut", "Check status")}</a>'
                    + form(token, "cancel", tr("Annuler", "Cancel"), variant="secondary") + '</div>')
    elif auth == "authorizing":
        actions += f'<p class="hint">{tr("Une connexion est en cours depuis une autre session opérateur.", "A sign-in is in progress from another operator session.")}</p>'
    elif state.get("manual_running"):
        actions += f'<p class="hint">{tr("Attends la fin de la revue à la demande pour modifier la connexion.", "Wait for the on-demand review to finish before changing the connection.")}</p>'
    elif not state["armed"]:
        if auth == "connected":
            actions += form(token, "refresh", tr("Vérifier la connexion", "Check connection"), variant="secondary")
            actions += (form(token, "connect", tr("Reconnecter", "Reconnect"), variant="secondary")
                        + f'<details id="chatgpt-disconnect" data-dialog="chatgpt-disconnect"><summary class="act quiet">{tr("Déconnecter", "Disconnect")}</summary>'
                        + f'<div class="dialog-body"><h2 id="chatgpt-disconnect-title">{tr("Déconnecter ChatGPT ?", "Disconnect ChatGPT?")}</h2>'
                        + f'<p>{tr("Les prochaines revues suivront l’ordre des accès Codex configuré.", "Future reviews will follow the configured Codex credential order.")}</p>'
                        + form(token, "disconnect", tr("Déconnecter", "Disconnect"), variant="danger") + '</div></details>')
        elif auth == "expired":
            actions += (f'<p class="hint">{tr("La connexion a expiré ou ne peut pas être vérifiée. Reconnecte ChatGPT.", "The sign-in expired or cannot be verified. Reconnect ChatGPT.")}</p>'
                        + form(token, "connect", tr("Reconnecter ChatGPT", "Reconnect ChatGPT")))
        else:
            actions += form(token, "connect", tr("Connecter ChatGPT", "Connect ChatGPT"))
    else:
        blocked = tr("Suspends la collecte avant de modifier la connexion ChatGPT.", "Pause collection before changing the ChatGPT connection.")
        actions += f'<span id="chatgpt-locked-hint" class="sr-only">{blocked}</span>'
        for key, label, variant in (("refresh", tr("Vérifier la connexion", "Check connection"), ""),
                                    ("connect", tr("Reconnecter", "Reconnect"), ""),
                                    ("disconnect", tr("Déconnecter", "Disconnect"), " quiet")):
            dialog_id = f"chatgpt-locked-{key}"
            actions += (f'<details id="{dialog_id}" data-dialog="{dialog_id}"><summary class="act{variant}" '
                        f'title="{blocked}" aria-describedby="chatgpt-locked-hint">{label}</summary><div class="dialog-body">'
                        f'<h2 id="{dialog_id}-title">{label}</h2><p>{blocked}</p>'
                        f'<a href="/projets#gitlab">{tr("Suspendre la collecte", "Pause collection")}</a></div></details>')
    account = tr("Compte ChatGPT via Codex", "ChatGPT account via Codex")
    expiry = tr("Échéance non communiquée", "Expiry not provided") if auth == "connected" else "—"
    renewal = (tr("Automatique si la session le permet", "Automatic when supported by the session")
               if auth == "connected" else tr("Reconnexion nécessaire", "Reconnection required"))
    checked_at = state.get("chatgpt_checked_at")
    account_label = escape(str(state.get("chatgpt_account_label") or tr("Non communiqué", "Not provided")))
    rows = ((tr("Compte", "Account"), account_label),
            (tr("Authentification", "Authentication"), account),
            (tr("Validité de la session", "Session expiry"), expiry),
            (tr("Renouvellement", "Renewal"), renewal),
            (tr("Dernière vérification", "Last checked"), credential_checked(checked_at)))
    facts = "".join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in rows)
    return (f'<section id="chatgpt" class="panel service-detail"><div class="sect"><h2>{tr("État de la connexion", "Connection status")}</h2>'
            f'<span class="collection {"off" if mood else ""}"><i class="dot" aria-hidden="true"></i>{name}</span></div>'
            f'<dl class="facts">{facts}</dl><div class="actions">{actions}</div></section>')


def project_picker(token, projects, *, locked=False):
    search = escape(projects["search"], quote=True) if projects else ""
    search_form = (f'<form method="post" action="/settings" data-catalog-search><input type="hidden" name="csrf" value="{escape(token, quote=True)}">'
                   f'<input type="hidden" name="action" value="browse-projects"><label>{tr("Rechercher un projet", "Search projects")}'
                   f'<input type="search" name="search" maxlength="120" value="{search}"></label>'
                   f'<button class="act">{tr("Afficher les projets", "Show projects")}</button></form>')
    picker = (f'<details class="catalog-search"><summary>{tr("Rechercher", "Search")}</summary>{search_form}</details>'
              if projects is not None else search_form)
    if projects is None:
        return picker
    page = int(projects["page"])
    query = f'<input type="hidden" name="search" value="{search}">'
    if projects["remaining"] and projects["choices"]:
        boxes = []
        metadata = projects.get("project_labels") or {}
        for index, (project_id, slug) in enumerate(projects["choices"].items()):
            labels = metadata.get(project_id) or {}
            name = escape(str(labels.get("gitlab_display_name") or slug.rsplit("/", 1)[-1]))
            icon = labels.get("gitlab_icon")
            symbol = ICONS[icon] if icon in {"server", "app-window", "book-open"} and icon in ICONS else ICONS["projects"]
            boxes.append(f'<label class="repo-choice"><input type="checkbox" name="project" value="{escape(project_id, quote=True)}"'
                         f'{" checked" if index == 0 else ""}><span class="repo-symbol">{symbol}</span>'
                         f'<span class="repo-title"><strong>{name}</strong><small>{escape(slug)}</small></span><i class="repo-check" aria-hidden="true"></i></label>')
        origin = escape(projects["origin"], quote=True)
        revision = escape(projects["shared_revision"], quote=True)
        selection = (query + f'<input type="hidden" name="origin" value="{origin}">'
                     f'<input type="hidden" name="shared_revision" value="{revision}">'
                     f'<input type="hidden" name="page" value="{page}">'
                     f'<fieldset class="repo-picker"><legend>{tr("Projets disponibles sur GitLab", "Projects available on GitLab")}</legend>'
                     f'<div class="repo-choices">{"".join(boxes)}</div></fieldset>'
                     f'<span class="sr-only">{tr("Places disponibles", "Available slots")} {int(projects["remaining"])}.</span>')
        reason_text = tr("Suspends la collecte avant d’inscrire ces projets.", "Pause collection before enrolling these projects.")
        locked_reason = (f'<span id="catalog-locked-reason" class="sr-only">{reason_text}</span>' if locked else "")
        locked_attr = (f' disabled aria-describedby="catalog-locked-reason" title="{reason_text}"' if locked else "")
        pause_link = (f'<a class="text-act" href="/projets#gitlab" aria-label="{reason_text}">{tr("Suspendre", "Pause")}</a>' if locked else "")
        picker += (f'<form method="post" action="/settings"><input type="hidden" name="csrf" value="{escape(token, quote=True)}">'
                   f'<input type="hidden" name="action" value="enroll-projects">{selection}{locked_reason}<div class="actions">'
                   f'<button type="button" class="act" data-dialog-close hidden>{tr("Fermer", "Close")}</button>'
                   f'<button class="act primary"{locked_attr}>{tr("Ajouter", "Add")}</button>{pause_link}</div></form>')
    elif not projects["remaining"]:
        picker += f'<p class="hint">{tr("La limite de projets inscrits est atteinte.", "The enrollment limit has been reached.")}</p>'
    else:
        picker += f'<p class="hint">{tr("Aucun projet disponible sur cette page.", "No projects available on this page.")}</p>'
    navigation = ""
    if page > 1:
        navigation += form(token, "browse-projects", tr("Page précédente", "Previous page"),
                           query + f'<input type="hidden" name="page" value="{page - 1}">', "secondary")
    if projects["has_next"]:
        navigation += form(token, "browse-projects", tr("Page suivante", "Next page"),
                           query + f'<input type="hidden" name="page" value="{page + 1}">', "secondary")
    return picker + f'<div class="actions">{navigation}</div>' if navigation else picker


def token_notice(token, label):
    expiry = token.get("token_expiry")
    detail = reason("expiry-unknown")
    if expiry:
        date = escape(expiry)
        days = token["token_days"]
        detail = (f'{tr("Expiré le", "Expired on")} {date} (UTC).' if days <= 0 else f'{tr("À renouveler avant le", "Renew before")} {date} (UTC).'
                  if days <= 14 else f'{tr("Expire le", "Expires on")} {date} (UTC).')
    if (error := token.get("token_error")) and error != "expiry-unknown":
        message = (tr("GitLab a refusé le contrôle du jeton.", "GitLab rejected the token check.") if error == "gitlab-access"
                   else reason(error, reason("gitlab-unavailable")))
        detail += " " + message
    return f'<p class="hint">{label} · {detail}</p>'


def interval_duration(seconds):
    minutes, remainder = divmod(int(seconds), 60)
    return f"{minutes} min" + (f" {remainder} s" if remainder else "")


def cadence_panel(state, token, draft):
    revision = escape(str(draft.get("revision", int(state["interval_revision"]))), quote=True)
    confirmed = str(state["poll_interval"])
    interval = escape(draft.get("interval", confirmed), quote=True)
    clock = escape(draft.get("clock", ""), quote=True)
    locked = state["armed"] or state.get("manual_running") or state["auth"] == "authorizing"
    limit = tr("Une revue au maximum par intervalle.", "At most one review per interval.")
    if state["armed"]:
        message = (tr("Suspends la collecte et attends la fin des revues.", "Pause collection and wait for reviews to finish.")
                   if state.get("manual_running") else tr("Suspends la collecte pour enregistrer.", "Pause collection to save."))
        help_text = f'<a href="/projets#gitlab">{message}</a>'
    elif state.get("manual_running"):
        help_text = tr("Attends la fin de la revue pour enregistrer.", "Wait for the review to finish before saving.")
    elif state["auth"] == "authorizing":
        help_text = tr("Termine la connexion ChatGPT pour enregistrer.", "Finish connecting ChatGPT before saving.")
    else:
        help_text = limit
    duration = interval_duration(confirmed)
    return (f'<section id="cadence" class="panel"><div class="cadence-summary frequency"><div>'
            f'<h2>{tr("Surveillance GitLab", "GitLab monitoring")}</h2>'
            f'<p class="hint">{tr("Intervalle global de recherche des merge requests", "Polling interval for all monitored projects")}</p></div>'
            f'<div class="cadence-read frequency-actions"><b>{duration}</b><button type="button" class="act" id="edit-cadence"'
            f' aria-controls="cadence-editor" aria-expanded="true" hidden>{tr("Modifier la fréquence", "Change interval")}</button></div></div>'
            f'<div class="cadence-editor" id="cadence-editor" data-draft="{int("clock" in draft or interval != confirmed)}">'
            f'<form id="cadence-form" class="cadence-edit" method="post" action="/settings">'
            f'<input type="hidden" name="csrf" value="{escape(token, quote=True)}"><input type="hidden" name="action" value="save-interval">'
            f'<input type="hidden" name="revision" value="{revision}"><span id="cadence-limit" class="sr-only">{limit}</span>'
            f'<div><h2>{tr("Surveillance GitLab", "GitLab monitoring")}</h2>'
            f'<p>{tr("Intervalle entre deux passages", "Time between checks")}</p></div>'
            f'<label>{tr("Intervalle en secondes", "Interval in seconds")}<input name="interval" type="number" min="60" max="3600" value="{interval}" aria-describedby="cadence-limit" required></label>'
            f'<div class="clock-controls" hidden><div class="dial"><label for="dial-time">{tr("Minutes : secondes", "Minutes : seconds")}</label>'
            f'<input id="dial-time" class="clock" name="clock" disabled maxlength="8" autocomplete="off" value="{clock}" aria-describedby="cadence-limit"'
            f' data-error="{tr("Entre 1:00 et 60:00.", "Enter 1:00 to 60:00.")}"></div>'
            f'<div class="dial-range"><input type="range" min="60" max="3600" step="1" value="{interval}" '
            f'aria-label="{tr("Durée de l’intervalle", "Interval duration")}" aria-describedby="cadence-limit"><div><span>1 min</span><span>1 h</span></div></div></div>'
            f'<div class="dial-bottom"><small>{help_text}'
            + (f' {tr("Intervalle enregistré", "Saved interval")} · {escape(confirmed)} s.' if "clock" in draft or interval != confirmed else '')
            + f'</small><div><a class="cancel-cadence act quiet" href="/configuration">{tr("Annuler", "Cancel")}</a>'
            f'<button class="act primary"{" disabled" if locked else ""}>{tr("Enregistrer", "Save")}</button></div></div></form></div></section>')


def language_panel():
    current = LANGUAGE.get()
    buttons = '<i aria-hidden="true"></i>'.join(f'<button type="submit" name="language" lang="{code}" value="{code}" '
                      f'aria-pressed="{str(current == code).lower()}" form="cadence-form" formaction="/language" '
                      f'formnovalidate>{label}</button>' for code, label in (("fr", "Français"), ("en", "English")))
    return f'<div class="language locale-links" role="group" aria-label="Français / English">{ICONS["globe"]}{buttons}</div>'


def collection_counts(repos):
    selected = sum(repo["collection"]["selected"] for repo in repos)
    monitored = sum(repo["collection"]["monitored"] for repo in repos)
    return f'{tr("Projets sélectionnés", "Selected projects")} · {selected}. {tr("Projets effectivement surveillés", "Projects actually monitored")} · {monitored}.'


def project_surveillance(repo):
    state = repo["collection"]
    selection = tr("Projet sélectionné pour la collecte", "Project selected for collection") if state["selected"] else tr("Projet hors sélection de collecte", "Project outside the collection selection")
    status = tr("Surveillé", "Monitored") if state["monitored"] else tr("Surveillance inactive", "Monitoring inactive")
    notes = [reason(key) for key in (state["reason"], state["access"]) if key and key != "outside"]
    details = f'<p class="event-meta">{selection}</p>'
    if state["reason"] == "global-pause":
        details = f'<p class="event-meta">{tr("Surveillance en pause", "Monitoring paused")}</p>'
    if notes:
        details += f'<p class="hint">{" ".join(notes)}</p>'
    credential = (tr("Jeton de groupe", "Group token") if repo["uses_shared"] else
                  tr("Jeton dédié au projet", "Project token") if repo["dedicated"] else tr("Jeton GitLab de l’inscription", "Enrollment GitLab token"))
    bot = f' · Bot <code>{escape(repo["bot"])}</code>' if repo["bot"] else ""
    details += f'<p class="event-meta">{tr("Accès GitLab", "GitLab access")} · {credential}{bot}</p>'
    if repo["token_configured"]:
        details += token_notice(repo, credential)
    scan = repo["scan"]
    last = occurred(scan.get("success_at"))
    details += (f'<p class="event-meta">{tr("Dernier passage GitLab réussi", "Last successful GitLab scan")} · {last}</p>' if last else
                f'<p class="event-meta">{tr("Aucun passage GitLab réussi enregistré.", "No successful GitLab scan recorded.")}</p>')
    if (scan_error := scan.get("error")) and scan_error != state["access"]:
        details += f'<p class="hint">{tr("Dernière erreur de collecte", "Last collection error")} · {reason(scan_error, reason("gitlab-unavailable"))}</p>'
    return details, f'<span class="chip{"" if state["monitored"] else " attention"}">{status}</span>'


def monitoring_label(enabled, repo):
    if not enabled:
        return tr("En pause", "Paused")
    state = repo["collection"]
    if state["monitored"]:
        return tr("Active", "Active")
    if state.get("reason") == "awaiting-scan" and not state.get("access"):
        return tr("Démarrage…", "Starting…")
    return tr("À vérifier", "Needs checking")


def gitlab_panel(state, token, draft, projects=None, *, operator_user=None):
    repos = state["repos"]
    verified = [repo for repo in repos if repo["key"] and repo["bot"] and repo["token_configured"]]
    rows = []
    running = [event.get("project", {}).get("key") for event in state["activity"]["recent"]
               if event.get("status") == "running" and event.get("project")]
    for repo in repos:
        details, badge = project_surveillance(repo)
        if not repo["key"]:
            details += f'<p class="hint">{tr("Vérifie le jeton et le chemin du projet pour établir son identité.", "Check the token and project path to establish its identity.")}</p>'
            if repo["origin"] and not state["armed"] and not state.get("manual_running"):
                fields = "".join(f'<input type="hidden" name="{field}" value="{escape(repo[field], quote=True)}">'
                                 for field in ("name", "origin", "slug"))
                if repo["token_configured"]:
                    details += form(token, "verify-legacy-enrollment", tr("Vérifier l’identité GitLab", "Verify GitLab identity"), fields, "secondary")
                details += (f'<details><summary>{tr("Retirer l’ancienne inscription", "Remove old enrollment")}</summary>'
                            f'<p class="hint">{tr("Retire cette configuration locale et conserve le dépôt GitLab et l’historique.", "Removes the local configuration and keeps the GitLab repository and history.")}</p>'
                            + form(token, "retire-legacy-enrollment", tr("Confirmer le retrait", "Confirm removal"), fields, "danger") + '</details>')
        if not repo["key"]:
            rows.append(f'<div class="proline">{project_name(repo, escape(repo["slug"]))}<div>{badge}{details}</div></div>')
            continue
        selected = state["armed"] and repo["collection"]["selected"]
        action = "pause-project" if selected else "resume-project"
        action_label = monitoring_label(selected, repo)
        controls = badge
        if not state.get("manual_running") and operator_user:
            scoped = escape(csrf(operator_user, target=repo["key"]), quote=True)
            controls = (f'<form method="post" action="/settings"><input type="hidden" name="csrf" value="{scoped}">'
                        f'<input type="hidden" name="action" value="{action}"><input type="hidden" name="return_to" value="projects">'
                        f'<input type="hidden" name="key" value="{escape(repo["key"], quote=True)}">'
                        f'<input type="hidden" name="revision" value="{escape(state["activation_revision"], quote=True)}">'
                        f'<button class="switch" type="submit" role="switch" aria-checked="{str(bool(selected)).lower()}" '
                        f'aria-label="{tr("Surveillance de", "Monitoring for")} {escape(repo["slug"], quote=True)}">'
                        f'<i aria-hidden="true"></i><span>{action_label}</span></button></form>')
        controls += (f'<a class="act quiet" href="{escape(card_url(repo["key"]), quote=True)}#remove-project">'
                     f'{tr("Retirer", "Remove")}</a>')
        href = escape(card_url(repo["key"]), quote=True)
        name = escape(repo.get("display_name") or repo["slug"].rsplit("/", 1)[-1])
        icon = repo.get("icon")
        project_icon = ICONS[icon] if icon in {"server", "app-window", "book-open"} and icon in ICONS else ICONS["projects"]
        running_count = running.count(repo["key"])
        subtitle = escape(repo["slug"]) + (f' · {running_count} ' + tr("revue en cours" if running_count == 1 else "revues en cours", "review in progress" if running_count == 1 else "reviews in progress") if running_count else "")
        chevron = ICONS["next"].replace("<svg ", '<svg class="end" data-end="true" ', 1)
        rows.append(f'<div class="proline"><a class="project" href="{href}"><span class="picon">{project_icon}</span>'
                    f'<span><strong>{name}</strong><small>{subtitle}</small></span>{chevron}</a>'
                    f'<div class="projectops">{controls}</div></div>')
    add = f'<a class="act primary" href="#enrollment" data-dialog-open="enrollment">{tr("Ajouter un projet", "Add a project")}</a>'
    listing = ("".join(rows) if rows else
               f'<p class="empty">{tr("Aucun projet inscrit.", "No projects enrolled.")}</p>')
    directory = (f'<section class="panel"><div class="sect"><h2>{tr("Projets inscrits", "Enrolled projects")}</h2>'
                 f'{add}</div>{listing}</section>')
    description = (f'<p>{collection_counts(repos if state["armed"] else [])}</p><p class="hint">{tr("Places disponibles", "Available slots")} · {int(state["remaining"])}.</p>')
    if state["shared_origin"]:
        description += token_notice(state["shared_token"], tr("Jeton de groupe", "Group token"))
    if dependents := [project_link(repo, repo["slug"]) for repo in repos if repo["uses_shared"]]:
        description += f'<p class="hint">{tr("Projets qui dépendent du jeton de groupe", "Projects using the group token")} · {", ".join(dependents)}.</p>'
    revision = escape(state["activation_revision"], quote=True)
    revision_field = f'<input type="hidden" name="revision" value="{revision}">'
    dialog_close = f'<button type="button" class="act" data-dialog-close hidden>{tr("Fermer", "Close")}</button>'
    enrollment_body = ""
    if state["armed"]:
        description += '<div class="actions">' + form(token, "pause", tr("Suspendre la collecte", "Pause collection"), revision_field, "secondary") + '</div>'
        description += f'<p class="hint">{tr("La pause garde la sélection et interrompt la revue du collecteur en cours.", "Pausing keeps the selection and interrupts the collector’s current review.")}</p>'
        current_origin = escape(state.get("instance_origin") or state.get("shared_origin") or "", quote=True)
        group_available = bool(state.get("shared_origin"))
        locked_fields = (f'<input type="hidden" name="credential" value="dedicated">'
                         f'<label>{tr("URL GitLab", "GitLab URL")}<input name="origin" type="url" value="{current_origin}"></label>'
                         f'<label>{tr("Chemin du projet", "Project path")}<input name="slug" maxlength="500" placeholder="groupe/sous-groupe/projet" required></label>'
                         f'<label>{tr("Jeton du projet", "Project access token")}<input name="token" type="password" maxlength="256" autocomplete="new-password" required></label>'
                         f'<p class="hint">{tr("Suspends la collecte avant d’inscrire ce projet. La saisie ne sera pas conservée.", "Pause collection before enrolling this project. Entered values will not be retained.")} '
                         f'<a href="/projets#gitlab">{tr("Gérer la collecte", "Manage collection")}</a></p>')
        locked_form = form(token, "save", tr("Ajouter", "Add"), locked_fields, "act primary")
        locked_form = (locked_form.replace('<button class="act primary">', f'<div class="actions">{dialog_close}<button class="act primary" disabled>')
                       .replace('</button></form>', '</button></div></form>'))
        group_content = (project_picker(token, projects, locked=True) if group_available else
                         f'<p>{tr("Le jeton de groupe est déconnecté.", "The group token is disconnected.")}</p>')
        enrollment_body = (f'<fieldset class="enroll-sources"><legend class="visually-hidden">{tr("Mode d’inscription", "Enrollment method")}</legend>'
                           f'<label><input type="radio" name="enrollment_source" value="group" data-enroll-source'
                           f'{" checked" if group_available else ""}><span>{tr("Catalogue du groupe", "Group catalog")}</span></label>'
                           f'<label><input type="radio" name="enrollment_source" value="dedicated" data-enroll-source'
                           f'{"" if group_available else " checked"}><span>{tr("Avec un jeton dédié", "With a project token")}</span></label></fieldset>'
                           f'<div id="enroll-group" data-enroll-variant="group">{group_content}</div>'
                           f'<div id="enroll-own" data-enroll-variant="dedicated">{locked_form}</div>')
    elif state["auth"] == "authorizing":
        description += f'<p class="hint"><a href="/configuration#chatgpt">{tr("Termine la connexion ChatGPT", "Finish connecting ChatGPT")}</a> {tr("pour modifier les accès GitLab.", "to change GitLab access.")}</p>'
        enrollment_body = f'<p>{tr("Termine la connexion ChatGPT avant d’ajouter un projet.", "Finish connecting ChatGPT before adding a project.")}</p>'
    elif state.get("manual_running"):
        description += f'<p class="hint">{tr("Attends la fin de la revue à la demande pour modifier les accès GitLab.", "Wait for the requested review to finish before changing GitLab access.")}</p>'
        enrollment_body = f'<p>{tr("Attends la fin de la revue à la demande avant d’ajouter un projet.", "Wait for the requested review to finish before adding a project.")}</p>'
    else:
        if state["recovery_check"]:
            confirm = ('<label class="choice"><input type="checkbox" name="confirm" value="yes" required>'
                       + tr("J’ai vérifié les publications GitLab en attente après la restauration.", "I checked pending GitLab publications after the restore.") + '</label>')
            description += form(token, "confirm-restore", tr("Confirmer la reprise", "Confirm resumption"), confirm)
        shared_origin = state["shared_origin"]
        fixed_origin = state.get("instance_origin") or shared_origin or next((repo["origin"] for repo in repos if repo["origin"]), "")
        origin = escape(fixed_origin or draft.get("origin", ""), quote=True)
        sign_in = (f' <a href="{escape(fixed_origin, quote=True)}/users/sign_in" target="_blank" '
                   f'rel="noopener noreferrer">{tr("Connexion GitLab", "GitLab sign-in")}</a> {tr("avec passkey selon l’instance.", "with a passkey if supported by the instance.")}' if fixed_origin else "")
        dedicated_slug = escape(draft.get("slug", "") if draft.get("credential") == "dedicated" else "", quote=True)
        group_slug = escape(draft.get("slug", "") if draft.get("credential") == "group" else "", quote=True)
        origin_example = tr("https://gitlab.exemple.fr", "https://gitlab.example.com")
        path_example = tr("groupe/sous-groupe/projet", "group/subgroup/project")
        origin_input = f'<input name="origin" type="url" placeholder="{origin_example}" value="{origin}"'
        shared_fields = (f'<label>{tr("URL GitLab", "GitLab URL")}{origin_input} required></label>'
                         f'<label>{tr("Jeton partagé", "Shared token")}<input name="token" type="password" maxlength="256" autocomplete="new-password" required></label>'
                         '<p class="hint"><a href="https://docs.gitlab.com/user/group/settings/group_access_tokens/" '
                         f'target="_blank" rel="noopener noreferrer">{tr("Créer un jeton de groupe GitLab", "Create a GitLab group token")}</a>. {tr("Enregistre-le une seule fois, puis ajoute tes projets privés.", "Save it once, then add your private projects.")}' + sign_in + '</p>')
        shared_detail = ('<details><summary>' + (tr('Gérer le jeton partagé', 'Manage shared token') if shared_origin else tr('Configurer un jeton partagé', 'Configure a shared token')) + '</summary>'
                         + form(token, "save-shared", tr("Enregistrer le jeton partagé", "Save shared token"), shared_fields, "secondary"))
        shared_revision = escape(state["shared_revision"], quote=True)
        group_fields = (f'<input type="hidden" name="origin" value="{escape(shared_origin, quote=True)}">'
                        f'<input type="hidden" name="shared_revision" value="{shared_revision}">')
        if shared_origin:
            if dependents:
                shared_detail += f'<p class="hint">{tr("Le retrait est refusé tant que les projets indiqués utilisent ce jeton.", "Removal is refused while the listed projects use this token.")}</p>'
            shared_detail += form(token, "remove-shared", tr("Retirer le jeton partagé", "Remove shared token"), group_fields, "danger")
        shared_detail += '</details>'
        dedicated_fields = f"""
<input type="hidden" name="credential" value="dedicated">
<label>{tr("URL GitLab (pour un chemin seul)", "GitLab URL (when using a path)")}{origin_input}></label>
<label>{tr("Chemin ou URL HTTPS du projet", "Project path or HTTPS URL")}<input name="slug" maxlength="500" placeholder="{path_example}" value="{dedicated_slug}" required></label>
<label>{tr("Jeton du projet", "Project token")}<input name="token" type="password" maxlength="256" autocomplete="new-password" required></label>
<p class="hint"><a href="https://docs.gitlab.com/user/project/settings/project_access_tokens/" target="_blank" rel="noopener noreferrer">{tr("Créer un jeton de projet GitLab", "Create a GitLab project token")}</a>. {tr("Le compte bot est détecté automatiquement.", "The bot account is detected automatically.")}{sign_in}</p>
"""
        group_content = (f'<p>{tr("Le jeton de groupe est déconnecté.", "The group token is disconnected.")} '
                         f'<a href="/configuration/gitlab">{tr("Configurer GitLab", "Configure GitLab")}</a></p>')
        if shared_origin:
            group_project = (group_fields + '<input type="hidden" name="credential" value="group">'
                             f'<label>{tr("Chemin ou URL HTTPS du projet hors catalogue", "Path or HTTPS URL of a project outside the catalog")}'
                             f'<input name="slug" maxlength="500" placeholder="{path_example}" value="{group_slug}" required></label>')
            group_content = (project_picker(token, projects)
                             + f'<details><summary>{tr("Inscrire un projet hors catalogue", "Enroll a project outside the catalog")}</summary>'
                             + form(token, "save", tr("Inscrire ce projet avec le jeton de groupe", "Enroll this project with the group token"), group_project, "secondary")
                             + '</details>')
        description += shared_detail
        dedicated_selected = draft.get("credential") == "dedicated" or not shared_origin
        dedicated_form = form(token, "save", tr("Ajouter", "Add"), dedicated_fields, "act primary")
        dedicated_form = (dedicated_form.replace('<button class="act primary">', f'<div class="actions">{dialog_close}<button class="act primary">')
                          .replace('</button></form>', '</button></div></form>'))
        enrollment_body = (f'<fieldset class="enroll-sources"><legend class="visually-hidden">{tr("Source du projet", "Project source")}</legend>'
                           f'<label><input type="radio" name="enrollment_source" value="group" data-enroll-source'
                           f'{"" if dedicated_selected else " checked"}><span>{tr("Catalogue du groupe", "Group catalog")}</span></label>'
                           f'<label><input type="radio" name="enrollment_source" value="dedicated" data-enroll-source'
                           f'{" checked" if dedicated_selected else ""}><span>{tr("Avec un jeton dédié", "With a project token")}</span></label></fieldset>'
                           f'<div id="enroll-group" data-enroll-variant="group">{group_content}</div>'
                           f'<div id="enroll-own" data-enroll-variant="dedicated">'
                           + dedicated_form + '</div>')
        if options := project_options(repos):
            selection = f'<label>{tr("Projet", "Project")}<select name="name">{options}</select></label>'
            description += (f'<details><summary>{tr("Retirer un projet", "Remove a project")}</summary>'
                            f'<p class="hint">{tr("L’historique et le dépôt GitLab sont conservés. Le retrait efface les réglages locaux et le jeton dédié de ce projet.", "History and the GitLab repository are kept. Removal clears this project’s local settings and dedicated token.")}</p>'
                            + form(token, "remove", tr("Retirer", "Remove"), selection, "danger") + '</details>')
        if verified:
            choices = f'<label>{tr("Projet", "Project")}<select name="name">{project_options(verified)}</select></label>'
            configured = [repo for repo in verified if repo["hook_enabled"]]
            dashboard_url = escape(APP_ORIGIN + WEBHOOK, quote=True)
            info = (f'<p class="hint">{tr("Dans GitLab, ouvre", "In GitLab, open")} <strong>{tr("Paramètres → Webhooks", "Settings → Webhooks")}</strong> '
                    f'{tr("du projet, active les événements de commentaire et utilise l’URL", "for the project, enable comment events and use the URL")} <code class="hook-value">{dashboard_url}</code>.</p>'
                    f'<p class="hint">{tr("Télécharge le secret, copie-le dans GitLab puis supprime le fichier local. Chaque génération remplace le secret précédent.", "Download the secret, copy it into GitLab, then delete the local file. Each generation replaces the previous secret.")}</p>'
                    f'<p class="hint">{tr("La commande est réservée aux membres Développeur ou plus du projet.", "The command is restricted to project members with Developer access or higher.")}</p>')
            if configured:
                commands = "".join(f'<li>{escape(repo["slug"])} · <code>@{escape(repo["bot"])} review</code></li>'
                                   for repo in configured)
                info += f'<ul class="hint">{commands}</ul>'
                disable = f'<label>{tr("Projet", "Project")}<select name="name">{project_options(configured)}</select></label>'
                info += form(token, "disable-hook", tr("Désactiver la commande", "Disable the command"), disable, "secondary")
            info += form(token, "enable-hook", tr("Générer et télécharger le secret", "Generate and download the secret"), choices, "secondary")
            description += f'<details><summary>{tr("Commander une revue depuis GitLab", "Request a review from GitLab")}</summary>{info}</details>'
    global_notice = ('<p class="hint management-link">'
                     + (tr("Collecte active", "Collection active") if state["armed"] else tr("Collecte globale suspendue", "Global collection paused"))
                     + f' · <a href="#gitlab">{tr("Gérer la collecte", "Manage collection")}</a></p>')
    open_attr = " open" if projects is not None or draft else ""
    autoload = bool(state.get("shared_origin") and projects is None and not draft and state["auth"] != "authorizing" and not state.get("manual_running"))
    enrollment = (f'<details id="enrollment" data-dialog="enrollment" data-autoload="{int(autoload)}"{open_attr}><summary>{tr("Ajouter un projet", "Add a project")}</summary>'
                  f'<div class="dialog-body"><h2 id="enrollment-title">{tr("Ajouter un projet", "Add a project")}</h2>{enrollment_body}</div></details>')
    return (directory + global_notice + enrollment + '<details id="gitlab" class="panel after">'
            f'<summary>{tr("Gérer la collecte et ajouter des projets", "Manage collection and add projects")}</summary>{description}</details>')


def notice_view(error="", feedback=""):
    if error:
        return f'<p class="notice error" role="alert">{escape(service_error(error))}</p>'
    if feedback:
        return f'<p class="notice" role="status">{escape(feedback)}</p>'
    return ""


def live_review(activity, *, on_card=False):
    label = tr("Revue en cours", "Review in progress")
    event = next((row for row in activity["recent"] if row["status"] == "running"), None)
    if not event:
        return (f'<section class="panel"><h2 class="sectionname">{label}</h2>'
                f'<p class="empty">{tr("Aucune revue en cours.", "No review in progress.")}</p></section>')
    repo = event["project"]
    reference = int(event["pr_id"])
    title = escape(str(event.get("title") or f"Merge request !{reference}"))
    started = event["created_at"]
    prefix = (tr("Démarrée à", "Started at") if started and started[:10] == datetime.now(timezone.utc).date().isoformat()
              else tr("Démarrée ·", "Started ·"))
    if on_card:
        return (f'<section class="minilive"><span class="live-head">{ICONS["activity"]}{label} · !{reference}</span>'
                f'<h2>{title}</h2><p>{prefix} {occurred(started, short=True)}</p></section>')
    elif repo:
        link = f'<a href="{escape(card_url(repo["key"]), quote=True)}">{tr("Voir le projet", "View project")} {ICONS["next"]}</a>'
    else:
        link = tr(UNBOUND_HISTORY, "GitLab identity cannot be verified for this older history.")
    name = escape(str((repo or {}).get("display_name") or event["slug"]))
    return (f'<article class="live"><div class="live-head">{ICONS["activity"]}{label}</div>'
            f'<div class="livebody"><p class="ref">{name} &nbsp;/&nbsp; !{reference}</p><h2>{title}</h2></div>'
            f'<div class="livefoot"><span>{prefix} {occurred(started, short=True)}</span>{link}</div></article>')


def monitored_panel(repos, activity):
    reviewing = {e["project"]["key"] for e in activity["recent"] if e["status"] == "running" and e["project"]}
    rows = []
    for repo in repos:
        collection = repo["collection"]
        if collection["selected"]:
            why = " · ".join(reason(key) for key in (collection["access"], collection["reason"]) if key)
            detail = why or (tr("1 revue en cours", "1 review in progress") if repo["key"] in reviewing else
                             tr("Aucune revue en cours", "No review in progress"))
            name = escape(str(repo.get("display_name") or repo["slug"]))
            details = f'<span><strong>{name}</strong><small>{detail}</small></span>'
            end = ICONS["next"].replace("<svg ", '<svg class="end" ', 1)
            icon = repo.get("icon")
            icon = icon if icon in ("server", "app-window", "book-open", "projects") and icon in ICONS else "projects"
            content = f'<span class="picon">{ICONS[icon]}</span>{details}{end}'
            if repo.get("key"):
                rows.append(f'<a class="project" href="{escape(card_url(repo["key"]), quote=True)}">{content}</a>')
            else:
                rows.append(f'<div class="project">{content}</div>')
    content = ("".join(rows) if rows else
               f'<p class="empty">{tr("Aucune surveillance active.", "No projects are being monitored.")}</p>')
    count_class = "event-meta" if any(r["collection"]["selected"] != r["collection"]["monitored"] for r in repos) else "sr-only"
    return (f'<section class="projects"><div class="sect"><h2>{tr("Projets surveillés", "Monitored projects")}</h2>'
            f'<a class="viewall" href="/projets">{tr("Gérer", "Manage")} {ICONS["next"]}</a></div>{content}'
            f'<p class="{count_class}">{collection_counts(repos)}</p></section>')


def gitlab_access_card(state):
    origin = state.get("instance_origin") or state.get("shared_origin") or ""
    configured = bool(state.get("shared_origin"))
    try:
        host = urlsplit(origin).netloc or origin
    except ValueError:
        host = origin
    token = state.get("shared_token") or {}
    days = token.get("token_days")
    token_error = token.get("token_error")
    credential = ((tr("Jeton de groupe", "Group token") + " · " + str(days) + " " + tr("jour" if days == 1 else "jours", "day" if days == 1 else "days"))
                  if configured and type(days) is int and days > 0 else
                  tr("Jeton de groupe · expiré", "Group token · expired") if configured and type(days) is int else
                  tr("Jeton de groupe · échéance inconnue", "Group token · expiry unknown") if configured else
                  tr("Adresse enregistrée · aucun jeton de groupe", "Address saved · no group token") if origin else
                  tr("Aucune instance configurée", "No instance configured"))
    valid = bool(configured and token.get("token_checked_at") and token_error is None and (type(days) is not int or days > 0))
    label = (tr("Connecté", "Connected") if valid else tr("À vérifier", "Needs checking") if configured and (token_error or type(days) is int and days <= 0)
             else tr("Configuré", "Configured") if configured else tr("Adresse enregistrée", "Address saved") if origin else tr("À configurer", "Setup required"))
    return (f'<a class="service service-card" href="/configuration/gitlab"><header><span class="provider-logo">{ICONS["gitlab"]}</span>'
            f'<h2>GitLab</h2></header><b title="{escape(host, quote=True)}">{escape(host) if host else "—"}</b><p>{credential}</p>'
            f'<div class="servicefoot"><span class="collection {"" if valid else "off"}"><i class="dot" aria-hidden="true"></i>{label}</span>'
            f'<span class="viewall">{tr("Gérer", "Manage")} {ICONS["next"]}</span></div></a>')


def configuration_access(state, token, *, expanded=False):
    access = state.get("codex_access") or {}
    primary = access.get("primary", "chatgpt")
    fallback = bool(access.get("fallback"))
    effective = access.get("effective")
    has_key = bool(access.get("api_key_set"))
    revision = access.get("routing_revision")
    revision_ready = isinstance(revision, str) and bool(revision)
    revision_field = f'<input type="hidden" name="revision" value="{escape(revision if revision_ready else "", quote=True)}">'
    locked = state["armed"] or state.get("manual_running") or state["auth"] == "authorizing" or not revision_ready
    disabled = " disabled" if locked else ""
    hint = (f'<p class="hint">{tr("L’état des accès Codex est indisponible. Actualise avant de modifier les réglages.", "Codex access state is unavailable. Refresh before changing settings.")}</p>'
            if not revision_ready else
            f'<p class="hint">{tr("Suspends la collecte et attends la fin des revues avant de modifier les accès Codex.", "Pause collection and wait for reviews to finish before changing Codex credentials.")} '
            f'<a href="/projets#gitlab">{tr("Gérer la collecte", "Manage collection")}</a></p>' if locked else "")
    key_label = tr("Remplacer la clé", "Replace key") if has_key else tr("Ajouter une clé", "Add key")
    key_fields = (f'<label for="openai-api-key">{tr("Clé API OpenAI", "OpenAI API key")}</label>'
                  f'<input id="openai-api-key" name="api_key" type="password" maxlength="512" placeholder="sk-…" '
                  f'autocomplete="new-password" autocapitalize="off" spellcheck="false" aria-describedby="api-key-help" required{disabled}>')
    if locked:
        key_help = hint.replace('<p class="hint">', '<p id="api-key-help" class="credential-help">', 1)
    else:
        key_help = (f'<p id="api-key-help" class="credential-help">{tr("Colle ici la clé API de ton projet OpenAI. Reviewd la stocke dans son coffre.", "Paste your OpenAI project’s API key. It stays in the vault.")}</p>'
                    f'<a class="text-act credential-link" href="https://platform.openai.com/api-keys" target="_blank" rel="noopener noreferrer">'
                    f'{tr("Ouvrir les clés API OpenAI", "Open OpenAI API keys")}</a>')
    api_form = (f'<form method="post" action="/settings"><input type="hidden" name="csrf" value="{escape(token, quote=True)}">'
                f'<input type="hidden" name="action" value="save-api-key">{revision_field}{key_fields}{key_help}'
                f'<div class="actions"><button type="button" class="act" data-dialog-close hidden>{tr("Fermer", "Close")}</button>'
                f'<button type="submit" class="act primary"{disabled}>{tr("Enregistrer", "Save")}</button></div></form>')
    remove = ""
    if has_key:
        remove_form = form(token, "remove-api-key", tr("Retirer la clé", "Remove key"), revision_field, variant="act quiet")
        if locked:
            remove_form = remove_form.replace('<button class="act quiet">', '<button class="act quiet" disabled>')
        remove = (f'<details id="remove-api-key" data-dialog="remove-api-key"><summary class="act quiet">{tr("Retirer", "Remove")}</summary>'
                  f'<div class="dialog-body"><h2 id="remove-api-key-title">{tr("Retirer la clé API OpenAI ?", "Remove the OpenAI API key?")}</h2>'
                  f'<p>{tr("L’accès API sera indisponible pour les prochaines revues.", "API access will be unavailable for future reviews.")}</p>'
                  f'{hint}{remove_form}</div></details>')
    api_name = tr("API OpenAI", "OpenAI API")
    api = (f'<article class="service api-card"><header><span class="provider-logo">{ICONS["chatgpt"]}</span><h2>{api_name}</h2></header>'
           f'<b>{tr("Clé API", "API key")}</b><p>{tr("Clé configurée", "Key configured") if has_key else tr("Aucune clé configurée", "No key configured")}</p>'
           f'<div class="api-actions"><details id="api-key" data-dialog="api-key"{" open" if expanded else ""}>'
           f'<summary class="act{"" if has_key else " primary"}">{key_label}</summary><div class="dialog-body credential-editor">'
           f'<h2 id="api-key-title">{tr("Remplacer la clé API OpenAI", "Replace OpenAI API key") if has_key else tr("Ajouter une clé API OpenAI", "Add an OpenAI API key")}</h2>'
           f'{api_form}</div></details>{remove}</div></article>')
    choices = "".join(f'<label class="route-choice"><input type="radio" name="primary" value="{key}"'
                      f'{" checked" if key == primary else ""}{disabled}><span>{label}</span></label>'
                      for key, label in (("chatgpt", "ChatGPT"), ("api", api_name)))
    secondary = api_name if primary == "chatgpt" else "ChatGPT"
    next_name = {"chatgpt": "ChatGPT", "api": api_name}.get(effective)
    next_label = (next_name + " · " + (tr("primaire", "primary") if effective == primary else tr("secours", "fallback"))
                  if next_name else tr("En attente d’un accès disponible", "Waiting for an available credential"))
    route_help = ""
    if not revision_ready:
        reason_text = tr("L’état des accès Codex est indisponible. Actualise avant de modifier les réglages.", "Codex access state is unavailable. Refresh before changing settings.")
        label = tr("Actualiser", "Refresh")
        route_help = f'<a class="text-act" href="/configuration" title="{escape(reason_text, quote=True)}" aria-label="{escape(label + " · " + reason_text, quote=True)}">{label}</a>'
    elif locked:
        reason_text = (tr("Suspends la collecte et attends la fin des revues avant de modifier les accès Codex.", "Pause collection and wait for reviews to finish before changing Codex credentials.")
                       if state["armed"] else tr("Termine la connexion ChatGPT avant de modifier les accès Codex.", "Finish connecting ChatGPT before changing Codex credentials.")
                       if state["auth"] == "authorizing" else tr("Attends la fin de la revue avant de modifier les accès Codex.", "Wait for the review to finish before changing Codex credentials."))
        destination = "/projets#gitlab" if state["armed"] else "/configuration/chatgpt" if state["auth"] == "authorizing" else "/#review"
        label = (tr("Gérer la collecte", "Manage collection") if state["armed"] else
                 tr("Connexion en cours", "Sign-in in progress") if state["auth"] == "authorizing" else tr("Revue en cours", "Review in progress"))
        route_help = f'<a class="text-act" href="{destination}" title="{escape(reason_text, quote=True)}" aria-label="{escape(label + " · " + reason_text, quote=True)}">{label}</a>'
    routing = (f'<section class="panel ordered"><div class="sect"><h2>{tr("Ordre des accès Codex", "Codex credential order")}</h2>'
               f'<small class="note">{tr("Selon l’état connu", "Based on known state")}</small></div>'
               f'<form method="post" action="/settings" data-autosubmit><input type="hidden" name="csrf" value="{escape(token, quote=True)}">'
               f'<input type="hidden" name="action" value="save-routing">{revision_field}<div class="route-line"><div><strong>{tr("Primaire", "Primary")}</strong>'
               f'<small>{tr("Utilisé en premier pour chaque revue.", "First choice for each review.")}</small></div>'
               f'<fieldset class="route-choices" aria-label="{tr("Accès primaire", "Primary credential")}">{choices}</fieldset></div>'
               f'<label class="pref-row"><span><strong>{tr("Secours", "Fallback")}</strong><small>'
               f'{tr("Utiliser", "Use")} {secondary} {tr("si le primaire est indisponible.", "if the primary credential is unavailable.")}</small></span>'
               f'<input type="checkbox" name="fallback"{" checked" if fallback else ""}{disabled}><i class="pref-track" aria-hidden="true"></i></label>'
               f'<div class="routing-result"><small>{tr("Prochaine revue", "Next review")}</small><b>{next_label}</b>'
               f'{route_help}<noscript><button class="act"{disabled}>{tr("Enregistrer", "Save")}</button></noscript></div></form></section>')
    return api, routing


def gitlab_detail(state, token, *, expanded=False):
    origin = state.get("instance_origin") or ""
    shared = state.get("shared_origin") or ""
    revision = str(state.get("instance_revision", "legacy"))
    locked = state["armed"] or state.get("manual_running") or state["auth"] == "authorizing"
    disabled = " disabled" if locked else ""
    hint = (f'<p class="hint">{tr("Suspends la collecte et attends la fin des revues avant de modifier les accès.", "Pause collection and wait for reviews to finish before changing credentials.")} '
            f'<a href="/projets#gitlab">{tr("Gérer la collecte", "Manage collection")}</a></p>' if locked else "")
    origin_note = (f'<p id="gitlab-origin-help">{tr("Suspends la collecte avant de changer d’instance.", "Pause collection before changing instances.")} '
                   f'<a class="text-act" href="/projets#gitlab">{tr("Gérer la collecte", "Manage collection")}</a></p>' if locked else
                   f'<p id="gitlab-origin-help">{tr("Aucun jeton requis. Les projets et les jetons restent rattachés à leur instance.", "No token required. Projects and tokens stay with their own instance.")}</p>')
    fields = (f'<input type="hidden" name="expected_origin" value="{escape(origin, quote=True)}">'
              f'<input type="hidden" name="instance_revision" value="{escape(revision, quote=True)}">'
              f'<label for="gitlab-origin-url">{tr("Adresse HTTPS de l’instance", "Instance HTTPS address")}</label>'
              f'<input id="gitlab-origin-url" name="origin" type="url" value="{escape(origin, quote=True)}" '
              f'placeholder="https://gitlab.example.com" autocomplete="off" spellcheck="false" autocapitalize="off" '
              f'aria-describedby="gitlab-origin-help" data-select-on-open required{disabled}>'
              f'{origin_note}')
    origin_form = form(token, "save-origin", tr("Enregistrer l’adresse", "Save address"), fields, "act primary")
    if locked:
        origin_form = origin_form.replace('<button class="act primary">', '<button class="act primary" disabled>')
    instance = (f'<section class="panel host-panel"><div><h2>{tr("Instance GitLab", "GitLab instance")}</h2>'
                f'<code>{escape(origin) if origin else tr("Non configurée", "Not configured")}</code>'
                f'<p>{tr("L’adresse peut être enregistrée seule. Pour lire un dépôt privé, ajoute ensuite son jeton ou celui de son groupe.", "Save the address on its own. To read a private repository, add its project token or a group token afterwards.")}</p>'
                f'</div><details id="gitlab-origin" data-dialog="gitlab-origin"{" open" if expanded else ""}>'
                f'<summary class="act">{tr("Configurer l’instance", "Configure instance")}</summary><div class="dialog-body credential-editor">'
                f'<h2 id="gitlab-origin-title">{tr("Configurer l’instance GitLab", "Configure GitLab instance")}</h2>{origin_form}</div></details></section>')
    shared_token = state.get("shared_token") or {}
    expiry = escape(str(shared_token.get("token_expiry") or tr("Non communiquée", "Not provided")))
    if shared_token.get("token_expiry"):
        try:
            expiry_date = datetime.fromisoformat(shared_token["token_expiry"])
            months = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre")
            expiry = (f'{expiry_date.day} {months[expiry_date.month - 1]} {expiry_date.year} · 00:00 UTC'
                      if LANGUAGE.get() == "fr" else expiry_date.strftime("%B %d, %Y · 00:00 UTC"))
        except (TypeError, ValueError):
            pass
    days = shared_token.get("token_days")
    remaining = f'{int(days)} {tr("jours", "days")}' if isinstance(days, int) else "—"
    checked = shared_token.get("token_checked_at")
    rows = [(tr("Type d’accès", "Credential type"), tr("Jeton de groupe facultatif", "Optional group token"))]
    if shared and shared != origin:
        rows.append((tr("Instance du jeton", "Token instance"), escape(shared)))
    rows.extend(((tr("Expiration", "Expires"), expiry), (tr("Validité restante", "Time remaining"), remaining),
                 (tr("Dernière vérification", "Last checked"), credential_checked(checked))))
    facts = "".join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in rows)
    token_origin = shared or origin
    shared_fields = (f'<input type="hidden" name="origin" value="{escape(token_origin, quote=True)}">'
                     f'<label>{tr("Jeton de groupe", "Group token")}<input name="token" type="password" maxlength="256" '
                     f'autocomplete="new-password" required{disabled}></label>')
    save_shared = form(token, "save-shared", tr("Enregistrer le jeton", "Save token"), shared_fields, "act primary")
    if locked or not token_origin:
        save_shared = save_shared.replace('<button class="act primary">', '<button class="act primary" disabled>')
    remove_fields = (f'<input type="hidden" name="origin" value="{escape(shared, quote=True)}">'
                     f'<input type="hidden" name="shared_revision" value="{escape(state.get("shared_revision", ""), quote=True)}">')
    remove = form(token, "remove-shared", tr("Confirmer le retrait", "Confirm removal"), remove_fields, "act quiet") if shared else ""
    if locked:
        remove = remove.replace('<button class="act quiet">', '<button class="act quiet" disabled>')
    notice = (token_notice(shared_token, tr("Jeton de groupe", "Group token")) if shared_token.get("token_error") not in (None, "expiry-unknown") else "")
    if not token_origin:
        notice += f'<p class="hint">{tr("Enregistre d’abord l’adresse de l’instance.", "Save the instance address first.")}</p>'
    dependents = [repo for repo in state["repos"] if repo.get("uses_shared")]
    if shared:
        remove_notice = (f'<p class="hint">{tr("Le retrait est refusé tant que des projets utilisent ce jeton.", "Removal is refused while projects use this token.")}</p>' if dependents else "")
        remove = (f'<details id="remove-group-token" data-dialog="remove-group-token"><summary class="act quiet">{tr("Retirer le jeton", "Remove token")}</summary>'
                  f'<div class="dialog-body"><h2 id="remove-group-token-title">{tr("Retirer le jeton de groupe", "Remove group token")}</h2>'
                  + hint + remove_notice + remove + '</div></details>')
    checking = bool(state.get("token_check_running"))
    check = form(token, "check-gitlab", tr("Vérification en cours", "Checking") if checking else
                 tr("Vérifier la connexion", "Check connection"), variant="act") if shared else ""
    if checking and shared:
        check = (check.replace('<button class="act">', '<button class="act" disabled>')
                 + f'<a href="/configuration/gitlab">{tr("Actualiser", "Refresh")}</a>')
    shared_valid = bool(shared and shared_token.get("token_checked_at") and shared_token.get("token_error") is None
                        and (type(days) is not int or days > 0))
    shared_label = (tr("Connecté", "Connected") if shared_valid else tr("Configuré", "Configured") if shared
                    else tr("Non configuré", "Not configured"))
    group = (f'<section class="panel service-detail"><div class="sect"><h2>{tr("Jeton de groupe", "Group token")}</h2>'
             f'<span class="collection {"" if shared_valid else "off"}"><i class="dot" aria-hidden="true"></i>{shared_label}</span></div>'
             f'<dl class="facts">{facts}</dl>{notice}<div class="actions">{check}<details id="gitlab-group-token" data-dialog="gitlab-group-token"><summary class="act">'
             f'{tr("Renouveler le jeton", "Renew token") if shared else tr("Ajouter un jeton de groupe", "Add a group token")}</summary>'
             f'<div class="dialog-body"><h2 id="gitlab-group-token-title">{tr("Jeton de groupe GitLab", "GitLab group token")}</h2>{hint}{save_shared}</div></details>{remove}</div></section>')
    links = []
    for repo in state["repos"]:
        if not repo.get("key"):
            continue
        label = tr("Jeton de groupe", "Group token") if repo.get("uses_shared") else tr("Jeton dédié", "Project token") if repo.get("dedicated") else tr("Identité à vérifier", "Identity needs checking")
        name = escape(repo.get("display_name") or repo["slug"].rsplit("/", 1)[-1])
        icon = repo.get("icon")
        project_icon = ICONS[icon] if icon in {"server", "app-window", "book-open"} and icon in ICONS else ICONS["projects"]
        href = escape(card_url(repo["key"]) + "#gitlab-access", quote=True)
        chevron = ICONS["next"].replace("<svg ", '<svg class="end" data-end="true" ', 1)
        links.append(f'<a class="project" href="{href}"><span class="picon">{project_icon}</span><span><strong>{name}</strong><small>{label}</small></span>{chevron}</a>')
    directory = (f'<section class="panel token-directory"><div class="sect"><h2>{tr("Jetons par projet", "Project tokens")}</h2>'
                 f'<a class="act" href="/projets#enrollment">{tr("Ajouter par jeton", "Add with token")}</a></div>'
                 + ("".join(links) if links else f'<p class="empty">{tr("Aucun projet inscrit.", "No enrolled projects.")}</p>') + '</section>')
    return instance + group + directory


def usage_panel(state):
    usage = state.get("usage")
    def count(value):
        return value if type(value) is int and value >= 0 else 0
    def number(value):
        return f"{value:,}" if LANGUAGE.get() == "en" else f"{value:,}".replace(",", " ")
    def period_values(key):
        data = usage.get(key, {}) if isinstance(usage, dict) else {}
        inputs, outputs = count(data.get("input")), count(data.get("output"))
        cached, measured, unmeasured = count(data.get("cached_input")), count(data.get("measured")), count(data.get("unmeasured"))
        total = inputs + outputs
        known = bool(data) and measured > 0
        amount = number(total) if known else "—"
        ratio = round(inputs * 100 / total) if total else 0
        note = (tr("Tentatives enregistrées · Totaux partiels", "Recorded attempts · Partial totals") if unmeasured and known else
                tr("Tentatives enregistrées", "Recorded attempts"))
        if not data:
            note = tr("Données indisponibles", "Data unavailable")
        elif unmeasured:
            note += f' · {unmeasured} ' + tr("sans mesure", "without measurement")
        elif not measured:
            note = tr("Aucune mesure enregistrée", "No measurement recorded")
        if cached:
            note += f' · {tr("Entrée en cache", "Cached input")} {number(cached)}'
        hidden = "" if key == "today" else " hidden"
        return (f'<div data-usage-values="{key}"{hidden}><div class="metertext"><b>{amount}</b> '
                f'{tr("tokens utilisés", "tokens used")}</div><div class="meter" aria-hidden="true"><i class="ratio-{ratio}"></i></div>'
                f'<p class="legend"><span>{tr("Entrée", "Input")} <b>{number(inputs) if known else "—"}</b></span>'
                f'<span>{tr("Sortie", "Output")} <b>{number(outputs) if known else "—"}</b></span></p><p class="note">{note}</p></div>')
    return (f'<section class="panel usage"><div class="sect"><h2>{tr("Consommation Codex", "Codex usage")}</h2>'
            f'<div class="period" role="group" aria-label="{tr("Période de consommation", "Usage period")}">'
            f'<button type="button" data-usage-period="today" aria-pressed="true">{tr("Aujourd’hui", "Today")}</button>'
            f'<button type="button" data-usage-period="seven_days" aria-pressed="false">{tr("7 jours", "7 days")}</button></div></div>'
            + period_values("today") + period_values("seven_days") + '</section>')


def access_summary(state):
    def credential(token, configured):
        if not configured:
            return tr("Déconnecté", "Disconnected")
        error = token.get("token_error")
        if error and error != "expiry-unknown":
            return reason(error, tr("À vérifier", "Needs attention"))
        days = token.get("token_days")
        if type(days) is int:
            if days <= 0:
                return tr("Expiré ou à échéance aujourd’hui", "Expired or due today")
            return f'{tr("Expire dans", "Expires in")} {days} ' + tr("jour" if days == 1 else "jours", "day" if days == 1 else "days")
        return tr("Connecté · échéance non communiquée", "Connected · expiry unavailable")
    shared = bool(state.get("shared_origin"))
    rows = [(tr("Jeton GitLab partagé", "Shared GitLab token"), escape(credential(state.get("shared_token", {}), shared)))]
    auth, _ = auth_label(state["auth"])
    chat_status = escape(tr("Connectée · date inconnue", "Connected · expiry unavailable") if state["auth"] == "connected" else auth)
    checked = state.get("chatgpt_checked_at")
    if state["auth"] == "connected" and isinstance(checked, str):
        try:
            checked_date = datetime.strptime(checked, "%Y-%m-%d %H:%M:%S").date()
        except ValueError:
            pass
        else:
            prefix = (tr("Connectée · vérifiée à", "Connected · checked at") if checked_date == datetime.now(timezone.utc).date()
                      else tr("Connectée · vérifiée le", "Connected · checked on"))
            chat_status = prefix + " " + credential_checked(checked, time_only=checked_date == datetime.now(timezone.utc).date())
    rows.append((tr("Session ChatGPT", "ChatGPT session"), chat_status))
    for repo in state["repos"]:
        if repo.get("dedicated"):
            name = str(repo.get("display_name") or repo["slug"])
            value = credential(repo, repo.get("token_configured"))
            days = repo.get("token_days")
            if repo.get("token_configured") and repo.get("token_error") in (None, "expiry-unknown") and type(days) is int and days > 0:
                value = f'{tr("Jeton dédié", "Project token")} · {days} ' + tr("jour" if days == 1 else "jours", "day" if days == 1 else "days")
            rows.append((name, escape(value)))
    facts = "".join(f'<div><dt>{escape(label)}</dt><dd>{value}</dd></div>' for label, value in rows)
    return (f'<section class="panel"><div class="sect"><h2>{tr("Validité des accès", "Credential status")}</h2>'
            f'<a href="/configuration" class="viewall">{tr("Gérer", "Manage")} {ICONS["next"]}</a></div>'
            f'<dl class="facts">{facts}</dl></section>')


def view(page, state, token, *, error="", draft=None, projects=None, mrs=None, feedback="", operator_user=None):
    draft = draft or {}
    activity = state["activity"]
    notice = notice_view(error, feedback)
    if not notice and state["recovery_check"]:
        notice = (f'<p class="notice">{tr("Collecte suspendue après restauration.", "Collection paused after restore.")} '
                  f'{tr("Seules les publications présentes dans la sauvegarde sont affichées.", "Only publications present in the backup are shown.")} '
                  f'<a href="/projets#gitlab">{tr("Vérifie aussi GitLab depuis la sauvegarde avant de reprendre.", "Also check GitLab for changes since the backup before resuming.")}</a></p>')
    elif not notice and state.get("interruption_pending"):
        notice = f'<p class="notice">{tr("Arrêt de la revue précédente en cours de vérification. Les nouvelles demandes sont suspendues. Si l’arrêt a été forcé et que cet état persiste, redémarre l’application.", "The previous review is being checked for termination. New requests are suspended. If termination was forced and this persists, restart the application.")}</p>'
    elif not notice and activity["uncertain"]:
        notice = f'<p class="notice">{tr("Des publications GitLab restent à vérifier avant de les reprendre.", "Check pending GitLab publications before resuming them.")}</p>'
    if page == "/configuration/gitlab":
        return layout("/configuration", "GitLab", notice + gitlab_detail(state, token),
                      caption=f'<p class="caption">{tr("Instance et accès aux projets", "Instance and project access")}</p>',
                      back=f'<a class="back" href="/configuration">← {tr("Configuration", "Settings")}</a>')
    if page == "/configuration/chatgpt":
        return layout("/configuration", "ChatGPT", notice + chatgpt_panel(state, token, expanded=bool(error or feedback)),
                      caption=f'<p class="caption">{tr("Session utilisée par Codex", "Session used by Codex")}</p>',
                      back=f'<a class="back" href="/configuration">← {tr("Configuration", "Settings")}</a>')
    if page == "/configuration":
        auth, mood = auth_label(state["auth"])
        available = state.get("usage_allowed")
        usage = ({True: tr("Usage Codex inclus disponible", "Included Codex usage available"),
                  False: tr("Usage Codex inclus indisponible", "Included Codex usage unavailable"),
                  None: tr("Usage Codex inclus à vérifier", "Check included Codex usage")}[available]
                 if state["auth"] == "connected" else tr("Accès déconnecté", "Access disconnected"))
        account_label = str(state.get("chatgpt_account_label") or tr("Compte ChatGPT", "ChatGPT account"))
        account = escape(account_label)
        session = (tr("Session active · échéance non communiquée", "Active session · expiry not provided")
                   if state["auth"] == "connected" else usage)
        chat = (f'<a id="chatgpt" class="service service-card" href="/configuration/chatgpt"><header>'
                f'<span class="provider-logo">{ICONS["chatgpt"]}</span><h2>ChatGPT</h2></header>'
                f'<b title="{escape(account_label, quote=True)}">{account}</b><p>{session}</p><span class="sr-only">{usage}</span><div class="servicefoot">'
                f'<span class="collection {"off" if mood else ""}"><i class="dot" aria-hidden="true"></i>{auth}</span>'
                f'<span class="viewall">{tr("Gérer", "Manage")} {ICONS["next"]}</span></div></a>')
        api, routing = configuration_access(state, token)
        services = f'<h2 class="config-title">{tr("Connexions", "Connections")}</h2><div class="details services-grid">{gitlab_access_card(state)}{chat}{api}</div>'
        return layout(page, tr("Configuration", "Settings"), notice + cadence_panel(state, token, draft) + services + routing,
                      caption=f'<p class="caption">{tr("Surveillance et accès utilisés par Reviewd", "Monitoring and credentials used by Reviewd")}</p>',
                      status=language_panel())
    if page == "/projets":
        count = len(state["repos"])
        selected = sum(bool(repo["collection"]["selected"]) for repo in state["repos"])
        monitored = sum(bool(repo["collection"]["monitored"]) for repo in state["repos"])
        caption = f'{count} {tr("inscrits", "enrolled")} · {monitored} {tr("en surveillance", "monitored")}'
        if state["armed"] and selected != monitored:
            caption += f' · {selected} {tr("sélectionnés", "selected")}'
        return layout(page, tr("Projets GitLab", "GitLab projects"), notice + gitlab_panel(state, token, draft, projects, operator_user=operator_user),
                      caption=f'<p class="caption">{caption}</p>')

    if (state["mode"] != "running" and not state.get("manual_running")
            and not state.get("interruption_pending") and activity["running"]):
        activity["attention"] += activity["running"]
        activity["running"] = 0
        for event in activity["recent"]:
            if event["status"] == "running":
                event["status"] = "interrupted"
    completed_events = [event for event in activity["recent"] if event["status"] != "running"]
    visible_activity = {**activity, "recent": completed_events[:3]}
    request_link = f'<a class="viewall" href="#review-tools">{tr("Revue à la demande", "Review on request")} {ICONS["next"]}</a>'
    metrics, history = activity_cards({"activity": visible_activity}, token, header_action=request_link)
    additional_history = ""
    if completed_events[3:]:
        _, remaining = activity_cards({"activity": {**activity, "recent": completed_events[3:]}}, token)
        additional_history = f'<details><summary>{tr("Autres revues récentes", "More recent reviews")}</summary>{remaining}</details>'
    repos = state["repos"]
    picked = [item for item in repos if item["collection"]["selected"]]
    active = state["mode"] == "running" and any(repo["collection"]["monitored"] for repo in repos)
    counts = ((tr("Projets surveillés", "Monitored projects"), sum(bool(repo["collection"]["monitored"]) for repo in repos)),
              (tr("Revue en cours", "Review in progress"), activity["running"]),
              (tr("Terminées aujourd’hui", "Completed today"), activity["completed_today"])
              if "completed_today" in activity else (tr("Terminées", "Completed"), activity["completed"]))
    top_metrics = ''.join(f'<div><dt>{label}</dt><dd>{int(value)}</dd></div>' for label, value in counts)
    review_tools = (f'<details id="review-tools"{" open" if mrs is not None or error else ""}>'
                    f'<summary>{tr("Revue à la demande", "Review on request")}</summary>{request_panel(state, token, mrs)}'
                    + additional_history + f'<details><summary>{tr("Statistiques des revues", "Review statistics")}</summary>{metrics}</details></details>')
    work = (f'<dl class="stats">{top_metrics}</dl><div class="workarea">{live_review(activity)}{monitored_panel(repos if state["armed"] else [], activity)}</div>'
            + history + uncertain_publications(activity) + f'<div class="lower">{usage_panel(state)}{access_summary(state)}</div>' + review_tools)
    today = datetime.now(timezone.utc).date().isoformat()
    interval_label = interval_duration(state["poll_interval"])
    if active:
        why = f'{tr("Recherche de merge requests", "Merge request polling")} · {interval_label}'
    elif not picked:
        why = tr("Aucun projet en surveillance", "No projects monitored")
    elif state["recovery_check"]:
        why = reason("restore")
    elif state.get("interruption_pending"):
        why = tr("Arrêt de la revue précédente en cours de vérification", "Previous review termination is being checked")
    else:
        why = next((reason(repo["collection"].get("access")) or reason(repo["collection"].get("reason")) for repo in picked
                    if repo["collection"].get("access") or repo["collection"].get("reason")), "") or tr("Collecte suspendue", "Collection paused")
    watch = (f'<div class="watch-note"><span class="collection{"" if active else " off"}"><i class="dot" aria-hidden="true"></i>'
             f'{tr("Surveillance GitLab", "GitLab monitoring") if active else tr("Surveillance en pause", "Monitoring paused")}</span>'
             f'<small>{escape(why)}</small></div>')
    return layout(page, tr("Vue d’ensemble", "Overview"), notice + work,
                  caption=f'<p class="caption"><time class="today" datetime="{today}">{today}</time></p>', status=watch)


def reenrollment_panel(result, token, error):
    key = escape(result["card"]["key"], quote=True)
    shared = escape(result["shared_revision"], quote=True)
    if not result.get("collection_paused", True):
        content = f'<p>{tr("Suspends la collecte dans les réglages GitLab avant de réinscrire ce projet.", "Pause collection in GitLab settings before re-enrolling this project.")}</p>'
    elif not result["enrollment_allowed"]:
        content = f'<p>{tr("Les inscriptions actuelles utilisent une autre instance GitLab.", "Current enrollments use another GitLab instance.")}</p>'
    elif not result["remaining"]:
        content = f'<p>{tr("Les dix places sont occupées. Retire un projet pour libérer une place.", "All ten slots are occupied. Remove a project to free a slot.")}</p>'
    else:
        group = f'<option value="group">{tr("Jeton de groupe configuré", "Configured group token")}</option>' if shared else (
            f'<option value="group" disabled>{tr("Jeton de groupe indisponible", "Group token unavailable")}</option>')
        fields = (f'<input type="hidden" name="key" value="{key}">'
                  f'<input type="hidden" name="shared_revision" value="{shared}">'
                  f'<label>{tr("Type de jeton", "Token type")}<select name="credential" required>'
                  f'<option value="">{tr("Choisir un type de jeton", "Choose a token type")}</option>' + group +
                  f'<option value="dedicated">{tr("Jeton dédié au projet", "Project token")}</option></select></label>'
                  f'<label>{tr("Nouveau jeton du projet (si dédié)", "New project token (if dedicated)")}<input name="token" type="password" maxlength="256" '
                  'autocomplete="new-password"></label>')
        content = (form(token, "reenroll", tr("Réinscrire ce projet", "Re-enroll this project"), fields) +
                   f'<p><a href="{escape(card_url(result["card"]["key"]), quote=True)}">{tr("Annuler", "Cancel")}</a></p>')
        if not shared:
            content += f'<p class="hint"><a href="/projets#gitlab">{tr("Configurer un jeton de groupe", "Configure a group token")}</a></p>'
    return (f'<details id="reinscription" class="panel"{" open" if error else ""}>'
            f'<summary>{tr("Réinscrire le projet", "Re-enroll the project")}</summary>'
            f'<p>{tr("L’historique reste sur cette fiche. Les réglages du projet repartent de zéro. Après la réinscription, sélectionne le projet pour la collecte et configure sa commande GitLab si nécessaire.", "History stays on this card. Project settings are reset. After re-enrollment, select the project for collection and configure its GitLab command if needed.")}</p>'
            + content + '</details>')


def card_view(result, token, error="", *, project_token=""):
    card = result.get("card")
    notice = notice_view(error)
    title, details, caption, footer = tr("Fiche projet", "Project details"), "", "", ""
    if card:
        title = escape(card.get("display_name") or card["slug"].rsplit("/", 1)[-1])
        label = tr("Projet archivé", "Archived project") if card.get("archived") else tr("Projet inscrit", "Enrolled project")
        caption = (f'<p class="caption">{escape(card["slug"])} · {label} · {escape(card["origin"])}</p>'
                   if card.get("archived") else f'<p class="caption">{escape(card["slug"])}</p>')
        metrics, history = activity_cards({"activity": result["activity"]}, token)
        history = history.replace(f'<h2>{tr("Dernières revues", "Recent reviews")}</h2>',
                                  f'<h2>{tr("Historique des revues", "Review history")}</h2>')
        if card.get("archived"):
            details += reenrollment_panel(result, project_token, error) + metrics
        else:
            fields = f'<input type="hidden" name="key" value="{escape(card["key"], quote=True)}">'
            selected = bool(result.get("armed") and card["collection"]["selected"])
            activation_revision = escape(str(result.get("activation_revision", "")), quote=True)
            switch_action = "pause-project" if selected else "resume-project"
            selected_label = monitoring_label(selected, card)
            busy = bool(result.get("manual_running"))
            toggle = (f'<form method="post" action="/settings"><input type="hidden" name="csrf" value="{escape(project_token, quote=True)}">'
                      f'<input type="hidden" name="action" value="{switch_action}">{fields}'
                      f'<input type="hidden" name="revision" value="{activation_revision}">'
                      f'<button type="submit" class="switch" role="switch" aria-checked="{str(selected).lower()}"'
                      f' aria-label="{tr("Surveillance du projet", "Project monitoring")}"{" disabled" if busy else ""}>'
                      f'<i aria-hidden="true"></i><span>{selected_label}</span></button></form>')
            access = (tr("Jeton de groupe", "Group token") if card.get("uses_shared") else
                      tr("Jeton dédié", "Project token") if card.get("dedicated") else tr("Jeton d’inscription", "Enrollment token"))
            branch = escape(str(card.get("default_branch") or tr("Non communiquée", "Not provided")))
            monitoring = (tr("Intervalle global", "Global interval") + " · " + interval_duration(result["poll_interval"])
                          if card["collection"]["monitored"] else
                          reason(card["collection"].get("reason"), tr("Surveillance inactive", "Monitoring inactive")))
            surveillance_rows = ((tr("Inscription", "Enrollment"), label),
                                 (tr("Branche par défaut", "Default branch"), branch),
                                 (tr("Collecte", "Collection"), monitoring),
                                 (tr("Accès GitLab", "GitLab access"), f'<a class="viewall" href="#gitlab-access">{access} {ICONS["next"]}</a>'))
            surveillance = "".join(f'<div><dt>{name}</dt><dd>{value}</dd></div>' for name, value in surveillance_rows)
            surveillance_detail, _ = project_surveillance(card)
            activity = result["activity"]
            completed = activity.get("completed_today")
            completed_label = str(completed) if type(completed) is int else tr("Indisponible", "Unavailable")
            last = next((event for event in activity["recent"] if event["status"] == "success"), None)
            last_label = (occurred(last.get("finished_at") or last.get("created_at"), short=True)
                          + f' · !{int(last["pr_id"])}' if last else tr("Aucune connue", "None known"))
            usage = (result.get("usage") or card.get("usage") or {}).get("today")
            if isinstance(usage, dict) and all(type(usage.get(k)) is int and usage[k] >= 0 for k in ("input", "output", "measured", "unmeasured")):
                total = usage["input"] + usage["output"]
                formatted = f'{total:,}' if LANGUAGE.get() == "en" else f'{total:,}'.replace(",", " ")
                if usage["unmeasured"]:
                    used = (f'{tr("Au moins", "At least")} {formatted} · {tr("données incomplètes", "incomplete data")}'
                            if total else tr("Indisponible · données incomplètes", "Unavailable · incomplete data"))
                elif not usage["measured"]:
                    used = tr("Indisponible", "Unavailable")
                else:
                    used = formatted
            else:
                used = tr("Indisponible", "Unavailable")
            activity_rows = ((tr("Revues terminées", "Completed reviews"), completed_label),
                             (tr("Dernière revue terminée", "Last completed review"), last_label),
                             (tr("Tokens utilisés", "Tokens used"), used))
            today = "".join(f'<div><dt>{name}</dt><dd>{value}</dd></div>' for name, value in activity_rows)
            details += (f'<div class="details"><section class="panel"><div class="sect"><h2>{tr("Surveillance", "Monitoring")}</h2>{toggle}</div>'
                        f'<dl class="facts">{surveillance}</dl>'
                        + f'</section><section class="panel"><div class="sect"><h2>{tr("Activité du jour", "Today’s activity")}</h2></div><dl class="facts">{today}</dl></section></div>')
            if any(event["status"] == "running" for event in activity["recent"]):
                details += live_review(activity, on_card=True)
            options = card.get("review_options")
            revision = str(card.get("review_options_revision", ""))
            criteria = (("tests", tr("Tests", "Tests"), tr("Repérer les comportements modifiés sans test.", "Find changed behavior without test coverage.")),
                        ("security", tr("Sécurité", "Security"), tr("Examiner les contrôles d’accès et les données sensibles.", "Check access controls and sensitive data handling.")),
                        ("performance", tr("Performances", "Performance"), tr("Signaler les coûts évitables dans le diff.", "Flag unnecessary work introduced by the diff.")),
                        ("inline", tr("Commentaires en ligne", "Inline comments"), tr("Placer les remarques sur les lignes concernées.", "Post findings on the relevant lines.")))
            option_rows = ""
            if isinstance(options, dict) and revision and all(type(options.get(key)) is bool for key, _, _ in criteria):
                for key, name, description in criteria:
                    current = options[key]
                    option_rows += (f'<div class="pref-row"><span><strong>{name}</strong><small>{description}</small></span>'
                                    f'<form method="post" action="/settings"><input type="hidden" name="csrf" value="{escape(project_token, quote=True)}">'
                                    f'<input type="hidden" name="action" value="save-review-options">{fields}'
                                    f'<input type="hidden" name="revision" value="{escape(revision, quote=True)}">'
                                    f'<input type="hidden" name="option" value="{key}"><input type="hidden" name="enabled" value="{str(not current).lower()}">'
                                    f'<button type="submit" class="switch" role="switch" aria-label="{name}" aria-checked="{str(current).lower()}"><i aria-hidden="true"></i>'
                                    f'<span class="sr-only">{tr("Activé", "On") if current else tr("Désactivé", "Off")}</span></button></form></div>')
                scope = " · ".join([tr("Logique du code", "Code logic")] + [name for key, name, _ in criteria[:3] if options[key]])
                preview = (f'<div class="opt-preview"><strong>{tr("Prochaine revue", "Next review")}</strong><span>{scope}</span>'
                           f'<small>{tr("Résumé et commentaires en ligne", "Summary and inline comments") if options["inline"] else tr("Résumé seul", "Summary only")}</small></div>')
            else:
                option_rows = f'<p class="hint">{tr("Options de revue indisponibles.", "Review settings unavailable.")}</p>'
                preview = ""
            hook_action = "disable-hook" if card.get("hook_enabled") else "enable-hook"
            hook_disabled = bool(result.get("armed") or result.get("manual_running"))
            hook = (f'<div class="pref-row"><span><strong>{tr("Commande dans GitLab", "GitLab comment command")} '
                    f'<a class="text-act" href="#webhook-info" aria-label="{tr("Configurer le webhook", "Configure webhook")}">{tr("Configurer", "Configure")}</a></strong>'
                    f'<small>{tr("Autoriser une demande par commentaire de MR. Webhook requis.", "Allow requests in merge request comments. Requires a webhook.")}</small></span>'
                    f'<form method="post" action="/settings"><input type="hidden" name="csrf" value="{escape(token, quote=True)}">'
                    f'<input type="hidden" name="action" value="{hook_action}"><input type="hidden" name="return_to" value="card"><input type="hidden" name="name" value="{escape(card["key"], quote=True)}">'
                    f'<button type="submit" class="switch" role="switch" aria-label="{tr("Commande dans GitLab", "GitLab comment command")}" '
                    f'aria-checked="{str(bool(card.get("hook_enabled"))).lower()}"{" disabled" if hook_disabled else ""}>'
                    f'<i aria-hidden="true"></i><span class="sr-only">{tr("Activée", "On") if card.get("hook_enabled") else tr("Désactivée", "Off")}</span></button></form></div>')
            if card.get("hook_enabled"):
                hook += (f'<p class="hint">{tr("Commande dans une MR", "Merge request command")} <code>@{escape(card["bot"])} review</code> · '
                         f'{tr("Webhook", "Webhook")} <code>{escape(APP_ORIGIN + WEBHOOK)}</code></p>')
            hook += (f'<details id="webhook-info"><summary>{tr("Configurer le webhook", "Configure webhook")}</summary>'
                     f'<p class="hint">{tr("Dans GitLab, ouvre Paramètres → Webhooks du projet et active les événements de commentaire.", "In GitLab, open the project’s Settings → Webhooks and enable comment events.")} '
                     f'{tr("Utilise l’adresse", "Use the address")} <code>{escape(APP_ORIGIN + WEBHOOK)}</code>. '
                     f'{tr("L’activation télécharge un secret : copie-le dans GitLab puis supprime le fichier local.", "Enabling downloads a secret: copy it into GitLab, then delete the local file.")}</p>'
                     + (f'<p class="hint">{tr("Suspends la collecte et attends la fin des revues pour modifier la commande GitLab.", "Pause collection and wait for reviews to finish before changing the GitLab command.")}</p>' if hook_disabled else '') + '</details>')
            option_toggle = toggle.replace(f'<span>{selected_label}</span>', f'<span class="sr-only">{selected_label}</span>')
            auto = (f'<div class="pref-row"><span><strong>{tr("Revue automatique", "Automatic reviews")}</strong>'
                    f'<small>{tr("Examiner les nouvelles révisions détectées.", "Review newly detected revisions.")}</small></span>{option_toggle}</div>')
            details += (f'<section class="panel project-options"><h2>{tr("Options de revue", "Review settings")}</h2><div class="option-grid">'
                        f'<div><h3>{tr("Déclenchement", "Triggers")}</h3>{auto}{hook}</div><div><h3>{tr("Contenu et publication", "Content and publishing")}</h3>{option_rows}</div></div>{preview}</section>')
            token_error = card.get("token_error")
            days = card.get("token_days")
            expired = type(days) is int and days <= 0
            token_status = (tr("À vérifier", "Needs checking") if not card.get("token_configured") or expired or token_error not in (None, "expiry-unknown")
                            else tr("Configuré · validité à vérifier", "Configured · validity needs checking") if not card.get("token_expiry")
                            else tr("Configuré", "Configured"))
            expiry = escape(str(card.get("token_expiry") or tr("Non communiquée", "Not provided")))
            if card.get("token_expiry"):
                try:
                    expiration = datetime.strptime(card["token_expiry"], "%Y-%m-%d")
                except (TypeError, ValueError):
                    pass
                else:
                    months = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre")
                    expiry = (f'{expiration.day} {months[expiration.month - 1]} {expiration.year}' if LANGUAGE.get() == "fr"
                              else expiration.strftime("%B %d, %Y"))
            token_facts = (f'<div><dt>{tr("Identifiant utilisé", "Credential")}</dt><dd>{access}</dd></div>'
                           f'<div><dt>{tr("Expiration", "Expires")}</dt><dd>{expiry}</dd></div>')
            actions = ""
            if card["dedicated"]:
                if result["collection_paused"] and not busy:
                    credential_revision = escape(card["credential_revision"], quote=True)
                    renewal = (fields + f'<input type="hidden" name="revision" value="{credential_revision}">'
                               f'<label>{tr("Nouveau jeton du même bot", "New token for the same bot")}'
                               '<input name="token" type="password" maxlength="256" autocomplete="new-password" required></label>')
                    actions += (f'<details{" open" if error else ""}><summary class="act">{tr("Renouveler le jeton dédié", "Renew project token")}</summary>'
                                + form(project_token, "renew-project", tr("Enregistrer le nouveau jeton", "Save the new token"), renewal, "act primary") + '</details>')
                else:
                    actions += f'<p class="hint">{tr("Suspends la collecte et attends la fin des revues à la demande pour renouveler ce jeton.", "Pause collection and wait for requested reviews to finish before renewing this token.")}</p>'
            else:
                actions += f'<a class="act" href="/configuration/gitlab">{tr("Gérer le jeton de groupe", "Manage group token")}</a>'
            diagnostics = (f'<a class="viewall" href="#project-diagnostics" aria-label="{tr("Détails de surveillance", "Monitoring details")}">'
                           f'{tr("Détails", "Details")} {ICONS["next"]}</a>')
            token_warning = (token_notice(card, access) if card.get("token_configured") and
                             (token_error not in (None, "expiry-unknown") or type(days) is int and days <= 14) else "")
            details += (f'<section class="panel token-panel" id="gitlab-access"><div class="sect"><h2>{tr("Accès GitLab du projet", "Project GitLab access")}</h2>'
                        f'<span class="collection {"off" if expired or token_error or not card.get("token_configured") else ""}"><i class="dot" aria-hidden="true"></i>{token_status}</span></div>'
                        f'<dl class="facts">{token_facts}</dl>{token_warning}'
                        f'<div class="actions">{actions}{diagnostics}</div><details id="project-diagnostics"><summary>{tr("Détails de surveillance", "Monitoring details")}</summary>'
                        f'<p class="hint">{tr("Instance GitLab", "GitLab instance")} · {escape(card["origin"])}</p>{surveillance_detail}</details></section>')
            can_remove = result["collection_paused"] and result.get("manual_running") is False
            removal = (f'<p class="hint">{tr("L’historique et le dépôt GitLab sont conservés. Le retrait efface les réglages locaux et le jeton dédié de ce projet.", "History and the GitLab repository are kept. Removal clears this project’s local settings and dedicated token.")}</p>'
                       + form(project_token, "remove-project", tr("Confirmer le retrait", "Confirm removal"), fields, "danger")
                       if can_remove else
                       f'<p class="hint">{tr("Suspends la collecte avant de retirer ce projet ; son dépôt GitLab et son historique seront conservés.", "Pause collection before removing this project; its GitLab repository and history will be kept.")}</p>'
                       f'<div class="actions"><button type="button" class="act" data-dialog-close hidden>{tr("Fermer", "Close")}</button>'
                       f'<a class="act primary" href="/projets#gitlab">{tr("Gérer la collecte", "Manage collection")}</a></div>')
            footer = (f'<div class="detailfoot"><details id="remove-project" data-dialog="remove-project"><summary class="act quiet">{tr("Retirer de Reviewd", "Remove from Reviewd")}</summary>'
                      f'<div class="dialog-body"><h2 id="remove-project-title">{tr("Retirer", "Remove")} {title} {tr("de Reviewd ?", "from Reviewd?")}</h2>'
                      + removal + '</div></details></div>')
        if card.get("archived") and any(event["status"] == "running" for event in result["activity"]["recent"]):
            details += live_review(result["activity"], on_card=True)
        details += history + uncertain_publications(result["activity"], project_card=True)
        if prior := result.get("prior_publications"):
            rows = "".join(f'<li>MR !{int(event["pr_id"])} · {tr("Publication confirmée", "Publication confirmed")}</li>' for event in prior)
            details += f'<section class="panel"><h2>{tr("Publications antérieures vérifiées", "Verified earlier publications")}</h2><ul>{rows}</ul></section>'
        page = result["legacy_page"]
        if result["legacy_more"]:
            next_url = escape(card_url(card["key"], history_page=page + 1), quote=True)
            details += f'<p><a href="{next_url}">{tr("Publications héritées suivantes", "Next legacy publications")}</a></p>'
        if page > 1:
            previous = escape(card_url(card["key"], history_page=page - 1), quote=True)
            details += f'<p><a href="{previous}">{tr("Publications héritées précédentes", "Previous legacy publications")}</a></p>'
        if result["activity"]["manual"]:
            details += request_panel({"repos": [], "activity": result["activity"], "auth": "",
                                      "recovery_check": False}, token, None, show_request=False)
    return layout("/projets", title, notice + details + footer, caption=caption,
                  back=f'<a class="back" href="/projets">← {tr("Projets", "Projects")}</a>')


class StatusHandler(BaseHTTPRequestHandler):
    server_version = "Reviewd"
    sys_version = ""

    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, *_):
        pass

    def send(self, status, body=b"", content_type="text/plain; charset=utf-8", location=None, *, download=False, view_path=None):
        self.send_response(status)
        if view_path and self.headers.get("X-Reviewd-View") == "1":
            self.send_header("Content-Location", view_path)
            body = body.replace(VIEW_ASSETS.encode(), b"", 1)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CSP)
        if getattr(self, "response_language", None):
            self.send_header("Set-Cookie", f"reviewd_lang={self.response_language}; Path=/; Max-Age=31536000; Secure; HttpOnly; SameSite=Lax")
        if location:
            self.send_header("Location", location)
        if download:
            self.send_header("Content-Disposition", 'attachment; filename="reviewd-webhook.txt"')
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def authenticate(self):
        try:
            user = admin_user(self.client_address[0], self.headers)
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            self.send(503, self.message("Le service d’identité Cloudron est indisponible.\n", "The Cloudron identity service is unavailable.\n").encode())
            return None
        if not user:
            self.send(403, self.message("Un accès administrateur Cloudron ou opérateur de cette application est requis.\n", "Cloudron administrator or application operator access is required.\n").encode())
        return user

    def language(self):
        try:
            cookies = SimpleCookie()
            cookies.load(self.headers.get("Cookie", ""))
            value = cookies.get("reviewd_lang")
            if value and value.value in {"fr", "en"}:
                return value.value
        except CookieError:
            pass
        preference, best = "fr", 0.0
        for entry in self.headers.get("Accept-Language", "")[:1024].lower().split(","):
            match = re.fullmatch(r"\s*(fr|en)(?:-[a-z0-9-]+)?\s*(?:;\s*q=(0(?:\.\d{0,3})?|1(?:\.0{0,3})?))?\s*", entry)
            if match:
                weight = float(match[2] or 1)
                if weight > best:
                    preference, best = match[1], weight
        return preference

    def message(self, fr, en):
        return en if self.language() == "en" else fr

    def render(self, user, page, *, error="", status=None, language=None, publication_page=None, **options):
        context = LANGUAGE.set(language or self.language())
        identity = CURRENT_OPERATOR.set(user)
        try:
            state = (operator("state", user, {"publications_page": publication_page})
                     if publication_page else operator("state", user))
            if "error" in state:
                raise ValueError
            body = view(page, state, csrf(user), error=error, operator_user=user, **options)
        except (OSError, ValueError, TypeError, KeyError):
            status = 503
            body = layout(page, tr(PAGES[page], {"/": "Home", "/projets": "Projects", "/configuration": "Settings"}.get(page, PAGES[page])),
                          notice_view(tr("Le service Reviewd est momentanément indisponible.", "The Reviewd service is temporarily unavailable.")))
        finally:
            LANGUAGE.reset(context)
            CURRENT_OPERATOR.reset(identity)
        self.send(status or (422 if error else 200), body, "text/html; charset=utf-8", view_path=page)

    def do_GET(self):
        if self.path == "/health":
            self.send(200, b"ok\n")
        elif self.path == "/icon.png":
            self.send(200, ICON.read_bytes(), "image/png")
        elif self.path.startswith("/fiche?") or self.path == "/fiche/ancien-lien" or re.fullmatch(r"/fiche/[0-9]+(?:/acces)?", self.path):
            user = self.authenticate()
            if user:
                self.render_card(user)
        elif self.path in PAGES or self.path in {"/?review=queued", "/?review=pending"}:
            user = self.authenticate()
            if user:
                self.render(user, self.path.split("?", 1)[0])
        elif re.fullmatch(r"/\?publications=[1-9][0-9]{0,5}", self.path):
            user = self.authenticate()
            if user:
                self.render(user, "/", publication_page=self.path.split("=", 1)[1])
        else:
            self.send(404, b"Not found\n")

    def render_card(self, user):
        if not self.path.startswith("/fiche?"):
            self.send_card(user, {}, self.message(LEGACY_NOTICE, "Ambiguous project link. This old index does not identify the GitLab instance and project. Open the card from enrolled projects."), 409)
            return
        try:
            values = parse_qs(urlsplit(self.path).query, max_num_fields=2)
            key, = values.pop("project")
            if "mr" in values:
                iid, = values.pop("mr")
                if values:
                    raise ValueError
                if not re.fullmatch(r"[1-9][0-9]{0,18}", iid):
                    raise ValueError
                result = operator("project-mr", user, {"name": key, "iid": iid})
                if result.get("url"):
                    self.send(303, location=result["url"])
                    return
            else:
                page, = values.pop("historique", ["1"])
                if values or not re.fullmatch(r"[1-9][0-9]{0,8}", page):
                    raise ValueError
                result = operator("project-card", user, {"key": key, "page": page})
        except OSError:
            self.send_card(user, {}, self.message("Le service Reviewd est momentanément indisponible.", "The Reviewd service is temporarily unavailable."), 503)
            return
        except (ValueError, TypeError, KeyError):
            result = {}
        error = result.get("error", "")
        if not result.get("card"):
            error = error or self.message("La fiche GitLab demandée est introuvable. Vérifie le lien depuis les projets inscrits.", "The requested GitLab project card was not found. Check its link in enrolled projects.")
        self.send_card(user, result, error, 404 if error else 200)

    def send_card(self, user, result, error, status):
        card = result.get("card", {})
        project_token = csrf(user, target=card["key"]) if card else ""
        context = LANGUAGE.set(self.language())
        identity = CURRENT_OPERATOR.set(user)
        try:
            body = card_view(result, csrf(user), error, project_token=project_token)
        finally:
            LANGUAGE.reset(context)
            CURRENT_OPERATOR.reset(identity)
        self.send(status, body, "text/html; charset=utf-8", view_path=card_url(card["key"]) if card else "/projets")

    do_HEAD = do_GET

    def gitlab_webhook(self):
        tokens = self.headers.get_all("X-Gitlab-Token", [])
        if (not PROXY_IP or self.client_address[0] != PROXY_IP
                or len(tokens) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{43}", tokens[0])):
            self.send(403)
            return
        if (self.headers.get_all("X-Gitlab-Event", []) != ["Note Hook"]
                or self.headers.get_content_type() != "application/json"):
            self.send(400)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536:
                raise ValueError
            event = json.loads(self.rfile.read(length))
            note = event["object_attributes"]
            if (event.get("object_kind") != "note" or note.get("noteable_type") != "MergeRequest"
                    or note.get("action", "create") != "create"
                    or not re.fullmatch(r"@[A-Za-z0-9_.-]{1,128} review", note["note"].strip())):
                self.send(202)
                return
            values = {"secret": tokens[0], "project": event["project"]["id"],
                      "iid": event["merge_request"]["iid"], "note": note["id"]}
            if any(type(value) is not int or not 0 < value < 2**63
                   for key, value in values.items() if key != "secret"):
                raise ValueError
        except (ValueError, TypeError, KeyError, OSError, AttributeError, RecursionError):
            self.send(400)
            return
        try:
            result = operator("webhook", "", values)
            self.send(result.get("status", 503))
        except (OSError, ValueError):
            self.send(503)

    def do_POST(self):
        if self.path == WEBHOOK:
            self.gitlab_webhook()
            return
        if self.path not in {"/settings", "/language"}:
            self.send(404, b"Not found\n")
            return
        if (not APP_ORIGIN.startswith("https://") or self.headers.get_all("Origin") != [APP_ORIGIN]
                or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
            self.send(403, self.message("Ouvre l’interface Reviewd depuis son adresse HTTPS avant de réessayer.\n", "Open the Reviewd interface over HTTPS before retrying.\n").encode())
            return
        user = self.authenticate()
        if not user:
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError
            fields = parse_qs(self.rfile.read(length).decode(), keep_blank_values=True, max_num_fields=32)
            selected = fields.pop("project", [])
            if any(len(values) != 1 for values in fields.values()):
                raise ValueError
            values = {key: value[0] for key, value in fields.items()}
            action, token = values.pop("action"), values.pop("csrf")
            source_view = values.pop("return_to", "")
            return_to_list = source_view == "projects" and action in {"pause-project", "resume-project"}
            hook_on_card = source_view == "card" and action in {"enable-hook", "disable-hook"} and bool(values.get("name"))
            language = values.pop("language", "")
            clock_draft = values.pop("clock", "")[:8]
            if action not in ACTIONS:
                raise ValueError
            if action in {"save-routing", "save-review-options"}:
                field = "enabled" if action == "save-review-options" else "fallback"
                value = values.get(field, "off" if field == "fallback" else "")
                if value not in {"on", "off", "true", "false"}:
                    raise ValueError
                values[field] = value in {"on", "true"}
            if action in {"enroll-projects", "enable"}:
                values["project"] = selected
            elif selected:
                raise ValueError
            if action in PROJECT_ACTIONS and not values.get("key"):
                raise ValueError
        except (ValueError, KeyError, OSError):
            self.send(400, self.message("Ce formulaire est invalide.\n", "This form is invalid.\n").encode())
            return
        if not valid_csrf(user, token, target=values["key"] if action in PROJECT_ACTIONS else ""):
            self.send(403, self.message("Actualise Reviewd avant de réessayer.\n", "Refresh Reviewd before retrying.\n").encode())
            return
        if self.path == "/language":
            if action != "save-interval" or language not in {"fr", "en"}:
                self.send(400, self.message("Ce formulaire est invalide.\n", "This form is invalid.\n").encode())
                return
            draft = {"interval": values.get("interval", ""), "revision": values.get("revision", "")}
            if clock_draft:
                draft["clock"] = clock_draft
            self.response_language = language
            self.render(user, "/configuration", draft=draft, language=language)
            return
        page = ACTION_PAGES.get(action, "/projets")
        draft_interval = values.get("interval", "")
        interval = {"interval": draft_interval} if re.fullmatch(r"[0-9]{1,4}", draft_interval) else None
        try:
            operator_action = "remove" if action == "remove-project" else action
            operator_values = {"name": values["key"]} if action == "remove-project" else values
            result = operator(operator_action, user, operator_values)
        except (OSError, ValueError):
            self.render(user, page, error=self.message("Le service Reviewd n’a pas confirmé l’action. Vérifie son état avant de réessayer.", "The Reviewd service did not confirm the action. Check its state before retrying."),
                        draft=interval if action == "save-interval" else None, status=503)
            return
        if action in {"save-routing", "save-api-key", "remove-api-key"} and result.get("routing_conflict"):
            self.render(user, page, error=self.message("Les réglages Codex ont changé. Actualise avant de réessayer.",
                                                       "Codex settings changed. Refresh before retrying."), status=409)
        elif action == "save-origin" and result.get("conflict"):
            self.render(user, page, error=self.message("L’instance GitLab a changé. Actualise la configuration.",
                                                       "The GitLab instance changed. Refresh the settings."), status=409)
        elif action == "save-review-options" and result.get("conflict"):
            card = operator("project-card", user, {"key": values["key"]})
            self.send_card(user, card, self.message("Ces options ont changé dans une autre session.",
                                                    "These options changed in another session."), 409)
        elif action == "save-interval":
            if result.get("ok") is True:
                self.send(303, location="/configuration")
            else:
                conflict = result.get("conflict") is True
                error = (self.message("L’intervalle a changé dans une autre session. Vérifie la valeur enregistrée avant de réessayer.", "The interval changed in another session. Check the saved value before retrying.")
                         if conflict else result.get("error", self.message("La sauvegarde n’a pas été confirmée. Réessaie.", "The save was not confirmed. Try again.")))
                self.render(user, page, error=error, draft=interval, status=409 if conflict else 422)
        elif return_to_list and "error" in result:
            self.render(user, "/projets", error=result["error"])
        elif (action in PROJECT_ACTIONS or hook_on_card) and "error" in result:
            try:
                card = operator("project-card", user, {"key": values["name" if hook_on_card else "key"]})
            except (OSError, ValueError):
                card = {}
            self.send_card(user, card, result["error"], 422)
        elif "error" in result:
            draft = enrollment_draft(values) if action in {"save", "save-shared"} else None
            self.render(user, page, error=result["error"], draft=draft)
        elif action == "browse-projects" and isinstance(result.get("projects"), dict):
            self.render(user, page, projects=result["projects"])
        elif action == "list-mrs" and isinstance(result.get("mrs"), dict):
            self.render(user, page, mrs=result["mrs"])
        elif action == "enable-hook" and isinstance(result.get("hook"), dict):
            hook = result["hook"]
            if all(isinstance(hook.get(key), str) for key in ("secret", "slug", "bot")):
                body = (f'Projet GitLab : {hook["slug"]}\nURL : {APP_ORIGIN}{WEBHOOK}\n'
                        f'Secret : {hook["secret"]}\nCommande : @{hook["bot"]} review\n')
                self.send(200, body.encode(), download=True)
            else:
                self.render(user, page, error=self.message("Le service Reviewd n’a pas transmis le secret du webhook.", "The Reviewd service did not provide the webhook secret."), status=503)
        elif action == "disable-hook" and result.get("hook") == {}:
            self.send(303, location=card_url(values["name"]) if hook_on_card else page + "#gitlab")
        elif action == "verify-legacy-enrollment" and isinstance(result.get("verified"), bool):
            if result["verified"]:
                self.render(user, page, feedback=self.message("Identité GitLab vérifiée.", "GitLab identity verified."))
            else:
                self.render(user, page, error=self.message("GitLab n’a pas confirmé le projet inscrit. Vérifie le chemin, l’identifiant et le jeton.", "GitLab did not confirm the enrolled project. Check the path, ID and token."))
        elif action in {"enqueue", "retry"} and isinstance(result.get("queued"), bool):
            if result["queued"]:
                self.send(303, location="/#review")
            else:
                message = (self.message("Cette relance n’est plus disponible. Vérifie l’état avant de réessayer.", "This retry is no longer available. Check the status before retrying.")
                           if action == "retry" else self.message("Une demande est déjà en attente ou en cours.", "A request is already queued or running."))
                self.render(user, page, feedback=message)
        elif action not in SPECIAL_RESULTS and result.get("ok") is True:
            if return_to_list:
                self.send(303, location="/projets")
            elif action in PROJECT_ACTIONS | {"remove"}:
                self.send(303, location=card_url(values["name" if action == "remove" else "key"]))
            else:
                self.send(303, location=page)
        else:
            self.render(user, page, error=self.message("Le service Reviewd n’a pas confirmé l’action. Vérifie son état avant de réessayer.", "The Reviewd service did not confirm the action. Check its state before retrying."), status=503)


def stop(*_):
    raise SystemExit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    with HTTPServer(("0.0.0.0", 8080), StatusHandler) as server:
        server.serve_forever()
