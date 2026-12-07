export function init(doc) {
  let count = 0;
  const shown = doc.getElementById("count");
  const update = () => { shown.textContent = String(count); };
  doc.getElementById("minus").addEventListener("click", () => { count -= 1; update(); });
  doc.getElementById("pluss").addEventListener("click", () => { count += 1; update(); });
  update();
}
