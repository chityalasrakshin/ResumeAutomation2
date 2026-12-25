import { openPreview } from "./preview.js";

const byId = (id) => document.getElementById(id);
const sessionKey = "coforge.activeBatch";
const files = [];
let config,
  selectedLayout,
  submissionKey,
  activeBatchId,
  pollTimer,
  isSubmitting = false;

function rememberBatch(value) {
  activeBatchId = value;
  try {
    if (value) sessionStorage.setItem(sessionKey, value);
    else sessionStorage.removeItem(sessionKey);
  } catch {}
}

function notice(text = "") {
  byId("message").textContent = text;
  byId("message").hidden = !text;
}

function icon(name, className = "") {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  const use = document.createElementNS(ns, "use");
  svg.setAttribute("aria-hidden", "true");
  if (className) svg.setAttribute("class", className);
  use.setAttribute("href", "#i-" + name);
  svg.append(use);
  return svg;
}

function showStage(activeStage, title, intro) {
  for (const stage of ["upload", "processing", "results"]) {
    byId(stage).hidden = stage !== activeStage;
  }
  byId("restart").hidden = true;
  if (byId("stage-title").textContent !== title) {
    byId("stage-title").textContent = title;
    byId("stage-title").focus({ preventScroll: true });
  }
  byId("intro").textContent = intro;
}

function count(value, label, total) {
  byId("count-label").textContent = label;
  byId("count").textContent = value + " / " + total;
  document
    .querySelectorAll(".segments i")
    .forEach((segment, i) => {
      segment.hidden = i >= total;
      segment.classList.toggle("on", i < value);
    });
}

function fileRow(name, detail) {
  const li = document.createElement("li");
  const label = document.createElement("div");
  label.className = "file-label";
  const title = document.createElement("strong");
  title.textContent = name;
  const meta = document.createElement("small");
  meta.textContent = detail;
  label.append(title, meta);
  li.append(icon("file", "file-icon"), label);
  return li;
}

function showLayout(id) {
  selectedLayout = config.templates.find((layout) => layout.id === id);
  byId("hero-page").src = selectedLayout.thumbnail;
  byId("applied-template").textContent = selectedLayout.title;
  byId("example").disabled = false;
  for (const radio of byId("layouts").querySelectorAll("input")) {
    radio.checked = radio.value === id;
  }
}

function buildSelector() {
  for (const layout of config.templates) {
    const label = document.createElement("label");
    label.className = "layout-option";
    const thumb = document.createElement("span");
    thumb.className = "layout-thumb";
    const image = document.createElement("img");
    image.src = layout.thumbnail;
    image.alt = "";
    thumb.append(image);
    const copy = document.createElement("span");
    const title = document.createElement("strong");
    title.textContent = layout.title;
    const description = document.createElement("small");
    description.textContent = layout.description;
    copy.append(title, description);
    const radio = document.createElement("input");
    radio.type = "radio";
    radio.name = "layout";
    radio.value = layout.id;
    radio.onchange = () => {
      submissionKey = null;
      notice();
      showLayout(layout.id);
      renderSelection();
    };
    label.append(radio, thumb, copy);
    byId("layout-options").append(label);
  }
  byId("layouts").hidden = false;
}

function renderSelection() {
  const missingKey = config.gatewayReady === false;
  byId("key-error").hidden = !missingKey;
  byId("layouts").disabled = isSubmitting;
  const missing = selectedLayout.minBatchSize - files.length;
  const rule = selectedLayout.minBatchSize === selectedLayout.maxBatchSize
    ? "Exactly " + selectedLayout.minBatchSize
    : selectedLayout.minBatchSize + "–" + selectedLayout.maxBatchSize;
  byId("layout-hint").textContent = rule + " resumes per batch." +
    (missing > 0 && files.length ? " Add " + missing + " more to convert." : "");
  count(files.length, "Files selected", selectedLayout.maxBatchSize);
  byId("selection").replaceChildren(
    ...files.map((file, index) => {
      const li = fileRow(
        file.name,
        Math.max(1, Math.round(file.size / 1024)) + " KB",
      );
      const remove = document.createElement("button");
      remove.className = "remove";
      remove.setAttribute("aria-label", "Remove " + file.name);
      remove.textContent = "×";
      remove.disabled = isSubmitting;
      remove.onclick = () => {
        files.splice(index, 1);
        submissionKey = null;
        notice();
        renderSelection();
        byId("choose").focus();
      };
      li.append(remove);
      return li;
    }),
  );
  byId("drop").classList.toggle("compact", files.length > 0);
  byId("drop").hidden = files.length >= selectedLayout.maxBatchSize;
  byId("choose").disabled = isSubmitting;
  byId("convert").hidden = !files.length;
  byId("convert").disabled = missingKey || isSubmitting || missing > 0 || files.length > selectedLayout.maxBatchSize;
  byId("convert").firstChild.textContent = isSubmitting
    ? "Submitting… "
    : "Convert batch ";
}

