# Vendored front-end libraries (TASK-131: the Brain graph)

No CDN at runtime and no build step (ADR 0007): these are the published UMD builds, copied byte for byte from the npm tarballs.

| file | package | version | license | sha256 |
|---|---|---|---|---|
| `3d-force-graph-1.79.1.min.js` | [3d-force-graph](https://www.npmjs.com/package/3d-force-graph) (bundles three.js, three-forcegraph, d3-force-3d) | 1.79.1 (2026-02-04) | MIT (`3d-force-graph.LICENSE`) | `fa365edfa625f055982ea9e41feac875bc1c46c6225318c420eed26646e78499` |
| `force-graph-1.51.5.min.js` | [force-graph](https://www.npmjs.com/package/force-graph) (bundles d3-force) | 1.51.5 (2026-09-27) | MIT (`force-graph.LICENSE`) | `366f60566fc4925cba58d29cc7314e40550a3060b2dc8fac40a6e115b31f83c7` |

To update: download the tarball of the exact new version from the npm registry, copy `dist/*.min.js` and `LICENSE`, update this table
(version, date, sha256) and re-run the console screenshots (`$SD/demo/brain-viz`). Never reference a floating version or a CDN.
