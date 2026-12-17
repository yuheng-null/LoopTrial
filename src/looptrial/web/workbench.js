import { TracePlot, colors, formatNumber, matchEvents } from "./plot.js";
import { tr, lang, localize, switchLanguage } from "./i18n.js";

const $ = id => document.getElementById(id);
const livePlot = new TracePlot($("live-plot"));
const carPlot = new TracePlot($("car-plot"));
let carTraceId = "", carRun = null;
const overlayPlot = new TracePlot($("compare-plot"));
let snap = {};
let appliedSession = null;
let liveSignals = [], liveSelection = new Set();
let liveRows = [];
let overlay = null, overlaySignals = [], overlaySelection = new Set();
let frozenRows = null;
let selectedEvent = null;
let pendingWrite = false, pendingConnect = false, pendingRun = false, pendingStop = false;
let refreshing = false, serviceLost = false, knownRecords = [], latestRun = "", overlayEpoch = 0;
let overlayPending = false;
let recordSignature = "", eventSignature = "", eventContainerSession = null;
let view = "live";
let shot = null, readingImage = false;

const rail = document.querySelector(".rail");
const sheet = $("device-sheet");
const narrow = matchMedia("(max-width: 730px)");
$("connection-badge").addEventListener("click", () => {
  if (narrow.matches) {
    sheet.append(rail);
    sheet.showModal();
    $("close-sheet").focus();
  } else {
    $("device-uri").focus();
    $("device-uri").select();
  }
});
$("close-sheet").addEventListener("click", () => sheet.close());
sheet.addEventListener("close", () => document.querySelector(".workspace").prepend(rail));
narrow.addEventListener("change", () => { if (sheet.open && !narrow.matches) sheet.close(); });
$("mobile-run").addEventListener("click", () => {
  if (snap.active_run) $("stop").click();
  else $("run").click();
});

function node(tag, value, className) {
  const item = document.createElement(tag);
  if (value !== undefined && value !== null) item.textContent = value;
  if (className) item.className = className;
  return item;
}
function option(value, text) { const el = node("option", text); el.value = value; return el; }

function showError(error) {
  const el = $("alert");
  el.firstElementChild.textContent = error.message || String(error);
  el.hidden = false;
}
function clearError() { $("alert").hidden = true; }
$("dismiss").addEventListener("click", clearError);

async function api(operation, params = {}) {
  const response = await fetch("./api/" + operation, {
    method:"POST", headers:{"Content-Type":"application/json","X-LoopTrial":"1"},
    body:JSON.stringify(params), cache:"no-store", credentials:"same-origin"
  });
  let data;
  try { data = await response.json(); }
  catch { throw Error(tr("requestFailed") + " · HTTP " + response.status); }
  if (!response.ok || data?.ok === false) {
    const reason = data?.error || data || {};
    throw Error([reason.code,reason.message || response.statusText || tr("requestFailed")].filter(Boolean).join(" · "));
  }
  return data;
}

function stamp(raw) {
  if (raw === null || raw === undefined || raw === "") return "—";
  const date = new Date(typeof raw === "number" && raw < 1e12 ? raw*1000 : raw);
  if (!Number.isFinite(date.getTime())) return String(raw);
  return date.toLocaleTimeString(lang()==="zh"?"zh-CN":"en-GB", {hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false});
}
function displayNumber(value, digits = 6) { return Number.isFinite(value) ? formatNumber(value,digits) : "—"; }

async function scan() {
  const devices = await api("devices");
  const candidates = [...(devices.simulated || []), ...(devices.serial_candidates || []), ...(devices.car_candidates || [])];
  if (devices.ble) candidates.push(String(devices.ble).split(" ")[0]);
  if (Array.isArray(devices.race)) candidates.push(...devices.race);
  if (typeof devices.race === "string") candidates.push(devices.race);
  $("devices").replaceChildren(...[...new Set(candidates)].map(uri=>{
    const button=node("button",uri); button.type="button";
    button.addEventListener("click",()=>{ $("device-uri").value=uri; closePicker(); syncControls(); $("connect").focus(); });
    return button;
  }));
}

