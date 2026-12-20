# Compact Material Editor for Blender

![Compact Material Editor for Blender](artwork/featured-image.webp)

**Version 1.0.104 · Blender 4.5.0–5.3.x (target compatibility) · GPL-3.0-or-later**

**Heavy-scene preview safety (1.0.104):** Automatic native preview jobs pause in scenes with at least 500 objects or 500,000 mesh faces by default. Existing cached previews remain visible; explicit refresh renders serially. Change this in the add-on preferences if needed. Override, Vertex Color, Cull and Faces wait for any active native preview job to finish before changing the viewport.


A compact material management and shader editing tool inspired by the 3ds Max Compact Material Editor, designed for environment art and game development.

## Features

- Object Slots filter displays only the active object’s assigned materials in slot order, including unused slots.

- Auto Select Users toggle directly in the floating and detached material grid filter row; uses the existing scene setting.

- Resizable floating editor with material previews, text-only mode, faded empty slots, filters, favorites, material duplication, renaming, assignment and object selection by material.
- Quick PBR editing: base color, normal and detail normal, roughness, metallic, opacity, emission, AO, ORM, displacement and subsurface.
- Custom shader group inputs accessible from Quick Edit and Custom Shader Parameters.
- Diffuse tinting with blending modes, texture masks and RGB tint overlays.
- Texture mapping: U/V tiling, rotation and offset for individual or all compatible standard textures; shared layer mapping for vertex blend materials, independent of the blend mask.
- Two- to five-layer vertex-color blending and up to six-layer RGBA texture-mask blending, with per-layer PBR textures, tint, brightness, intensity, inversion, AO, opacity and displacement controls.
- Optimized height blending and live adjustments for supported existing shader parameters.
- Copy supported shader displacement into a separate mesh, retaining UVs and vertex colors.
- Dedicated Shader Editor and UV Editor windows, customizable default shortcuts, remembered window size and automatic version display.
- Memory-only preview caching and automatic grid preview rendering, including textured materials. Disable **Automatically Render Material Previews** in the add-on preferences for slow network shares. Use Refresh to request previews manually. Delay waits briefly after editing before updating.

- Separate movable Baking window with a cleaner compact layout and collapsible sections for geometry-based ambient occlusion output to named vertex color attributes and individual RGBA channels.

## Installation

Download the extension ZIP from Releases. In Blender, open Edit → Preferences → Add-ons, choose Install from Disk, select the ZIP and enable the extension. Configure shortcuts in its preferences. Restart Blender when replacing an older build.

## Usage

Open the Compact Material Editor from its registered operator (search with F3) or your configured shortcut. Select a material to edit it. Use Material Settings for texture mapping, surface settings and supported displacement conversion. Open Edit Vertex Paint Blend to configure layered materials and shared UV mapping. Apply structural changes to the shader graph.

### Editor shortcuts

Fresh installations assign Ctrl+Alt+Shift+M (Material Grid), Ctrl+Alt+Shift+U (UV Editor), Ctrl+Alt+Shift+E (Shader Editor), and Ctrl+Alt+Shift+B (Baking, 3D View only). Ctrl+Alt+U opens Blender Preferences; Ctrl+Alt+B clears the render region. Default bindings are checked against applicable loaded non-modal keymaps. A detected conflict skips the default in that editor and is reported in add-on preferences. This is not a guarantee against modal tools, OS shortcuts or add-ons registered later. Existing custom preferences remain saved; use Restore Default Shortcuts to apply the new defaults. Shortcut changes update only the add-on keymap items in place, without changing the user keymap. Restore Default Shortcuts resets CME preference bindings; independently customized native Keymap entries remain untouched. Existing legacy grid operator IDs remain available for custom scripts and keymaps. Effective keymap status is shown under each shortcut. Hover the 3D View or Node Editor window when using shortcuts (Baking requires the 3D View). Right-click the UV, Shader or Baking header button to configure its shortcut. Ctrl, Shift, Alt and OS Key modifiers are supported. Choose Unassigned to remove a binding. Save Blender preferences to retain changes.

### AO Baking

Select a mesh in Object Mode, click the baking icon in the floating header (or search F3 for Open Baking Window), then use the compact Baking window. The Baking overlay uses a compact header and expandable Advanced controls. Click enum fields to cycle options; click the attribute field to pick an existing attribute, or Ctrl-click to type a new name. Choose an existing color attribute or enter a new name, then set the channel, samples, ray distance, intensity and contrast. Bake with self, selected or visible scene occluders. Existing unrelated channels are preserved. New attributes support vertex or face-corner domains. Results are staged before writing, with rollback on write failure. The progress display includes approximate remaining ray-casting time.

