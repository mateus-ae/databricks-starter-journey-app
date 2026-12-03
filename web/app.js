// Brick City frontend: vanilla JS, no build step.
"use strict";

let J = null;          // journey content (no quiz answers)
let S = null;          // game state view from the server
let openDistrict = null;
let openQuest = null;
const quizDraft = {};  // qid -> [selected option index]
const pasteDraft = {}; // qid -> {command key: pasted text}
const quizResult = {}; // qid -> last server result
let lastResult = {};   // qid -> last validate/attest result
let lastHint = {};     // qid -> hint text

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const POS = { d1: [215, 565], d2: [130, 340], d3: [265, 130], d4: [500, 70], d5: [735, 130], d6: [870, 340], d7: [785, 565] };
const CORE = [500, 360];
const TIER_LABEL = { verified: "✔ verified", evidence: "✔ terminal evidence", mentor: "✔ mentor-verified", quiz: "✔ quiz",
  attested: "◐ self-attested", dev: "✔ dev-pass" };

async function api(path, body) {
  const opt = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const r = await fetch(path, opt);
  return r.json();
}

function md(text) {
  // Tiny, safe markdown: escape first, then code blocks, inline code, bold, links, newlines.
  let h = esc(text);
  h = h.replace(/```(\w*)\n?([\s\S]*?)```/g, (_, l, c) => `<pre>${c}</pre>`);
  h = h.replace(/`([^`]+)`/g, "<code>$1</code>");
  h = h.replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
  h = h.replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  h = h.replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, '$1<a href="$2" target="_blank" rel="noopener">$2</a>');
  return h.replace(/\n/g, "<br>");
}

const isApp = () => S && S.platform === "app";
const needsProfile = () => !S.demo && !isApp() && !S.profile.workspace;
const district = (id) => J.districts.find((d) => d.id === id);
const dstate = (id) => S.districts.find((d) => d.id === id);
const quest = (qid) => { for (const d of J.districts) for (const q of d.quests) if (q.id === qid) return [d, q]; return [null, null]; };
const qstate = (qid) => { const [d] = quest(qid); return dstate(d.id).quests[qid]; };

function steps(d) {
  const out = [];
  for (const q of d.quests) {
    if (q.branch && out.length && out[out.length - 1][0].branch === q.branch) out[out.length - 1].push(q);
    else out.push([q]);
  }
  return out;
}

// ------------------------------------------------------------------ boot
async function boot() {
  [J, S] = await Promise.all([api("/api/journey"), api("/api/state")]);
  $("#demo-ribbon").hidden = !S.demo;
  if (S.demo) { document.title = "[DEMO] " + document.title; document.body.classList.add("demo"); }
  if (S.demo_available) {  // the demo runs next to the real game; one button switches between them
    $("#mode-toggle").hidden = false;
    $("#mode-toggle").innerHTML = demoSwitchHTML("topbar");
    wireDemoSwitch($("#mode-toggle"));
  }
  if (isApp()) {
    $("#chat-terminal").hidden = true;  // no local terminal session to continue in an app
    $("#player").textContent = S.player || "";
  }
  render();
  renderChatLog();
  connectEvents();
  if (!S.seen_intro) showPrologue();
  else if (needsProfile()) toast("⚙️ Pick a workspace profile in Settings so quests can be verified.");
}

function connectEvents() {
  const es = new EventSource("/api/events");
  es.onmessage = async (m) => {
    const ev = JSON.parse(m.data);
    if (ev.type === "state") { S = await api("/api/state"); render(); return; }
    if (ev.type === "restart") { location.reload(); return; }  // game restarted (maybe from another tab)
    if (ev.type === "xp") toast(`⭐ ${ev.text}`);
    else if (ev.type === "achievement") toast(`${ev.text}<div class="small muted">${esc(ev.desc)}</div>`);
    else if (ev.type === "rank_up") showRankUp(ev.rank);
    else if (ev.type === "relic") showRelic(ev);
    else if (ev.type === "blueprint") toast(`📜 Blueprint unlocked: <b>${esc(ev.title)}</b>`);
    else if (ev.type === "mason") toast(`🧔 <b>Mason:</b> ${md(ev.text)}`, "mason", 8000);
    else if (ev.type === "fail") toast(`✖ ${esc(ev.text)}`, "bad");
    else if (ev.type === "finale") { S = await api("/api/state"); render(); showFinale(); }
    else if (ev.type === "toast") toast(esc(ev.text));
  };
  es.onerror = () => { $("#chat-status").textContent = "reconnecting to server…"; };
  es.onopen = () => { $("#chat-status").textContent = "Master Builder"; };
}

// ------------------------------------------------------------------ render
function render() {
  renderTopbar();
  renderMap();
  if (openDistrict) renderDistrict(openDistrict);
  if (openQuest && stillOnQuest()) renderQuest(openQuest);
  renderDev();
}

function renderTopbar() {
  $("#rank-name").textContent = S.rank;
  const cur = J.ranks.find((r) => r.name === S.rank);
  const lo = cur && cur.xp != null ? cur.xp : 0;
  const hi = S.next_rank && S.next_rank.xp != null ? S.next_rank.xp : null;
  $("#xp-fill").style.width = (hi ? Math.min(100, ((S.xp - lo) / (hi - lo)) * 100) : 100) + "%";
  $("#xp-label").textContent = hi ? `${S.xp} XP · ${hi - S.xp} to ${S.next_rank.name}` : `${S.xp} XP${S.next_rank ? " · restore the Lakehouse to ascend" : ""}`;
  $("#relic-slots").innerHTML = J.districts.map((d) => {
    const st = dstate(d.id).relic;
    return `<div class="relic-slot ${st}" title="${esc(d.relic.name)} (${st})">${d.relic.icon}</div>`;
  }).join("");
}

function renderMap() {
  const svg = $("#map");
  const ds = J.districts;
  let h = `<defs>
    <pattern id="bricks" width="40" height="20" patternUnits="userSpaceOnUse">
      <rect width="40" height="20" fill="#211c18"/><path d="M0 0H40M0 10H40M20 0V10M0 10V20M40 10V20" stroke="#2a241f" stroke-width="2"/>
    </pattern>
    <radialGradient id="lake"><stop offset="0" stop-color="#7fdcff"/><stop offset="1" stop-color="#0b4a66"/></radialGradient>
  </defs><rect width="1000" height="700" fill="url(#bricks)"/>`;
  // spokes to the core
  for (const d of ds) {
    const [x, y] = POS[d.id];
    h += `<line class="spoke ${dstate(d.id).relic !== "missing" ? "lit" : ""}" x1="${x}" y1="${y}" x2="${CORE[0]}" y2="${CORE[1]}"/>`;
  }
  // the road through districts, in order
  for (let i = 0; i < ds.length - 1; i++) {
    const [x1, y1] = POS[ds[i].id], [x2, y2] = POS[ds[i + 1].id];
    const mx = (x1 + x2) / 2 + (CORE[0] - (x1 + x2) / 2) * -0.25, my = (y1 + y2) / 2 + (CORE[1] - (y1 + y2) / 2) * -0.25;
    h += `<path class="road ${dstate(ds[i].id).relic !== "missing" ? "lit" : ""}" d="M${x1} ${y1} Q${mx} ${my} ${x2} ${y2}"/>`;
  }
  // the core
  const coreCls = S.finale ? "ignited" : S.finale_ready ? "ready" : "";
  h += `<g class="core ${coreCls}" id="core">
    <circle class="core-ring" cx="${CORE[0]}" cy="${CORE[1]}" r="95"/>
    ${S.finale ? `<circle cx="${CORE[0]}" cy="${CORE[1]}" r="70" fill="url(#lake)"/>` : ""}
    <text x="${CORE[0]}" y="${CORE[1] - 18}" class="icon" style="font-size:44px;text-anchor:middle;dominant-baseline:central">${S.finale ? "⚡" : "🏛️"}</text>
    <text x="${CORE[0]}" y="${CORE[1] + 30}" fill="#f3e9dc" font-weight="700" text-anchor="middle">Lakehouse Core</text>
    <text x="${CORE[0]}" y="${CORE[1] + 50}" fill="#b3a493" font-size="13" text-anchor="middle">${S.finale ? "Power restored" : `${S.relics_found}/7 relics`}</text>
  </g>`;
  // districts
  for (const d of ds) {
    const st = dstate(d.id);
    const [x, y] = POS[d.id];
    const hex = [...Array(6)].map((_, i) => { const a = Math.PI / 3 * i + Math.PI / 6; return `${x + 78 * Math.cos(a)},${y + 66 * Math.sin(a)}`; }).join(" ");
    const icon = st.status === "locked" ? "🔒" : st.relic !== "missing" ? d.relic.icon : "🏗️";
    h += `<g class="district ${st.status}" data-id="${d.id}">
      <polygon class="shape" points="${hex}" fill="${d.color}" stroke="#00000066" stroke-width="3"/>
      ${st.status === "locked" ? `<polygon class="fog" points="${hex}"/>` : ""}
      <text class="icon" x="${x}" y="${y - 14}">${icon}</text>
      <text class="label" x="${x}" y="${y + 26}">${esc(d.name)}</text>
      <text class="sublabel" x="${x}" y="${y + 44}">${esc(d.section)} · ${st.progress[0]}/${st.progress[1]}</text>
    </g>`;
  }
  svg.innerHTML = h;
  svg.querySelectorAll(".district").forEach((g) => g.addEventListener("click", () => {
    const st = dstate(g.dataset.id);
    if (st.status === "locked") return toast("🔒 Recover the previous district's relic to unlock this one.");
    openDistrict = g.dataset.id; renderDistrict(openDistrict);
  }));
  $("#core").addEventListener("click", () => {
    if (S.finale) return showFinale();
    if (S.finale_ready) return ignite();
    toast(`🏛️ The Core needs all 7 relics (${S.relics_found}/7).`);
  });
}

function renderDistrict(did) {
  const d = district(did), st = dstate(did), p = $("#district-panel");
  p.hidden = false;
  const relicTxt = { missing: "not yet recovered", cracked: "recovered (cracked: some quests self-attested)", polished: "recovered and polished ✨" }[st.relic];
  let h = `<div class="dp-head"><span style="font-size:34px">${d.relic.icon}</span>
    <div><h2>${esc(d.name)}</h2><div class="muted small">${esc(d.section)} · Relic: ${esc(d.relic.name)}, ${relicTxt}</div></div>
    <div class="spacer"></div><button class="icon" id="dp-close">✕</button></div>
    <div class="dp-story">${d.intro.map((l) => `<p>🧔 ${esc(l)}</p>`).join("")}</div>
    <div class="street">`;
  for (const step of steps(d)) {
    h += `<div class="step ${step.length > 1 ? "fork" : ""}">`;
    for (const q of step) {
      const qs = st.quests[q.id];
      const c = qs.completion;
      h += `<div class="qnode ${qs.status} ${q.trial ? "trial" : ""}" data-q="${q.id}">
        <div class="qt">${q.trial ? "⚔️ " : ""}${esc(q.title)}</div>
        <div class="qm"><span>${q.xp} XP</span>${c ? `<span class="tier ${c.tier}">${TIER_LABEL[c.tier]} · +${c.xp}</span>` : ""}
        ${qs.status === "locked" ? "<span>🔒 locked</span>" : ""}</div></div>`;
    }
    h += `</div>`;
  }
  h += `</div>`;
  p.innerHTML = h;
  $("#dp-close").onclick = () => { p.hidden = true; openDistrict = null; };
  p.querySelectorAll(".qnode").forEach((n) => n.addEventListener("click", () => {
    if (qstate(n.dataset.q).status === "locked") return toast("🔒 Finish the previous step on this street first.");
    openQuest = n.dataset.q; renderQuest(openQuest);
  }));
}

// ------------------------------------------------------------------ quest modal
function renderQuest(qid) {
  const [d, q] = quest(qid);
  const qs = qstate(qid), v = q.verify || {};
  const done = qs.completion;
  const res = lastResult[qid];
  let h = `<div style="display:flex;align-items:center;gap:10px"><div>
      <div class="muted small">${esc(d.name)} · ${q.xp} XP${q.trial ? " · Guardian Trial" : ""}</div>
      <h2>${q.trial ? "⚔️ " : ""}${esc(q.title)}</h2></div><div class="spacer"></div><button class="icon" id="q-close">✕</button></div>
    <div class="dialog"><div class="avatar">🧔</div><div>${q.intro.map((l) => `<p>${esc(l)}</p>`).join("")}</div></div>
    <b>What you'll do</b><ul class="objectives">${q.objectives.map((o) => `<li>${esc(o)}</li>`).join("")}</ul>
    <b>Docs</b><ul>${q.docs.map((x) => `<li><a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(x.label)}</a></li>`).join("")}
      ${q.docs.some((x) => x.url === J.docs_root_official) ? "" : `<li><a href="${esc(J.docs_root_official)}" target="_blank" rel="noopener">Starter Journey (official Databricks docs)</a></li>`}</ul>`;
  if (lastHint[qid]) h += `<div class="dialog"><div class="avatar">📜</div><div><b>Hint:</b> ${md(lastHint[qid])}</div></div>`;

  h += `<div class="verify-box">`;
  if (done) {
    h += `<div class="result ok">✅ Complete: <b>${TIER_LABEL[done.tier]}</b>, +${done.xp} XP${done.solo ? " (solo bonus)" : ""}.
      ${q.blueprint ? `<div class="card-bp"><b>📜 ${esc(q.blueprint.title)}</b><br>${esc(q.blueprint.text)}</div>` : ""}
      ${qs.evidence ? `<details><summary class="small">Evidence</summary><div class="evidence">${esc(JSON.stringify(qs.evidence, null, 2))}</div></details>` : ""}</div>`;
  }
  if (!done || done.tier === "attested") {
    if (v.quiz && !done) h += renderQuiz(qid, q, v);
    h += `<div class="verify-actions">`;
    if (v.quiz && !done) h += `<button class="gold" data-act="quiz">Submit answers</button>`;
    if (v.cli) h += `<button class="gold" data-act="validate">🔍 Verify in my workspace</button>`;
    if (v.agent || v.cli) h += `<button data-act="mason-verify">🧔 Ask Mason to verify</button>`;
    if (v.attest && !done) h += `<button class="ghost" data-act="attest">✋ I did it (self-attest, 50% XP)</button>`;
    if (q.hint_count) h += `<button class="ghost" data-act="hint">💡 Hint (${qs.hints_used}/${q.hint_count})</button>`;
    h += `<button class="ghost" data-act="ask">💬 Ask Mason</button></div>`;
    if (done && done.tier === "attested") h += `<div class="small muted" style="margin-top:6px">Verify for real to polish this relic and earn the remaining XP.</div>`;
    if (v.cli && needsProfile()) h += `<div class="small muted" style="margin-top:6px">⚙️ Set a workspace profile in Settings to enable verification.</div>`;
    if (v.cli && isApp() && q.evidence_commands) h += renderPaste(qid, q, res);
  }
  if (res) {
    const cls = res.ok ? "ok" : res.unavailable ? "warn" : "bad", icon = res.ok ? "✅" : res.unavailable ? "⚠️" : "✖";
    h += `<div class="result ${cls}">${icon} ${esc(res.message || (res.ok ? `+${res.xp} XP` : "Not yet."))}
      ${res.unavailable ? `<div class="small">Not counted as a failed attempt. Prove it from your terminal below, or 🧔 ask Mason.</div>` : ""}
      ${res.evidence && res.evidence.length ? `<div class="evidence">${esc([].concat(res.evidence).join("\n"))}</div>` : ""}</div>`;
  }
  h += `</div>`;
  if (S.demo) {
    h += `<div class="dev-row">
      <button data-dev="pass" data-ev="1">Pass with evidence</button>
      <button data-dev="pass">Pass without evidence</button>
      ${v.attest ? `<button data-dev="attest">Attest</button>` : ""}
      <button data-dev="fail">Simulate failure</button>
      <button data-dev="reset_quest">Reset quest</button></div>`;
  }
  showModal(h, "quest");
  $("#q-close").onclick = closeModal;
  const card = $("#modal-card");
  card.querySelectorAll("input[type=radio]").forEach((r) => r.addEventListener("change", () => {
    (quizDraft[qid] ||= [])[+r.dataset.i] = +r.value;
  }));
  card.querySelectorAll("[data-act]").forEach((b) => b.addEventListener("click", () => questAction(qid, b.dataset.act, b)));
  card.querySelectorAll("textarea[data-paste]").forEach((t) => t.addEventListener("input", () => {
    (pasteDraft[qid] ||= {})[t.dataset.paste] = t.value;
  }));
  card.querySelectorAll("[data-copy]").forEach((b) => b.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(b.dataset.copy); b.textContent = "✓ copied"; } catch { b.textContent = "copy failed"; }
  }));
  card.querySelectorAll("[data-dev]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true;
    const r = await api(`/api/dev/${b.dataset.dev}`, { quest: qid, evidence: !!b.dataset.ev });
    lastResult[qid] = b.dataset.dev === "reset_quest" ? null : r;
    if (b.dataset.dev === "reset_quest") { delete quizResult[qid]; delete quizDraft[qid]; delete lastHint[qid]; }
    S = await api("/api/state"); render(); if (stillOnQuest()) renderQuest(qid);
  }));
}

const stillOnQuest = () => !$("#modal").hidden && $("#modal-card").dataset.kind === "quest";

// App mode: run the check's read-only commands on your own machine and paste the outputs.
// The server applies the quest's own rule to them (tier "terminal evidence", full XP).
function renderPaste(qid, q, res) {
  const draft = pasteDraft[qid] || {};
  const open = res && res.unavailable ? "open" : "";
  return `<details class="paste" ${open}><summary>📋 Prove it from your terminal</summary>
    <p class="small muted">Some checks can't run inside the app. Run these read-only commands on your own machine
    (any profile that points at this workspace) and paste each output. The game applies the same rule as the automatic check.</p>
    ${q.evidence_commands.map((c) => `<div class="paste-cmd"><code>${esc(c.command)}</code>
      <button class="icon" data-copy="${esc(c.command)}">📋 copy</button>
      <textarea data-paste="${esc(c.key)}" rows="3" placeholder="Paste the JSON output of '${esc(c.key)}' here">${esc(draft[c.key] || "")}</textarea></div>`).join("")}
    <button class="gold" data-act="evidence">Submit terminal evidence</button></details>`;
}

function renderQuiz(qid, q, v) {
  const draft = quizDraft[qid] || [], rr = quizResult[qid];
  return `<b>${q.trial ? "Guardian's questions" : "Mason's questions"}</b>${v.pass_score ? ` <span class="muted small">(pass: ${v.pass_score}/${v.quiz.length})</span>` : ""}` +
    v.quiz.map((item, i) => {
      const r = rr && rr.results ? rr.results[i] : null;
      return `<div class="quiz-q ${r ? (r.correct ? "right" : "wrong") : ""}"><div>${i + 1}. ${esc(item.q)}</div><div class="opts">` +
        item.options.map((o, j) => `<label><input type="radio" name="${qid}-${i}" data-i="${i}" value="${j}" ${draft[i] === j ? "checked" : ""}> ${esc(o)}</label>`).join("") +
        `</div>${r && r.explain ? `<div class="small muted">✔ ${esc(r.explain)}</div>` : ""}</div>`;
    }).join("");
}

async function questAction(qid, act, btn) {
  const [, q] = quest(qid);
  if (act === "ask") { openChat(); $("#chat-input").value = `I'm on "${q.title}". `; $("#chat-input").focus(); return; }
  if (act === "mason-verify") { openChat(); return sendChat(`Please verify my quest "${q.title}" (${qid}).`, qid); }
  btn.disabled = true; btn.textContent = "…";
  let r;
  if (act === "quiz") {
    const a = quizDraft[qid] || [];
    if (a.filter((x) => x !== undefined).length < q.verify.quiz.length) { toast("Answer every question first."); renderQuest(qid); return; }
    r = await api(`/api/quest/${qid}/quiz`, { answers: a });
    quizResult[qid] = r;
  } else if (act === "validate") r = await api(`/api/quest/${qid}/validate`, {});
  else if (act === "attest") r = await api(`/api/quest/${qid}/attest`, {});
  else if (act === "evidence") r = await api(`/api/quest/${qid}/evidence`, { outputs: pasteDraft[qid] || {} });
  else if (act === "hint") { r = await api(`/api/quest/${qid}/hint`, {}); lastHint[qid] = r.hint; r = null; }
  if (r) lastResult[qid] = r;
  S = await api("/api/state"); render(); if (stillOnQuest()) renderQuest(qid);
}

