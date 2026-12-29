// Node.js 20+ • AET_BASE includes the proxy prefix. AET_TOKEN is a personal key.
const { AET_BASE, AET_TOKEN } = process.env;
const base = AET_BASE.replace(/\/+$/, "") + "/api/v1/";
const [, , action, root, ...args] = process.argv;

async function call(path, data, key, cursor) {
  const headers = { Authorization: "Bearer " + AET_TOKEN, "X-Requested-With": "aet-web" };
  if (data) headers["Content-Type"] = "application/json";
  if (key) headers["Idempotency-Key"] = key;
  if (cursor !== undefined) headers["Last-Event-ID"] = cursor;
  const response = await fetch(base + path, {
    method: data ? "POST" : "GET", headers, body: data ? JSON.stringify(data) : undefined,
    redirect: "error", signal: AbortSignal.timeout(20000),
  });
  if (!response.ok) throw Error("HTTP " + response.status + " " + response.headers.get("x-request-id"));
  if (cursor !== undefined) {
    let pending = "";
    for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
      const lines = (pending + chunk).split("\n");
      pending = lines.pop();
      for (const line of lines) {
        if (!line.startsWith("data: ")) continue;
        const event = JSON.parse(line.slice(6));
        if (event.previous !== cursor) throw Error(event.code ?? "cursor_invalid");
        return event;
      }
    }
    throw Error("no event");
  }
  return response.headers.get("content-type").startsWith("text/plain") ? response.text() : response.json();
}

async function run() {
  if (action === "submit") {
    const [version, key, message] = args;
    const target = { mode: "supervisor", resource_id: root, version: Number(version) };
    const { fingerprint } = await call("chat/preview", target);
    return call("tasks", { ...target, fingerprint, command: "submit", message }, key);
  }
  const path = "tasks/" + root;
  if (action === "next") return call(path + "/stream", null, null, args[0]);
  const snapshot = await call(path);
  if (action === "reply") {
    const [question, key, answer] = args;
    const q = snapshot.questions.find(item => item.question_id === question);
    if (!q) throw Error("question unavailable");
    const { root_id, revision_no, task_id, attempt_no, question_id, wait_version } = q;
    return call(path + "/replies", { command: "reply", answer, root_id, revision_no,
      task_id, attempt_no, question_id, wait_version }, key);
  }
  if (action !== "read") throw Error("submit | next | read | reply");
  const { nodes } = await call(path + "/graph");
  const pin = snapshot.final_result_ref;
  const result = pin ? await call(`tasks/${pin.root_id}/results/${pin.ref}/${pin.version}/content`) : null;
  return { snapshot, children: nodes.filter(n => n.parent_id && n.root_id === root), result };
}

console.log(JSON.stringify(await run()));
