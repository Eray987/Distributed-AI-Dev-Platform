// Light/dark switch. Ready: index.html includes it with one <script> line.
(function () {
  const saved = localStorage.getItem("dap-theme");
  if (saved) document.documentElement.setAttribute("data-theme", saved);
  window.toggleTheme = function () {
    const next = document.documentElement.getAttribute("data-theme") === "midnight"
      ? "modern" : "midnight";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("dap-theme", next);
  };
})();
