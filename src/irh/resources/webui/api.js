function getToken() {
  const meta = document.querySelector('meta[name="irh-token"]');
  return meta ? meta.getAttribute("content") || "" : "";
}

async function parseJsonResponse(resp) {
  const text = await resp.text();
  let data = {};
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { error: text };
    }
  }
  if (!resp.ok) {
    const err = new Error(data.error || `HTTP ${resp.status}`);
    err.status = resp.status;
    err.payload = data;
    throw err;
  }
  return data;
}

export async function getJson(url) {
  const resp = await fetch(url, {
    method: "GET",
    headers: { Accept: "application/json" },
  });
  return parseJsonResponse(resp);
}

export async function postJson(url, body = {}) {
  const resp = await fetch(url, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "application/json",
      "X-IRH-Token": getToken(),
    },
    body: JSON.stringify(body),
  });
  return parseJsonResponse(resp);
}

export async function uploadRawFile(file) {
  const resp = await fetch("/api/materials/upload", {
    method: "POST",
    headers: {
      "Content-Type": "application/octet-stream",
      Accept: "application/json",
      "X-IRH-Token": getToken(),
      "X-IRH-Filename": encodeURIComponent(file.name),
    },
    body: file,
  });
  return parseJsonResponse(resp);
}

export function subscribeAskStream(jobId, handlers) {
  const source = new EventSource(`/api/ask/stream?job_id=${encodeURIComponent(jobId)}`);
  const parseData = (ev) => {
    try {
      return JSON.parse(ev.data || "{}");
    } catch {
      return {};
    }
  };

  source.addEventListener("stage", (ev) => {
    if (handlers.onStage) handlers.onStage(parseData(ev));
  });
  source.addEventListener("result", (ev) => {
    source.close();
    if (handlers.onResult) handlers.onResult(parseData(ev));
  });
  source.addEventListener("scope_blocked", (ev) => {
    source.close();
    if (handlers.onScopeBlocked) handlers.onScopeBlocked(parseData(ev));
  });
  source.addEventListener("cancelled", (ev) => {
    source.close();
    if (handlers.onCancelled) handlers.onCancelled(parseData(ev));
  });
  source.addEventListener("error", (ev) => {
    if (ev.data) {
      source.close();
      if (handlers.onError) handlers.onError(parseData(ev));
    }
  });
  source.onerror = () => {
    if (source.readyState === EventSource.CLOSED && handlers.onClosed) {
      handlers.onClosed();
    }
  };
  return source;
}
