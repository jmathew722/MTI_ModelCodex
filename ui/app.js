const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

const state = {
  config: null,
  parts: [],
  selectedPartId: localStorage.getItem("draw2part.selectedPart") || "",
  selectedPart: null,
  summary: null,
  renderIndex: 0,
  runId: null,
  running: false,
  eventSource: null,
  extractedSort: { key: "id", direction: 1 },
  buildSort: { key: "step_number", direction: 1 },
  linkedFeature: "",
  drawing: { scale: 1, x: 0, y: 0, fitScale: 1, panning: false },
  costs: {
    anthropic: { input_tokens: 0, output_tokens: 0, cost_usd: 0 },
    openai: { input_tokens: 0, output_tokens: 0, cost_usd: 0 },
  },
};

const acceptedExtensions = new Set([
  ".pdf", ".png", ".jpg", ".jpeg", ".dwg", ".dxf", ".edrw", ".eprt", ".easm",
]);

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

async function api(url, options = {}) {
  const response = await fetch(url, options);
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    try {
      const payload = await response.json();
      detail = payload.detail || payload.message || detail;
    } catch {
      const text = await response.text();
      if (text) detail = text;
    }
    throw new Error(detail);
  }
  const type = response.headers.get("content-type") || "";
  return type.includes("json") ? response.json() : response.text();
}

function toast(message, type = "") {
  const element = document.createElement("div");
  element.className = `toast ${type}`.trim();
  element.textContent = message;
  $("#toastRegion").append(element);
  setTimeout(() => element.remove(), 4200);
}

function statusClass(value) {
  const text = String(value || "").toLowerCase();
  if (text.includes("fail") || text.includes("critical") || text.includes("error")) return "failed";
  if (text.includes("flag") || text.includes("open") || text.includes("warn")) return "flagged";
  if (text.includes("run") || text.includes("queue") || text.includes("process")) return "running";
  if (text.includes("ready") || text.includes("pass") || text.includes("complete")) return "pass";
  return "neutral";
}

function setTopStatus(label, value = label) {
  const pill = $("#runStatus");
  pill.textContent = String(label || "IDLE").replaceAll("_", " ").toUpperCase();
  pill.className = `status-pill ${statusClass(value)}`;
}

function activateTab(name, updateHash = true) {
  $$(".tab").forEach((tab) => {
    const active = tab.dataset.tab === name;
    tab.classList.toggle("is-active", active);
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
  });
  $$(".tab-panel").forEach((panel) => { panel.hidden = panel.dataset.panel !== name; });
  if (updateHash) history.replaceState(null, "", `#${name}`);
  if (name === "outputs" && state.selectedPartId) loadSummary();
  if (name === "run" && state.selectedPart) renderStageBoard(state.selectedPart.stage_states || {});
  if (name === "input" && modelViewer) modelViewer.resize();
}

function initializeTabs() {
  $$(".tab").forEach((tab, index, tabs) => {
    tab.addEventListener("click", () => activateTab(tab.dataset.tab));
    tab.addEventListener("keydown", (event) => {
      if (!['ArrowRight', 'ArrowLeft', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      let next = index;
      if (event.key === "ArrowRight") next = (index + 1) % tabs.length;
      if (event.key === "ArrowLeft") next = (index - 1 + tabs.length) % tabs.length;
      if (event.key === "Home") next = 0;
      if (event.key === "End") next = tabs.length - 1;
      tabs[next].focus();
      activateTab(tabs[next].dataset.tab);
    });
  });
  $$('[data-go-tab]').forEach((button) => button.addEventListener("click", () => activateTab(button.dataset.goTab)));
  const initial = location.hash.slice(1);
  activateTab(["input", "run", "outputs"].includes(initial) ? initial : "input", false);
}

async function loadConfig() {
  try {
    state.config = await api("/api/config");
    const defaults = state.config.defaults || {};
    $("#commitMode").checked = defaults.commit_mode !== false;
    $("#strictGate").checked = Boolean(defaults.strict_gate);
    $("#arbitrationRounds").value = String(defaults.arbitration_rounds ?? 2);
    const warnings = state.config.warnings || [];
    if (warnings.length) {
      $("#configBannerText").textContent = warnings.join(" ");
      $("#configBanner").hidden = false;
    }
  } catch (error) {
    toast(`Configuration could not be loaded: ${error.message}`, "error");
  }
}

$("#dismissBanner").addEventListener("click", () => { $("#configBanner").hidden = true; });

function partById(partId) {
  return state.parts.find((part) => part.part_id === partId) || null;
}

function renderPartSelector() {
  const select = $("#partSelector");
  const options = ['<option value="">No part selected</option>'];
  for (const part of state.parts) {
    options.push(`<option value="${escapeHtml(part.part_id)}">${escapeHtml(part.name)}</option>`);
  }
  select.innerHTML = options.join("");
  select.value = state.selectedPartId;
}

function renderPartStrip() {
  const strip = $("#partStrip");
  $("#partCount").textContent = String(state.parts.length);
  $("#allScopeCount").textContent = `${state.parts.length} workspace${state.parts.length === 1 ? "" : "s"}`;
  if (!state.parts.length) {
    strip.innerHTML = '<div class="strip-empty">Uploaded parts will appear here.</div>';
    return;
  }
  strip.innerHTML = state.parts.map((part) => {
    const types = (part.detected_types || []).join(" · ") || "DRAWING";
    const selected = part.part_id === state.selectedPartId ? " is-selected" : "";
    const thumbnail = part.thumbnail_url
      ? `<img src="${escapeHtml(part.thumbnail_url)}" alt="">`
      : escapeHtml(types.split(" ")[0]);
    return `
      <article class="part-card${selected}" data-part-id="${escapeHtml(part.part_id)}" tabindex="0" aria-label="Select ${escapeHtml(part.name)}">
        <div class="part-thumb">${thumbnail}</div>
        <div class="part-card-body">
          <input class="part-name-input" aria-label="Part display name" value="${escapeHtml(part.name)}" data-original="${escapeHtml(part.name)}">
          <div class="part-meta"><span>${escapeHtml(types)}</span><span>·</span><span>${(part.input_files || []).length} file${(part.input_files || []).length === 1 ? "" : "s"}</span></div>
          <div class="part-views"><span class="mini-status ${statusClass(part.status)}"></span><span>${(part.renders || []).length} view${(part.renders || []).length === 1 ? "" : "s"}</span><span>·</span><span>${escapeHtml(String(part.status || "ready").replaceAll("_", " "))}</span></div>
        </div>
      </article>`;
  }).join("");

  $$(".part-card", strip).forEach((card) => {
    const choose = () => selectPart(card.dataset.partId);
    card.addEventListener("click", (event) => { if (!event.target.matches("input")) choose(); });
    card.addEventListener("keydown", (event) => { if ((event.key === "Enter" || event.key === " ") && !event.target.matches("input")) choose(); });
    const input = $(".part-name-input", card);
    input.addEventListener("click", (event) => event.stopPropagation());
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") input.blur();
      if (event.key === "Escape") { input.value = input.dataset.original; input.blur(); }
    });
    input.addEventListener("change", async () => {
      const value = input.value.trim();
      if (!value || value === input.dataset.original) return;
      try {
        const result = await api(`/api/parts/${encodeURIComponent(card.dataset.partId)}`, {
          method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name: value }),
        });
        input.dataset.original = result.name;
        const part = partById(card.dataset.partId);
        if (part) part.name = result.name;
        renderPartSelector();
        toast("Part label saved", "success");
      } catch (error) {
        input.value = input.dataset.original;
        toast(error.message, "error");
      }
    });
  });
}

