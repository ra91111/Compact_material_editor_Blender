# Compact Material Editor for Blender

**Version 1.0.37 · Blender 4.5–5.3 (target compatibility) · GPL-3.0-or-later**

A compact material management and shader editing tool inspired by the 3ds Max Compact Material Editor, designed for environment art and game development.

## Features

- Resizable floating editor with material previews, text-only mode, faded empty slots, filters, favorites, material duplication, renaming, assignment and object selection by material.
- Quick PBR editing: base color, normal and detail normal, roughness, metallic, opacity, emission, AO, ORM, displacement and subsurface.
- Custom shader group inputs accessible from Quick Edit and Custom Shader Parameters.
- Diffuse tinting with blending modes, texture masks and RGB tint overlays.
- Texture mapping: U/V tiling, rotation and offset for individual or all compatible standard textures; shared layer mapping for vertex blend materials, independent of the blend mask.
- Two- to five-layer vertex-color blending and up to six-layer RGBA texture-mask blending, with per-layer PBR textures, tint, brightness, intensity, inversion, AO, opacity and displacement controls.
- Optimized height blending and live adjustments for supported existing shader parameters.
- Copy supported shader displacement into a separate mesh, retaining UVs and vertex colors.
- Dedicated Shader Editor and UV Editor windows, configurable shortcuts, remembered window size and automatic version display.
- Memory-only preview caching and optional automatic preview rendering (off by default), reducing blocking file operations on network shares.

## Installation

Download the extension ZIP from Releases. In Blender, open Edit → Preferences → Add-ons, choose Install from Disk, select the ZIP and enable the extension. Configure shortcuts in its preferences. Restart Blender when replacing an older build.

## Usage

Open the Compact Material Editor from its registered operator (search with F3) or your configured shortcut. Select a material to edit it. Use Material Settings for texture mapping, surface settings and supported displacement conversion. Open Edit Vertex Paint Blend to configure layered materials and shared UV mapping. Apply structural changes to the shader graph.

## Limitations

- Complex multilayer shaders may be GPU-intensive; remote image loading and manual preview rendering can still block Blender.
- Custom shader parameters must be exposed as editable group inputs.
- Mapping changes require confirmation. Structural rebuilds may replace manual edits to generated shader graphs.
- Displacement conversion requires sufficiently dense geometry and supported image-based shader graphs. UV seam samples are averaged. UDIM, arbitrary procedural mapping and linked Mapping parameters are unsupported. Planar Point Mapping transforms are supported by the conversion helper; rendered equivalence is not yet verified.
- Runtime compatibility and official extension validation must be checked in Blender before publication.

## Development and distribution

The extension source is contained in `__init__.py` and `bake_displacement.py`. The installable archive must contain `blender_manifest.toml` at its root. Use Blender's official `extension validate` command before publishing.

See [CHANGELOG.md](CHANGELOG.md) for release notes.

## License

GNU General Public License v3.0 or later. See [LICENSE](LICENSE).

**Author:** Peter Gatchev — Senior 3D Environment Artist · [Portfolio](https://www.artstation.com/petergatchev)