// ------------------------------------------------------------------ modals: story, rewards, vault, settings
function showModal(html, kind = "") {
  $("#modal-card").innerHTML = html; $("#modal-card").dataset.kind = kind; $("#modal").hidden = false;
}
function closeModal() { $("#modal").hidden = true; $("#modal-card").dataset.kind = ""; openQuest = null; }
$("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });

function showPrologue() {
  showModal(`<div class="celebrate"><div class="big">🏙️</div><h2>${esc(J.title)}: ${esc(J.subtitle)}</h2></div>
    <div class="dialog"><div class="avatar">🧔</div><div>${J.prologue.map((l) => `<p>${esc(l)}</p>`).join("")}</div></div>
    <p class="muted small">Each district follows one section of the Databricks Starter Journey. Complete quests in your real workspace;
    Mason (a Claude agent) can help and verify. Verified work earns full XP and polished relics.</p>
    <div class="verify-actions"><button class="gold" id="start">Begin in the Bedrock Quarter →</button>
    ${S.demo || isApp() ? "" : `<button id="start-settings">⚙️ Choose workspace profile</button>`}</div>`, "story");
  const go = async () => { await api("/api/intro_seen", {}); closeModal(); };
  $("#start").onclick = async () => { await go(); openDistrict = "d1"; renderDistrict("d1"); };
  if ($("#start-settings")) $("#start-settings").onclick = async () => { await go(); showSettings(); };
}

function showRelic(ev) {
  const d = district(ev.district);
  showModal(`<div class="celebrate"><div class="big">${d.relic.icon}</div><h2>${esc(d.relic.name)} ${(ev.text || "").includes("recovered") ? "recovered!" : "polished"}${ev.state === "polished" ? " ✨" : ""}</h2>
    <p>${esc(d.relic.desc)}</p>
    ${ev.state === "cracked" ? `<p class="small muted">The relic is cracked because some quests were self-attested. Verify them to polish it.</p>` : ""}
    <div class="dialog" style="text-align:left"><div class="avatar">🧔</div><div><p>${esc(ev.outro || "")}</p></div></div>
    <button class="gold" id="ok">${S.finale_ready ? "To the Lakehouse Core →" : "Onward →"}</button></div>`, "reward");
  $("#ok").onclick = () => { closeModal(); const i = J.districts.findIndex((x) => x.id === d.id); const n = J.districts[i + 1];
    if (n && !S.finale_ready) { openDistrict = n.id; renderDistrict(n.id); } };
}

function showRankUp(rank) {
  toast(`🏅 <b>Rank up!</b> You are now <b>${esc(rank)}</b>`, "", 6000);
}

async function ignite() {
  const r = await api("/api/ignite", {});
  if (!r.ok) toast(esc(r.message), "bad");
}

function showFinale() {
  const name = localStorage.getItem("bc-name") || "";
  const relics = J.districts.map((d) => `${d.relic.icon}`).join(" ");
  const ach = S.achievements.length;
  showModal(`<div class="finale"><div class="core-big">⚡</div><h2>The Lakehouse is ignited!</h2>
    <div class="dialog" style="text-align:left"><div class="avatar">🧔</div><div>${J.epilogue.map((l) => `<p>${esc(l)}</p>`).join("")}</div></div>
    <input id="cert-name" placeholder="Your name for the certificate" value="${esc(name)}" style="padding:8px;border-radius:8px;border:1px solid var(--line);background:#0004;color:var(--text)">
    <div class="cert" id="cert">${S.demo ? '<div class="watermark">DEMO</div>' : ""}
      <h1>BRICK CITY</h1><div>Certificate of Restoration</div>
      <div class="who" id="cert-who">${esc(name || "The City Architect")}</div>
      <div>has completed the Databricks Starter Journey and earned the title</div>
      <h2>${esc(S.rank)}</h2>
      <div style="font-size:28px">${relics}</div>
      <div>${S.xp} XP · ${ach} achievements · ${new Date().toLocaleDateString()}</div></div>
    <div class="verify-actions" style="justify-content:center"><button class="gold" id="print">🖨️ Print / Save PDF</button><button id="close">Close</button></div></div>`, "finale");
  $("#cert-name").oninput = (e) => { localStorage.setItem("bc-name", e.target.value); $("#cert-who").textContent = e.target.value || "The City Architect"; };
  $("#print").onclick = () => window.print();
  $("#close").onclick = closeModal;
}

async function showVault(tab = "relics") {
  let body = "";
  if (tab === "relics") {
    body = `<div class="vault-grid">${J.districts.map((d) => { const st = dstate(d.id).relic;
      return `<div class="vault-item ${st === "missing" ? "off" : ""}"><div class="i">${d.relic.icon}</div><b>${esc(d.relic.name)}</b>
        <div class="small muted">${esc(d.name)}</div><div class="small">${st}</div></div>`; }).join("")}</div>`;
  } else if (tab === "achievements") {
    body = `<div class="vault-grid">${J.achievements.map((a) => { const on = S.achievements.includes(a.id);
      return `<div class="vault-item ${on ? "" : "off"}"><div class="i">${on || !a.secret ? a.icon : "❓"}</div><b>${on || !a.secret ? esc(a.name) : "Secret"}</b>
        <div class="small muted">${on || !a.secret ? esc(a.desc) : "Keep building…"}</div></div>`; }).join("")}</div>`;
  } else {
    const r = await api("/api/blueprint");
    body = r.cards.length ? r.cards.map((c) => `<div class="card-bp"><b>📜 ${esc(c.title)}</b><br>${esc(c.text)}</div>`).join("")
      : `<p class="muted">Complete quests to collect blueprint cards: your personal Databricks cheat-sheet.</p>`;
  }
  showModal(`<div style="display:flex"><h2>🏛️ The Vault</h2><div class="spacer"></div><button class="icon" id="v-close">✕</button></div>
    <div class="muted small">${S.rank} · ${S.xp} XP · ${S.relics_found}/7 relics · ${S.achievements.length}/${J.achievements.length} achievements</div>
    <div class="tabs">${["relics", "achievements", "blueprints"].map((t) => `<button data-tab="${t}" class="${t === tab ? "on" : ""}">${t}</button>`).join("")}</div>${body}`, "vault");
  $("#v-close").onclick = closeModal;
  document.querySelectorAll("[data-tab]").forEach((b) => b.onclick = () => showVault(b.dataset.tab));
}

// Real game <-> demo. The choice is a cookie, so every request (including the live-events stream)
// carries it; the server keeps a separate save for each.
function switchMode(mode) {
  document.cookie = `brick_city_mode=${mode}; path=/; max-age=31536000; SameSite=Lax`;
  location.reload();
}

// The demo on/off switch (top bar and Settings). On = demo game, Off = real game.
function demoSwitchHTML(where) {
  return `<label class="switch ${where}">
    <input type="checkbox" role="switch" class="demo-switch" ${S.demo ? "checked" : ""} aria-label="Demo mode">
    <span class="track"><span class="knob"></span></span>
    <span class="switch-label">Demo mode ${S.demo ? "On" : "Off"}</span></label>`;
}

function wireDemoSwitch(root) {
  root.querySelectorAll(".demo-switch").forEach((cb) => cb.addEventListener("change", () => {
    root.querySelectorAll(".switch-label").forEach((l) => { l.textContent = `Demo mode ${cb.checked ? "On" : "Off"}`; });
    cb.disabled = true;
    switchMode(cb.checked ? "demo" : "live");
  }));
}

const modeHTML = () => !S.demo_available ? "" : `<div class="mode-zone"><b>🎭 Demo</b>
  <p class="small muted">${S.demo
    ? "You're playing the <b>demo</b>: sample data instead of real checks, dev controls on, and a separate save. Your real game is untouched."
    : "Try the game with sample data and dev controls, on a separate save. Your real progress stays as it is."}</p>
  ${demoSwitchHTML("settings")}</div>`;

function wireMode() {
  if ($(".mode-zone")) wireDemoSwitch($(".mode-zone"));
}

// Restarting is available in every mode and erases progress, so it sits behind a confirmation.
const RESTART_HTML = `<div class="danger-zone"><b>🔄 Restart the game</b>
  <p class="small muted">Start Brick City over from the prologue. This erases your XP, quests, relics, achievements,
  hints, and Mason's conversation <b>in the game you're playing now</b>. Your settings are kept.</p>
  <button id="restart" class="danger">Restart game…</button></div>`;

function wireRestart() {
  $("#restart").onclick = () => {
    const btn = $("#restart");
    if (btn.dataset.armed !== "1") {  // first click: ask for confirmation in place
      btn.dataset.armed = "1";
      btn.textContent = `Yes, erase my progress (${S.xp} XP, ${S.relics_found}/7 relics)`;
      return;
    }
    btn.disabled = true;
    api("/api/restart", { confirm: true }).then((r) => {
      if (!r.ok) { btn.disabled = false; return toast(esc(r.message), "bad"); }
      location.reload();  // fresh start: shows the prologue
    });
  };
}

const MASON_LABEL = { "claude-cli": "Claude Code CLI ✔", "served-model": "Claude, served by your Databricks workspace ✔",
  scripted: "no AI model connected (scripted hints)" };

async function showSettings() {
  const r = await api("/api/profiles");
  if (isApp()) {
    showModal(`<h2>⚙️ Settings</h2>
      ${S.demo ? `<p class="result ok">Demo mode: verification uses built-in fixtures.</p>` : ""}
      <p>Signed in as <b>${esc(S.player)}</b>.</p>
      <p class="muted small">You're playing in the Databricks App. Checks run <b>read-only</b> as you, in this workspace,
      so they see exactly what you can see. No profile needed. Your progress is saved for you automatically.</p>
      <p class="small muted">Mason: ${MASON_LABEL[r.mason] || r.mason}</p>
      <div class="verify-actions"><button id="p-cancel">Close</button></div>${modeHTML()}${RESTART_HTML}`, "settings");
    $("#p-cancel").onclick = closeModal;
    wireRestart(); wireMode();
    return;
  }
  const opts = (sel, acct) => `<option value="">(none)</option>` + r.profiles.filter((p) => p.account === acct || !acct)
    .map((p) => `<option ${p.name === sel ? "selected" : ""}>${esc(p.name)}</option>`).join("");
  showModal(`<h2>⚙️ Settings</h2>
    ${S.demo ? `<p class="result ok">Demo mode: verification uses built-in fixtures, so no profile is needed.</p>` : ""}
    <p class="muted small">Profiles come from <code>~/.databrickscfg</code>. Only names are read. Checks run <b>read-only</b> Databricks CLI commands with the profile you choose.</p>
    <label>Workspace profile<br><select id="p-ws">${opts(S.profile.workspace, false)}</select></label><br><br>
    <label>Account profile (optional)<br><select id="p-acct">${opts(S.profile.account, true)}</select></label>
    <p class="small muted">Mason: ${MASON_LABEL[r.mason] || r.mason}</p>
    <div class="verify-actions"><button class="gold" id="p-save">Save</button><button id="p-cancel">Cancel</button></div>${modeHTML()}${RESTART_HTML}`, "settings");
  $("#p-cancel").onclick = closeModal;
  wireRestart(); wireMode();
  $("#p-save").onclick = async () => {
    const res = await api("/api/profile", { workspace: $("#p-ws").value, account: $("#p-acct").value });
    if (!res.ok) return toast(esc(res.message), "bad");
    toast("Profile saved."); closeModal();
  };
}

// ------------------------------------------------------------------ toasts
function toast(html, kind = "", ms = 4500) {
  const t = document.createElement("div");
  t.className = "toast " + kind; t.innerHTML = html;
  $("#toasts").appendChild(t);
  setTimeout(() => t.remove(), ms);
}

// ------------------------------------------------------------------ chat with Mason
function openChat() { $("#chat").hidden = false; $("#chat-input").focus(); }
$("#btn-chat").onclick = () => { $("#chat").hidden ? openChat() : ($("#chat").hidden = true); };
$("#chat-close").onclick = () => { $("#chat").hidden = true; };
$("#btn-vault").onclick = () => showVault();
$("#btn-settings").onclick = showSettings;
$("#chat-terminal").onclick = async () => {
  if (!S.mason_session_id) return toast("Say something to Mason first to start a session.");
  const cmd = `claude --resume ${S.mason_session_id}`;
  try { await navigator.clipboard.writeText(cmd); toast(`📋 Copied: <code>${esc(cmd)}</code><br><span class="small">Run it from this app's folder to continue with Mason in your terminal.</span>`, "", 7000); }
  catch { toast(`Run: <code>${esc(cmd)}</code>`, "", 9000); }
};
$("#chat-reset").onclick = async () => { await api("/api/chat/reset", {}); S = await api("/api/state"); renderChatLog(); toast("New conversation with Mason."); };

function renderChatLog() {
  const log = $("#chat-log");
  if (!S.chat.length) {
    log.innerHTML = `<div class="msg mason">Greetings, Architect! Ask me anything about the journey, or say <i>"verify my quest"</i> once you've built something.</div>`;
    return;
  }
  log.innerHTML = S.chat.map((m) => `<div class="msg ${m.role === "user" ? "user" : "mason"}">${m.role === "user" ? esc(m.text) : md(m.text)}</div>`).join("");
  log.scrollTop = log.scrollHeight;
}

function addMsg(cls, html) {
  const el = document.createElement("div");
  el.className = "msg " + cls; el.innerHTML = html;
  $("#chat-log").appendChild(el); $("#chat-log").scrollTop = 1e9;
  return el;
}

// Grow the input with its content (up to the CSS max-height), and shrink back after sending.
function fitChatInput() {
  const t = $("#chat-input");
  t.style.height = "auto";
  t.style.height = t.scrollHeight + 2 + "px";
}
$("#chat-input").addEventListener("input", fitChatInput);

$("#chat-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("#chat-form").requestSubmit(); }
});

