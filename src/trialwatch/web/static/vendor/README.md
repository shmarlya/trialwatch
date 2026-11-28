# Vendored libraries

Built files of third-party libraries, served from here so visitors' browsers contact no other site. Each folder
is `<package>-<version>` and holds the package's own `LICENSE`. To upgrade, run `npm pack <package>@<version>`,
copy the same files from its `dist/` (and its `LICENSE`) into a new folder, point the templates at it, and run
`uv run python tools/world_names.py` when svgMap changes.

| Folder | Files | Licence | Used by |
|---|---|---|---|
| `svgmap-2.21.0` | `svgMap.min.js`, `svgMap.min.css` (npm `svgmap`, github.com/StephanWagner/svgMap) | MIT | the country report's world map (`reports_countries.html`, `static/reports.js`) |
| `svg-pan-zoom-3.6.2` | `svg-pan-zoom.min.js` (npm `svg-pan-zoom`, github.com/bumbu/svg-pan-zoom) | BSD-2-Clause | svgMap's zoom and pan |
