/* Shared navigation preserves the chosen tenant across every component. */
(() => {
  const routes = new Set([
    "/dashboard",
    "/",
    "/alerts",
    "/alert-simulator",
    "/devices",
    "/statistics",
    "/system-health",
    "/models",
  ]);
  const nav =
    document.querySelector('nav[aria-label="Primary"]') ||
    document.querySelector("header");
  for (const [path, label] of [
    ["/dashboard", "Dashboard"],
    ["/", "Vehicles"],
    ["/alerts", "Alert Management"],
    ["/devices", "IoT Device Manager"],
    ["/alert-simulator", "Alert Simulator"],
    ["/statistics", "Statistics"],
    ["/system-health", "System Health"],
    ["/models", "Model Deployment"],
  ]) {
    if (
      !nav ||
      [...nav.querySelectorAll("a")].some(
        (a) => new URL(a.href).pathname === path,
      )
    )
      continue;
    const a = document.createElement("a");
    a.href = path;
    a.textContent = label;
    if (location.pathname === path) {
      a.className = "active";
      a.setAttribute("aria-current", "page");
    }
    nav.append(a);
  }
  function sync() {
    const tenant = document.getElementById("tenant")?.value;
    if (!tenant) return;
    for (const a of document.querySelectorAll("a[href]")) {
      const url = new URL(a.href, location.href);
      if (url.origin !== location.origin || !routes.has(url.pathname)) continue;
      url.searchParams.set("tenant", tenant);
      a.href = url.pathname + url.search;
    }
  }
  document.getElementById("tenant")?.addEventListener("change", sync);
  document.addEventListener(
    "click",
    (event) => {
      if (event.target.closest("a")) sync();
    },
    true,
  );
  sync();
})();
