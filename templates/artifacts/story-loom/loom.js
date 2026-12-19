// Story Loom — a turn-key Television starter artifact: a swimlane card board.
//
// Store schema (this artifact's own JSON store; every field is optional
// unless marked required — the board renders whatever the store holds):
//
// - config/lanes/<laneId> = {
//     name: string, required. The lane's display name.
//     color?: string. One of accent, blue, green, orange, red, purple,
//       cyan, pink; unknown values fall back to the accent dot.
//     order?: number. Lanes render left to right by order, ties by key.
//   }
// - cards/<cardId> = {
//     lane: string, required. A laneId from config/lanes; "" or missing
//       places the card in an "Unassigned" column.
//     title: string, required. The card's headline.
//     body?: string. Free text; the word count badge is computed from it.
//     tags?: string[]. Shown as chips and used by the filter bar.
//     order?: number. Cards sort within their lane by order, ties by key.
//   }
//
// The page adds lanes and cards with push, moves and reorders cards in a
// transaction, and saves drawer edits with update. An agent does the same
// jobs with `tv resource json` (see README.md) and the board updates live,
// without an HTML edit.
import {
  getStore,
  ref,
  onValue,
  push,
  set,
  update,
  remove,
  runTransaction,
  onAccessChanged,
  onConnectionStatusChanged,
} from "/sdk/v1/resources.js";

const db = getStore();

const LANES_REF = "config/lanes";
const CARDS_REF = "cards";
const COLORS = ["accent", "blue", "green", "orange", "red", "purple", "cyan", "pink"];

const $ = (selector) => document.querySelector(selector);

const statusEl = $("#loom-status");
const addLaneBtn = $("#loom-add-lane");
const addCardForm = $("#loom-add-card");
const addCardLane = $("#loom-add-card-lane");
const addCardTitle = $("#loom-add-card-title");
const filtersEl = $("#loom-filters");
const boardEl = $("#loom-board");
const welcomeEl = $("#loom-welcome");
const welcomeTitle = $("#loom-welcome-title");
const welcomeBody = $("#loom-welcome-body");
const welcomeRecipe = $("#loom-welcome-recipe");
const drawerEl = $("#loom-drawer");
const drawerClose = $("#loom-drawer-close");
const cardTitle = $("#loom-card-title");
const cardBody = $("#loom-card-body");
const cardTags = $("#loom-card-tags");
const cardLane = $("#loom-card-lane");
const cardWords = $("#loom-card-words");
const cardDelete = $("#loom-card-delete");

/** @type {{id: string, name: string, color: string, order: number}[]} */
let lanes = [];
/** @type {{key: string, lane: string, title: string, body: string, tags: string[], order: number}[]} */
let cards = [];
let loaded = false;
let lanesPending = false;
let cardsPending = false;
let readOnly = false;
let noAccess = false;
let disconnected = false;
let statusError = null;
let openCardKey = null;
const activeTags = new Set();
let dragging = false;
let laneEditing = false;
let armedDelete = null; // { id, button, label, timer }

function countWords(text) {
  const trimmed = (text ?? "").trim();
  return trimmed === "" ? 0 : trimmed.split(/\s+/).length;
}

function report(failure) {
  statusError =
    failure?.code === "disconnected"
      ? "A change may not have been saved: the connection was lost before the server confirmed it."
      : `${failure?.code ?? "error"}: ${failure?.message ?? String(failure)}`;
  renderStatus();
}

async function write(promise) {
  try {
    await promise;
    statusError = null;
  } catch (failure) {
    report(failure);
  }
}

// The drawer and the board share one rule: a share we cannot write must not
// offer edits. `noAccess` (revoked share) implies `readOnly` in practice, but
// both are checked so a stale access callback can never re-enable a field.
function editable() {
  return !readOnly && !noAccess;
}

function renderStatus() {
  let text;
  if (noAccess) text = "This page no longer has access to the board.";
  else if (disconnected) text = "Disconnected: changes are not saved until the connection returns.";
  else if (statusError) text = statusError;
  else if (lanesPending || cardsPending) text = "Saving…";
  else if (readOnly) text = "Read-only";
  else text = loaded ? "Saved" : "Loading…";
  statusEl.textContent = text;
  const writable = editable() && !disconnected;
  addLaneBtn.hidden = !writable || !loaded;
  addCardForm.hidden = !writable || lanes.length === 0;
  addCardLane.disabled = !writable;
  addCardTitle.disabled = !writable;
}