### Undo / Redo

The floating material grid and Baking overlay suspend during Undo/Redo, clear stale caches, then rebind to the live scene and editor. If the original area or scene is gone, the overlay closes safely. In-progress baking and transient previews are cancelled. File loads still close overlays.

## Limitations

- AO uses base mesh geometry, not evaluated modifiers or shader displacement. Preparation yields between meshes and topology batches; ray casting runs in short modal batches; press Escape to cancel before colors are committed. BVH construction, geometry validation, smoothing passes and final attribute writes can still briefly block on large meshes. Do not edit the targets or occluders in another window during a bake. The movable Baking overlay is hosted directly in the 3D viewport. Shared mesh data must be made single-user first.

- Complex multilayer shaders may be GPU-intensive; remote image loading and manual preview rendering can still block Blender.
- Custom shader parameters must be exposed as editable group inputs.
- Mapping changes require confirmation. Structural rebuilds may replace manual edits to generated shader graphs.
- Displacement conversion requires sufficiently dense geometry and supported image-based shader graphs. UV seam samples are averaged. UDIM, arbitrary procedural mapping and linked Mapping parameters are unsupported. Planar Point Mapping transforms are supported by the conversion helper; rendered equivalence is not yet verified.
- Runtime compatibility and official extension validation must be checked in Blender before publication.

## Development and distribution

The extension source is contained in `__init__.py`, `bake_ao.py` and `bake_displacement.py`. The installable archive must contain `blender_manifest.toml` at its root. Use Blender's official `extension build` and `extension validate` commands before publishing. Build exclusions keep compiled caches and development-only files out of the installation ZIP. The compatibility range is a target, not a claim of runtime testing on every version.

See [CHANGELOG.md](CHANGELOG.md) for release notes.

## Repository assets

- [Artwork and UI concepts](artwork/)
- [Development screenshots](assets/screenshots/)
- [Regression tests](tests/)

Artwork and screenshots are development references, excluded from extension builds.

## License

GNU General Public License v3.0 or later. See [LICENSE](LICENSE).

**Author:** Peter Gatchev — Senior 3D Environment Artist · [Portfolio](https://www.artstation.com/petergatchev)

### AO slider controls
Drag numeric values; Shift-drag for precision; Ctrl-click to type values outside the soft slider range. Scroll inside the panel on small viewports. Smoothing averages connected vertices, or face corners according to Advanced → Corner Smooth: Per Face (original behavior and default), Connected Surface (across shared edges), or Preserve Sharp Edges (shared edges with matching split normals only). Brightness is applied after smoothing. Bake Mix blends with the existing target channel.

### Vertex Color Preview
In the Baking overlay, select an existing color attribute and click Vertex Color Preview. The current viewport switches to flat solid vertex colors. Each mesh can have only one active preview owner; starting a preview in another window restores the previous owner first. Toggle off or close the panel to restore shading. Choose RGB or an individual R, G, B or A channel. Baking and Undo/Redo turn temporary previews off before modifying mesh data; re-enable the preview to inspect the result.

The main Material Settings row also offers a Vertex Color preview toggle using the active mesh color attribute. It shares the viewport preview state with the Baking overlay.

### Two-layer blend colors
Choose Two Layers, then Blend Colors / Channel: Black / White, Alpha, individual RGB channels, or Red / Green, Red / Blue, Green / Blue. Existing attributes are not repainted. Apply rebuilds the material using the selected mask.

### Scene backface culling
The main grid button mirrors the current 3D viewport setting. Clicking it toggles that viewport and sets camera backface culling on editable scene materials, including hidden objects and collection instances. Native viewport changes update the displayed button state but do not modify material data automatically. Shared materials may affect other scenes; linked read-only materials are skipped.

- Main grid Face Orientation toggle mirrors the current viewport overlay setting and enables overlays when needed.

The Backface Culling button also sets Scene Display shading for Workbench renders, even when another render engine is active. The button state follows the current viewport.

## Docked material editor area
Click the material sphere icon in a supported editor header, or search F3 for Compact Material Editor Area. Click the return icon or grid X to restore the previous editor. This uses a Shader Editor host, not a new native editor type. Its toolbar and sidebar are hidden synchronously during hosting and restored when using the toggle to return to the native editor. Other areas and global interface preferences are not changed. Narrow or short areas may require enlargement.
