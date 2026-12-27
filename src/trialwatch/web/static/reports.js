// The country report's world map (reports_countries.html): svgMap (static/vendor) coloured by the average share
// of items each country's checked trials report; a country's tooltip gives its numbers, a click opens its report.
// Its numbers are the page's #world-map-data (country code -> share, total, complete, incomplete, undecided, link).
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
    noDataText: "No checked trial here to count",
    initialZoom: 1.06,
    mouseWheelZoomWithKey: true,
    showZoomReset: true,
    data: {
      data: {
        share: { name: "Items reported", format: "{0}%", thresholdMin: 50, thresholdMax: 100 },
        total: { name: "Checked trials", format: "{0}" },
        complete: { name: "Complete", format: "{0}" },
        incomplete: { name: "Incomplete", format: "{0}" },
        undecided: { name: "Undecided", format: "{0}" },
      },
      applyData: "share",
      values: JSON.parse(source.textContent),
    },
  });
})();
