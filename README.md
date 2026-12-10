# Compact Material Editor for Blender

**Version 1.0.35 | Blender 4.5 LTS – 5.3 | GPL-3.0-or-later**

A powerful, compact material management and shader editing tool inspired by the 3ds Max Compact Material Editor, designed to streamline professional 3D art workflows in Blender.

Compact Material Editor brings material previews, texture assignment, shader parameters, vertex painting and advanced material management into a single interactive, resizable window.

## Key Features

### Material Management

- Interactive material grid with preview spheres.
- Darkened placeholders for empty material slots.
- Optional text-only material display for improved performance.
- Scene and project-wide material browsing.
- Material filtering, favorites and pinning.
- Create, duplicate, rename and delete materials.
- Select objects using specific materials.
- Material assignment and slot management.
- Material override functionality.
- Multi-material selection.
- Custom material property editing.

### Quick Material Editing

Edit essential PBR material properties without manually navigating the Shader Editor:

- Base Color
- Normal and Detail Normal
- Roughness
- Metallic
- Alpha / Opacity
- Emission
- Ambient Occlusion
- Packed ORM textures
- Displacement
- Subsurface Scattering
- Backface Culling

Adjust texture intensities, tint colors, brightness, roughness and metallic values directly through the interface.

### Custom Shader Parameters

Automatically detects exposed parameters from connected shader groups, including unconventional and procedural material setups.

Supported parameters include custom colors, roughness, metallic, normal intensity, bump strength, clear coat and other exposed shader properties.

The original shader structure is preserved.

### Advanced Texture Tinting

- Non-destructive diffuse texture tinting.
- Adjustable tint strength.
- 19 blending modes.
- Texture-based tint masks.
- Independent RGB mask color overlays.
- Live color adjustments.

### Vertex Paint & Texture Mask Blending

Create advanced multilayer PBR materials using vertex colors or texture masks.

Supported configurations:

| Mode | Layers |
|---|---:|
| Alpha | 2 |
| RGB | 3 |
| RGB + White | 4 |
| RGB + White + Black | 5 |
| RGBA + White + Black | 6 |

Each material layer supports independent:

- Base Color textures
- Color tint and brightness
- Normal and detail normal maps
- Normal intensity
- Roughness intensity, offset and inversion
- Metallic intensity, offset and inversion
- Alpha and opacity textures
- Ambient occlusion textures and strength
- Packed ORM textures
- Optional ORM
