# SPDX-License-Identifier: GPL-3.0-or-later
"""Windowed regression: immediate native sidebar hiding and editor restoration."""
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from blender_runtime import bpy, cme

cme.register()
assert cme._registration_complete
print("Testing docked transitions:", cme.CME_VERSION, flush=True)
win=bpy.context.window
properties=next(a for a in win.screen.areas if a.type=='PROPERTIES')
outliner=next(a for a in win.screen.areas if a.type=='OUTLINER')
view=next(a for a in win.screen.areas if a.type=='VIEW_3D')
global_before=(bpy.context.preferences.view.show_tooltips, bpy.context.preferences.system.use_region_overlap)
view_before=(view.spaces.active.show_region_ui,view.spaces.active.show_region_toolbar)
properties.spaces.active.context='MODIFIER'
# A shader host with deliberately visible sidebars, including a different
# area which must remain untouched. Reuse its RNA space after toggle.
def switch(area, kind, subtype):
    area.type=kind
    if area.ui_type!=subtype: area.ui_type=subtype
def flags(area):
    sp=area.spaces.active
    return (sp.show_region_ui,sp.show_region_toolbar)
def full_state(area):
    return [(r.type,r.width,r.height) for r in area.regions]
def setflags(area,value):
    with bpy.context.temp_override(window=win,area=None,region=None):
        area.spaces.active.show_region_ui=value[0]
        area.spaces.active.show_region_toolbar=value[1]
def op(area,name):
    header=next(r for r in area.regions if r.type=='HEADER')
    with bpy.context.temp_override(window=win,area=area,region=header):
        result=getattr(bpy.ops.cme,name)()
    assert result=={'FINISHED'},(name,result)
    print('OP',name,area.ui_type,full_state(area),flush=True)
def grid_for(area):
    return next((g for g in cme._grid_instances if g.area_key==area.as_pointer()),None)
checks=0
def hidden(area):
    global checks
    assert area.ui_type=='ShaderNodeTree',area.ui_type
    assert flags(area)==(False,False),flags(area)
    assert all(r.width<=2 or r.height<=2 for r in area.regions if r.type in {'UI','TOOLS'}),full_state(area)
    checks+=1
def drawn(area):
    g=grid_for(area)
    assert g and not g.closed and not g.first_draw and not getattr(g,'draw_failed',False)
    assert g.bounds[2]>g.bounds[0] and g.bounds[3]>g.bounds[1],g.bounds
    print('DRAWN',g.bounds,'capacity',g.capacity,flush=True)
def monitor(area,seconds=.6):
    # Assert immediate hidden state, then keep sampling through native redraws
    # and deferred launch. Allow slower CI runners to finish drawing.
    deadline = time.monotonic() + 8
    hidden(area)
    while True:
        g = grid_for(area)
        if g and not g.first_draw and not getattr(g, 'draw_failed', False):
            break
        assert time.monotonic() < deadline, 'Docked grid startup timed out'
        yield .035
        hidden(area)
    start = time.monotonic()
    while time.monotonic()-start < seconds:
        yield .035
        hidden(area)
    drawn(area)
def tests():
    # Keep an ordinary native Shader Editor beside the host, to ensure hiding
    # only affects the requested area.
    switch(outliner,'NODE_EDITOR','ShaderNodeTree')
    setflags(outliner,(True,True))
    yield .3
    assert flags(outliner)==(True,True)
    # First opening from Properties and repeated re-opening at a narrow width.
    for i in range(3):
        op(properties,'host_grid')
        yield from monitor(properties)
        assert flags(outliner)==(True,True)
        op(properties,'host_grid')
        assert properties.type=='PROPERTIES'
        assert properties.spaces.active.context=='MODIFIER'
        yield .1
    # Properties -> UV -> CME -> original Properties
    op(properties,'host_uv')
    assert properties.ui_type=='UV'
    yield .1
    op(properties,'host_grid')
    yield from monitor(properties)
    op(properties,'host_grid')
    assert properties.type=='PROPERTIES'
    assert properties.spaces.active.context=='MODIFIER'
    # Properties -> CME -> UV -> original Properties
    op(properties,'host_grid')
    yield from monitor(properties)
    op(properties,'host_uv')
    assert properties.ui_type=='UV'
    op(properties,'host_uv')
    assert properties.type=='PROPERTIES'
    # Close and reopen with shader as the original editor. Preserve all four
    # combinations of the two native visibility flags.
    switch(properties,'NODE_EDITOR','ShaderNodeTree')
    original_space=properties.spaces.active.as_pointer()
    for desired in [(True,True),(False,True),(True,False),(False,False)]:
        setflags(properties,desired)
        yield .15
        assert flags(properties)==desired
        op(properties,'host_grid')
        yield from monitor(properties)
        op(properties,'host_grid')
        assert properties.ui_type=='ShaderNodeTree'
        assert properties.spaces.active.as_pointer()==original_space
        assert flags(properties)==desired,(desired,flags(properties))
        yield .15
        assert flags(properties)==desired
    # Cancel an opening before delayed modal activation.
    setflags(properties,(True,True))
    op(properties,'host_grid')
    hidden(properties)
    op(properties,'host_grid')
    assert flags(properties)==(True,True)
    yield .2
    assert not cme._host_pending and not cme._grid_instances
    # Verify switching a much larger 3D viewport while leaving its native
    # toolbar and sidebar preferences unchanged on return.
    op(view,'host_grid')
    yield from monitor(view)
    op(view,'host_grid')
    assert view.type=='VIEW_3D'
    assert view_before==(view.spaces.active.show_region_ui,view.spaces.active.show_region_toolbar)
    # Verify a real Outliner origin, including the short-area geometry.
    switch(outliner,'OUTLINER','OUTLINER')
    yield .15
    op(outliner,'host_grid')
    hidden(outliner)
    yield .6
    hidden(outliner)
    assert grid_for(outliner) is not None
    op(outliner,'host_grid')
    assert outliner.type=='OUTLINER'
    switch(outliner,'NODE_EDITOR','ShaderNodeTree')
    assert flags(outliner)==(True,True)
    # Disable during active grid; restore previous editor and visible sidebar flags.
    op(properties,'host_grid')
    yield from monitor(properties)
    cme.unregister()
    assert flags(properties)==(True,True)
    assert not cme._host_pending and not cme._grid_instances
    assert flags(outliner)==(True,True)
    assert view_before==(view.spaces.active.show_region_ui,view.spaces.active.show_region_toolbar)
    assert global_before==(bpy.context.preferences.view.show_tooltips,bpy.context.preferences.system.use_region_overlap)
    print('PASS',checks,'live region checks; all transitions and native flags restored',flush=True)
it=tests()
def tick():
    try: return next(it)
    except StopIteration:
        print(f'CME_HOST_PASS {checks} live region checks', flush=True)
    except Exception:
        traceback.print_exc()
    bpy.ops.wm.quit_blender()
    return None
bpy.app.timers.register(tick,first_interval=2)
