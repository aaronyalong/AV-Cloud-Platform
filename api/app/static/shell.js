/* The header every page shares: brand, tenant picker, data freshness, the
   signed-in user, and one row of tabs.

   Loaded without "defer" as the first thing in <body>, so the tenant picker
   and the tab links exist before the page's own script runs. auth.js fills in
   the user and removes the tabs a role may not open. */
(() => {
  // [path, label, id]. The ids are the ones page scripts already update.
  const TABS = [
    ["/dashboard", "Dashboard", "overview-link"],
    ["/", "Vehicles", "dash-link"],
    ["/alerts", "Alerts", "alerts-link"],
    ["/devices", "Devices", null],
    ["/models", "Models", null],
    ["/statistics", "Statistics", null],
    ["/system-health", "Health", null],
    ["/alert-simulator", "Simulator", "sim-link"],
  ];
  const TENANTS = [
    ["t-acme", "Acme Logistics"],
    ["t-beta", "Beta Mobility"],
  ];
  const routes = new Set(TABS.map(([path]) => path));

  function el(tag, props = {}, ...children) {
    const node = Object.assign(document.createElement(tag), props);
    node.append(...children);
    return node;
  }

  const logo = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  logo.setAttribute("viewBox", "0 0 22 22");
  logo.setAttribute("aria-hidden", "true");
  logo.innerHTML =
    '<rect width="22" height="22" rx="6" fill="#4f93ff"/>' +
    '<path fill="#fff" d="M5 13.2l1.6-4.2c.2-.6.8-1 1.4-1h6c.6 0 1.2.4 1.4 1L17 13.2V16' +
    'c0 .3-.2.5-.5.5h-1.2c-.3 0-.5-.2-.5-.5v-.7H7.2V16c0 .3-.2.5-.5.5H5.5' +
    'c-.3 0-.5-.2-.5-.5z"/>' +
    '<circle cx="7.6" cy="13.2" r="1" fill="#4f93ff"/>' +
    '<circle cx="14.4" cy="13.2" r="1" fill="#4f93ff"/>';

  const tenant = el(
    "select",
    { id: "tenant", title: "The fleet whose data is shown" },
    ...TENANTS.map(([value, name]) => el("option", { value }, name)),
  );
  const wanted = new URLSearchParams(location.search).get("tenant");
  if (TENANTS.some(([value]) => value === wanted)) tenant.value = wanted;

  const status = el(
    "span",
    { className: "app-pill", id: "live", title: "How fresh the data on this page is" },
    el("span", { className: "dot" }),
    el("span", { id: "updated", role: "status" }, "Loading…"),
  );

  const tabs = el(
    "nav",
    { className: "tabs" },
    ...TABS.map(([path, label, id]) => {
      const link = el("a", { href: path }, label);
      if (id) link.id = id;
      if (location.pathname === path) {
        link.className = "active";
        link.setAttribute("aria-current", "page");
      }
      return link;
    }),
  );
  tabs.setAttribute("aria-label", "Primary");
  tenant.setAttribute("aria-label", "Tenant");

  const header = el(
    "header",
    { className: "app-bar" },
    el(
      "div",
      { className: "app-bar-top" },
      el("a", { className: "brand", href: "/dashboard" }, logo, "AV Cloud Platform"),
      el("label", { className: "app-pill" }, el("span", { className: "pill-label" }, "Tenant"), tenant),
      el("span", { className: "grow" }),
      status,
      el("span", { id: "user-slot" }),
    ),
    tabs,
  );
  document.currentScript.before(header);

  // Every link to another page carries the chosen tenant with it.
  function sync() {
    for (const a of document.querySelectorAll("a[href]")) {
      const url = new URL(a.href, location.href);
      if (url.origin !== location.origin || !routes.has(url.pathname)) continue;
      url.searchParams.set("tenant", tenant.value);
      a.href = url.pathname + url.search;
    }
  }
  tenant.addEventListener("change", sync);
  document.addEventListener(
    "click",
    (event) => {
      if (event.target.closest("a")) sync();
    },
    true,
  );
  document.addEventListener("DOMContentLoaded", () => {
    sync();
    tabs.querySelector(".active")?.scrollIntoView({ block: "nearest", inline: "center" });

    // The dot follows what the page says about its own data. The dashboard
    // sets it itself, because it also knows how old its data is.
    if (document.getElementById("live-text")) return;
    const text = document.getElementById("updated");
    const show = () => {
      const said = text.textContent;
      const state = /stale|fail|unavailable|could not|cannot/i.test(said)
        ? "is-error"
        : /offline|degraded/i.test(said)
          ? "is-stale"
          : /loading/i.test(said) || !said.trim()
            ? ""
            : "is-live";
      status.className = `app-pill ${state}`;
    };
    new MutationObserver(show).observe(text, {
      childList: true,
      characterData: true,
      subtree: true,
    });
    show();
  });
})();
