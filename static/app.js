const state = {
  servers: [],
  selectedId: null,
  tab: "console",
  consoleSeq: 0,
  filesPath: "",
  currentFile: null,
  fileDirty: false,
  javas: [],
};

const $ = (id) => document.getElementById(id);

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error || "Request failed");
    error.status = response.status;
    error.payload = data;
    throw error;
  }
  return data;
}

function toast(message) {
  const el = $("toast");
  el.textContent = message;
  el.classList.remove("hidden");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => el.classList.add("hidden"), 3200);
}

function selected() {
  return state.servers.find((server) => server.id === state.selectedId) || null;
}

function formatSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function renderServers() {
  const list = $("serverList");
  list.innerHTML = "";
  for (const server of state.servers) {
    const button = document.createElement("button");
    button.className = `server-item${server.id === state.selectedId ? " active" : ""}`;
    button.innerHTML = `<div class="name">${escapeHtml(server.name)}</div>
      <div class="meta">${escapeHtml(server.status)} · ${escapeHtml(server.detected?.kind || "server")}</div>`;
    button.onclick = () => selectServer(server.id);
    list.appendChild(button);
  }
  $("emptyState").classList.toggle("hidden", state.servers.length > 0);
  $("workspace").classList.toggle("hidden", state.servers.length === 0);
}