$("#chat-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const text = $("#chat-input").value.trim();
  if (text) sendChat(text, openQuest);
});

let chatBusy = false;
async function sendChat(text, qid) {
  if (chatBusy) return toast("Mason is still answering…");
  chatBusy = true;
  $("#chat-input").value = "";
  fitChatInput();
  addMsg("user", esc(text));
  const bubble = addMsg("mason", "<i class='muted'>Mason is thinking…</i>");
  $("#chat-status").textContent = "thinking…";
  let acc = "";
  try {
    const r = await fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text, quest: qid }) });
    const reader = r.body.getReader(), dec = new TextDecoder();
    let buf = "", finished = false;
    while (!finished) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf("\n\n")) >= 0) {
        const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
        if (!chunk.startsWith("data: ")) continue;
        const ev = JSON.parse(chunk.slice(6));
        if (ev.type === "delta") { acc += ev.text; bubble.innerHTML = md(acc); }
        else if (ev.type === "tool") {
          const n = (ev.name || "").replace("mcp__brick-city__", "🧱 ");
          const detail = ev.input && ev.input.command ? `: <code>${esc(ev.input.command)}</code>` : "";
          $("#chat-log").insertBefore(Object.assign(document.createElement("div"), { className: "msg tool", innerHTML: `🔧 ${esc(n)}${detail}` }), bubble);
        } else if (ev.type === "error") addMsg("err", esc(ev.text));
        else if (ev.type === "done") {
          // Mason's turn is over: stop waiting even if the connection lingers.
          if (!acc && ev.text) bubble.innerHTML = md(ev.text);
          finished = true;
        }
        $("#chat-log").scrollTop = 1e9;
      }
    }
    if (finished) reader.cancel().catch(() => {});
    if (!acc && bubble.textContent.includes("thinking")) bubble.remove();
  } catch (err) {
    addMsg("err", "Connection to Mason lost: " + esc(err.message));
  } finally {
    chatBusy = false; $("#chat-status").textContent = "Master Builder";
  }
}

