const compareLink = document.getElementById("marketCompare");
if (compareLink) {
  const form = compareLink.closest("form");
  function updateLink() {
    const url = new URL(compareLink.pathname, location.origin);
    const start = form.elements["period-date_from"].value;
    const end = form.elements["period-date_to"].value;
    if (start || end) url.search = new URLSearchParams({start, end, guests: compareLink.dataset.guests});
    compareLink.href = url.href;
  }
  form.addEventListener("input", updateLink);
  updateLink();
}