function closePicker() { $("devices").hidden=true; $("choose-device").setAttribute("aria-expanded","false"); }
$("choose-device").addEventListener("click",()=>{
  const open=$("devices").hidden; $("devices").hidden=!open; $("choose-device").setAttribute("aria-expanded",String(open));
  if(open) $("devices").querySelector("button")?.focus();
});
document.addEventListener("click",event=>{if(!event.target.closest(".endpoint"))closePicker();});
document.addEventListener("keydown",event=>{if(event.key==="Escape"&&!$("devices").hidden){closePicker();$("choose-device").focus();}});
function liveSchema(){return snap.info?.telemetry?.signals || snap.info?.signals || {};}
function deriveSignals(schema, rows) {
  const metadata = new Set(["seq", "t", "host_t", "host_time", "received_at", "received_ns", "received", "device_ms"]);
  const keys = Object.keys(schema);
  return (keys.length ? keys : Object.keys(rows.at(-1) || {})).filter(k=> !metadata.has(k));
}
function initialSelection(keys) {
  if (keys.includes("actual_l") && keys.includes("actual_r")) return new Set(["target_l","actual_l","target_r","actual_r"]);
  if (keys.includes("raw") && keys.includes("filtered")) return new Set(["raw","filtered"]);
  return new Set(keys.slice(0, Math.min(3, keys.length)));
}
function renderChips(target, keys, selected, schema, redraw) {
  const fragment = document.createDocumentFragment();
  for (const [i, key] of keys.entries()) {
    const unit = schema[key]?.unit;
    const button = node("button", key + (unit ? " · "+unit : ""), "signal-chip");
    button.type = "button";
    button.title = schema[key]?.description || key;
    button.style.setProperty("--chip-color",colors[i % colors.length]);
    if (target.id === "signals") {
      button.dataset.signal = key;
      button.append(node("span","—","signal-value"));
    }
    button.setAttribute("aria-pressed",String(selected.has(key)));
    button.addEventListener("click",()=> {
      if (selected.has(key)) selected.delete(key);
      else selected.add(key);
      button.setAttribute("aria-pressed",String(selected.has(key)));
      redraw();
    });
    fragment.append(button);
  }
  target.replaceChildren(fragment);
}

function drawLive() {
  const schema = liveSchema();
  const rows = frozenRows || liveRows;
  const last = rows.at(-1);
  for (const button of $("signals").children) {
    button.lastElementChild.textContent = displayNumber(last?.[button.dataset.signal], 4);
  }
  const msg = !snap.uri ? "disconnectedPlot" : liveSignals.length && !liveSelection.size ? "chooseSignals" :
        snap.state === "unknown" || serviceLost ? "unknown" : snap.uri.startsWith("race://") ? "racePreview" :
        !snap.uri.startsWith("sim://") && !snap.info?.telemetry ? "noPreview" : "waiting";
  const markers = matchEvents(snap.events || [],rows,selectedEvent);
  $("alignment").hidden = !markers.length;
  livePlot.set({tracks:[rows], markers, signalNames:liveSignals, schema, selection:liveSelection,
    labels:[""], windowSeconds:Number($("window").value), emptyMessage:tr(msg), timeLabel:tr("measured")});
}
function drawOverlay() {
  overlayPlot.set({tracks:overlay?.tracks || [], signalNames:overlaySignals, schema:overlay?.schema || {},
    selection:overlaySelection, labels:[tr("baseline"),tr("candidate")], windowSeconds:0,
    emptyMessage:tr(overlay && !overlaySelection.size ? "chooseSignals" : "noOverlay"), timeLabel:tr("relative")});
}

function makeField(key, spec, value, prefix, includeEffective) {
  const wrapper = node("div",null,"form-field");
  const head = node("div",null,"field-head");
  const label = node("label", key);
  const input = document.createElement("input");
  input.type = "number";
  input.name = key;
  input.id = prefix + "-" + key;
  label.htmlFor = input.id;
  input.required = true;
  input.step = ["integer","int"].includes(spec.type) ? "1":"any";
  if (Number.isFinite(spec.min)) input.min = spec.min;
  if (Number.isFinite(spec.max)) input.max = spec.max;
  if (Number.isFinite(value)) input.value = value;
  input.title = spec.description || key;
  head.append(label);
  const line = node("div",null,"value-line");
  line.append(input);
  if (spec.unit) line.append(node("span",spec.unit));
  if (includeEffective) {
    const actual = node("small");
    actual.className = "actual";
    head.append(actual);
    input.dataset.dirty = "false";
    input.addEventListener("input",()=>{
      input.dataset.dirty = String(input.valueAsNumber !== snap.values?.[key]);
      syncControls();
    });
  }
  wrapper.append(head,line);
  return wrapper;
}
function buildParameters() {
  const values = snap.values || snap.last_confirmed?.values || {};
  const entries = Object.entries(snap.info?.parameters || {});
  $("params").replaceChildren(...entries.map(([key,spec])=>makeField(key,spec,values[key],"param",true)));
  $("params-empty").textContent = entries.length ? "" : tr(snap.uri ? "readOnly":"noParams");
  $("params-empty").hidden = entries.length > 0;
  $("apply").hidden = !entries.length;
}
function buildActions() {
  const select = $("action");
  const prior = select.value;
  const actions = Object.keys(snap.info?.actions || {});
  select.replaceChildren(...(actions.length ? actions.map(a=>option(a,a)) : [option("",tr("noAction"))]));
  if (actions.includes(prior)) select.value = prior;
  buildConditions();
}
function buildConditions() {
  const action = snap.info?.actions?.[$("action").value];
  $("action").title = action?.description || "";
  const entries = Object.entries(action?.conditions || {});
  $("fields").replaceChildren(...entries.map(([key,spec])=>makeField(key,spec,spec.default,"condition",false)));
  $("conditions").hidden = !entries.length;
}