// ------------------------------------------------------------------ dev panel (demo mode)
function renderDev() {
  const p = $("#dev-panel");
  if (!S.demo) { p.hidden = true; return; }
  p.hidden = false;
  const collapsed = p.classList.contains("collapsed");
  p.innerHTML = `<h4 id="dev-toggle" style="cursor:pointer">🛠️ Dev controls ${collapsed ? "▸" : "▾"}</h4>
    <div><label><input type="checkbox" id="dv-unlock" ${S.dev.unlock_all ? "checked" : ""}> Unlock all districts</label></div>
    <div><label><input type="checkbox" id="dv-gating" ${S.dev.gating ? "checked" : ""}> Sequential gating</label></div>
    <div>Complete district: <select id="dv-d">${J.districts.map((d) => `<option value="${d.id}">${esc(d.name)}</option>`).join("")}</select><button id="dv-cd">Go</button></div>
    <div>XP: <button data-xp="100">+100</button><button data-xp="500">+500</button><button data-xp="-500">−500</button></div>
    <div>Achievement: <select id="dv-a">${J.achievements.map((a) => `<option value="${a.id}">${a.icon} ${esc(a.name)}</option>`).join("")}</select><button id="dv-ach">Trigger</button></div>
    <div><button id="dv-prologue">Prologue</button><button id="dv-finale">Finale preview</button><button id="dv-reset" style="color:var(--bad)">Reset save</button></div>`;
  const dev = async (a, b) => { await api(`/api/dev/${a}`, b || {}); };
  $("#dev-toggle").onclick = () => { p.classList.toggle("collapsed"); renderDev(); };
  if (collapsed) return;
  $("#dv-unlock").onchange = (e) => dev("unlock_all", { value: e.target.checked });
  $("#dv-gating").onchange = (e) => dev("gating", { value: e.target.checked });
  $("#dv-cd").onclick = () => dev("complete_district", { district: $("#dv-d").value });
  p.querySelectorAll("[data-xp]").forEach((b) => b.onclick = () => dev("xp", { amount: +b.dataset.xp }));
  $("#dv-ach").onclick = () => dev("achievement", { id: $("#dv-a").value });
  $("#dv-prologue").onclick = showPrologue;
  $("#dv-finale").onclick = showFinale;
  $("#dv-reset").onclick = async () => { if (confirm("Reset demo save?")) { await dev("reset"); Object.keys(lastResult).forEach((k) => delete lastResult[k]); Object.keys(quizResult).forEach((k) => delete quizResult[k]); renderChatLog(); } };
}

boot();
