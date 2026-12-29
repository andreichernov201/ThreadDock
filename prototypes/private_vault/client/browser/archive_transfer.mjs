import { catalogs } from "../archive_texts.js";
import { postVaultJSON, VaultHTTPError } from "../vault_http.mjs";

const prefix = "/api/private-vault/v2/history-transfer/";
const protocol = "threaddock.private-vault.history-transfer.v1";
const action = "copy-history-with-previous-retention";
const states = new Set(["none", "pending", "queued", "working", "blocked", "transferred"]);
const running = (state) => state === "queued" || state === "working";
const maxPolls = 12;

function checkedStatus(value) {
  if (
    !states.has(value?.status) ||
    (Object.hasOwn(value, "can_start") && typeof value.can_start !== "boolean")
  ) {
    throw new Error("Invalid history-transfer status");
  }
  return value;
}

export function mountHistoryTransfer(root, { locale, accessLost, changed }) {
  const title = document.createElement("h2");
  const description = document.createElement("p");
  description.setAttribute("role", "status");
  const start = document.createElement("button");
  const check = document.createElement("button");
  for (const [control, style] of [[start, "primary"], [check, "subtle"]]) {
    control.type = "button";
    control.className = "button " + style;
  }
  root.replaceChildren(title, description, start, check);
  let live, pending, timeout, state = "none", allowed = false, polls = 0, failed = false;

  function render() {
    const copy = catalogs[locale()];
    root.dataset.state = state;
    root.hidden = !live || (state === "none" || state === "transferred") && !failed;
    if (root.hidden) {
      title.textContent = description.textContent = "";
      return;
    }
    title.textContent = copy.VAULT_TRANSFER_TITLE;
    description.textContent = failed
      ? copy.VAULT_TRANSFER_UNAVAILABLE
      : copy["VAULT_TRANSFER_" + state.toUpperCase()];
    start.textContent = state === "blocked" ? copy.RETRY : copy.VAULT_TRANSFER_START;
    start.hidden = !allowed || failed || !["pending", "blocked"].includes(state);
    check.textContent = copy.VAULT_TRANSFER_CHECK;
    check.hidden = !failed && (!running(state) || polls < maxPolls);
    start.disabled = check.disabled = Boolean(pending);
  }

  function cancel() {
    clearTimeout(timeout);
    live?.abort.abort();
    live = pending = undefined;
    state = "none";
    allowed = failed = false;
    polls = 0;
    render();
  }

  async function request(isStart = false) {
    if (!live || pending || isStart && (!allowed || !["pending", "blocked"].includes(state))) return;
    clearTimeout(timeout);
    const current = live;
    pending = current;
    failed = false;
    render();
    let reload = false;
    try {
      const session = current.session;
      const data = { protocol, init_data: session.init_data, ...(isStart && { action }) };
      const next = checkedStatus(await postVaultJSON(prefix + (isStart ? "start" : "status"), {
        session,
        data,
        signal: AbortSignal.any([current.abort.signal, AbortSignal.timeout(3500)]),
        maxBytes: 512,
      }));
      if (live !== current) return;
      reload = next.status === "transferred" && state !== "none" && state !== "transferred";
      state = next.status;
      allowed = next.can_start === true;
    } catch (error) {
      if (live !== current) return;
      if (error instanceof VaultHTTPError && [401, 423].includes(error.status)) return accessLost();
      // A server without the transfer feature is not an empty archive.
      if (!(error instanceof VaultHTTPError && error.status === 404 && state === "none")) failed = true;
    } finally {
      if (live === current) {
        pending = undefined;
        render();
        if (reload) changed();
        if (!failed && running(state) && polls < maxPolls) {
          timeout = setTimeout(() => {
            polls++;
            request();
          }, 6000);
        }
      }
    }
  }

  start.onclick = () => { polls = 0; request(true); };
  check.onclick = () => { polls = 0; request(); };
  return {
    open(session) {
      cancel();
      live = { session, abort: new AbortController() };
      request();
    },
    cancel,
  };
}
