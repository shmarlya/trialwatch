// The country report's world map (reports_countries.html): svgMap (static/vendor) coloured by the share of each
// country's checked trials reported fully; a country's tooltip gives its numbers, a click opens its report.
// Its numbers are the page's #world-map-data (country code -> share, total, full, not_full, undecided, link).
(function () {
  "use strict";
  const target = document.getElementById("world-map");
  const source = document.getElementById("world-map-data");
  if (!target || !source || typeof svgMap === "undefined") return;
  const brand = getComputedStyle(document.documentElement);
  const colour = (name, fallback) => (brand.getPropertyValue(name) || fallback).trim();
  new svgMap({
    targetElementID: "world-map",
    colorMin: colour("--full-bg", "#e4f3ea"),
    colorMax: colour("--full", "#1f7a4d"),
    colorNoData: colour("--line", "#e2e1dc"),
    // emoji flags: no flag images fetched from another site
    flagType: "emoji",
    noDataText: "No checked trial runs here",
    initialZoom: 1.06,
    mouseWheelZoomWithKey: true,
    showZoomReset: true,
    data: {
      data: {
        share: { name: "Reported fully", format: "{0}%", thresholdMin: 0, thresholdMax: 100 },
        total: { name: "Checked trials", format: "{0}" },
        full: { name: "Full", format: "{0}" },
        not_full: { name: "Not full", format: "{0}" },
        undecided: { name: "Undecided", format: "{0}" },
      },
      applyData: "share",
      values: JSON.parse(source.textContent),
    },
  });
})();