async function loadParts(preferredId = "") {
  try {
    const payload = await api("/api/parts");
    state.parts = payload.parts || [];
    const candidate = preferredId || state.selectedPartId;
    state.selectedPartId = partById(candidate)?.part_id || state.parts[0]?.part_id || "";
    state.selectedPart = partById(state.selectedPartId);
    if (state.selectedPartId) localStorage.setItem("draw2part.selectedPart", state.selectedPartId);
    else localStorage.removeItem("draw2part.selectedPart");
    renderPartSelector();
    renderPartStrip();
    updateSelectedPartUI();
  } catch (error) {
    toast(`Parts could not be loaded: ${error.message}`, "error");
  }
}

async function selectPart(partId) {
  if (!partId || !partById(partId)) return;
  state.selectedPartId = partId;
  state.selectedPart = partById(partId);
  state.renderIndex = 0;
  state.summary = null;
  localStorage.setItem("draw2part.selectedPart", partId);
  renderPartSelector();
  renderPartStrip();
  updateSelectedPartUI();
  await loadSummary(false);
}

$("#partSelector").addEventListener("change", (event) => {
  if (event.target.value) selectPart(event.target.value);
});

function updateSelectedPartUI() {
  const part = state.selectedPart;
  $("#selectedScopeName").textContent = part?.name || "No part selected";
  $("#specText").value = part?.must_meet_spec || "";
  $("#specText").disabled = !part;
  $("#saveSpec").disabled = !part;
  $("#specStatus").textContent = part ? "Saved with this part workspace." : "Select a part to save a spec.";
  updateRunButton();
  renderDrawingViews();
  renderStageBoard(part?.stage_states || {});
  if (part) {
    setTopStatus(part.status, part.status);
    loadModelForPart(part);
  } else {
    setTopStatus("IDLE");
    clearModel();
  }
  if (part?.manual_instruction) {
    $("#uploadNotice").textContent = part.manual_instruction;
    $("#uploadNotice").hidden = false;
  }
}

/* Upload */
$("#chooseFiles").addEventListener("click", (event) => { event.stopPropagation(); $("#fileInput").click(); });
$("#chooseFolder").addEventListener("click", (event) => { event.stopPropagation(); $("#folderInput").click(); });
$("#dropZone").addEventListener("click", (event) => { if (!event.target.closest("button")) $("#fileInput").click(); });
$("#dropZone").addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") $("#fileInput").click(); });
$("#fileInput").addEventListener("change", (event) => uploadFiles([...event.target.files]));
$("#folderInput").addEventListener("change", (event) => uploadFiles([...event.target.files], true));

for (const type of ["dragenter", "dragover"]) {
  $("#dropZone").addEventListener(type, (event) => { event.preventDefault(); $("#dropZone").classList.add("is-dragging"); });
}
for (const type of ["dragleave", "drop"]) {
  $("#dropZone").addEventListener(type, (event) => { event.preventDefault(); $("#dropZone").classList.remove("is-dragging"); });
}
$("#dropZone").addEventListener("drop", async (event) => {
  const files = await filesFromDrop(event.dataTransfer);
  uploadFiles(files, files.some((file) => file.relativePath));
});

async function filesFromDrop(dataTransfer) {
  const entries = [...(dataTransfer.items || [])]
    .map((item) => item.webkitGetAsEntry?.())
    .filter(Boolean);
  if (!entries.length) return [...(dataTransfer.files || [])];
  const files = [];
  async function walk(entry, prefix = "") {
    if (entry.isFile) {
      const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
      file.relativePath = `${prefix}${file.name}`;
      files.push(file);
      return;
    }
    if (entry.isDirectory) {
      const reader = entry.createReader();
      let batch;
      do {
        batch = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
        for (const child of batch) await walk(child, `${prefix}${entry.name}/`);
      } while (batch.length);
    }
  }
  for (const entry of entries) await walk(entry);
  return files;
}

function defaultPartName(files, folderMode) {
  if (folderMode) {
    const relative = files[0]?.webkitRelativePath || files[0]?.relativePath || "";
    if (relative.includes("/")) return relative.split("/")[0];
  }
  return (files[0]?.name || "part").replace(/\.[^.]+$/, "");
}

async function uploadFiles(files, folderMode = false) {
  files = files.filter((file) => acceptedExtensions.has(`.${file.name.split(".").pop().toLowerCase()}`));
  if (!files.length) { toast("Choose a supported PDF, image, CAD, or eDrawings file.", "error"); return; }
  const form = new FormData();
  form.append("part_name", defaultPartName(files, folderMode));
  for (const file of files) form.append("files", file, file.name);
  const zone = $("#dropZone");
  zone.classList.add("is-uploading");
  zone.setAttribute("aria-busy", "true");
  $("#uploadNotice").hidden = false;
  $("#uploadNotice").textContent = `Saving and normalizing ${files.length} file${files.length === 1 ? "" : "s"}…`;
  try {
    const result = await api("/api/upload", { method: "POST", body: form });
    const notices = [...(result.warnings || [])];
    if (result.manual_instruction) notices.unshift(result.manual_instruction);
    $("#uploadNotice").hidden = !notices.length;
    $("#uploadNotice").textContent = notices.join(" ");
    toast(`${result.part_id} saved to its part workspace`, "success");
    await loadParts(result.part_id);
    await loadSummary(false);
  } catch (error) {
    $("#uploadNotice").textContent = error.message;
    toast(error.message, "error");
  } finally {
    zone.classList.remove("is-uploading");
    zone.removeAttribute("aria-busy");
    $("#fileInput").value = "";
    $("#folderInput").value = "";
  }
}