function updateCar(verified) {
  const info = snap.info, panel = $("car-panel");
  panel.hidden = info?.id !== "carcheck" || !verified;
  if (panel.hidden) { $("car-run").hidden = true; return; }
  if (carRun) {
    const m = carRun.metrics;
    $("car-run").hidden = false;
    $("car-stop-reason").textContent = info.codes.stop[m.stop_code].toUpperCase();
    $("car-stop-reason").classList.toggle("fault",!!m.fault);
    $("car-result").textContent = [tr("carDuration")+" "+displayNumber(m.duration_s,3)+" s",
      "speed "+carRun.parameters.speed, "P95 "+(m.guidance_samples ? displayNumber(m.error_p95,2)+" px" : "—"),
      "MAE L/R "+displayNumber(m.mae_l,2)+" / "+displayNumber(m.mae_r,2), "PWM "+m.pwm_peak+"‰",
      "#"+carRun.id.slice(0,8)].join(" · ");
  }
  const row = info.status, cfg = info.panel;
  const unlocked = verified && info.writable;
  $("car-model").textContent = info.sensor;
  $("car-lock").textContent = tr(info.radio_authenticated ? (unlocked ? "radioReady" : "radioLocked") : info.radio_port ? "radioView" : unlocked ? "usbReady" : "usbLocked");
  $("car-lock").classList.toggle("enabled", !!unlocked);
  const state = [info.codes.mode[row.mode],info.codes.road[row.road],row.stop ? info.codes.stop[row.stop] : ""];
  const segments = [state.filter(Boolean).join(" / ").toUpperCase(),tr("carError")+" "+row.error+" px",
    tr("carQuality")+" "+row.quality+"%",tr("carWidth")+" "+cfg.near+" / "+cfg.far,
    tr("carPWM")+" "+cfg.pwm_cap+"‰",row.imu ? "IMU" : "IMU —"];
  $("car-readout").textContent = segments.join("   ·   ");
  const d = info.diagnostics;
  if (info.trial) {
    const train = info.trial;
    $("car-diag").textContent = [tr("btSupervised"), tr("btLaps")+" "+train.laps,
      tr("btGates")+" "+train.gates, tr("setSpeed")+" "+Math.round(10000*train.speed/cfg.counts_per_m)+" mm/s"].join(" · ");
    $("car-diag").classList.toggle("warning",row.age>=80);
    $("car-current").disabled = $("car-stop").disabled = true;
    return;
  }
  const scale = cfg.counts_per_m ? cfg.counts_per_m+" /m · "+tr("setSpeed")+" "+
    Math.round(10000*snap.values.speed/cfg.counts_per_m)+" mm/s" : tr("scaleHint");
  $("car-diag").textContent = [tr("wheels")+" L"+(row.verified&1?"✓":"–")+" R"+(row.verified&2?"✓":"–"),
    tr("ticks")+" "+d.left_counts+" / "+d.right_counts, scale, d.fps+" fps", d.vision_us+" µs",
    tr("carThreshold")+" "+d.threshold, tr("carFaults")+" "+d.camera_errors].join(" · ");
  $("car-diag").classList.toggle("warning",row.age>=100 || !!d.camera_errors);
  $("car-current").disabled = $("car-stop").disabled = !verified || readingImage || !!snap.active_run || ![0,5].includes(row.mode);
  $("car-save").hidden = $("car-shot").hidden = !shot;
  if (shot) {
    $("car-caption").textContent = [tr(shot.stopped?"readStop":"readView")+" #"+shot.token,
      info.codes.road[shot.output.road].toUpperCase(), tr("carError")+" "+shot.output.error+" px",
      tr("carThreshold")+" "+shot.output.threshold, tr("scanHint")].join(" · ");
  }
}

