"use strict";
// Text from agents is untrusted: it only ever enters the page as text nodes (el), never as HTML.

const $ = (id) => document.getElementById(id);
const FINISHED = new Set(["completed", "partial", "failed", "cancelled", "rejected", "answered"]);
const LABELS = { plan_ready: "waiting for approval" };

// The key arrives in the address and is then kept for this tab only, so a reload still works.
const fromAddress = new URLSearchParams(location.hash.slice(1)).get("key");
if (fromAddress) {
  sessionStorage.setItem("key", fromAddress);
  history.replaceState(null, "", "/");
}
const KEY = sessionStorage.getItem("key") || "";

let state = null;      // last /api/state
let run = null;        // last /api/runs/<id>
let selected = null;   // run id, or null for the start page
let follow = "";       // "job" or "question" was just started: open its run as soon as it has an id
let closed = false;
let timer = 0;
const drawn = {};      // what each area shows, to redraw only on change
const open = new Set(); // <details> the user opened

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k in node) node[k] = v; else node.setAttribute(k, v);
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

async function api(path, body) {
  const response = await fetch("/api/" + path, {
    method: body ? "POST" : "GET",
    headers: { "X-AI-Team-Key": KEY, ...(body && { "Content-Type": "application/json" }) },
    body: body && JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok) throw Object.assign(new Error(data.error || "The request failed."), { status: response.status });
  return data;
}

function toast(text) {
  $("toast").textContent = text;
  $("toast").classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => $("toast").classList.remove("show"), 5000);
}

// A button that calls the server, shows errors and refreshes the page afterwards
function action(label, fn, className = "") {
  const button = el("button", { type: "button", className }, label);
  button.onclick = async () => {
    button.disabled = true;
    try {
      const result = await fn();
      if (result?.message) toast(result.message);
      if (!closed) await refresh();
    } catch (e) { toast(e.message); }
    button.disabled = false;
  };
  return button;
}

// Redraw an area only when its data changed, so scrolling and text selection survive the polling
function draw(id, data, build) {
  const key = JSON.stringify(data);
  if (drawn[id] === key) return;
  drawn[id] = key;
  $(id).replaceChildren(...build().flat().filter(Boolean));
}

// --- time -------------------------------------------------------------------------
function duration(from, to) {
  const s = Math.max(0, Math.round(((to ? new Date(to) : new Date()) - new Date(from)) / 1000));
  const m = Math.floor(s / 60), h = Math.floor(m / 60);
  return h ? `${h}h ${m % 60}m` : m ? `${m}m ${s % 60}s` : `${s}s`;
}
const clock = (from) => el("span", { "data-from": from }, duration(from));
setInterval(() => document.querySelectorAll("[data-from]").forEach((n) => {
  n.textContent = duration(n.dataset.from);
}), 1000);

