# Changelog

## 1.0.104

- Serialize native preview jobs across the material grid and native panel; avoid starting renders from drawing callbacks.
- Defer Override (preserving the clicked material), Vertex Color, Backface Culling and Face Orientation until the active native preview job completes. Pause thumbnail requests during viewport changes and show queued state.
- Default heavy-scene safety pauses automatic native preview rendering at 500 objects or 500,000 mesh faces (manual refresh is still available; configurable in preferences).
- Preserve cached thumbnails, avoid repeat requests for unchanged results and suppress thumbnail invalidation from viewport-only changes.
- Remove redundant explicit dependency-graph tags when toggling material backface culling, and cancel pending actions on close, undo, file load and disable.

## 1.0.103

- Hide the docked Shader Editor toolbar and sidebar synchronously, avoiding native region fade animations that could redraw them over the material grid.
- Only write changed visibility flags; restore the native sidebar state on closing or cancelling the docked grid.
- Preserve the existing UV/editor toggle history and leave global UI preferences unchanged.

## 1.0.102
- Attempt sidebar visibility updates even before the window region exists; compare host spaces by RNA pointer.

## 1.0.101

- Apply docked sidebar visibility in the owning editor context, including after region rebuilds.
- Start deferred host initialization without the initial 150 ms delay.

## 1.0.100

- Preserve the original editor when switching directly from the UV toggle to the docked material editor.
- Restore the original editor on docked drawing errors instead of leaving an empty shader host.
- Ignore stale UV history after a manual editor switch.

## 1.0.99

- Avoid double-counting docked outer margins when drawing.
- Restore the previous editor after a host initialization timeout when the host is still active.

## 1.0.98

- Reapply docked Shader Editor sidebar visibility after initialization and on modal timer events, scoped to the active host.

## 1.0.97

- Hide host Shader Editor side panels synchronously before deferred grid startup; preserve original visibility through activation and cancellation.

## 1.0.96

- Reserve docked outer margins before calculating preview rows and panel heights to prevent the grid disappearing at resize thresholds.

## 1.0.95

- Initialize search focus before modal events to prevent docked grid closure.
- Retry deferred host initialization while Blender rebuilds editor regions.

## 1.0.94

- Skip conflicting CME shortcuts, including custom bindings; do not reactivate disabled keymap items.
- Scope docked sidebar shortcut interception and search focus to the host region.
- Restore sidebar visibility on the original host space, including after native editor switching.

## 1.0.93

- Hide native Shader Editor sidebar and toolbar during docked material editing; restore visibility on close.
- Prevent the N shortcut from reopening the sidebar over the docked grid.

## 1.0.92
- Docked material grid now uses the Shader Editor instead of a 3D Viewport host.

## 1.0.91

- Defer docked grid startup until the host editor is initialized; recover rebuilt window regions.
- Use UV_DATA header icon and cancel pending host startup when switching to UV.

## 1.0.90

- Added native header UV Editor area toggle with previous editor restoration.
- Switching from docked CME closes its overlay before opening UV Editor.

## 1.0.89

- Reserve native header overlap in docked grid layout and keep header controls accessible.

## 1.0.88

- Docked editor header button toggles back to the original editor and subtype.
- Native header mouse events pass through the material grid modal handler.
- Keep the same material icon visible at the start of supported headers.

## 1.0.87
- Added experimental docked material grid using existing editor areas and header controls.
- Restore previous editor with the header return button or grid close button.


## 1.0.86 - Restore Object Slots

- Clicking Slots restores hidden materials assigned to the active object, even when already active.
- Hide All respects pinned materials; unrelated hidden materials stay hidden.
- Synchronize Quick Edit with the active object material on restore.

## 1.0.85 — Object Slots filter

- Added Object Slots (Slots on narrow windows) to the grid filter row.
- Display unique assigned materials in active-object slot order, including hidden palette materials and unused assigned slots.
- Keep the filter when selecting material slots; refresh on active-object changes.

## 1.0.84 — Material slot selection

- Synchronize slot clicks with the active grid material, Quick Edit and Shader Editor.
- Reveal the selected material and navigate to its page; preserve object selection and material assignments.
- Clear Quick Edit when selecting an empty slot.

## 1.0.83 — Material previews