async function loadCarTrace() {
  if (snap.info?.id!=="carcheck" || !snap.connected) return;
  const session=appliedSession;
  const event=(snap.events || []).slice().reverse().find(e=>e.kind==="connected" ||
    (e.kind==="run_completed" && e.details.action==="last_run"));
  if (event?.kind!=="run_completed" || event.details.id===carTraceId || snap.active_run) return;
  const runId=event.details.id;
  carTraceId=runId;
  try {
    const run=await api("get_run",{run_id:runId});
    if (run.status!=="completed") { if (carTraceId===runId) carTraceId=""; return; }
    if (run.instance!==snap.info?.instance) return;
    const trace=await api("plot_trace",{run_id:runId});
    if (session!==appliedSession || runId!==carTraceId) return;
    carRun=run;
    syncControls();
    const keys=deriveSignals(trace.signals,trace.rows), selected=initialSelection(keys);
    const redraw=()=>carPlot.set({tracks:[trace.rows], signalNames:keys, schema:trace.signals,
      selection:selected, labels:[""], windowSeconds:0, emptyMessage:tr("chooseSignals"), timeLabel:tr("relative")});
    renderChips($("car-signals"),keys,selected,trace.signals,redraw);
    redraw();
  } catch (error) {
    if (carTraceId===runId) carTraceId="";
    showError(error);
  }
}

async function getCarImage(stopped) {
  const session = appliedSession, button = $(stopped ? "car-stop":"car-current");
  clearError(); readingImage = true; syncControls();
  button.textContent = tr("carWait");
  try {
    const data = await api("car_image",{uri:snap.uri,stopped});
    if (session !== appliedSession) return;
    for (const id of ["car-preview","car-mask"]) {
      const canvas = $(id), ctx = canvas.getContext("2d");
      canvas.width = data.width; canvas.height = data.height*data.row_stride;
      const pixels = ctx.createImageData(canvas.width,canvas.height);
      for(let y=0; y<canvas.height; ++y) for(let x=0; x<canvas.width; ++x) {
        const offset = (Math.floor(y/data.row_stride)*canvas.width+x)*2;
        const gray = parseInt(data.intensity_hex.slice(offset,offset+2),16);
        const onRoad = (gray>=data.output.threshold) !== (data.panel.course===2);
        const v = id==="car-preview" ? gray : onRoad ? 255 : 0;
        pixels.data.set([v,v,v,255],(y*canvas.width+x)*4);
      }
      ctx.putImageData(pixels,0,0);
      if (id === "car-preview") {
        data.markers.forEach((points, i) => points.forEach((x, channel) => {
          if (x < 0) return;
          const y = 108 - 4*i;
          ctx.fillStyle = ["#ed3030","#00b855","#ffd000"][channel];
          ctx.fillRect(x-1,y,3,1);
          ctx.fillRect(x,y-1,1,3);
        }));
      }
    }
    shot = data;
  } catch(error) {showError(error);}
  finally {readingImage = false; button.textContent = tr(button.dataset.i); syncControls();}
}
$("car-current").addEventListener("click",()=>getCarImage(false));
$("car-stop").addEventListener("click",()=>getCarImage(true));
$("car-save").addEventListener("click",()=>{
  if (!shot) return;
  const link = node("a"), blob = new Blob([JSON.stringify(shot)],{type:"application/json"});
  link.download = "carcheck-"+(shot.stopped?"stop-":"live-")+shot.token+".json";
  link.href = URL.createObjectURL(blob); link.click();
  setTimeout(()=>URL.revokeObjectURL(link.href),30000);
});

