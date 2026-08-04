// Live updates, in one file, with no dependencies.
//
// The page re-fetches *itself* and swaps the [data-swap] regions, rather than
// fetching JSON and re-rendering in the browser. That keeps exactly one
// implementation of every "is this step failed or just retrying" rule — a
// client-side renderer would be a second one, free to drift from the server's.
//
// The server decides when to stop: `data-poll` on <body> is absent once nothing
// in the run can change without a human acting. A finished run then costs
// nothing, which matters on a free-tier instance that is billed by wall time.

(function () {
  const OPEN_STATE_ATTR = "id";

  // A flash is a one-time message. Drop it from the URL so neither a manual
  // refresh nor the next poll re-announces an action taken minutes ago.
  if (location.search.includes("flash=")) {
    const url = new URL(location.href);
    url.searchParams.delete("flash");
    history.replaceState(null, "", url);
  }

  function openPanels() {
    return new Set(
      [...document.querySelectorAll("details[open]")]
        .map((node) => node.getAttribute(OPEN_STATE_ATTR))
        .filter(Boolean)
    );
  }

  function restore(open) {
    for (const node of document.querySelectorAll("details[id]")) {
      if (open.has(node.id)) node.open = true;
    }
  }

  async function refresh() {
    // Same URL, same query string: filters and the current run survive a poll.
    const response = await fetch(location.href, {
      headers: { "X-Requested-With": "live" },
      cache: "no-store",
    });
    if (!response.ok) return; // A blip is not worth blanking the page over.

    const next = new DOMParser().parseFromString(await response.text(), "text/html");
    const incoming = next.querySelectorAll("[data-swap]");
    const current = document.querySelectorAll("[data-swap]");
    if (incoming.length !== current.length) return;

    const open = openPanels();
    current.forEach((node, index) => {
      node.innerHTML = incoming[index].innerHTML;
    });
    restore(open);

    // The server's verdict on whether to keep polling, carried on <body>.
    const poll = next.body.dataset.poll;
    if (poll) document.body.dataset.poll = poll;
    else delete document.body.dataset.poll;
  }

  function tick() {
    const interval = parseInt(document.body.dataset.poll || "0", 10);
    if (!interval) return;
    setTimeout(async () => {
      // Nobody is watching a background tab; don't spend requests on it.
      if (document.visibilityState === "visible") {
        try {
          await refresh();
        } catch {
          /* offline, restarting container — the next tick tries again */
        }
      }
      tick();
    }, interval);
  }

  tick();
})();
