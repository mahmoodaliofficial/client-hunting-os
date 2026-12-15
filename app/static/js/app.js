function showToast(message, level = "info") {
  let container = document.getElementById("toast-container");
  if (!container) {
    container = document.createElement("div");
    container.id = "toast-container";
    container.className = "fixed bottom-5 right-5 z-50 flex flex-col gap-2 max-w-sm";
    document.body.appendChild(container);
  }
  const colors = {
    success: "bg-emerald-950/95 border-emerald-500/60 text-emerald-100",
    error: "bg-rose-950/95 border-rose-500/60 text-rose-100",
    warning: "bg-amber-950/95 border-amber-500/60 text-amber-100",
    info: "bg-slate-900/95 border-indigo-500/60 text-slate-100",
  };
  const toast = document.createElement("div");
  toast.className = `px-4 py-3 rounded-lg border shadow-xl text-sm font-medium transition-opacity duration-300 ${
    colors[level] || colors.info
  }`;
  toast.textContent = message;
  container.appendChild(toast);
  setTimeout(() => {
    toast.style.opacity = "0";
    setTimeout(() => toast.remove(), 300);
  }, 3200);
}

async function copyText(text, label = "Copied to clipboard!") {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    }
    showToast(label, "success");
    return true;
  } catch (err) {
    showToast("Could not copy automatically — please copy manually.", "warning");
    return false;
  }
}

async function copyDraftAndOpen(elementId, url) {
  const el = document.getElementById(elementId);
  const text = el ? (el.value !== undefined ? el.value : el.textContent) : "";
  if (text && text.trim()) {
    await copyText(text.trim(), "AI draft copied! Opening post...");
  } else {
    showToast("Opening post...", "info");
  }
  if (url) {
    window.open(url, "_blank", "noopener,noreferrer");
  }
}

function toggleSelectAll(masterCheckbox, selector) {
  const checked = masterCheckbox.checked;
  document.querySelectorAll(selector).forEach((cb) => {
    cb.checked = checked;
  });
}

function openModal(id) {
  const el = document.getElementById(id);
  if (el) el.classList.remove("hidden");
}

function closeModal(id) {
  const el = document.getElementById(id);
  if (el) el.classList.add("hidden");
}

function toggleMobileNav() {
  const sidebar = document.getElementById("sidebar-nav");
  if (sidebar) {
    sidebar.classList.toggle("hidden");
  }
}