- Enable automatic previews by default, including textured and multilayer materials. Existing explicit opt-outs are preserved.
- Clear old request cooldowns on edits, prioritize changed materials and prevent one delayed tile from blocking the page.
- Refresh simple material approximations after a short pause and check native preview results more frequently.
- Allow immediate manual refresh and track edits while names-only mode is active.

## 1.0.82 — Performance and runtime validation

- Traverse each vertex fan only once for linked material assignment, avoiding quadratic work on dense high-valence geometry.
- Filter project materials before sorting so searches in large material libraries do less work.
- Build per-face AO smoothing adjacency in bounded NumPy chunks, preserving exact corner neighbors.
- Reuse immutable GPU draw batches in a bounded per-editor LRU cache; clear it when the editor closes or history changes.
- Fit long grid labels using binary search instead of repeated character-by-character truncation.
- Add reproducible Blender runtime, benchmark and standalone regression tests.

## 1.0.81

- Restored Material Override toggle in Quick Edit settings with a sphere icon and active-state indication.

## 1.0.80

- Standardized Ambient Occlusion and ORM Packed texture picker labels to Choose Image in both interfaces.

## 1.0.79

- Explicit native undo checkpoint after each successful viewport material drop, including linked drops. Avoid duplicate automatic undo for drop operator.
- Pass history shortcuts through even when search is focused.

## 1.0.78 — Independent material undo

- Dispatch grid edit operators outside the overlay modal callback with native undo explicitly enabled.
- Pass native undo and redo shortcuts through while the grid is open.
- Skip unchanged whole-object material drops.

## 1.0.77 — Linked material assignment

- Shift-drag onto an unmodified mesh to assign a connected island.
- Shift-click Assign to Selected in Edit Mode to expand assignment to linked faces.
- Move Assign to Selected next to New Material.

## 1.0.76 — Dual resize grips

- Add mirrored bottom-left resize grip with opposite top corner anchoring.

## 1.0.75 — Material creation toolbar

- Move New Material before New Slot, retaining the existing creation action.
- Distribute the four toolbar buttons evenly with consistent gaps and outer margins.

## 1.0.74 — Charcoal slots and toolbar placement

