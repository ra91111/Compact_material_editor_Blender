# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise real Blender RNA and grid layout with a mock graphics backend.
This is not a GPU-rendering or interactive input test.
"""
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parent))
from blender_runtime import cme,bpy,mat

def noop(*args,**kwargs):
    pass

def main():
    cme.register()
    window=bpy.context.window
    area=next(a for a in window.screen.areas if a.type=='VIEW_3D')
    region=next(r for r in area.regions if r.type=='WINDOW')
    created=[]
    shader=NS(bind=noop,uniform_float=noop,uniform_sampler=noop)
    gpu=NS(shader=NS(from_builtin=lambda _:shader),
        state=NS(depth_test_get=lambda:'NONE',depth_mask_get=lambda:False,
                 blend_get=lambda:'NONE',depth_test_set=noop,depth_mask_set=noop,blend_set=noop),
        types=NS(Buffer=lambda *a:object(),GPUTexture=lambda *a,**kw:object()))
    font=NS(size=noop,color=noop,position=noop,draw=noop,
            dimensions=lambda _,text:(len(text)*6,12))
    def batch_for_shader(s, primitive, data):
        assert primitive=='TRI_FAN'
        assert len(data['pos'])>=3
        if 'texCoord' in data:
            assert len(data['pos'])==len(data['texCoord'])
        created.append(data)
        return NS(draw=noop)
    with bpy.context.temp_override(window=window,area=area,region=region):
        scene=bpy.context.scene
        ob=bpy.context.object
        m=mat('Grid material with a long name '+('x'*40))
        ob.data.materials.append(m)
        cme.remember(scene,m)
        scene.cme_pinned.add().material=m
        with patch.dict(sys.modules,{'gpu':gpu,'blf':font,
                          'gpu_extras.batch':NS(batch_for_shader=batch_for_shader)}):
            grid=cme._GridRuntime(bpy.context)
            grid.cache[(m.name,m.as_pointer())]=(object(),192,192)
            # Blender's background default screen can be small; the overlay
            # uses the actual dimensions and skips when it cannot fit.
            assert region.width>=100 and region.height>=250,(region.width,region.height)
            grid.draw_grid()
            assert len(grid.hit)>0 and grid.bounds[2]>grid.bounds[0],grid.bounds
            grid.draw_grid()
            count=len(created)
            grid.draw_grid()
            assert len(created)==count,(len(created),count)
            print('PASS stable preview layout reuses batches:',len(grid.draw_batches))
            assert any('texCoord' in item for item in created)
            scene.cme_text_tiles=True
            grid.draw_grid()
            count=len(created)
            grid.draw_grid()
            assert len(created)==count
            print('PASS stable names-only layout reuses batches')
            grid.history_prepare()
            assert not grid.draw_batches
            grid.history_resume()
            grid.close()
            assert not grid.draw_batches
            print('PASS draw cache clears on undo preparation and close')
    cme.unregister()
if __name__=='__main__':
    main()