function renderWorkspace() {
  const server = selected();
  if (!server) return;
  $("serverName").textContent = server.name;
  $("serverPath").textContent = server.path;
  const pill = $("statusPill");
  pill.textContent = server.running ? server.status : "stopped";
  pill.className = `pill ${server.running ? server.status : ""}`;
  $("startBtn").disabled = !!server.running;
  $("stopBtn").disabled = !server.running;
  $("restartBtn").disabled = !server.running;
  $("forceStopBtn").disabled = !server.running;
  $("commandInput").disabled = !server.running;

  $("setName").value = server.name || "";
  $("setJava").value = server.java_path || server.detected?.bundled_java || "";
  $("setMinMem").value = server.min_memory || "2G";
  $("setMaxMem").value = server.max_memory || "4G";
  $("setOverrideMem").checked = !!server.override_memory;
  $("setJvm").value = server.extra_jvm_args || "";
  $("setArgs").value = server.extra_args || "";
  $("setCustom").value = server.custom_command || "";
  $("detectedBox").textContent = [
    `Type: ${server.detected?.kind || "unknown"}`,
    `Jar: ${server.detected?.jar || "-"}`,
    `Args file: ${server.detected?.args_file || "-"}`,
    `EULA accepted: ${server.detected?.eula_accepted ? "yes" : "no"}`,
    `Command: ${(server.command || []).join(" ") || server.command_error || "-"}`,
  ].join("\n");
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

async function refreshServers() {
  const data = await api("/api/servers");
  state.servers = data.servers;
  if (!state.selectedId && state.servers[0]) state.selectedId = state.servers[0].id;
  if (state.selectedId && !state.servers.some((server) => server.id === state.selectedId)) {
    state.selectedId = state.servers[0]?.id || null;
  }
  renderServers();
  renderWorkspace();
}

async function selectServer(id) {
  if (state.fileDirty && !confirm("You have unsaved file changes. Switch servers anyway?")) return;
  state.selectedId = id;
  state.consoleSeq = 0;
  $("console").innerHTML = "";
  state.filesPath = "";
  state.currentFile = null;
  state.fileDirty = false;
  renderServers();
  renderWorkspace();
  if (state.tab === "files") await loadFiles("");
}

async function importFolder() {
  const picked = await api("/api/dialog/folder", { method: "POST", body: "{}" });
  if (!picked.path) return;
  const copy = confirm("Copy these files into the manager library?\n\nOK = copy\nCancel = use the folder in place");
  const data = await api("/api/servers/import", {
    method: "POST",
    body: JSON.stringify({ path: picked.path, copy }),
  });
  state.selectedId = data.server.id;
  await refreshServers();
  toast(`Imported ${data.server.name}`);
}

async function importZip() {
  const picked = await api("/api/dialog/zip", { method: "POST", body: "{}" });
  if (!picked.path) return;
  const dest = await api("/api/dialog/dest", { method: "POST", body: "{}" });
  const data = await api("/api/servers/import-zip", {
    method: "POST",
    body: JSON.stringify({ path: picked.path, dest: dest.path || null }),
  });
  state.selectedId = data.server.id;
  await refreshServers();
  toast(`Imported ${data.server.name}`);
}

async function startSelected() {
  const server = selected();
  if (!server) return;
  try {
    await api(`/api/servers/${server.id}/start`, { method: "POST", body: "{}" });
    await refreshServers();
  } catch (error) {
    if (error.status === 409) {
      $("eulaModal").classList.remove("hidden");
      return;
    }
    toast(error.message);
  }
}

async function stopSelected(force = false) {
  const server = selected();
  if (!server) return;
  $("stopBtn").disabled = true;
  try {
    await api(`/api/servers/${server.id}/stop`, {
      method: "POST",
      body: JSON.stringify({ force }),
    });
    await refreshServers();
  } catch (error) {
    toast(error.message);
  }
}

async function restartSelected() {
  const server = selected();
  if (!server) return;
  try {
    await api(`/api/servers/${server.id}/restart`, { method: "POST", body: "{}" });
    await refreshServers();
  } catch (error) {
    if (error.status === 409) {
      $("eulaModal").classList.remove("hidden");
      return;
    }
    toast(error.message);
  }
}

async function pollConsole() {
  const server = selected();
  if (!server) return;
  try {
    const data = await api(`/api/servers/${server.id}/console?since=${state.consoleSeq}`);
    const consoleEl = $("console");
    const atBottom = consoleEl.scrollHeight - consoleEl.scrollTop - consoleEl.clientHeight < 80;
    for (const line of data.lines) {
      const row = document.createElement("div");
      row.className = line.source || "server";
      row.textContent = line.text;
      consoleEl.appendChild(row);
      state.consoleSeq = line.seq;
    }
    if (data.lines.length && atBottom) consoleEl.scrollTop = consoleEl.scrollHeight;
    const current = selected();
    if (current) {
      current.running = data.running;
      current.status = data.running ? data.status : "stopped";
      renderWorkspace();
      renderServers();
    }
  } catch {
    // Keep polling even if a request fails.
  }
}

async function loadFiles(path) {
  const server = selected();
  if (!server) return;
  const data = await api(`/api/servers/${server.id}/files?path=${encodeURIComponent(path)}`);
  state.filesPath = data.path;
  renderBreadcrumbs(data.path);
  const list = $("fileList");
  list.innerHTML = "";
  if (data.path) {
    const up = document.createElement("button");
    up.className = "file-row";
    up.innerHTML = `<span>..</span><span class="size">up</span>`;
    up.onclick = () => {
      const parent = data.path.split("/").slice(0, -1).join("/");
      loadFiles(parent);
    };
    list.appendChild(up);
  }
  for (const entry of data.entries) {
    const row = document.createElement("button");
    row.className = "file-row";
    row.innerHTML = `<span>${entry.dir ? "📁 " : ""}${escapeHtml(entry.name)}</span>
      <span class="size">${entry.dir ? "folder" : formatSize(entry.size)}</span>`;
    row.onclick = () => {
      if (entry.dir) loadFiles(entry.path);
      else openFile(entry.path);
    };
    list.appendChild(row);
  }
}

function renderBreadcrumbs(path) {
  const crumbs = $("breadcrumbs");
  crumbs.innerHTML = "";
  const root = document.createElement("button");
  root.className = "crumb";
  root.textContent = selected()?.name || "server";
  root.onclick = () => loadFiles("");
  crumbs.appendChild(root);
  const parts = path ? path.split("/") : [];
  let built = "";
  for (const part of parts) {
    built = built ? `${built}/${part}` : part;
    const span = document.createElement("span");
    span.textContent = "/";
    crumbs.appendChild(span);
    const button = document.createElement("button");
    button.className = "crumb";
    button.textContent = part;
    const target = built;
    button.onclick = () => loadFiles(target);
    crumbs.appendChild(button);
  }
}

async function openFile(path) {
  if (state.fileDirty && !confirm("You have unsaved changes. Open another file anyway?")) return;
  const server = selected();
  const data = await api(`/api/servers/${server.id}/file?path=${encodeURIComponent(path)}`);
  state.currentFile = data;
  state.fileDirty = false;
  $("fileMeta").textContent = `${data.path} · ${formatSize(data.size)}${data.binary ? " · binary" : ""}`;
  const editor = $("fileEditor");
  if (data.binary) {
    editor.value = "This is a binary file and cannot be edited here.";
    editor.disabled = true;
    $("saveFileBtn").disabled = true;
    return;
  }
  editor.value = data.content || "";
  editor.disabled = !data.editable;
  $("saveFileBtn").disabled = !data.editable;
}

async function saveFile() {
  const server = selected();
  if (!server || !state.currentFile?.editable) return;
  await api(`/api/servers/${server.id}/file`, {
    method: "PUT",
    body: JSON.stringify({ path: state.currentFile.path, content: $("fileEditor").value }),
  });
  state.fileDirty = false;
  toast("File saved");
}

function setTab(tab) {
  state.tab = tab;
  document.querySelectorAll(".tab").forEach((button) => {
    button.classList.toggle("active", button.dataset.tab === tab);
  });
  $("tab-console").classList.toggle("hidden", tab !== "console");
  $("tab-files").classList.toggle("hidden", tab !== "files");
  $("tab-settings").classList.toggle("hidden", tab !== "settings");
  if (tab === "files") loadFiles(state.filesPath || "");
}

function bind() {
  $("importFolderBtn").onclick = () => importFolder().catch((error) => toast(error.message));
  $("emptyImportBtn").onclick = () => importFolder().catch((error) => toast(error.message));
  $("importZipBtn").onclick = () => importZip().catch((error) => toast(error.message));
  $("emptyZipBtn").onclick = () => importZip().catch((error) => toast(error.message));
  $("startBtn").onclick = startSelected;
  $("stopBtn").onclick = () => stopSelected(false);
  $("forceStopBtn").onclick = () => stopSelected(true);
  $("restartBtn").onclick = restartSelected;
  $("refreshFilesBtn").onclick = () => loadFiles(state.filesPath || "");
  $("openFolderBtn").onclick = async () => {
    const server = selected();
    if (!server) return;
    await api(`/api/servers/${server.id}/open`, {
      method: "POST",
      body: JSON.stringify({ path: state.filesPath || "" }),
    });
  };
  $("saveFileBtn").onclick = () => saveFile().catch((error) => toast(error.message));
  $("fileEditor").addEventListener("input", () => {
    state.fileDirty = true;
  });
  document.querySelectorAll(".tab").forEach((button) => {
    button.onclick = () => setTab(button.dataset.tab);
  });
  $("commandForm").onsubmit = async (event) => {
    event.preventDefault();
    const server = selected();
    const command = $("commandInput").value.trim();
    if (!server || !command) return;
    try {
      await api(`/api/servers/${server.id}/command`, {
        method: "POST",
        body: JSON.stringify({ command }),
      });
      $("commandInput").value = "";
    } catch (error) {
      toast(error.message);
    }
  };
  $("settingsForm").onsubmit = async (event) => {
    event.preventDefault();
    const server = selected();
    if (!server) return;
    await api(`/api/servers/${server.id}`, {
      method: "PATCH",
      body: JSON.stringify({
        name: $("setName").value.trim(),
        java_path: $("setJava").value.trim(),
        min_memory: $("setMinMem").value.trim(),
        max_memory: $("setMaxMem").value.trim(),
        override_memory: $("setOverrideMem").checked,
        extra_jvm_args: $("setJvm").value.trim(),
        extra_args: $("setArgs").value.trim(),
        custom_command: $("setCustom").value.trim(),
      }),
    });
    await refreshServers();
    toast("Settings saved");
  };
  $("browseJavaBtn").onclick = async () => {
    const picked = await api("/api/dialog/java", { method: "POST", body: "{}" });
    if (picked.path) $("setJava").value = picked.path;
  };
  $("removeBtn").onclick = async () => {
    const server = selected();
    if (!server) return;
    if (!confirm(`Remove ${server.name} from the manager? Server files stay on disk.`)) return;
    await api(`/api/servers/${server.id}`, { method: "DELETE" });
    state.selectedId = null;
    await refreshServers();
  };
  $("acceptEulaBtn").onclick = async () => {
    const server = selected();
    if (!server) return;
    await api(`/api/servers/${server.id}/eula`, { method: "POST", body: "{}" });
    $("eulaModal").classList.add("hidden");
    await startSelected();
  };
  $("cancelEulaBtn").onclick = () => $("eulaModal").classList.add("hidden");
}

async function boot() {
  bind();
  await refreshServers();
  setInterval(refreshServers, 4000);
  setInterval(pollConsole, 400);
}

boot().catch((error) => toast(error.message));