// ---------------------------------------------------------------- rendering

function laneById(id) {
  return lanes.find((lane) => lane.id === id);
}

function sortedLanes() {
  return [...lanes].sort((a, b) => a.order - b.order || (a.id < b.id ? -1 : 1));
}

function cardsInLane(laneId) {
  return cards
    .filter((card) => (card.lane ?? "") === laneId)
    .sort((a, b) => a.order - b.order || (a.key < b.key ? -1 : 1));
}

function visibleCards(list) {
  if (activeTags.size === 0) return list;
  return list.filter((card) => card.tags.some((tag) => activeTags.has(tag)));
}

function nextOrder(entries) {
  let max = 0;
  for (const entry of entries) max = Math.max(max, entry.order ?? 0);
  return max + 1;
}

function showWelcome(title, body, { showRecipe = false } = {}) {
  loaded = true;
  welcomeEl.hidden = false;
  boardEl.hidden = true;
  welcomeTitle.textContent = title;
  welcomeBody.textContent = body;
  welcomeRecipe.hidden = !showRecipe;
}

function renderFilters() {
  const counts = new Map();
  for (const card of cards) {
    for (const tag of card.tags) counts.set(tag, (counts.get(tag) ?? 0) + 1);
  }
  filtersEl.replaceChildren();
  if (counts.size === 0) {
    filtersEl.hidden = true;
    return;
  }
  filtersEl.hidden = false;
  for (const tag of [...counts.keys()].sort()) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "loom-chip";
    chip.setAttribute("aria-pressed", String(activeTags.has(tag)));
    const label = document.createElement("span");
    label.textContent = tag;
    const count = document.createElement("span");
    count.className = "loom-chip-count";
    count.textContent = String(counts.get(tag));
    chip.append(label, count);
    chip.addEventListener("click", () => {
      if (activeTags.has(tag)) activeTags.delete(tag);
      else activeTags.add(tag);
      renderFilters();
      renderBoard();
    });
    filtersEl.append(chip);
  }
}

function renderLane(lane, visible) {
  const section = document.createElement("section");
  section.className = "loom-lane";
  section.dataset.lane = lane.id;

  const header = document.createElement("header");
  header.className = "loom-lane-header";

  const dot = document.createElement("span");
  dot.className = `loom-dot loom-dot-${COLORS.includes(lane.color) ? lane.color : "accent"}`;
  dot.setAttribute("aria-hidden", "true");

  const name = document.createElement("h2");
  name.className = "loom-lane-name";
  name.textContent = lane.name;
  name.title = "Double-click to rename";
  name.addEventListener("dblclick", () => startLaneEdit(lane.id));

  const count = document.createElement("span");
  count.className = "loom-lane-count";
  count.textContent = String(visible.length);

  header.append(dot, name, count);

  if (!readOnly && lane.id !== "") {
    const removeLane = document.createElement("button");
    removeLane.type = "button";
    removeLane.className = "loom-icon-btn";
    removeLane.textContent = "✕";
    removeLane.setAttribute("aria-label", `Delete lane ${lane.name}`);
    removeLane.title = "Delete lane";
    removeLane.addEventListener("click", () => {
      if (arm(lane.id, removeLane, "Sure?")) {
        disarm();
        write(remove(ref(db, `${LANES_REF}/${lane.id}`)));
      }
    });
    header.append(removeLane);
  }

  const body = document.createElement("div");
  body.className = "loom-lane-body";
  if (visible.length === 0) {
    const hint = document.createElement("p");
    hint.className = "loom-lane-empty";
    hint.textContent = "No cards. Ask your agent to weave some in.";
    body.append(hint);
  }
  for (const card of visible) body.append(renderCard(card));

  body.addEventListener("dragover", (event) => {
    if (readOnly || disconnected) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    body.classList.add("drop-target");
  });
  body.addEventListener("dragleave", (event) => {
    if (!body.contains(event.relatedTarget)) body.classList.remove("drop-target");
  });
  body.addEventListener("drop", (event) => {
    event.preventDefault();
    body.classList.remove("drop-target");
    const key = event.dataTransfer.getData("text/plain");
    if (!key) return;
    const target = event.target.closest?.(".loom-card");
    moveCard(key, lane.id, target?.dataset.key ?? null);
  });

  section.append(header, body);
  return section;
}

