// Demo-mode sanitize buttons: call the API, then reload to show the new certificate.
function toast(msg) {
  const t = document.getElementById("toast");
  if (!t) return;
  t.textContent = msg;
  t.classList.add("show");
  setTimeout(() => t.classList.remove("show"), 2600);
}
document.addEventListener("click", async (ev) => {
  const btn = ev.target.closest("[data-sanitize]");
  if (!btn) return;
  btn.disabled = true;
  const url = btn.dataset.sanitize;
  btn.textContent = "Sanitizing…";
  try {
    const r = await fetch(url, { method: "POST" });
    const body = await r.json();
    if (!r.ok) throw new Error(body.detail || r.statusText);
    toast("Certificate signed and added to the ledger");
    setTimeout(() => location.reload(), 700);
  } catch (e) {
    btn.disabled = false;
    btn.textContent = "Retry";
    toast("Failed: " + e.message);
  }
});