function syncControls() {
  const connected = !!snap.connected && !serviceLost;
  const verified = connected && snap.state === "verified";
  const isCar = snap.info?.id === "carcheck";
  updateCar(verified);
  const values = snap.values || snap.last_confirmed?.values || {};
  let changed = false, dirty = false;
  for (const input of $("params").querySelectorAll("input")) {
    const value = values[input.name];
    if (input.dataset.dirty !== "true" && Number.isFinite(value)) input.value = value;
    if (input.dataset.dirty === "true" && Number.isFinite(input.valueAsNumber) && input.valueAsNumber !== value) changed = true;
    dirty ||= input.dataset.dirty === "true";
    input.disabled = pendingWrite || !verified;
    input.closest(".form-field").querySelector(".actual").textContent =
      tr(verified ? "value":"stale") + " " + displayNumber(value);
  }
  $("params-state").textContent = snap.uri ? tr(verified ? "verified" : "unknown") : "";
  $("confirmed-at").textContent = snap.last_confirmed?.time ? tr("lastConfirmed")+" · "+stamp(snap.last_confirmed.time) : "";
  $("apply").disabled = !verified || pendingWrite || !changed || (isCar && (!snap.info.writable || !!snap.active_run || readingImage));
  $("undo").hidden = !dirty;
  $("undo").disabled = pendingWrite;
  $("action").disabled = !verified || !Object.keys(snap.info?.actions || {}).length;
  $("run").disabled = $("action").disabled || pendingRun || !!snap.active_run || readingImage;
  $("run").lastElementChild.textContent = tr(isCar ? "carRun" : "run");
  $("stop").lastElementChild.textContent = tr(isCar ? "carCancel" : "stop");
  $("stop").disabled = !snap.active_run || pendingStop || serviceLost;
  $("mobile-action").textContent = snap.active_run ? tr("running") : $("action").value || tr("experiment");
  $("mobile-device").textContent = snap.uri || tr("noDevice");
  $("mobile-run").textContent = tr(snap.active_run ? pendingStop ? "stopping" : isCar ? "carCancel" : "stop" : isCar ? "carRun" : "run");
  $("mobile-run").disabled = snap.active_run ? $("stop").disabled : $("run").disabled;
  $("mobile-run").classList.toggle("stoppable", !!snap.active_run);
  $("stop").classList.toggle("stoppable", !!snap.active_run);
  const selectedConnected = connected && $("device-uri").value.trim() === snap.uri;
  $("connect").disabled = pendingConnect || selectedConnected;
  $("connect").textContent = tr(pendingConnect ? "connecting" : selectedConnected ? "online" : snap.uri && !connected ? "reconnect":"connect");
  $("disconnect").hidden = !snap.uri;
  $("disconnect").disabled = pendingConnect || serviceLost;
  $("freeze").textContent = tr(frozenRows ? "resume" : "freeze");
  $("freeze").disabled = !(snap.stream?.length || frozenRows);
  $("active-run").textContent = snap.active_run ? tr(pendingStop ? "stopping":"running") + " · " + snap.active_run :
    latestRun ? tr("runId")+" · "+latestRun : "";
  const badge = $("connection-badge");
  const warn = serviceLost || !!snap.uri && !verified;
  const plot = $("live-panel");
  const hasStream = !!snap.stream?.length;
  const trialPreview = snap.uri?.startsWith("race://");
  const state = warn ? "unknown" : frozenRows ? "frozen" : !hasStream ? "idle" :
    trialPreview && !snap.active_run ? "captured" : "live";
  plot.dataset.state = state;
  $("plot-state").textContent = tr(state);
  $("plot-state").hidden = state === "idle";
  $("freeze").setAttribute("aria-pressed", String(!!frozenRows));
  $("params-state").dataset.verified = String(verified);
  $("apply").classList.toggle("has-changes", changed && verified);
  badge.className = "badge" + (warn ? " warn" : verified ? " on" : "");
  badge.lastElementChild.textContent = tr(serviceLost ? "serviceLost" : warn ? "unknown" : verified ? "online" : "connect");
  badge.setAttribute("aria-label", tr("deviceControls") + " · " + badge.lastElementChild.textContent);
  document.body.classList.toggle("connected",connected);
}
function displayStats() {
  const stats = snap.stats || {};
  for (const [id,key,unit] of [["sample-rate","sample_hz","Hz"],["update-rate","update_hz","Hz"],["missing","missing",""],["sample-age","age_s","s"]]) {
    const measured = key === "update_hz" ? stats.updates >= 2 : key === "sample_hz" ? stats.samples >= 2 : stats.samples > 0;
    const value = measured ? stats[key] : null;
    const el = $(id);
    el.textContent = !serviceLost && Number.isFinite(value) ? formatNumber(value) : "—";
    if (!serviceLost && Number.isFinite(value) && unit) el.append(node("small",unit));
  }
}

