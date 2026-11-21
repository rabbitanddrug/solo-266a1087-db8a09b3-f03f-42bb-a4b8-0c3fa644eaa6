// Headless check of the cross-window undo conflict:
// a stale window must not delete a decision another window wrote later.
// Usage: node tests/ui_undo.js <baseUrl>
const { JSDOM } = require("jsdom");

const base = process.argv[2] || "http://127.0.0.1:5057";
const CSV = `框号,文字,x1,y1,x2,y2
1,白砂糖,10,10,90,40
2,一级,110,10,190,40
3,5.00,210,10,290,40
4,红糖,10,110,90,140
5,跨格,90,10,110,40
6,出界,400,400,450,430
`;

function assert(condition, message) {
  if (!condition) throw new Error("FAIL: " + message);
  console.log("ok - " + message);
}

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function upload() {
  const form = new FormData();
  form.append("file", new Blob([CSV], { type: "text/csv" }), "page.csv");
  const response = await fetch(`${base}/upload`, { method: "POST", body: form, redirect: "manual" });
  return response.headers.get("location").split("/").pop();
}

async function openPage(jobId) {
  const page = await fetch(`${base}/jobs/${jobId}`).then((r) => r.text());
  const dom = new JSDOM(page, {
    url: `${base}/jobs/${jobId}`,
    runScripts: "dangerously",
    resources: "usable",
    pretendToBeVisual: true,
  });
  const { window } = dom;
  window.fetch = (url, options) => fetch(new URL(url, base), options);
  const alerts = [];
  window.alert = (message) => { alerts.push(message); };
  await new Promise((resolve) => window.addEventListener("load", resolve));
  await wait(300);
  return { window, alerts };
}

async function apiState(jobId) {
  return fetch(`${base}/api/jobs/${jobId}`).then((r) => r.json());
}

function click(window, node) {
  node.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
}

async function postDecision(jobId, boxId) {
  const response = await fetch(`${base}/api/jobs/${jobId}/decisions`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ box_id: boxId, kind: "exclude" }),
  });
  assert(response.ok, "exclude decision is accepted");
  return response.json();
}

(async () => {
  const jobId = await upload();
  await fetch(`${base}/api/jobs/${jobId}/lines`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ horizontal: [0, 100, 200], vertical: [0, 100, 200, 300] }),
  });

  const initial = await apiState(jobId);
  const target = initial.boxes.find((box) => box.box_ref === "6");
  assert(target.status === "pending", "box 6 starts pending");

  // Window A writes the first decision; window B then opens the page and sees it.
  const firstData = await postDecision(jobId, target.box_id);
  const firstToken = firstData.boxes
    .find((box) => box.box_id === target.box_id).decision.token;
  assert(firstToken, "the first decision write carries a token");

  const stale = await openPage(jobId);
  const staleDoc = stale.window.document;

  // Window A re-decides with the same content: a newer write, fresh token.
  const secondData = await postDecision(jobId, target.box_id);
  const secondToken = secondData.boxes
    .find((box) => box.box_id === target.box_id).decision.token;
  assert(secondToken && secondToken !== firstToken,
    "re-deciding mints a new token even for identical content");

  // Window B is still on the old page holding the first decision's token.
  const group = staleDoc.querySelector(`g.box[data-box-id="${target.box_id}"]`);
  click(stale.window, group);
  await wait(60);
  const clearButton = staleDoc.getElementById("clear-decision");
  assert(clearButton, "the stale window offers 撤销人工决定 for the decision it saw");
  click(stale.window, clearButton);
  await wait(400);

  let saved = await apiState(jobId);
  let item = saved.boxes.find((box) => box.box_id === target.box_id);
  assert(item.status === "excluded",
    "the stale undo does not delete the newer decision");
  assert(item.decision.token === secondToken,
    "the stored decision is still the newer write");

  const notice = staleDoc.getElementById("app-notice");
  assert(notice && !notice.hidden && notice.textContent.includes("替换"),
    "the stale window shows a conflict notice asking the clerk to verify");
  assert(stale.alerts.length === 0, "the conflict is shown as a page notice, not an alert");

  // The page reconciles to saved data: pending count and download status.
  const pill = staleDoc.getElementById("status-pill");
  assert(pill.textContent.includes("待核"), "the status pill reflects the saved pending count");
  const download = staleDoc.getElementById("download-link");
  assert(download.getAttribute("aria-disabled") === "true" || !download.getAttribute("href"),
    "download stays locked while another box remains pending");

  // After reconciling, the page holds the current token: undo now succeeds.
  const refreshedGroup = staleDoc.querySelector(`g.box[data-box-id="${target.box_id}"]`);
  click(stale.window, refreshedGroup);
  await wait(60);
  const clearAgain = staleDoc.getElementById("clear-decision");
  assert(clearAgain, "the reconciled page still offers undo for the current decision");
  click(stale.window, clearAgain);
  await wait(400);
  saved = await apiState(jobId);
  item = saved.boxes.find((box) => box.box_id === target.box_id);
  assert(item.status === "pending", "undo with the current token succeeds");
  assert(!item.decision, "the decision row is gone");

  // Retrying the same undo after it was applied changes nothing.
  const retry = await fetch(
    `${base}/api/jobs/${jobId}/decisions/${target.box_id}`,
    { method: "DELETE", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: secondToken }) });
  assert(retry.status === 200, "repeating an undone undo is not an error");
  const retryData = await retry.json();
  assert(retryData.notice, "the idempotent retry explains that nothing changed");
  const retryItem = retryData.boxes.find((box) => box.box_id === target.box_id);
  assert(retryItem.status === "pending", "the retry leaves the box pending");

  // An unlabelled undo (no token) is refused outright.
  const noToken = await fetch(
    `${base}/api/jobs/${jobId}/decisions/${target.box_id}`, { method: "DELETE" });
  assert(noToken.status === 400, "an undo without a decision token is rejected");

  console.log("done");
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