/* Drawing viewer */
function renderDrawingViews() {
  const part = state.selectedPart;
  const renders = part?.renders || [];
  const tabs = $("#renderTabs");
  tabs.innerHTML = renders.map((render, index) => `
    <button class="view-tab${index === state.renderIndex ? " is-active" : ""}" type="button" role="tab" aria-selected="${index === state.renderIndex}" data-index="${index}">${escapeHtml(render.role || render.name)}</button>
  `).join("");
  $$(".view-tab", tabs).forEach((tab) => tab.addEventListener("click", () => {
    state.renderIndex = Number(tab.dataset.index);
    renderDrawingViews();
  }));
  if (!renders.length) {
    $("#drawingTitle").textContent = "No drawing";
    $("#drawingEmpty").hidden = false;
    $("#drawingStage").hidden = true;
    $("#zoomReadout").hidden = true;
    return;
  }
  const render = renders[Math.min(state.renderIndex, renders.length - 1)];
  $("#drawingTitle").textContent = render.name;
  $("#drawingEmpty").hidden = true;
  $("#drawingStage").hidden = false;
  $("#zoomReadout").hidden = false;
  const image = $("#drawingImage");
  if (image.src !== new URL(render.url, location.href).href) image.src = render.url;
  else fitDrawing();
}

$("#drawingImage").addEventListener("load", () => { fitDrawing(); renderExtractionOverlay(); });
$("#drawingImage").addEventListener("error", () => toast("Drawing preview could not be displayed.", "error"));

function applyDrawingTransform() {
  const { scale, x, y } = state.drawing;
  $("#drawingStage").style.transform = `translate(${x}px, ${y}px) scale(${scale})`;
  $("#zoomReadout").textContent = `${Math.round((scale / state.drawing.fitScale) * 100)}%`;
}

function fitDrawing() {
  const image = $("#drawingImage");
  const viewport = $("#drawingViewport");
  if (!image.naturalWidth || !viewport.clientWidth) return;
  const scale = Math.min((viewport.clientWidth - 28) / image.naturalWidth, (viewport.clientHeight - 28) / image.naturalHeight);
  state.drawing.fitScale = Math.max(scale, 0.01);
  state.drawing.scale = state.drawing.fitScale;
  state.drawing.x = (viewport.clientWidth - image.naturalWidth * scale) / 2;
  state.drawing.y = (viewport.clientHeight - image.naturalHeight * scale) / 2;
  $("#drawingStage").style.width = `${image.naturalWidth}px`;
  $("#drawingStage").style.height = `${image.naturalHeight}px`;
  applyDrawingTransform();
}

function zoomDrawing(factor, clientX = null, clientY = null) {
  const viewport = $("#drawingViewport");
  const rect = viewport.getBoundingClientRect();
  const px = clientX == null ? viewport.clientWidth / 2 : clientX - rect.left;
  const py = clientY == null ? viewport.clientHeight / 2 : clientY - rect.top;
  const oldScale = state.drawing.scale;
  const min = state.drawing.fitScale * 0.4;
  const max = state.drawing.fitScale * 16;
  const next = Math.min(max, Math.max(min, oldScale * factor));
  const worldX = (px - state.drawing.x) / oldScale;
  const worldY = (py - state.drawing.y) / oldScale;
  state.drawing.x = px - worldX * next;
  state.drawing.y = py - worldY * next;
  state.drawing.scale = next;
  applyDrawingTransform();
}

$("#zoomIn").addEventListener("click", () => zoomDrawing(1.25));
$("#zoomOut").addEventListener("click", () => zoomDrawing(0.8));
$("#zoomReset").addEventListener("click", fitDrawing);
$("#drawingViewport").addEventListener("wheel", (event) => {
  if ($("#drawingStage").hidden) return;
  event.preventDefault();
  zoomDrawing(event.deltaY < 0 ? 1.12 : 0.89, event.clientX, event.clientY);
}, { passive: false });
$("#drawingViewport").addEventListener("pointerdown", (event) => {
  if ($("#drawingStage").hidden || event.button !== 0) return;
  state.drawing.panning = true;
  state.drawing.pointerX = event.clientX;
  state.drawing.pointerY = event.clientY;
  event.currentTarget.setPointerCapture(event.pointerId);
  event.currentTarget.classList.add("is-panning");
});
$("#drawingViewport").addEventListener("pointermove", (event) => {
  if (!state.drawing.panning) return;
  state.drawing.x += event.clientX - state.drawing.pointerX;
  state.drawing.y += event.clientY - state.drawing.pointerY;
  state.drawing.pointerX = event.clientX;
  state.drawing.pointerY = event.clientY;
  applyDrawingTransform();
});
for (const type of ["pointerup", "pointercancel"]) {
  $("#drawingViewport").addEventListener(type, (event) => {
    state.drawing.panning = false;
    event.currentTarget.classList.remove("is-panning");
  });
}

function renderExtractionOverlay() {
  const svg = $("#extractionOverlay");
  const image = $("#drawingImage");
  svg.replaceChildren();
  svg.setAttribute("viewBox", `0 0 ${image.naturalWidth || 1} ${image.naturalHeight || 1}`);
  svg.hidden = !$("#overlayToggle").checked;
  if (!state.summary?.extraction || !image.naturalWidth) return;
  const dimensions = state.summary.extraction.dimensions || [];
  const selected = state.selectedPart?.renders?.[state.renderIndex];
  const views = state.summary.extraction.views || [];
  const matchingView = views.find((view) => String(view.view_type || view.type || "").toLowerCase() === String(selected?.role || "").toLowerCase());
  const viewId = matchingView?.view_id || matchingView?.id;
  for (const dimension of dimensions) {
    if (!dimension.region) continue;
    if (viewId && dimension.source_view_id && dimension.source_view_id !== viewId) continue;
    const box = dimension.region;
    let x = Number(box.x_min ?? box[0]);
    let y = Number(box.y_min ?? box[1]);
    let x2 = Number(box.x_max ?? box[2]);
    let y2 = Number(box.y_max ?? box[3]);
    if (![x, y, x2, y2].every(Number.isFinite)) continue;
    if (Math.max(Math.abs(x), Math.abs(y), Math.abs(x2), Math.abs(y2)) <= 1.01) {
      x *= image.naturalWidth; x2 *= image.naturalWidth; y *= image.naturalHeight; y2 *= image.naturalHeight;
    }
    const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    rect.setAttribute("x", x); rect.setAttribute("y", y); rect.setAttribute("width", Math.max(1, x2 - x)); rect.setAttribute("height", Math.max(1, y2 - y));
    svg.append(rect);
    const label = document.createElementNS("http://www.w3.org/2000/svg", "text");
    label.setAttribute("x", x + 2); label.setAttribute("y", Math.max(10, y - 3));
    label.textContent = dimension.dimension_id || dimension.id || "DIM";
    svg.append(label);
  }
}