function eventName(kind) {
  const translations = {
    sent:["Command sent","命令已发送"], write_sent:["Parameter write sent","参数指令已发送"], applied:["Device applied","设备已生效"],
    write_applied:["Device applied parameters","设备参数已生效"], verified:["Readback confirmed","独立回读已确认"],
    write_verified:["Parameter readback confirmed","参数回读已确认"], connected:["Device connected","已连接设备"],
    disconnected:["Device disconnected","设备已断开"], unknown:["Device state unknown","设备状态未知"],
    readback_changed:["Device readback changed","设备回读值已变化"],
    restored:["Previous settings restored","原配置已恢复"], run_started:["Trial started","实验已开始"], run_completed:["Trial completed","实验完成"],
    run_cancelled:["Trial cancelled","实验已取消"], run_failed:["Trial failed","实验失败"],
    cancel_requested:["Cancellation requested","已请求取消"], reconnected:["Device reconnected","设备已重连"]
  };
  return translations[kind]?.[lang()==="zh"?1:0] || String(kind || "?").replaceAll("_"," ");
}
function renderTimeline(force = false) {
  const events = snap.events || [];
  const signature = JSON.stringify([events.length,events.at(-1),events[0],lang()]);
  if (!force && signature === eventSignature && eventContainerSession === snap.session_id) return;
  const open = new Set(eventContainerSession === snap.session_id ?
    [...$("events").querySelectorAll("details[open]")].map(el=>el.dataset.seq) : []);
  eventContainerSession = snap.session_id;
  eventSignature = signature;
  const filter = $("actor-filter");
  const source = filter.value;
  const actors = new Set(events.map(event => event.actor || "system"));
  if (source) actors.add(source);
  const label = actor => actor === "human" ? tr("human") : ["cli","mcp"].includes(actor) ? actor.toUpperCase() : actor;
  filter.replaceChildren(option("",tr("allSources")),...[...actors].sort().map(a=>option(a,label(a))));
  filter.value = source;
  const ordered = events.filter(e=>!source || (e.actor || "system") === source).sort((a,b)=>b.seq-a.seq);
  const fragment = document.createDocumentFragment();
  for (const event of ordered.slice(0,100)) {
    const li=node("li"), details=node("details"), summary=node("summary");
    details.dataset.seq = String(event.seq);
    details.open = open.has(String(event.seq));
    const actor = String(event.actor || "system");
    const extra = event.details || {};
    const values = extra.values || extra.verified || extra.requested;
    const context = values && typeof values==="object" ?
      Object.entries(values).slice(0,4).map(([k,v])=>k+"="+v).join(" · ") :
      (extra.run_id || extra.id || extra.message || "");
    const title = node("span",null,"event-text");
    title.append(node("span","#"+event.seq,"event-id"),document.createTextNode(eventName(event.kind)+(context ? " · "+String(context) : "")));
    const actorLabel = node("span",label(actor),"actor");
    actorLabel.dataset.actor = actor;
    li.dataset.kind = event.kind;
    summary.append(node("time",stamp(event.time)),actorLabel,title);
    summary.addEventListener("click",()=>{selectedEvent = details.open ? null : String(event.seq); drawLive();});
    details.append(summary,node("pre",JSON.stringify(event,null,2)));
    li.append(details); fragment.append(li);
  }
  $("events").replaceChildren(fragment);
  $("event-count").textContent = events.length ? ordered.length+" "+tr(ordered.length===1?"event":"events") : "";
  $("events-empty").textContent = tr(source ? "noMatchingEvents" : "noEvents");
  $("events-empty").hidden = !!ordered.length;
}
$("actor-filter").addEventListener("change", () => renderTimeline(true));
function applySnapshot(data,force = false) {
  const prev = snap, token = (data.session_id||"") + "|" + (data.uri||"") + "|" + (data.info?.id||"");
  const same = appliedSession === token;
  snap = data;
  if (!same) {
    appliedSession = token;
    shot = null;
    carTraceId = ""; carRun = null;
    $("car-run").hidden = true;
    liveRows = []; frozenRows = null; latestRun = ""; selectedEvent=null; eventSignature="";
    if (snap.uri) $("device-uri").value = snap.uri;
  }
  // Snapshots overlap. Keep the selected instrument's history for the longest
  // display window, independently of the server's shorter transport buffer.
  const lastSeq = liveRows.at(-1)?.seq ?? -1;
  const fresh = (snap.stream || []).filter(row => row.seq > lastSeq);
  if (fresh.length) {
    const cutoff = fresh.at(-1).t - 60;
    liveRows = liveRows.concat(fresh).filter(row => row.t >= cutoff);
  }
  const signals = deriveSignals(liveSchema(), snap.stream || []);
  if (!same || JSON.stringify(signals) !== JSON.stringify(liveSignals)) {
    liveSignals = signals;
    liveSelection = initialSelection(signals);
    renderChips($("signals"),liveSignals,liveSelection,liveSchema(),drawLive);
  }
  if (!same) {
    buildParameters(); buildActions();
    $("device-detail").textContent = [snap.info?.source,snap.info?.version].filter(Boolean).join("  /  ");
    $("device-detail").hidden = !snap.info;
  } else if (force) {
    $("params-empty").textContent = tr(snap.uri ? "readOnly" : "noParams");
    if (!$("action").value) $("action").selectedOptions[0].textContent = tr("noAction");
  }
  if (prev.active_run && !snap.active_run && same) { latestRun = prev.active_run; if (view==="compare") refreshRuns().catch(showError); }
  $("device-caption").textContent = snap.uri || tr("noDevice");
  syncControls(); displayStats(); renderTimeline(force); drawLive(); loadCarTrace();
}
async function refresh() {
  if (refreshing || pendingConnect) return;
  refreshing = true;
  try {
    const current = appliedSession;
    const data = await api("snapshot");
    if (!pendingConnect && current === appliedSession) {
      serviceLost = false;
      applySnapshot(data);
      if (data.error && data.error!==refresh.lastError) showError(Error(String(data.error)));
      refresh.lastError = data.error;
    }
  } catch {
    serviceLost = true; syncControls(); displayStats(); drawLive();
  } finally { refreshing = false; }
}