function renderCard(card) {
  const article = document.createElement("article");
  article.className = "loom-card";
  article.dataset.key = card.key;
  article.tabIndex = 0;
  article.draggable = !readOnly && !disconnected;

  const title = document.createElement("div");
  title.className = "loom-card-title";
  title.textContent = card.title === "" ? "(untitled)" : card.title;
  if (card.title === "") title.classList.add("loom-card-untitled");

  const meta = document.createElement("div");
  meta.className = "loom-card-meta";
  for (const tag of card.tags) {
    const chip = document.createElement("span");
    chip.className = "loom-tag";
    chip.textContent = tag;
    meta.append(chip);
  }
  const words = countWords(card.body);
  if (words > 0) {
    const wordsEl = document.createElement("span");
    wordsEl.className = "loom-words";
    wordsEl.textContent = `${words} ${words === 1 ? "word" : "words"}`;
    meta.append(wordsEl);
  }

  article.append(title, meta);
  article.addEventListener("click", () => openDrawer(card.key));
  article.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openDrawer(card.key);
    }
  });
  article.addEventListener("dragstart", (event) => {
    dragging = true;
    event.dataTransfer.setData("text/plain", card.key);
    event.dataTransfer.effectAllowed = "move";
    article.classList.add("dragging");
  });
  article.addEventListener("dragend", () => {
    dragging = false;
    article.classList.remove("dragging");
    renderBoard();
  });
  return article;
}

function renderBoard() {
  if (dragging || laneEditing) return; // never yank DOM mid-drag or mid-edit
  boardEl.replaceChildren();
  if (noAccess) {
    // The no-access welcome owns the page; the store read error that follows
    // a revoked share must not overwrite it with the no-store advice.
    welcomeEl.hidden = false;
    boardEl.hidden = true;
    return;
  }
  const showWelcome = loaded && lanes.length === 0 && cards.length === 0;
  welcomeEl.hidden = !showWelcome;
  boardEl.hidden = showWelcome;
  if (showWelcome) return;

  for (const lane of sortedLanes()) {
    boardEl.append(renderLane(lane, visibleCards(cardsInLane(lane.id))));
  }
  const orphaned = cards.filter((card) => !laneById(card.lane ?? ""));
  if (orphaned.length > 0) {
    // Cards whose lane was deleted (or never set) get a landing column.
    const column = renderLane(
      { id: "", name: "Unassigned", color: "accent", order: Infinity },
      visibleCards(orphaned),
    );
    column.classList.add("loom-lane-unassigned");
    const nameEl = column.querySelector(".loom-lane-name");
    const plainName = document.createElement("h2");
    plainName.className = "loom-lane-name";
    plainName.textContent = "Unassigned";
    nameEl.replaceWith(plainName);
    boardEl.append(column);
  }
  syncAddCardLanes();
}

function syncAddCardLanes() {
  const previous = addCardLane.value;
  addCardLane.replaceChildren();
  for (const lane of sortedLanes()) {
    const option = document.createElement("option");
    option.value = lane.id;
    option.textContent = lane.name;
    addCardLane.append(option);
  }
  if ([...addCardLane.options].some((option) => option.value === previous)) {
    addCardLane.value = previous;
  }
}

// ------------------------------------------------------------ lane editing

function startLaneEdit(laneId) {
  if (readOnly || disconnected) return;
  const laneEl = boardEl.querySelector(`.loom-lane[data-lane="${CSS.escape(laneId)}"]`);
  const nameEl = laneEl?.querySelector(".loom-lane-name");
  if (!nameEl) return;
  const lane = laneById(laneId);
  laneEditing = true;
  const input = document.createElement("input");
  input.type = "text";
  input.value = lane?.name ?? "";
  input.setAttribute("aria-label", "Lane name");
  input.className = "loom-lane-edit";
  nameEl.replaceWith(input);
  input.focus();
  input.select();
  let settled = false;
  const settle = (save) => {
    if (settled) return;
    settled = true;
    laneEditing = false;
    const value = input.value.trim();
    input.replaceWith(nameEl);
    nameEl.textContent = lane?.name ?? "";
    renderBoard();
    if (save && value !== "" && value !== lane?.name) {
      write(set(ref(db, `${LANES_REF}/${laneId}/name`), value));
    }
  };
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") settle(true);
    if (event.key === "Escape") settle(false);
  });
  input.addEventListener("blur", () => settle(true));
}

