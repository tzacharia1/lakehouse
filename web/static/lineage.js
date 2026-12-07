const tableName = document.querySelector("#table-name");
const form = document.querySelector("#filter-form");
const whereInput = document.querySelector("#where");
const applyButton = document.querySelector("#apply");
const statusNode = document.querySelector("#status");
const summaryNode = document.querySelector("#summary");
const messageNode = document.querySelector("#message");
const track = document.querySelector("#lineage-track");
const changesSection = document.querySelector("#changes");
const changesTitle = document.querySelector("#changes-title");
const changesMeta = document.querySelector("#changes-meta");
const changesNote = document.querySelector("#changes-note");
const changeHead = document.querySelector("#change-table thead");
const changeBody = document.querySelector("#change-table tbody");

let payload = null;
let requestId = 0;
let selectedId = "";

function readParams() {
  const params = new URLSearchParams(location.search);
  return {
    catalog: params.get("catalog") || "",
    schema: params.get("schema") || "",
    table: params.get("table") || "",
    where: params.get("where") || "",
  };
}

function setMessage(text) {
  if (!text) {
    messageNode.hidden = true;
    messageNode.textContent = "";
    messageNode.className = "message";
    return;
  }
  messageNode.hidden = false;
  messageNode.textContent = text;
  messageNode.className = "message error";
}

function errorText(body) {
  if (!body) return "Could not compare snapshots.";
  if (typeof body.detail === "string") return body.detail;
  if (Array.isArray(body.detail)) {
    return body.detail.map((item) => item.msg || "Request failed.").join(" ");
  }
  return "Could not compare snapshots.";
}

function addText(parent, tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.textContent = text;
  parent.append(node);
  return node;
}

function showValue(value) {
  if (value === null || value === undefined) return "null";
  return String(value);
}

function sideValue(row, column) {
  if (!row || !Object.hasOwn(row, column)) return null;
  return row[column];
}

function renderSummary(data) {
  const target = data.any_row ? "any row" : `rows where ${data.where}`;
  const count = `${data.matched_count} of ${data.snapshot_count} snapshots changed ${target}.`;
  const errors = data.error_count
    ? ` ${data.error_count} snapshot${data.error_count === 1 ? "" : "s"} could not be read.`
    : "";
  const lineage = data.row_lineage
    ? ""
    : " This table has no Iceberg row ids, so an update is shown as a deleted row and an added row.";
  summaryNode.textContent = `${count}${errors}${lineage}`;
  statusNode.textContent = `${data.elapsed_ms} ms`;
}

function renderChanges(snapshot) {
  changesSection.hidden = false;
  const operation = snapshot.operation || "snapshot";
  changesTitle.textContent = `${operation} · ${snapshot.committed_at || ""}`;
  const sequence = snapshot.sequence_number ? ` · sequence ${snapshot.sequence_number}` : "";
  const head = snapshot.is_head ? " · head" : "";
  changesMeta.textContent = `Snapshot ${snapshot.snapshot_id}${sequence}${head}`;
  changeHead.replaceChildren();
  changeBody.replaceChildren();

  if (snapshot.error) {
    changesNote.textContent = snapshot.error;
    return;
  }

  const notes = [];
  if (snapshot.parent_id) notes.push(`Compared with parent snapshot ${snapshot.parent_id}.`);
  else notes.push("This snapshot has no parent. Every matching row counts as added.");
  if (snapshot.match_truncated) {
    notes.push(`Matching rows are limited to ${payload.match_limit}, so some changes may be missing.`);
  }
  if (snapshot.changes_truncated) notes.push(`Showing the first ${payload.change_limit} changes.`);
  changesNote.textContent = notes.join(" ");

  const columns = ["change"];
  if (payload.row_lineage) columns.push("row id");
  columns.push(...snapshot.columns);

  const headRow = document.createElement("tr");
  for (const column of columns) addText(headRow, "th", "", column);
  changeHead.append(headRow);

  for (const change of snapshot.changes) {
    const tr = document.createElement("tr");
    for (const column of columns) {
      const cell = document.createElement("td");
      if (column === "change") {
        cell.textContent = change.change;
      } else if (column === "row id") {
        cell.textContent = change.lineage_row_id || "";
      } else if (change.change === "updated") {
        const before = sideValue(change.before, column);
        const after = sideValue(change.after, column);
        if (before !== after) {
          cell.textContent = `${showValue(before)} → ${showValue(after)}`;
          cell.className = "changed";
        } else {
          cell.textContent = showValue(after);
          if (after === null) cell.className = "null";
        }
      } else {
        const value = change.change === "deleted"
          ? sideValue(change.before, column)
          : sideValue(change.after, column);
        cell.textContent = showValue(value);
        if (value === null) cell.className = "null";
      }
      tr.append(cell);
    }
    changeBody.append(tr);
  }
}

