(() => {
  "use strict";

  const REPO = "ilyshaxoroshi/markizagent";
  const API = `https://api.github.com/repos/${REPO}/releases/latest`;
  const RELEASES_LATEST = `https://github.com/${REPO}/releases/latest`;

  const onReady = (fn) => {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", fn, { once: true });
    } else {
      fn();
    }
  };

  onReady(() => {
    const header = document.querySelector(".site-header");
    const nav = document.querySelector(".site-nav");
    const toggle = document.querySelector(".nav-toggle");

    const setHeaderState = () => {
      if (header) header.classList.toggle("is-scrolled", window.scrollY > 8);
    };

    setHeaderState();
    window.addEventListener("scroll", setHeaderState, { passive: true });

    if (toggle && nav) {
      toggle.addEventListener("click", () => {
        const open = nav.classList.toggle("is-open");
        toggle.setAttribute("aria-expanded", String(open));
      });

      nav.querySelectorAll("a").forEach((link) => {
        link.addEventListener("click", () => {
          nav.classList.remove("is-open");
          toggle.setAttribute("aria-expanded", "false");
        });
      });

      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && nav.classList.contains("is-open")) {
          nav.classList.remove("is-open");
          toggle.setAttribute("aria-expanded", "false");
          toggle.focus();
        }
      });
    }

    document.querySelectorAll("[data-copy]").forEach((button) => {
      button.addEventListener("click", async () => {
        const value = button.getAttribute("data-copy") || "";
        try {
          await copyText(value);
          const previous = button.textContent;
          button.textContent = "Copied";
          button.classList.add("is-copied");
          window.setTimeout(() => {
            button.textContent = previous;
            button.classList.remove("is-copied");
          }, 1400);
        } catch {
          button.textContent = "Press Ctrl+C";
          window.setTimeout(() => {
            button.textContent = "Copy";
          }, 1600);
        }
      });
    });

    document.querySelectorAll("[data-year]").forEach((el) => {
      el.textContent = String(new Date().getFullYear());
    });

    loadLatestRelease();
  });

  async function copyText(value) {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(value);
      return;
    }
    const area = document.createElement("textarea");
    area.value = value;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const copied = document.execCommand("copy");
    area.remove();
    if (!copied) throw new Error("copy failed");
  }

  async function loadLatestRelease() {
    // Point buttons at the newest release page immediately; if the API
    // answers in time we upgrade the links to direct asset downloads and
    // fill in the exact version. If it doesn't (offline, rate-limited),
    // the page still says "latest" instead of a stale hardcoded number.
    document
      .querySelectorAll("[data-download-setup], [data-download-portable], [data-download-apk]")
      .forEach((link) => {
        link.href = RELEASES_LATEST;
      });

    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 6000);
    try {
      const response = await fetch(API, {
        headers: { Accept: "application/vnd.github+json" },
        signal: controller.signal,
      });
      if (!response.ok) return;
      const release = await response.json();
      const tag = String(release.tag_name || "").replace(/^v/, "");
      if (!tag) return;

      document.querySelectorAll("[data-release]").forEach((el) => {
        el.textContent = tag;
      });

      const assets = Array.isArray(release.assets) ? release.assets : [];
      const setup =
        findAsset(assets, /setup.*\.exe$/i) ||
        findAsset(assets, /\.exe$/i);
      const portable =
        findAsset(assets, /windows-x64.*\.zip$/i) ||
        findAsset(assets, /\.zip$/i);

      if (setup?.browser_download_url) {
        document.querySelectorAll("[data-download-setup]").forEach((link) => {
          link.href = setup.browser_download_url;
        });
      }
      if (portable?.browser_download_url) {
        document.querySelectorAll("[data-download-portable]").forEach((link) => {
          link.href = portable.browser_download_url;
        });
      }
      const apk = findAsset(assets, /android.*\.apk$/i) || findAsset(assets, /\.apk$/i);
      if (apk?.browser_download_url) {
        document.querySelectorAll("[data-download-apk]").forEach((link) => {
          link.href = apk.browser_download_url;
        });
      }
    } catch {
      // Keep the /releases/latest links when the GitHub API is unavailable.
    } finally {
      window.clearTimeout(timer);
    }
  }

  function findAsset(assets, pattern) {
    return assets.find((asset) => pattern.test(String(asset.name || "")));
  }
})();
