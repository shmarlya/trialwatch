// Sortable tables (components.html data_table): click a column header to sort its rows by it, again to reverse.
// Numbers (a currency sign, %, thousands separators and units around them allowed) sort as numbers, ISO
// dates as dates, the rest as text; empty cells and "—" go last either way. A cell's data-sort overrides
// its text. A table whose rows don't all have as many cells as its header (a row spanning columns, a
// detail row) is left as it is: sorting it would separate what belongs together.
(function () {
  "use strict";
  const EMPTY = new Set(["", "—", "-", "?"]);

  function cellValue(cell) {
    if (cell.dataset.sort !== undefined) return cell.dataset.sort;
    return cell.textContent.replace(/\s+/g, " ").trim();
  }

  function sortKey(text) {
    if (EMPTY.has(text)) return null;
    const number = text.match(/^[^\d-]{0,3}(-?[\d,]*\.?\d+)\s*[%a-zA-Z]*$/);
    if (number) return { kind: 0, value: parseFloat(number[1].replace(/,/g, "")) };
    if (/^\d{4}-\d{2}-\d{2}/.test(text)) return { kind: 1, value: text };
    return { kind: 2, value: text.toLocaleLowerCase() };
  }

  function compare(a, b) {
    if (a === null || b === null) return a === b ? 0 : a === null ? 1 : -1;
    if (a.kind !== b.kind) return a.kind - b.kind;
    if (a.value < b.value) return -1;
    return a.value > b.value ? 1 : 0;
  }

  function setUp(table) {
    const rows = Array.from(table.rows);
    const header = rows.find((row) => row.cells.length && Array.from(row.cells).every((c) => c.tagName === "TH"));
    if (!header) return;
    const width = header.cells.length;
    const body = rows.filter((row) => row !== header);
    if (body.length < 2 || body.some((row) => row.cells.length !== width)) return;
    table.classList.add("sortable");
    Array.from(header.cells).forEach((th, column) => {
      if (!th.textContent.trim() || th.dataset.sort === "none") return;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "sort";
      const name = th.textContent.replace(/\s+/g, " ").trim();
      while (th.firstChild) button.appendChild(th.firstChild);
      button.setAttribute("aria-label", `${name}, sort by this column`);
      th.appendChild(button);
      button.addEventListener("click", () => {
        const ascending = th.getAttribute("aria-sort") !== "ascending";
        Array.from(header.cells).forEach((other) => other.removeAttribute("aria-sort"));
        th.setAttribute("aria-sort", ascending ? "ascending" : "descending");
        const keyed = body.map((row, index) => ({ row, index, key: sortKey(cellValue(row.cells[column])) }));
        keyed.sort((a, b) => {
          // empty last in both directions; ties keep their order
          if (a.key === null || b.key === null) return compare(a.key, b.key) || a.index - b.index;
          return (ascending ? compare(a.key, b.key) : compare(b.key, a.key)) || a.index - b.index;
        });
        const parent = body[0].parentNode;
        keyed.forEach(({ row }) => parent.appendChild(row));
      });
    });
  }

  document.querySelectorAll("table[data-sortable]").forEach(setUp);
})();