$("connect-form").addEventListener("submit",async event=>{
  event.preventDefault(); clearError();
  const uri=$("device-uri").value.trim();
  if (!uri || pendingConnect) return;
  pendingConnect=true; syncControls();
  try { applySnapshot(await api("connect",{uri})); serviceLost=false; }
  catch(error) { showError(error); }
  finally { pendingConnect=false; syncControls(); await refresh(); }
});
$("disconnect").addEventListener("click",async()=>{
  clearError(); pendingConnect=true; syncControls();
  try { applySnapshot(await api("disconnect")); }
  catch(error) {showError(error);}
  finally {pendingConnect=false; syncControls(); await refresh();}
});
$("scan").addEventListener("click",()=>scan().catch(showError));
$("device-uri").addEventListener("input",syncControls);
$("action").addEventListener("change",()=>{ buildConditions(); syncControls(); });
$("undo").addEventListener("click",()=>{
  for (const field of $("params").querySelectorAll("input")) field.dataset.dirty = "false";
  syncControls();
});
$("param-form").addEventListener("submit",async event=>{
  event.preventDefault(); clearError();
  const values = {};
  for(const input of $("params").querySelectorAll("input")) {
    if (input.dataset.dirty==="true" && Number.isFinite(input.valueAsNumber) && input.valueAsNumber!==snap.values?.[input.name]) values[input.name]=input.valueAsNumber;
  }
  if (!Object.keys(values).length) return;
  pendingWrite=true; syncControls();
  try {
    await api("apply_parameters",{uri:snap.uri,values});
    for(const input of $("params").querySelectorAll("input")) input.dataset.dirty="false";
    applySnapshot(await api("snapshot"));
  } catch(error) {showError(error);}
  finally {pendingWrite=false; syncControls();}
});
$("run-form").addEventListener("submit",async event=>{
  event.preventDefault(); clearError();
  const conditions={};
  for(const input of $("fields").querySelectorAll("input")) if(Number.isFinite(input.valueAsNumber)) conditions[input.name]=input.valueAsNumber;
  pendingRun=true; syncControls();
  try {
    const result=await api("run_experiment",{uri:snap.uri,action:$("action").value,conditions,background:true});
    latestRun=result.id; applySnapshot(await api("snapshot"));
    if(view==="compare") await refreshRuns();
  } catch(error) {showError(error);}
  finally {pendingRun=false; syncControls();}
});
$("stop").addEventListener("click",async()=>{
  const id=snap.active_run;
  if(!id) return;
  clearError(); pendingStop=true; syncControls();
  try {await api("cancel_run",{run_id:id}); applySnapshot(await api("snapshot"));}
  catch(error) {showError(error);}
  finally {pendingStop=false; syncControls();}
});
$("window").addEventListener("change",drawLive);
$("freeze").addEventListener("click",()=>{
  frozenRows = frozenRows ? null : liveRows.slice();
  syncControls(); drawLive();
});

