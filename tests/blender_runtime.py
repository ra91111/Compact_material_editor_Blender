# SPDX-License-Identifier: GPL-3.0-or-later
"""Run inside Blender: blender -b --factory-startup --python-exit-code 1 -P tests/blender_runtime.py."""
import importlib.util
import pathlib
import sys

import bpy
import bmesh
import numpy as np

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("compact_material_editor", ROOT / "__init__.py",
                                              submodule_search_locations=[str(ROOT)])
cme = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = cme
spec.loader.exec_module(cme)

def ok(label):
    print("PASS", label, flush=True)

def finished(result):
    assert result == {'FINISHED'}, result

def mat(name):
    m = bpy.data.materials.new(name)
    if bpy.app.version < (5, 0, 0):
        m.use_nodes = True
    assert cme.principled(m)
    return m

def active(ob):
    for other in list(bpy.context.selected_objects):
        other.select_set(False)
    ob.select_set(True)
    bpy.context.view_layer.objects.active = ob
    bpy.context.view_layer.update()

def mesh_object(name, verts, faces):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    ob = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(ob)
    return ob

def main():
    cme.register()
    cme.register()
    assert cme._registration_complete
    ok("register/idempotent register")
    for ob in list(bpy.data.objects):
        bpy.data.objects.remove(ob, do_unlink=True)
    scene = bpy.context.scene
    a, b, d = [mat(n) for n in ("CME_Red", "CME_Blue", "CME_Pinned")]
    ob = mesh_object("Two islands", [(0,0,0),(1,0,0),(1,1,0),(0,1,0),
                                     (2,0,0),(3,0,0),(3,1,0),(2,1,0)],
                     [(0,1,2),(0,2,3),(4,5,6),(4,6,7)])
    ob.data.materials.append(a)
    cme.remember(scene, d)
    active(ob)
    assert a in cme.collect_scene_materials(scene)
    finished(bpy.ops.cme.action(action="PIN"))
    finished(bpy.ops.cme.action(action="HIDE_ALL_GRID"))
    assert cme.filtered(scene) == [d]
    finished(bpy.ops.cme.action(action="RESTORE_GRID"))
    scene.cme_search = "reD"
    assert cme.filtered(scene) == [a]
    scene.cme_search = ""
    ok("pin survives Hide All, restore and case-insensitive search")
    finished(bpy.ops.cme.drop_material(object_name=ob.name, material_name=b.name, face_index=0))
    assert [ob.material_slots[p.material_index].material.name for p in ob.data.polygons] == [b.name,b.name,a.name,a.name]
    assert bpy.ops.cme.drop_material(object_name=ob.name, material_name=b.name, face_index=0) == {'CANCELLED'}
    ok("linked drop changes only target island; no-op cancelled")
    bpy.context.scene.cme_active=d
    bpy.ops.object.mode_set(mode="EDIT")
    bm=bmesh.from_edit_mesh(ob.data)
    bm.faces.ensure_lookup_table()
    for f in bm.faces:
        f.select_set(False)
    bpy.context.tool_settings.mesh_select_mode=(False,False,True)
    bm.faces[2].select_set(True)
    bmesh.update_edit_mesh(ob.data)
    finished(bpy.ops.cme.assign_material(linked=True))
    bpy.ops.object.mode_set(mode="OBJECT")
    assert [ob.material_slots[p.material_index].material.name for p in ob.data.polygons] == [b.name,b.name,d.name,d.name]
    ok("linked Edit Mode assignment")
    copy=ob.copy()
    copy.name="Shared mesh"
    bpy.context.collection.objects.link(copy)
    assert ob.data==copy.data
    finished(bpy.ops.cme.drop_material(object_name=ob.name, material_name=a.name))
    assert ob.data!=copy.data and len(ob.material_slots)==1 and len(copy.material_slots)==3
    ok("whole-object drop preserves other mesh users")

    s=scene.cme_ao_bake
    s.samples=8
    s.domain='CORNER'
    s.channel='Red'
    s.smoothing=.5
    s.smooth_mode='CONNECTED'
    s.attribute='CME_AO'
    finished(bpy.ops.cme.bake_ao())
    values=np.empty(len(ob.data.loops)*4,dtype=np.float32)
    ob.data.color_attributes[s.attribute].data.foreach_get('color',values)
    values=values.reshape(-1,4)
    assert np.all(np.isfinite(values)) and np.all((values>=0)&(values<=1))
    ok("AO operator writes finite corner colors with smoothing")

    img=bpy.data.images.new("CME_ORM",width=4,height=4)
    img.colorspace_settings.name='Non-Color'
    shader=cme.principled(a)
    initial=shader.inputs['Metallic'].default_value
    cme._orm_apply(a,img,ao="Blue",rough="Red",metal="Green",refresh=False)
    assert shader.inputs['Roughness'].links[0].from_socket.name=="Red"
    assert shader.inputs['Metallic'].links[0].from_socket.name=="Green"
    cme._orm_apply(a,use_metal=False,refresh=False)
    assert not shader.inputs['Metallic'].is_linked and shader.inputs['Metallic'].default_value==initial
    ok("ORM remapping and metallic restoration")
    cme._ao_apply(a,img,.25)
    assert abs(cme._ao_mix_node(a).inputs[0].default_value-.25)<1e-6
    ok("AO texture node creation")
    for mode in ('ALPHA','RGB','RGBW','RGBWB','RGBAWB'):
        args={"blend_mode":mode,"material_name":"Blend_"+mode,"assign":False}
        if mode=='RGBAWB':
            args.update(mask_source='TEXTURE',mask_image=img.name)
        finished(bpy.ops.cme.vertex_blend(**args))
        blend=scene.cme_active
        assert blend.get('cme_vertex_blend_mode')==mode
        assert cme.principled(blend)
    ok("2–6 layer vertex/texture mask shader creation")

    # Constant displacement and generated geometry, with original unchanged.
    active(ob)
    ob.data.uv_layers.new(name='UVMap')
    disp_mat=mat('Displace')
    ob.data.materials.clear()
    ob.data.materials.append(disp_mat)
    tree=disp_mat.node_tree
    disp=tree.nodes.new('ShaderNodeDisplacement')
    disp.inputs['Height'].default_value=1
    disp.inputs['Midlevel'].default_value=.5
    disp.inputs['Scale'].default_value=.2
    tree.links.new(disp.outputs[0],cme._material_output(disp_mat).inputs['Displacement'])
    finished(bpy.ops.cme.bake_vertex_displacement(use_modifiers=False))
    result=bpy.context.object
    assert result!=ob and all(abs(v.co.z-.1)<1e-5 for v in result.data.vertices)
    assert all(v.co.z==0 for v in ob.data.vertices)
    ok("displacement operator makes independent mesh copy")

    # Native Blender undo must record consecutive drops independently. Re-resolve
    # RNA datablocks by name after undo/redo because Blender replaces them.
    name=ob.name
    names=(disp_mat.name, a.name, b.name)
    finished(bpy.ops.ed.undo_push(message="CME runtime history baseline"))
    for target in names[1:]:
        finished(bpy.ops.cme.drop_material(object_name=name, material_name=target))
    for target in (names[1],names[0]):
        finished(bpy.ops.ed.undo())
        assert bpy.data.objects[name].active_material.name==target
    for target in names[1:]:
        finished(bpy.ops.ed.redo())
        assert bpy.data.objects[name].active_material.name==target
    ok("consecutive native drop undo and redo")

    # Mixed face sizes and ring topology, including exact wraparound.
    test=mesh_object("Mixed rings", [(0,0,0),(1,0,0),(1,1,0),(0,1,0),
                                     (2,0,0),(3,0,0),(3,1,0)],
                     [(0,1,2,3),(4,5,6)])
    pairs=cme.bake_ao._smooth_pairs(test.data,'CORNER','FACE')
    assert pairs.tolist()==[[0,1],[1,2],[2,3],[3,0],[4,5],[5,6],[6,4]]
    ok("exact AO face corner adjacency for mixed polygons")
    cme.unregister()
    cme.register()
    cme.unregister()
    assert not cme._registration_complete
    assert not hasattr(bpy.types.Scene,'cme_active')
    assert cme._preview_cache_updates not in bpy.app.handlers.depsgraph_update_post
    ok("unregister/re-register removes handlers/properties")
    print("ALL RUNTIME CHECKS PASSED", bpy.app.version_string,flush=True)

if __name__ == "__main__":
    main()
