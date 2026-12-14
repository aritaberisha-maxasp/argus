// The voucher of a DATEV booking (#42): the stored original, or the XML of an e-invoice.
// The page is the same fixed file for every voucher. It signs in through /queue like the
// approval page, fetches the file with the person's token and shows it. It also works out the
// file's SHA-256 itself, so the person sees that it is the original ARGUS stored.
(function () {
  const setting = (name) => {
    const m = document.querySelector('meta[name="argus-sign-in-' + name + '"]');
    return m ? m.getAttribute("content") : "";
  };
  const main = document.getElementById("main");
  // Shared with the queue page (/queue/app.js).
  const RETURN_KEY = "argus-return-to";
  const DEV_TOKEN_KEY = "argus-dev-token";

  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }

  function show(...nodes) {
    main.replaceChildren(...nodes);
  }

  function message(text, className) {
    show(el("p", text, "state" + (className ? " " + className : "")));
  }

  function signedInAs(name) {
    const badge = document.getElementById("who");
    const parts = String(name || "").split(/[\s@._-]+/).filter(Boolean);
    const initials = parts.length > 1 ? parts[0][0] + parts[parts.length - 1][0] : (parts[0] || "").slice(0, 1);
    badge.textContent = initials.toUpperCase();
    badge.setAttribute("aria-label", name ? "Signed in as " + name : "local test sign in");
    badge.title = name || "local test sign in";
  }

  // /vouchers/<sha256> or /vouchers/<sha256>/xml
  function wanted() {
    const m = /^\/vouchers\/([0-9a-f]{64})(\/xml)?$/.exec(window.location.pathname);
    return m ? { sha: m[1], xml: Boolean(m[2]) } : null;
  }

  async function signIn(back) {
    const mode = setting("mode");
    if (mode === "off") {
      message("Sign in is not set up for ARGUS yet. See docs/operations/sign-in.md.", "problem");
      return null;
    }
    if (mode === "token") {
      const saved = sessionStorage.getItem(DEV_TOKEN_KEY);
      if (saved) {
        signedInAs("");
        return async () => saved;
      }
      const p = el("p", "Sign in on the ", "state");
      const link = el("a", "exception queue page");
      link.href = "/queue";
      p.append(link, " first, then come back here in the same tab.");
      show(p);
      return null;
    }
    if (!window.msal) {
      message("The Microsoft sign in library did not load. Reload the page.", "problem");
      return null;
    }
    const scopes = [setting("scope")];
    const app = new window.msal.PublicClientApplication({
      auth: {
        clientId: setting("client-id"),
        authority: setting("authority"),
        // The one address registered in Entra. The queue page sends the person back here.
        redirectUri: window.location.origin + "/queue",
        navigateToLoginRequestUrl: false,
      },
      cache: { cacheLocation: "sessionStorage" },
    });
    await app.initialize();
    const account = app.getAllAccounts()[0];
    if (!account) {
      sessionStorage.setItem(RETURN_KEY, back);
      message("Taking you to the Microsoft sign in…");
      await app.loginRedirect({ scopes });
      return null;
    }
    app.setActiveAccount(account);
    signedInAs(account.name || account.username || "");
    return async function () {
      try {
        return (await app.acquireTokenSilent({ scopes, account })).accessToken;
      } catch (e) {
        if (e instanceof window.msal.InteractionRequiredAuthError) {
          sessionStorage.setItem(RETURN_KEY, back);
          await app.acquireTokenRedirect({ scopes, account });
        }
        throw e;
      }
    };
  }

  async function sha256Of(buffer) {
    if (!window.crypto || !window.crypto.subtle) return "";
    const digest = await window.crypto.subtle.digest("SHA-256", buffer);
    return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
  }

  async function load(want, token) {
    const path = "/voucher-files/" + want.sha + (want.xml ? "/xml" : "");
    const response = await fetch(path, {
      headers: { Authorization: "Bearer " + (await token()) },
      cache: "no-store",
    });
    if (response.status === 401) {
      sessionStorage.removeItem(DEV_TOKEN_KEY);
      throw new Error("Your sign in has run out. Reload the page to sign in again.");
    }
    if (response.status === 404) {
      throw new Error("ARGUS holds no voucher here that you may open. Finance and admin can open every voucher, an approver only the vouchers of their own invoices.");
    }
    if (!response.ok) throw new Error("The voucher could not be loaded right now (" + response.status + "). Try again in a moment.");
    return response;
  }

  function fingerprintBlock(want, ownSha) {
    const block = el("section", null, "block");
    block.append(el("h3", "Fingerprint"));
    const facts = el("dl", null, "facts");
    const stored = el("div", null, "fact");
    stored.append(el("dt", "SHA-256 stored by ARGUS"), el("dd", want.sha, "mono"));
    facts.append(stored);
    block.append(facts);
    if (want.xml) {
      block.append(el("p", "This is the e-invoice XML of that original. For a ZUGFeRD or Factur-X invoice it is the XML inside the PDF.", "sub"));
    } else if (ownSha === want.sha) {
      block.append(el("p", "This page worked out the same SHA-256 for the file it loaded: it is the original ARGUS stored, unchanged.", "sub"));
    } else if (ownSha) {
      block.append(el("p", "The file loaded does not have the stored SHA-256. Do not use it and tell Arita.", "problem"));
    }
    return block;
  }

  async function start() {
    const want = wanted();
    if (!want) {
      message("This is not a voucher address.", "problem");
      return;
    }
    try {
      const token = await signIn(window.location.pathname);
      if (!token) return;
      message("Loading the voucher…");
      const response = await load(want, token);
      const buffer = await response.arrayBuffer();
      const type = (response.headers.get("Content-Type") || "").split(";")[0];
      const ownSha = want.xml ? "" : await sha256Of(buffer);
      const blob = new Blob([buffer], { type: want.xml ? "application/xml" : type });
      const url = URL.createObjectURL(blob);
      const title = el("h2", want.xml ? "E-invoice XML of the voucher" : "Voucher");
      const frame = el("div", null, "invoice-file");
      const open = el("a", want.xml ? "Download the XML" : "Download the file", "source-link");
      open.href = url;
      open.download = "argus-" + want.sha.slice(0, 12) + (want.xml ? ".xml" : "");
      if (!want.xml && type === "application/pdf") {
        const pdf = el("iframe");
        pdf.src = url;
        pdf.title = "Voucher";
        frame.append(pdf, open);
      } else if (!want.xml && (type === "image/png" || type === "image/jpeg")) {
        const img = el("img");
        img.src = url;
        img.alt = "Voucher";
        frame.append(img, open);
      } else if (want.xml) {
        const pre = el("pre", new TextDecoder("utf-8").decode(buffer), "mono");
        pre.style.whiteSpace = "pre-wrap";
        pre.style.overflowWrap = "anywhere";
        frame.append(pre, open);
      } else {
        frame.append(el("p", "This file cannot be shown here."), open);
      }
      const panel = el("section", null, "detail");
      panel.append(title, frame, fingerprintBlock(want, ownSha));
      show(panel);
    } catch (e) {
      message(e && e.message ? e.message : "Something went wrong. Reload the page.", "problem");
    }
  }

  start();
})();