function addFiles(list) {
  if (!config || isSubmitting || activeBatchId) return;
  const added = Array.from(list);
  if (!added.length) return;
  if (added.length + files.length > selectedLayout.maxBatchSize)
    return notice(
      "A batch holds up to five resumes. Remove a file or select fewer files.",
    );
  const skipped = [];
  for (const file of added) {
    const extension = file.name.includes(".")
      ? "." + file.name.split(".").pop().toLowerCase()
      : "";
    if (!config.extensions.includes(extension)) {
      skipped.push(file.name + " has an unsupported format.");
    } else if (!file.size || file.size > config.fileMB * 1048576) {
      skipped.push(file.name + " must be nonempty and at most " + config.fileMB + " MB.");
    } else {
      files.push(file);
    }
  }
  submissionKey = null;
  notice(skipped.join(" "));
  renderSelection();
}

byId("choose").onclick = () => byId("picker").click();
byId("picker").onchange = () => {
  addFiles(byId("picker").files);
  byId("picker").value = "";
};
for (const event of ["dragenter", "dragover", "dragleave", "drop"]) {
  byId("drop").addEventListener(event, (e) => {
    e.preventDefault();
    byId("drop").classList.toggle(
      "drag",
      event === "dragenter" || event === "dragover",
    );
    if (event === "drop") addFiles(e.dataTransfer.files);
  });
}
for (const event of ["dragover", "drop"]) {
  window.addEventListener(event, (e) => {
    if (e.dataTransfer.types.includes("Files")) e.preventDefault();
  });
}

async function api(url, options = {}) {
  const response = await fetch(url, { ...options, cache: "no-store" });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(
      data.error || "The server could not complete the request.",
    );
    error.status = response.status;
    throw error;
  }
  return data;
}

byId("help").onclick = () => byId("guide").showModal();
byId("example").onclick = () =>
  openPreview(selectedLayout.title + " preview", selectedLayout.previewPdf, selectedLayout.thumbnail);
document.querySelectorAll(".close").forEach((button) => {
  button.onclick = () => button.closest("dialog").close();
});
function resultRow(file) {
  if (file.error) return fileRow(file.name, "Failed — " + file.error);

  let detail = file.review ? "Review source details in the preview" : file.name;
  if (!file.preview) detail = "Preview unavailable. Review the downloaded Word document.";
  const item = fileRow(file.filename, detail);

  if (file.preview) {
    const view = document.createElement("button");
    view.className = "file-action";
    view.setAttribute("aria-label", "Preview " + file.name);
    view.title = "Preview resume";
    view.append(icon("eye"));
    view.onclick = () => openPreview(file.name, file.preview_url);
    item.append(view);
  }

  item.append(downloadLink(file));
  return item;
}

function downloadLink(file) {
  const download = document.createElement("a");
  download.className = "file-action";
  download.href = file.download_url;
  download.download = file.filename || "";
  download.setAttribute("aria-label", "Download " + file.name);
  download.title = "Download Word document";
  download.append(icon("download"));
  return download;
}

function showResults(data) {
  const titles = {
    complete: "Your resumes are ready",
    partial: "Some resumes are ready",
    failed: "No resumes were converted",
  };
  showStage(
    "results",
    titles[data.state],
    selectedLayout.title + " · " + data.completed + " of " + data.total + " resumes converted.",
  );
  count(data.completed, "Resumes converted", data.total);
  const base = "/api/batches/" + data.id;
  byId("outputs").replaceChildren(...data.files.map(resultRow));
  byId("archive").hidden = !data.completed;
  byId("review-note").hidden = !data.completed;
  if (data.completed) byId("archive").href = base + "/archive";
  else byId("archive").removeAttribute("href");
}

