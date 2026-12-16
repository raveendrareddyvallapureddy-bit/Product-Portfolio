// Copy buttons, and keep the form token out of search URLs.
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-copy]");
  if (!b) return;
  const el = document.getElementById(b.dataset.copy);
  if (!el) return;
  el.select();
  (navigator.clipboard ? navigator.clipboard.writeText(el.value) : Promise.reject()).then(
    () => { b.textContent = "Copied"; }, () => { document.execCommand && document.execCommand("copy"); b.textContent = "Copied"; });
});
const qf = document.getElementById("qform");
if (qf) {
  qf.addEventListener("submit", (e) => {
    const post = e.submitter && e.submitter.getAttribute("formmethod") === "post";
    const t = qf.querySelector("input[name=csrf]");
    if (t) t.disabled = !post;
  });
  window.addEventListener("pageshow", () => { const t = qf.querySelector("input[name=csrf]"); if (t) t.disabled = false; });
}
