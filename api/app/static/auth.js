/* Sign-in for every page. Loaded in the head, before the page's own script, so
   the first API call already carries the signed-in user's token.

   Signed out, a page works as before with the tenant picker, unless the server
   requires sign-in: then the first 401 sends the browser to /login. */
(() => {
  const KEY = "av_session";
  const PAGES = [
    "/dashboard",
    "/",
    "/alerts",
    "/devices",
    "/alert-simulator",
    "/statistics",
    "/system-health",
    "/models",
  ];

  function readSession() {
    try {
      const session = JSON.parse(localStorage.getItem(KEY));
      return session?.token && session?.user ? session : null;
    } catch {
      return null;
    }
  }
  const session = readSession();
  const user = session?.user;
  const here = new URL(location.href);
  let leaving = false;

  function leave(url) {
    leaving = true;
    location.replace(url);
  }
  function signOut() {
    localStorage.removeItem(KEY);
    location.assign("/login");
  }
  function toLogin() {
    if (leaving) return;
    localStorage.removeItem(KEY);
    leave(`/login?next=${encodeURIComponent(here.pathname + here.search)}`);
  }

  // A signed-in user only opens pages their role allows, on their own tenant.
  // Pages read ?tenant= as they load, so this is settled before they start.
  if (user && PAGES.includes(here.pathname)) {
    if (!user.pages.includes(here.pathname)) {
      leave(`${user.pages[0] ?? "/login"}?tenant=${encodeURIComponent(user.tenant_id)}`);
    } else if (
      !user.permissions.includes("tenants:switch") &&
      here.searchParams.get("tenant") !== user.tenant_id
    ) {
      here.searchParams.set("tenant", user.tenant_id);
      leave(here.pathname + here.search);
    }
  }

  const plainFetch = window.fetch.bind(window);
  window.fetch = async (input, init = {}) => {
    const url = new URL(input instanceof Request ? input.url : input, location.href);
    const isApi = url.origin === location.origin && /^\/(api|internal)\//.test(url.pathname);
    if (!isApi) return plainFetch(input, init);
    if (session) {
      const headers = new Headers(init.headers ?? (input instanceof Request ? input.headers : undefined));
      headers.set("Authorization", `Bearer ${session.token}`);
      init = { ...init, headers };
    }
    const response = await plainFetch(input, init);
    if (response.status === 401 && !url.pathname.startsWith("/api/v1/auth/")) toLogin();
    return response;
  };

  // The header comes from shell.js, which runs before this event.
  document.addEventListener("DOMContentLoaded", () => {
    const slot = document.getElementById("user-slot");
    if (!slot) return;
    const link = document.createElement("a");
    link.href = "/login";
    if (!user) {
      link.textContent = "Sign in";
      slot.append(link);
      return;
    }
    const who = document.createElement("span");
    who.className = "who";
    const roleLabel = document.createElement("small");
    roleLabel.textContent = user.role_label;
    who.append(user.name, roleLabel);
    link.textContent = "Sign out";
    link.addEventListener("click", (event) => {
      event.preventDefault();
      signOut();
    });
    slot.append(who, link);

    for (const a of document.querySelectorAll('nav[aria-label="Primary"] a[href]')) {
      const path = new URL(a.href, location.href).pathname;
      if (PAGES.includes(path) && !user.pages.includes(path)) a.remove();
    }

    // Hide the controls this role may not use. The API refuses them anyway.
    for (const control of document.querySelectorAll("[data-needs]")) {
      if (!user.permissions.includes(control.dataset.needs)) control.hidden = true;
    }

    const tenant = document.getElementById("tenant");
    if (tenant && !user.permissions.includes("tenants:switch")) {
      for (const option of [...tenant.options]) {
        if (option.value !== user.tenant_id) option.remove();
      }
      tenant.title = "Your account belongs to this tenant";
    }

    // The device page's demo role follows the signed-in role.
    const role = document.getElementById("role");
    if (role) {
      const wanted = user.permissions.includes("devices:write") ? "staff" : "owner";
      role.disabled = true;
      role.title = "Set by your sign-in";
      if (role.value !== wanted) {
        role.value = wanted;
        role.dispatchEvent(new Event("change"));
        // Changing the role interrupts the page's first load, so start it again.
        tenant?.dispatchEvent(new Event("change"));
      }
    }
  });
})();