function terminalError(message) {
  showStage("processing", "Batch unavailable", "Start a new batch when you are ready.");
  byId("processing").hidden = true;
  byId("restart").hidden = false;
  notice(message);
}

async function poll() {
  const id = activeBatchId;
  if (!id) return;
  try {
    const data = await api("/api/batches/" + id);
    if (id !== activeBatchId) return;
    notice();
    if (selectedLayout.id !== data.template_id) showLayout(data.template_id);
    if (["complete", "partial", "failed"].includes(data.state)) return showResults(data);
    showStage(
      "processing",
      "Processing resumes",
      data.completed ? "You can download finished Word files while the rest of the batch runs." :
        "You can refresh this page while your batch is running.",
    );
    count(data.completed, "Resumes converted", data.total);
    byId("batch-progress").max = data.total;
    byId("batch-progress").value = data.completed + data.failed;
    byId("progress-label").textContent =
      data.state === "queued"
        ? "Waiting for a conversion worker…"
        : (data.completed + data.failed) + " of " + data.total + " processed. " + data.failed + " failed.";
    const labels = { queued: "Queued", processing: "Converting…", complete: "Converted", failed: "Failed" };
    const list = byId("slot-progress");
    data.progress.forEach((slot, index) => {
      const detail = slot.error ? "Failed — " + slot.error :
        slot.retrying ? "Retrying after an interruption…" : labels[slot.status];
      // Keep completed links in place so polling never interrupts a click or keyboard focus.
      const current = list.children[index];
      if (current && current.querySelector("small").textContent === detail) return;
      const li = fileRow(slot.name, detail);
      li.dataset.status = slot.status;
      if (slot.download_url) li.append(downloadLink(slot));
      if (current) current.replaceWith(li);
      else list.append(li);
    });
    pollTimer = setTimeout(poll, 1200);
  } catch (error) {
    if (id !== activeBatchId) return;
    if (error.status === 404 || error.status === 401)
      return terminalError(error.message);
    notice("Connection interrupted. Reconnecting to your batch…");
    pollTimer = setTimeout(poll, 3500);
  }
}

byId("convert").onclick = async () => {
  if (isSubmitting || !selectedLayout || files.length < selectedLayout.minBatchSize || files.length > selectedLayout.maxBatchSize) return;
  isSubmitting = true;
  submissionKey ??= crypto.randomUUID();
  renderSelection();
  notice();
  const body = new FormData();
  body.append("template_id", selectedLayout.id);
  files.forEach((file) => body.append("files", file));
  try {
    const data = await api("/api/batches", {
      method: "POST",
      headers: { "Idempotency-Key": submissionKey },
      body,
    });
    rememberBatch(data.id);
    files.length = 0;
    showStage("processing", "Processing resumes", "Connecting to your batch…");
    await poll();
  } catch (error) {
    notice(error.message || "Upload interrupted. Try the same batch again.");
  } finally {
    isSubmitting = false;
    if (!activeBatchId) renderSelection();
  }
};

function resetBatch() {
  clearTimeout(pollTimer);
  rememberBatch(null);
  showLayout(config.defaultTemplateId);
  byId("slot-progress").replaceChildren();
  byId("batch-progress").removeAttribute("value");
  byId("progress-label").textContent = "";
  byId("outputs").replaceChildren();
  byId("archive").removeAttribute("href");
  files.length = 0;
  submissionKey = null;
  showStage("upload", "Upload resumes", "Select one to five files to start your batch.");
  notice();
  renderSelection();
}

document.querySelectorAll(".restart").forEach((button) => {
  button.onclick = resetBatch;
});

async function init() {
  try {
    config = await api("/api/session");
    buildSelector();
    showLayout(config.defaultTemplateId);
    byId("limit").textContent = config.fileMB + " MB each";
    byId("retention").textContent = config.retentionHours + " hours";
    byId("picker").accept = config.extensions.join(",");
    renderSelection();
    try {
      activeBatchId = sessionStorage.getItem(sessionKey);
    } catch {}
    if (activeBatchId) {
      showStage("processing", "Processing resumes", "Retrieving your batch…");
      await poll();
    }
  } catch {
    notice("Could not connect to the converter. Reload the page to try again.");
  }
}
init();