// ------------------------------------------------------------ card moving

function moveCard(key, laneId, beforeKey) {
  if (beforeKey === key) return; // dropped on itself: nothing to do
  return runTransaction(ref(db, CARDS_REF), (current) => {
    if (current === undefined || current === null) return undefined;
    const entries = Object.entries(current);
    if (!entries.some(([cardKey]) => cardKey === key)) return undefined;
    // Sequence of the target lane without the moved card, in current order.
    const sequence = entries
      .filter(([cardKey, card]) => cardKey !== key && (card?.lane ?? "") === laneId)
      .sort(([, a], [, b]) => (a?.order ?? 0) - (b?.order ?? 0));
    let index = sequence.length; // default: append to the end of the lane
    if (beforeKey) {
      const position = sequence.findIndex(([cardKey]) => cardKey === beforeKey);
      if (position >= 0) index = position;
    }
    sequence.splice(index, 0, [key, current[key]]);
    const next = { ...current, [key]: { ...current[key], lane: laneId } };
    sequence.forEach(([cardKey], position) => {
      next[cardKey] = { ...(next[cardKey] ?? {}), order: position + 1 };
    });
    return next;
  }).catch(report);
}

// ----------------------------------------------------------------- drawer

const saveTimers = new Map();
const pendingSaves = new Map(); // field -> latest value

function scheduleSave(field, value) {
  if (!editable()) return;
  pendingSaves.set(field, value);
  clearTimeout(saveTimers.get(field));
  saveTimers.set(
    field,
    setTimeout(() => {
      saveTimers.delete(field);
      const latest = pendingSaves.get(field);
      pendingSaves.delete(field);
      saveField(field, latest);
    }, 400),
  );
}

function saveField(field, value) {
  if (openCardKey === null || value === undefined) return;
  const values =
    field === "tags" ? { tags: parseTags(value) } : { [field]: field === "title" ? value.trim() : value };
  write(update(ref(db, `${CARDS_REF}/${openCardKey}`), values));
}

function parseTags(text) {
  const tags = [];
  for (const part of (text ?? "").split(",")) {
    const tag = part.trim();
    if (tag !== "" && !tags.includes(tag)) tags.push(tag);
  }
  return tags;
}

function findCard(key) {
  return cards.find((card) => card.key === key);
}

function setDrawerValue(input, value) {
  if (document.activeElement !== input) input.value = value;
}

function openDrawer(key) {
  openCardKey = key;
  drawerEl.classList.add("open");
  refreshDrawer();
  cardTitle.focus();
}

function closeDrawer() {
  // Flush debounced edits so closing the drawer never loses typing.
  for (const [field, timer] of saveTimers) {
    clearTimeout(timer);
    saveTimers.delete(field);
    saveField(field, pendingSaves.get(field));
  }
  saveTimers.clear();
  pendingSaves.clear();
  openCardKey = null;
  drawerEl.classList.remove("open");
  disarm();
}

function refreshDrawer() {
  if (openCardKey === null) return;
  const card = findCard(openCardKey);
  if (!card) {
    closeDrawer();
    return;
  }
  setDrawerValue(cardTitle, card.title);
  setDrawerValue(cardBody, card.body);
  setDrawerValue(cardTags, card.tags.join(", "));
  cardLane.replaceChildren();
  for (const lane of sortedLanes()) {
    const option = document.createElement("option");
    option.value = lane.id;
    option.textContent = lane.name;
    cardLane.append(option);
  }
  const unassigned = document.createElement("option");
  unassigned.value = "";
  unassigned.textContent = "Unassigned";
  cardLane.append(unassigned);
  cardLane.value = card.lane ?? "";
  const words = countWords(card.body);
  cardWords.textContent = words === 0 ? "No words yet" : `${words} ${words === 1 ? "word" : "words"}`;
  const canEdit = editable();
  cardTitle.disabled = !canEdit;
  cardBody.disabled = !canEdit;
  cardTags.disabled = !canEdit;
  cardLane.disabled = !canEdit;
  cardDelete.hidden = !canEdit;
}