$("#overlayToggle").addEventListener("change", renderExtractionOverlay);
new ResizeObserver(() => { if (!state.drawing.panning) fitDrawing(); modelViewer?.resize(); }).observe($("#previewWorkbench"));

/* Resizable split */
const split = $("#previewWorkbench");
const savedSplit = Number(localStorage.getItem("draw2part.split"));
if (savedSplit >= 30 && savedSplit <= 70) split.style.setProperty("--left-pane", `${savedSplit}%`);
$("#splitDivider").addEventListener("pointerdown", (event) => {
  if (matchMedia("(max-width: 850px)").matches) return;
  const divider = event.currentTarget;
  divider.setPointerCapture(event.pointerId);
  const move = (moveEvent) => {
    const rect = split.getBoundingClientRect();
    const percent = Math.min(70, Math.max(30, ((moveEvent.clientX - rect.left) / rect.width) * 100));
    split.style.setProperty("--left-pane", `${percent}%`);
    localStorage.setItem("draw2part.split", String(percent));
    modelViewer?.resize();
  };
  divider.addEventListener("pointermove", move);
  divider.addEventListener("pointerup", () => divider.removeEventListener("pointermove", move), { once: true });
});
$("#splitDivider").addEventListener("keydown", (event) => {
  if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
  event.preventDefault();
  const current = parseFloat(getComputedStyle(split).getPropertyValue("--left-pane")) || 50;
  const next = Math.min(70, Math.max(30, current + (event.key === "ArrowRight" ? 2 : -2)));
  split.style.setProperty("--left-pane", `${next}%`);
  localStorage.setItem("draw2part.split", String(next));
  modelViewer?.resize();
});

/* Three.js STL viewer, loaded only when a model exists. */
let modelViewer = null;
let modelViewerPromise = null;
let modelLoadSerial = 0;
class ModelViewer {
  constructor(THREE, STLLoader, OrbitControls) {
    this.THREE = THREE;
    this.canvas = $("#modelCanvas");
    this.renderer = new THREE.WebGLRenderer({ canvas: this.canvas, antialias: true });
    this.renderer.setPixelRatio(Math.min(devicePixelRatio, 1.5));
    this.renderer.setClearColor(0x15181e, 1);
    this.scene = new THREE.Scene();
    this.camera = new THREE.PerspectiveCamera(34, 1, 0.001, 100000);
    this.controls = new OrbitControls(this.camera, this.canvas);
    this.controls.enableDamping = true;
    this.controls.dampingFactor = 0.08;
    this.controls.addEventListener("change", () => this.invalidate());
    this.loader = new STLLoader();
    this.scene.add(new THREE.HemisphereLight(0xffffff, 0x293244, 2.2));
    const key = new THREE.DirectionalLight(0xffffff, 2.8);
    key.position.set(4, -5, 8);
    this.scene.add(key);
    const fill = new THREE.DirectionalLight(0x8fb1ff, 1.1);
    fill.position.set(-5, 3, 2);
    this.scene.add(fill);
    this.group = null;
    this.edges = null;
    this.size = 1;
    this.frameHandle = 0;
    this.loadSerial = 0;
    this.abortController = null;
    this.renderFrame = this.renderFrame.bind(this);
    this.canvas.addEventListener("pointerenter", () => {
      if (this.edges) { this.edges.visible = true; this.invalidate(); }
    });
    this.canvas.addEventListener("pointerleave", () => {
      if (this.edges) { this.edges.visible = false; this.invalidate(); }
    });
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) this.invalidate();
    });
    this.invalidate();
  }
  disposeModel() {
    if (!this.group) return;
    this.scene.remove(this.group);
    this.group.traverse((object) => {
      object.geometry?.dispose?.();
      if (Array.isArray(object.material)) object.material.forEach((item) => item.dispose());
      else object.material?.dispose?.();
    });
    this.group = null;
    this.edges = null;
    this.invalidate();
  }
  cancelLoad() {
    this.loadSerial += 1;
    this.abortController?.abort();
    this.abortController = null;
  }
  async load(url) {
    const THREE = this.THREE;
    this.cancelLoad();
    this.disposeModel();
    const serial = this.loadSerial;
    const controller = new AbortController();
    this.abortController = controller;
    let buffer;
    try {
      const response = await fetch(url, { signal: controller.signal });
      if (!response.ok) throw new Error(`STL request failed (${response.status})`);
      buffer = await response.arrayBuffer();
    } catch (error) {
      if (error.name === "AbortError") return false;
      throw error;
    } finally {
      if (this.abortController === controller) this.abortController = null;
    }
    if (serial !== this.loadSerial) return false;
    const geometry = this.loader.parse(buffer);
    if (!geometry.getAttribute("normal")) geometry.computeVertexNormals();
    geometry.computeBoundingBox();
    const sourceBox = geometry.boundingBox;
    const center = sourceBox.getCenter(new THREE.Vector3());
    // Centering is the only model transform.  No rotation or axis flip is
    // applied; orientation correctness remains a property of generated CAD.
    geometry.translate(-center.x, -center.y, -center.z);
    geometry.computeBoundingBox();
    const box = geometry.boundingBox;
    const dimensions = box.getSize(new THREE.Vector3());
    this.size = Math.max(dimensions.x, dimensions.y, dimensions.z, 0.001);
    this.disposeModel();
    if (serial !== this.loadSerial) { geometry.dispose(); return false; }
    this.group = new THREE.Group();
    const mesh = new THREE.Mesh(geometry, new THREE.MeshStandardMaterial({ color: 0xb8c4d8, roughness: 0.48, metalness: 0.2 }));
    mesh.castShadow = false;
    mesh.receiveShadow = true;
    this.group.add(mesh);
    const triangleCount = geometry.getAttribute("position").count / 3;
    if (triangleCount <= 150000) {
      this.edges = new THREE.LineSegments(new THREE.EdgesGeometry(geometry, 28), new THREE.LineBasicMaterial({ color: 0x0b1a34, transparent: true, opacity: 0.7 }));
      this.edges.visible = false;
      this.group.add(this.edges);
    }
    const gridSize = this.size * 2.4;
    const grid = new THREE.GridHelper(gridSize, 20, 0x3f5c91, 0x2a303b);
    grid.rotation.x = Math.PI / 2;
    grid.position.z = box.min.z - this.size * 0.015;
    this.group.add(grid);
    const axes = new THREE.AxesHelper(this.size * 0.42);
    axes.position.set(box.min.x, box.min.y, box.min.z);
    this.group.add(axes);
    this.scene.add(this.group);
    this.frame();
    return true;
  }
  frame() {
    const distance = this.size / (2 * Math.tan((this.camera.fov * Math.PI) / 360));
    this.camera.near = Math.max(this.size / 10000, 0.0001);
    this.camera.far = Math.max(this.size * 100, 100);
    this.camera.position.set(distance * 0.9, -distance * 1.05, distance * 0.78);
    this.camera.lookAt(0, 0, 0);
    this.controls.target.set(0, 0, 0);
    this.controls.minDistance = this.size * 0.15;
    this.controls.maxDistance = this.size * 20;
    this.controls.update();
    this.camera.updateProjectionMatrix();
    this.invalidate();
  }
  resize() {
    const viewport = $("#modelViewport");
    if (!viewport.clientWidth || !viewport.clientHeight) return;
    const width = viewport.clientWidth;
    const height = viewport.clientHeight;
    this.renderer.setSize(width, height, false);
    this.camera.aspect = width / height;
    this.camera.updateProjectionMatrix();
    this.invalidate();
  }
  invalidate() {
    if (this.frameHandle || document.hidden || this.canvas.hidden) return;
    this.frameHandle = requestAnimationFrame(this.renderFrame);
  }
  renderFrame() {
    this.frameHandle = 0;
    if (document.hidden || this.canvas.hidden) return;
    this.controls.update();
    this.renderer.render(this.scene, this.camera);
  }
}

