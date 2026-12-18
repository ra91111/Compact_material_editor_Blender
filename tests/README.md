# Compact Material Editor — runtime validation and benchmarks

Validated 2026-12-17 against upstream 1.0.81 (commit
`554d5e66f25706a56e4615f31a27ba82b3362ec2`) and the 1.0.82 candidate.

## Reproduce

From the repository root, using each supported Blender installation:

```sh
blender -b -t 2 --factory-startup --python-exit-code 1 -P tests/blender_runtime.py
blender -b -t 2 --factory-startup --python-exit-code 1 -P tests/blender_grid_draw_mock.py
blender -b -t 2 --factory-startup --python-exit-code 1 -P tests/blender_benchmark.py
blender --command extension build --source-dir . --output-dir /tmp
blender --command extension validate /tmp/compact_material_editor-1.0.82.zip
```

The standalone tests are executable scripts (not unittest test classes), and
require ordinary Python with NumPy:

```sh
for test in tests/test_*.py; do python3 "$test" || exit; done
```

## Validation results

| Check | Blender 4.5.18 LTS | Blender 5.3.1 |
|---|---|---|
| Extension build/manifest validation | Pass | ZIP validation pass |
| Local ZIP install, enable, restart, disable cleanup | Pass | Pass |
| Register/unregister/re-register | Pass | Pass |
| Search, pinned materials, Hide All/restore | Pass | Pass |
| Linked drop and Edit Mode assignment | Pass | Pass |
| Shared mesh isolation on whole-object drop | Pass | Pass |
| Native consecutive drop undo/redo (background) | Pass | Pass |
| AO bake, corner smoothing and adjacency | Pass | Pass |
| ORM remapping, metallic restoration and AO texture | Pass | Pass |
| Two- through six-layer shader node generation | Pass | Pass |
| Constant displacement to independent mesh | Pass | Pass |
| Mock draw backend with actual Blender RNA and layout | Pass | Pass |

Python compilation, 23 standalone assertion groups, and whitespace checks
passed. The extension ZIP contains the three runtime modules, manifest,
README, changelog and license, with tests and artwork excluded.

## Timing results

Sequential runs on the same hosted environment, factory scenes, two Blender
threads; median of 5 warmed runs (15 for search). Timings are for the specific
functions below, not whole operations or interactive frame rate.

| Workload | 4.5.18 before → after | 5.3.1 before → after |
|---|---:|---:|
| Linked traversal, 1,800-face high-valence fan | 232.614 → 1.062 ms | 228.650 → 1.162 ms |
| Linked traversal, 50,625-quad grid | 143.897 → 98.865 ms | 180.992 → 104.402 ms |
| AO FACE adjacency, 202,500 corners | 177.316 → 7.566 ms | 199.267 → 5.700 ms |
| Project search, 7,500 materials, one match | 5.373 → 2.145 ms | 6.952 → 1.996 ms |

The mock layout test exercised the actual Blender RNA with a substitute
graphics backend. A stable preview layout reused 552 already-created draw
batches, with no additional allocations on the subsequent identical redraw;
names-only mode also reused batches. The cache is bounded at 2,048 entries
per editor and clears on history preparation and closure.

## Audit notes and limitations

- The manifest keeps GPL-3.0-or-later, minimum Blender 4.5 and maximum
  5.4.0, and the declared permission for user-selected texture images.
  No new permissions or dependencies. The maintainer name is unchanged.
- Inspected runtime code for networking, shell execution and unexpected
  file writes; no such behavior found. Texture file reading and the
  manifest read remain intentional.
- No desktop display or usable drawing context was available in the
  hosted environment. Actual GPU shader compilation/drawing, modal input
  and drag gestures, interactive undo while a live overlay is open,
  detached windows, native asynchronous preview rendering, and modal
  cancellation were not verified. Background undo tests do not establish
  that an interactive overlay will behave identically.
- The mock test does not measure rendered frame rate or GPU memory.
  Existing native preview-generation throttling is unchanged.
- The extension remains a large monolithic module; a bigger architectural
  refactor was intentionally avoided to reduce regression risk.
- Only the two stated Blender builds were run; this is not a guarantee of
  compatibility with every intermediate version or future build.

## Docked editor regression (1.0.103)

The windowed test in `blender_host_transitions.py` reproduces the visible
Shader Editor toolbars and sidebar that could obstruct the material grid in
1.0.102. It checks visibility flags and region dimensions immediately on
activation and through subsequent draws, plus Properties/Outliner/3D View
restoration, both UV toggle paths, four native sidebar combinations, pending
cancellation, and unregister cleanup. It checks a separate editor and global
overlap preferences remain unchanged. The test uses factory settings and
focuses on UI transitions rather than preview performance.

Run in a disposable desktop session or under Xvfb:

```sh
LIBGL_ALWAYS_SOFTWARE=1 xvfb-run -a -s "-screen 0 1920x1200x24" blender --factory-startup --gpu-backend opengl -t 2 --python-exit-code 1 -P tests/blender_host_transitions.py
```

The test prints `CME_HOST_PASS` on success; CI requires this marker. Version
1.0.103 was validated and installed locally in Blender 5.3.1, and its sidebar
fix was also confirmed by the maintainer on Windows. The earlier audit and
benchmark results above refer to the prior tested versions.