// Two-step destructive confirmations: first click arms, second confirms.
function arm(id, button, armedLabel) {
  if (armedDelete && armedDelete.id === id) return true;
  disarm();
  const timer = setTimeout(disarm, 2500);
  armedDelete = { id, button, label: button.textContent, timer };
  button.textContent = armedLabel;
  button.classList.add("armed");
  return false;
}

function disarm() {
  if (!armedDelete) return;
  const { button, label, timer } = armedDelete;
  clearTimeout(timer);
  button.textContent = label;
  button.classList.remove("armed");
  armedDelete = null;
}

// ------------------------------------------------------------------ events

addLaneBtn.addEventListener("click", async () => {
  const order = nextOrder(lanes);
  try {
    const laneRef = await push(ref(db, LANES_REF), { name: "New lane", order });
    statusError = null;
    if (laneRef?.key) startLaneEdit(laneRef.key);
  } catch (failure) {
    report(failure);
  }
});

addCardForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const title = addCardTitle.value.trim();
  const lane = addCardLane.value;
  if (title === "" || lane === "") return;
  write(push(ref(db, CARDS_REF), { lane, title, order: nextOrder(cardsInLane(lane)) }));
  addCardTitle.value = "";
});

cardTitle.addEventListener("input", () => scheduleSave("title", cardTitle.value));
cardBody.addEventListener("input", () => scheduleSave("body", cardBody.value));
cardTags.addEventListener("input", () => scheduleSave("tags", cardTags.value));
cardLane.addEventListener("change", () => {
  if (openCardKey !== null && editable()) write(moveCard(openCardKey, cardLane.value, null));
});
cardDelete.addEventListener("click", () => {
  if (openCardKey === null) return;
  if (arm(openCardKey, cardDelete, "Sure?")) {
    const key = openCardKey;
    closeDrawer();
    write(remove(ref(db, `${CARDS_REF}/${key}`)));
  }
});
drawerClose.addEventListener("click", closeDrawer);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && openCardKey !== null && !laneEditing) closeDrawer();
});

// ----------------------------------------------------------- store wiring

onAccessChanged((access) => {
  readOnly = access !== "read-write";
  noAccess = access === null;
  if (noAccess) {
    showWelcome(
      "No access",
      "This page can no longer reach the board's JSON store — the share link it was opened through may have been revoked.",
    );
  }
  renderStatus();
  renderBoard();
  if (openCardKey !== null) refreshDrawer();
});

onConnectionStatusChanged((current) => {
  disconnected = current === "disconnected";
  renderStatus();
});

onValue(
  ref(db, LANES_REF),
  (snap) => {
    loaded = true;
    lanesPending = snap.metadata.hasPendingWrites;
    const value = snap.exists() ? (snap.val() ?? {}) : {};
    lanes = Object.entries(value).map(([id, lane]) => ({
      id,
      name: typeof lane?.name === "string" ? lane.name : "(unnamed lane)",
      color: typeof lane?.color === "string" ? lane.color : "accent",
      order: typeof lane?.order === "number" ? lane.order : 0,
    }));
    renderStatus();
    renderFilters();
    renderBoard();
    if (openCardKey !== null) refreshDrawer();
  },
  (failure) => {
    if (failure?.code === "no-store") {
      // A revoked share surfaces as no-store too; keep the no-access welcome
      // that onAccessChanged already rendered instead of blaming registration.
      if (!noAccess) {
        showWelcome(
          "No JSON store here",
          "This page is not served from a Television artifact with its own store, so the board cannot load data. Register the folder as a path artifact — the recipe is in templates/artifacts/story-loom/README.md.",
        );
      }
      return;
    }
    report(failure);
  },
);

onValue(
  ref(db, CARDS_REF),
  (snap) => {
    loaded = true;
    cardsPending = snap.metadata.hasPendingWrites;
    const value = snap.exists() ? (snap.val() ?? {}) : {};
    cards = Object.entries(value).map(([key, card]) => ({
      key,
      lane: typeof card?.lane === "string" ? card.lane : "",
      title: typeof card?.title === "string" ? card.title : "",
      body: typeof card?.body === "string" ? card.body : "",
      tags: Array.isArray(card?.tags) ? card.tags.filter((tag) => typeof tag === "string") : [],
      order: typeof card?.order === "number" ? card.order : 0,
    }));
    renderStatus();
    renderFilters();
    renderBoard();
    if (openCardKey !== null) refreshDrawer();
  },
  report,
);