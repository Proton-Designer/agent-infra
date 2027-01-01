# Vendored for the concepts only

Built on 2027-01-01 with esbuild (`--bundle --minify --format=iife`) from the npm packages, only the parts the pages use. No page outside this folder loads them.

| File | From | License | Parts |
|---|---|---|---|
| `three-0.188.0.parts.min.js` | npm `three` 0.188.0 | MIT (`three.LICENSE`) | renderer, scene, orthographic camera, box and plane geometry, instanced mesh, two lights, two materials, raycaster; as `window.T` |
| `ogl-1.0.11.parts.min.js` | npm `ogl` 1.0.11 | Unlicense (public domain; stated in its package.json, the package has no license file) | renderer, program, geometry, mesh, transform; as `window.O` |
