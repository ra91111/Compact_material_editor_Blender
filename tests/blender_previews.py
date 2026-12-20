# SPDX-License-Identifier: GPL-3.0-or-later
"""Preview scheduling in Blender with a controlled native render backend."""
import sys
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace as NS
sys.path.insert(0,str(Path(__file__).resolve().parent))
from blender_runtime import cme, bpy, mat

cme.register()
scene=bpy.context.scene
a=mat("Textured")
a.node_tree.nodes.new('ShaderNodeTexImage')
b=mat("Simple")
assert cme._complex_preview(a)
scene.cme_active=a
scene.cme_delayed_preview=True
keys=[(m.name,m.as_pointer()) for m in (a,b)]
ka,kb=keys
jobs=[]
def proxy(m):
    return NS(as_pointer=m.as_pointer,is_editable=True,preview=m.preview,
              preview_ensure=lambda:None,asset_generate_preview=lambda:jobs.append(m.name))
grid=NS(scene=scene,requested={ka[1]:40},dirty_previews={},native_stamps={},
        manual_previews=set(),retry={},preview_queue=keys,last_preview_request=0,hover_name=None)
def tick(t):
    cme._GridRuntime.request_next_preview(grid,bpy.context,t)
with patch.object(cme,'bpy',NS(data=NS(materials={m.name:proxy(m) for m in (a,b)}))), \
     patch.object(cme,'_native_render_busy',return_value=False) as busy, \
     patch.object(cme,'_auto_native_previews',return_value=True) as auto:
    cme._mark_grid_preview_dirty(grid,a,ka,10)
    assert ka[1] not in grid.requested
    tick(10.05)
    assert jobs==[b.name]
    tick(10.4)
    assert jobs==[b.name]  # global launch grace
    busy.return_value=True
    tick(10.9)
    assert jobs==[b.name]  # native preview job running
    busy.return_value=False
    tick(11.0)
    assert jobs==[b.name,a.name]
    print('PASS complex material refresh and independent queue')
    cme._mark_grid_preview_dirty(grid,a,ka,11)
    cme._mark_grid_preview_dirty(grid,a,ka,11.2)
    tick(11.4)
    assert len(jobs)==2
    tick(11.8)
    assert jobs==[b.name,a.name,a.name]
    print('PASS debounce and stale cooldown reset')
    auto.return_value=False
    cme._mark_grid_preview_dirty(grid,a,ka,12)
    tick(13)
    assert len(jobs)==3
    cme._mark_grid_preview_dirty(grid,a,ka,14,manual=True)
    tick(14)
    assert len(jobs)==4 and ka not in grid.manual_previews
    print('PASS manual refresh bypasses opt-out and delay')
    scene.cme_text_tiles=True
    cme._mark_grid_preview_dirty(grid,a,ka,15,manual=True)
    tick(15)
    assert len(jobs)==4
    scene.cme_text_tiles=False
    tick(16)
    assert len(jobs)==5
    print('PASS names-only mode pauses preview requests')
    cme._pause_preview_requests(16, 2)
    cme._mark_grid_preview_dirty(grid,a,ka,16.1,manual=True)
    tick(17.5)
    assert len(jobs)==5
    pending=object(); cme._viewport_pending.add(pending)
    tick(18.5)
    assert len(jobs)==5
    cme._viewport_pending.remove(pending)
    tick(18.6)
    assert len(jobs)==6
    print('PASS global viewport cooldown and pending-action priority')
# Large-scene policy is evaluated using actual Blender datablocks.
heavy=bpy.data.scenes.new("CME QA Heavy")
for i in range(500):
    heavy.collection.objects.link(bpy.data.objects.new("QA Empty", None))
assert cme._heavy_preview_scene(heavy)
assert not cme._heavy_preview_scene(scene)
with patch.object(cme, 'cme_prefs', return_value=NS(auto_native_previews=True,safe_large_scene_previews=True)):
    assert cme._auto_native_previews(scene)
    assert not cme._auto_native_previews(heavy)
with patch.object(cme, 'cme_prefs', return_value=NS(auto_native_previews=True,safe_large_scene_previews=False)):
    assert cme._auto_native_previews(heavy)
print('PASS large-scene protection and preference opt-out')
cme.unregister()
