# SPDX-License-Identifier: GPL-3.0-or-later
"""Run in a disposable Blender window with factory settings under Xvfb."""
import sys
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parent))
from blender_runtime import bpy, cme, mat

cme.register()
ctx = bpy.context
window = ctx.window
area = next(a for a in window.screen.areas if a.type == 'VIEW_3D')
region = next(r for r in area.regions if r.type == 'WINDOW')
material = mat('Grid smoke test')
ctx.object.data.materials.append(material)
cme.remember(ctx.scene, material)
preview = material.preview_ensure()
preview.image_size = (128, 128)
preview.image_pixels_float = [0.2, 0.3, 0.4, 1.0] * (128*128)
key = material.name, material.as_pointer()
deadline = time.monotonic() + 100
stage = 0

def tick():
    global stage
    try:
        assert time.monotonic() < deadline, 'Timed out at stage %d' % stage
        with ctx.temp_override(window=window, area=area, region=region):
            if stage == 0:
                assert bpy.ops.cme.open_material_grid() == {'RUNNING_MODAL'}
                stage = 1
                return .25
            grid = cme._grid_instances[0]
            assert not getattr(grid, 'draw_failed', False)
            if stage == 1:
                if key not in grid.cache or not grid.hit:
                    grid.redraw()
                    return .25
                assert grid.draw_batches
                print('PASS real overlay draw and texture upload', flush=True)
                def click(k):
                    x,y,u,v = grid.preview_size_bounds[k]
                    for value in ('PRESS','RELEASE'):
                        grid.modal(ctx, SimpleNamespace(type='LEFTMOUSE', value=value,
                            mouse_x=region.x+(x+u)//2, mouse_y=region.y+(y+v)//2,
                            ctrl=False, shift=False, alt=False, oskey=False, unicode=''))
                click('TEXT_TILES')
                assert ctx.scene.cme_text_tiles
                click('TEXT_TILES')
                assert not ctx.scene.cme_text_tiles
                click('DELAY')
                assert not ctx.scene.cme_delayed_preview
                print('PASS synthetic clicks in live grid', flush=True)
                preview.image_pixels_float = [0.9, 0.1, 0.1, 1.0] * (128*128)
                cme._mark_grid_preview_dirty(grid, material, key, time.monotonic())
                grid.redraw()
                stage = 2
                return .25
            if key in grid.dirty_previews:
                grid.redraw()
                return .25
            assert grid.native_stamps[key] == cme._native_preview_stamp(material)
            assert bpy.ops.cme.open_material_grid() == {'FINISHED'}
            assert not cme._grid_instances
            print('PASS live same-size preview replacement and grid close', flush=True)
            print('CME_WINDOW_PASS', flush=True)
    except Exception:
        traceback.print_exc()
    bpy.ops.wm.quit_blender()
    return None

bpy.app.timers.register(tick, first_interval=.5)