- Match material card and preview backgrounds to the supplied charcoal swatch (#232426).
- Place New Slot in the former Material Override toolbar position; retain override in the native UI.

## 1.0.73 — New Slot placement

- Move New Slot immediately after Hide Slot in the action row, retaining its original operator.

## 1.0.72 — Toolbar icons

- Add vector icons for Favorites, Star, Pick and Select Users; center toolbar labels and fit text to available width.

## 1.0.71 — Centered material grid

- Center occupied and empty preview tiles and name-only rows within the final window width, including manual resize and detached mode.

## 1.0.70 — Rounded dark interface

- Rounded window, panels, controls and preview cards.
- Vector action and material settings icons.
- Visible gray sphere placeholders for empty slots.

## 1.0.69 — Dark overlay and persistent pins

- Rounded dark-theme overlay controls and material tiles.
- Pushpin glyph in preview and name-only grids.
- Hide All and Hide Slot preserve pinned materials.

## 1.0.67 — Responsive grid and vertex paint row

- Align Vert Paint RGBA with the existing shader channel labels; both halves open the existing blend editor.
- Automatically fit overlay rows and columns on opening and resizing, including detached windows. Native sidebar pagination settings remain separate.

## 1.0.66 — Toolbar material search

- Replace row/column toolbar button with live material name search. Click to type, Ctrl+A and Delete to clear, Enter to finish, Escape to cancel.
- Preserve preview size controls and existing layout settings.

## 1.0.65 — Native keymap registration

- Bind the material grid directly to the modal operator with a new stable identifier (`cme.open_material_grid`); preserve the legacy operator entry points.
- Synchronize existing add-on keymap entries in place rather than tearing down and recreating all shortcuts. Never mutate the merged native user keymap.
- Register shortcuts after the scene properties and operators are available. Keep all four default combinations and customizable modifiers.
- Report missing or inactive effective bindings instead of implying successful key dispatch.
- Added regression checks for stable keymap identities, direct modal registration, and preservation of user keymaps. Live Blender keyboard testing and official extension validation pending.

## 1.0.64 — Default keymap compatibility

- Use Ctrl+Alt+Shift for all four defaults, avoiding the native Ctrl+Alt+U Preferences and Ctrl+Alt+B render-region shortcuts.
- Restrict conflict checks to relevant editor, mode and global maps rather than all EMPTY space maps.
- Explicit shortcut changes and Restore Default Shortcuts clear only the affected CME native user overrides.
- Refresh the effective keymap after registration and report actual active native bindings in preferences.
- Preserve saved custom preference bindings during migration; use Restore Default Shortcuts to activate the new defaults.
- Expanded mock-based regression tests; live Blender keypress and official validator testing pending.

## 1.0.63 — Default shortcuts

- Added default Material Grid, UV Editor, Shader Editor and Baking shortcuts, with a restore-defaults action.
- Used Ctrl+Alt+Shift+B for Baking to avoid Blender’s existing render-region binding.
- Added loaded-keymap conflict checks for default shortcuts, preference notices, and immediate native keyconfig refresh on explicit changes.
- Preserved saved user bindings, added Baking shortcut customization, and expanded mock shortcut tests.
- Blender runtime and official validation pending.

## 1.0.62 — Data integrity and shortcuts

- Add Ctrl, Shift, Alt and OS Key modifiers to the Material Grid shortcut dialog and the two editor dialogs. Retain opt-in defaults and existing preferences; reject duplicate add-on combinations.
- Stage vertex-blend graph, metadata and mesh assignment before deleting the original nodes; attempt rollback and report rollback failures. Validate color attribute names and initialize new attributes in bulk.
- Reuse compatible image copies within a vertex-blend operation and clean up newly created unused images.
- Coordinate preview ownership per mesh across windows and isolate history cleanup errors.
- Yield during AO preparation and topology traversal; aggregate compatible non-manifold corner cliques; filter timer events when the API exposes their owner.
- Add mock-based shortcut tests and non-manifold smoothing equivalence test. Runtime and official Blender validation pending.

## 1.0.61 — Stability and performance

- Separate file-load teardown from Undo/Redo suspension and safe editor rebinding.
- Cancellable modal AO ray casting, progress and approximate remaining time; synchronous fallback in background mode.
- Bulk mesh-coordinate and normal reads; reuse a shared BVH across target meshes where applicable.
- Validate geometry before committing staged color outputs and roll back partial writes if possible.
- New face-corner smoothing modes with optional sharp-edge and split-normal preservation; original smoothing remains default.
- Avoid deprecated Material.use_nodes reads and writes in Blender 5.x. Retain legacy Mix RGB graphs for compatibility.
- Add manifest Material tag, copyright and build exclusions. Correct AO sample-site wording and document preview behavior.
- Syntax, archive and focused mock-based algorithm tests passed; Blender runtime and official validation pending.

## 1.0.60

- Release cleanup: source-only archives, no Python bytecode or cache directories.
- Corrected the header order: Material List, Baking, UV Editor, Shader Editor.
- Improved oven, list and sphere icon sizing in narrow grids.
- Guarded Shader Editor panel polling when no editor context is available.
- All shortcuts remain opt-in; previously assigned preferences are retained.
- Updated distribution documentation. Static validation completed; Blender runtime and official extension validation pending.

## 1.0.59

- Reworked the Baking header button into a more oven-like icon inspired by a baking appliance silhouette.
- Kept UV and Shader editor shortcuts unassigned by default; they are now clearly presented as optional Add / Change shortcut actions.
- Updated shortcut dialog wording to emphasize that editor shortcuts are optional and can be added, changed or removed.
- Static validation only; live Blender testing pending.

## 1.0.58

- Swapped the Material List and Shader Editor header button positions for quicker access.
- Replaced the Material List button glyph with a clearer custom list icon.
- Reworked the Baking button into a clearer custom bake glyph and updated the Baking window operator icon.
- Static validation only; live Blender testing pending.

## 1.0.57

- Added right-click shortcut assignment dialogs for the UV and Shader Editor header buttons.
- Added a searchable Shader Editor window operator and independent configurable key bindings with Ctrl, Shift and Alt.
- Retained existing UV and material grid preferences; new Shader shortcut starts unassigned.
- Static validation only; live Blender testing pending.

## 1.0.56

- Fixed unsupported operator material PointerProperty using session UID and name resolution.
- Added tracked registration and rollback for the main and AO modules.
- Avoided AO overlay redraw during lifecycle cleanup; made handler removal idempotent.
- Static checks only; live Blender testing pending.

## 1.0.55

- Reserved an 18-pixel bottom content inset matching the side margins.
- Accounted for the inset in responsive grid and footer sizing; retained the corner resize grip.
- Static validation only; Blender visual testing pending.

## 1.0.54

- Matched the left and right control margins to the existing 18-pixel right inset.
- Updated control hit bounds to follow the new layout.
- Static validation only; Blender visual testing pending.

## 1.0.53

- Unified footer, shader controls, material slots and custom property row alignment.
- Added disabled placeholders for unavailable custom shader channels.
- Static validation only; Blender runtime testing pending.

## 1.0.52

- Swapped the positions of Hide Slot / Hide All and New / Duplicate in the material action row.


## 1.0.51

- Expose the existing Auto Select Users setting directly between All and Selected in both grid layouts.
- Static validation only; Blender runtime testing pending.

## 1.0.50

- Route Baking, vertex color preview, backface culling and face orientation from detached material grids to the original 3D viewport, with same-scene fallback.
- Display target viewport states in the detached grid. Static validation only.

## 1.0.49

- Synchronize Workbench render backface culling with the existing scene-wide culling button.
- Static validation only; Blender runtime testing pending.

## 1.0.48

- Added synchronized Face Orientation toggle to the Material Settings row.
- Compact labels adapt to panel width. Static validation only.

## 1.0.47

- Main grid backface culling button reflects the current viewport and toggles all editable scene materials in one action.
- Native viewport changes update button display without silently changing material data.
- Static validation only.

## 1.0.46

- Added scene-wide color attribute pickers for baking and preview, with active mesh names first. Ctrl-click output to type a new name.
- Static checks only.

## 1.0.45

- Added independent RGB/R/G/B/A preview and color attribute cycling to the Baking overlay.
- Isolated channels use a temporary grayscale color attribute, removed when preview ends.
- Static validation only; Blender runtime testing pending.

## 1.0.44

- Added selectable two-layer blend colors for vertex and texture masks, including Black / White and RGB color pairs.
- Existing alpha materials retain their original behavior.
- Static syntax and archive validation; Blender runtime testing pending.

## 1.0.43

- Added Vertex Color Preview to the main Material Settings row.
- Shared preview state between the main and Baking overlays, with shading restoration.
- Static validation only; Blender runtime testing pending.

## 1.0.42

- Added one-click flat vertex color preview and viewport shading restoration.
- Static validation only; Blender runtime testing pending.

## 1.0.41

- Added draggable AO sliders, precision drag and direct numeric entry.
- Added topology-based smoothing, passes, brightness, falloff power and bake mix.
- Expanded numeric limits and added scrolling for small viewports.
- Static validation only; Blender runtime testing pending.

## 1.0.40

- Replaced the Properties-based Baking window with a draggable custom 3D viewport overlay.
- Matched the material grid palette and added expandable advanced settings.
- Static validation only; interactive Blender testing pending.

## 1.0.39

- Restyled the Baking window to better match Compact Material Editor with a cleaner compact layout.
- Split Baking controls into a focused top section plus collapsible Output, Sampling and Adjustments panels.
- Reduced duplicated fields and visual clutter while keeping AO baking functionality unchanged.
- Static syntax and archive checks only; interactive Blender validation pending.

## 1.0.38

- Added a baking icon and separate movable Baking window.
- Added geometry-based vertex color AO baking with named attributes, RGBA channel selection, ray settings, intensity, contrast and inversion.
- Added self, selected and visible scene occluder scopes.
- Static syntax and archive checks only; interactive Blender validation pending.

## 1.0.37

- Added U/V tiling, rotation and UV offset controls for standard materials.
- Added shared texture mapping for multilayer materials, keeping the blend mask independent.
- Preserved existing coordinate connections and mesh UVs.
- Restored the missing displacement conversion helper in the distribution package.
- Extended the displacement helper to evaluate planar Point Mapping transforms with constant parameters.
- Updated release documentation and retained network-share safeguards.

Static Python and package checks completed; interactive Blender testing and official CLI validation are pending.
