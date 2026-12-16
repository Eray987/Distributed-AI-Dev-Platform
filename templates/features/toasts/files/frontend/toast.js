// Small toast messages. Ready: index.html includes it with one <script> line.
window.showToast = function (text, bad) {
  const box = document.createElement("div");
  box.textContent = text;
  box.setAttribute("role", bad ? "alert" : "status");
  box.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:50;padding:10px 14px;" +
    "border-radius:8px;font-size:14px;color:#fff;background:" +
    (bad ? "#b42318" : "#067647");
  document.body.appendChild(box);
  setTimeout(() => box.remove(), 3500);
};