async function ensureModelViewer() {
  if (modelViewer) return modelViewer;
  if (!modelViewerPromise) {
    modelViewerPromise = (async () => {
      try {
        const [THREE, loaderModule, controlsModule] = await Promise.all([
          import("three"),
          import("/vendor/STLLoader.js"),
          import("/vendor/OrbitControls.js"),
        ]);
        modelViewer = new ModelViewer(THREE, loaderModule.STLLoader, controlsModule.OrbitControls);
        modelViewer.resize();
        return modelViewer;
      } catch (error) {
        throw new Error(`Interactive viewer unavailable. ${error.message}`);
      } finally {
        modelViewerPromise = null;
      }
    })();
  }
  return modelViewerPromise;
}

async function loadModelForPart(part) {
  const requestSerial = ++modelLoadSerial;
  const requestedPartId = part?.part_id || part?.id || state.selectedPartId;
  const model = part?.model;
  if (!model?.url) { clearModel(); return; }
  $("#modelEmpty").hidden = true;
  $("#modelFallback").hidden = true;
  $("#modelCanvas").hidden = false;
  $("#modelAxis").hidden = false;
  $("#frameModel").disabled = true;
  $("#modelTitle").textContent = model.filename;
  $("#modelCaption").textContent = `${part.model_source}: ${model.filename}`;
  $(".caption-dot").classList.add("ready");
  try {
    const viewer = await ensureModelViewer();
    if (requestSerial !== modelLoadSerial || requestedPartId !== state.selectedPartId) return;
    const loaded = await viewer.load(model.url);
    if (!loaded || requestSerial !== modelLoadSerial || requestedPartId !== state.selectedPartId) return;
    $("#frameModel").disabled = false;
  } catch (error) {
    $("#modelCanvas").hidden = true;
    $("#modelAxis").hidden = true;
    const fallback = $("#modelFallback");
    fallback.innerHTML = `<strong>3D preview unavailable</strong><span>${escapeHtml(error.message)}</span><a class="button secondary" href="${escapeHtml(model.url)}">Open STL</a>`;
    fallback.hidden = false;
  }
}

function clearModel() {
  modelLoadSerial += 1;
  modelViewer?.cancelLoad();
  modelViewer?.disposeModel();
  $("#modelCanvas").hidden = true;
  $("#modelAxis").hidden = true;
  $("#modelFallback").hidden = true;
  $("#modelEmpty").hidden = false;
  $("#modelTitle").textContent = "No model";
  $("#modelCaption").textContent = "Waiting for prevalidation.stl";
  $(".caption-dot").classList.remove("ready");
  $("#frameModel").disabled = true;
}
$("#frameModel").addEventListener("click", () => modelViewer?.frame());

/* Part spec */
$("#saveSpec").addEventListener("click", async () => {
  if (!state.selectedPartId) return;
  const button = $("#saveSpec");
  button.disabled = true;
  $("#specStatus").textContent = "Saving…";
  try {
    const result = await api(`/api/parts/${encodeURIComponent(state.selectedPartId)}/spec`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text: $("#specText").value }),
    });
    state.selectedPart.must_meet_spec = result.text;
    $("#specStatus").textContent = "Requirements saved.";
    toast("Must-meet requirements saved", "success");
  } catch (error) {
    $("#specStatus").textContent = error.message;
    toast(error.message, "error");
  } finally { button.disabled = false; }
});

/* Stage board and run */
function updateRunButton() {
  const button = $("#runPipeline");
  const scope = $('input[name="runScope"]:checked')?.value || "selected";
  const eligible = scope === "all" ? state.parts.length > 0 : Boolean(state.selectedPartId);
  button.disabled = !eligible || state.running;
  $("#runDisabledReason").textContent = state.running
    ? "A run is in progress."
    : eligible
      ? "Runs are resumable; unchanged inputs use cached stages."
      : "Add a drawing in Tab 1.";
}
$$('input[name="runScope"]').forEach((input) => input.addEventListener("change", updateRunButton));

function resetStageBoard() {
  $$(".stage-row[data-stage]").forEach((row) => {
    const dot = $(".stage-dot", row);
    dot.className = "stage-dot queued";
    $("p", row).textContent = "Waiting";
    $("time", row).textContent = "—";
    delete row.dataset.startedAt;
    delete row.dataset.elapsed;
  });
  $$("[data-substage]").forEach((row) => {
    row.dataset.status = "queued";
    row.lastElementChild.textContent = row.dataset.substage === "S2A" ? "Waiting for token scan" : row.dataset.substage === "S2B" ? "Waiting for findings" : "Waiting for disputes";
  });
}

function renderStageBoard(stages) {
  if (state.running) return;
  resetStageBoard();
  for (const [stage, value] of Object.entries(stages || {})) {
    updateStage({ stage, status: value.status, message: value.message, elapsed: value.elapsed });
  }
}