// --- markdown (headings, lists, tables, code, quotes, emphasis, links) ---------------
function inline(text) {
  const out = [];
  const pattern = /`([^`]+)`|\*\*(.+?)\*\*|\[([^\]]+)\]\(([^)\s]+)\)|(?<![*\w])\*([^*\s][^*]*)\*(?![*\w])/g;
  let last = 0;
  for (const m of text.matchAll(pattern)) {
    out.push(text.slice(last, m.index));
    last = m.index + m[0].length;
    if (m[1]) out.push(el("code", {}, m[1]));
    else if (m[2]) out.push(el("strong", {}, inline(m[2])));
    else if (m[5]) out.push(el("em", {}, inline(m[5])));
    else if (/^https?:\/\//i.test(m[4])) {
      out.push(el("a", { href: m[4], target: "_blank", rel: "noopener noreferrer", title: m[4] }, m[3]));
    } else out.push(`${m[3]} (${m[4]})`); // file paths and any other scheme stay plain text
  }
  out.push(text.slice(last));
  return out.filter((x) => x !== "");
}

const ITEM = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;

function list(lines, i) {
  const [, indent, mark] = lines[i].match(ITEM);
  const node = el(/\d/.test(mark) ? "ol" : "ul");
  if (/\d/.test(mark)) node.start = parseInt(mark, 10);
  while (i < lines.length) {
    const m = lines[i].match(ITEM);
    if (m && m[1].length === indent.length) {
      if (/\d/.test(m[2]) !== /\d/.test(mark)) break;
      node.append(el("li", {}, inline(m[3])));
      i++;
    } else if (m && m[1].length > indent.length) {
      const [child, next] = list(lines, i);
      node.lastChild.append(child);
      i = next;
    } else if (!m && /^\s+\S/.test(lines[i])) {
      node.lastChild.append(" ", ...inline(lines[i].trim()));
      i++;
    } else if (!lines[i].trim() && ITEM.test(lines[i + 1] || "")) i++;
    else break;
  }
  return [node, i];
}

function markdown(text) {
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  const root = el("div", { className: "md" });
  const cells = (row) => row.trim().replace(/^\||\|$/g, "").split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
  for (let i = 0; i < lines.length;) {
    const line = lines[i];
    const fence = line.match(/^\s*(`{3,}|~{3,})/);
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (fence) {
      const code = [];
      for (i++; i < lines.length && !lines[i].trim().startsWith(fence[1]); i++) code.push(lines[i]);
      i++;
      root.append(el("pre", {}, el("code", {}, code.join("\n"))));
    } else if (heading) {
      root.append(el("h" + Math.min(heading[1].length + 2, 5), {}, inline(heading[2])));
      i++;
    } else if (line.includes("|") && /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/.test(lines[i + 1] || "")
               && lines[i + 1].includes("|")) {
      const table = el("table", {}, el("tr", {}, cells(line).map((c) => el("th", {}, inline(c)))));
      for (i += 2; i < lines.length && lines[i].includes("|"); i++) {
        table.append(el("tr", {}, cells(lines[i]).map((c) => el("td", {}, inline(c)))));
      }
      root.append(el("div", { className: "table" }, table));
    } else if (ITEM.test(line)) {
      const [node, next] = list(lines, i);
      root.append(node);
      i = next;
    } else if (/^\s*>/.test(line)) {
      const quote = [];
      for (; i < lines.length && /^\s*>/.test(lines[i]); i++) quote.push(lines[i].replace(/^\s*>\s?/, ""));
      root.append(el("blockquote", {}, inline(quote.join(" "))));
    } else if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) {
      root.append(el("hr"));
      i++;
    } else if (!line.trim()) i++;
    else {
      const paragraph = [line];
      for (i++; i < lines.length && lines[i].trim() && !/^(\s*(`{3}|~{3}|>)|#{1,6}\s)/.test(lines[i])
           && !ITEM.test(lines[i]) && !lines[i].includes("|"); i++) paragraph.push(lines[i]);
      root.append(el("p", {}, inline(paragraph.join(" "))));
    }
  }
  return root;
}

// --- dialogs -----------------------------------------------------------------------
function dialog(title, body, ...buttons) {
  $("dialogTitle").textContent = title;
  $("dialogBody").replaceChildren(body);
  $("dialogBody").scrollTop = 0;
  $("dialogFoot").replaceChildren(...buttons);
  if (!$("dialog").open) $("dialog").showModal();
}
$("dialogClose").onclick = () => $("dialog").close();

function confirmDialog(title, text, label, fn) {
  dialog(title, el("p", {}, text),
    el("button", { type: "button", onclick: () => $("dialog").close() }, "Cancel"),
    action(label, async () => { const r = await fn(); $("dialog").close(); return r; }, "danger"));
}

async function showDiff(id) {
  const c = await api(`changes/${id}`);
  const lines = c.diff.split("\n").map((line) => {
    const kind = /^(diff|index|\+\+\+|---) /.test(line) ? "muted" : line.startsWith("@@") ? "hunk"
      : line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : "";
    return el("span", { className: kind }, line + "\n");
  });
  const decide = (what) => async () => {
    const r = await api(`changes/${id}`, { action: what });
    $("dialog").close();
    return r;
  };
  dialog(`Change #${id}: ${c.stat}`,
    el("div", {}, el("p", { className: "muted small" }, `${c.project} · by ${c.worker || "?"}`), el("pre", {}, lines)),
    ...(c.status === "proposed"
      ? [action("Reject", decide("reject"), "danger"), action("Apply to project", decide("apply"), "primary")] : []));
}

async function pickFolder(path) {
  const f = await api("folders?path=" + encodeURIComponent(path));
  const go = (p) => () => pickFolder(p).catch((e) => toast(e.message));
  dialog(f.path, el("div", {},
    f.parent && el("button", { type: "button", className: "folder", onclick: go(f.parent) }, "↑ Parent folder"),
    f.folders.map((d) => el("button", { type: "button", className: "folder", onclick: go(d.path) }, d.name)),
    !f.folders.length && el("p", { className: "muted" }, "No folders inside.")),
    el("span", { className: "muted small" }, f.git ? "Git repository: code changes are possible" : ""),
    el("button", { type: "button", className: "primary", onclick: () => {
      $("project").value = f.path;
      $("dialog").close();
    } }, "Use this folder"));
}

// --- areas -------------------------------------------------------------------------
function drawRuns() {
  draw("runs", [state.runs.map((r) => [r.id, r.status]), selected], () => state.runs.length
    ? state.runs.map((r) => el("button", {
      type: "button", className: "run" + (r.id === selected ? " active" : ""),
      title: `${r.request}\n${LABELS[r.status] || r.status} · ${new Date(r.created_at).toLocaleString()}`,
      onclick: () => select(r.id),
    }, el("span", { className: "dot " + r.status }), el("span", {}, r.request)))
    : [el("p", { className: "muted small" }, "Your jobs appear here.")]);
}

function changeCard(c) {
  return el("div", { className: "card" }, el("strong", {}, `Code change #${c.id}`),
    c.status !== "proposed" && ` (${c.status})`,
    el("p", { className: "small muted" }, c.stat), el("p", { className: "small" }, c.files.slice(0, 5).join(", "),
      c.files.length > 5 && ` and ${c.files.length - 5} more`),
    el("div", { className: "actions" }, action(c.status === "proposed" ? "Review" : "View", () => showDiff(c.id))));
}

function drawInbox() {
  const { notes, changes } = state;
  const planRun = state.job?.awaiting_plan && !state.job.done ? state.job.run_id : null;
  $("waiting").textContent = notes.length + changes.length + (planRun ? 1 : 0) || "";
  draw("inbox", [notes, changes, planRun], () => [
    planRun && el("div", { className: "card" }, el("strong", {}, "A plan needs your approval"),
      el("div", { className: "actions" }, el("button", { type: "button", onclick: () => select(planRun) }, "Open"))),
    ...changes.map(changeCard),
    ...notes.map((n) => el("div", { className: "card" }, el("p", {}, n.content),
      el("p", { className: "small muted" }, `Note from ${n.source_worker || "you"}`),
      el("div", { className: "actions" },
        action("Remember", () => api(`notes/${n.id}`, { status: "approved" })),
        action("Dismiss", () => api(`notes/${n.id}`, { status: "rejected" }))))),
    !notes.length && !changes.length && !planRun && el("p", { className: "muted small" }, "Nothing to decide."),
  ]);
}

function drawTeam() {
  $("refresh").disabled = state.scanning;
  $("refresh").textContent = state.scanning ? "Checking…" : "Refresh";
  draw("team", [state.team, state.team_error], () => [
    state.team_error && el("p", { className: "small" }, state.team_error),
    ...state.team.map((w) => el("div", { className: "worker" },
      el("span", { className: "dot " + (w.available ? "ready" : "off") }),
      el("div", {}, w.label, el("p", { className: "small muted" }, [
        w.leader && "leader", w.available ? "ready" : w.reason,
        w.quota !== null && `${Math.round(w.quota)}% quota left`].filter(Boolean).join(" · "))))),
  ]);
}

function taskRow(t) {
  let status = t.status;
  if (run.finished && (status === "running" || status === "pending")) status = "interrupted";
  const waiting = t.depends_on.filter((d) => run.tasks.find((x) => x.id === d)?.status !== "done");
  const time = status === "running" ? [run.ours ? clock(t.started_at) : "running"]
    : status === "pending" ? [waiting.length ? `after ${waiting.join(", ")}` : "queued"]
    : t.started_at && t.finished_at ? [`${status} in ${duration(t.started_at, t.finished_at)}`] : [status];
  const worker = state.team.find((w) => w.id === t.worker)?.label || t.worker || "?";
  return el("div", { className: "task" }, el("span", { className: "dot " + status }),
    el("strong", {}, t.title), el("span", { className: "small muted" }, time),
    el("div", { className: "detail small muted" }, `${t.role} · ${worker}`,
      t.attempt > 1 && ` · attempt ${t.attempt}`, t.writes && " · changes code in an isolated copy"),
    t.rationale && el("div", { className: "detail small muted" }, t.rationale),
    t.error && status !== "done" && el("div", { className: "detail small fail" }, t.error),
    el("div", { className: "detail" }, action("Instructions", () => dialog(t.title, markdown(t.instructions))), " ",
      t.has_output && action("Output", async () =>
        dialog(t.title, markdown((await api(`runs/${run.id}/outputs/${encodeURIComponent(t.id)}`)).text)))));
}

function fold(name, title, body) {
  return el("details", { className: "box", open: open.has(name),
    ontoggle: (e) => { e.target.open ? open.add(name) : open.delete(name); } }, el("summary", {}, title), body);
}

function message(m) {
  const last = m.id === run.messages[run.messages.length - 1].id;
  const body = m.status === "answered" ? [markdown(m.answer), el("p", { className: "small muted" },
      `${state.team.find((w) => w.id === m.worker)?.label || m.worker} · ${duration(m.created_at, m.finished_at)}`)]
    : m.status === "failed" ? [`No answer: ${m.error}`]
    : run.answering && last ? ["The leader is working on it… ", clock(m.created_at)]
    : ["No answer yet. The question was asked elsewhere, or the program was closed before the answer."];
  return [el("div", { className: "request" }, m.question),
    el("div", { className: "box" + (m.status === "failed" ? " error" : "") }, body)];
}

// --- composer: a job for the team, or a question to the leader -----------------------
const askMode = () => $("modeAsk").checked;

function drawComposer() {
  const ask = askMode();
  const active = ask ? state?.question : state?.job;
  $("send").textContent = ask ? "Ask" : "Start";
  $("send").disabled = !!active && !active.done;
  $("send").title = !$("send").disabled ? "" : ask ? "The leader is still answering" : "The team is working on a job";
  $("writeLabel").hidden = ask;
  $("actLabel").hidden = !ask;
  $("project").hidden = $("browse").hidden = ask && !!selected; // the run already has its project
  $("about").textContent = ask && selected ? "About the open job and its project. Use “+ New job” to ask about another project." : "";
  $("request").placeholder = ask ? "Ask the leader about the project. Enter sends, Shift+Enter adds a line."
    : "Describe a job for the team, in any language. Enter sends, Shift+Enter adds a line.";
}
document.querySelectorAll("[name=mode]").forEach((r) => { r.onchange = drawComposer; });

function drawContent() {
  const job = run ? state.job : state[follow || "job"];
  const starting = job && !job.done && !job.run_id;
  if (!run) {
    $("heading").textContent = follow && starting ? job.request : "New job";
    $("status").hidden = true;
    $("stop").hidden = !(follow && starting);
    draw("content", [null, follow, starting, job?.error, job?.run_id], () => follow && starting
      ? [el("div", { className: "request" }, job.request), el("div", { className: "box" }, follow === "question" ? "The leader is getting ready…" : "Checking which models are ready…")]
      : [state.job?.error && !state.job.run_id && el("div", { className: "box error" }, el("h3", {}, "The job could not start"), state.job.error),
        el("div", { className: "empty" }, el("img", { src: "/icon.png", alt: "" }),
          el("h3", {}, "What should the team do?"),
          el("p", {}, "The leader splits the job and picks a model for each part. You approve the plan before anything runs."),
          el("p", {}, "Or ask the leader a question about a project: it reads the files and answers, without a plan."))]);
    return;
  }
  $("heading").textContent = run.request;
  $("status").hidden = false;
  const stopping = !!(job?.stopping && !job.done) || !!(state.question?.stopping && !state.question.done);
  $("status").replaceChildren(stopping && run.ours ? "stopping…" : LABELS[run.status] || run.status, " · ",
    run.finished ? duration(run.created_at, run.finished_at) : run.ours ? clock(run.created_at)
      : new Date(run.created_at).toLocaleString());
  $("stop").hidden = !run.ours;
  $("stop").disabled = stopping;

  const ourJob = !!job && !job.done && job.run_id === run.id;
  const asking = ourJob && job.awaiting_plan && !job.stopping;
  const conversation = !run.tasks.length && run.messages[0]?.question === run.request;
  const log = job?.run_id === run.id ? job.log : [];
  const error = job?.run_id === run.id ? job.error : "";
  draw("content", [run, asking, log, error, state.team.length], () => {
    const closedTasks = run.tasks.filter((t) => !["pending", "running"].includes(t.status)).length;
    return [
      conversation ? run.project && el("p", { className: "small muted" }, run.project)
        : el("div", { className: "request" }, run.request,
          run.project && el("p", { className: "small muted" }, run.project)),
      error && el("div", { className: "box error" }, el("h3", {}, "The job failed"), error),
      !run.finished && !run.ours && el("div", { className: "box muted" },
        "This job was started elsewhere, for example in a terminal. If that program was closed, the job was interrupted."),
      !run.tasks.length && ourJob && el("div", { className: "box" }, "The leader is planning. This can take a few minutes."),
      run.report && el("div", { className: "box" }, el("h3", {}, "Report"), markdown(run.report),
        el("div", { className: "actions" }, action("Copy", async () => {
          await navigator.clipboard.writeText(run.report);
          return { message: "Report copied." };
        }))),
      run.changes.length > 0 && el("div", { className: "box" }, el("h3", {}, "Code changes"), run.changes.map(changeCard)),
      run.tasks.length > 0 && el("div", { className: "box" + (asking ? " ask" : "") },
        el("h3", {}, asking ? "Start with this plan?" : `Tasks (${closedTasks}/${run.tasks.length})`),
        !asking && el("progress", { className: "bar", max: run.tasks.length, value: closedTasks, "aria-label": "Tasks finished" }),
        run.summary && el("p", { className: "muted" }, run.summary),
        run.tasks.map(taskRow),
        asking && el("div", { className: "actions" },
          action("Start", () => api("plan", { run_id: run.id, approve: true }), "primary"),
          action("Reject", () => api("plan", { run_id: run.id, approve: false })))),
      run.notes.length > 0 && fold("notes", `Notes (${run.notes.length})`, el("ul", {}, run.notes.map((n) =>
        el("li", {}, n.content, el("span", { className: "small muted" }, ` (${n.source_task || "?"}, ${n.status})`))))),
      !conversation && (run.events.length > 0 || log.length > 0) && fold("log", "Activity", el("ul", { className: "log" },
        log.length ? log.map((x) => el("li", {}, x))
          : run.events.map((e) => el("li", {}, `${new Date(e.at).toLocaleTimeString()}  ${e.text}`)))),
      ...run.messages.flatMap(message),
    ];
  });
}

// --- flow --------------------------------------------------------------------------
async function select(id) {
  selected = id;
  follow = "";
  if (run?.id !== id) run = null;
  // continuing a conversation is the likely next step there
  if (["answered", "answering"].includes(state?.runs.find((r) => r.id === id)?.status)) $("modeAsk").checked = true;
  $("content").scrollTop = 0;
  await refresh().catch((e) => toast(e.message));
}

async function refresh() {
  const next = await api("state");
  if (follow && next[follow]?.run_id) {
    selected = next[follow].run_id;
    follow = "";
  } else if (follow && next[follow]?.done) {
    if (follow === "question") toast(next.question.error || "The question was stopped.");
    follow = "";
  }
  const wanted = selected;
  // a finished run no longer changes, except for decisions on its notes and changes
  const data = wanted ? await api("runs/" + encodeURIComponent(wanted)) : null;
  if (wanted !== selected) return; // the user moved on meanwhile
  state = next;
  run = data;
  $("version").textContent = "version " + state.version;
  drawComposer();
  if ($("projects").children.length !== state.projects.length) {
    $("projects").replaceChildren(...state.projects.map((p) => el("option", { value: p })));
  }
  drawRuns();
  drawInbox();
  drawTeam();
  drawContent();
}

function offline(title, text) {
  drawn.content = null;
  $("stop").hidden = true;
  $("content").replaceChildren(el("div", { className: "empty" }, el("h3", {}, title), el("p", {}, text)));
}

async function poll() {
  clearTimeout(timer);
  if (closed) return;
  try { await refresh(); } catch (e) {
    if (e.status === 401) {
      offline("Open AI Team from its address", "Run “ai-team ui” and use the address it prints.");
      return;
    }
    if (e.status) toast(e.message);
    else offline("AI Team is not running", "Start it again with “ai-team ui”, then use the new address.");
  }
  const busy = state && ((state.job && !state.job.done) || (state.question && !state.question.done) || state.scanning || (run && !run.finished));
  timer = setTimeout(poll, busy ? 1500 : 5000);
}

$("composer").onsubmit = async (e) => {
  e.preventDefault();
  if ($("send").disabled) return toast($("send").title + ". Wait for it or stop it first.");
  $("send").disabled = true;
  try {
    const text = $("request").value, project = $("project").value, about = selected;
    if (askMode()) await api("questions", { question: text, project, run_id: about, act: $("act").checked });
    else await api("jobs", { request: text, project, write: $("write").checked });
    $("request").value = "";
    if (!askMode() || !about) {
      selected = null;
      run = null;
      follow = askMode() ? "question" : "job";
    }
    await poll();
    if (askMode()) $("content").scrollTop = $("content").scrollHeight;
  } catch (err) {
    toast(err.message);
    $("send").disabled = false;
  }
};
$("request").onkeydown = (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    $("composer").requestSubmit();
  }
};
$("newJob").onclick = async () => { await select(null); $("request").focus(); };
$("browse").onclick = () => pickFolder($("project").value.trim()).catch((e) => toast(e.message));
$("refresh").onclick = async () => {
  try { await api("team", {}); await poll(); } catch (e) { toast(e.message); }
};
$("stop").onclick = () => confirmDialog("Stop the team?",
  "All agents stop now, and so does a question the leader is answering. Finished outputs are kept.", "Stop",
  () => api("stop", {}));
$("quit").onclick = () => confirmDialog("Quit AI Team?", state?.job && !state.job.done
  ? "A job is running. Quitting stops it." : "This closes the program. Your jobs and notes are kept.", "Quit", async () => {
  await api("quit", {});
  closed = true;
  clearTimeout(timer);
  $("send").disabled = true;
  offline("AI Team is closed", "You can close this window.");
  return null;
});

$("act").checked = localStorage.getItem("act") === "1";
$("act").onchange = () => localStorage.setItem("act", $("act").checked ? "1" : "0");
drawComposer();
poll();