function selectSnapshot(snapshotId) {
  selectedId = snapshotId;
  for (const card of track.querySelectorAll(".lineage-card")) {
    card.setAttribute("aria-pressed", card.dataset.snapshotId === snapshotId ? "true" : "false");
  }
  const snapshot = payload.snapshots.find((item) => item.snapshot_id === snapshotId);
  if (snapshot) renderChanges(snapshot);
}

function renderTrack(data) {
  track.replaceChildren();
  changesSection.hidden = true;
  if (!data.snapshots.length) {
    addText(track, "p", "muted", "No snapshots changed rows matching this filter.");
    return;
  }
  data.snapshots.forEach((snapshot, index) => {
    if (index > 0) addText(track, "span", "lineage-arrow", "→");
    const card = document.createElement("button");
    card.type = "button";
    card.className = snapshot.is_head ? "lineage-card head" : "lineage-card";
    card.dataset.snapshotId = snapshot.snapshot_id || "";
    const operation = snapshot.operation || "snapshot";
    card.setAttribute("aria-pressed", "false");
    card.setAttribute("aria-label", `${operation} snapshot ${snapshot.snapshot_id}`);
    addText(card, "span", "op", operation);
    addText(card, "p", "when", snapshot.committed_at || "");
    addText(card, "p", "meta", snapshot.snapshot_id || "");
    if (snapshot.error) addText(card, "p", "error-text", "Could not be read");
    else {
      addText(
        card,
        "p",
        "rows",
        `${snapshot.added} added · ${snapshot.updated} updated · ${snapshot.deleted} deleted`,
      );
    }
    card.addEventListener("click", () => selectSnapshot(snapshot.snapshot_id));
    track.append(card);
  });
  const newest = data.snapshots[data.snapshots.length - 1];
  selectSnapshot(newest.snapshot_id);
}

async function loadChanges() {
  const params = readParams();
  if (!params.catalog || !params.schema || !params.table) {
    tableName.textContent = "No table selected";
    summaryNode.textContent = "";
    statusNode.textContent = "";
    track.replaceChildren();
    changesSection.hidden = true;
    setMessage("Choose a table from the SQL page. Right-click a table, or use Details beside the lineage heading.");
    applyButton.disabled = true;
    return;
  }

  tableName.textContent = `${params.catalog}.${params.schema}.${params.table}`;
  const id = ++requestId;
  applyButton.disabled = true;
  statusNode.textContent = "Comparing snapshots…";
  setMessage("");
  summaryNode.textContent = "";
  track.replaceChildren();
  changesSection.hidden = true;
  try {
    const response = await fetch("/api/lineage/changes", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        catalog: params.catalog,
        schema: params.schema,
        table: params.table,
        where: whereInput.value,
      }),
    });
    const body = await response.json();
    if (id !== requestId) return;
    if (!response.ok) {
      statusNode.textContent = "";
      setMessage(errorText(body));
      return;
    }
    payload = body;
    renderSummary(body);
    renderTrack(body);
  } catch (error) {
    if (id !== requestId) return;
    statusNode.textContent = "";
    setMessage(error.message);
  } finally {
    if (id === requestId) applyButton.disabled = false;
  }
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  const params = readParams();
  if (!params.catalog || !params.schema || !params.table) return;
  const next = new URLSearchParams({
    catalog: params.catalog,
    schema: params.schema,
    table: params.table,
  });
  const where = whereInput.value.trim();
  if (where) next.set("where", where);
  history.replaceState(null, "", `/lineage?${next}`);
  loadChanges();
});

whereInput.addEventListener("keydown", (event) => {
  if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
    event.preventDefault();
    form.requestSubmit();
  }
});

const initial = readParams();
whereInput.value = initial.where;
loadChanges();