function updateStage(event) {
  let stage = String(event.stage || "S0").toUpperCase();
  const rawStage = stage;
  if (stage.startsWith("S2")) stage = "S2";
  const row = $(`.stage-row[data-stage="${stage}"]`);
  if (!row) return;
  const status = String(event.status || "running").toLowerCase().replace("completed", "pass").replace("ready", "pass");
  $(".stage-dot", row).className = `stage-dot ${status}`;
  $("p", row).textContent = event.message || "Working";
  if (status === "running" && !row.dataset.startedAt) row.dataset.startedAt = String(Date.now());
  if (Number.isFinite(Number(event.elapsed))) row.dataset.elapsed = String(Number(event.elapsed));
  if (["pass", "flagged", "failed", "skipped"].includes(status)) delete row.dataset.startedAt;
  $("time", row).textContent = formatElapsed(Number(event.elapsed ?? row.dataset.elapsed));
  const sub = normalizeSubstage(event.substage || (rawStage !== "S2" ? rawStage : ""));
  if (sub) {
    const subrow = $(`[data-substage="${sub}"]`);
    if (subrow) { subrow.dataset.status = status; subrow.lastElementChild.textContent = event.message || status; }
  }
}

function normalizeSubstage(value) {
  const text = String(value || "").toUpperCase();
  if (text.includes("S2A") || text.includes("OCR")) return "S2A";
  if (text.includes("S2B") || text.includes("CODEX") || text.includes("CROSS")) return "S2B";
  if (text.includes("S2C") || text.includes("ARBIT")) return "S2C";
  return "";
}

function formatElapsed(seconds) {
  if (!Number.isFinite(seconds) || seconds <= 0) return "—";
  if (seconds < 60) return `${seconds.toFixed(seconds < 10 ? 1 : 0)}s`;
  return `${Math.floor(seconds / 60)}m ${Math.round(seconds % 60)}s`;
}

setInterval(() => {
  $$(".stage-row[data-started-at]").forEach((row) => {
    const elapsed = (Date.now() - Number(row.dataset.startedAt)) / 1000;
    $("time", row).textContent = formatElapsed(elapsed);
  });
}, 500);

function resetCosts() {
  state.costs = {
    anthropic: { input_tokens: 0, output_tokens: 0, cost_usd: 0 },
    openai: { input_tokens: 0, output_tokens: 0, cost_usd: 0 },
  };
  renderCosts();
  $("#cacheNotes").innerHTML = "<strong>Cache activity</strong><p>No cache events yet.</p>";
}

function applyCost(cost, event = {}) {
  if (cost == null) return;
  if (cost.providers) {
    for (const provider of ["anthropic", "openai"]) {
      if (cost.providers[provider]) state.costs[provider] = { ...state.costs[provider], ...cost.providers[provider] };
    }
  } else {
    const provider = String(cost.provider || event.provider || "").toLowerCase();
    if (provider in state.costs) {
      const bucket = state.costs[provider];
      const mode = cost.cumulative ? "replace" : "add";
      for (const key of ["input_tokens", "output_tokens", "cost_usd"]) {
        const value = Number(cost[key] ?? (key === "cost_usd" && typeof cost === "number" ? cost : 0));
        if (Number.isFinite(value)) bucket[key] = mode === "replace" ? value : bucket[key] + value;
      }
    }
  }
  renderCosts();
}

function renderCosts() {
  const anthropic = state.costs.anthropic;
  const openai = state.costs.openai;
  $("#anthropicCost").textContent = money(anthropic.cost_usd);
  $("#openaiCost").textContent = money(openai.cost_usd);
  $("#combinedCost").textContent = money(Number(anthropic.cost_usd || 0) + Number(openai.cost_usd || 0));
  $("#anthropicInput").textContent = formatInteger(anthropic.input_tokens);
  $("#anthropicOutput").textContent = formatInteger(anthropic.output_tokens);
  $("#openaiInput").textContent = formatInteger(openai.input_tokens);
  $("#openaiOutput").textContent = formatInteger(openai.output_tokens);
}

function money(value) { return `$${Number(value || 0).toFixed(4)}`; }
function formatInteger(value) { return Math.round(Number(value || 0)).toLocaleString(); }