async function refreshRuns(force=false) {
  const runs=await api("list_runs",{limit:80});
  knownRecords = runs.filter(run=>run.status==="completed");
  const signature=JSON.stringify(knownRecords.map(r=>r.id));
  if(!force && signature===recordSignature) return;
  recordSignature=signature;
  const previous=[$("baseline").value,$("candidate").value];
  for(const [index,id] of ["baseline","candidate"].entries()) {
    const select=$(id);
    select.replaceChildren(option("",tr(knownRecords.length?"chooseRun":"incomplete")),...knownRecords.map(r=>{
      const label=[r.id.slice(0,8),r.source,r.action].filter(Boolean).join(" · ");
      const o=option(r.id,label); o.title=r.id; return o;
    }));
    if(knownRecords.some(r=>r.id===previous[index])) select.value=previous[index];
    else if(knownRecords.length>=2) select.value=knownRecords[index===0?1:0].id;
  }
  if(previous[0]!==$("baseline").value || previous[1]!==$("candidate").value) resetOverlay();
  $("compare-button").disabled=overlayPending || knownRecords.length<2;
  if(knownRecords.length<2) $("compare-note").textContent=tr("emptyRuns");
  else if(!overlay) $("compare-note").textContent="";
}
function resetOverlay() {
  overlayEpoch++;
  overlayPending=false;
  $("compare-button").disabled=knownRecords.length<2;
  overlay=null; overlaySignals=[]; overlaySelection=new Set();
  $("overlay-signals").replaceChildren();
  $("metrics-block").hidden=true; $("overlay-legend").hidden=true;
  $("overlay-count").textContent=""; $("compare-note").textContent="";
  drawOverlay();
}
function showOverlay() {
  if(!overlay){drawOverlay();return;}
  renderChips($("overlay-signals"),overlaySignals,overlaySelection,overlay.schema,drawOverlay);
  $("overlay-legend").hidden=false; $("metrics-block").hidden=false;
  const counts = overlay.counts.map((total,i) => overlay.tracks[i].length === total ? String(total) : overlay.tracks[i].length+" / "+total);
  $("overlay-count").textContent=tr("baseline")+" "+counts[0]+" · "+tr("candidate")+" "+counts[1]+" "+tr("points");
  const [a,b]=overlay.records;
  const changed = Object.entries(overlay.comparison.changed_parameters || {});
  const [firstWrite,secondWrite] = overlay.comparison.last_parameter_writes || [];
  const changes = changed.length ? tr("changedParams")+" · "+changed.map(([key,pair])=>key+" "+pair.join(" → ")).join(" · ") : tr("sameParams");
  const origin = (label,write)=>write ? " · "+tr(label)+" "+(write.actor==="human"?tr("human"):write.actor)+" "+stamp(write.time) : "";
  $("changed-params").textContent = changes + origin("baseline",firstWrite) + origin("candidate",secondWrite);
  const body=$("metrics"); body.replaceChildren();
  const {delta, unavailable_delta = {}} = overlay.comparison;
  for(const key of [...Object.keys(delta), ...Object.keys(unavailable_delta)]){
    const row=node("tr"), unit=overlay.comparison.metric_units?.[key] || b.metric_units?.[key] || a.metric_units?.[key] || "";
    const missing = unavailable_delta[key];
    const first = missing?.first_observed === false ? tr("eventNotObserved") : displayNumber(a.metrics[key]);
    const second = missing?.second_observed === false ? tr("eventNotObserved") : displayNumber(b.metrics[key]);
    const difference = missing ? tr("noExactDelta") : (delta[key]>0?"+":"")+displayNumber(delta[key]);
    row.append(node("td",key+(unit?" ("+unit+")":"")),node("td",first),node("td",second),node("td",difference));
    body.append(row);
  }
  drawOverlay();
}
for(const id of ["baseline","candidate"]) $(id).addEventListener("change",resetOverlay);
$("compare-form").addEventListener("submit",async event=>{
  event.preventDefault(); resetOverlay(); clearError();
  const first=$("baseline").value, second=$("candidate").value;
  if(first===second){$("compare-note").textContent=tr("different");return;}
  const epoch=overlayEpoch;
  overlayPending=true;
  $("compare-button").disabled=true;
  try {
    const comparison=await api("compare",{first,second});
    const [ta,tb,a,b]=await Promise.all([
      api("plot_trace",{run_id:first}),api("plot_trace",{run_id:second}),api("get_run",{run_id:first}),api("get_run",{run_id:second})]);
    if(epoch!==overlayEpoch) return;
    const schema=ta.signals && !Array.isArray(ta.signals) ? ta.signals : a.signals || {};
    overlay={tracks:[ta.rows,tb.rows],schema,comparison,records:[a,b],counts:[ta.total,tb.total]};
    const keys=deriveSignals(schema,ta.rows);
    overlaySignals=keys.filter(k=>ta.rows.some(r=>Number.isFinite(r[k]))&&tb.rows.some(r=>Number.isFinite(r[k])));
    overlaySelection=initialSelection(overlaySignals);
    showOverlay();
  } catch(error) { if(epoch===overlayEpoch) $("compare-note").textContent=error.message; }
  finally {
    if(epoch===overlayEpoch){
      overlayPending=false;
      $("compare-button").disabled=knownRecords.length<2;
    }
  }
});
$("refresh-runs").addEventListener("click",()=>refreshRuns(true).catch(showError));

function navigate() {
  view=location.hash==="#compare"?"compare":"live";
  for(const key of ["live","compare"]) {
    $(key+"-panel").hidden=key!==view;
    if(key===view) $(key+"-tab").setAttribute("aria-current","page"); else $(key+"-tab").removeAttribute("aria-current");
  }
  if(view==="compare"){refreshRuns().catch(showError);drawOverlay();}
  else drawLive();
}
$("language").addEventListener("click",()=>{
  switchLanguage(); localize();
  applySnapshot(snap,true); showOverlay();
  if(view==="compare") refreshRuns(true).catch(showError);
});
window.addEventListener("hashchange",navigate);
localize(); applySnapshot({}); navigate();
scan().catch(showError); refresh();
setInterval(refresh,450);
setInterval(()=>{if(view==="compare" && !document.hidden)refreshRuns().catch(showError);},4000);