$("#runPipeline").addEventListener("click", async () => {
  if (state.running) return;
  const scope = $('input[name="runScope"]:checked')?.value || "selected";
  const body = {
    part_id: scope === "selected" ? state.selectedPartId : undefined,
    all: scope === "all",
    options: {
      commit_mode: $("#commitMode").checked,
      strict_gate: $("#strictGate").checked,
      reuse_extraction: $("#reuseExtraction").checked,
      arbitration_rounds: Number($("#arbitrationRounds").value),
    },
  };
  state.running = true;
  updateRunButton();
  resetStageBoard();
  resetCosts();
  setTopStatus("RUNNING", "running");
  try {
    const result = await api("/api/run", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    state.runId = result.run_id;
    $("#activeRunId").textContent = `RUN ${result.run_id.slice(0, 10).toUpperCase()}`;
    connectProgress(result.progress_url);
  } catch (error) {
    state.running = false;
    updateRunButton();
    setTopStatus("FAILED", "failed");
    toast(error.message, "error");
  }
});

function connectProgress(url) {
  state.eventSource?.close();
  const source = new EventSource(url);
  state.eventSource = source;
  const parse = (message) => {
    try { return JSON.parse(message.data); } catch { return {}; }
  };
  const receive = (message) => handleRunEvent(parse(message));
  for (const name of ["run", "part", "progress"]) source.addEventListener(name, receive);
  source.addEventListener("complete", async (message) => {
    const event = parse(message);
    handleRunEvent(event);
    source.close();
    state.running = false;
    updateRunButton();
    setTopStatus(event.status || "COMPLETED", event.status || "pass");
    toast(event.status === "failed" ? "Pipeline failed" : "Pipeline run complete", event.status === "failed" ? "error" : "success");
    await loadParts(state.selectedPartId);
    await loadSummary(false);
  });
  source.onerror = () => {
    if (!state.running) source.close();
  };
}

function handleRunEvent(event) {
  if (event.event === "part" && event.status === "running") {
    $("#activeRunId").textContent = `${event.part_id} · ${state.runId?.slice(0, 8).toUpperCase() || "RUN"}`;
  }
  if (event.stage) updateStage(event);
  if (event.cost) applyCost(event.cost, event);
  if (event.cache_hit || String(event.message || "").toLowerCase().includes("cache")) {
    $("#cacheNotes").innerHTML = `<strong>Cache activity</strong><p>${escapeHtml(event.message || "Stage served from cache, $0")}</p>`;
  }
}

/* Outputs */
async function loadSummary(showErrors = true) {
  if (!state.selectedPartId) { showOutputsEmpty(); return; }
  try {
    state.summary = await api(`/api/parts/${encodeURIComponent(state.selectedPartId)}/summary`);
    renderExtractionOverlay();
    renderOutputs();
  } catch (error) {
    state.summary = null;
    showOutputsEmpty();
    if (showErrors) toast(`Output summary could not be loaded: ${error.message}`, "error");
  }
}

function showOutputsEmpty() {
  $("#outputsEmpty").hidden = false;
  $("#outputsContent").hidden = true;
}

function renderOutputs() {
  const summary = state.summary;
  const hasData = summary && ((summary.extracted_rows || []).length || (summary.build_rows || []).length || Object.values(summary.artifacts || {}).some((items) => items.length));
  $("#outputsEmpty").hidden = Boolean(hasData);
  $("#outputsContent").hidden = !hasData;
  if (!hasData) return;
  $("#outputPartName").textContent = summary.name || summary.part_id;
  $("#outputStatus").textContent = String(summary.status || "AWAITING_RUN").replaceAll("_", " ");
  $("#outputStatus").className = `status-pill ${statusClass(summary.status)}`;
  $("#metricEnvelope").textContent = formatEnvelope(summary.envelope);
  $("#metricFeatures").textContent = String(summary.feature_count ?? 0);
  $("#metricFlags").textContent = String(Object.values(summary.flag_counts || {}).reduce((total, value) => total + Number(value || 0), 0));
  $("#metricCost").textContent = money(summary.cost?.total_cost_usd);
  renderExtractedTable();
  renderBuildTable();
  renderArtifacts(summary.artifacts || {});
  renderReview(summary.review || {});
}

function formatEnvelope(envelope) {
  if (!envelope) return "—";
  const values = [envelope.width, envelope.height, envelope.thickness].map((value) => formatNumber(value));
  return `${values.join(" × ")} ${envelope.units || "in"}`;
}

function formatNumber(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  return number.toLocaleString(undefined, { maximumFractionDigits: 4 });
}

function observationText(value) {
  if (value == null) return "—";
  if (typeof value === "number") return formatNumber(value);
  if (typeof value === "string" || typeof value === "boolean") return String(value);
  if (Array.isArray(value)) return value.map(observationText).join(", ");
  if (typeof value === "object") {
    if (value.resolved_value != null) return `${formatNumber(value.resolved_value)} ${value.model_units || ""}`.trim();
    if (value.value != null) return `${formatNumber(value.value)} ${value.units || ""}`.trim();
    const entries = Object.entries(value)
      .filter(([, item]) => item != null && typeof item !== "object")
      .slice(0, 5)
      .map(([key, item]) => `${key}: ${observationText(item)}`);
    return entries.join(" · ") || "—";
  }
  return String(value);
}

function sortRows(rows, sort) {
  return [...rows].sort((a, b) => {
    const av = observationText(a[sort.key] ?? "").toLowerCase();
    const bv = observationText(b[sort.key] ?? "").toLowerCase();
    return av.localeCompare(bv, undefined, { numeric: true }) * sort.direction;
  });
}

function resultChip(text) {
  return `<span class="result-chip ${statusClass(text)}">${escapeHtml(text || "—")}</span>`;
}

function renderExtractedTable() {
  const rows = sortRows(state.summary.extracted_rows || [], state.extractedSort);
  $("#extractedCount").textContent = String(rows.length);
  const body = $("#extractedTable tbody");
  body.innerHTML = rows.map((row, index) => {
    const linkedId = row.record_kind === "dimension" ? (row.feature_ids || [])[0] || row.id : row.id;
    const crop = sourceCropFor(row);
    return `
      <tr class="data-row" data-row-index="${index}" data-feature-id="${escapeHtml(linkedId)}">
        <td><span class="row-id">${escapeHtml(row.id || "—")}</span></td>
        <td>${escapeHtml(String(row.type || "unknown").replaceAll("_", " "))}</td>
        <td class="value">${escapeHtml(observationText(row.size))}</td>
        <td class="value">${escapeHtml(observationText(row.position))}</td>
        <td title="${escapeHtml(row.basis)}">${escapeHtml(row.basis || "—")}</td>
        <td class="numeric">${escapeHtml(row.quantity ?? 1)}</td>
        <td>${resultChip(row.status)}</td>
      </tr>
      <tr class="row-detail" data-detail-index="${index}" hidden><td colspan="7">
        <div class="detail-grid">
          <div class="detail-block"><strong>Extracted candidates</strong><code>${escapeHtml((row.candidates || []).length ? JSON.stringify(row.candidates, null, 2) : "No ambiguous candidates")}</code></div>
          <div class="detail-block"><strong>Arbitration history</strong><code>${escapeHtml((row.arbitration || []).length ? JSON.stringify(row.arbitration, null, 2) : "No challenge recorded")}</code></div>
          <div class="detail-block"><strong>Source view</strong>${crop || "<p>Source crop unavailable</p>"}</div>
        </div>
      </td></tr>`;
  }).join("");
  attachLinkedRows(body);
}

function sourceImageFor(row) {
  const renders = state.selectedPart?.renders || [];
  if (!renders.length) return "";
  const viewIds = row.source_view_ids || [];
  const views = state.summary?.extraction?.views || [];
  const view = views.find((item) => viewIds.includes(item.view_id || item.id));
  const role = String(view?.view_type || view?.type || "").toLowerCase();
  return renders.find((render) => String(render.role).toLowerCase() === role)?.url || renders[0].url;
}

function normalizedCropMarkup(url, raw, className, alt) {
  if (!url) return "";
  const values = Array.isArray(raw)
    ? raw.map(Number)
    : raw && typeof raw === "object"
      ? [raw.x_min ?? raw.x0, raw.y_min ?? raw.y0, raw.x_max ?? raw.x1, raw.y_max ?? raw.y1].map(Number)
      : [];
  if (values.length !== 4 || !values.every(Number.isFinite) || Math.max(...values.map(Math.abs)) > 1.01) {
    return `<img class="${className}" src="${escapeHtml(url)}" alt="${escapeHtml(alt)}">`;
  }
  const x0 = Math.max(0, Math.min(values[0], values[2]));
  const y0 = Math.max(0, Math.min(values[1], values[3]));
  const x1 = Math.min(1, Math.max(values[0], values[2]));
  const y1 = Math.min(1, Math.max(values[1], values[3]));
  const width = x1 - x0;
  const height = y1 - y0;
  if (width <= 0 || height <= 0) {
    return `<img class="${className}" src="${escapeHtml(url)}" alt="${escapeHtml(alt)}">`;
  }
  const positionX = width >= 1 ? 0 : (x0 / (1 - width)) * 100;
  const positionY = height >= 1 ? 0 : (y0 / (1 - height)) * 100;
  const style = [
    `background-image:url('${url.replaceAll("'", "%27")}')`,
    `background-size:${100 / width}% ${100 / height}%`,
    `background-position:${positionX}% ${positionY}%`,
  ].join(";");
  return `<div class="${className} region-crop" style="${escapeHtml(style)}" role="img" aria-label="${escapeHtml(alt)}"></div>`;
}

function sourceCropFor(row) {
  return normalizedCropMarkup(sourceImageFor(row), row.region, "source-crop", "Source drawing region");
}

function buildResult(row) {
  const disposition = state.summary.disposition_by_feature?.[row.feature_id];
  const verification = state.summary.verification_by_feature?.[row.feature_id];
  const dispositionText = typeof disposition === "string" ? disposition : disposition?.disposition || row.disposition || "PLANNED";
  const verdict = verification?.verdict || verification?.status || "";
  return verdict ? `${dispositionText} · ${verdict}` : dispositionText;
}

function renderBuildTable() {
  const source = (state.summary.build_rows || []).map((row) => ({ ...row, result: buildResult(row) }));
  const rows = sortRows(source, state.buildSort);
  $("#buildCount").textContent = String(rows.length);
  const body = $("#buildTable tbody");
  body.innerHTML = rows.map((row, index) => `
    <tr class="data-row" data-row-index="${index}" data-feature-id="${escapeHtml(row.feature_id)}">
      <td class="numeric">${escapeHtml(row.step_number)}</td>
      <td><span class="row-id">${escapeHtml(row.feature_id)}</span></td>
      <td>${escapeHtml(String(row.stage ?? "—").replaceAll("_", " "))}</td>
      <td>${escapeHtml(String(row.operation || "—").replaceAll("_", " "))}</td>
      <td class="value">${escapeHtml(observationText(row.key_values))}</td>
      <td class="value">${escapeHtml(observationText(row.placement))}</td>
      <td>${resultChip(row.result)}</td>
    </tr>
    <tr class="row-detail" data-detail-index="${index}" hidden><td colspan="7"><div class="detail-grid">
      <div class="detail-block"><strong>Key values</strong><code>${escapeHtml(JSON.stringify(row.key_values || {}, null, 2))}</code></div>
      <div class="detail-block"><strong>Placement</strong><code>${escapeHtml(JSON.stringify(row.placement || {}, null, 2))}</code></div>
      <div class="detail-block"><strong>Verification expectation</strong><code>${escapeHtml(JSON.stringify(row.verification_expectations || {}, null, 2))}</code></div>
    </div></td></tr>
  `).join("");
  attachLinkedRows(body);
}

function attachLinkedRows(body) {
  $$("tr.data-row", body).forEach((row) => row.addEventListener("click", () => {
    state.linkedFeature = row.dataset.featureId;
    const detail = row.nextElementSibling;
    if (detail?.classList.contains("row-detail")) detail.hidden = !detail.hidden;
    highlightLinkedRows();
  }));
  highlightLinkedRows();
}

function highlightLinkedRows() {
  $$('tr.data-row[data-feature-id]').forEach((row) => row.classList.toggle("is-linked", Boolean(state.linkedFeature) && row.dataset.featureId === state.linkedFeature));
}

function initializeTableSorting() {
  $$("#extractedTable th button").forEach((button) => button.addEventListener("click", () => {
    state.extractedSort = nextSort(state.extractedSort, button.dataset.sort);
    renderExtractedTable();
  }));
  $$("#buildTable th button").forEach((button) => button.addEventListener("click", () => {
    state.buildSort = nextSort(state.buildSort, button.dataset.sort);
    renderBuildTable();
  }));
}

function nextSort(current, key) { return { key, direction: current.key === key ? current.direction * -1 : 1 }; }

function formatBytes(bytes) {
  const value = Number(bytes || 0);
  if (value < 1024) return `${value} B`;
  if (value < 1024 ** 2) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / 1024 ** 2).toFixed(1)} MB`;
}

function renderArtifacts(groups) {
  const order = ["Model", "Macros", "Reports", "Data", "Logs"];
  $("#artifactDock").innerHTML = order.map((group) => {
    const items = groups[group] || [];
    return `<section class="artifact-group"><h3>${group}</h3><div class="artifact-list">${items.length ? items.map((item) => `
      <a class="artifact-link" href="${escapeHtml(item.url)}">
        <span class="artifact-icon">${escapeHtml(String(item.kind || "FILE").slice(0, 4).toUpperCase())}</span>
        <span><strong>${escapeHtml(item.name)}</strong><small>${formatBytes(item.size_bytes)}</small></span>
      </a>`).join("") : '<span class="artifact-empty">Not available yet</span>'}</div></section>`;
  }).join("");
}

function reviewThumbnail(finding) {
  const url = sourceImageFor({
    source_view_ids: [finding.source_view_id || finding.view_id].filter(Boolean),
  });
  return normalizedCropMarkup(url, finding.region, "review-thumb", "Disputed drawing region") || "<div></div>";
}

function renderReview(review) {
  const findings = review.findings || [];
  const rulings = review.arbitration || [];
  $("#reviewCount").textContent = String(findings.length);
  const panel = $("#reviewPanel");
  if (!findings.length) {
    panel.innerHTML = '<div class="review-empty"><strong>No discrepancies recorded.</strong><br>Codex challenges and Claude rulings will appear here after S2.</div>';
    return;
  }
  panel.innerHTML = `<div class="review-list">${findings.map((finding) => {
    const id = finding.finding_id || finding.id || "—";
    const ruling = rulings.find((item) => (item.finding_id || item.id) === id) || {};
    const thumb = reviewThumbnail(finding);
    return `<article class="review-item">
      <div><span class="review-severity ${escapeHtml(finding.severity)}">${escapeHtml(finding.severity || "warning")}</span><span>${escapeHtml(finding.kind || "discrepancy")}</span></div>
      <div><strong>Claude said</strong><span>${escapeHtml(observationText(finding.claude_said))}</span></div>
      <div><strong>Codex / OCR evidence</strong><span>${escapeHtml(observationText(finding.evidence))}</span><strong>Ruling</strong><span>${escapeHtml(ruling.ruling || "Pending")} — ${escapeHtml(ruling.reasoning || "No arbitration note")}</span></div>
      ${thumb}
    </article>`;
  }).join("")}</div>`;
}

$("#printOutputs").addEventListener("click", () => window.print());

/* Start */
initializeTabs();
initializeTableSorting();
resetCosts();
await Promise.all([loadConfig(), loadParts()]);
if (state.selectedPartId) await loadSummary(false);
