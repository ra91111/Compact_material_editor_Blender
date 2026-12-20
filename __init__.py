# SPDX-License-Identifier: GPL-3.0-or-later
import bpy
import bmesh
from collections import OrderedDict
from array import array
from time import monotonic
from pathlib import Path
import tomllib

# Read once at import; never access the filesystem during drawing.
try:
    with Path(__file__).with_name("blender_manifest.toml").open("rb") as _manifest_file:
        CME_VERSION = str(tomllib.load(_manifest_file)["version"])
except (OSError, ValueError, KeyError):
    CME_VERSION = "unknown"

from bpy.props import IntProperty, PointerProperty, CollectionProperty, BoolProperty
from bpy.types import Operator, Panel, PropertyGroup

def page_size(scene):
    return scene.cme_columns * scene.cme_rows

def selected(scene):
    return [x.material for x in scene.cme_selection if x.material]

def choose(scene, mat, extend=False, span=False):
    old = selected(scene)
    if span and scene.cme_active:
        mats = filtered(scene)
        if scene.cme_active in mats and mat in mats:
            a,b = sorted((mats.index(scene.cme_active), mats.index(mat)))
            old = list(dict.fromkeys(old + mats[a:b+1]))
        else: old = [mat]
    elif extend:
        old = [m for m in old if m != mat] if mat in old else old + [mat]
    else: old = [mat]
    scene.cme_selection.clear()
    for m in old: scene.cme_selection.add().material = m
    scene.cme_active = mat if mat in old else (old[-1] if old else None)


def select_material_users(context, materials):
    if context.mode != 'OBJECT':
        return
    targets = set(materials)
    layer = context.view_layer
    first = None
    active_matches = False
    for ob in layer.objects:
        if ob.hide_select or not ob.visible_get(view_layer=layer):
            continue
        matches = bool(targets) and any(slot.material in targets for slot in ob.material_slots)
        if ob.select_get(view_layer=layer) != matches:
            ob.select_set(matches, view_layer=layer)
        if matches:
            if first is None: first = ob
            if ob == layer.objects.active: active_matches = True
    if not active_matches:
        layer.objects.active = first


def _object_selection_snapshot(context):
    objects = tuple(context.selected_objects or ())
    active = context.view_layer.objects.active
    key = (frozenset(ob.as_pointer() for ob in objects),
           active.as_pointer() if active else 0)
    return key, objects, active


def auto_select_users(context):
    if context.scene.cme_auto_select_users:
        select_material_users(context, selected(context.scene))
        # Do not let the reverse synchronization expand a deliberate grid selection.
        key, _, _ = _object_selection_snapshot(context)
        for grid in _grid_instances:
            try:
                if grid.scene == context.scene:
                    grid.object_selection_key = key
            except (ReferenceError, RuntimeError):
                grid.close()


def slots(scene):
    return scene.cme_slots

# Short-lived cache avoids repeated full-scene scans during UI redraws.
_material_cache = {}
def invalidate_materials():
    _material_cache.clear()

def collect_scene_materials(scene):
    # Scene.objects includes hidden and excluded objects. Follow collection
    # instances as well, including nested instances not linked directly.
    objects = list(scene.objects)
    seen_objects, seen_collections, found = set(), set(), set()
    while objects:
        ob = objects.pop()
        if ob in seen_objects: continue
        seen_objects.add(ob)
        found.update(slot.material for slot in ob.material_slots if slot.material)
        collection = ob.instance_collection if ob.instance_type == 'COLLECTION' else None
        if collection and collection not in seen_collections:
            seen_collections.add(collection)
            objects.extend(collection.all_objects)
    return found

class CME_OT_scene_backface_culling(Operator):
    bl_idname = 'cme.scene_backface_culling'
    bl_label = 'Toggle Scene Backface Culling'
    bl_description = 'Toggle viewport and Workbench render backface culling and apply it to all editable scene materials'
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return bool(context.area and context.area.type == 'VIEW_3D' and context.scene)

    def execute(self, context):
        if not _viewport_edit_begin():
            self.report({'WARNING'}, 'Wait for the current Blender preview/render job before changing culling')
            return {'CANCELLED'}
        shading = context.area.spaces.active.shading
        enabled = not shading.show_backface_culling
        materials = collect_scene_materials(context.scene)
        try:
            for ob in context.evaluated_depsgraph_get().objects:
                materials.update(slot.material.original for slot in ob.material_slots if slot.material)
        except (RuntimeError, ReferenceError, AttributeError):
            pass
        changed = skipped = 0
        for mat in materials:
            if not mat.is_editable or not hasattr(mat, 'use_backface_culling'):
                skipped += 1
                continue
            try:
                if mat.use_backface_culling != enabled:
                    # The RNA setter already tags the material. Avoid a second
                    # dependency-graph invalidation for each material.
                    mat.use_backface_culling = enabled
                    changed += 1
            except (RuntimeError, AttributeError, TypeError):
                skipped += 1
        shading.show_backface_culling = enabled
        context.scene.display.shading.show_backface_culling = enabled
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                area.tag_redraw()
        _viewport_edit_end()
        self.report({'INFO'}, f"Backface culling {'ON' if enabled else 'OFF'}: {changed} materials changed, {skipped} skipped; Workbench synchronized")
        return {'FINISHED'}


def scene_materials(scene):
    key = scene.as_pointer()
    now = monotonic()
    cached = _material_cache.get(key)
    if cached and now - cached[0] < 2.0:
        try:
            if all(m.name for m in cached[1]): return cached[1]
        except ReferenceError: pass
    found = collect_scene_materials(scene)
    found.update(slot.material for slot in slots(scene) if slot.material)
    found.update(slot.material for slot in scene.cme_pinned if slot.material)
    result = sorted(found, key=lambda m: (m.name.casefold(), m.name))
    if len(_material_cache) >= 16: _material_cache.clear()
    _material_cache[key] = (now, result)
    return result

def _retain_slot_materials(scene, objects):
    existing = {slot.material for slot in slots(scene) if slot.material}
    for ob in objects:
        for slot in ob.material_slots:
            mat = slot.material
            if mat and mat not in existing:
                slots(scene).add().material = mat
                existing.add(mat)


def material(scene):
    return scene.cme_active

def remember(scene, mat):
    for i in reversed(range(len(scene.cme_hidden_grid))):
        if scene.cme_hidden_grid[i].material == mat: scene.cme_hidden_grid.remove(i)
    if not any(slot.material == mat for slot in slots(scene)):
        slots(scene).add().material = mat
    choose(scene, mat)

def pick_selected_mesh_materials(context):
    scene = context.scene
    objects = [ob for ob in (context.selected_objects or ()) if ob.type == 'MESH']
    mats = list(dict.fromkeys(slot.material for ob in objects
                             for slot in ob.material_slots if slot.material))
    if not mats:
        return []
    targets = set(mats)
    for i in reversed(range(len(scene.cme_hidden_grid))):
        if scene.cme_hidden_grid[i].material in targets:
            scene.cme_hidden_grid.remove(i)
    existing = {slot.material for slot in slots(scene) if slot.material}
    for mat in mats:
        if mat not in existing:
            slots(scene).add().material = mat
    scene.cme_filter = 'ALL'
    scene.cme_search = ''
    active = context.view_layer.objects.active
    primary = active.active_material if active in objects else None
    if primary not in targets:
        primary = mats[0]
    scene.cme_selection.clear()
    for mat in mats:
        scene.cme_selection.add().material = mat
    scene.cme_active = primary
    invalidate_materials()
    scene.cme_page = 0
    return mats


def principled(mat):
    if not mat or not mat.node_tree or (bpy.app.version < (5, 0, 0) and not mat.use_nodes):
        return None
    output = _material_output(mat)
    surface = output.inputs.get('Surface') if output else None
    if surface is None or not surface.is_linked:
        return next((n for n in mat.node_tree.nodes if n.type == 'BSDF_PRINCIPLED'), None)
    queue = [link.from_node for link in surface.links]
    seen = set()
    while queue and len(seen) < 128:
        node = queue.pop(0)
        key = node.as_pointer()
        if key in seen: continue
        seen.add(key)
        if node.type == 'BSDF_PRINCIPLED': return node
        queue.extend(link.from_node for sock in node.inputs
                     if sock.type == 'SHADER' or node.type == 'REROUTE' for link in sock.links)
    return None

class CME_Slot(PropertyGroup):
    material: PointerProperty(type=bpy.types.Material)

class CME_OT_action(Operator):
    bl_idname = 'cme.action'
    bl_label = 'Material Slot Action'
    bl_options = {'REGISTER', 'UNDO'}
    action: bpy.props.EnumProperty(items=[(x,x.title(), '') for x in ('SELECT','NEW','PICK','ASSIGN','CLEAR','DUPLICATE','SELECT_USERS','IMPORT_OBJECT','PICK_SCENE','PICK_PROJECT','PREV','NEXT','REMOVE','ALL','NONE','FAVORITE','PIN','HIDE_GRID','HIDE_ALL_GRID','RESTORE_GRID')])
    material_name: bpy.props.StringProperty()

    extend: BoolProperty(options={'SKIP_SAVE'})
    span: BoolProperty(options={'SKIP_SAVE'})

    def invoke(self, context, event):
        if self.action == 'ASSIGN':
            return bpy.ops.cme.assign_material('INVOKE_DEFAULT')
        self.extend = event.ctrl
        self.span = event.shift
        return self.execute(context)

    def execute(self, context):
        scene = context.scene
        mat = material(scene)
        obj = context.object
        if self.action == 'SELECT':
            target = bpy.data.materials.get(self.material_name)
            if target is None:
                return {'CANCELLED'}
            choose(scene, target, self.extend, self.span)
            auto_select_users(context)
            if context.area:
                context.area.tag_redraw()
            return {'FINISHED'}
        if self.action == 'PIN':
            targets = set(selected(scene) or ([mat] if mat else []))
            if not targets: return {'CANCELLED'}
            pinned = {slot.material for slot in scene.cme_pinned if slot.material}
            if targets <= pinned:
                for i in reversed(range(len(scene.cme_pinned))):
                    if scene.cme_pinned[i].material in targets: scene.cme_pinned.remove(i)
            else:
                for m in targets - pinned: scene.cme_pinned.add().material = m
                for i in reversed(range(len(scene.cme_hidden_grid))):
                    if scene.cme_hidden_grid[i].material in targets: scene.cme_hidden_grid.remove(i)
            invalidate_materials()
            if context.area: context.area.tag_redraw()
            return {'FINISHED'}
        if self.action == 'FAVORITE':
            toggle_favorite(scene, mat)
            return {'FINISHED'}
        if self.action in {'HIDE_GRID', 'HIDE_ALL_GRID', 'RESTORE_GRID'}:
            if self.action == 'RESTORE_GRID':
                scene.cme_hidden_grid.clear()
            else:
                if self.action == 'HIDE_ALL_GRID':
                    targets = set(bpy.data.materials if scene.cme_project_scope else scene_materials(scene))
                    targets -= {slot.material for slot in scene.cme_hidden_grid if slot.material}
                else:
                    targets = set(selected(scene) or ([mat] if mat else [])) & set(filtered(scene))
                targets -= {slot.material for slot in scene.cme_pinned if slot.material}
                if not targets: return {'CANCELLED'}
                hidden = {slot.material for slot in scene.cme_hidden_grid if slot.material}
                for target in targets - hidden:
                    scene.cme_hidden_grid.add().material = target
                remaining = [m for m in selected(scene) if m not in targets]
                scene.cme_selection.clear()
                for m in remaining: scene.cme_selection.add().material = m
                if mat in targets: scene.cme_active = remaining[-1] if remaining else None
                self.report({'INFO'}, f'Removed {len(targets)} material(s) from grid only')
            scene.cme_page = 0
            for window in context.window_manager.windows:
                for area in window.screen.areas: area.tag_redraw()
            return {'FINISHED'}
        if self.action == 'PICK_PROJECT':
            scene.cme_hidden_grid.clear()
            scene.cme_project_scope = True
            scene.cme_filter = 'ALL'
            scene.cme_search = ''
            scene.cme_page = 0
            invalidate_materials()
            for window in context.window_manager.windows:
                for area in window.screen.areas: area.tag_redraw()
            self.report({'INFO'}, f'Found {len(bpy.data.materials)} project materials')
            return {'FINISHED'}
        if self.action == 'PICK_SCENE':
            scene.cme_hidden_grid.clear()
            scene.cme_project_scope = False
            scene.cme_filter = 'ALL'
            found = collect_scene_materials(scene)
            # Include material slots produced by evaluated modifiers/instances.
            # Do not evaluate hidden geometry or create temporary meshes.
            try:
                for ob in context.evaluated_depsgraph_get().objects:
                    found.update(slot.material.original for slot in ob.material_slots if slot.material)
            except (RuntimeError, ReferenceError, AttributeError):
                pass
            # Remember evaluated-only materials so the normal grid can show them.
            existing = set(scene_materials(scene))
            for m in sorted(found-existing, key=lambda m: m.name.casefold()):
                slots(scene).add().material = m
            scene.cme_search = ''
            scene.cme_page = 0
            invalidate_materials()
            for window in context.window_manager.windows:
                for area in window.screen.areas: area.tag_redraw()
            self.report({'INFO'}, f'Found {len(found)} scene materials')
            return {'FINISHED'}
        if self.action in {'ALL','NONE'}:
            scene.cme_selection.clear()
            mats = filtered(scene) if self.action == 'ALL' else []
            for m in mats: scene.cme_selection.add().material = m
            scene.cme_active = mats[0] if mats else None
            auto_select_users(context)
            return {'FINISHED'}
        if self.action in {'PREV','NEXT'}:
            total = len(filtered(scene))
            page = min(scene.cme_page, max(0,(total-1)//page_size(scene)))
            scene.cme_page = max(0,min(max(0,(total-1)//page_size(scene)),page + (1 if self.action == 'NEXT' else -1)))
            return {'FINISHED'}
        if self.action == 'NEW':
            mat = bpy.data.materials.new('Material')
            if bpy.app.version < (5, 0, 0): mat.use_nodes = True
            remember(scene, mat)
            invalidate_materials()
            # Reuse the normal assignment workflow, including multi-slot confirmation.
            if context.mode == 'OBJECT':
                has_targets = any(hasattr(o.data, 'materials') and o.data.is_editable
                                  for o in context.selected_editable_objects)
            elif context.mode == 'EDIT_MESH':
                has_targets = any(o.type == 'MESH' and o.data.is_editable and
                                  any(f.select and not f.hide for f in bmesh.from_edit_mesh(o.data).faces)
                                  for o in context.objects_in_mode_unique_data)
            else:
                has_targets = False
            if has_targets and bpy.ops.cme.assign_material.poll():
                bpy.ops.cme.assign_material('INVOKE_DEFAULT')
            return {'FINISHED'}
        elif self.action == 'PICK':
            mats = pick_selected_mesh_materials(context)
            if not mats:
                if not obj or not obj.active_material:
                    self.report({'WARNING'}, 'No selected materials')
                    return {'CANCELLED'}
                remember(scene, obj.active_material)
            else:
                self.report({'INFO'}, f'Picked {len(mats)} material(s) from selected meshes')
        elif self.action == 'CLEAR':
            for i in reversed(range(len(slots(scene)))):
                if slots(scene)[i].material == mat: slots(scene).remove(i)
            scene.cme_active = None
            scene.cme_selection.clear()
        elif self.action == 'DUPLICATE':
            if not mat: return {'CANCELLED'}
            remember(scene, mat.copy())
        elif self.action == 'IMPORT_OBJECT':
            if not obj: return {'CANCELLED'}
            if obj.active_material: remember(scene, obj.active_material)
        elif self.action == 'REMOVE':
            if not mat or context.mode != 'OBJECT': return {'CANCELLED'}
            targets = set(selected(scene) or [mat])
            count = 0
            for ob in context.selected_editable_objects:
                if not hasattr(ob.data, 'materials') or not ob.data.is_editable: continue
                if ob.data.users > 1:
                    if not any(s.material in targets for s in ob.material_slots): continue
                    ob.data = ob.data.copy()
                for i in reversed(range(len(ob.material_slots))):
                    if ob.material_slots[i].material not in targets: continue
                    ob.active_material_index = i
                    with context.temp_override(object=ob, active_object=ob):
                        if bpy.ops.object.material_slot_remove.poll():
                            bpy.ops.object.material_slot_remove()
                            count += 1
            self.report({'INFO'}, f'Removed {count} material slots from selected objects')
        elif self.action == 'ASSIGN':
            return bpy.ops.cme.assign_material('INVOKE_DEFAULT')
        elif self.action == 'SELECT_USERS':
            if not mat or context.mode != 'OBJECT': return {'CANCELLED'}
            select_material_users(context, selected(scene) or [mat])
        invalidate_materials()
        return {'FINISHED'}


def _linked_faces(seeds):
    seen = set(seeds)
    visited_vertices = set()
    pending = list(seen)
    while pending:
        face = pending.pop()
        for vert in face.verts:
            # Visit each vertex fan once, even on high-valence/non-manifold
            # geometry. Connectivity and hidden-face behavior are unchanged.
            if vert in visited_vertices:
                continue
            visited_vertices.add(vert)
            for other in vert.link_faces:
                if not other.hide and other not in seen:
                    seen.add(other)
                    pending.append(other)
    return seen


class CME_OT_assign_material(Operator):
    bl_idname = 'cme.assign_material'
    bl_label = 'Assign Material to Selected Objects'
    bl_description = 'Assign active palette material; confirm before replacing multiple slots'
    bl_options = {'UNDO'}
    target_uid: bpy.props.StringProperty(default='', options={'HIDDEN', 'SKIP_SAVE'})
    target_name: bpy.props.StringProperty(default='', options={'HIDDEN', 'SKIP_SAVE'})
    dialog_pending: BoolProperty(default=False, options={'HIDDEN', 'SKIP_SAVE'})
    linked: BoolProperty(default=False, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return bool(getattr(getattr(context, 'scene', None), 'cme_active', None) and getattr(context, 'mode', None) in {'OBJECT','EDIT_MESH'})

    def invoke(self, context, event):
        mat = material(context.scene)
        if mat is None: return {'CANCELLED'}
        self.target_uid = str(mat.session_uid)
        self.target_name = mat.name
        self.dialog_pending = False
        self.linked = self.linked or event.shift
        if self.linked: return self.execute(context)
        if context.mode == 'OBJECT' and any(len(o.material_slots)>1 for o in context.selected_editable_objects):
            self.dialog_pending = True
            return context.window_manager.invoke_props_dialog(
                self, width=460, title='Confirm Material Replacement',
                confirm_text='Replace All Slots', cancel_default=True)
        return self.execute(context)

    def resolve_target(self, context):
        if not self.target_uid:
            return material(context.scene)
        mat = bpy.data.materials.get(self.target_name)
        if mat is not None and str(mat.session_uid) == self.target_uid:
            return mat
        return next((m for m in bpy.data.materials if str(m.session_uid) == self.target_uid), None)

    def draw(self, context):
        mat = self.resolve_target(context)
        self.layout.label(text='Replace all material slots on selected objects?', icon='ERROR')
        self.layout.label(text='New material: ' + (mat.name if mat else 'Unavailable'))
        self.layout.label(text='All faces will use this material. Other objects are preserved.')

    def execute(self, context):
        allowed = self.dialog_pending
        self.dialog_pending = False
        mat = self.resolve_target(context)
        if mat is None:
            self.report({'WARNING'}, 'Target material is no longer available')
            return {'CANCELLED'}
        if self.linked and context.mode != 'EDIT_MESH':
            self.report({'INFO'}, 'Select faces in Edit Mode for linked assignment, or Shift-drag onto a mesh')
            return {'CANCELLED'}
        if context.mode == 'EDIT_MESH':
            for ob in context.objects_in_mode_unique_data:
                if ob.type != 'MESH' or not ob.data.is_editable: continue
                bm = bmesh.from_edit_mesh(ob.data)
                faces = [f for f in bm.faces if f.select and not f.hide]
                if not faces: continue
                if self.linked: faces = _linked_faces(faces)
                idx = next((i for i,slot in enumerate(ob.material_slots) if slot.material == mat), -1)
                if idx < 0:
                    ob.data.materials.append(mat)
                    idx = len(ob.material_slots)-1
                for f in faces: f.material_index = idx
                bmesh.update_edit_mesh(ob.data, loop_triangles=False, destructive=False)
        elif context.mode == 'OBJECT':
            objects = [o for o in context.selected_editable_objects if hasattr(o.data,'materials') and o.data.is_editable]
            if any(len(o.material_slots)>1 for o in objects) and not allowed:
                self.report({'WARNING'}, 'Use Assign to confirm replacement of multiple material slots')
                return {'CANCELLED'}
            for ob in objects:
                if len(ob.material_slots)==1 and ob.material_slots[0].material == mat: continue
                if ob.data.users > 1: ob.data = ob.data.copy()
                if len(ob.material_slots)==1:
                    ob.material_slots[0].material = mat
                else:
                    ob.data.materials.clear()
                    ob.data.materials.append(mat)
                    ob.material_slots[0].material = mat
                ob.active_material_index = 0
        else: return {'CANCELLED'}
        invalidate_materials()
        return {'FINISHED'}

class CME_OT_remove_all_materials(Operator):
    bl_idname = 'cme.remove_all_materials'
    bl_label = 'Clear All Slots from Selected Objects'
    bl_description = 'Clear every material slot on selected objects without deleting material datablocks'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and bool(context.selected_editable_objects)

    def invoke(self, context, event):
        if not any(len(ob.material_slots) for ob in context.selected_editable_objects):
            self.report({'INFO'}, 'Selected objects have no material slots')
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(
            self, width=420, title='Clear All Slots',
            confirm_text='Remove All Slots', cancel_default=True)

    def draw(self, context):
        self.layout.label(text='Clear all material slots on selected objects?', icon='ERROR')
        self.layout.label(text='Materials remain in the Blender file.')
        self.layout.label(text='Unselected objects are not modified.')

    def execute(self, context):
        if context.mode != 'OBJECT': return {'CANCELLED'}
        objects = tuple(context.selected_editable_objects)
        changed = skipped = count = 0
        for ob in objects:
            data = ob.data
            if not hasattr(data, 'materials') or not len(ob.material_slots): continue
            if not data.is_editable:
                skipped += 1
                continue
            try:
                # Preserve all other users, including objects outside this scene.
                if data.users > 1:
                    ob.data = data.copy()
                n = len(ob.material_slots)
                _retain_slot_materials(context.scene, (ob,))
                ob.data.materials.clear()
                ob.active_material_index = 0
                count += n
                changed += 1
            except (RuntimeError, TypeError, AttributeError, ReferenceError):
                skipped += 1
        invalidate_materials()
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                area.tag_redraw()
        self.report({'WARNING'} if skipped else {'INFO'},
                    f'Cleared {count} slots on {changed} objects' + (f'; skipped {skipped} read-only or unsupported objects' if skipped else ''))
        return {'FINISHED'} if changed else {'CANCELLED'}


def _slot_object(context):
    ob = context.view_layer.objects.active if context.view_layer else None
    if ob is None or not ob.is_editable or not hasattr(ob.data, 'materials'):
        return None
    return ob


# Track only pins created by this add-on, not manually pinned editors.
_auto_shader_pins = {}


def _shader_context_key(window):
    ob = window.view_layer.objects.active
    mat = ob.active_material if ob else None
    return (ob.as_pointer() if ob else 0,
            ob.active_material_index if ob else -1,
            mat.as_pointer() if mat else 0)


def _release_shader_pins(force=False):
    if not _auto_shader_pins: return
    live = set()
    for window in bpy.context.window_manager.windows:
        key = _shader_context_key(window)
        for area in window.screen.areas:
            if area.type != 'NODE_EDITOR': continue
            space = area.spaces.active
            ptr = space.as_pointer()
            if ptr not in _auto_shader_pins: continue
            live.add(ptr)
            previous, tree_ptr = _auto_shader_pins[ptr]
            tree = space.node_tree
            if not space.pin or not tree or tree.as_pointer() != tree_ptr:
                _auto_shader_pins.pop(ptr, None)
            elif force or key != previous:
                space.pin = False
                area.tag_redraw()
                _auto_shader_pins.pop(ptr, None)
    for ptr in set(_auto_shader_pins) - live:
        _auto_shader_pins.pop(ptr, None)


def _show_material_in_shader(context, mat):
    tree = mat.node_tree if mat else None
    for window in context.window_manager.windows:
        if window.scene != context.scene: continue
        ob = window.view_layer.objects.active
        native = ob.active_material if ob else None
        for area in window.screen.areas:
            if area.type != 'NODE_EDITOR': continue
            space = area.spaces.active
            if space.tree_type != 'ShaderNodeTree' or space.shader_type != 'OBJECT': continue
            ptr = space.as_pointer()
            try:
                if tree is None or mat == native:
                    space.pin = False
                    _auto_shader_pins.pop(ptr, None)
                else:
                    space.pin = True
                    if space.node_tree != tree or space.edit_tree != tree:
                        space.node_tree = tree
                        space.path.start(tree)
                    _auto_shader_pins[ptr] = (_shader_context_key(window), tree.as_pointer())
                area.tag_redraw()
            except (RuntimeError, TypeError, ValueError, AttributeError) as exc:
                print('Compact Material Editor: Shader Editor sync:', exc)


def _activate_shader_slot(context, ob, index):
    if not ob or not 0 <= index < len(ob.material_slots):
        return
    ob.active_material_index = index
    _show_material_in_shader(context, ob.material_slots[index].material)
    for window in context.window_manager.windows:
        if window.scene == context.scene:
            for area in window.screen.areas:
                if area.type in {'PROPERTIES', 'VIEW_3D'}:
                    area.tag_redraw()


def _follow_grid_material_in_shader(context, mat):
    # Do not change the destination slot just to inspect a grid material.
    _show_material_in_shader(context, mat)


class CME_OT_assign_grid_slot(Operator):
    bl_idname = 'cme.assign_grid_slot'
    bl_label = 'Assign Grid Material to Selected Slot'
    bl_description = 'Replace the active object slot material without changing face material indices'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        ob = _slot_object(context)
        return bool(ob and context.mode == 'OBJECT' and ob.data.is_editable
                    and 0 <= ob.active_material_index < len(ob.material_slots)
                    and material(context.scene))

    def execute(self, context):
        ob = _slot_object(context)
        mat = material(context.scene)
        index = ob.active_material_index
        try:
            # Object-linked slots are already local. Data-linked slots need
            # a private datablock to avoid modifying other objects.
            if ob.material_slots[index].link == 'DATA' and ob.data.users > 1:
                ob.data = ob.data.copy()
            ob.material_slots[index].material = mat
        except (RuntimeError, TypeError, AttributeError) as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        _show_material_in_shader(context, mat)
        invalidate_materials()
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                area.tag_redraw()
        return {'FINISHED'}


_rename_dialog_windows = set()


class CME_OT_rename_slot_material(Operator):
    bl_idname = 'cme.rename_slot_material'
    bl_label = 'Rename Material'
    bl_description = 'Rename the material datablock in the clicked slot'
    bl_options = {'UNDO', 'INTERNAL'}

    material_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    material_uid: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    new_name: bpy.props.StringProperty(name='Material Name', options={'SKIP_SAVE'})

    def _target(self):
        mat = bpy.data.materials.get(self.material_name)
        if mat is not None and str(mat.session_uid) == self.material_uid and mat.is_editable:
            return mat
        return None

    def invoke(self, context, event):
        mat = self._target()
        if mat is None:
            self.report({'WARNING'}, 'Material is no longer available or editable')
            return {'CANCELLED'}
        self.new_name = mat.name
        self._rename_window_key = context.window.as_pointer()
        _rename_dialog_windows.add(self._rename_window_key)
        try:
            result = context.window_manager.invoke_props_dialog(self, width=360)
        except Exception:
            self.cancel(context)
            raise
        if 'RUNNING_MODAL' not in result:
            self.cancel(context)
        return result

    def cancel(self, context):
        _rename_dialog_windows.discard(getattr(self, '_rename_window_key', None))

    def draw(self, context):
        self.layout.prop(self, 'new_name', text='Name')
        self.layout.label(text='Renames this material for all its users.', icon='INFO')

    def execute(self, context):
        self.cancel(context)
        mat = self._target()
        name = self.new_name.strip()
        if mat is None or not name:
            self.report({'WARNING'}, 'Choose an editable material and a non-empty name')
            return {'CANCELLED'}
        try:
            mat.name = name
        except (RuntimeError, ReferenceError, TypeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        invalidate_materials()
        for grid in list(_grid_instances):
            grid.redraw()
        return {'FINISHED'}


class CME_OT_edit_material_slot(Operator):
    bl_idname = 'cme.edit_material_slot'
    bl_label = 'Edit Material Slot'
    bl_options = {'UNDO'}
    action: bpy.props.EnumProperty(items=[('ADD','Add Slot','Add an empty material slot'), ('REMOVE','Remove Slot','Remove the active material slot'), ('CLEAR','Clear All Slots','Remove all slots from the active object, keeping materials in the grid')])

    @classmethod
    def poll(cls, context):
        ob = _slot_object(context)
        return bool(ob and ob.data.is_editable and context.mode == 'OBJECT')

    def execute(self, context):
        ob = _slot_object(context)
        if not ob or (self.action in {'REMOVE','CLEAR'} and not len(ob.material_slots)):
            return {'CANCELLED'}
        op = bpy.ops.object.material_slot_add if self.action == 'ADD' else bpy.ops.object.material_slot_remove
        if self.action != 'CLEAR' and not op.poll():
            self.report({'WARNING'}, 'Material slots are unavailable in this context')
            return {'CANCELLED'}
        try:
            # Keep changes local to the active object when mesh data is shared.
            if ob.data.users > 1:
                ob.data = ob.data.copy()
            if self.action in {'REMOVE','CLEAR'}:
                _retain_slot_materials(context.scene, (ob,))
            if self.action == 'CLEAR':
                ob.data.materials.clear()
                ob.active_material_index = 0
                context.scene.cme_filter = 'ALL'
                context.scene.cme_search = ''
                context.scene.cme_page = 0
                self.report({'INFO'}, 'Cleared slots; materials kept in grid')
            else:
                result = op('EXEC_DEFAULT')
                if 'FINISHED' not in result:
                    return {'CANCELLED'}
        except (RuntimeError, TypeError, AttributeError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        invalidate_materials()
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                area.tag_redraw()
        return {'FINISHED'}


def draw_material_slots(layout, context):
    box = layout.box()
    ob = _slot_object(context)
    box.label(text='Material Slots' + (' — ' + ob.name if ob else ''), icon='MATERIAL')
    if not ob:
        box.label(text='Select an editable object', icon='INFO')
        return
    row = box.row()
    row.template_list('MATERIAL_UL_matslots', '', ob, 'material_slots', ob, 'active_material_index', rows=3)
    col = row.column(align=True)
    col.operator_context = 'EXEC_DEFAULT'
    col.enabled = context.mode == 'OBJECT' and ob.data.is_editable
    col.operator('cme.edit_material_slot', text='', icon='ADD').action = 'ADD'
    sub = col.row(); sub.enabled = bool(len(ob.material_slots))
    sub.operator('cme.edit_material_slot', text='', icon='REMOVE').action = 'REMOVE'
    row = box.row(); row.enabled = context.mode == 'OBJECT' and ob.data.is_editable and bool(len(ob.material_slots))
    row.operator('cme.edit_material_slot', text='Clear All Slots (Keep Materials)', icon='UNLINKED').action = 'CLEAR'
    row = box.row(); row.enabled = CME_OT_assign_grid_slot.poll(context)
    row.operator('cme.assign_grid_slot', text='Assign Grid Material to Selected Slot')
    if context.mode != 'OBJECT':
        box.label(text='Switch to Object Mode to edit slots', icon='INFO')


class CME_OT_material_slots_popup(Operator):
    bl_idname = 'cme.material_slots_popup'
    bl_label = 'Material Slots'
    bl_description = 'View, select, add and remove material slots on the active object'

    def invoke(self, context, event):
        return context.window_manager.invoke_popup(self, width=340)

    def draw(self, context):
        draw_material_slots(self.layout, context)

    def execute(self, context):
        return {'FINISHED'}


def draw_remove_all(layout, context):
    if context.mode == 'OBJECT':
        row = layout.row()
        row.operator_context = 'INVOKE_DEFAULT'
        row.operator('cme.remove_all_materials', text='Clear All Slots from Selected', icon='UNLINKED')


class CME_OT_select_faces(Operator):
    bl_idname = 'cme.select_faces'
    bl_label = 'Select Geometry by Material'
    bl_description = 'Select or deselect visible faces using the selected palette materials in Edit Mode'
    bl_options = {'UNDO'}
    deselect: BoolProperty(default=False, options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return context.mode == 'EDIT_MESH' and bool(context.scene.cme_active or selected(context.scene))

    def execute(self, context):
        targets = set(selected(context.scene))
        if not targets and material(context.scene): targets.add(material(context.scene))
        if not targets: return {'CANCELLED'}
        # Face selection is authoritative: shared edges must not cause adjacent
        # faces to become selected again when deselecting a material.
        if tuple(context.tool_settings.mesh_select_mode) != (False, False, True):
            if not bpy.ops.mesh.select_mode.poll(): return {'CANCELLED'}
            bpy.ops.mesh.select_mode(type='FACE')
        changed = 0
        for ob in context.objects_in_mode_unique_data:
            if ob.type != 'MESH' or not ob.data.is_editable: continue
            indices = {i for i, slot in enumerate(ob.material_slots) if slot.material in targets}
            if not indices: continue
            bm = bmesh.from_edit_mesh(ob.data)
            desired = not self.deselect
            count = 0
            for face in bm.faces:
                if not face.hide and face.material_index in indices and face.select != desired:
                    face.select = desired
                    count += 1
            if not count: continue
            # Rebuild lower-dimensional selection from all remaining selected
            # faces, preserving unrelated faces even along shared boundaries.
            for edge in bm.edges:
                if not edge.hide: edge.select = False
            for vert in bm.verts:
                if not vert.hide: vert.select = False
            for face in bm.faces:
                if face.select and not face.hide: face.select_set(True)
            bm.select_flush_mode()
            bm.select_history.validate()
            bmesh.update_edit_mesh(ob.data, loop_triangles=False, destructive=False)
            changed += count
        self.report({'INFO'}, f'{"Deselected" if self.deselect else "Selected"} {changed} face(s)')
        return {'FINISHED'}


def draw_face_controls(layout, context):
    if context.mode == 'EDIT_MESH':
        row = layout.row(align=True)
        row.operator('cme.select_faces', text='Select Faces').deselect = False
        row.operator('cme.select_faces', text='Deselect Faces').deselect = True


def draw_custom_properties(layout, context):
    """Use Blender's native ID custom property editor for the palette material."""
    mat = material(context.scene)
    if mat is None:
        return
    box = layout.box()
    box.label(text='Custom Properties', icon='PROPERTIES')
    from rna_prop_ui import draw as draw_id_properties
    content = box.column()
    content.enabled = bool(mat.is_editable)
    content.operator_context = 'INVOKE_DEFAULT'
    draw_id_properties(content, context, 'scene.cme_active', bpy.types.Material,
                       use_edit=bool(mat.is_editable and not mat.library))



class CME_OT_custom_properties_popup(Operator):
    bl_idname = 'cme.custom_properties_popup'
    bl_label = 'Material Custom Properties'
    def invoke(self, context, event):
        if material(context.scene) is None: return {'CANCELLED'}
        return context.window_manager.invoke_popup(self, width=420)
    def draw(self, context):
        draw_custom_properties(self.layout, context)
    def execute(self, context): return {'FINISHED'}


def _material_custom_keys(mat):
    if mat is None: return []
    # Exclude Blender's legacy UI metadata and registered RNA properties.
    return [k for k in mat.keys() if k != '_RNA_UI' and k not in mat.bl_rna.properties]


# Optional pipeline integration is deliberately manual; never execute on load.
# Optional grid and editor bindings; no shortcut is assigned on a fresh install.
_GRID_KEYS = (('NONE', 'Unassigned', 'No shortcut until explicitly assigned'),) + tuple((k, k, '') for k in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ') + tuple(
    (k, str(i), '') for i, k in enumerate(('ZERO','ONE','TWO','THREE','FOUR','FIVE','SIX','SEVEN','EIGHT','NINE'))
) + tuple((f'F{i}', f'F{i}', '') for i in range(1, 25)) + tuple(
    (k, label, '') for k, label in (
        ('SPACE','Space'), ('TAB','Tab'), ('RET','Enter'), ('BACK_SPACE','Backspace'),
        ('INSERT','Insert'), ('DEL','Delete'), ('HOME','Home'), ('END','End'),
        ('PAGE_UP','Page Up'), ('PAGE_DOWN','Page Down'), ('LEFT_ARROW','Left Arrow'),
        ('RIGHT_ARROW','Right Arrow'), ('UP_ARROW','Up Arrow'), ('DOWN_ARROW','Down Arrow'),
        ('ACCENT_GRAVE','`'), ('MINUS','-'), ('EQUAL','='), ('LEFT_BRACKET','['),
        ('RIGHT_BRACKET',']'), ('BACK_SLASH','Backslash'), ('SEMI_COLON',';'),
        ('QUOTE','Quote'), ('COMMA',','), ('PERIOD','.'), ('SLASH','/'),
        ('NUMPAD_PERIOD','Numpad .'), ('NUMPAD_SLASH','Numpad /'), ('NUMPAD_ASTERIX','Numpad *'),
        ('NUMPAD_MINUS','Numpad -'), ('NUMPAD_PLUS','Numpad +'), ('NUMPAD_ENTER','Numpad Enter')
    )
) + tuple((f'NUMPAD_{i}', f'Numpad {i}', '') for i in range(10))


_SHORTCUT_FIELDS = ('key', 'ctrl', 'shift', 'alt', 'oskey')
_SHORTCUT_TARGETS = ('grid', 'uv', 'shader', 'bake')
_SHORTCUT_LABELS = {'grid':'Material Grid', 'uv':'UV Editor', 'shader':'Shader Editor', 'bake':'Baking'}
_SHORTCUT_OPS = {'grid':'cme.open_material_grid', 'uv':'cme.open_uv_window', 'shader':'cme.open_shader_window', 'bake':'cme.open_baking'}
# Ctrl+Alt+U is Preferences and Ctrl+Alt+B clears the render region.
# Use a consistent three-modifier chord for all four recommended bindings.
_SHORTCUT_DEFAULTS = {'grid':('M',True,True,True,False), 'uv':('U',True,True,True,False), 'shader':('E',True,True,True,False), 'bake':('B',True,True,True,False)}
_LEGACY_GRID_OPS = {'cme.grid_single_key', 'cme.clickable_grid'}
_shortcut_notices = {}
_editing_editor_shortcut = False


def _refresh_keyconfigs(configs):
    update = getattr(configs, 'update', None)
    if update is not None:
        try: update(keep_properties=True)
        except TypeError: update()


def _restore_grid_binding(context, key, reset_prefixes=()):
    # The merged user keymap belongs to Blender and the user. Never delete or
    # restore its items. Synchronize our own add-on entries in place instead.
    _register_keymaps(key)
    _refresh_keyconfigs(bpy.context.window_manager.keyconfigs)


def _migrate_shortcut_preferences(prefs):
    global _editing_editor_shortcut
    if prefs is None or getattr(prefs, 'shortcut_shift_defaults_migrated', False): return
    previous_editing = _editing_editor_shortcut
    _editing_editor_shortcut = True
    try:
        for prefix in ('grid','uv','shader'):
            explicit_key = prefs.is_property_set(prefix+'_key')
            explicit_mods = any(prefs.is_property_set(prefix+'_'+f) for f in _SHORTCUT_FIELDS[1:])
            if not prefs.shortcut_defaults_migrated:
                if explicit_key:
                    for field in ('ctrl','alt'):
                        name=prefix+'_'+field
                        if not prefs.is_property_set(name): setattr(prefs,name,False)
                elif explicit_mods:
                    setattr(prefs,prefix+'_key','NONE')
            # Old saved custom bindings used Shift=False when the value was
            # not stored. Do not silently add Shift to their custom chord.
            if (explicit_key or explicit_mods) and not prefs.is_property_set(prefix+'_shift'):
                setattr(prefs,prefix+'_shift',False)
        prefs.shortcut_defaults_migrated=True
        prefs.shortcut_shift_defaults_migrated=True
    finally:
        _editing_editor_shortcut = previous_editing


def _update_grid_key(self, context):
    if not _editing_editor_shortcut:
        _restore_grid_binding(context, self.grid_key)


def _update_uv_key(self, context):
    _update_grid_key(self, context)


def _update_editor_key(self, context):
    _update_grid_key(self, context)


def _shortcut_binding(prefs, prefix):
    return tuple(getattr(prefs, prefix + '_' + field) for field in _SHORTCUT_FIELDS)


def _shortcut_text(binding):
    key, ctrl, shift, alt, oskey = binding
    if key == 'NONE': return 'Unassigned'
    labels = [label for label, on in zip(('Ctrl','Shift','Alt','OS Key'), (ctrl,shift,alt,oskey)) if on]
    labels.append(next((label for ident,label,_ in _GRID_KEYS if ident==key),key))
    return ' + '.join(labels)


def _shortcut_conflict(prefs, prefix, binding):
    if binding[0] == 'NONE': return None
    return next((other for other in _SHORTCUT_TARGETS if other != prefix and _shortcut_binding(prefs,other)==binding), None)


def _load_shortcut(operator, context, prefix):
    prefs=cme_prefs()
    if prefs is None: return False
    for field,value in zip(_SHORTCUT_FIELDS,_shortcut_binding(prefs,prefix)):
        setattr(operator,field,value)
    # Reflect an explicitly customized native keymap entry when it has a supported key and exact modifiers.
    config=context.window_manager.keyconfigs.user
    if config and context.area:
        km=config.keymaps.get('Node Editor' if context.area.type=='NODE_EDITOR' and prefix!='bake' else '3D View')
        if km:
            item=next((i for i in km.keymap_items if i.idname==_SHORTCUT_OPS[prefix] and i.active and i.value=='PRESS' and not i.any and i.key_modifier=='NONE' and all(getattr(i,f) in (0,1) for f in _SHORTCUT_FIELDS[1:])),None)
            if item and item.type in {k[0] for k in _GRID_KEYS}:
                operator.key=item.type
                for field in _SHORTCUT_FIELDS[1:]: setattr(operator,field,bool(getattr(item,field)))
    return True


def _draw_shortcut(operator):
    layout=operator.layout
    layout.prop(operator,'key')
    row=layout.row(align=True); row.enabled=operator.key!='NONE'
    for field in _SHORTCUT_FIELDS[1:]: row.prop(operator,field,toggle=True)
    layout.label(text='Unassigned removes the add-on binding')
    layout.label(text=_shortcut_text(tuple(getattr(operator,f) for f in _SHORTCUT_FIELDS)))


def _apply_shortcut(operator, context, prefix):
    global _editing_editor_shortcut
    prefs=cme_prefs()
    if prefs is None: return {'CANCELLED'}
    binding=tuple(getattr(operator,field) for field in _SHORTCUT_FIELDS)
    conflict=_shortcut_conflict(prefs,prefix,binding)
    if conflict:
        operator.report({'WARNING'},'Shortcut already assigned to '+_SHORTCUT_LABELS[conflict])
        return {'CANCELLED'}
    old=_shortcut_binding(prefs,prefix)
    _editing_editor_shortcut=True
    try:
        for field,value in zip(_SHORTCUT_FIELDS,binding): setattr(prefs,prefix+'_'+field,value)
        _restore_grid_binding(context,prefs.grid_key,reset_prefixes=(prefix,))
    except (RuntimeError, ValueError, TypeError, ReferenceError) as exc:
        try:
            for field,value in zip(_SHORTCUT_FIELDS,old): setattr(prefs,prefix+'_'+field,value)
            _restore_grid_binding(context,prefs.grid_key)
        except Exception as rollback:
            operator.report({'ERROR'},'Shortcut rollback failed: '+str(rollback))
        operator.report({'ERROR'},str(exc)); return {'CANCELLED'}
    finally:
        _editing_editor_shortcut=False
    notices=list(_shortcut_notices.get(prefix,()))
    if binding[0]!='NONE':
        for status in _effective_shortcut_status(context.window_manager.keyconfigs if context else bpy.context.window_manager.keyconfigs,prefix,binding):
            if status.endswith((': not bound', ': disabled in native keymap')): notices.append(status)
    operator.report({'WARNING'} if notices else {'INFO'},_SHORTCUT_LABELS[prefix]+': '+_shortcut_text(binding)+('; '+notices[0] if notices else '; save preferences to retain it'))
    return {'FINISHED'}


class CME_OT_assign_editor_shortcut(Operator):
    bl_idname = 'cme.assign_editor_shortcut'
    bl_label = 'Assign Editor Shortcut'
    bl_description = 'Add, change or remove the shortcut for opening a separate editor window'
    target: bpy.props.EnumProperty(items=(('UV', 'UV Editor', ''), ('SHADER', 'Shader Editor', ''), ('BAKE','Baking','')), default='UV')
    key: bpy.props.EnumProperty(name='Key', items=_GRID_KEYS, default='NONE')
    ctrl: BoolProperty(name='Ctrl', default=False)
    shift: BoolProperty(name='Shift', default=False)
    alt: BoolProperty(name='Alt', default=False)
    oskey: BoolProperty(name='OS Key', default=False)

    def invoke(self, context, event):
        if not _load_shortcut(self,context,self.target.lower()): return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self,width=340)

    def draw(self, context):
        self.layout.label(text='Open '+_SHORTCUT_LABELS[self.target.lower()]+' Window')
        _draw_shortcut(self)

    def execute(self, context):
        return _apply_shortcut(self,context,self.target.lower())


class CME_OT_assign_grid_shortcut(Operator):
    bl_idname = 'cme.assign_grid_shortcut'
    bl_label = 'Assign Grid Shortcut'
    bl_description = 'Add, change or remove the material grid shortcut with optional modifier keys'
    key: bpy.props.EnumProperty(name='Key', items=_GRID_KEYS, default='NONE')
    ctrl: BoolProperty(name='Ctrl', default=False)
    shift: BoolProperty(name='Shift', default=False)
    alt: BoolProperty(name='Alt', default=False)
    oskey: BoolProperty(name='OS Key', default=False)

    def invoke(self, context, event):
        if not _load_shortcut(self,context,'grid'): return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self,width=340)

    def draw(self, context):
        _draw_shortcut(self)

    def execute(self, context):
        return _apply_shortcut(self,context,'grid')


class CME_OT_restore_default_shortcuts(Operator):
    bl_idname='cme.restore_default_shortcuts'
    bl_label='Restore Default Shortcuts'
    bl_description='Restore the four recommended add-on shortcuts; native user keymap overrides are not modified'

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self,event)

    def execute(self, context):
        global _editing_editor_shortcut
        prefs=cme_prefs()
        if prefs is None: return {'CANCELLED'}
        old={p:_shortcut_binding(prefs,p) for p in _SHORTCUT_TARGETS}
        _editing_editor_shortcut=True
        try:
            for p,binding in _SHORTCUT_DEFAULTS.items():
                for field,value in zip(_SHORTCUT_FIELDS,binding): setattr(prefs,p+'_'+field,value)
            _restore_grid_binding(context,prefs.grid_key,reset_prefixes=_SHORTCUT_TARGETS)
        except Exception as exc:
            try:
                for p,binding in old.items():
                    for field,value in zip(_SHORTCUT_FIELDS,binding): setattr(prefs,p+'_'+field,value)
                _restore_grid_binding(context,prefs.grid_key)
            except Exception as rollback:
                self.report({'ERROR'},'Shortcut rollback failed: '+str(rollback))
            self.report({'ERROR'},str(exc)); return {'CANCELLED'}
        finally:
            _editing_editor_shortcut=False
        self.report({'WARNING'} if _shortcut_notices else {'INFO'}, 'Defaults restored; see effective shortcut status in preferences. Native user overrides are retained.')
        return {'FINISHED'}


def _grid_shortcut_context_menu(self, context):
    op = getattr(context, 'button_operator', None)
    if op is None: return
    identifier=op.bl_rna.identifier
    if identifier in {'CME_OT_grid_single_key', 'CME_OT_clickable_grid', 'CME_OT_open_material_grid', 'CME_OT_grid'}:
        self.layout.separator()
        self.layout.operator('cme.assign_grid_shortcut', text='Add / Change Grid Shortcut', icon='KEYINGSET')
    else:
        prefix={'CME_OT_open_uv_window':'uv','CME_OT_open_shader_window':'shader','CME_OT_open_baking':'bake'}.get(identifier)
        if prefix:
            self.layout.separator()
            self.layout.operator('cme.assign_editor_shortcut',text='Add / Change '+_SHORTCUT_LABELS[prefix]+' Shortcut',icon='KEYINGSET').target=prefix.upper()


class CME_Preferences(bpy.types.AddonPreferences):
    bl_idname = __package__ or __name__
    grid_key: bpy.props.EnumProperty(name='Shortcut Key', items=_GRID_KEYS, default='M', update=_update_grid_key)
    grid_ctrl: BoolProperty(name='Ctrl', default=True, update=_update_grid_key)
    grid_shift: BoolProperty(name='Shift', default=True, update=_update_grid_key)
    grid_alt: BoolProperty(name='Alt', default=True, update=_update_grid_key)
    grid_oskey: BoolProperty(name='OS Key', default=False, update=_update_grid_key)
    uv_key: bpy.props.EnumProperty(name='UV Editor Shortcut', items=_GRID_KEYS, default='U', update=_update_uv_key)
    uv_ctrl: BoolProperty(name='Ctrl', default=True, update=_update_uv_key)
    uv_shift: BoolProperty(name='Shift', default=True, update=_update_uv_key)
    uv_alt: BoolProperty(name='Alt', default=True, update=_update_uv_key)
    uv_oskey: BoolProperty(name='OS Key', default=False, update=_update_uv_key)
    shader_key: bpy.props.EnumProperty(name='Shader Editor Shortcut', items=_GRID_KEYS, default='E', update=_update_editor_key)
    shader_ctrl: BoolProperty(name='Ctrl', default=True, update=_update_editor_key)
    shader_shift: BoolProperty(name='Shift', default=True, update=_update_editor_key)
    shader_alt: BoolProperty(name='Alt', default=True, update=_update_editor_key)
    shader_oskey: BoolProperty(name='OS Key', default=False, update=_update_editor_key)
    bake_key: bpy.props.EnumProperty(name='Baking Shortcut', items=_GRID_KEYS, default='B', update=_update_editor_key)
    bake_ctrl: BoolProperty(name='Ctrl', default=True, update=_update_editor_key)
    bake_shift: BoolProperty(name='Shift', default=True, update=_update_editor_key)
    bake_alt: BoolProperty(name='Alt', default=True, update=_update_editor_key)
    bake_oskey: BoolProperty(name='OS Key', default=False, update=_update_editor_key)
    shortcut_defaults_migrated: BoolProperty(default=False, options={'HIDDEN'})
    shortcut_shift_defaults_migrated: BoolProperty(default=False, options={'HIDDEN'})
    auto_native_previews: BoolProperty(name='Automatically Render Material Previews', default=True, description='Enable automatic native preview jobs; may stall with remote textures. Manual refresh remains available')
    safe_large_scene_previews: BoolProperty(name='Pause Automatic Previews in Heavy Scenes', default=True,
        description='Use cached or approximate thumbnails in scenes with 500 or more objects or 500,000 or more mesh faces; manual refresh remains available')
    def draw(self, context):
        self.layout.operator('cme.restore_default_shortcuts',icon='LOOP_BACK')
        for prefix in _SHORTCUT_TARGETS:
            box=self.layout.box()
            box.label(text=_SHORTCUT_LABELS[prefix]+' Shortcut: '+_shortcut_text(_shortcut_binding(self,prefix)))
            if prefix=='grid':
                box.operator('cme.assign_grid_shortcut',text='Add / Change Grid Shortcut',icon='KEYINGSET')
            else:
                box.operator('cme.assign_editor_shortcut',text='Add / Change '+_SHORTCUT_LABELS[prefix]+' Shortcut',icon='KEYINGSET').target=prefix.upper()
            for notice in _shortcut_notices.get(prefix,()): box.label(text=notice,icon='ERROR')
            for status in _effective_shortcut_status(context.window_manager.keyconfigs,prefix,_shortcut_binding(self,prefix)):
                box.label(text=status)
        self.layout.prop(self, 'auto_native_previews')
        self.layout.prop(self, 'safe_large_scene_previews')
        self.layout.label(text='Previews are cached in memory; no background disk scans')


def cme_prefs():
    addon = bpy.context.preferences.addons.get(__package__ or __name__)
    return addon.preferences if addon else None

class CME_OT_override(Operator):
    bl_idname = 'cme.override_material'
    bl_label = 'Toggle View Layer Material Override'
    bl_options = {'UNDO'}
    queued: bpy.props.BoolProperty(default=False, options={'HIDDEN','SKIP_SAVE'})
    expected_uid: bpy.props.StringProperty(default='', options={'HIDDEN','SKIP_SAVE'})
    target_uid: bpy.props.StringProperty(default='', options={'HIDDEN','SKIP_SAVE'})
    target_name: bpy.props.StringProperty(default='', options={'HIDDEN','SKIP_SAVE'})

    def execute(self, context):
        layer = context.view_layer
        previous = layer.material_override
        if self.queued:
            # Do not overwrite an intervening native override or use a newly
            # selected material when the original click was deferred.
            if (str(previous.session_uid) if previous else '') != self.expected_uid:
                return {'CANCELLED'}
            target = None
            if self.target_uid:
                target = bpy.data.materials.get(self.target_name)
                if not target or str(target.session_uid) != self.target_uid:
                    target = next((m for m in bpy.data.materials if str(m.session_uid)==self.target_uid), None)
                if target is None:
                    return {'CANCELLED'}
        else:
            target = None if previous else material(context.scene)
        if previous is None and target is None:
            return {'CANCELLED'}
        if not _viewport_edit_begin():
            self.report({'WARNING'}, 'Wait for the current Blender preview/render job before changing override')
            return {'CANCELLED'}
        try:
            layer.material_override = target
        finally:
            _viewport_edit_end()
        return {'FINISHED'}

class CME_OT_isolate(Operator):
    bl_idname = 'cme.isolate_users'
    bl_label = 'Isolate / Restore Material Users'
    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and context.area and context.area.type == 'VIEW_3D'
    def execute(self, context):
        region = next((r for r in context.area.regions if r.type == 'WINDOW'), None)
        if not region: return {'CANCELLED'}
        with context.temp_override(region=region):
            if context.space_data.local_view:
                return bpy.ops.view3d.localview(frame_selected=False)
            targets = set(selected(context.scene))
            users = [ob for ob in context.view_layer.objects if not ob.hide_select and ob.visible_get() and any(sl.material in targets for sl in ob.material_slots)]
            if not users:
                self.report({'WARNING'}, 'No visible selectable material users'); return {'CANCELLED'}
            select_material_users(context, targets)
            return bpy.ops.view3d.localview(frame_selected=False)

class CME_OT_clean_slots(Operator):
    bl_idname = 'cme.clean_slots'
    bl_label = 'Remove Unused Material Slots'
    bl_options = {'UNDO'}
    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and bool(context.selected_editable_objects)
    def execute(self, context):
        count = 0
        for ob in tuple(context.selected_editable_objects):
            if ob.type != 'MESH' or not ob.data.is_editable: continue
            used = {f.material_index for f in ob.data.polygons}
            if all(i in used for i in range(len(ob.material_slots))): continue
            if ob.data.users > 1: ob.data = ob.data.copy()
            for i in reversed(range(len(ob.material_slots))):
                if i in used: continue
                ob.active_material_index = i
                with context.temp_override(object=ob, active_object=ob, selected_objects=[ob], selected_editable_objects=[ob]):
                    if bpy.ops.object.material_slot_remove.poll():
                        bpy.ops.object.material_slot_remove(); count += 1
        invalidate_materials()
        self.report({'INFO'}, f'Removed {count} unused slots')
        return {'FINISHED'}

_property_clipboard = {}
class CME_OT_copy_properties(Operator):
    bl_idname = 'cme.copy_properties'
    bl_label = 'Copy Material Properties'
    def execute(self, context):
        mat = material(context.scene); node = principled(mat)
        if not node: return {'CANCELLED'}
        _property_clipboard.clear()
        _property_clipboard["__viewport_color__"] = tuple(mat.diffuse_color)
        for sock in node.inputs:
            if not sock.is_linked and hasattr(sock,'default_value'):
                val = sock.default_value
                _property_clipboard[sock.identifier] = tuple(val) if hasattr(val,'__len__') and not isinstance(val,str) else val
        return {'FINISHED'}

class CME_OT_paste_properties(Operator):
    bl_idname = 'cme.paste_properties'
    bl_label = 'Paste Material Properties'
    bl_options = {'UNDO'}
    @classmethod
    def poll(cls, context): return bool(_property_clipboard)
    def execute(self, context):
        for mat in selected(context.scene):
            if not mat.is_editable: continue
            if "__viewport_color__" in _property_clipboard: mat.diffuse_color = _property_clipboard["__viewport_color__"]
            node = principled(mat)
            if not node: continue
            for sock in node.inputs:
                if not sock.is_linked and sock.identifier in _property_clipboard:
                    try: sock.default_value = _property_clipboard[sock.identifier]
                    except (TypeError, ValueError): pass
        return {'FINISHED'}

def draw_extra_tools(layout, context):
    row = layout.row(align=True)
    row.operator('cme.copy_properties', text='Copy Properties')
    row.operator('cme.paste_properties', text='Paste Properties')
    layout.operator('cme.clean_slots')
    if context.area and context.area.type == 'VIEW_3D':
        layout.operator('cme.isolate_users', text='Restore Local View' if context.space_data.local_view else 'Isolate Material Users')
    row = layout.row(align=True)
    row.operator('cme.override_material', text='Disable Override' if context.view_layer.material_override else 'Override with Active Material', depress=bool(context.view_layer.material_override))
    row.prop(context.view_layer, 'material_override', text='')
    prefs = cme_prefs()

def _channel_images(sock, include_managed=False):
    """Find upstream image nodes in the current tree, without modifying links."""
    queue = [link.from_node for link in sock.links]
    seen = set(); result = []
    while queue and len(seen) < 128:
        node = queue.pop(0)
        key = node.as_pointer()
        if key in seen: continue
        seen.add(key)
        if node.type == 'TEX_IMAGE':
            if node.get('cme_tint_mask') or node.get('cme_detail_texture') or node.get('cme_blend_mask') or node.label.endswith(' - Detail Normal'): continue
            if include_managed or (node.get('cme_orm_role') != 'texture' and node.get('cme_ao_role') != 'texture'):
                result.append(node)
            continue
        queue.extend(link.from_node for inp in node.inputs for link in inp.links)
    return result


def _socket_uses_managed_texture(sock, role=None):
    if sock is None:
        return False
    queue = [link.from_node for link in sock.links]
    seen = set()
    while queue and len(seen) < 128:
        node = queue.pop(0)
        key = node.as_pointer()
        if key in seen:
            continue
        seen.add(key)
        if node.type == 'TEX_IMAGE':
            orm = node.get('cme_orm_role') == 'texture'
            ao = node.get('cme_ao_role') == 'texture'
            if role == 'ORM' and orm:
                return True
            if role == 'AO' and ao:
                return True
            if role is None and (orm or ao):
                return True
            continue
        queue.extend(link.from_node for inp in node.inputs for link in inp.links)
    return False


def _normal_map_nodes(sock):
    if sock is None: return []
    queue = [link.from_node for link in sock.links]
    seen = set(); result = []
    while queue and len(seen) < 128:
        node = queue.pop(0)
        key = node.as_pointer()
        if key in seen: continue
        seen.add(key)
        if node.type == 'NORMAL_MAP':
            result.append(node)
            continue
        queue.extend(link.from_node for inp in node.inputs for link in inp.links)
    return result


def draw_normal_convention(layout, node):
    if hasattr(node, 'convention'):
        layout.prop(node, 'convention', text='Normal Format')
    else:
        layout.label(text='OpenGL (native DirectX switch unavailable)', icon='INFO')


def _material_output(mat):
    if not mat or not mat.node_tree: return None
    outputs = [n for n in mat.node_tree.nodes if n.type == 'OUTPUT_MATERIAL']
    return next((n for n in outputs if n.is_active_output and n.target == 'ALL'), None) or next((n for n in outputs if n.is_active_output), None) or next(iter(outputs), None)


def _surface_groups(mat):
    """Find shader groups on the active surface path, without entering shared trees."""
    output = _material_output(mat)
    if not output: return []
    surface = output.inputs.get('Surface')
    queue = [l.from_node for l in surface.links] if surface else []
    seen, groups = set(), []
    while queue and len(seen) < 128:
        node = queue.pop(0)
        key = node.as_pointer()
        if key in seen: continue
        seen.add(key)
        if node.type == 'GROUP':
            groups.append(node)
        queue.extend(l.from_node for sock in node.inputs if sock.type == 'SHADER' or node.type == 'REROUTE' for l in sock.links)
    return groups


def _group_inputs(node):
    return [s for s in node.inputs if s.enabled and not getattr(s, 'hide', False)
            and hasattr(s, 'default_value') and s.type in {'VALUE','RGBA','VECTOR','INT','BOOLEAN','STRING'}]


def _group_channel(sock):
    name = ''.join(c for c in sock.name.lower() if c.isalnum())
    if 'normal' in name or 'bump' in name: return 'Normal'
    if 'roughness' in name or 'gloss' in name: return 'Roughness'
    if 'metal' in name: return 'Metallic'
    if 'opacity' in name or 'alpha' in name: return 'Alpha'
    if 'emission' in name or 'emissive' in name: return 'Emission Color'
    if sock.type == 'RGBA' or 'color' in name or 'colour' in name or 'tint' in name: return 'Base Color'
    return ''


def _has_group_channel(mat, channel):
    return any(_group_channel(sock) == channel for node in _surface_groups(mat)
               for sock in _group_inputs(node))


def _draw_group_inputs(layout, mat, channel=None):
    groups = _surface_groups(mat)
    if not groups: return False
    for node in groups:
        box = layout.box()
        box.label(text=node.label or node.name, icon='NODETREE')
        sockets = _group_inputs(node)
        if channel: sockets = [s for s in sockets if _group_channel(s) == channel]
        if not sockets:
            box.label(text='No exposed inputs for this channel' if channel else 'No exposed editable inputs', icon='INFO')
        for sock in sockets:
            row = box.row()
            if sock.is_linked:
                row.label(text=sock.name + ' (Linked)', icon='LINKED')
            elif getattr(sock, 'hide_value', False):
                row.label(text=sock.name + ' (Connection only)')
            else:
                row.enabled = bool(mat.is_editable and not sock.is_property_readonly('default_value'))
                row.prop(sock, 'default_value', text=sock.name)
    layout.label(text='Edits affect this material, not the shared group definition.', icon='INFO')
    return True


def _editable_channel_socket(mat, channel):
    if channel == 'Displacement':
        output = _material_output(mat)
        return output.inputs.get('Displacement') if output else None
    shader = principled(mat)
    sock = shader.inputs.get(channel) if shader else None
    if channel == 'Base Color':
        seen = set()
        while sock is not None and sock.is_linked:
            source = sock.links[0].from_node
            if source.type != 'MIX_RGB' or not (source.get('cme_orm_role') == 'ao' or source.get('cme_ao_role') == 'mix'):
                break
            key = source.as_pointer()
            if key in seen: return None
            seen.add(key)
            sock = source.inputs[1]
    return sock


# Non-destructive texture adjustments: one managed node per connected input.
_ADJUST_CHANNELS = {'Base Color', 'Roughness', 'Metallic'}


def _texture_adjust_node(sock, channel):
    if sock is None or not sock.is_linked:
        return None
    n = sock.links[0].from_node
    expected = 'MIX_RGB' if channel == 'Base Color' else 'MATH'
    if n.get('cme_texture_adjust') != channel or n.type != expected:
        return None
    if channel != 'Base Color' and n.operation != 'MULTIPLY_ADD': return None
    return n


def _scalar_source_socket(sock):
    n = _texture_adjust_node(sock, sock.name)
    return n.inputs[0] if n else sock


def _ensure_texture_adjust(mat, sock, channel):
    n = _texture_adjust_node(sock, channel)
    if n: return n, False
    if not sock.is_linked: raise ValueError('Connect a texture first')
    tree = mat.node_tree
    upstream = sock.links[0].from_socket
    n = tree.nodes.new('ShaderNodeMixRGB' if channel == 'Base Color' else 'ShaderNodeMath')
    try:
        n['cme_texture_adjust'] = channel
        n.label = 'CME | ' + ('Diffuse Tint' if channel == 'Base Color' else channel + ' Adjustment')
        n.location = (sock.node.location.x - 230, sock.node.location.y - 100 - 200 * list(sock.node.inputs).index(sock))
        if channel == 'Base Color':
            n.blend_type = 'MULTIPLY'
            n.inputs[0].default_value = 1.0
            n.inputs[2].default_value = (1, 1, 1, 1)
            target = n.inputs[1]
        else:
            n.operation = 'MULTIPLY_ADD'
            n.use_clamp = True
            n.inputs[1].default_value = 1.0
            n.inputs[2].default_value = 0.0
            target = n.inputs[0]
        tree.links.new(upstream, target)
        tree.links.new(n.outputs[0], sock)
    except Exception:
        tree.nodes.remove(n)
        if not sock.is_linked: tree.links.new(upstream, sock)
        raise
    return n, True


def _tint_mask_nodes(n):
    factor = n.inputs[0]
    mul = factor.links[0].from_node if factor.is_linked else None
    if not mul or mul.type != 'MATH' or not mul.get('cme_tint_mask_strength'):
        return None, None
    tex = mul.inputs[0].links[0].from_node if mul.inputs[0].is_linked else None
    if not tex or tex.type != 'TEX_IMAGE' or not tex.get('cme_tint_mask'):
        return mul, None
    return mul, tex


def _tint_strength_socket(n):
    mul, _ = _tint_mask_nodes(n)
    return mul.inputs[1] if mul else n.inputs[0]


def _set_tint_mask(mat, n, image):
    tree = mat.node_tree
    mul, tex = _tint_mask_nodes(n)
    if image is None:
        if mul:
            strength = mul.inputs[1].default_value
            for link in list(n.inputs[0].links): tree.links.remove(link)
            n.inputs[0].default_value = strength
            for node in (mul, tex):
                if node and not any(o.is_linked for o in node.outputs): tree.nodes.remove(node)
        return
    if n.inputs[0].is_linked and not mul:
        raise ValueError('Tint factor has a custom connection; disconnect it first')
    if tex and tex.image == image: return
    image = _cme_image_variant(image, 'Non-Color')
    if not mul:
        mul = tree.nodes.new('ShaderNodeMath')
        mul.operation = 'MULTIPLY'; mul.use_clamp = True
        mul['cme_tint_mask_strength'] = True
        mul.label = 'CME | Tint Mask Strength'
        mul.location = (n.location.x-220, n.location.y+180)
        mul.inputs[1].default_value = n.inputs[0].default_value
    if not tex:
        tex = tree.nodes.new('ShaderNodeTexImage')
        tex['cme_tint_mask'] = True
        tex.label = 'CME | Diffuse Tint Mask'
        tex.location = (mul.location.x-280, mul.location.y)
        # Match the diffuse texture's explicit mapping, if there is one.
        images = _channel_images(n.inputs[1])
        if len(images) == 1 and images[0].inputs['Vector'].is_linked:
            tree.links.new(images[0].inputs['Vector'].links[0].from_socket, tex.inputs['Vector'])
    tex.image = image
    tree.links.new(tex.outputs['Color'], mul.inputs[0])
    tree.links.new(mul.outputs[0], n.inputs[0])


def _draw_texture_adjust(layout, sock, channel):
    n = _texture_adjust_node(sock, channel)
    if n is None: return
    box = layout.box()
    orm_source = _socket_uses_managed_texture(sock, 'ORM')
    title = 'Diffuse Texture Tint' if channel == 'Base Color' else channel + (' ORM Adjustment' if orm_source else ' Texture Adjustment')
    box.label(text=title)
    if orm_source and channel in {'Roughness', 'Metallic'}:
        box.label(text='Source: ORM Packed texture channel', icon='IMAGE_DATA')
    if channel == 'Base Color':
        box.prop(n, 'blend_type', text='Blending Mode')
        box.prop(n.inputs[2], 'default_value', text='Tint')
        box.prop(_tint_strength_socket(n), 'default_value', text='Tint Strength', slider=True)
    else:
        box.prop(n.inputs[1], 'default_value', text='Multiplier (1 = Original)')
        box.prop(n.inputs[2], 'default_value', text='Offset (0 = Original)')
        box.label(text='Output = clamp(Texture × Multiplier + Offset)')
    box.label(text='Strength 0 restores original.' if channel == 'Base Color' else 'Multiplier 1 / offset 0 restores original.')


def _create_channel_texture(mat, channel):
    node = principled(mat)
    if not node: raise ValueError('No Principled BSDF found')
    sock = _editable_channel_socket(mat, channel)
    if not sock or sock.is_linked or channel not in {'Base Color','Metallic','Roughness','Alpha','Normal','Emission Color','Displacement','Subsurface Weight'}:
        raise ValueError("Channel already linked or unavailable")
    tree = mat.node_tree
    tex = tree.nodes.new('ShaderNodeTexImage')
    tex.label = channel + ' Texture'
    tex.location = (node.location.x - 600, node.location.y - 220 * next((i for i, inp in enumerate(node.inputs) if inp == sock), 0))
    normal = None
    alpha_mix = None
    try:
        if channel == 'Displacement':
            normal = tree.nodes.new('ShaderNodeDisplacement')
            normal.location = (node.location.x + 120, tex.location.y)
            normal.inputs['Scale'].default_value = 0.01
            normal.inputs['Midlevel'].default_value = 0.5
            tree.links.new(tex.outputs['Color'], normal.inputs['Height'])
            tree.links.new(normal.outputs['Displacement'], sock)
        elif channel == 'Subsurface Weight':
            alpha_mix = tree.nodes.new('ShaderNodeMath')
            alpha_mix.operation = 'MULTIPLY'
            alpha_mix.label = 'Subsurface Texture Strength'
            alpha_mix['cme_sss_factor'] = True
            alpha_mix.inputs[1].default_value = sock.default_value if sock.default_value > 0 else 1.0
            alpha_mix.use_clamp = True
            alpha_mix.location = (node.location.x - 280, tex.location.y)
            tree.links.new(tex.outputs['Color'], alpha_mix.inputs[0])
            tree.links.new(alpha_mix.outputs[0], sock)
        elif channel == 'Normal':
            normal = tree.nodes.new('ShaderNodeNormalMap')
            normal.location = (node.location.x - 300, tex.location.y)
            tree.links.new(tex.outputs['Color'], normal.inputs['Color'])
            tree.links.new(normal.outputs['Normal'], sock)
        elif channel == 'Alpha':
            alpha_mix = tree.nodes.new('ShaderNodeMath')
            alpha_mix.operation = 'MULTIPLY'
            alpha_mix.label = 'Opacity Strength'
            alpha_mix['cme_alpha_factor'] = True
            alpha_mix.location = (node.location.x - 280, tex.location.y)
            alpha_mix.inputs[1].default_value = sock.default_value
            alpha_mix.use_clamp = True
            tree.links.new(tex.outputs['Color'], alpha_mix.inputs[0])
            tree.links.new(alpha_mix.outputs[0], sock)
        else:
            tree.links.new(tex.outputs['Color'], sock)
    except (RuntimeError, TypeError, KeyError) as exc:
        if normal: tree.nodes.remove(normal)
        if alpha_mix: tree.nodes.remove(alpha_mix)
        tree.nodes.remove(tex)
        raise ValueError(str(exc)) from exc
    return tex



# Managed packed texture network. Existing base-color links are routed through
# the AO multiplier; original scalar links are remembered for restoration.
def _orm_node(mat):
    return next((n for n in mat.node_tree.nodes if n.type == 'TEX_IMAGE' and n.get('cme_orm_role') == 'texture'), None) if mat.node_tree else None


def _orm_role(mat, role):
    return next((n for n in mat.node_tree.nodes if n.get('cme_orm_role') == role), None)


def _orm_remember(tex, sock, channel=None):
    key = 'cme_previous_' + (channel or sock.name)
    if key not in tex:
        link = next(iter(sock.links), None)
        tex[key] = [link.from_node.name, link.from_socket.identifier] if link else ['', '']


def _orm_restore(tree, tex, sock, source, channel=None):
    # Do not overwrite a connection manually changed by the artist.
    if not any(l.from_node == source for l in sock.links): return
    for link in list(sock.links): tree.links.remove(link)
    old = tex.get('cme_previous_' + (channel or sock.name), ['', ''])
    node = tree.nodes.get(old[0]) if old[0] else None
    if node:
        output = next((o for o in node.outputs if o.identifier == old[1]), None)
        if output:
            tree.links.new(output, sock)
            return
    if channel in {'Roughness', 'Metallic'} and sock.node.get('cme_texture_adjust') == channel:
        shader = next((l.to_socket for l in sock.node.outputs[0].links if l.to_socket.name == channel and l.to_node.type == 'BSDF_PRINCIPLED'), None)
        if shader is not None:
            sock.default_value = shader.default_value




def _bypass_managed_ao(tree, shader, mix):
    # Only bypass connections in the managed base-color chain; preserve external consumers.
    sock = shader.inputs['Base Color']
    seen = set()
    while sock.is_linked:
        link = sock.links[0]
        node = link.from_node
        if node == mix:
            source = mix.inputs[1]
            upstream = source.links[0].from_socket if source.is_linked else None
            value = tuple(source.default_value)
            tree.links.remove(link)
            if upstream is not None: tree.links.new(upstream, sock)
            else: sock.default_value = value
            return
        if node.type != 'MIX_RGB' or not (node.get('cme_orm_role') == 'ao' or node.get('cme_ao_role') == 'mix'):
            return
        key = node.as_pointer()
        if key in seen: return
        seen.add(key)
        sock = node.inputs[1]


def _ao_tex_node(mat):
    return next((n for n in mat.node_tree.nodes if n.type == 'TEX_IMAGE' and n.get('cme_ao_role') == 'texture'), None) if mat and mat.node_tree else None


def _ao_mix_node(mat):
    return next((n for n in mat.node_tree.nodes if n.type == 'MIX_RGB' and n.get('cme_ao_role') == 'mix'), None) if mat and mat.node_tree else None


def _ao_apply(mat, image=None, factor=None):
    shader = principled(mat)
    if not shader:
        raise ValueError('No Principled BSDF found')
    tree = mat.node_tree
    tex = _ao_tex_node(mat)
    mix = _ao_mix_node(mat)
    base = shader.inputs['Base Color']
    if tex is None:
        if image is None:
            raise ValueError('Choose an AO image first')
        tex = tree.nodes.new('ShaderNodeTexImage')
        tex.label = 'Ambient Occlusion Texture'
        tex['cme_ao_role'] = 'texture'
        tex.location = (shader.location.x-850, shader.location.y+240)
    if mix is None:
        mix = tree.nodes.new('ShaderNodeMixRGB')
        mix.blend_type = 'MULTIPLY'
        mix.label = 'Ambient Occlusion Multiply'
        mix['cme_ao_role'] = 'mix'
        mix.location = (shader.location.x-300, shader.location.y+240)
        mix.inputs[0].default_value = 1.0
        mix.inputs[1].default_value = base.default_value[:]
        if base.is_linked:
            tree.links.new(base.links[0].from_socket, mix.inputs[1])
        tree.links.new(mix.outputs[0], base)
    if image is not None:
        tex.image = image
    if factor is not None and not mix.inputs[0].is_linked:
        mix.inputs[0].default_value = max(0.0, min(1.0, factor))
    tree.links.new(tex.outputs['Color'], mix.inputs[2])
    _refresh_texture_material(mat)

def _orm_apply(mat, image=None, ao='Red', rough='Green', metal='Blue', use_metal=True, ao_factor=None, refresh=True):
    shader = principled(mat)
    if not shader: raise ValueError('No Principled BSDF found')
    tree = mat.node_tree
    tex = _orm_node(mat)
    if tex is None:
        if image is None: raise ValueError('Choose an ORM image first')
        tex = tree.nodes.new('ShaderNodeTexImage'); tex.label = 'ORM Packed Texture'; tex['cme_orm_role'] = 'texture'
        tex.location = (shader.location.x-850, shader.location.y-350)
        sep = tree.nodes.new('ShaderNodeSeparateColor'); sep.mode = 'RGB'; sep.label = 'ORM Channels'; sep['cme_orm_role'] = 'split'
        sep.location = (shader.location.x-560, shader.location.y-350)
        mix = tree.nodes.new('ShaderNodeMixRGB'); mix.blend_type = 'MULTIPLY'; mix.label = 'Ambient Occlusion Multiply'; mix['cme_orm_role'] = 'ao'
        mix.location = (shader.location.x-300, shader.location.y+100); mix.inputs[0].default_value = 1.0
        base = shader.inputs['Base Color']
        mix.inputs[1].default_value = base.default_value[:]
        if base.is_linked: tree.links.new(base.links[0].from_socket, mix.inputs[1])
        tree.links.new(tex.outputs['Color'], sep.inputs[0])
        tree.links.new(mix.outputs[0], base)
    else:
        sep = _orm_role(mat,'split'); mix = _orm_role(mat,'ao')
        if not sep or not mix: raise ValueError('ORM network was manually altered; remove ORM before rebuilding')
    if image is not None: tex.image = image
    if ao_factor is not None and not mix.inputs[0].is_linked:
        mix.inputs[0].default_value = max(0.0, min(1.0, ao_factor))
    tex['cme_orm_ao'] = ao; tex['cme_orm_rough'] = rough; tex['cme_orm_metal'] = metal; tex['cme_orm_use_metal'] = use_metal
    if not any(l.from_socket == sep.outputs[ao] for l in mix.inputs[2].links):
        tree.links.new(sep.outputs[ao], mix.inputs[2])
    for name, component, enabled in [('Roughness',rough,True),('Metallic',metal,use_metal)]:
        sock = _scalar_source_socket(shader.inputs[name])
        if enabled:
            if not any(l.from_node == sep for l in sock.links):
                key = 'cme_previous_' + name
                if key in tex: del tex[key]
                _orm_remember(tex,sock,name)
            if not any(l.from_socket == sep.outputs[component] for l in sock.links):
                tree.links.new(sep.outputs[component],sock)
        else: _orm_restore(tree,tex,sock,sep,name)
    if refresh: _refresh_texture_material(mat)


def _live_ao_factor(mat, mix, value):
    if mix and mix.type == 'MIX_RGB' and not mix.inputs[0].is_linked:
        if abs(mix.inputs[0].default_value - value) > 0.000001:
            mix.inputs[0].default_value = value


def _live_shader_redraw(mat, context):
    mat.node_tree.update_tag()
    mat.update_tag()
    wm = context.window_manager if context else bpy.context.window_manager
    if wm:
        for window in wm.windows:
            if window.screen:
                for area in window.screen.areas:
                    if area.type in {'VIEW_3D', 'NODE_EDITOR', 'PROPERTIES'}:
                        area.tag_redraw()


def _orm_live_update(self, context):
    # RNA update callbacks on operators receive OperatorProperties, not
    # necessarily the Python operator instance. Use an RNA guard.
    if not self.live_ready: return
    mat = bpy.data.materials.get(self.material_name)
    if not mat or not mat.is_editable: return
    tex = _orm_node(mat)
    if not tex: return
    state = (self.ao, self.rough, self.metal, self.use_metal)
    current = (tex.get('cme_orm_ao','Red'), tex.get('cme_orm_rough','Green'),
               tex.get('cme_orm_metal','Blue'), bool(tex.get('cme_orm_use_metal',True)))
    try:
        if state != current:
            _orm_apply(mat, ao=self.ao, rough=self.rough, metal=self.metal,
                       use_metal=self.use_metal, refresh=False)
            _live_shader_redraw(mat, context)
    except (ValueError, RuntimeError, KeyError, TypeError, ReferenceError) as exc:
        print('Compact Material Editor: ORM update failed:', exc)


class CME_OT_orm_settings(Operator):
    bl_idname = 'cme.orm_settings'
    bl_label = 'ORM Channel Settings'
    bl_options = {'UNDO'}
    material_name: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    live_ready: bpy.props.BoolProperty(default=False, options={'HIDDEN','SKIP_SAVE'})
    ao: bpy.props.EnumProperty(name='Ambient Occlusion',items=[(v,v,'') for v in ('Red','Green','Blue')],default='Red',update=_orm_live_update)
    rough: bpy.props.EnumProperty(name='Roughness',items=[(v,v,'') for v in ('Red','Green','Blue')],default='Green',update=_orm_live_update)
    metal: bpy.props.EnumProperty(name='Metallic',items=[(v,v,'') for v in ('Red','Green','Blue')],default='Blue',update=_orm_live_update)
    use_metal: bpy.props.BoolProperty(name='Use Metallic Channel',default=True,update=_orm_live_update)
    ao_factor: bpy.props.FloatProperty(name='AO Factor',description='0 disables AO; 1 applies full AO multiplication',default=1.0,min=0.0,max=1.0,subtype='FACTOR')
    def invoke(self,context,event):
        self._live = False
        self.live_ready = False
        mat = bpy.data.materials.get(self.material_name)
        tex = _orm_node(mat) if mat and mat.is_editable else None
        mix = _orm_role(mat,'ao') if tex else None
        shader = principled(mat) if tex else None
        if not tex or not mix or not shader or not _orm_role(mat,'split'): return {'CANCELLED'}
        self.ao=tex.get('cme_orm_ao','Red'); self.rough=tex.get('cme_orm_rough','Green'); self.metal=tex.get('cme_orm_metal','Blue'); self.use_metal=bool(tex.get('cme_orm_use_metal',True))
        self.ao_factor = mix.inputs[0].default_value
        self._last_channels = (self.ao,self.rough,self.metal,self.use_metal)
        self._original_factor = self.ao_factor
        self._original_links = [(sock, tuple(l.from_socket for l in sock.links)) for sock in (mix.inputs[2],_scalar_source_socket(shader.inputs['Roughness']),_scalar_source_socket(shader.inputs['Metallic']))]
        keys = ('cme_orm_ao','cme_orm_rough','cme_orm_metal','cme_orm_use_metal','cme_previous_Roughness','cme_previous_Metallic')
        self._original_props = {k: (list(tex[k]) if k.startswith('cme_previous_') else tex[k]) for k in keys if k in tex}
        self._original_keys = keys
        self._live = True
        self.live_ready = True
        return context.window_manager.invoke_props_dialog(self,width=320)
    def draw(self,context):
        self.layout.label(text='Live preview — Cancel restores changes',icon='INFO')
        self.layout.prop(self,'ao')
        mat = bpy.data.materials.get(self.material_name)
        mix = _orm_role(mat,'ao') if mat and mat.node_tree else None
        row = self.layout.row(); row.enabled = bool(mix and mix.type == 'MIX_RGB' and not mix.inputs[0].is_linked)
        if mix and mix.type == 'MIX_RGB':
            row.prop(mix.inputs[0], 'default_value', text='AO Factor', slider=True)
        else:
            row.label(text='AO node unavailable')
        self.layout.prop(self,'rough'); self.layout.prop(self,'use_metal')
        row=self.layout.row(); row.enabled=self.use_metal; row.prop(self,'metal')
    def execute(self,context):
        mat=bpy.data.materials.get(self.material_name)
        if not mat or not mat.is_editable: return {'CANCELLED'}
        try:
            if getattr(self,'_live',False):
                _orm_live_update(self,context)
                self._live=False
                self.live_ready=False
                _refresh_texture_material(mat)
            else:
                _orm_apply(mat,ao=self.ao,rough=self.rough,metal=self.metal,use_metal=self.use_metal,ao_factor=self.ao_factor)
        except (ValueError,RuntimeError,KeyError,TypeError) as exc: self.report({'ERROR'},str(exc)); return {'CANCELLED'}
        return {'FINISHED'}
    def cancel(self,context):
        if not getattr(self,'_live',False): return
        self._live=False
        self.live_ready=False
        mat=bpy.data.materials.get(self.material_name)
        if not mat or not mat.is_editable: return
        try:
            tex=_orm_node(mat)
            if not tex: return
            _live_ao_factor(mat,_orm_role(mat,'ao'),self._original_factor)
            for sock, sources in self._original_links:
                if tuple(l.from_socket for l in sock.links) != sources:
                    for l in list(sock.links): mat.node_tree.links.remove(l)
                    for source in sources: mat.node_tree.links.new(source,sock)
            for k in self._original_keys:
                if k in self._original_props: tex[k]=self._original_props[k]
                elif k in tex: del tex[k]
            _refresh_texture_material(mat)
        except (RuntimeError,ReferenceError,TypeError,KeyError) as exc: self.report({'WARNING'},str(exc))


class CME_OT_remove_orm(Operator):
    bl_idname = 'cme.remove_orm'
    bl_label = 'Remove ORM Network'
    bl_options = {'UNDO'}
    material_name: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    def execute(self,context):
        mat=bpy.data.materials.get(self.material_name)
        tex=_orm_node(mat) if mat and mat.is_editable else None
        shader=principled(mat) if tex else None
        if not shader: return {'CANCELLED'}
        tree=mat.node_tree; sep=_orm_role(mat,'split'); mix=_orm_role(mat,'ao')
        if sep:
            for name in ('Roughness','Metallic'): _orm_restore(tree,tex,_scalar_source_socket(shader.inputs[name]),sep,name)
        if mix:
            _bypass_managed_ao(tree, shader, mix)
        # Preserve nodes with external consumers, including their upstream chain.
        managed=[n for n in (tex,sep,mix) if n]
        for n in reversed(managed):
            if not any(o.is_linked for o in n.outputs): tree.nodes.remove(n)
            else: del n['cme_orm_role']
        _refresh_texture_material(mat)
        return {'FINISHED'}




def _separate_ao_live_update(self, context):
    if not getattr(self,'_live',False): return
    mat=bpy.data.materials.get(self.material_name)
    if mat and mat.is_editable:
        _live_ao_factor(mat,_ao_mix_node(mat),self.ao_factor)


class CME_OT_ao_settings(Operator):
    bl_idname = 'cme.ao_settings'
    bl_label = 'Ambient Occlusion Settings'
    bl_options = {'UNDO'}
    material_name: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    ao_factor: bpy.props.FloatProperty(name='AO Factor',description='0 disables AO; 1 applies full AO multiplication',default=1.0,min=0.0,max=1.0,subtype='FACTOR')
    def invoke(self,context,event):
        self._live = False
        mat = bpy.data.materials.get(self.material_name)
        mix = _ao_mix_node(mat) if mat and mat.is_editable else None
        if not mix:
            return {'CANCELLED'}
        self.ao_factor = mix.inputs[0].default_value if mix.type == 'MIX_RGB' else 1.0
        self._original_factor = self.ao_factor
        self._live = True
        return context.window_manager.invoke_props_dialog(self,width=300)
    def draw(self,context):
        mat = bpy.data.materials.get(self.material_name)
        mix = _ao_mix_node(mat) if mat and mat.node_tree else None
        row = self.layout.row()
        row.enabled = bool(mix and mix.type == 'MIX_RGB' and not mix.inputs[0].is_linked)
        if mix and mix.type == 'MIX_RGB':
            row.prop(mix.inputs[0], 'default_value', text='AO Factor', slider=True)
        else:
            row.label(text='AO node unavailable')
    def execute(self,context):
        mat=bpy.data.materials.get(self.material_name)
        if not mat or not mat.is_editable:
            return {'CANCELLED'}
        try:
            if not getattr(self, '_live', False):
                _live_ao_factor(mat, _ao_mix_node(mat), self.ao_factor)
            self._live = False
            _refresh_texture_material(mat)
        except (ValueError,RuntimeError,KeyError,TypeError) as exc:
            self.report({'ERROR'},str(exc)); return {'CANCELLED'}
        return {'FINISHED'}


    def cancel(self,context):
        if not getattr(self,'_live',False): return
        self._live=False
        mat=bpy.data.materials.get(self.material_name)
        if mat and mat.is_editable:
            _live_ao_factor(mat,_ao_mix_node(mat),self._original_factor)
            _refresh_texture_material(mat)


class CME_OT_remove_ao(Operator):
    bl_idname = 'cme.remove_ao'
    bl_label = 'Remove Ambient Occlusion Network'
    bl_options = {'UNDO'}
    material_name: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    def execute(self,context):
        mat=bpy.data.materials.get(self.material_name)
        tex=_ao_tex_node(mat) if mat and mat.is_editable else None
        shader=principled(mat) if tex else None
        mix=_ao_mix_node(mat) if tex else None
        if not shader or not mix:
            return {'CANCELLED'}
        tree=mat.node_tree
        _bypass_managed_ao(tree, shader, mix)
        for n in reversed([tex,mix]):
            if not any(o.is_linked for o in n.outputs):
                tree.nodes.remove(n)
            else:
                if 'cme_ao_role' in n:
                    del n['cme_ao_role']
        _refresh_texture_material(mat)
        return {'FINISHED'}


def draw_ao(layout,mat):
    box=layout.box(); box.label(text='Ambient Occlusion Texture')
    tex=_ao_tex_node(mat)
    row=box.row(align=True); row.operator_context='INVOKE_DEFAULT'
    op=row.operator('cme.choose_channel_image',text=tex.image.name if tex and tex.image else 'Choose Image',icon='IMAGE_DATA'); op.material_name=mat.name; op.channel='AO'
    row.operator_context='EXEC_DEFAULT'; op=row.operator('cme.browse_channel_image',text='',icon='FILEBROWSER'); op.material_name=mat.name; op.channel='AO'
    if tex:
        op=row.operator('cme.remove_ao',text='',icon='X'); op.material_name=mat.name
        mix = _ao_mix_node(mat)
        if mix and mix.type == 'MIX_RGB':
            row=box.row(); row.enabled=bool(mat.is_editable and not mix.inputs[0].is_linked)
            row.prop(mix.inputs[0],'default_value',text='AO Factor',slider=True)

def draw_orm(layout,mat):
    box=layout.box(); box.label(text='ORM Packed Texture')
    tex=_orm_node(mat)
    row=box.row(align=True); row.operator_context='INVOKE_DEFAULT'
    op=row.operator('cme.choose_channel_image',text=tex.image.name if tex and tex.image else 'Choose Image',icon='IMAGE_DATA'); op.material_name=mat.name; op.channel='ORM'
    row.operator_context='EXEC_DEFAULT'; op=row.operator('cme.browse_channel_image',text='',icon='FILEBROWSER'); op.material_name=mat.name; op.channel='ORM'
    if tex:
        op=row.operator('cme.remove_orm',text='',icon='X'); op.material_name=mat.name
        mix = _orm_role(mat,'ao')
        if mix and mix.type == 'MIX_RGB':
            row=box.row(); row.enabled=bool(mat.is_editable and not mix.inputs[0].is_linked)
            row.prop(mix.inputs[0],'default_value',text='AO Factor',slider=True)
        row=box.row(); row.operator_context='INVOKE_DEFAULT'; op=row.operator('cme.orm_settings',text='Channels / Metallic'); op.material_name=mat.name


def _image_target(material_name, node_name, channel):
    mat = bpy.data.materials.get(material_name)
    if not mat or not mat.is_editable or not mat.node_tree:
        raise ValueError('Material is missing or read-only')
    if channel == 'ORM':
        if not principled(mat): raise ValueError('No Principled BSDF found')
        return mat, _orm_node(mat)
    if channel == 'AO':
        if not principled(mat): raise ValueError('No Principled BSDF found')
        return mat, _ao_tex_node(mat)
    if node_name:
        node = mat.node_tree.nodes.get(node_name)
        if not node or node.type != 'TEX_IMAGE':
            raise ValueError('Texture node no longer exists')
        if channel == 'Base Color':
            sock = _editable_channel_socket(mat, channel)
            if not sock or node not in _channel_images(sock):
                raise ValueError('Base Color target changed; reopen the texture selector')
        return mat, node
    shader = principled(mat)
    sock = _editable_channel_socket(mat, channel)
    if not sock or sock.is_linked or channel not in {'Base Color','Metallic','Roughness','Alpha','Normal','Emission Color','Displacement','Subsurface Weight'}:
        raise ValueError('Shader channel is unavailable or already linked')
    return mat, None


def _assign_image_target(material_name, node_name, channel, image):
    mat, node = _image_target(material_name, node_name, channel)
    # Color space belongs to the Image datablock, not the texture node.
    data_channels = {'Normal', 'Roughness', 'Metallic', 'ORM', 'AO', 'Alpha', 'Displacement', 'Subsurface Weight'}
    desired = 'Non-Color' if channel in data_channels else 'sRGB' if channel in {'Base Color','Emission Color'} else None
    if not channel and node is not None:
        shader = principled(mat)
        if shader:
            channels = {name for name in data_channels | {'Base Color','Emission Color'}
                        if (sock := _editable_channel_socket(mat, name)) and sock.is_linked
                        and node in _channel_images(sock)}
            # A shared node serving color and data inputs is ambiguous.
            if channels and channels <= {'Base Color','Emission Color'}:
                desired = 'sRGB'
            elif channels and not channels.intersection({'Base Color','Emission Color'}):
                desired = 'Non-Color'
    if desired:
        image = _cme_image_variant(image, desired)
    if channel == 'ORM' or (node is not None and node.get('cme_orm_role') == 'texture'):
        image = _cme_image_variant(image, 'Non-Color')
        tex = _orm_node(mat)
        _orm_apply(mat,image,tex.get('cme_orm_ao','Red') if tex else 'Red',tex.get('cme_orm_rough','Green') if tex else 'Green',tex.get('cme_orm_metal','Blue') if tex else 'Blue',bool(tex.get('cme_orm_use_metal',True)) if tex else True)
        return
    if channel == 'AO' or (node is not None and node.get('cme_ao_role') == 'texture'):
        image = _cme_image_variant(image, 'Non-Color')
        mix = _ao_mix_node(mat)
        _ao_apply(mat, image, mix.inputs[0].default_value if mix and mix.type == 'MIX_RGB' else None)
        return
    if node is None:
        node = _create_channel_texture(mat, channel)
    node.image = image
    if channel == 'Emission Color':
        strength = principled(mat).inputs.get('Emission Strength')
        if strength and not strength.is_linked and strength.default_value == 0: strength.default_value = 1.0
    _refresh_texture_material(mat)


def _refresh_texture_material(mat):
    mat.node_tree.update_tag()
    mat.update_tag()
    identity = _preview_identity(mat)
    _forget_preview(identity)
    for grid in list(_grid_instances):
        if grid.closed or grid.history_suspended or grid.live_context() is None: continue
        key = (mat.name, mat.as_pointer())
        if key not in grid.preview_signatures: continue
        _mark_grid_preview_dirty(grid, mat, key, monotonic())
        grid.preview_signatures[key] = _preview_signature(mat)
        try: grid.redraw()
        except (ReferenceError, RuntimeError): pass


# One file selector per window. Keep overlay input out of native file dialogs.
_image_browser_windows = set()
_image_browser_pending = {}
_image_browser_cooldown = {}

def _finish_image_browser(key):
    if key is not None:
        _image_browser_pending.pop(key, None)
        _image_browser_windows.discard(key)
        # Native file selection can dispatch a trailing click after restoring
        # the originating editor. Do not let it schedule a second browser.
        _image_browser_cooldown[key] = monotonic() + 1.0


def _launch_image_browser():
    pending = list(_image_browser_pending.items())
    _image_browser_pending.clear()
    for key, (screen_key, area_key, region_key, kwargs) in pending:
        try:
            if key not in _image_browser_windows:
                continue
            live = _find_live_area(key, screen_key, area_key, region_key)
            if live is None:
                _finish_image_browser(key)
                continue
            _, window, area, region = live
            with bpy.context.temp_override(window=window, area=area, region=region):
                result = bpy.ops.cme.open_channel_image('INVOKE_DEFAULT', **kwargs)
            if 'RUNNING_MODAL' not in result:
                _image_browser_windows.discard(key)
        except (RuntimeError, ReferenceError, TypeError, ValueError):
            _image_browser_windows.discard(key)
    return None

class CME_OT_browse_channel_image(Operator):
    bl_idname = 'cme.browse_channel_image'
    bl_label = 'Open Image File'
    material_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    node_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    channel: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        try:
            _image_target(self.material_name, self.node_name, self.channel)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        window, area = context.window, context.area
        if not window or not area: return {'CANCELLED'}
        region = next((r for r in area.regions if r.type == 'WINDOW'), None)
        if region is None: return {'CANCELLED'}
        key = window.as_pointer()
        if key in _image_browser_windows or monotonic() < _image_browser_cooldown.get(key, 0):
            return {'CANCELLED'}
        _image_browser_windows.add(key)
        _image_browser_pending[key] = (window.screen.as_pointer(), area.as_pointer(), region.as_pointer(), dict(material_name=self.material_name, node_name=self.node_name, channel=self.channel))
        if not bpy.app.timers.is_registered(_launch_image_browser):
            bpy.app.timers.register(_launch_image_browser, first_interval=0.1)
        return {'FINISHED'}

class CME_OT_open_channel_image(Operator):
    bl_idname = 'cme.open_channel_image'
    bl_label = 'Open Image File'
    bl_options = {'UNDO'}
    material_name: bpy.props.StringProperty(options={'HIDDEN'})
    node_name: bpy.props.StringProperty(options={'HIDDEN'})
    channel: bpy.props.StringProperty(options={'HIDDEN'})
    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(default='*.png;*.jpg;*.jpeg;*.tga;*.tif;*.tiff;*.exr;*.hdr;*.bmp;*.dds;*.webp;*.psd;*.jp2', options={'HIDDEN'})

    def invoke(self, context, event):
        try: _image_target(self.material_name, self.node_name, self.channel)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        self._browser_key = context.window.as_pointer() if context.window else None
        try:
            context.window_manager.fileselect_add(self)
        except Exception:
            _image_browser_windows.discard(self._browser_key)
            raise
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        _finish_image_browser(getattr(self, '_browser_key', None))

    def execute(self, context):
        key = getattr(self, '_browser_key', None)
        if key is None:
            self.report({'WARNING'}, 'Open the image browser using the texture folder button'); return {'CANCELLED'}
        if getattr(self, '_completed', False): return {'CANCELLED'}
        self._completed = True
        try:
            _image_target(self.material_name, self.node_name, self.channel)
            if not self.filepath: return {'CANCELLED'}
            image = bpy.data.images.load(bpy.path.abspath(self.filepath), check_existing=True)
            _assign_image_target(self.material_name, self.node_name, self.channel, image)
        except (ValueError, RuntimeError, OSError, TypeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        finally:
            _finish_image_browser(key)
        self.report({'INFO'}, 'Assigned image: ' + image.name)
        return {'FINISHED'}


class CME_OT_choose_channel_image(Operator):
    bl_idname = 'cme.choose_channel_image'
    bl_label = 'Select Existing Image'
    bl_options = {'UNDO'}
    material_name: bpy.props.StringProperty(options={'HIDDEN'})
    node_name: bpy.props.StringProperty(options={'HIDDEN'})
    channel: bpy.props.StringProperty(options={'HIDDEN'})
    image_name: bpy.props.StringProperty(name='Image')

    def invoke(self, context, event):
        try: _, node = _image_target(self.material_name, self.node_name, self.channel)
        except ValueError as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        self.image_name = node.image.name if node and node.image else ''
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        self.layout.prop_search(self, 'image_name', bpy.data, 'images', text='Image')
        row = self.layout.row()
        row.operator_context = 'EXEC_DEFAULT'
        op = row.operator('cme.browse_channel_image', text='Open Image from Disk', icon='FILEBROWSER')
        op.material_name = self.material_name
        op.node_name = self.node_name
        op.channel = self.channel

    def execute(self, context):
        image = bpy.data.images.get(self.image_name)
        if not image:
            self.report({'WARNING'}, 'Select an existing image first'); return {'CANCELLED'}
        try: _assign_image_target(self.material_name, self.node_name, self.channel, image)
        except (ValueError, RuntimeError, TypeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        return {'FINISHED'}


class CME_OT_remove_texture(Operator):
    bl_idname = 'cme.remove_texture'
    bl_label = 'Remove Texture Image'
    bl_description = 'Clear this image texture node without deleting the image or changing shader links; shared nodes affect every connected channel'
    bl_options = {'UNDO'}
    material_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    node_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        try:
            mat, node = _image_target(self.material_name, self.node_name, '')
            if node is None or node.image is None:
                return {'CANCELLED'}
            node.image = None
            _refresh_texture_material(mat)
        except (ValueError, RuntimeError, TypeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class CME_OT_disconnect_channel(Operator):
    bl_idname = 'cme.disconnect_channel'
    bl_label = 'Disconnect Shader Channel'
    bl_description = 'Disconnect this shader input and restore its default value; keep all existing nodes and images'
    bl_options = {'UNDO'}
    material_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    channel: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        mat = bpy.data.materials.get(self.material_name)
        node = principled(mat) if mat and mat.is_editable else None
        sock = _editable_channel_socket(mat, self.channel) if node else None
        if not sock or not sock.is_linked:
            return {'CANCELLED'}
        try:
            for link in list(sock.links):
                mat.node_tree.links.remove(link)
            _refresh_texture_material(mat)
        except (RuntimeError, TypeError, ReferenceError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def draw_disconnect_channel(row, mat, sock, channel=None):
    row.operator_context = 'EXEC_DEFAULT'
    op = row.operator('cme.disconnect_channel', text='', icon='UNLINKED')
    op.material_name = mat.name
    op.channel = channel or sock.name


def draw_image_buttons(layout, mat, node=None, channel=''):
    row = layout.row(align=True)
    row.operator_context = 'INVOKE_DEFAULT'
    for op_id, label, icon in (('cme.choose_channel_image', (node.image.name if node and node.image else 'Select Image'), 'IMAGE_DATA'), ('cme.browse_channel_image', '', 'FILEBROWSER')):
        row.operator_context = 'EXEC_DEFAULT' if op_id == 'cme.browse_channel_image' else 'INVOKE_DEFAULT'
        op = row.operator(op_id, text=label, icon=icon)
        op.material_name = mat.name
        op.node_name = node.name if node else ''
        op.channel = channel
    if node:
        shader = principled(mat)
        sock = _editable_channel_socket(mat, channel) if shader and channel else None
        if sock and sock.is_linked and len(_channel_images(sock)) == 1:
            row.operator_context = 'EXEC_DEFAULT'
            op = row.operator('cme.disconnect_channel', text='', icon='X')
            op.material_name = mat.name
            op.channel = channel
        elif node.image and not channel:
            row.operator_context = 'EXEC_DEFAULT'
            op = row.operator('cme.remove_texture', text='', icon='X')
            op.material_name = mat.name
            op.node_name = node.name


# Vertex blend creation and explicit editing of existing generated materials.
_BLEND_CHANNELS = ('Base Color','Normal','Roughness','Metallic','Alpha','Height','ORM Packed','Ambient Occlusion','Displacement','Detail Normal')

# Temporary scalar preview nodes are created only when a slider changes.
_vertex_live_sessions = {}
_vertex_dialogs = {}

def _vertex_live_restore(token):
    state = _vertex_live_sessions.pop(token, None)
    if not state: return
    mat = bpy.data.materials.get(state['name'])
    if not mat or str(mat.session_uid) != state['uid'] or not mat.node_tree: return
    tree = mat.node_tree
    for dest_name, idx, temp_name, source_name, source_idx, original in state['patches'].values():
        dest = tree.nodes.get(dest_name); temp = tree.nodes.get(temp_name)
        if dest and temp:
            sock = dest.inputs[idx]
            if sock.is_linked and sock.links[0].from_node == temp:
                tree.links.remove(sock.links[0])
                source = tree.nodes.get(source_name) if source_name else None
                if source: tree.links.new(source.outputs[source_idx], sock)
                else: sock.default_value = original
            tree.nodes.remove(temp)
    for name in state.get('extra_nodes', ()):
        node = tree.nodes.get(name)
        if node: tree.nodes.remove(node)
    for name, value in state.get('height_original', {}).items():
        node = tree.nodes.get(name)
        if node and node.type == 'VALUE': node.outputs[0].default_value = value
    mat.node_tree.update_tag(); mat.update_tag()


def _vertex_live_color_normal(self, state, tree, by_label, order):
    nodes = tree.nodes
    for j,i in enumerate(order):
        for k,ch in ((0,'Base Color'),(1,'Normal')):
            if getattr(self,f'path_{i}_{k}').strip() or getattr(self,f'image_{i}_{k}') != state['images'][i,k]: continue
            key=(i,k)
            factor=tuple(v*getattr(self,f'brightness_{i}') for v in getattr(self,f'tint_{i}'))+(1.0,) if k==0 else getattr(self,f'intensity_{i}_1')
            if key not in state['patches'] and factor==state['appearance'][key]: continue
            if key not in state['patches']:
                dest=by_label.get(f'{ch} Blend {max(1,j)}')
                if not dest or dest.type!='MIX_RGB': continue
                idx=1 if j==0 else 2
                if k==1:
                    detail=by_label.get(f'Layer {i} - Detail Normal Blend')
                    if detail and detail.type=='MIX_RGB': dest=detail; idx=1
                sock=dest.inputs[idx]
                source=sock.links[0].from_socket if sock.is_linked else None
                old_name=source.node.name if source else ''
                old_idx=list(source.node.outputs).index(source) if source else 0
                original=tuple(sock.default_value)
                tex=by_label.get(f'Layer {i} - {ch}')
                if k==1 and not tex: continue
                if k==0:
                    temp=nodes.new('ShaderNodeMixRGB'); temp.blend_type='MULTIPLY'; temp.inputs[0].default_value=1.0
                    if tex: tree.links.new(tex.outputs['Color'],temp.inputs[1])
                    else: temp.inputs[1].default_value=(.8,.8,.8,1)
                    temp.inputs[2].default_value=factor
                else:
                    delta=nodes.new('ShaderNodeVectorMath'); delta.operation='SUBTRACT'; delta.inputs[1].default_value=(.5,.5,1)
                    scale=nodes.new('ShaderNodeVectorMath'); scale.operation='SCALE'; scale.inputs['Scale'].default_value=factor
                    temp=nodes.new('ShaderNodeVectorMath'); temp.operation='ADD'; temp.inputs[1].default_value=(.5,.5,1)
                    for extra in (delta,scale):
                        extra.label='Live Preview | Normal'; state['extra_nodes'].append(extra.name)
                    tree.links.new(tex.outputs['Color'],delta.inputs[0]); tree.links.new(delta.outputs['Vector'],scale.inputs[0]); tree.links.new(scale.outputs['Vector'],temp.inputs[0])
                    state['normal_scales'][key]=scale.name
                temp.label=f'Live Preview | Layer {i} {ch}'
                temp.location=(dest.location.x-220,dest.location.y-180)
                state['patches'][key]=(dest.name,idx,temp.name,old_name,old_idx,original)
                tree.links.new(temp.outputs[0],sock)
            temp=nodes.get(state['patches'][key][2])
            if not temp: continue
            if k==0: temp.inputs[2].default_value=factor
            else:
                scale=nodes.get(state['normal_scales'][key])
                if scale: scale.inputs['Scale'].default_value=factor
    if self.height_lerp and state['height_lerp']:
        for label,prop in (('Height Influence','height_strength'),('Transition Width','height_transition'),('Paint Response','height_response')):
            node=by_label.get(label)
            if node and node.type=='VALUE':
                value=getattr(self,prop)
                if abs(node.outputs[0].default_value-value)>1e-6:
                    state['height_original'].setdefault(node.name,node.outputs[0].default_value)
                    node.outputs[0].default_value=value


def _vertex_live_update(self, context):
    state = _vertex_live_sessions.get(self.live_token)
    if not state: return
    mat = bpy.data.materials.get(state['name'])
    if not mat or str(mat.session_uid) != state['uid'] or not mat.node_tree: return
    if self.blend_mode != state['mode'] or self.mask_source != state['mask_source'] or self.mask_layout != state['mask_layout']: return
    tree = mat.node_tree; nodes = tree.nodes
    by_label = {n.label:n for n in nodes if n.label}
    order = (4,5,1,2,3,6) if state['mode']=='RGBAWB' else (5,4,1,2,3) if state['mode']=='RGBWB' and state['mask_source']=='TEXTURE' and state['mask_layout']=='PACKED' else (4,5,1,2,3) if state['mode']=='RGBWB' else (4,1,2,3) if state['mode']=='RGBW' else (1,2,3) if state['mode']=='RGB' else (1,2)
    _vertex_live_color_normal(self,state,tree,by_label,order)
    for j,i in enumerate(order):
        for k,ch in ((2,'Roughness'),(3,'Metallic')):
            key=(i,k)
            # Image and inversion changes are structural; apply those on OK.
            if any(getattr(self,f'path_{i}_{c}').strip() or getattr(self,f'image_{i}_{c}') != state['images'][i,c] for c in (k,6)): continue
            if getattr(self,f'invert_{i}_{k}') != state['invert'][i,k]: continue
            strength=getattr(self,f'intensity_{i}_{k}'); offset=getattr(self,f'offset_{i}_{k}')
            use_metal=getattr(self,f'orm_metal_{i}')
            original=state['values'][i,k]
            if key not in state['patches'] and (strength,offset,use_metal)==original: continue
            if key not in state['patches']:
                dest=by_label.get(f'{ch} Blend {max(1,j)}')
                if not dest or dest.type!='MIX' or dest.data_type!='FLOAT': continue
                idx=2 if j==0 else 3
                sock=dest.inputs[idx]
                source=sock.links[0].from_socket if sock.is_linked else None
                old_name=source.node.name if source else ''
                old_idx=list(source.node.outputs).index(source) if source else 0
                old_value=sock.default_value
                raw=source
                if raw and raw.node.label==f'Layer {i} - {ch} Adjustment' and raw.node.inputs[0].is_linked:
                    raw=raw.node.inputs[0].links[0].from_socket
                separate=bool(state['images'][i,k])
                packed=by_label.get(f'Layer {i} - ORM Channels') if not separate else None
                if packed and k==3 and raw is None:
                    raw=packed.outputs['Blue']
                    # Disabled ORM metallic may have no inversion node in the original graph.
                    if state['invert'][i,k]: continue
                if raw and raw.node.label.endswith('(default)'): raw=None
                temp=nodes.new('ShaderNodeMath'); temp.operation='MULTIPLY_ADD'; temp.use_clamp=True
                temp.label=f'Live Preview | Layer {i} {ch}'; temp.location=(dest.location.x-220,dest.location.y-180)
                if raw: tree.links.new(raw,temp.inputs[0])
                else: temp.inputs[0].default_value=.5 if k==2 else 0.0
                tree.links.new(temp.outputs[0],sock)
                state['patches'][key]=(dest.name,idx,temp.name,old_name,old_idx,old_value)
            temp=nodes.get(state['patches'][key][2])
            if not temp: continue
            packed=bool(state['images'][i,6]) and not state['images'][i,k]
            disabled=k==3 and packed and not use_metal
            temp.inputs[1].default_value=0.0 if disabled else strength
            temp.inputs[2].default_value=0.0 if disabled else offset
    for j,i in enumerate(order):
        key=(i,7)
        if any(getattr(self,f'path_{i}_{c}').strip() or getattr(self,f'image_{i}_{c}') != state['images'][i,c] for c in (6,7)): continue
        strength=getattr(self,f'ao_strength_{i}')
        if key not in state['patches'] and strength==state['ao_strength'][i]: continue
        if key not in state['patches']:
            dest=by_label.get(f'ORM AO Blend {max(1,j)}')
            if not dest or dest.type!='MIX' or dest.data_type!='FLOAT': continue
            idx=2 if j==0 else 3
            sock=dest.inputs[idx]
            source=sock.links[0].from_socket if sock.is_linked else None
            if source is None: continue
            raw=source
            if raw.node.label==f'Layer {i} - AO Adjustment' and raw.node.inputs[0].is_linked:
                raw=raw.node.inputs[0].links[0].from_socket
            temp=nodes.new('ShaderNodeMath'); temp.operation='MULTIPLY_ADD'; temp.use_clamp=True
            temp.label=f'Live Preview | Layer {i} AO'; temp.location=(dest.location.x-220,dest.location.y-180)
            tree.links.new(raw,temp.inputs[0])
            state['patches'][key]=(dest.name,idx,temp.name,source.node.name,list(source.node.outputs).index(source),sock.default_value)
            tree.links.new(temp.outputs[0],sock)
        temp=nodes.get(state['patches'][key][2])
        if temp:
            temp.inputs[1].default_value=strength
            temp.inputs[2].default_value=1.0-strength
    disp_values=[('Vertex Displacement Scale',self.displacement_scale)]
    for i in order:
        if not getattr(self,f'path_{i}_9').strip() and getattr(self,f'image_{i}_9')==state['images'].get((i,9)):
            disp_values.append((f'Layer {i} - Detail Normal Strength',getattr(self,f'detail_strength_{i}')))
        if not getattr(self,f'path_{i}_4').strip() and getattr(self,f'image_{i}_4')==state['images'].get((i,4)):
            disp_values.append((f'Layer {i} - Opacity Strength',getattr(self,f'opacity_strength_{i}')))
        if getattr(self,f'path_{i}_8').strip() or getattr(self,f'image_{i}_8') != state['images'][i,8] or getattr(self,f'disp_invert_{i}') != state['disp_invert'][i]: continue
        disp_values.extend(((f'Layer {i} - Displacement Strength',getattr(self,f'disp_strength_{i}')),(f'Layer {i} - Displacement Midlevel',getattr(self,f'disp_mid_{i}'))))
    for label,value in disp_values:
        node=by_label.get(label)
        if node and node.type=='VALUE' and abs(node.outputs[0].default_value-value)>1e-6:
            state['height_original'].setdefault(node.name,node.outputs[0].default_value)
            node.outputs[0].default_value=value
    tree.update_tag(); mat.update_tag()

class CME_OT_vertex_blend(Operator):
    bl_idname = 'cme.vertex_blend'
    bl_label = 'Vertex Paint Blend Material'
    bl_options = {'UNDO'}
    live_token: bpy.props.StringProperty(default='',options={'HIDDEN','SKIP_SAVE'})
    dialog_token: bpy.props.StringProperty(default='',options={'HIDDEN','SKIP_SAVE'})
    blend_mode: bpy.props.EnumProperty(name='Blend Mode',items=[('RGBAWB','RGBA + White + Black - 6 layers','RGB color mask plus white, black and alpha overlay; texture masks only'),('RGBWB','RGB + White + Black - 5 layers','Independent white and black layers plus RGB'),('RGBW','RGB + White - 4 layers','White or black base, plus red, green and blue painted layers'),('RGB','RGB - 3 layers','Normalized RGB weights'),('ALPHA','Two Layers','Choose black/white, alpha, RGB channels or a color pair')],default='RGBW')
    mask_source: bpy.props.EnumProperty(name='Blend Source',items=[('VERTEX','Vertex Colors','Paint mesh color attributes'),('TEXTURE','RGB / Alpha Texture Mask','Use a UV-mapped image instead of vertex colors')],default='VERTEX')
    mask_image: bpy.props.StringProperty(name='Blend Mask Image')
    mask_path: bpy.props.StringProperty(name='Open Mask',subtype='FILE_PATH')
    mask_layout: bpy.props.EnumProperty(name='Mask Layout',items=[('PACKED','Packed RGBA Channels','Independent channel weights; fifth layer uses remaining weight'),('LEGACY','RGB Paint Colors','Interpret white and black as paint colors, as in older materials')],default='PACKED')
    alpha_mask_channel: bpy.props.EnumProperty(name='Blend Colors / Channel',items=[('ALPHA','Alpha','Alpha 0 to 1'),('LUMINANCE','Black / White','Grayscale RGB: black selects layer 1, white selects layer 2'),('RED','Black / Red','Red channel'),('GREEN','Black / Green','Green channel'),('BLUE','Black / Blue','Blue channel'),('RG','Red / Green','Normalized red and green weights'),('RB','Red / Blue','Normalized red and blue weights'),('GB','Green / Blue','Normalized green and blue weights')],default='ALPHA')
    attribute: bpy.props.StringProperty(name='Color Attribute',default='BlendMask')
    material_name: bpy.props.StringProperty(name='Material Name',default='Vertex Blend')
    existing_material: bpy.props.StringProperty(default='',options={'HIDDEN','SKIP_SAVE'})
    assign: bpy.props.BoolProperty(name='Assign to Active Mesh Slot',default=True)
    height_lerp: bpy.props.BoolProperty(name='Height Blend (Optimized)',description='Use compact shared height masks to shape vertex-painted transitions',default=False)
    height_strength: bpy.props.FloatProperty(name='Height Influence',default=1.0,min=0.0,max=4.0,update=_vertex_live_update)
    height_transition: bpy.props.FloatProperty(name='Transition Width',default=0.15,min=0.01,max=1.0,update=_vertex_live_update)
    height_method: bpy.props.EnumProperty(name='Height Method',items=[('BASE','Underlying Height','Higher underlying areas resist the overlay; ideal for plaster over bricks'),('RELATIVE','Both Heights','Compare the height of both layers'),('OVERLAY','Overlay Height','Higher overlay areas appear first')],default='BASE')
    height_response: bpy.props.FloatProperty(name='Paint Response',description='Higher values give more brush buildup before the overlay covers the underlying material; 1 is the original response',default=2.5,min=0.25,max=6.0,update=_vertex_live_update)
    height_invert: bpy.props.BoolProperty(name='Invert Heights',default=False)
    height_debug: bpy.props.BoolProperty(name='Preview Blend Mask',description='Show the final layer weights as unlit RGB (or grayscale in Alpha mode)',default=False)

    uv_tiling: bpy.props.FloatVectorProperty(name='Tiling', size=2, default=(1.0,1.0), min=0.001, soft_max=32.0)
    uv_offset: bpy.props.FloatVectorProperty(name='UV Offset', size=2, default=(0.0,0.0), soft_min=-2.0, soft_max=2.0)
    uv_rotation: bpy.props.FloatProperty(name='Rotation', subtype='ANGLE', default=0.0)

    displacement_scale: bpy.props.FloatProperty(name='Displacement Scale',default=0.01,min=0.0,soft_max=0.2,subtype='DISTANCE',update=_vertex_live_update)

    def invoke(self,context,event):
        self.live_token=''
        self.mask_layout='PACKED'; self.mask_source='VERTEX'; self.mask_image=''; self.mask_path=''; self.alpha_mask_channel='ALPHA'
        self.displacement_scale=0.01
        self.uv_tiling=(1,1); self.uv_offset=(0,0); self.uv_rotation=0
        mat=material(context.scene)
        self.existing_material=''
        self.blend_mode='RGBW'; self.attribute='BlendMask'; self.material_name='Vertex Blend'
        self.assign=True; self.height_lerp=False; self.height_strength=1.0; self.height_transition=0.15
        self.height_method='BASE'; self.height_invert=False; self.height_debug=False; self.height_response=2.5
        for i in range(1,7):
            setattr(self,f'detail_strength_{i}',1.0)
            setattr(self,f'opacity_source_{i}','COLOR')
            setattr(self,f'opacity_strength_{i}',1.0)
            setattr(self,f'tint_{i}',(1.0,1.0,1.0))
            setattr(self,f'brightness_{i}',1.0)
            setattr(self,f'orm_metal_{i}',True)
            setattr(self,f'ao_strength_{i}',1.0)
            setattr(self,f'disp_strength_{i}',1.0)
            setattr(self,f'disp_mid_{i}',0.5)
            setattr(self,f'disp_invert_{i}',False)
            for k in (2,3): setattr(self,f'offset_{i}_{k}',0.0)
            for k in (1,2,3):
                setattr(self,f'intensity_{i}_{k}',1.0)
            for k in range(len(_BLEND_CHANNELS)):
                setattr(self,f'image_{i}_{k}',''); setattr(self,f'path_{i}_{k}','')
                if 2<=k<=5: setattr(self,f'invert_{i}_{k}',False)
        if mat and mat.node_tree and mat.get('cme_vertex_blend_mode') in {'RGBAWB','RGBWB','RGBW','RGB','ALPHA'}:
            if not mat.is_editable:
                self.report({'ERROR'},'This blend material is read-only'); return {'CANCELLED'}
            self.existing_material=mat.name
            self.uv_tiling=tuple(mat.get('cme_blend_uv_tiling',(1,1)))
            self.uv_offset=tuple(mat.get('cme_blend_uv_offset',(0,0)))
            self.uv_rotation=float(mat.get('cme_blend_uv_rotation',0))
            self.material_name=mat.name
            self.blend_mode=mat['cme_vertex_blend_mode']
            self.attribute=mat.get('cme_vertex_blend_attribute','BlendMask')
            self.mask_source=mat.get('cme_blend_mask_source','VERTEX')
            self.mask_layout=mat.get('cme_blend_mask_layout','LEGACY') if self.mask_source=='TEXTURE' else 'PACKED'
            self.alpha_mask_channel=mat.get('cme_blend_alpha_channel','ALPHA') if self.mask_source=='TEXTURE' or mat.get('cme_vertex_two_layer_colors') else 'ALPHA'
            mask_node=next((x for x in mat.node_tree.nodes if x.type=='TEX_IMAGE' and x.get('cme_blend_mask')),None)
            if mask_node and mask_node.image: self.mask_image=mask_node.image.name
            self.height_lerp=bool(mat.get('cme_vertex_height_lerp',False))
            self.assign=False
            self.displacement_scale=float(mat.get('cme_vertex_displacement_scale',0.01))
            self.height_method=mat.get('cme_vertex_height_method','BASE')
            self.height_response=float(mat.get('cme_vertex_height_response',2.5))
            self.height_invert=bool(mat.get('cme_vertex_height_invert',False))
            self.height_debug=bool(mat.get('cme_vertex_height_debug',False))
            for i in range(1,7):
                setattr(self,f'detail_strength_{i}',float(mat.get(f'cme_vertex_detail_strength_{i}',1.0)))
                setattr(self,f'opacity_source_{i}',mat.get(f'cme_vertex_opacity_source_{i}','COLOR'))
                setattr(self,f'opacity_strength_{i}',float(mat.get(f'cme_vertex_opacity_strength_{i}',1.0)))
                setattr(self,f'tint_{i}',tuple(mat.get(f'cme_vertex_tint_{i}',(1.0,1.0,1.0))))
                setattr(self,f'brightness_{i}',float(mat.get(f'cme_vertex_brightness_{i}',1.0)))
                setattr(self,f'orm_metal_{i}',bool(mat.get(f'cme_vertex_orm_metal_{i}',True)))
                setattr(self,f'ao_strength_{i}',float(mat.get(f'cme_vertex_ao_strength_{i}',1.0)))
                setattr(self,f'disp_strength_{i}',float(mat.get(f'cme_vertex_disp_strength_{i}',1.0)))
                setattr(self,f'disp_mid_{i}',float(mat.get(f'cme_vertex_disp_mid_{i}',0.5)))
                setattr(self,f'disp_invert_{i}',bool(mat.get(f'cme_vertex_disp_invert_{i}',False)))
                for k in (2,3): setattr(self,f'offset_{i}_{k}',float(mat.get(f'cme_vertex_offset_{i}_{k}',0.0)))
                for k in (1,2,3):
                    setattr(self,f'intensity_{i}_{k}',float(mat.get(f'cme_vertex_intensity_{i}_{k}',1.0)))
                for k in range(2,6):
                    setattr(self,f'invert_{i}_{k}',bool(mat.get(f'cme_vertex_invert_{i}_{k}',False)))
            nodes=mat.node_tree.nodes
            for node in nodes:
                if node.type=='VERTEX_COLOR' and node.label=='Vertex Paint Mask':
                    self.attribute=node.layer_name or self.attribute
                elif node.type=='VALUE' and node.label=='Height Influence':
                    self.height_strength=node.outputs[0].default_value
                elif node.type=='VALUE' and node.label=='Paint Response':
                    self.height_response=node.outputs[0].default_value
                elif node.type=='VALUE' and node.label=='Transition Width':
                    self.height_transition=node.outputs[0].default_value
                elif node.type=='TEX_IMAGE' and node.image:
                    for i in range(1,7):
                        for k,ch in enumerate(_BLEND_CHANNELS):
                            if node.label==f'Layer {i} - {ch}':
                                setattr(self,f'image_{i}_{k}',node.image.name)
        self._start_live_session()
        self.dialog_token=str(monotonic())
        _vertex_dialogs[self.dialog_token]=self
        result=context.window_manager.invoke_props_dialog(self,width=1600 if self.blend_mode=='RGBAWB' else 1400 if self.blend_mode=='RGBWB' else 1180 if self.blend_mode in {'RGBW','RGBWB'} else 1000,confirm_text='Apply')
        if 'RUNNING_MODAL' not in result: self.cancel(context)
        return result

    def _start_live_session(self):
        mat=bpy.data.materials.get(self.existing_material)
        if mat and mat.node_tree:
            token=str(monotonic())
            self.live_token=token
            _vertex_live_sessions[token]={'name':mat.name,'uid':str(mat.session_uid),'mode':self.blend_mode,'mask_source':self.mask_source,'mask_layout':self.mask_layout,'patches':{},'extra_nodes':[], 'normal_scales':{}, 'height_original':{}, 'height_lerp':self.height_lerp,
                'appearance':{(i,k): (tuple(v*getattr(self,f'brightness_{i}') for v in getattr(self,f'tint_{i}'))+(1.0,) if k==0 else getattr(self,f'intensity_{i}_1')) for i in range(1,7) for k in (0,1)},
                'images':{(i,k):getattr(self,f'image_{i}_{k}') for i in range(1,7) for k in (0,1,2,3,4,6,7,8,9)},
                'disp_invert':{i:getattr(self,f'disp_invert_{i}') for i in range(1,7)},
                'ao_strength':{i:getattr(self,f'ao_strength_{i}') for i in range(1,7)},
                'invert':{(i,k):getattr(self,f'invert_{i}_{k}') for i in range(1,7) for k in (2,3)},
                'values':{(i,k):(getattr(self,f'intensity_{i}_{k}'),getattr(self,f'offset_{i}_{k}'),getattr(self,f'orm_metal_{i}')) for i in range(1,7) for k in (2,3)}}

    def cancel(self,context):
        _vertex_dialogs.pop(self.dialog_token,None)
        _vertex_live_restore(self.live_token)
        self.live_token=''

    def draw(self,context):
        l=self.layout
        row=l.row(); row.scale_y=1.35
        row.operator('cme.vertex_blend_apply_top',text='Apply',icon='CHECKMARK').dialog_token=self.dialog_token
        if self.existing_material:
            l.label(text='Editing: '+self.existing_material,icon='MATERIAL')
        l.prop(self,'blend_mode',expand=True)
        l.prop(self,'material_name'); l.prop(self,'mask_source',expand=True)
        if self.mask_source=='VERTEX':
            l.prop(self,'attribute')
            if self.blend_mode=='RGBAWB': l.label(text='Six layers require Texture Mask source',icon='ERROR')
        else:
            l.prop_search(self,'mask_image',bpy.data,'images',text='RGBA Mask')
            if self.blend_mode not in {'ALPHA','RGBAWB'}: l.prop(self,'mask_layout')
            l.prop(self,'mask_path')
        if self.blend_mode=='ALPHA': l.prop(self,'alpha_mask_channel')
        l.prop(self,'assign')
        box=l.box(); box.label(text='Texture Mapping (all layers; mask unchanged)')
        row=box.row(align=True); row.prop(self,'uv_tiling'); row.prop(self,'uv_offset'); row.prop(self,'uv_rotation')
        l.prop(self,'height_lerp')
        if self.height_lerp:
            l.prop(self,'height_method')
            row=l.row(align=True); row.prop(self,'height_strength'); row.prop(self,'height_transition')
            l.prop(self,'height_response',slider=True)
            l.label(text='Higher Paint Response = slower coverage; 1 = original response.')
            row=l.row(align=True); row.prop(self,'height_invert'); row.prop(self,'height_debug')
            base_i = 4 if self.blend_mode=='RGBAWB' else 5 if self.blend_mode=='RGBWB' and self.mask_source=='TEXTURE' and self.mask_layout=='PACKED' else 4 if self.blend_mode in {'RGBW','RGBWB'} else 1
            l.label(text=f'Underlying Height: assign the base height to layer {base_i}.')
            if self.height_method=='BASE' and not (getattr(self,f'image_{base_i}_5') or getattr(self,f'path_{base_i}_5')): l.label(text=f'Layer {base_i} height is missing; assign it for a textured transition.',icon='ERROR')
        packed_mask = self.mask_source=='TEXTURE' and self.mask_layout=='PACKED' and self.blend_mode!='RGBAWB'
        if self.blend_mode=='RGBAWB':
            l.label(text='RGB + white + black; alpha overlays Layer 6 (0 = RGB colors, 1 = alpha layer).')
        elif packed_mask and self.blend_mode!='ALPHA':
            l.label(text={'RGBWB':'R/G/B/A = Layers 1–4; unused weight = Layer 5 base.','RGBW':'R/G/B/A = Layers 1–4; zero weights select Layer 4.','RGB':'R/G/B = Layers 1–3; zero weights select Layer 1.'}[self.blend_mode])
        elif self.blend_mode=='ALPHA':
            pair={'ALPHA':('Alpha 0','Alpha 1'),'LUMINANCE':('Black','White'),'RED':('Black','Red'),'GREEN':('Black','Green'),'BLUE':('Black','Blue'),'RG':('Red','Green'),'RB':('Red','Blue'),'GB':('Green','Blue')}[self.alpha_mask_channel]
            l.label(text=f'{pair[0]} = Layer 1; {pair[1]} = Layer 2. Intermediate values blend both.')
        else: l.label(text={'RGBWB':'White = Layer 4; black = Layer 5; RGB = Layers 1–3.','RGBW':'White / black = Layer 4 base; paint pure red, green or blue for Layers 1–3.','RGB':'RGB: black defaults to layer 1.','ALPHA':'Paint alpha: 0 = layer 1, 1 = layer 2.'}[self.blend_mode])
        # Display every layer simultaneously in a compact channel matrix.
        count = {'RGBAWB':6,'RGBWB':5,'RGBW':4,'RGB':3,'ALPHA':2}[self.blend_mode]
        labels = ('Red','Green','Blue','White','Black','Alpha') if count == 6 else ('Red','Green','Blue','White / Base','Black') if count == 5 else ('Red','Green','Blue','White / Base') if count == 4 else ('Red', 'Green', 'Blue') if count == 3 else ('Alpha 0', 'Alpha 1')
        if count==2: labels=pair
        if packed_mask and count>=4: labels=('Red','Green','Blue','Alpha','Base / Remainder')[:count]
        header = l.row(align=True)
        split = header.split(factor=0.16, align=True)
        split.label(text='Texture Channel')
        columns = split.row(align=True)
        for i, label in enumerate(labels, 1):
            columns.label(text=f'Layer {i} | {label}')
        for k, ch in enumerate(_BLEND_CHANNELS):
            if ch == 'Height' and not self.height_lerp: continue
            row = l.box().row(align=True)
            split = row.split(factor=0.16, align=True)
            split.label(text='Alpha / Opacity' if k==4 else ch)
            columns = split.row(align=True)
            for i in range(1, count + 1):
                cell = columns.column(align=True)
                cell.prop_search(self, f'image_{i}_{k}', bpy.data, 'images', text='')
                cell.prop(self, f'path_{i}_{k}', text='')
                if k==0:
                    cell.prop(self,f'tint_{i}',text='Tint')
                    cell.prop(self,f'brightness_{i}',text='Brightness',slider=True)
                if 2<=k<=5:
                    cell.prop(self,f'invert_{i}_{k}',text='Invert')
                if k in (1,2,3):
                    # Packed channels are controlled in their own row; the same
                    # stored values apply to separate maps when they override ORM.
                    has_orm=bool(getattr(self,f'image_{i}_6') or getattr(self,f'path_{i}_6').strip())
                    has_separate=bool(getattr(self,f'image_{i}_{k}') or getattr(self,f'path_{i}_{k}').strip())
                    if k==1 or not has_orm or has_separate:
                        cell.prop(self,f'intensity_{i}_{k}',text='Intensity',slider=True)
                        if k in (2,3): cell.prop(self,f'offset_{i}_{k}',text='Offset',slider=True)
                    else: cell.label(text='Controlled in ORM below')
                if k==4:
                    cell.prop(self,f'opacity_source_{i}',text='Source')
                    cell.prop(self,f'opacity_strength_{i}',text='Opacity',slider=True)
                if k==9:
                    cell.prop(self,f'detail_strength_{i}',text='Intensity',slider=True)
                if k==8:
                    cell.prop(self,f'disp_strength_{i}',text='Strength',slider=True)
                    cell.prop(self,f'disp_mid_{i}',text='Midlevel',slider=True)
                    cell.prop(self,f'disp_invert_{i}',text='Invert')
                if k==7:
                    sub=cell.column(align=True)
                    sub.enabled=bool(getattr(self,f'image_{i}_7') or getattr(self,f'path_{i}_7').strip())
                    sub.prop(self,f'ao_strength_{i}',text='AO Strength',slider=True)
                if k==6:
                    ao=cell.column(align=True)
                    ao.enabled=bool(getattr(self,f'image_{i}_6') or getattr(self,f'path_{i}_6').strip()) and not bool(getattr(self,f'image_{i}_7') or getattr(self,f'path_{i}_7').strip())
                    ao.prop(self,f'ao_strength_{i}',text='AO Strength',slider=True)
                    cell.prop(self,f'orm_metal_{i}',text='Use ORM Metallic')
                    for scalar,label in ((2,'Roughness'),(3,'Metallic')):
                        separate=bool(getattr(self,f'image_{i}_{scalar}') or getattr(self,f'path_{i}_{scalar}').strip())
                        sub=cell.column(align=True)
                        sub.enabled=bool(getattr(self,f'image_{i}_6') or getattr(self,f'path_{i}_6').strip()) and not separate and (scalar==2 or getattr(self,f'orm_metal_{i}'))
                        sub.prop(self,f'intensity_{i}_{scalar}',text=label+' ×',slider=True)
                        sub.prop(self,f'offset_{i}_{scalar}',text=label+' Offset',slider=True)
                    cell.label(text='Separate maps override ORM')
        l.prop(self,'displacement_scale')

    def execute(self,context):
        _vertex_dialogs.pop(self.dialog_token,None)
        return self._apply_material(context)

    def _apply_material(self,context):
        _vertex_live_restore(self.live_token)
        self.live_token=''
        ob=context.view_layer.objects.active
        if self.assign and (not ob or ob.type!='MESH' or ob.mode!='OBJECT' or not ob.is_editable or not ob.data.is_editable):
            self.report({'ERROR'},'Select an editable mesh in Object Mode, or disable assignment'); return {'CANCELLED'}
        attr=self.attribute.strip()
        if self.blend_mode=='RGBAWB' and self.mask_source!='TEXTURE':
            self.report({'ERROR'},'Six-layer mode requires an RGBA texture mask'); return {'CANCELLED'}
        if self.mask_source=='VERTEX' and not attr:
            self.report({'ERROR'},'Enter a color attribute name'); return {'CANCELLED'}
        existing=bpy.data.materials.get(self.existing_material) if self.existing_material else None
        if self.existing_material and existing is None:
            self.report({'ERROR'},'Original material no longer exists; reopen the editor'); return {'CANCELLED'}
        if existing and (not existing.is_editable or not existing.node_tree or existing.get('cme_vertex_blend_mode') not in {'RGBAWB','RGBWB','RGBW','RGB','ALPHA'}):
            self.report({'ERROR'},'Existing blend material is no longer editable'); return {'CANCELLED'}
        if self.height_lerp and not any(getattr(self,f'path_{i}_5').strip() or bpy.data.images.get(getattr(self,f'image_{i}_5')) for i in range(1,{'RGBAWB':7,'RGBWB':6,'RGBW':5,'RGB':4,'ALPHA':3}[self.blend_mode])):
            self.report({'WARNING'},'Height Lerp requires at least one height image'); return {'CANCELLED'}
        # Validate before creating or modifying datablocks.
        if self.assign and self.mask_source=='VERTEX':
            if ob.data.color_attributes.get(attr) is None and ob.data.attributes.get(attr) is not None:
                self.report({'ERROR'},f'Attribute {attr!r} exists but is not a color attribute')
                return {'CANCELLED'}
        previous_images={image.session_uid for image in bpy.data.images}
        image_variants={}
        mat=None; n=None; old_nodes=[]; old_ids=set(); old_output=None; old_active=None
        old_metadata={}; missing_metadata=set(); old_name=None
        old_mesh=None; copied_mesh=None; new_color=None; old_color_state=None
        old_slot=None; old_slot_link=None; slot_index=None; appended=False; slot_touched=False
        committed=False
        try:
            mat=existing if existing else bpy.data.materials.new(self.material_name or 'Vertex Blend')
            if bpy.app.version < (5, 0, 0): mat.use_nodes=True
            t=mat.node_tree
            if t is None: raise RuntimeError('Material has no shader node tree')
            n=t.nodes; link=t.links.new
            old_nodes=list(n); old_ids={x.as_pointer() for x in old_nodes}
            old_output=next((x for x in old_nodes if x.type=='OUTPUT_MATERIAL' and x.is_active_output),None)
            old_active=n.active
            old_name=mat.name
            shader=n.new('ShaderNodeBsdfPrincipled'); shader.location=(1150,400)
            output=n.new('ShaderNodeOutputMaterial'); output.location=(1500,400)
            link(shader.outputs['BSDF'],output.inputs['Surface'])
            uv=n.new('ShaderNodeTexCoord'); uv.label='Shared UV Coordinates'; uv.location=(-2350,400)
            layer_uv=uv.outputs['UV']
            if tuple(self.uv_tiling)!=(1.0,1.0) or tuple(self.uv_offset)!=(0.0,0.0) or self.uv_rotation!=0:
                mapping=n.new('ShaderNodeMapping'); mapping.vector_type='POINT'; mapping.label='CME | Shared Layer Mapping'; mapping.location=(-2110,400)
                mapping.inputs['Scale'].default_value=(*self.uv_tiling,1.0)
                mapping.inputs['Location'].default_value=(*self.uv_offset,0.0)
                mapping.inputs['Rotation'].default_value=(0.0,0.0,self.uv_rotation)
                link(layer_uv,mapping.inputs['Vector']); layer_uv=mapping.outputs['Vector']

            if self.mask_source=='TEXTURE':
                image=_cme_data_image(self.mask_image,self.mask_path,cache=image_variants)
                if image is None: raise ValueError('Choose an RGB / alpha mask image')
                if (self.mask_layout=='PACKED' or self.blend_mode=='RGBAWB') and image.alpha_mode!='CHANNEL_PACKED':
                    image=_cme_image_variant(image, alpha_mode='CHANNEL_PACKED', cache=image_variants)
                vc=n.new('ShaderNodeTexImage'); vc.image=image; vc.label='RGB Texture Blend Mask'; vc['cme_blend_mask']=True; vc.location=(-1050,650)
                link(uv.outputs['UV'],vc.inputs['Vector'])
            else:
                vc=n.new('ShaderNodeVertexColor'); vc.layer_name=attr; vc.label='Vertex Paint Mask'; vc.location=(-1050,650)
            def math(op,a,b,y,x=-450):
                m=n.new('ShaderNodeMath'); m.operation=op; m.location=(x,y)
                for j,v in enumerate((a,b)):
                    if isinstance(v,(int,float)): m.inputs[j].default_value=v
                    else: link(v,m.inputs[j])
                return m.outputs[0]
            packed_mask = self.mask_source=='TEXTURE' and self.mask_layout=='PACKED' and self.blend_mode!='RGBAWB'
            if packed_mask and self.blend_mode in {'RGBW','RGBWB'}:
                sep=n.new('ShaderNodeSeparateColor'); sep.mode='RGB'; sep.location=(-800,650); link(vc.outputs['Color'],sep.inputs[0])
                r,g,b=[sep.outputs[x] for x in ('Red','Green','Blue')]; a=vc.outputs['Alpha']
                count=5 if self.blend_mode=='RGBWB' else 4
                weights=[a,r,g,b]
                if count==5:
                    total=math('ADD',math('ADD',a,r,1100),math('ADD',g,b,950),800)
                    residual=math('MAXIMUM',0.0,math('SUBTRACT',1.0,total,650),500)
                    weights.insert(0,residual)
                running=weights[0]; factors=[]
                for j,weight in enumerate(weights[1:]):
                    running=math('ADD',running,weight,650-j*180,50)
                    factors.append(math('DIVIDE',weight,running,650-j*180,270))
            elif self.blend_mode in {'RGB','RGBW','RGBWB','RGBAWB'}:
                sep=n.new('ShaderNodeSeparateColor'); sep.mode='RGB'; sep.location=(-800,650); link(vc.outputs['Color'],sep.inputs[0])
                r,g,b=[sep.outputs[x] for x in ('Red','Green','Blue')]
                if self.blend_mode in {'RGBW','RGBWB','RGBAWB'}:
                    # Remove the achromatic component. White and black both select base.
                    low=math('MINIMUM',math('MINIMUM',r,g,1000),b,850)
                    high=math('MAXIMUM',math('MAXIMUM',r,g,1300),b,1150)
                    r,g,b=[math('SUBTRACT',v,low,650-j*180,-200) for j,v in enumerate((r,g,b))]
                    base=math('SUBTRACT',1.0,math('SUBTRACT',high,low,1000,-200),850,50)
                    br=math('ADD',base,r,650,50)
                    brg=math('ADD',br,g,450,50)
                    total=math('ADD',brg,b,250,50)
                    factors=[math('DIVIDE',r,br,650,270),math('DIVIDE',g,brg,450,270),math('DIVIDE',b,total,250,270)]
                    count=4
                    if self.blend_mode in {'RGBWB','RGBAWB'}:
                        black=math('SUBTRACT',1.0,high,1050,50)
                        # White and black sum to the old achromatic base weight.
                        factors.insert(0,math('DIVIDE',black,base,1050,270))
                        count=5
                        if self.blend_mode=='RGBAWB':
                            factors.append(vc.outputs['Alpha'])
                            count=6
                else:
                    rg=math('ADD',r,g,650); total=math('ADD',rg,b,450)
                    factors=[math('DIVIDE',g,rg,250),math('DIVIDE',b,total,50)]
                    count=3
            else:
                factor=vc.outputs['Alpha']
                if self.alpha_mask_channel!='ALPHA':
                    if self.alpha_mask_channel=='LUMINANCE':
                        bw=n.new('ShaderNodeRGBToBW'); link(vc.outputs['Color'],bw.inputs[0]); factor=bw.outputs[0]
                    else:
                        sep=n.new('ShaderNodeSeparateColor'); sep.mode='RGB'; link(vc.outputs['Color'],sep.inputs[0])
                        if self.alpha_mask_channel in {'RG','RB','GB'}:
                            a,b=[sep.outputs[{'R':'Red','G':'Green','B':'Blue'}[c]] for c in self.alpha_mask_channel]
                            factor=math('DIVIDE',b,math('ADD',a,b,650),450)
                        else: factor=sep.outputs[self.alpha_mask_channel.title()]
                factors=[factor]; count=2
            order = (4,5,1,2,3,6) if count==6 else (5,4,1,2,3) if count==5 and packed_mask else (4,5,1,2,3) if count==5 else (4,1,2,3) if count==4 else tuple(range(1,count+1))
            # Every texture in a layer uses the same UV coordinates.
            if self.height_lerp:
                frame=n.new('NodeFrame'); frame.label='Fast Height Blend | Shared layer weights'
                h_index=0
                def hm(op,a,b,label):
                    nonlocal h_index
                    m=n.new('ShaderNodeMath'); m.operation=op; m.label=label; m.parent=frame
                    m.location=((h_index//6)*210,-(h_index%6)*190); h_index+=1
                    for j,v in enumerate((a,b)):
                        if isinstance(v,(int,float)): m.inputs[j].default_value=v
                        else: link(v,m.inputs[j])
                    return m.outputs[0]
                strength=n.new('ShaderNodeValue'); strength.label='Height Influence'; strength.parent=frame; strength.location=(-400,0); strength.outputs[0].default_value=self.height_strength
                width=n.new('ShaderNodeValue'); width.label='Transition Width'; width.parent=frame; width.location=(-400,-160); width.outputs[0].default_value=self.height_transition
                response=n.new('ShaderNodeValue'); response.label='Paint Response'; response.parent=frame; response.location=(-400,-320); response.outputs[0].default_value=self.height_response
                heights=[]
                for i in range(1,count+1):
                    path=getattr(self,f'path_{i}_5').strip()
                    image=bpy.data.images.load(bpy.path.abspath(path),check_existing=True) if path else bpy.data.images.get(getattr(self,f'image_{i}_5'))
                    if image:
                        if image.colorspace_settings.name!='Non-Color':
                            image=_cme_image_variant(image, 'Non-Color', cache=image_variants)
                        tex=n.new('ShaderNodeTexImage'); tex.label=f'Layer {i} - Height'; tex.image=image; tex.location=(-1900,1700-(i-1)*350)
                        link(layer_uv,tex.inputs['Vector'])
                        gray=n.new('ShaderNodeRGBToBW'); gray.location=(-1600,1700-(i-1)*350); link(tex.outputs['Color'],gray.inputs[0])
                        h=gray.outputs[0]
                        if getattr(self,f'invert_{i}_5'):
                            h=hm('SUBTRACT',1.0,h,f'Layer {i} - Invert Height')
                        heights.append(h)
                    else: heights.append(0.5)
                # Compact equivalent of the previous threshold smoothstep graph.
                # Clamp once per shared parameter, not once per layer transition.
                def bounded(v, low, high, label):
                    nonlocal h_index
                    m=n.new('ShaderNodeClamp'); m.label=label; m.parent=frame
                    m.location=((h_index//6)*210,-(h_index%6)*190); h_index+=1
                    for j,val in enumerate((v,low,high)):
                        if isinstance(val,(int,float)): m.inputs[j].default_value=val
                        else: link(val,m.inputs[j])
                    return m.outputs[0]
                def fused(a,b,c,label,clamp=False):
                    nonlocal h_index
                    m=n.new('ShaderNodeMath'); m.operation='MULTIPLY_ADD'; m.use_clamp=clamp
                    m.label=label; m.parent=frame
                    m.location=((h_index//6)*210,-(h_index%6)*190); h_index+=1
                    for j,v in enumerate((a,b,c)):
                        if isinstance(v,(int,float)): m.inputs[j].default_value=v
                        else: link(v,m.inputs[j])
                    return m.outputs[0]
                def scalar_mix(f,a,b,label):
                    nonlocal h_index
                    m=n.new('ShaderNodeMix'); m.data_type='FLOAT'; m.clamp_factor=True
                    m.label=label; m.parent=frame
                    m.location=((h_index//6)*210,-(h_index%6)*190); h_index+=1
                    for j,v in ((0,f),(2,a),(3,b)):
                        if isinstance(v,(int,float)): m.inputs[j].default_value=v
                        else: link(v,m.inputs[j])
                    return m.outputs[0]
                w=bounded(width.outputs[0],0.001,1.0,'Safe transition width')
                span=hm('SUBTRACT',1.0,w,'Threshold range')
                exponent=hm('MAXIMUM',response.outputs[0],0.01,'Safe paint response')
                influence=strength.outputs[0]
                amount=bounded(influence,0.0,1.0,'Height blend amount')
                def height_factor(p,ha,hb,label):
                    nonlocal h_index
                    if self.height_method=='BASE': h=ha
                    elif self.height_method=='OVERLAY': h=hm('SUBTRACT',1.0,hb,label+' overlay threshold')
                    else: h=hm('ADD',0.5,hm('SUBTRACT',ha,hb,label+' height difference'),label+' relative threshold')
                    if self.height_invert: h=hm('SUBTRACT',1.0,h,label+' inverted height')
                    h=bounded(h,0.0,1.0,label+' height')
                    center=fused(hm('SUBTRACT',h,0.5,label+' centered height'),influence,0.5,label+' threshold',True)
                    lo=hm('MULTIPLY',center,span,label+' lower edge')
                    hi=hm('ADD',lo,w,label+' upper edge')
                    paint=hm('POWER',bounded(p,0.0,1.0,label+' paint'),exponent,label+' paint response')
                    m=n.new('ShaderNodeMapRange'); m.data_type='FLOAT'; m.interpolation_type='SMOOTHSTEP'; m.clamp=True
                    m.label=label+' smooth height transition'; m.parent=frame
                    m.location=((h_index//6)*210,-(h_index%6)*190); h_index+=1
                    for j,v in enumerate((paint,lo,hi)):
                        link(v,m.inputs[j])
                    m.inputs[3].default_value=0.0; m.inputs[4].default_value=1.0
                    return scalar_mix(amount,p,m.outputs[0],label+' final factor')
                # Accumulate from the base layer, sharing factors across every map.
                factors_new=[]
                combined=heights[order[0]-1]
                for j,p in enumerate(factors):
                    next_height=heights[order[j+1]-1]
                    f=height_factor(p,combined,next_height,f'Layer transition {j+1}')
                    factors_new.append(f)
                    if j+1<len(factors) and self.height_method!='OVERLAY':
                        combined=scalar_mix(f,combined,next_height,f'Combined height {j+1}')
                factors=factors_new
                frame.location=(-1000,2200)
            # Load packed maps once per layer, sharing their separated channels.
            packed = {}
            for i in range(1,count+1):
                path=getattr(self,f'path_{i}_6').strip()
                image=bpy.data.images.load(bpy.path.abspath(path),check_existing=True) if path else bpy.data.images.get(getattr(self,f'image_{i}_6'))
                if image is None: continue
                if image.colorspace_settings.name!='Non-Color':
                    image=_cme_image_variant(image, 'Non-Color', cache=image_variants)
                tex=n.new('ShaderNodeTexImage'); tex.label=f'Layer {i} - ORM Packed'; tex.image=image
                tex.location=(-1900+(i-1)*300,-2300)
                link(layer_uv,tex.inputs['Vector'])
                sep=n.new('ShaderNodeSeparateColor'); sep.mode='RGB'; sep.label=f'Layer {i} - ORM Channels'
                sep.location=(tex.location.x,-2600); link(tex.outputs['Color'],sep.inputs[0])
                packed[i]=sep
            def invert_value(value,i,k,ch,x,y):
                if not getattr(self,f'invert_{i}_{k}'): return value
                inv=n.new('ShaderNodeMath'); inv.operation='SUBTRACT'; inv.inputs[0].default_value=1.0
                inv.label=f'Layer {i} - Invert {ch}'; inv.location=(x,y)
                link(value,inv.inputs[1]); return inv.outputs[0]
            def layer_color_factor(i):
                tint=getattr(self,f'tint_{i}'); brightness=getattr(self,f'brightness_{i}')
                return tuple(v*brightness for v in tint)+(1.0,)
            def tint_layer(value,i):
                factor=layer_color_factor(i)
                if all(abs(v-1.0)<1e-6 for v in factor[:3]): return value
                mix=n.new('ShaderNodeMixRGB'); mix.blend_type='MULTIPLY'
                mix.label=f'Layer {i} - Base Color Tint'; mix['cme_vertex_tint_layer']=i
                mix.location=(-1400+(i-1)*300, -420)
                mix.inputs[0].default_value=1.0; mix.inputs[2].default_value=factor
                link(value,mix.inputs[1]); return mix.outputs[0]
            def scalar_intensity(value,i,k,ch,x,y):
                if k not in (2,3): return value
                strength=getattr(self,f'intensity_{i}_{k}'); offset=getattr(self,f'offset_{i}_{k}')
                if abs(strength-1.0)<1e-6 and abs(offset)<1e-6: return value
                node=n.new('ShaderNodeMath'); node.operation='MULTIPLY_ADD'; node.use_clamp=True
                node.label=f'Layer {i} - {ch} Adjustment'; node.location=(x,y)
                node.inputs[1].default_value=strength; node.inputs[2].default_value=offset
                link(value,node.inputs[0]); return node.outputs[0]
            for k,ch in enumerate(_BLEND_CHANNELS[:5]):
                has_tint=k==0 and any(any(abs(v-1.0)>1e-6 for v in layer_color_factor(i)[:3]) for i in range(1,count+1))
                has_intensity=k in (2,3) and any(abs(getattr(self,f'intensity_{i}_{k}')-1.0)>1e-6 or abs(getattr(self,f'offset_{i}_{k}'))>1e-6 for i in range(1,count+1))
                has_detail=k==1 and any(getattr(self,f'image_{i}_9') or getattr(self,f'path_{i}_9').strip() for i in range(1,count+1))
                has_opacity=k==4 and any(getattr(self,f'opacity_source_{i}')=='BASE_ALPHA' or getattr(self,f'opacity_strength_{i}')!=1.0 for i in range(1,count+1))
                if k!=0 and not has_detail and not has_opacity and not has_tint and not has_intensity and not (k in (2,3) and packed) and not any(getattr(self,f'path_{i}_{k}').strip() or bpy.data.images.get(getattr(self,f'image_{i}_{k}')) for i in range(1,count+1)):
                    if k==0: shader.inputs[ch].default_value=(.8,.8,.8,1)
                    elif k!=1: shader.inputs[ch].default_value={2:.5,3:0.0,4:1.0}[k]
                    continue
                values=[]
                for i in range(1,count+1):
                    path=getattr(self,f'path_{i}_{k}').strip()
                    image=bpy.data.images.load(bpy.path.abspath(path),check_existing=True) if path else bpy.data.images.get(getattr(self,f'image_{i}_{k}'))
                    if image is None and k in (2,3) and i in packed:
                        if k==3 and not getattr(self,f'orm_metal_{i}'):
                            values.append(0.0)
                            continue
                        value=packed[i].outputs['Green' if k==2 else 'Blue']
                        value=invert_value(value,i,k,ch,packed[i].location.x+210,packed[i].location.y-180*k)
                        values.append(scalar_intensity(value,i,k,ch,packed[i].location.x+420,packed[i].location.y-180*k))
                        continue
                    tex=n.new('ShaderNodeTexImage'); tex.label=f'Layer {i} - {ch}'; tex.location=(-1400+(i-1)*300,-k*330-100)
                    if image:
                        cs='sRGB' if k==0 else 'Non-Color'
                        if image.colorspace_settings.name!=cs:
                            image=_cme_image_variant(image, cs, cache=image_variants)
                        tex.image=image; link(layer_uv,tex.inputs['Vector'])
                        value=tex.outputs['Alpha'] if k==4 and getattr(self,f'opacity_source_{i}')=='ALPHA' else tex.outputs['Color']
                        if k>=2 and getattr(self,f'invert_{i}_{k}'):
                            inv=n.new('ShaderNodeMath'); inv.operation='SUBTRACT'; inv.inputs[0].default_value=1.0
                            inv.label=f'Layer {i} - Invert {ch}'; inv.location=(tex.location.x+210,tex.location.y-160)
                            link(value,inv.inputs[1]); value=inv.outputs[0]
                        if k == 1:
                            strength = getattr(self, f'intensity_{i}_{k}')
                            if abs(strength - 1.0) > 1e-6:
                                # Scale tangent-space normal deviation around the flat encoded normal.
                                # MixRGB permits extrapolation only with an unclamped factor, so use vector math.
                                if strength == 0.0:
                                    flat = n.new('ShaderNodeRGB'); flat.label = f'Layer {i} - Flat Normal'
                                    flat.outputs[0].default_value = (.5,.5,1.0,1.0)
                                    flat.location = (tex.location.x+210, tex.location.y-160)
                                    value = flat.outputs[0]
                                else:
                                    delta = n.new('ShaderNodeVectorMath'); delta.operation = 'SUBTRACT'
                                    delta.label = f'Layer {i} - Normal Deviation'; delta.inputs[1].default_value = (.5,.5,1.0)
                                    delta.location = (tex.location.x+210,tex.location.y-160); link(value,delta.inputs[0])
                                    scale = n.new('ShaderNodeVectorMath'); scale.operation = 'SCALE'
                                    scale.label = f'Layer {i} - Normal Intensity'; scale.inputs['Scale'].default_value = strength
                                    scale.location = (tex.location.x+400,tex.location.y-160); link(delta.outputs['Vector'],scale.inputs[0])
                                    offset = n.new('ShaderNodeVectorMath'); offset.operation = 'ADD'
                                    offset.inputs[1].default_value = (.5,.5,1.0); offset.label = f'Layer {i} - Encode Normal'
                                    offset.location = (tex.location.x+590,tex.location.y-160); link(scale.outputs['Vector'],offset.inputs[0])
                                    value = offset.outputs['Vector']
                        values.append(tint_layer(value,i) if k==0 else scalar_intensity(value,i,k,ch,tex.location.x+420,tex.location.y-160))
                    else:
                        n.remove(tex)
                        fallback=n.new('ShaderNodeRGB'); fallback.label=f'Layer {i} - {ch} (default)'; fallback.location=(-1400+(i-1)*300,-k*330-100)
                        fallback.outputs[0].default_value=((.8,.8,.8,1),(.5,.5,1,1),(.5,.5,.5,1),(0,0,0,1),(1,1,1,1))[k]
                        if k==0:
                            factor=layer_color_factor(i)
                            fallback.outputs[0].default_value=tuple(.8*v for v in factor[:3])+(1.0,)
                        if k in (2,3):
                            v=min(1.0,max(0.0,({2:.5,3:0.0}[k])*getattr(self,f'intensity_{i}_{k}')+getattr(self,f'offset_{i}_{k}')))
                            fallback.outputs[0].default_value=(v,v,v,1.0)
                        values.append(fallback.outputs[0])
                if k==1:
                    for i in range(1,count+1):
                        image=_cme_data_image(getattr(self,f'image_{i}_9'),getattr(self,f'path_{i}_9'),cache=image_variants)
                        if image is None: continue
                        detail=n.new('ShaderNodeTexImage'); detail.image=image; detail.label=f'Layer {i} - Detail Normal'; detail.location=(-1800+(i-1)*300,-4800); link(layer_uv,detail.inputs['Vector'])
                        strength=n.new('ShaderNodeValue'); strength.label=f'Layer {i} - Detail Normal Strength'; strength.outputs[0].default_value=getattr(self,f'detail_strength_{i}')
                        values[i-1]=_cme_detail_mix(t,values[i-1],detail.outputs['Color'],strength.outputs[0],f'Layer {i} - Detail Normal Blend')
                if k==4:
                    for i in range(1,count+1):
                        if getattr(self,f'opacity_source_{i}')=='BASE_ALPHA':
                            tex=next((x for x in n if x.type=='TEX_IMAGE' and x.label==f'Layer {i} - Base Color' and x.as_pointer() not in old_ids),None)
                            values[i-1]=tex.outputs['Alpha'] if tex else 1.0
                            if tex: values[i-1]=invert_value(values[i-1],i,4,'Base Alpha',-900,-1500)
                        strength=n.new('ShaderNodeValue'); strength.label=f'Layer {i} - Opacity Strength'; strength.outputs[0].default_value=getattr(self,f'opacity_strength_{i}')
                        values[i-1]=math('MULTIPLY',values[i-1],strength.outputs[0],-1600,0)
                # Reuse the same height-adjusted factors for every PBR channel.
                values=[values[i-1] for i in order]
                value=values[0]
                for j,fac in enumerate(factors):
                    if k in (2,3,4):
                        mix=n.new('ShaderNodeMix'); mix.data_type='FLOAT'; mix.clamp_factor=True
                        mix.label=f'{ch} Blend {j+1}'; mix.location=(100+j*270,-k*330+400)
                        link(fac,mix.inputs[0])
                        for idx,v in ((2,value),(3,values[j+1])):
                            if isinstance(v,(float,int)): mix.inputs[idx].default_value=v
                            else: link(v,mix.inputs[idx])
                        value=mix.outputs[0]
                    else:
                        mix=n.new('ShaderNodeMixRGB'); mix.blend_type='MIX'; mix.label=f'{ch} Blend {j+1}'; mix.location=(100+j*270,-k*330+400); link(fac,mix.inputs[0])
                        link(value,mix.inputs[1]); link(values[j+1],mix.inputs[2]); value=mix.outputs[0]
                if k==1:
                    normal=n.new('ShaderNodeNormalMap'); normal.location=(800,-k*330+400); link(value,normal.inputs['Color']); value=normal.outputs['Normal']
                link(value,shader.inputs[ch])
            ao_sources={}
            for i in range(1,count+1):
                path=getattr(self,f'path_{i}_7').strip()
                image=bpy.data.images.load(bpy.path.abspath(path),check_existing=True) if path else bpy.data.images.get(getattr(self,f'image_{i}_7'))
                if image is not None:
                    if image.colorspace_settings.name!='Non-Color':
                        image=_cme_image_variant(image, 'Non-Color', cache=image_variants)
                    tex=n.new('ShaderNodeTexImage'); tex.label=f'Layer {i} - Ambient Occlusion'; tex.image=image
                    tex.location=(-1900+(i-1)*300,-3100)
                    link(layer_uv,tex.inputs['Vector']); ao_sources[i]=tex.outputs['Color']
                elif i in packed: ao_sources[i]=packed[i].outputs['Red']
            if ao_sources:
                # AO is blended using the same final weights as the other maps.
                # Principled has no AO input: multiply the blended base color.
                ao_values=[]
                for i in range(1,count+1):
                    if i not in ao_sources:
                        ao_values.append(1.0); continue
                    strength=getattr(self,f'ao_strength_{i}')
                    value=ao_sources[i]
                    if abs(strength-1.0)>1e-6:
                        adjust=n.new('ShaderNodeMath'); adjust.operation='MULTIPLY_ADD'; adjust.use_clamp=True
                        adjust.label=f'Layer {i} - AO Adjustment'; adjust.location=(-550+(i-1)*200,-2900)
                        link(value,adjust.inputs[0]); adjust.inputs[1].default_value=strength; adjust.inputs[2].default_value=1.0-strength
                        value=adjust.outputs[0]
                    ao_values.append(value)
                ao_values=[ao_values[i-1] for i in order]
                value=ao_values[0]
                for j,fac in enumerate(factors):
                    mix=n.new('ShaderNodeMix'); mix.data_type='FLOAT'; mix.clamp_factor=True
                    mix.label=f'ORM AO Blend {j+1}'; mix.location=(100+j*270,-2700)
                    link(fac,mix.inputs[0])
                    for idx,v in ((2,value),(3,ao_values[j+1])):
                        if isinstance(v,(float,int)): mix.inputs[idx].default_value=v
                        else: link(v,mix.inputs[idx])
                    value=mix.outputs[0]
                base=shader.inputs['Base Color']
                mix=n.new('ShaderNodeMixRGB'); mix.blend_type='MULTIPLY'; mix.label='Vertex Blend | ORM Ambient Occlusion'
                mix.location=(880,-2450); mix.inputs[0].default_value=1.0
                if base.is_linked: link(base.links[0].from_socket,mix.inputs[1])
                else: mix.inputs[1].default_value=base.default_value[:]
                link(value,mix.inputs[2]); link(mix.outputs[0],base)
            # Blend signed height offsets using the same final vertex weights.
            if any(getattr(self,f'path_{i}_8').strip() or bpy.data.images.get(getattr(self,f'image_{i}_8')) for i in order):
                values=[]
                for i in order:
                    path=getattr(self,f'path_{i}_8').strip()
                    image=bpy.data.images.load(bpy.path.abspath(path),check_existing=True) if path else bpy.data.images.get(getattr(self,f'image_{i}_8'))
                    if image is None:
                        values.append(0.0); continue
                    if image.colorspace_settings.name!='Non-Color':
                        image=_cme_image_variant(image, 'Non-Color', cache=image_variants)
                    tex=n.new('ShaderNodeTexImage'); tex.label=f'Layer {i} - Displacement'; tex.image=image
                    tex.location=(-1900+(i-1)*300,-3500)
                    link(layer_uv,tex.inputs['Vector'])
                    raw=tex.outputs['Color']
                    if getattr(self,f'disp_invert_{i}'):
                        raw=math('SUBTRACT',1.0,raw,-3800,-1100+(i-1)*200)
                    strength=n.new('ShaderNodeValue'); strength.label=f'Layer {i} - Displacement Strength'; strength.outputs[0].default_value=getattr(self,f'disp_strength_{i}'); strength.location=(-850+(i-1)*200,-4050)
                    mid=n.new('ShaderNodeValue'); mid.label=f'Layer {i} - Displacement Midlevel'; mid.outputs[0].default_value=getattr(self,f'disp_mid_{i}'); mid.location=(-850+(i-1)*200,-4250)
                    offset=math('SUBTRACT',raw,mid.outputs[0],-3850,-600+(i-1)*200)
                    values.append(math('MULTIPLY',offset,strength.outputs[0],-4050,-600+(i-1)*200))
                value=values[0]
                for j,fac in enumerate(factors):
                    mix=n.new('ShaderNodeMix'); mix.data_type='FLOAT'; mix.clamp_factor=True
                    mix.label=f'Displacement Blend {j+1}'; mix.location=(200+j*270,-3850)
                    link(fac,mix.inputs[0])
                    for idx,v in ((2,value),(3,values[j+1])):
                        if isinstance(v,(float,int)): mix.inputs[idx].default_value=v
                        else: link(v,mix.inputs[idx])
                    value=mix.outputs[0]
                scale=n.new('ShaderNodeValue'); scale.label='Vertex Displacement Scale'; scale.outputs[0].default_value=self.displacement_scale; scale.location=(850,-4200)
                disp=n.new('ShaderNodeDisplacement'); disp.label='Vertex Blend | Displacement'; disp.location=(1150,-3850)
                disp.inputs['Midlevel'].default_value=0.0
                link(value,disp.inputs['Height']); link(scale.outputs[0],disp.inputs['Scale']); link(disp.outputs['Displacement'],output.inputs['Displacement'])
            if self.height_lerp and self.height_debug:
                debug=n.new('ShaderNodeEmission'); debug.label='Height Blend Mask Preview'; debug.location=(1150,750)
                if count in (4,5,6):
                    # White represents base; overlay pure RGB using the final blend factors.
                    color=(1.0,1.0,1.0,1.0)
                    for j,fac in enumerate(factors):
                        mix=n.new('ShaderNodeMixRGB'); mix.blend_type='MIX'; mix.label='Debug layer '+str(j+1)
                        link(fac,mix.inputs[0])
                        if j==0: mix.inputs[1].default_value=color
                        else: link(color,mix.inputs[1])
                        mix.inputs[2].default_value=((((0,0,0,1),) if count in (5,6) else ()) + ((1,0,0,1),(0,1,0,1),(0,0,1,1)) + (((1,0,1,1),) if count==6 else ()))[j]
                        color=mix.outputs[0]
                    link(color,debug.inputs['Color'])
                elif count==3:
                    f,g=factors
                    remaining=math('SUBTRACT',1.0,g,800,550)
                    red=math('MULTIPLY',math('SUBTRACT',1.0,f,1000,350),remaining,1000,750)
                    green=math('MULTIPLY',f,remaining,800,750)
                    combine=n.new('ShaderNodeCombineColor'); combine.mode='RGB'; combine.location=(950,1000)
                    for v,key in ((red,'Red'),(green,'Green'),(g,'Blue')): link(v,combine.inputs[key])
                    link(combine.outputs['Color'],debug.inputs['Color'])
                else: link(factors[0],debug.inputs['Color'])
                link(debug.outputs[0],output.inputs['Surface'])
            metadata={}
            metadata['cme_vertex_blend_mode']=self.blend_mode; metadata['cme_vertex_blend_attribute']=attr; metadata['cme_vertex_height_lerp']=self.height_lerp
            metadata['cme_vertex_displacement_scale']=self.displacement_scale
            metadata['cme_blend_uv_tiling']=list(self.uv_tiling)
            metadata['cme_blend_uv_offset']=list(self.uv_offset)
            metadata['cme_blend_uv_rotation']=self.uv_rotation
            metadata['cme_blend_mask_layout']=self.mask_layout
            metadata['cme_vertex_two_layer_colors']=True
            metadata['cme_blend_mask_source']=self.mask_source; metadata['cme_blend_alpha_channel']=self.alpha_mask_channel
            for i in range(1,7):
                metadata[f'cme_vertex_detail_strength_{i}']=getattr(self,f'detail_strength_{i}')
                metadata[f'cme_vertex_opacity_source_{i}']=getattr(self,f'opacity_source_{i}')
                metadata[f'cme_vertex_opacity_strength_{i}']=getattr(self,f'opacity_strength_{i}')
                metadata[f'cme_vertex_disp_strength_{i}']=getattr(self,f'disp_strength_{i}')
                metadata[f'cme_vertex_disp_mid_{i}']=getattr(self,f'disp_mid_{i}')
                metadata[f'cme_vertex_disp_invert_{i}']=getattr(self,f'disp_invert_{i}')
                metadata[f'cme_vertex_tint_{i}']=list(getattr(self,f'tint_{i}'))
                metadata[f'cme_vertex_brightness_{i}']=getattr(self,f'brightness_{i}')
                metadata[f'cme_vertex_orm_metal_{i}']=getattr(self,f'orm_metal_{i}')
                metadata[f'cme_vertex_ao_strength_{i}']=getattr(self,f'ao_strength_{i}')
                for k in (2,3): metadata[f'cme_vertex_offset_{i}_{k}']=getattr(self,f'offset_{i}_{k}')
                for k in (1,2,3):
                    metadata[f'cme_vertex_intensity_{i}_{k}']=getattr(self,f'intensity_{i}_{k}')
                for k in range(2,6):
                    metadata[f'cme_vertex_invert_{i}_{k}']=getattr(self,f'invert_{i}_{k}')
            metadata['cme_vertex_height_response']=self.height_response
            metadata['cme_vertex_height_method']=self.height_method; metadata['cme_vertex_height_invert']=self.height_invert; metadata['cme_vertex_height_debug']=self.height_debug
            # Keep original graph and material ID until all fallible mesh/metadata work succeeds.
            for key, value in metadata.items():
                if key in mat:
                    old=mat[key]
                    old_metadata[key]=old.to_list() if hasattr(old,'to_list') else old
                else: missing_metadata.add(key)
                mat[key]=value
            if self.assign:
                old_mesh=ob.data
                slot_index=ob.active_material_index if len(ob.material_slots) else None
                if slot_index is not None:
                    old_slot=ob.material_slots[slot_index].material
                    old_slot_link=ob.material_slots[slot_index].link
                if old_mesh.users>1:
                    copied_mesh=old_mesh.copy()
                    ob.data=copied_mesh
                if self.mask_source=='VERTEX':
                    colors=ob.data.color_attributes
                    old_color_state=(colors.active_color.name if colors.active_color else None,
                                     colors.active_color_index, colors.render_color_index)
                    initial=(1,1,1,1) if self.blend_mode in {'RGBW','RGBWB'} else (1,0,0,0)
                    if self.blend_mode=='ALPHA' and self.alpha_mask_channel!='ALPHA':
                        initial={'RG':(1,0,0,1),'RB':(1,0,0,1),'GB':(0,1,0,1)}.get(self.alpha_mask_channel,(0,0,0,1))
                    color, created=_blend_color_attribute(ob.data,attr,initial)
                    if created: new_color=color.name
                    colors.active_color=color
                if slot_index is not None:
                    slot_touched=True
                    ob.material_slots[slot_index].material=mat
                else:
                    ob.data.materials.append(mat)
                    appended=True
            mat.name=self.material_name.strip() or mat.name
            output.is_active_output=True
            # Commit point: new graph is complete. Old nodes can now be discarded.
            committed=True
            cleanup_errors=[]
            for old in old_nodes:
                try: n.remove(old)
                except Exception as exc: cleanup_errors.append(str(exc))
            if cleanup_errors:
                self.report({'WARNING'},'Material rebuilt; some old nodes could not be removed: '+ '; '.join(cleanup_errors))
            try:
                remember(context.scene,mat); invalidate_materials(); _refresh_texture_material(mat)
                self.existing_material=mat.name
                self.material_name=mat.name
            except Exception as exc:
                self.report({'WARNING'},'Material applied, but editor refresh failed: '+str(exc))
            _cleanup_new_unused_images(previous_images)
        except Exception as exc:
            if committed:
                self.report({'WARNING'},'Material applied, but cleanup failed: '+str(exc))
                return {'FINISHED'}
            failures=[]
            def attempt(fn):
                try: fn()
                except Exception as err: failures.append(str(err))
            if old_mesh is not None:
                def restore_mesh():
                    if copied_mesh is not None:
                        if ob.data==copied_mesh: ob.data=old_mesh
                    else:
                        if appended: ob.data.materials.pop(index=len(ob.data.materials)-1)
                        if old_color_state is not None:
                            colors=ob.data.color_attributes
                            if new_color and colors.get(new_color): colors.remove(colors.get(new_color))
                            name,active_index,render_index=old_color_state
                            if name and colors.get(name): colors.active_color=colors.get(name)
                            else: colors.active_color_index=active_index
                            colors.render_color_index=render_index
                    if slot_index is not None and (slot_touched or copied_mesh is not None):
                        slot=ob.material_slots[slot_index]
                        slot.link=old_slot_link; slot.material=old_slot
                    if copied_mesh is not None and not copied_mesh.users:
                        bpy.data.meshes.remove(copied_mesh)
                attempt(restore_mesh)
            if existing and mat is not None:
                if n is not None:
                    for fresh in list(n):
                        if fresh.as_pointer() not in old_ids: attempt(lambda fresh=fresh: n.remove(fresh))
                    if old_output: attempt(lambda: setattr(old_output,'is_active_output',True))
                    attempt(lambda: setattr(n,'active',old_active))
                for key,value in old_metadata.items(): attempt(lambda key=key,value=value: mat.__setitem__(key,value))
                for key in missing_metadata:
                    if key in mat: attempt(lambda key=key: mat.__delitem__(key))
                if old_name is not None: attempt(lambda: setattr(mat,'name',old_name))
            elif mat is not None and not mat.users:
                attempt(lambda: bpy.data.materials.remove(mat))
            attempt(lambda: _cleanup_new_unused_images(previous_images))
            self.report({'ERROR'},str(exc)+ ('; rollback incomplete: '+ '; '.join(failures) if failures else ''))
            return {'CANCELLED'}
        return {'FINISHED'}

class CME_OT_vertex_blend_apply_top(Operator):
    bl_idname = 'cme.vertex_blend_apply_top'
    bl_label = 'Apply Vertex Blend'
    bl_description = 'Apply the current settings without scrolling; keep the dialog open for further edits'
    bl_options = {'UNDO'}
    dialog_token: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})

    def execute(self,context):
        dialog=_vertex_dialogs.get(self.dialog_token)
        if dialog is None:
            self.report({'WARNING'},'Blend dialog is no longer active'); return {'CANCELLED'}
        try:
            result=dialog._apply_material(context)
            if 'FINISHED' in result:
                mat=bpy.data.materials.get(dialog.existing_material)
                if mat and mat.node_tree:
                    # Resolve newly loaded paths to the actual assigned images so
                    # subsequent adjustments can use the existing live preview.
                    for node in mat.node_tree.nodes:
                        if node.type!='TEX_IMAGE' or not node.image: continue
                        if node.get('cme_blend_mask'):
                            dialog.mask_image=node.image.name; dialog.mask_path=''
                        for i in range(1,7):
                            for k,ch in enumerate(_BLEND_CHANNELS):
                                if node.label==f'Layer {i} - {ch}':
                                    setattr(dialog,f'image_{i}_{k}',node.image.name)
                                    setattr(dialog,f'path_{i}_{k}','')
                self.report({'INFO'},'Material applied')
            dialog._start_live_session()
            return result
        except (ReferenceError,RuntimeError) as exc:
            _vertex_dialogs.pop(self.dialog_token,None)
            self.report({'WARNING'},str(exc)); return {'CANCELLED'}


for _i in range(1,7):
    CME_OT_vertex_blend.__annotations__[f'detail_strength_{_i}']=bpy.props.FloatProperty(name='Detail Intensity',default=1.0,min=0.0,max=4.0,update=_vertex_live_update)
    CME_OT_vertex_blend.__annotations__[f'opacity_source_{_i}']=bpy.props.EnumProperty(name='Opacity Source',items=[('COLOR','Map Grayscale','Use separate opacity map color'),('ALPHA','Map Alpha','Use separate opacity map alpha'),('BASE_ALPHA','Base Color Alpha','Use diffuse image alpha')],default='COLOR')
    CME_OT_vertex_blend.__annotations__[f'opacity_strength_{_i}']=bpy.props.FloatProperty(name='Opacity',default=1.0,min=0.0,max=1.0,update=_vertex_live_update)
    CME_OT_vertex_blend.__annotations__[f'disp_strength_{_i}']=bpy.props.FloatProperty(name='Strength',min=0.0,max=4.0,default=1.0,update=_vertex_live_update)
    CME_OT_vertex_blend.__annotations__[f'disp_mid_{_i}']=bpy.props.FloatProperty(name='Midlevel',min=0.0,max=1.0,default=0.5,update=_vertex_live_update)
    CME_OT_vertex_blend.__annotations__[f'disp_invert_{_i}']=bpy.props.BoolProperty(name='Invert',default=False)
    CME_OT_vertex_blend.__annotations__[f'tint_{_i}']=bpy.props.FloatVectorProperty(name='Tint',description='Multiply this layer base color by a tint; white preserves the original',subtype='COLOR',size=3,min=0.0,max=1.0,default=(1.0,1.0,1.0),update=_vertex_live_update)
    CME_OT_vertex_blend.__annotations__[f'brightness_{_i}']=bpy.props.FloatProperty(name='Brightness',description='Darken this layer before vertex blending; 1 preserves original brightness',min=0.0,max=1.0,default=1.0,subtype='FACTOR',update=_vertex_live_update)
    CME_OT_vertex_blend.__annotations__[f'ao_strength_{_i}']=bpy.props.FloatProperty(name='AO Strength',description='0 disables occlusion; 1 preserves the map; higher values deepen occlusion',min=0.0,max=2.0,default=1.0,update=_vertex_live_update)
    CME_OT_vertex_blend.__annotations__[f'orm_metal_{_i}']=bpy.props.BoolProperty(name='Use ORM Metallic',description='Use the blue packed channel; off gives zero metallic unless a separate metallic map overrides it',default=True,update=_vertex_live_update)
    for _k in (2,3):
        CME_OT_vertex_blend.__annotations__[f'offset_{_i}_{_k}']=bpy.props.FloatProperty(name='Offset',description='Add to the texture after multiplying, before clamping and blending',min=-1.0,max=1.0,default=0.0,update=_vertex_live_update)
    for _k in (1,2,3):
        CME_OT_vertex_blend.__annotations__[f'intensity_{_i}_{_k}']=bpy.props.FloatProperty(name='Intensity',description=('Scale tangent-space normal deviation before blending; 0 is flat, 1 preserves original' if _k==1 else 'Multiply this layer channel after inversion and before blending; 1 preserves original'),min=0.0,max=4.0,default=1.0,update=_vertex_live_update)
    for _k in range(len(_BLEND_CHANNELS)):
        CME_OT_vertex_blend.__annotations__[f'image_{_i}_{_k}']=bpy.props.StringProperty(name=_BLEND_CHANNELS[_k])
        CME_OT_vertex_blend.__annotations__[f'path_{_i}_{_k}']=bpy.props.StringProperty(name='Open Image',subtype='FILE_PATH')
        if 2<=_k<=5:
            CME_OT_vertex_blend.__annotations__[f'invert_{_i}_{_k}']=bpy.props.BoolProperty(name='Invert',description='Invert this layer texture (1 minus value); missing maps retain their neutral defaults',default=False)


class CME_OT_bake_vertex_displacement(Operator):
    bl_idname = 'cme.bake_vertex_displacement'
    bl_label = 'Copy Displacement to Geometry'
    bl_description = 'Create a separate mesh with the current shader displacement applied to its vertices'
    bl_options = {'REGISTER', 'UNDO'}

    use_modifiers: bpy.props.BoolProperty(name='Use Evaluated Mesh', default=True, description='Include the current viewport modifiers in the copy')
    @classmethod
    def poll(cls, context):
        return bool(context.object and context.object.type == 'MESH' and context.object.mode == 'OBJECT')
    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=420)
    def draw(self, context):
        self.layout.prop(self, 'use_modifiers')
        self.layout.label(text='Uses current mesh density; subdivide first for fine detail.')
        self.layout.label(text='UV seam samples are averaged to keep the mesh connected.')
        self.layout.label(text='Original object and materials are unchanged.')
    def execute(self, context):
        from .bake_displacement import displacement_values
        import numpy as np
        source=context.object; mesh=None; obj=None; copies=[]
        try:
            if self.use_modifiers:
                dg=context.evaluated_depsgraph_get()
                mesh=bpy.data.meshes.new_from_object(source.evaluated_get(dg),preserve_all_data_layers=True,depsgraph=dg)
            else: mesh=source.data.copy()
            if not mesh.vertices or not mesh.loops: raise ValueError('Mesh is empty')
            uv_layer=next((x for x in mesh.uv_layers if x.active_render),mesh.uv_layers.active)
            if uv_layer is None: raise ValueError('Mesh needs a UV map')
            nv,nl=len(mesh.vertices),len(mesh.loops)
            if nl>8000000: raise ValueError('Mesh exceeds the 8 million corner conversion limit')
            uv=np.empty(nl*2,dtype=np.float32); uv_layer.data.foreach_get('uv',uv); uv=uv.reshape(-1,2)
            vi=np.empty(nl,dtype=np.int32); mesh.loops.foreach_get('vertex_index',vi)
            pi=np.empty(len(mesh.polygons),dtype=np.int32); mesh.polygons.foreach_get('material_index',pi)
            totals=np.empty(len(mesh.polygons),dtype=np.int32); mesh.polygons.foreach_get('loop_total',totals)
            slots=np.repeat(pi,totals)
            sums=np.zeros(nv,dtype=np.float64); counts=np.bincount(vi,minlength=nv); changed=[]; images={}
            for i,mat in enumerate(mesh.materials):
                if not mat or not mat.node_tree: continue
                corners=np.flatnonzero(slots==i)
                if not len(corners): continue
                # Limit intermediate arrays while sharing the image buffers.
                used=False
                for start in range(0,len(corners),100000):
                    c=corners[start:start+100000]
                    result=displacement_values(mesh,mat,c,vi[c],uv[c],images)
                    if result is None: break
                    np.add.at(sums,vi[c],result); used=True
                if used: changed.append(i)
            if not changed: raise ValueError('No supported material displacement found on this mesh')
            offsets=np.divide(sums,counts,out=np.zeros_like(sums),where=counts>0)
            coords=np.empty(nv*3,dtype=np.float32); normals=np.empty_like(coords)
            mesh.vertices.foreach_get('co',coords); mesh.vertices.foreach_get('normal',normals)
            coords=coords.reshape(-1,3)+normals.reshape(-1,3)*offsets[:,None]
            mesh.vertices.foreach_set('co',coords.astype(np.float32).ravel()); mesh.update()
            for i in changed:
                mat=mesh.materials[i].copy(); copies.append(mat); mat.name=mat.name+' | Baked Geometry'
                for node in mat.node_tree.nodes:
                    if node.type=='OUTPUT_MATERIAL':
                        for link in list(node.inputs['Displacement'].links): mat.node_tree.links.remove(link)
                mesh.materials[i]=mat
            obj=bpy.data.objects.new(source.name+' | Displaced',mesh)
            collection=source.users_collection[0] if source.users_collection else context.collection
            collection.objects.link(obj); obj.matrix_world=source.matrix_world.copy()
            for ob in list(context.selected_objects): ob.select_set(False)
            obj.select_set(True); context.view_layer.objects.active=obj
            self.report({'INFO'},f'Created displaced copy ({nv:,} vertices)'); return {'FINISHED'}
        except Exception as exc:
            if obj: bpy.data.objects.remove(obj,do_unlink=True)
            if mesh and not mesh.users: bpy.data.meshes.remove(mesh)
            for mat in copies:
                if not mat.users: bpy.data.materials.remove(mat)
            self.report({'ERROR'},str(exc)); return {'CANCELLED'}


def draw_shader_inputs(layout, mat):
    scene = bpy.context.scene
    layout.enabled = bool(mat.is_editable)
    layout.operator('cme.vertex_blend',text='Edit Vertex Paint Blend' if material(bpy.context.scene) and material(bpy.context.scene).get('cme_vertex_blend_mode') else 'New Vertex Paint Blend')
    if (output := _material_output(mat)) and output.inputs['Displacement'].is_linked:
        layout.operator('cme.bake_vertex_displacement', icon='MESH_DATA')
    layout.prop(scene, 'cme_shader_mode', expand=True)
    if principled(mat):
        draw_orm(layout,mat)
        draw_ao(layout,mat)
    if _draw_group_inputs(layout, mat) and not principled(mat):
        return
    if scene.cme_shader_mode == 'ADVANCED':
        draw_advanced_shader_inputs(layout, mat)
        return
    node = principled(mat)
    if not node:
        layout.label(text='No Principled BSDF found', icon='INFO')
        return
    channels = ('Base Color','Metallic','Roughness','Normal','Alpha','Emission Color')
    shown = set()
    for name in channels:
        sock = _editable_channel_socket(mat, name)
        if not sock or not sock.enabled: continue
        row = layout.row(align=True)
        if sock.is_linked:
            row.label(text=name, icon='LINKED')
            draw_disconnect_channel(row, mat, sock, name)
            images = _channel_images(sock, include_managed=(name in {'Roughness', 'Metallic'} and _socket_uses_managed_texture(sock, 'ORM')))
            if not images:
                layout.label(text='Linked node — use Advanced or Shader Editor', icon='INFO')
            for tex in images:
                if tex.as_pointer() in shown:
                    layout.label(text='Shared: ' + (tex.label or tex.name))
                    continue
                shown.add(tex.as_pointer())
                sub = layout.column(align=True)
                if len(images)>1: sub.label(text=tex.label or tex.name)
                draw_image_buttons(sub, mat, tex, channel=name)
                if tex.image:
                    r = sub.row(align=True)
                    r.prop(tex.image.colorspace_settings,'name',text='Color Space')
                    r.operator('cme.reload_texture',text='',icon='FILE_REFRESH').node_name = tex.name
            if name == 'Alpha': _alpha_controls(layout, mat, sock)
            if name == 'Normal':
                for normal_node in _normal_map_nodes(sock):
                    draw_normal_convention(layout, normal_node)
                for link in sock.links:
                    n = link.from_node
                    if n.type in {'NORMAL_MAP','BUMP'}:
                        for label in ('Strength','Distance'):
                            inp = n.inputs.get(label)
                            if inp and not inp.is_linked: layout.prop(inp,'default_value',text=label)
        else:
            if name == 'Normal': row.label(text='Normal')
            else: row.prop(sock,'default_value',text=name)
            draw_image_buttons(layout, mat, channel=name)
    for name in ('Emission Strength','IOR','Specular IOR Level','Coat Weight'):
        sock = node.inputs.get(name)
        if sock and sock.enabled:
            if sock.is_linked: layout.label(text=name+' (Linked)',icon='LINKED')
            else: layout.prop(sock,'default_value',text=name)
    layout.label(text='Use Advanced for mapping and extra node settings.',icon='INFO')


def draw_advanced_shader_inputs(layout, mat):
    node = principled(mat)
    layout.enabled = bool(mat.is_editable)
    scene = bpy.context.scene
    basic = {'Base Color','Metallic','Roughness','IOR','Alpha','Specular IOR Level','Coat Weight','Emission Color','Emission Strength','Normal'}
    if node:
        for sock in node.inputs:
            if not sock.enabled or (sock.name not in basic and not scene.cme_advanced_shader): continue
            if sock.is_linked:
                row = layout.row(align=True)
                row.label(text=sock.name + ' (Linked)', icon='LINKED')
                draw_disconnect_channel(row, mat, sock)
            elif hasattr(sock,'default_value') and sock.type in {'VALUE','RGBA','VECTOR','INT','BOOLEAN'} and sock.name not in {'Normal','Coat Normal','Tangent'}:
                layout.prop(sock,'default_value',text=sock.name)
        for normal_node in _normal_map_nodes(node.inputs.get('Normal')):
            draw_normal_convention(layout, normal_node)
        layout.prop(scene,'cme_advanced_shader',text='Advanced Shader Settings')
    else:
        layout.label(text='No Principled BSDF found')
    tree = mat.node_tree
    if not tree: return
    images = [n for n in tree.nodes if n.type == 'TEX_IMAGE']
    if not images: return
    box = layout.box()
    box.prop(scene,'cme_show_textures',text='Image Textures',icon='TEXTURE')
    if not scene.cme_show_textures: return
    # One texture at a time avoids a screen-sized native popup.
    box.prop_search(scene,'cme_texture_node',tree,'nodes',text='Texture Node')
    n = tree.nodes.get(scene.cme_texture_node)
    if not n or n.type != 'TEX_IMAGE':
        n = images[0]
        box.label(text='Showing '+n.name)
    draw_image_buttons(box, mat, n)
    if n.image:
        box.label(text=n.image.filepath or n.image.name)
        box.operator('cme.reload_texture',text='Reload Image',icon='FILE_REFRESH').node_name = n.name
        box.prop(n.image.colorspace_settings,'name',text='Color Space')
    for prop in ('interpolation','projection','extension'):
        box.prop(n,prop)
    if n.projection == 'BOX': box.prop(n,'projection_blend')
    # Mapping controls upstream and normal/bump controls downstream of this texture.
    queue = [l.from_node for i in n.inputs for l in i.links] + [l.to_node for o in n.outputs for l in o.links]
    seen = {n.as_pointer()}; steps = 0
    while queue and steps < 24:
        other = queue.pop(0)
        if other.as_pointer() in seen: continue
        seen.add(other.as_pointer()); steps += 1
        if other.type in {'MAPPING','NORMAL_MAP','BUMP','MATH','VECT_MATH','MIX','MIX_RGB','HUE_SAT','BRIGHTCONTRAST','GAMMA'}:
            sub = box.box(); sub.label(text=other.label or other.name)
            if other.type == 'MAPPING': sub.prop(other,'vector_type')
            if other.type == 'NORMAL_MAP':
                sub.prop(other,'space')
                draw_normal_convention(sub, other)
            for inp in other.inputs:
                if inp.enabled and not inp.is_linked and hasattr(inp,'default_value') and inp.type in {'VALUE','RGBA','VECTOR','INT','BOOLEAN'}:
                    sub.prop(inp,'default_value',text=inp.name)
            queue.extend(l.from_node for i in other.inputs for l in i.links)
            queue.extend(l.to_node for o in other.outputs for l in o.links)


class CME_OT_reload_texture(Operator):
    bl_idname = 'cme.reload_texture'
    bl_label = 'Reload Image Texture'
    node_name: bpy.props.StringProperty()
    def execute(self, context):
        mat = material(context.scene)
        n = mat.node_tree.nodes.get(self.node_name) if mat and mat.node_tree else None
        if not n or n.type != 'TEX_IMAGE' or not n.image: return {'CANCELLED'}
        try: n.image.reload()
        except RuntimeError as exc:
            self.report({'ERROR'}, str(exc)); return {'CANCELLED'}
        _clear_preview_pixels()
        return {'FINISHED'}

def _alpha_controls(layout, mat, sock):
    if not sock or not sock.is_linked: return
    source = sock.links[0].from_node
    target = source.inputs[0] if source.type == 'MATH' and source.get('cme_alpha_factor') else sock
    if target != sock:
        layout.prop(source.inputs[1], 'default_value', text='Opacity Factor')
    if target.is_linked and target.links[0].from_node.type == 'TEX_IMAGE':
        row = layout.row(align=True)
        row.label(text='Mask Source')
        for output, label in (('Color','Grayscale'),('Alpha','Image Alpha')):
            op = row.operator('cme.alpha_source', text=label, depress=target.links[0].from_socket.name == output)
            op.material_name = mat.name
            op.output = output


class CME_OT_alpha_source(Operator):
    bl_idname = 'cme.alpha_source'
    bl_label = 'Change Opacity Mask Source'
    bl_options = {'UNDO'}
    material_name: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    output: bpy.props.EnumProperty(items=[('Color','Grayscale',''),('Alpha','Image Alpha','')])

    def execute(self, context):
        mat = bpy.data.materials.get(self.material_name)
        sock = _editable_channel_socket(mat, 'Alpha') if mat and mat.is_editable else None
        if not sock or not sock.is_linked: return {'CANCELLED'}
        source = sock.links[0].from_node
        target = source.inputs[0] if source.type == 'MATH' and source.get('cme_alpha_factor') else sock
        if not target.is_linked or target.links[0].from_node.type != 'TEX_IMAGE': return {'CANCELLED'}
        tex = target.links[0].from_node
        mat.node_tree.links.new(tex.outputs[self.output], target)
        _refresh_texture_material(mat)
        return {'FINISHED'}


def _draw_available_prop(layout, owner, names, label):
    if owner is None: return False
    for name in names:
        if hasattr(owner, name):
            prop = owner.bl_rna.properties.get(name)
            if prop and not prop.is_readonly:
                layout.prop(owner, name, text=label)
                return True
    return False


def _cme_image_variant(image, colorspace=None, alpha_mode=None, cache=None):
    if image is None:
        return None
    if ((colorspace is None or image.colorspace_settings.name == colorspace)
            and (alpha_mode is None or image.alpha_mode == alpha_mode)):
        return image
    key = (image.session_uid, colorspace or image.colorspace_settings.name,
           alpha_mode or image.alpha_mode)
    if cache is not None and key in cache:
        return cache[key]
    result = image.copy()
    try:
        if colorspace is not None: result.colorspace_settings.name = colorspace
        if alpha_mode is not None: result.alpha_mode = alpha_mode
    except Exception:
        if not result.users: bpy.data.images.remove(result)
        raise
    if cache is not None: cache[key] = result
    return result


def _cleanup_new_unused_images(previous):
    # Only IDs created during this synchronous operation; never purge user images.
    for image in list(bpy.data.images):
        if image.session_uid not in previous and not image.users and not image.use_fake_user:
            try: bpy.data.images.remove(image)
            except (ReferenceError, RuntimeError): pass


def _blend_color_attribute(mesh, name, initial):
    from array import array
    colors = mesh.color_attributes
    attr = colors.get(name)
    if attr is not None:
        return attr, False
    if mesh.attributes.get(name) is not None:
        raise ValueError(f'Attribute {name!r} exists but is not a color attribute')
    attr = colors.new(name=name, type='FLOAT_COLOR', domain='CORNER')
    try:
        if attr.name != name:
            raise ValueError(f'Blender renamed the color attribute to {attr.name!r}')
        attr.data.foreach_set('color', array('f', initial) * len(attr.data))
    except Exception:
        colors.remove(attr)
        raise
    return attr, True


def _cme_data_image(name, path='', cache=None):
    image=bpy.data.images.load(bpy.path.abspath(path.strip()),check_existing=True) if path.strip() else bpy.data.images.get(name)
    return _cme_image_variant(image, 'Non-Color', cache=cache)


def _cme_detail_mix(tree, base, detail, strength, label):
    # Add tangent-space detail deviation to the base encoded normal.
    delta=tree.nodes.new('ShaderNodeVectorMath'); delta.operation='SUBTRACT'; delta.label=label+' Deviation'; delta.inputs[1].default_value=(.5,.5,1.0)
    tree.links.new(detail,delta.inputs[0])
    mix=tree.nodes.new('ShaderNodeMixRGB'); mix.blend_type='ADD'; mix.use_clamp=False; mix.label=label
    if isinstance(base,(tuple,list)): mix.inputs[1].default_value=base
    else: tree.links.new(base,mix.inputs[1])
    scale=tree.nodes.new('ShaderNodeVectorMath'); scale.operation='SCALE'; scale.label=label+' Intensity'
    if isinstance(strength,(float,int)): scale.inputs['Scale'].default_value=strength
    else: tree.links.new(strength,scale.inputs['Scale'])
    tree.links.new(delta.outputs['Vector'],scale.inputs[0])
    mix.inputs[0].default_value=1.0
    tree.links.new(scale.outputs['Vector'],mix.inputs[2])
    delta.location=(-650,-4000); mix.location=(-400,-4000)
    return mix.outputs[0]


def _cme_feature_node(mat, role):
    return next((n for n in mat.node_tree.nodes if n.get('cme_extra_role')==role),None) if mat and mat.node_tree else None


class CME_OT_extra_maps(Operator):
    bl_idname='cme.extra_maps'
    bl_label='Detail Normal / RGB Overlay'
    bl_options={'UNDO'}
    material_name: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    feature: bpy.props.EnumProperty(items=[('DETAIL','Detail Normal',''),('RGB','RGB Tint Overlay','')])
    image_name: bpy.props.StringProperty(name='Image')
    image_path: bpy.props.StringProperty(name='Open Image',subtype='FILE_PATH')
    remove: bpy.props.BoolProperty(name='Remove Map',default=False)
    def invoke(self,context,event):
        mat=bpy.data.materials.get(self.material_name)
        if not mat or not mat.is_editable or not principled(mat): return {'CANCELLED'}
        tex=_cme_feature_node(mat,self.feature+'_IMAGE')
        self.image_name=tex.image.name if tex and tex.image else ''; self.image_path=''; self.remove=False
        self._window_key=context.window.as_pointer(); _rename_dialog_windows.add(self._window_key)
        self._uid=str(mat.session_uid); self._snapshot=[]
        for role in ('DETAIL_SCALE','RGB_Red','RGB_Green','RGB_Blue','RGB_STRENGTH_Red','RGB_STRENGTH_Green','RGB_STRENGTH_Blue'):
            node=_cme_feature_node(mat,role)
            if not node: continue
            idx=3 if role=='DETAIL_SCALE' else 1 if role.startswith('RGB_STRENGTH') else 2
            sock=node.inputs['Scale'] if role=='DETAIL_SCALE' else node.inputs[idx]
            value=sock.default_value
            self._snapshot.append((role,sock.identifier,float(value) if isinstance(value,(int,float)) else tuple(value),node.blend_type if node.type=='MIX_RGB' else None))
        result=context.window_manager.invoke_props_dialog(self,width=420)
        if 'RUNNING_MODAL' not in result: self.cancel(context)
        return result
    def cancel(self,context):
        _rename_dialog_windows.discard(getattr(self,'_window_key',None))
        mat=bpy.data.materials.get(self.material_name)
        if mat and mat.is_editable and str(mat.session_uid)==getattr(self,'_uid',''):
            for role,identifier,value,mode in getattr(self,'_snapshot',[]):
                node=_cme_feature_node(mat,role)
                if node:
                    sock=next((x for x in node.inputs if x.identifier==identifier),None)
                    if sock is not None: sock.default_value=value
                    if mode is not None: node.blend_type=mode
            mat.node_tree.update_tag(); mat.update_tag()
    def draw(self,context):
        mat=bpy.data.materials.get(self.material_name)
        if not mat: return
        self.layout.label(text='Detail Normal' if self.feature=='DETAIL' else 'RGB Texture Tint Overlay')
        self.layout.prop_search(self,'image_name',bpy.data,'images'); self.layout.prop(self,'image_path')
        self.layout.prop(self,'remove')
        self.layout.label(text='Image changes apply on OK; existing controls update live.')
        if self.feature=='DETAIL':
            mix=_cme_feature_node(mat,'DETAIL_MIX')
            scale=_cme_feature_node(mat,'DETAIL_SCALE')
            if scale: self.layout.prop(scale.inputs['Scale'],'default_value',text='Detail Intensity')
            self.layout.label(text='Tangent-space detail; uses active UVs.')
        else:
            for color in ('Red','Green','Blue'):
                mix=_cme_feature_node(mat,'RGB_'+color)
                if mix:
                    box=self.layout.box(); box.label(text=color+' Mask'); box.prop(mix.inputs[2],'default_value',text='Tint'); box.prop(mix,'blend_type',text='Blend Mode')
                    strength=_cme_feature_node(mat,'RGB_STRENGTH_'+color)
                    if strength: box.prop(strength.inputs[1],'default_value',text='Strength',slider=True)
            self.layout.label(text='Black mask leaves the original color unchanged.')
    def execute(self,context):
        _rename_dialog_windows.discard(getattr(self,'_window_key',None))
        if self.remove or self.image_name or self.image_path: return bpy.ops.cme.apply_extra_map('EXEC_DEFAULT',material_name=self.material_name,feature=self.feature,image_name=self.image_name,image_path=self.image_path,remove=self.remove)
        return {'FINISHED'}


class CME_OT_apply_extra_map(Operator):
    bl_idname='cme.apply_extra_map'
    bl_label='Apply Material Map'
    bl_options={'UNDO'}
    material_name: bpy.props.StringProperty()
    feature: bpy.props.EnumProperty(items=[('DETAIL','Detail Normal',''),('RGB','RGB Overlay','')])
    image_name: bpy.props.StringProperty()
    image_path: bpy.props.StringProperty()
    remove: bpy.props.BoolProperty(default=False)
    def execute(self,context):
        mat=bpy.data.materials.get(self.material_name)
        if not mat or not mat.is_editable or not principled(mat): return {'CANCELLED'}
        tree=mat.node_tree; shader=principled(mat); nodes=tree.nodes; link=tree.links.new
        feature=self.feature; tex=_cme_feature_node(mat,feature+'_IMAGE')
        first=_cme_feature_node(mat,'DETAIL_MIX' if feature=='DETAIL' else 'RGB_Red')
        last=_cme_feature_node(mat,'DETAIL_MIX' if feature=='DETAIL' else 'RGB_Blue')
        try:
            if self.remove:
                if not first or not last: return {'CANCELLED'}
                source=first.inputs[1].links[0].from_socket if first.inputs[1].is_linked else None
                for l in list(last.outputs[0].links):
                    dest=l.to_socket; tree.links.remove(l)
                    if source: link(source,dest)
                    else: dest.default_value=first.inputs[1].default_value
                for node in list(nodes):
                    if str(node.get('cme_extra_role','')).startswith(feature+'_'): nodes.remove(node)
                _refresh_texture_material(mat); return {'FINISHED'}
            image=_cme_data_image(self.image_name,self.image_path)
            if not image: raise ValueError('Choose an image first')
            if tex:
                tex.image=image; _refresh_texture_material(mat); return {'FINISHED'}
            if feature=='DETAIL':
                dest=shader.inputs['Normal']; normal=dest.links[0].from_node if dest.is_linked else None
                if normal and normal.type!='NORMAL_MAP': raise ValueError('Detail Normal requires a direct Normal Map connection; use Shader Editor for custom normal chains')
                if normal is None:
                    normal=nodes.new('ShaderNodeNormalMap'); normal.inputs['Color'].default_value=(.5,.5,1,1); link(normal.outputs['Normal'],dest)
                dest=normal.inputs['Color']
            else:
                dest=_editable_channel_socket(mat,'Base Color')
                adjust=_texture_adjust_node(dest,'Base Color')
                if adjust: dest=adjust.inputs[1]
            source=dest.links[0].from_socket if dest.is_linked else tuple(dest.default_value)
            tex=nodes.new('ShaderNodeTexImage'); tex.image=image; tex.label='CME | '+('Detail Normal' if feature=='DETAIL' else 'RGB Tint Mask'); tex['cme_extra_role']=feature+'_IMAGE'; tex['cme_detail_texture' if feature=='DETAIL' else 'cme_tint_mask']=True
            tex.location=(-1100,-900)
            if feature=='RGB':
                images=_channel_images(dest)
                if len(images)==1 and images[0].inputs['Vector'].is_linked:
                    link(images[0].inputs['Vector'].links[0].from_socket,tex.inputs['Vector'])
            if feature=='DETAIL':
                result=_cme_detail_mix(tree,source,tex.outputs['Color'],1.0,'CME | Detail Normal Blend')
                result.node['cme_extra_role']='DETAIL_MIX'
                scale=result.node.inputs[2].links[0].from_node; scale['cme_extra_role']='DETAIL_SCALE'; scale.inputs[0].links[0].from_node['cme_extra_role']='DETAIL_DELTA'
            else:
                sep=nodes.new('ShaderNodeSeparateColor'); sep.mode='RGB'; sep['cme_extra_role']='RGB_SPLIT'; link(tex.outputs['Color'],sep.inputs[0]); result=source
                for color in ('Red','Green','Blue'):
                    mul=nodes.new('ShaderNodeMath'); mul.operation='MULTIPLY'; mul.use_clamp=True; mul.inputs[1].default_value=1; mul['cme_extra_role']='RGB_STRENGTH_'+color; link(sep.outputs[color],mul.inputs[0])
                    mix=nodes.new('ShaderNodeMixRGB'); mix.blend_type='MULTIPLY'; mix.inputs[2].default_value=(1,1,1,1); mix.label='CME | '+color+' Tint'; mix['cme_extra_role']='RGB_'+color; link(mul.outputs[0],mix.inputs[0])
                    if isinstance(result,tuple): mix.inputs[1].default_value=result
                    else: link(result,mix.inputs[1])
                    result=mix.outputs[0]
            link(result,dest); _refresh_texture_material(mat)
        except (ValueError,RuntimeError,TypeError,ReferenceError) as exc:
            self.report({'ERROR'},str(exc)); return {'CANCELLED'}
        return {'FINISHED'}


def _draw_extra_map_buttons(layout,mat,feature=None):
    if mat.get('cme_vertex_blend_mode'): return
    row=layout.row(align=True); row.operator_context='INVOKE_DEFAULT'
    for key,label in (('DETAIL','Detail Normal'),('RGB','RGB Tint Overlay')):
        if feature and key!=feature: continue
        op=row.operator('cme.extra_maps',text=label); op.material_name=mat.name; op.feature=key


def _mapping_targets(mat):
    if not mat or not mat.node_tree: return []
    return [n for n in mat.node_tree.nodes if n.type=='TEX_IMAGE' and n.image and n.projection=='FLAT']


def _managed_mapping(tex):
    sock=tex.inputs['Vector']
    node=sock.links[0].from_node if sock.is_linked else None
    return node if node and node.type=='MAPPING' and node.get('cme_uv_mapping') and node.vector_type=='POINT' else None


class CME_OT_texture_mapping(Operator):
    bl_idname='cme.texture_mapping'
    bl_label='Texture Mapping'
    bl_options={'UNDO'}
    material_name: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    node_name: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    all_textures: bpy.props.BoolProperty(name='All Flat Image Textures',default=False)
    tiling: bpy.props.FloatVectorProperty(name='Tiling',size=2,default=(1,1),min=0.001,soft_max=32)
    offset: bpy.props.FloatVectorProperty(name='UV Offset',size=2,default=(0,0),soft_min=-2,soft_max=2)
    rotation: bpy.props.FloatProperty(name='Rotation',subtype='ANGLE',default=0)
    def invoke(self,context,event):
        mat=bpy.data.materials.get(self.material_name)
        targets=_mapping_targets(mat)
        if not mat or not mat.is_editable or mat.get('cme_vertex_blend_mode') or not targets: return {'CANCELLED'}
        tex=mat.node_tree.nodes.get(self.node_name) if self.node_name else targets[0]
        if tex not in targets: return {'CANCELLED'}
        self.node_name=tex.name
        m=_managed_mapping(tex)
        if m:
            self.tiling=m.inputs['Scale'].default_value[:2]; self.offset=m.inputs['Location'].default_value[:2]; self.rotation=m.inputs['Rotation'].default_value[2]
        self._window_key=context.window.as_pointer(); _rename_dialog_windows.add(self._window_key)
        result=context.window_manager.invoke_props_dialog(self,width=400)
        if 'RUNNING_MODAL' not in result: self.cancel(context)
        return result
    def draw(self,context):
        l=self.layout; l.label(text=self.node_name); l.prop(self,'all_textures')
        l.prop(self,'tiling'); l.prop(self,'rotation'); l.prop(self,'offset')
        l.label(text='Identity: tiling 1, rotation 0, offset 0')
    def cancel(self,context):
        _rename_dialog_windows.discard(getattr(self,'_window_key',None))
    def execute(self,context):
        self.cancel(context)
        mat=bpy.data.materials.get(self.material_name)
        if not mat or not mat.is_editable or mat.get('cme_vertex_blend_mode'): return {'CANCELLED'}
        targets=_mapping_targets(mat); tree=mat.node_tree
        if not self.all_textures: targets=[n for n in targets if n.name==self.node_name]
        if not targets: return {'CANCELLED'}
        try:
            for tex in targets:
                m=_managed_mapping(tex)
                if m is None:
                    if tuple(self.tiling)==(1,1) and tuple(self.offset)==(0,0) and self.rotation==0: continue
                    sock=tex.inputs['Vector']; upstream=sock.links[0].from_socket if sock.is_linked else None
                    if upstream is None:
                        uv=next((n for n in tree.nodes if n.type=='TEX_COORD' and n.get('cme_mapping_uv')),None)
                        if uv is None:
                            uv=tree.nodes.new('ShaderNodeTexCoord'); uv['cme_mapping_uv']=True; uv.location=(tex.location.x-480,tex.location.y)
                        upstream=uv.outputs['UV']
                    m=tree.nodes.new('ShaderNodeMapping'); m.vector_type='POINT'; m['cme_uv_mapping']=True; m.label='CME | Texture Mapping'; m.location=(tex.location.x-240,tex.location.y)
                    tree.links.new(upstream,m.inputs['Vector']); tree.links.new(m.outputs['Vector'],sock)
                m.inputs['Scale'].default_value=(*self.tiling,1.0)
                m.inputs['Location'].default_value=(*self.offset,0.0)
                m.inputs['Rotation'].default_value=(0.0,0.0,self.rotation)
            _refresh_texture_material(mat)
        except (RuntimeError,ValueError,TypeError,ReferenceError) as exc:
            self.report({'ERROR'},str(exc)); return {'CANCELLED'}
        return {'FINISHED'}


def _draw_mapping_controls(layout,mat):
    box=layout.box(); box.label(text='Texture Mapping')
    if mat.get('cme_vertex_blend_mode'):
        box.label(text='Shared tiling, rotation and offset in Edit Vertex Paint Blend')
        return
    targets=_mapping_targets(mat)
    if not targets: box.label(text='No flat image textures in this material'); return
    for tex in targets:
        row=box.row(); row.operator_context='INVOKE_DEFAULT'
        op=row.operator('cme.texture_mapping',text=tex.label or tex.image.name); op.material_name=mat.name; op.node_name=tex.name


def _draw_surface_settings(layout, mat):
    _draw_mapping_controls(layout,mat)
    if principled(mat): _draw_extra_map_buttons(layout,mat)
    box = layout.box(); box.label(text='Backface Culling')
    for names, label in ((('use_backface_culling',), 'Camera'), (('use_backface_culling_shadow',), 'Shadow'), (('use_backface_culling_lightprobe_volume',), 'Light Probe Volume')):
        if not _draw_available_prop(box, mat, names, label): box.label(text=label + ' (unavailable)', icon='INFO')
    box = layout.box(); box.label(text='Surface / Displacement')
    if not _draw_available_prop(box, mat, ('displacement_method',), 'Displacement'):
        if not _draw_available_prop(box, getattr(mat, 'cycles', None), ('displacement_method',), 'Displacement'):
            box.label(text='Displacement mode unavailable', icon='INFO')
    _draw_available_prop(box, mat, ('max_vertex_displacement',), 'Max Distance')
    if (output := _material_output(mat)) and output.inputs['Displacement'].is_linked:
        box.operator('cme.bake_vertex_displacement', icon='MESH_DATA')
    if not _draw_available_prop(box, mat, ('use_transparent_shadow', 'use_transparent_shadows'), 'Transparent Shadows'):
        _draw_available_prop(box, getattr(mat, 'cycles', None), ('use_transparent_shadow',), 'Transparent Shadows')
    _draw_available_prop(box, mat, ('surface_render_method',), 'Render Method')


def _draw_extended_channel(layout, mat, channel):
    node = principled(mat)
    sock = _editable_channel_socket(mat, channel)
    if sock is None:
        layout.label(text='Shader input unavailable', icon='INFO'); return
    if channel == 'Subsurface Weight':
        _draw_available_prop(layout, node, ('subsurface_method',), 'Method')
        for name in ('Subsurface Weight','Subsurface Radius','Subsurface Scale','Subsurface IOR','Subsurface Anisotropy'):
            inp = node.inputs.get(name) if node else None
            if inp and not inp.is_linked: layout.prop(inp, 'default_value', text=name.replace('Subsurface ', ''))
        if sock.is_linked:
            source = sock.links[0].from_node
            if source.get('cme_sss_factor'):
                layout.prop(source.inputs[1], 'default_value', text='Texture Weight', slider=True)
    else:
        _draw_available_prop(layout, mat, ('displacement_method',), 'Displacement Method') or _draw_available_prop(layout, getattr(mat, 'cycles', None), ('displacement_method',), 'Displacement Method')
        _draw_available_prop(layout, mat, ('max_vertex_displacement',), 'Max Distance')
        if sock.is_linked:
            source = sock.links[0].from_node
            if source.type == 'DISPLACEMENT':
                for name in ('Midlevel','Scale'):
                    inp = source.inputs.get(name)
                    if inp and not inp.is_linked: layout.prop(inp, 'default_value', text=name)
                _draw_available_prop(layout, source, ('space',), 'Space')
    if sock.is_linked:
        row = layout.row(); row.label(text='Linked texture', icon='LINKED'); draw_disconnect_channel(row, mat, sock, channel)
        for tex in _channel_images(sock): draw_image_buttons(layout, mat, tex, channel=channel)
    else:
        draw_image_buttons(layout, mat, channel=channel)


def _texture_adjust_live_update(self, context):
    if not self.adjust_ready: return
    mat = bpy.data.materials.get(self.material_name)
    if not mat or not mat.is_editable or str(mat.session_uid) != self.adjust_uid: return
    channel = self.channel
    if channel not in {'Roughness', 'Metallic'}: return
    n = _texture_adjust_node(_editable_channel_socket(mat, channel), channel)
    if not n or n.name != self.adjust_node_name: return
    try:
        n.inputs[1].default_value = self.texture_multiplier
        n.inputs[2].default_value = self.texture_offset
        mat.node_tree.update_tag()
        mat.update_tag()
    except (RuntimeError, ReferenceError, TypeError):
        pass


class CME_OT_quick_color(Operator):
    bl_idname = 'cme.quick_color'
    bl_label = 'Quick Material Color'
    bl_options = {'UNDO'}
    adjust_ready: bpy.props.BoolProperty(default=False, options={'HIDDEN','SKIP_SAVE'})
    adjust_uid: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    adjust_node_name: bpy.props.StringProperty(options={'HIDDEN','SKIP_SAVE'})
    tint_mask_image: bpy.props.StringProperty(name='Mask Image', options={'SKIP_SAVE'})
    tint_mask_path: bpy.props.StringProperty(name='Load Mask File', subtype='FILE_PATH', options={'SKIP_SAVE'})
    texture_multiplier: bpy.props.FloatProperty(name='Texture Multiplier', default=1.0, min=0.0, max=4.0, update=_texture_adjust_live_update, options={'SKIP_SAVE'})
    texture_offset: bpy.props.FloatProperty(name='Texture Offset', default=0.0, min=-1.0, max=1.0, update=_texture_adjust_live_update, options={'SKIP_SAVE'})
    material_name: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    channel: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    def invoke(self, context, event):
        mat = bpy.data.materials.get(self.material_name)
        if not mat: return {'CANCELLED'}
        channel = {'COLOR':'Base Color','TEXTURE':'Base Color'}.get(self.channel,self.channel)
        group_channel = self.channel == 'GROUP_INPUTS' or _has_group_channel(mat, channel)
        sock = _editable_channel_socket(mat, channel) if channel in _ADJUST_CHANNELS and not group_channel else None
        if mat.is_editable and sock is not None and sock.is_linked:
            try:
                n, created = _ensure_texture_adjust(mat, sock, channel)
                self._adjust_state = (str(mat.session_uid), n.name, channel, created,
                    tuple(n.inputs[2].default_value) if channel == 'Base Color' else n.inputs[2].default_value,
                    (_tint_strength_socket(n) if channel == 'Base Color' else n.inputs[1]).default_value)
                self.adjust_ready = False
                self.adjust_uid = str(mat.session_uid)
                self.adjust_node_name = n.name
                if channel == 'Base Color':
                    self._original_tint_blend = n.blend_type
                    _, mask = _tint_mask_nodes(n)
                    self.tint_mask_image = mask.image.name if mask and mask.image else ''
                    self.tint_mask_path = ''
                else:
                    self.texture_multiplier = n.inputs[1].default_value
                    self.texture_offset = n.inputs[2].default_value
                    self.adjust_ready = True
                self._adjust_window = context.window.as_pointer()
                _rename_dialog_windows.add(self._adjust_window)
                result = context.window_manager.invoke_props_dialog(self, width=400)
                if 'RUNNING_MODAL' not in result: self.cancel(context)
                return result
            except (ValueError, RuntimeError, TypeError, ReferenceError) as exc:
                self.cancel(context)
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
        if (group_channel or not principled(mat)) and _surface_groups(mat) and self.channel not in {'VIEWPORT','SURFACE_SETTINGS','Displacement','Subsurface Weight'}:
            self._adjust_window = context.window.as_pointer()
            _rename_dialog_windows.add(self._adjust_window)
            result = context.window_manager.invoke_props_dialog(self, width=460)
            if 'RUNNING_MODAL' not in result: self.cancel(context)
            return result
        return context.window_manager.invoke_popup(self, width=420 if self.channel == 'SURFACE_SETTINGS' else 340)

    def _finish_adjust(self, cancel=False):
        self.adjust_ready = False
        _rename_dialog_windows.discard(getattr(self, '_adjust_window', None))
        state = getattr(self, '_adjust_state', None)
        self._adjust_state = None
        if not state: return
        uid, name, channel, created, value, factor = state
        mat = bpy.data.materials.get(self.material_name)
        if not mat or not mat.is_editable or str(mat.session_uid) != uid: return
        sock = _editable_channel_socket(mat, channel)
        n = _texture_adjust_node(sock, channel)
        if n and n.name == name and cancel:
            if created:
                inp = n.inputs[1 if channel == 'Base Color' else 0]
                if inp.is_linked:
                    mat.node_tree.links.new(inp.links[0].from_socket, sock)
                    if not any(o.is_linked for o in n.outputs): mat.node_tree.nodes.remove(n)
            else:
                if channel == 'Base Color':
                    n.blend_type = getattr(self, '_original_tint_blend', 'MULTIPLY')
                n.inputs[2].default_value = value
                (_tint_strength_socket(n) if channel == 'Base Color' else n.inputs[1]).default_value = factor
        _refresh_texture_material(mat)

    def cancel(self, context):
        self._finish_adjust(cancel=True)

    def draw(self, context):
        mat = bpy.data.materials.get(self.material_name)
        if not mat: return
        self.layout.enabled = bool(mat.is_editable)
        self.layout.label(text=mat.name, icon='MATERIAL')
        if getattr(self, '_adjust_state', None):
            channel = self._adjust_state[2]
            sock = _editable_channel_socket(mat, channel)
            n = _texture_adjust_node(sock, channel)
            if n:
                if channel == 'Base Color':
                    _draw_texture_adjust(self.layout, sock, channel)
                    box = self.layout.box()
                    box.label(text='Optional Tint Mask (white = tint, black = original)')
                    box.prop_search(self, 'tint_mask_image', bpy.data, 'images', text='Mask')
                    box.prop(self, 'tint_mask_path', text='Or load file')
                    box.label(text='Mask changes apply on OK. Clear both fields to remove.')
                else:
                    if _socket_uses_managed_texture(sock, 'ORM'):
                        self.layout.label(text='Source: ORM Packed texture', icon='IMAGE_DATA')
                    self.layout.prop(self, 'texture_multiplier', slider=True)
                    self.layout.prop(self, 'texture_offset', slider=True)
                    self.layout.label(text='1 / 0 = Original texture; output clamped to 0–1')
                self.layout.label(text='Live preview • Cancel restores original', icon='INFO')
            return
        if self.channel == 'SURFACE_SETTINGS':
            _draw_surface_settings(self.layout, mat)
            if principled(mat):
                box = self.layout.box(); box.label(text='Displacement Texture'); _draw_extended_channel(box, mat, 'Displacement')
                box = self.layout.box(); box.label(text='Subsurface Scattering'); _draw_extended_channel(box, mat, 'Subsurface Weight')
            return
        if self.channel in {'Displacement','Subsurface Weight'}:
            _draw_extended_channel(self.layout, mat, self.channel)
            return
        if self.channel == 'VIEWPORT':
            self.layout.template_color_picker(mat, 'diffuse_color', value_slider=True)
            self.layout.prop(mat, 'diffuse_color', text='Color')
            return
        node = principled(mat)
        channel = {'COLOR':'Base Color','TEXTURE':'Base Color'}.get(self.channel,self.channel)
        if (self.channel == 'GROUP_INPUTS' or _has_group_channel(mat, channel) or not node) and _draw_group_inputs(self.layout, mat, None if self.channel == 'GROUP_INPUTS' else channel):
            return
        sock = _editable_channel_socket(mat, channel) if node else None
        if not sock:
            self.layout.label(text='No Principled BSDF found', icon='INFO')
            return
        if channel in {'Base Color','Emission Color'} and not sock.is_linked:
            if channel=='Base Color': _draw_extra_map_buttons(self.layout,mat,'RGB')
            self.layout.template_color_picker(sock, 'default_value', value_slider=True)
            self.layout.prop(sock, 'default_value', text='Color')
            if channel == 'Emission Color':
                strength = node.inputs.get('Emission Strength')
                if strength and not strength.is_linked: self.layout.prop(strength,'default_value',text='Emission Strength')
            return
        if channel=='Normal': _draw_extra_map_buttons(self.layout,mat,'DETAIL')
        if channel=='Base Color': _draw_extra_map_buttons(self.layout,mat,'RGB')
        if channel == 'Alpha': _alpha_controls(self.layout, mat, sock)
        if channel == 'AO':
            tex = _ao_tex_node(mat)
            mix = _ao_mix_node(mat)
            if tex:
                draw_image_buttons(self.layout, mat, tex, channel='AO')
            if mix and mix.type == 'MIX_RGB' and not mix.inputs[0].is_linked:
                self.layout.prop(mix.inputs[0], 'default_value', text='AO Factor', slider=True)
            return
        if channel == 'Emission Color':
            strength = node.inputs.get('Emission Strength')
            if strength and not strength.is_linked: self.layout.prop(strength,'default_value',text='Emission Strength')
        if sock.is_linked:
            row = self.layout.row(align=True)
            row.label(text=channel+' (Linked)', icon='LINKED')
            draw_disconnect_channel(row, mat, sock, channel)
            images = _channel_images(sock, include_managed=(channel in {'Roughness', 'Metallic'} and _socket_uses_managed_texture(sock, 'ORM')))
            if not images:
                self.layout.label(text='No accessible image node; use Shader Editor', icon='INFO')
            for tex in images:
                if len(images)>1: self.layout.label(text=tex.label or tex.name)
                draw_image_buttons(self.layout, mat, tex, channel=channel)
            if channel == 'Normal':
                for normal_node in _normal_map_nodes(sock):
                    draw_normal_convention(self.layout, normal_node)
                for link in sock.links:
                    n = link.from_node
                    if n.type in {'NORMAL_MAP','BUMP'}:
                        for label in ('Strength','Distance'):
                            inp = n.inputs.get(label)
                            if inp and not inp.is_linked: self.layout.prop(inp,'default_value',text=label)
        else:
            if channel != 'Normal': self.layout.prop(sock, 'default_value', text=channel)
            draw_image_buttons(self.layout, mat, channel=channel)

    def execute(self, context):
        state = getattr(self, '_adjust_state', None)
        if state and state[2] == 'Base Color':
            mat = bpy.data.materials.get(self.material_name)
            try:
                if not mat or str(mat.session_uid) != state[0] or not mat.is_editable:
                    raise ValueError('Material is no longer available')
                n = _texture_adjust_node(_editable_channel_socket(mat, 'Base Color'), 'Base Color')
                if not n or n.name != state[1]: raise ValueError('Tint node changed')
                image = bpy.data.images.load(bpy.path.abspath(self.tint_mask_path), check_existing=True) if self.tint_mask_path else bpy.data.images.get(self.tint_mask_image)
                if self.tint_mask_image and not image: raise ValueError('Mask image not found')
                _set_tint_mask(mat, n, image)
            except (ValueError, RuntimeError, ReferenceError, TypeError, OSError) as exc:
                self.report({'ERROR'}, str(exc))
                self._finish_adjust(cancel=True)
                return {'CANCELLED'}
        self._finish_adjust()
        return {'FINISHED'}


class CME_OT_material_options(Operator):
    bl_idname = 'cme.material_options'
    bl_label = 'Material Options'
    def invoke(self, context, event):
        return context.window_manager.invoke_popup(self, width=360)
    def draw(self, context):
        mat = material(context.scene)
        if not mat: return
        layout = self.layout
        layout.prop(mat, 'name')
        draw_pin_control(layout, context.scene)
        assign_row = layout.row()
        assign_row.operator_context = 'INVOKE_DEFAULT'
        assign_row.operator('cme.assign_material', text='Assign to Selected Objects', icon='CHECKMARK')
        action(layout,'SELECT_USERS','Select Users','RESTRICT_SELECT_OFF')
        draw_remove_all(layout, context)
        draw_face_controls(layout, context)
        if len(selected(context.scene))>1:
            layout.operator('cme.batch_edit')
        layout.prop(mat,'diffuse_color',text='Viewport Color')
        draw_shader_inputs(layout.box(), mat)
        row = layout.row(); row.operator_context = 'INVOKE_DEFAULT'
        op = row.operator('cme.quick_color', text='Surface / Displacement / Subsurface Settings'); op.material_name = mat.name; op.channel = 'SURFACE_SETTINGS'
        layout.prop(context.scene,'cme_extra_tools',text='Material Management')
        if context.scene.cme_extra_tools: draw_extra_tools(layout, context)
        draw_custom_properties(layout, context)
    def execute(self, context): return {'FINISHED'}

class CME_OT_preview(Operator):
    bl_idname = 'cme.preview'
    bl_label = 'Material Preview Shading'
    def execute(self, context):
        if context.area.type == 'VIEW_3D':
            context.space_data.shading.type = 'MATERIAL'
        return {'FINISHED'}


def deletable(mat):
    return bool(mat and mat.is_editable and not mat.library and not mat.override_library)


def delete_targets(scene):
    return list(dict.fromkeys(selected(scene) or ([material(scene)] if material(scene) else [])))


class CME_OT_delete(Operator):
    bl_idname = 'cme.delete_material'
    bl_label = 'Delete Selected Materials'
    bl_description = 'Delete all selected materials from the entire Blender file, including all objects and scenes'
    bl_options = {'REGISTER', 'UNDO'}
    target_names: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return bool(context.scene and context.mode == 'OBJECT' and any(deletable(m) for m in delete_targets(context.scene)))

    def invoke(self, context, event):
        import json
        targets = delete_targets(context.scene)
        self.target_names = json.dumps([m.name for m in targets])
        return context.window_manager.invoke_props_dialog(self, width=440)

    def targets(self, context):
        import json
        if not self.target_names:
            return delete_targets(context.scene)
        return [m for name in json.loads(self.target_names) if (m := bpy.data.materials.get(name)) is not None]

    def draw(self, context):
        targets = self.targets(context)
        local = [m for m in targets if deletable(m)]
        self.layout.label(text=f'Delete {len(local)} selected material(s)?', icon='ERROR')
        self.layout.label(text='Removes materials from ALL objects and scenes.')
        for mat in local[:8]:
            self.layout.label(text=mat.name, icon='MATERIAL')
        if len(local) > 8:
            self.layout.label(text=f'... and {len(local)-8} more')
        if len(targets) > len(local):
            self.layout.label(text=f'{len(targets)-len(local)} linked/read-only materials will be skipped.')

    def execute(self, context):
        if context.mode != 'OBJECT': return {'CANCELLED'}
        targets = self.targets(context)
        local = {m for m in targets if deletable(m)}
        if not local: return {'CANCELLED'}
        skipped = len(targets) - len(local)
        for scene in bpy.data.scenes:
            if scene.cme_active in local: scene.cme_active = None
            for collection in (slots(scene), scene.cme_selection, scene.cme_pinned, scene.cme_favorites, scene.cme_hidden_grid):
                for i in reversed(range(len(collection))):
                    if collection[i].material in local: collection.remove(i)
            if not scene.cme_active:
                remaining = selected(scene)
                scene.cme_active = remaining[-1] if remaining else None
        count = len(local)
        invalidate_materials()
        bpy.data.batch_remove(ids=local)
        for scene in bpy.data.scenes:
            scene.cme_page = min(scene.cme_page, max(0, (len(filtered(scene))-1)//page_size(scene)))
        for window in context.window_manager.windows:
            for area in window.screen.areas: area.tag_redraw()
        self.report({'INFO'}, f'Deleted {count} material(s); skipped {skipped}')
        return {'FINISHED'}


def restore_object_slots(scene, ob):
    mats = list(dict.fromkeys(slot.material for slot in ob.material_slots if slot.material)) if ob else []
    targets = set(mats)
    for i in reversed(range(len(scene.cme_hidden_grid))):
        if scene.cme_hidden_grid[i].material in targets:
            scene.cme_hidden_grid.remove(i)
    scene.cme_filter = 'OBJECT_SLOTS'
    scene.cme_search = ''
    scene.cme_page = 0
    primary = ob.active_material if ob else None
    if primary in targets:
        choose(scene, primary)
    elif mats:
        choose(scene, mats[0])
    else:
        scene.cme_selection.clear()
        scene.cme_active = None
    invalidate_materials()


def filtered(scene):
    q = scene.cme_search.casefold().strip()
    # Filter before sorting in project scope: large asset libraries often
    # contain thousands of materials but only a few matches for a search.
    project_scope = scene.cme_project_scope
    if scene.cme_filter == 'OBJECT_SLOTS':
        ob = bpy.context.view_layer.objects.active if bpy.context.view_layer else None
        # Preserve slot order and honor explicit palette hiding until Slots is clicked.
        hidden = {slot.material for slot in scene.cme_hidden_grid if slot.material}
        pinned = {slot.material for slot in scene.cme_pinned if slot.material}
        return [m for m in dict.fromkeys(slot.material for slot in ob.material_slots if slot.material)
                if (m not in hidden or m in pinned) and (not q or q in m.name.casefold())] if ob else []
    mats = bpy.data.materials if project_scope else scene_materials(scene)
    if scene.cme_filter == 'SELECTED':
        ctx = bpy.context
        objects = ctx.objects_in_mode if ctx.mode == 'EDIT_MESH' else ctx.selected_objects
        used = {slot.material for ob in objects for slot in ob.material_slots if slot.material}
        mats = [m for m in mats if m in used]
    elif scene.cme_filter == 'PINNED':
        pinned = {slot.material for slot in scene.cme_pinned if slot.material}
        mats = [m for m in mats if m in pinned]
    elif scene.cme_filter == 'FAVORITES':
        favorites = {slot.material for slot in scene.cme_favorites if slot.material}
        mats = [m for m in mats if m in favorites]
    hidden = {slot.material for slot in scene.cme_hidden_grid if slot.material}
    pinned = {slot.material for slot in scene.cme_pinned if slot.material}
    result = [m for m in mats if (m not in hidden or m in pinned) and (not q or q in m.name.casefold())]
    if project_scope:
        result.sort(key=lambda m: (m.name.casefold(), m.name))
    return result


def toggle_favorite(scene, mat):
    if mat is None: return
    for i, slot in enumerate(scene.cme_favorites):
        if slot.material == mat:
            scene.cme_favorites.remove(i)
            return
    scene.cme_favorites.add().material = mat


def viewport_material_hit(context, region, x, y):
    from bpy_extras import view3d_utils
    if context.area.type != 'VIEW_3D' or context.mode != 'OBJECT': return None, None
    if not (0 <= x < region.width and 0 <= y < region.height): return None, None
    rv = context.space_data.region_3d
    if rv is None: return None, None
    origin = view3d_utils.region_2d_to_origin_3d(region, rv, (x,y))
    direction = view3d_utils.region_2d_to_vector_3d(region, rv, (x,y))
    dg = context.evaluated_depsgraph_get()
    hit, _, _, index, ob, _ = context.scene.ray_cast(dg, origin, direction)
    if not hit or ob is None: return None, None
    ob = ob.original
    if not ob.visible_get(view_layer=context.view_layer): return None, None
    evaluated = ob.evaluated_get(dg)
    mat = None
    if evaluated.type == 'MESH' and 0 <= index < len(evaluated.data.polygons):
        i = evaluated.data.polygons[index].material_index
        if i < len(evaluated.material_slots): mat = evaluated.material_slots[i].material
    return ob, mat.original if mat else ob.active_material


def _base_mesh_hit(context, region, x, y, ob):
    # Ray cast against original mesh topology, not evaluated polygon indices.
    from bpy_extras import view3d_utils
    from mathutils.bvhtree import BVHTree
    rv = context.space_data.region_3d
    inv = ob.matrix_world.inverted_safe()
    origin = inv @ view3d_utils.region_2d_to_origin_3d(region, rv, (x,y))
    direction = (inv.to_3x3() @ view3d_utils.region_2d_to_vector_3d(region, rv, (x,y))).normalized()
    mesh = ob.data
    tree = BVHTree.FromPolygons([v.co for v in mesh.vertices], [tuple(p.vertices) for p in mesh.polygons])
    return tree.ray_cast(origin, direction)[2]


def _commit_drop_history(operator, context):
    # The persistent overlay can suppress automatic operator undo. Explicitly
    # commit each completed drop; the drop operator itself has no UNDO flag.
    if not context.preferences.edit.use_global_undo:
        operator.report({'WARNING'}, 'Global Undo is disabled in Blender preferences')
        return
    try:
        if bpy.ops.ed.undo_push.poll():
            result = bpy.ops.ed.undo_push(message='CME: Drop Material')
            if 'FINISHED' in result:
                return
        operator.report({'WARNING'}, 'Material changed, but Blender could not record undo')
    except RuntimeError as exc:
        operator.report({'WARNING'}, f'Material changed, but undo failed: {exc}')


class CME_OT_drop_material(Operator):
    bl_idname = 'cme.drop_material'
    bl_label = 'Drop Material on Object'
    bl_options = {'INTERNAL'}
    object_name: bpy.props.StringProperty(options={'SKIP_SAVE'})
    material_name: bpy.props.StringProperty(options={'SKIP_SAVE'})
    face_index: IntProperty(default=-1, options={'SKIP_SAVE'})
    def invoke(self, context, event):
        if self.face_index >= 0: return self.execute(context)
        ob = bpy.data.objects.get(self.object_name)
        if ob and len(ob.material_slots)>1:
            return context.window_manager.invoke_props_dialog(self, width=420, title='Replace All Material Slots?', confirm_text='Replace All Slots', cancel_default=True)
        return self.execute(context)
    def draw(self, context):
        self.layout.label(text='Replace all slots on ' + self.object_name, icon='ERROR')
        self.layout.label(text='New material: ' + self.material_name)
    def execute(self, context):
        ob = bpy.data.objects.get(self.object_name)
        mat = bpy.data.materials.get(self.material_name)
        if context.mode != 'OBJECT' or not ob or not mat or not ob.is_editable or ob.hide_select or not ob.visible_get(view_layer=context.view_layer) or not hasattr(ob.data,'materials') or not ob.data.is_editable:
            return {'CANCELLED'}
        if self.face_index >= 0:
            if ob.type != 'MESH' or self.face_index >= len(ob.data.polygons): return {'CANCELLED'}
            bm = bmesh.new()
            try:
                bm.from_mesh(ob.data)
                bm.faces.ensure_lookup_table()
                seed = bm.faces[self.face_index]
                if seed.hide: return {'CANCELLED'}
                indices = [f.index for f in _linked_faces([seed])]
            finally:
                bm.free()
            existing = next((i for i, slot in enumerate(ob.material_slots) if slot.material == mat), -1)
            if existing >= 0 and all(ob.data.polygons[i].material_index == existing for i in indices):
                return {'CANCELLED'}
            if ob.data.users > 1: ob.data = ob.data.copy()
            idx = next((i for i,slot in enumerate(ob.material_slots) if slot.material == mat), -1)
            if idx < 0:
                ob.data.materials.append(mat)
                idx = len(ob.material_slots)-1
            for i in indices: ob.data.polygons[i].material_index = idx
            ob.data.update()
            invalidate_materials()
            _commit_drop_history(self, context)
            return {'FINISHED'}
        if len(ob.material_slots) == 1 and ob.material_slots[0].material == mat:
            return {'CANCELLED'}
        if ob.data.users > 1: ob.data = ob.data.copy()
        if len(ob.material_slots) != 1:
            ob.data.materials.clear(); ob.data.materials.append(mat)
        ob.material_slots[0].material = mat
        ob.active_material_index = 0
        invalidate_materials()
        _commit_drop_history(self, context)
        return {'FINISHED'}


def action(layout, kind, text='', icon='NONE'):
    op = layout.operator('cme.action', text=text, icon=icon)
    op.action = kind
    return op

def draw_pin_control(layout, scene):
    targets = set(selected(scene) or ([material(scene)] if material(scene) else []))
    pinned = {slot.material for slot in scene.cme_pinned if slot.material}
    row = layout.row()
    row.enabled = bool(targets)
    action(row, "PIN", "Unpin from Grid" if targets and targets <= pinned else "Keep in Grid", "PINNED" if targets and targets <= pinned else "UNPINNED")

# Blender owns the native jobs; never launch another preview or change the global
# viewport while a native preview/render job is in flight. All state is runtime-only.
_preview_pause_until = 0.0
_preview_launch_until = 0.0
_viewport_invalidation_until = 0.0
_viewport_pending = set()
_panel_preview_queue = OrderedDict()
_panel_preview_attempted = set()
_preview_load_cache = {}


def _native_render_busy():
    return (bpy.app.is_job_running('RENDER_PREVIEW') or
            bpy.app.is_job_running('RENDER'))


def _preview_job_busy(now):
    return now < _preview_launch_until or _native_render_busy()


def _pause_preview_requests(now, seconds=2.0):
    global _preview_pause_until
    _preview_pause_until = max(_preview_pause_until, now + seconds)


def _viewport_edit_begin():
    global _viewport_invalidation_until
    now = monotonic()
    if _preview_job_busy(now):
        return False
    _pause_preview_requests(now)
    # Override, culling and visualization do not change the preview shader graph.
    _viewport_invalidation_until = max(_viewport_invalidation_until, now + 0.75)
    return True


def _viewport_edit_end():
    global _viewport_invalidation_until
    now = monotonic()
    _pause_preview_requests(now)
    _viewport_invalidation_until = max(_viewport_invalidation_until, now + 0.75)


def _preview_can_launch(now):
    return not _viewport_pending and now >= _preview_pause_until and not _preview_job_busy(now)


def _start_native_preview(mat, now):
    global _preview_launch_until
    # Reserve a grace window even when Blender has not exposed the job flag yet.
    _preview_launch_until = max(_preview_launch_until, now + 0.75)
    mat.preview_ensure()
    mat.asset_generate_preview()


def _queue_panel_preview(mat, manual=False):
    key = mat.session_uid
    if not manual and key in _panel_preview_attempted:
        return
    _panel_preview_attempted.add(key)
    _panel_preview_queue[key] = mat.name_full
    if not bpy.app.timers.is_registered(_run_panel_preview_queue):
        bpy.app.timers.register(_run_panel_preview_queue, first_interval=0.1)


def _run_panel_preview_queue():
    if not _panel_preview_queue:
        return None
    now = monotonic()
    if not _preview_can_launch(now):
        return 0.2
    key, name = _panel_preview_queue.popitem(last=False)
    mat = bpy.data.materials.get(name)
    if mat and mat.session_uid == key and mat.is_editable:
        try:
            _start_native_preview(mat, now)
        except (RuntimeError, ReferenceError, TypeError, AttributeError):
            pass
    return 0.2 if _panel_preview_queue else None


def _reset_preview_scheduler():
    global _preview_pause_until, _preview_launch_until, _viewport_invalidation_until
    _panel_preview_queue.clear()
    _panel_preview_attempted.clear()
    _preview_load_cache.clear()
    if bpy.app.timers.is_registered(_run_panel_preview_queue):
        bpy.app.timers.unregister(_run_panel_preview_queue)
    _viewport_pending.clear()
    _preview_pause_until = _preview_launch_until = _viewport_invalidation_until = 0.0


def _heavy_preview_scene(scene):
    if scene is None:
        return False
    key = scene.session_uid
    now = monotonic()
    cached = _preview_load_cache.get(key)
    if cached and now < cached[0]:
        return cached[1]
    # Count only up to the threshold. No evaluated meshes, texture loads or
    # per-face iteration. Cache the classification across all grid tiles.
    objects = scene.objects
    heavy = len(objects) >= 500
    if not heavy:
        faces = 0
        for ob in objects:
            if ob.type == 'MESH':
                faces += len(ob.data.polygons)
                if faces >= 500000:
                    heavy = True
                    break
    if len(_preview_load_cache) >= 16:
        _preview_load_cache.clear()
    _preview_load_cache[key] = (now + 5.0, heavy)
    return heavy


def _auto_native_previews(scene=None):
    prefs = cme_prefs()
    if not prefs or not prefs.auto_native_previews:
        return False
    if not prefs.safe_large_scene_previews:
        return True
    if scene is None:
        scene = bpy.context.scene
    return not _heavy_preview_scene(scene)

def thumbnail_icon(mat):
    # Cached ID thumbnails use Blender's icon renderer, not live preview regions.
    try:
        preview = mat.preview
        icon = preview.icon_id if preview and min(preview.icon_size) > 0 else 0
        # The panel may ask for an initial icon, but the job is dispatched
        # later by the same scheduler, never from the layout draw callback.
        if not icon and not _grid_instances and _auto_native_previews() and mat.is_editable:
            _queue_panel_preview(mat)
    except (RuntimeError, AttributeError):
        icon = 0
    return icon

def draw_thumbnail(layout, mat, scale):
    icon = thumbnail_icon(mat)
    if icon:
        layout.template_icon(icon_value=icon, scale=scale)
    else:
        layout.label(text='Preview unavailable', icon='MATERIAL')

def layout_icon(mat):
    try:
        return bpy.types.UILayout.icon(mat)
    except (RuntimeError, TypeError):
        return 0

class CME_OT_refresh_previews(Operator):
    bl_idname = 'cme.refresh_previews'
    bl_label = 'Regenerate Material Previews'
    bl_description = 'Regenerate cached shader thumbnails for the current page and active material'
    capacity: IntProperty(default=0, min=0, options={'SKIP_SAVE', 'HIDDEN'})

    def execute(self, context):
        scene = context.scene
        mats = filtered(scene)
        capacity = self.capacity or page_size(scene)
        page = min(scene.cme_page, max(0, (len(mats)-1)//capacity))
        targets = set(mats[page*capacity:(page+1)*capacity])
        if scene.cme_active:
            targets.add(scene.cme_active)
        count = 0
        if not _grid_instances:
            # Native panel refresh also uses the shared non-overlapping job queue.
            for mat in targets:
                if mat.is_editable:
                    _queue_panel_preview(mat, manual=True)
                    count += 1
        else:
            count = len(targets)
        # Keep the existing valid thumbnail visible until its replacement arrives.
        for instance in list(_grid_instances):
            for mat in targets:
                key=(mat.name,mat.as_pointer())
                _mark_grid_preview_dirty(instance,mat,key,monotonic(),manual=True)
            instance.redraw()
        if context.area: context.area.tag_redraw()
        self.report({'INFO'}, f'Requested {count} material previews')
        return {'FINISHED'}

def draw_editor(layout, context):
    layout.operator('cme.open_baking', text='Baking', icon='SHADING_RENDERED')
    scene = context.scene
    mats = filtered(scene)
    page = min(scene.cme_page,max(0,(len(mats)-1)//page_size(scene)))
    active = material(scene)
    selection = set(selected(scene))
    row = layout.row(align=True)
    row.prop(scene,'cme_search',text='',icon='VIEWZOOM')
    row.operator('cme.refresh_previews',text='',icon='FILE_REFRESH')
    row = layout.row(align=True)
    action(row,'PICK_SCENE','Pick All Scene Materials','MATERIAL')
    action(row,'PICK_PROJECT','Pick All Project Materials','FILE_BLEND')
    layout.prop(scene,'cme_filter',text='Show')
    draw_pin_control(layout, scene)
    action(layout,'HIDE_GRID','Remove from Grid','HIDE_ON')
    action(layout,'HIDE_ALL_GRID','Hide All from Grid','HIDE_ON')
    if len(scene.cme_hidden_grid): action(layout,'RESTORE_GRID','Restore Hidden Materials','HIDE_OFF')
    action(layout,'FAVORITE','Toggle Favorite','SOLO_ON')
    layout.prop(scene, 'cme_text_tiles')
    layout.prop(scene,'cme_preview_size',text='Preview Size')
    layout.prop(scene,'cme_delayed_preview',text='Delayed Preview')
    layout.prop(scene,'cme_rows',text='Sidebar Rows per Page')
    layout.prop(scene, 'cme_auto_select_users', text='Auto Select Users')
    layout.prop(scene, 'cme_follow_objects', text='Follow Object Selection')
    if scene.cme_auto_select_users and context.mode != 'OBJECT':
        layout.label(text='Auto Select Users requires Object Mode', icon='INFO')
    row = layout.row(align=True)
    row.operator('cme.open_material_grid', text='Open Clickable Material Grid', icon='MATERIAL')
    row.operator('cme.assign_grid_shortcut', text='', icon='KEYINGSET')
    layout.operator('cme.detach_grid', icon='WINDOW')
    r = layout.row(align=True); action(r,'ALL','Select All'); action(r,'NONE','Deselect All')
    layout.label(text=f'{len(selected(scene))} selected · Ctrl-click / Shift-click')
    row = layout.row(align=True)
    row.prop(scene,'cme_columns',text='Sidebar Columns')
    row.label(text=f'{len(mats)} materials')
    # Native template_icon scales the actual thumbnail, unlike operator icons.
    # Explicit rows and equal-width columns keep previews centered and honor Columns.
    visible = mats[page*page_size(scene):(page+1)*page_size(scene)]
    columns = scene.cme_columns
    # Limit thumbnail size on narrow sidebars to avoid clipping.
    region_width = context.region.width if context.region else 300
    ui_scale = max(0.5, context.preferences.system.ui_scale)
    available = max(1.0, (region_width / ui_scale - 32) / columns)
    preview_scale = min(float(scene.cme_preview_size), max(1.0, available / 22.0))
    overlay_open = any(g.live_context() is not None and context.area and context.window and g.area_key == context.area.as_pointer() and g.window_key == context.window.as_pointer() for g in _grid_instances)
    for start in range(0, 0 if overlay_open else len(visible), columns):
        row = layout.row(align=True)
        for offset in range(columns):
            cell = row.column(align=True)
            index = start + offset
            if index >= len(visible):
                cell.label(text='')
                continue
            m = visible[index]
            tile = cell.box()
            preview_row = tile.row()
            preview_row.alignment = 'CENTER'
            if not scene.cme_text_tiles: draw_thumbnail(preview_row, m, preview_scale)
            op = cell.operator('cme.action', text=m.name, depress=(m in selection or m == active))
            op.action = 'SELECT'; op.material_name = m.name
    row = layout.row(align=True)
    sub = row.row(align=True); sub.enabled = page > 0; action(sub,'PREV','','TRIA_LEFT')
    row.label(text=f'{page+1} / {max(1,(len(mats)+page_size(scene)-1)//page_size(scene))}')
    sub = row.row(align=True); sub.enabled = (page+1)*page_size(scene) < len(mats); action(sub,'NEXT','','TRIA_RIGHT')
    row = layout.row(align=True)
    action(row,'NEW','New','ADD'); action(row,'PICK','Pick','EYEDROPPER'); action(row,'DUPLICATE','','DUPLICATE')
    layout.operator('cme.vertex_blend',text='Edit Vertex Paint Blend' if material(bpy.context.scene) and material(bpy.context.scene).get('cme_vertex_blend_mode') else 'New Vertex Paint Blend')
    draw_material_slots(layout, context)
    draw_remove_all(layout, context)
    layout.label(text='Active: ' + (active.name if active else 'None'))
    mat = material(scene)
    if not mat:
        layout.label(text='Click a material name below its preview to select it.')
        return
    if len(selected(scene)) > 1:
        layout.operator('cme.batch_edit', text=f'Edit {len(selected(scene))} Materials', icon='MATERIAL')
        layout.label(text='Individual controls below edit active material only.')
    row = layout.row(align=True)
    assign_row = row.row(align=True)
    assign_row.operator_context = 'INVOKE_DEFAULT'
    assign_row.operator('cme.assign_material', text='Assign', icon='CHECKMARK')
    action(row, 'SELECT_USERS', 'Select Users', 'RESTRICT_SELECT_OFF')
    draw_face_controls(layout, context)
    row = layout.row(align=True)
    row.enabled = context.mode == 'OBJECT'
    action(row, 'REMOVE', 'Remove from Selected', 'UNLINKED')
    delete_row = layout.row()
    delete_row.alert = True
    delete_row.operator('cme.delete_material', text=f'Delete Selected Materials ({len(delete_targets(scene))})', icon='TRASH')
    if not overlay_open and not scene.cme_text_tiles: draw_thumbnail(layout, mat, min(10, scene.cme_preview_size + 2))
    layout.prop(mat, 'name', text='Name')
    layout.prop(mat, 'use_fake_user', text='Keep Material')
    layout.prop(mat, 'diffuse_color', text='Viewport Color')
    node = principled(mat)
    box = layout.box()
    box.label(text='Surface Parameters', icon='MATERIAL')
    draw_shader_inputs(box, mat)
    draw_extra_tools(layout, context)
    draw_custom_properties(layout, context)
    if context.area.type == 'VIEW_3D':
        layout.operator('cme.preview', icon='SHADING_TEXTURE')

class CME_PT_view(Panel):
    bl_idname = 'CME_PT_view'
    bl_label = 'Compact Material Editor'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'Materials'
    def draw(self, context): draw_editor(self.layout, context)

class CME_PT_shader(Panel):
    bl_idname = 'CME_PT_shader'
    bl_label = 'Compact Material Editor'
    bl_space_type = 'NODE_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'Materials'
    @classmethod
    def poll(cls, context): return getattr(context.space_data, 'tree_type', None) == 'ShaderNodeTree'
    def draw(self, context): draw_editor(self.layout, context)

class CME_OT_batch(Operator):
    bl_idname = 'cme.batch_edit'
    bl_label = 'Edit Selected Materials'
    bl_options = {'REGISTER','UNDO'}
    parameter: bpy.props.EnumProperty(items=[(x,x,'') for x in ('Base Color','Metallic','Roughness','IOR','Alpha','Specular IOR Level','Coat Weight','Emission Color','Emission Strength','Viewport Color')])
    value: bpy.props.FloatProperty(default=0.5, min=0, max=1000)
    color: bpy.props.FloatVectorProperty(size=4, subtype='COLOR', min=0, max=1, default=(0.8,0.8,0.8,1))

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=380)

    def draw(self, context):
        self.layout.label(text=f'{len(selected(context.scene))} selected materials')
        self.layout.prop(self,'parameter')
        self.layout.prop(self,'color' if self.parameter.endswith('Color') else 'value')
        self.layout.label(text='Linked sockets are skipped; textures are preserved.')

    def execute(self, context):
        count = skipped = 0
        for mat in selected(context.scene):
            if not mat.is_editable:
                skipped += 1; continue
            if self.parameter == 'Viewport Color':
                mat.diffuse_color = self.color
            else:
                node = principled(mat)
                sock = node.inputs.get(self.parameter) if node else None
                if not sock or sock.is_linked or not mat.node_tree.is_editable:
                    skipped += 1; continue
                if self.parameter.endswith('Color'):
                    sock.default_value = self.color
                else:
                    value = self.value
                    if self.parameter in {'Metallic','Roughness','Alpha','Specular IOR Level','Coat Weight'}: value = min(1,value)
                    if self.parameter == 'IOR': value = max(1,value)
                    sock.default_value = value
            count += 1
        self.report({'INFO'}, f'Updated {count} materials; skipped {skipped}')
        return {'FINISHED'} if count else {'CANCELLED'}

# A custom, temporary viewport overlay supplies true large clickable thumbnails.
# It is only active while open; no permanent handlers or timers.
_grid_instances = []

def _grid_position(w, h, width, height, position):
    # Normalized travel coordinates survive resizing and page size changes.
    dx, dy = max(0, w-width), max(0, h-height)
    return round(dx*max(0.0,min(1.0,position[0]))), round(dy*max(0.0,min(1.0,position[1])))

def _grid_drag_position(w,h,width,height,left,bottom,previous):
    dx,dy = max(0,w-width),max(0,h-height)
    return (max(0.0,min(1.0,left/dx)) if dx else previous[0],
            max(0.0,min(1.0,bottom/dy)) if dy else previous[1])
_SLOT_BG = (35/255, 36/255, 38/255)
_sphere_light = {}
def _fallback_sphere(color, size=192):
    import numpy as np
    if size not in _sphere_light:
        axis = (np.arange(size,dtype=np.float32)-(size-1)/2)/(size*0.453125)
        nx,ny = np.meshgrid(axis,axis)
        d = nx*nx+ny*ny
        nz = np.sqrt(np.maximum(0,1-d))
        light = .18+.82*np.maximum(0,-.45*nx+.55*ny+.70*nz)
        spec = .16*np.maximum(0,-.25*nx+.30*ny+.92*nz)**28
        _sphere_light[size] = (d<1,light[...,None],spec[...,None])
    mask, light, spec = _sphere_light[size]
    pixels = np.ones((size,size,4),dtype=np.float32)
    rgb = np.clip(np.asarray(color,dtype=np.float32),0,1)**.4545
    pixels[:,:,:3] = np.where(mask[...,None],np.clip(rgb*light+spec,0,1),_SLOT_BG)
    return pixels.ravel().tolist()

# Session-wide CPU cache and bounded GPU cache scoped to the owning window.
# Full-resolution native previews only; approximate spheres are never stored here.
_preview_pixels = OrderedDict()
_preview_bytes = 0
_PREVIEW_BUDGET = 96 * 1024 * 1024
_gpu_previews = OrderedDict()
_GPU_PREVIEW_BUDGET = 48 * 1024 * 1024

def _opaque_preview_pixels(pixels):
    """Flatten native RGBA previews onto a solid dark background."""
    import numpy as np
    rgba = np.asarray(pixels, dtype=np.float32).reshape(-1, 4).copy()
    alpha = np.clip(rgba[:, 3:4], 0.0, 1.0)
    rgba[:, :3] = rgba[:, :3] * alpha + np.asarray(_SLOT_BG, dtype=np.float32) * (1.0 - alpha)
    rgba[:, 3] = 1.0
    return rgba.ravel().tolist()

def _get_gpu_preview(window, identity, signature):
    key = (window, identity)
    entry = _gpu_previews.get(key)
    if entry is None: return None
    if entry[0] != signature:
        _gpu_previews.pop(key, None)
        return None
    _gpu_previews.move_to_end(key)
    return entry[1]

def _store_gpu_preview(window, identity, signature, texture):
    key = (window, identity)
    _gpu_previews.pop(key, None)
    _gpu_previews[key] = (signature, texture)
    total = sum(v[1][1]*v[1][2]*8 for v in _gpu_previews.values())
    while _gpu_previews and total > _GPU_PREVIEW_BUDGET:
        _, (_, (_, w, h)) = _gpu_previews.popitem(last=False)
        total -= w*h*8


def _preview_identity(mat):
    return (getattr(mat, 'session_uid', 0), mat.as_pointer())

def _native_preview_data(mat):
    try:
        if _native_render_busy(): return None
        p = mat.preview
        if p is None: return None
        w,h = p.image_size
        if min(w,h)<16: return None
        pixels = array('f', p.image_pixels_float)
        if len(pixels)!=w*h*4 or not any(pixels[3::4]): return None
        stamp = (w,h,hashlib.blake2b(pixels.tobytes(),digest_size=16).digest())
        return stamp, pixels
    except (RuntimeError, ValueError, ReferenceError, AttributeError): return None


def _native_preview_stamp(mat):
    data = _native_preview_data(mat)
    return data[0] if data else None


def _live_preview_values(mat):
    # Only approximate plain Principled materials. Never pretend that an
    # arbitrary procedural or textured shader is faithfully rendered.
    node = principled(mat)
    if not node: return None
    if any(inp.is_linked for inp in node.inputs): return None
    if len(mat.node_tree.nodes) != 2: return None
    def value(name, default):
        sock = node.inputs.get(name)
        return sock.default_value if sock is not None else default
    color = tuple(value('Base Color',mat.diffuse_color))[:3]
    return color, float(value('Roughness',.5)), float(value('Metallic',0)), float(value('Alpha',1)), tuple(value('Emission Color',(0,0,0,1)))[:3], float(value('Emission Strength',0))


def _live_sphere(values, size=96):
    import numpy as np
    color, rough, metal, alpha, emission, strength = values
    axis = (np.arange(size,dtype=np.float32)-(size-1)/2)/(size*.453125)
    nx,ny = np.meshgrid(axis,axis)
    d = nx*nx+ny*ny
    nz = np.sqrt(np.maximum(0,1-d))
    rgb = np.clip(np.asarray(color,dtype=np.float32),0,1)
    em = np.maximum(0,np.asarray(emission,dtype=np.float32))*max(0,strength)
    light = .12+.88*np.maximum(0,-.45*nx+.55*ny+.70*nz)
    spec = np.maximum(0,-.25*nx+.30*ny+.92*nz)**(3+100*(1-rough)**2)
    shaded = rgb*light[...,None]*(1-.55*metal) + spec[...,None]*((1-metal)*.18+metal*rgb)*(.3+.7*(1-rough)) + em
    shaded = np.clip(shaded,0,1)**.4545
    pixels = np.ones((size,size,4),dtype=np.float32)
    pixels[:,:,:3] = np.where((d<1)[...,None],shaded*alpha+.035*(1-alpha),.035)
    return pixels.ravel().tolist()


def _complex_preview(mat):
    tree = mat.node_tree
    return bool(tree and (len(tree.nodes) > 2 or len(tree.links) > 1))


def _mark_grid_preview_dirty(grid, mat, key, now, manual=False):
    # Preserve the last visible texture during asynchronous native rendering.
    old = grid.dirty_previews.get(key)
    baseline = old[0] if old else grid.native_stamps.get(key)
    # Never read native pixels in a depsgraph callback.
    if manual: grid.manual_previews.add(key)
    delay = 0.0 if manual else (.35 if grid.scene.cme_delayed_preview else .08)
    if old and key in grid.manual_previews and not manual: return
    grid.dirty_previews[key] = (baseline, now+delay, now+delay+30.0)
    # Coalesce rapid slider edits, but allow a new request once the edit settles.
    grid.requested.pop(key[1],None)
    grid.retry.pop(key,None)
    grid.pending = True


def _preview_signature(mat):
    # Complex graphs are tracked by depsgraph notifications, not RNA socket scans.
    if _complex_preview(mat):
        return ('complex', mat.name_full, len(mat.node_tree.nodes), len(mat.node_tree.links))
    node = principled(mat)
    return (tuple(mat.diffuse_color), tuple((v.name, v.is_linked,
        tuple(v.default_value) if hasattr(v.default_value, '__len__') else v.default_value)
        for v in node.inputs if hasattr(v, 'default_value')) if node else (),
        tuple((n.name, n.convention) for n in mat.node_tree.nodes
              if n.type == 'NORMAL_MAP' and hasattr(n, 'convention')) if mat.node_tree else (),
        tuple((n.name, n.inputs[0].default_value) for n in mat.node_tree.nodes if n.type == 'MIX_RGB' and (n.get('cme_orm_role') == 'ao' or n.get('cme_ao_role') == 'mix')) if mat.node_tree else (),
        tuple((n.name, n.get('cme_orm_ao'), n.get('cme_orm_rough'), n.get('cme_orm_metal'), n.get('cme_orm_use_metal')) for n in mat.node_tree.nodes if n.get('cme_orm_role') == 'texture') if mat.node_tree else (),
        tuple((n.name, n.bl_idname, str(getattr(n,'operation','')), str(getattr(n,'blend_type','')),
               getattr(getattr(n,'image',None),'name_full',''),
               tuple((v.identifier, repr(v.default_value) if not hasattr(v.default_value,'__len__') else tuple(v.default_value)) for v in n.inputs if hasattr(v,'default_value')),
               tuple((v.identifier, repr(v.default_value) if not hasattr(v.default_value,'__len__') else tuple(v.default_value)) for v in n.outputs if n.type in {'RGB','VALUE'} and hasattr(v,'default_value')))
              for n in mat.node_tree.nodes) if mat.node_tree else (),
        tuple((l.from_node.name,l.from_socket.identifier,l.to_node.name,l.to_socket.identifier) for l in mat.node_tree.links) if mat.node_tree else ())

def _forget_preview(identity):
    global _preview_bytes
    for key in list(_gpu_previews):
        if key[1] == identity: _gpu_previews.pop(key, None)
    old = _preview_pixels.pop(identity, None)
    if old is not None: _preview_bytes -= len(old[3]) * old[3].itemsize

def _clear_preview_pixels():
    global _preview_bytes
    _preview_pixels.clear()
    _gpu_previews.clear()
    _preview_bytes = 0

def _store_preview(identity, signature, width, height, pixels):
    global _preview_bytes
    size = len(pixels) * pixels.itemsize
    if size > _PREVIEW_BUDGET: return
    _forget_preview(identity)
    while _preview_pixels and _preview_bytes + size > _PREVIEW_BUDGET:
        _forget_preview(next(iter(_preview_pixels)))
    _preview_pixels[identity] = (signature, width, height, pixels)
    _preview_bytes += size

def _get_preview(identity, signature):
    entry = _preview_pixels.get(identity)
    if entry is None: return None
    if entry[0] != signature:
        _forget_preview(identity)
        return None
    _preview_pixels.move_to_end(identity)
    return entry[1:]


import hashlib

def _find_live_area(window_key, screen_key, area_key, region_key, area_type=None, wm_key=None):
    try:
        wm = bpy.context.window_manager
        if wm is None or (wm_key is not None and wm.as_pointer() != wm_key): return None
        for win in wm.windows:
            if win.as_pointer() != window_key: continue
            screen = win.screen
            if screen is None or screen.as_pointer() != screen_key: return None
            for area in screen.areas:
                if area.as_pointer() != area_key: continue
                if area_type is not None and area.type != area_type: return None
                for region in area.regions:
                    if region.type == 'WINDOW' and (region_key is None or region.as_pointer() == region_key):
                        return wm, win, area, region
                return None
            return None
    except (ReferenceError, RuntimeError, AttributeError): pass
    return None


# Detached node-editor grids route viewport-only actions to their source view.
_detached_viewports = {}

def _grid_target_viewport(grid):
    if grid.area_type == 'VIEW_3D':
        return grid.live_context()
    saved = _detached_viewports.get(grid.window_key)
    if saved:
        live = _find_live_area(*saved, area_type='VIEW_3D')
        if live and live[1].scene == grid.scene:
            return live
    # Workspace or area may have changed: choose a same-scene 3D view.
    candidates = []
    for win in grid.wm.windows:
        if win.scene != grid.scene or win.screen is None:
            continue
        for area in win.screen.areas:
            if area.type != 'VIEW_3D': continue
            region = next((r for r in area.regions if r.type == 'WINDOW'), None)
            if region:
                priority = (win.as_pointer() == (saved[0] if saved else grid.window_key), area.width * area.height)
                candidates.append((priority, (grid.wm, win, area, region)))
    if candidates:
        return max(candidates, key=lambda x:x[0])[1]
    return None


def _grid_viewport_action(grid, context, action):
    target = _grid_target_viewport(grid)
    if not target:
        context.window_manager.popup_menu(lambda menu, ctx: menu.layout.label(text='Open a 3D viewport in this scene'), title='Compact Material Editor', icon='INFO')
        return
    wm, win, area, region = target
    from . import bake_ao
    message = ''
    with context.temp_override(window=win, area=area, region=region):
        if action == 'BAKE':
            if bpy.ops.cme.open_baking.poll(): bpy.ops.cme.open_baking('EXEC_DEFAULT')
        elif action == 'VERTEX_PREVIEW':
            message = bake_ao.toggle_viewport_preview(context, area, grid)
        elif action == 'FACE_ORIENTATION':
            overlay = area.spaces.active.overlay
            overlay.show_face_orientation = not (overlay.show_face_orientation and overlay.show_overlays)
            if overlay.show_face_orientation: overlay.show_overlays = True
        elif action == 'BACKFACE_CULLING':
            if bpy.ops.cme.scene_backface_culling.poll(): bpy.ops.cme.scene_backface_culling('EXEC_DEFAULT')
        area.tag_redraw()
    if message:
        context.window_manager.popup_menu(lambda menu, ctx: menu.layout.label(text=message), title='Vertex Color Preview', icon='INFO')
    grid.redraw()


_DRAW_BATCH_LIMIT = 2048

def _cached_draw_batch(cache, key, create, limit=_DRAW_BATCH_LIMIT):
    batch = cache.get(key)
    if batch is not None:
        cache.move_to_end(key)
        return batch
    batch = create()
    cache[key] = batch
    while len(cache) > limit:
        cache.popitem(last=False)
    return batch


def _fit_grid_label(label, width, measure):
    # Binary search an approximately monotonic glyph advance rather than
    # repeatedly measuring nearly the whole string. The final candidate is
    # always measured; very narrow controls can render no label.
    if not label or width <= 0:
        return ''
    if measure(label) <= width:
        return label
    lo, hi = 0, len(label) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if measure(label[:mid]) <= width:
            lo = mid
        else:
            hi = mid - 1
    return label[:lo]


def _set_host_sidebar_visibility(window, area, space, state):
    """Update the active host without starting Blender's region fade animation.

    Blender animates overlapping RNA region updates only when the affected
    area is the current context area. Keep the owning window, but clear the
    area/region in the override so the visibility changes are synchronous.
    Never change global animation, overlap or user preference settings.
    """
    if area.type != 'NODE_EDITOR' or area.spaces.active.as_pointer() != space.as_pointer():
        return
    with bpy.context.temp_override(window=window, area=None, region=None):
        for name, value in zip(('show_region_ui', 'show_region_toolbar'), state):
            if getattr(space, name) != value:
                setattr(space, name, value)
    area.tag_redraw()


def _hide_host_sidebars(window, area):
    if area.ui_type == 'ShaderNodeTree':
        _set_host_sidebar_visibility(window, area, area.spaces.active, (False, False))


class _GridRuntime:
    # Plain Python state: never retain an RNA Operator in a global registry.
    def __init__(self, context, host_previous=""):
        self.host_previous = host_previous
        self.host_previous_ui = ""
        self.host_sidebar_state = None
        self.host_sidebar_space = None
        if host_previous and context.area.type == 'NODE_EDITOR':
            space = context.area.spaces.active
            self.host_sidebar_space = space
            self.host_sidebar_state = (space.show_region_ui, space.show_region_toolbar)
            _hide_host_sidebars(context.window, context.area)
        self.area = context.area
        self.window = context.window
        self.window_key = self.window.as_pointer()
        self.area_key = self.area.as_pointer()
        self.screen_key = self.window.screen.as_pointer()
        self.wm_key = self.wm.as_pointer() if hasattr(self, "wm") else context.window_manager.as_pointer()
        self.area_type = self.area.type
        self.closed = False
        self.detached = bool(self.host_previous) or self.window_key in _detached_windows
        self.first_draw = True
        self.wm = context.window_manager
        self.timer = None
        self.scene = context.scene
        self.scene_name = self.scene.name_full
        self.history_suspended = False
        self.space_class = bpy.types.SpaceView3D if self.area.type == 'VIEW_3D' else bpy.types.SpaceNodeEditor
        self.region = next((r for r in self.area.regions if r.type == 'WINDOW'), None)
        if not self.region: raise RuntimeError('No viewport region')
        self.region_key = self.region.as_pointer()
        self.capacity = page_size(self.scene)
        self.cache = {}
        self.retry = {}
        self.requested = {}
        self.fallback = {}
        self.shaders = {}
        self.draw_batches = OrderedDict()
        self.pending = False
        self.hit = []
        self.bounds = (0,0,0,0)
        self.drag_origin = None
        self.resize_origin = None
        saved_size = tuple(self.scene.cme_grid_size)
        has_saved_size = all(v > 0 for v in saved_size)
        if self.detached:
            self.manual_size = None
        elif has_saved_size:
            self.manual_size = saved_size
        else:
            # Start with a readable, expanded layout even in an empty scene.
            # Leave a viewport margin where possible, and never exceed it.
            rw, rh = self.region.width, self.region.height
            self.manual_size = (min(850, max(1, rw - 24)),
                                min(940, max(1, rh - 24)))
            self.scene.cme_grid_size = self.manual_size
        self.minimized = bool(self.scene.cme_grid_minimized) if has_saved_size and not self.detached else False
        self.pick_bounds = None
        self.preview_size_bounds = {}
        self.position = tuple(self.scene.cme_grid_position)
        self.handle = None
        self.last_redraw = 0.0
        self.preview_queue = []
        self.last_scan = 0.0
        self.last_input = monotonic() - 0.25
        self.assign_bounds = None
        self.assign_pressed = False
        self.quick_pressed = None
        self.quick_bounds = {}
        self.face_bounds = {}
        self.face_pressed = None
        self.last_click = None
        self.last_preview_check = 0.0
        self.preview_signatures = {}
        self.dirty_previews = {}
        self.manual_previews = set()
        self.last_preview_request = 0.0
        self.native_stamps = {}
        self.tool_bounds = {}
        self.eyedropper = False
        self.slot_press = None
        self.drop_drag = False
        self.drop_cursor = None
        self.drop_texture = None
        self.object_selection_key = None
        self.last_object_sync = 0.0
        self.slot_state = None
        self.last_slot_check = 0.0
        self.hover_name = None
        self.hover_since = 0.0
        self.hover_cursor = (0,0)
        self.hover_visible = False
        self.search_editing = False

    def follow_objects(self, context, now):
        if not self.scene.cme_follow_objects or context.mode != 'OBJECT':
            self.object_selection_key = None
            return
        if now - self.last_object_sync < 0.10:
            return
        self.last_object_sync = now
        key, objects, active = _object_selection_snapshot(context)
        if key == self.object_selection_key:
            return
        self.object_selection_key = key
        # Keep manual palette selection when there is no material to follow.
        mats = list(dict.fromkeys(slot.material for ob in objects
                                  for slot in ob.material_slots if slot.material))
        hidden = {slot.material for slot in self.scene.cme_hidden_grid if slot.material}
        mats = [m for m in mats if m not in hidden]
        if not mats:
            return
        primary = active.active_material if active and active in objects else None
        if primary not in mats:
            primary = mats[0]
        if set(selected(self.scene)) != set(mats) or self.scene.cme_active != primary:
            self.scene.cme_selection.clear()
            for mat in mats:
                self.scene.cme_selection.add().material = mat
            self.scene.cme_active = primary
        visible = filtered(self.scene)
        if primary in visible:
            self.scene.cme_page = visible.index(primary) // max(1, self.capacity)
        self.redraw()

    def refresh_live_slots(self, now):
        # Cheap active-object snapshot, independent of preview generation and input idle time.
        if now - self.last_slot_check < 0.045:
            return
        self.last_slot_check = now
        ob = self.window.view_layer.objects.active
        state = (ob.as_pointer(), ob.name, ob.active_material_index,
                 tuple((m.as_pointer(), m.name) if (m := slot.material) else (0, '')
                       for slot in ob.material_slots)) if ob else None
        if state != self.slot_state:
            previous = self.slot_state
            self.slot_state = state
            if self.scene.cme_filter == 'OBJECT_SLOTS' and (previous is None or state is None or previous[0] != state[0]):
                restore_object_slots(self.scene, ob)
            if previous is None or state is None or previous[0] != state[0] or previous[3] != state[3]:
                _material_cache.pop(self.scene.as_pointer(), None)
            self.redraw()

    def live_context(self):
        if self.closed: return None
        live = _find_live_area(self.window_key, self.screen_key, self.area_key,
                               self.region_key, self.area_type, self.wm_key)
        if live is None and self.host_previous:
            live = _find_live_area(self.window_key, self.screen_key, self.area_key,
                                   None, self.area_type, self.wm_key)
            if live is not None:
                self.region_key = live[3].as_pointer()
        return live

    def redraw(self):
        live = self.live_context()
        if live is not None:
            live[2].tag_redraw()

    def start(self):
        self.handle = self.space_class.draw_handler_add(self.safe_draw, (), 'WINDOW','POST_PIXEL')
        _grid_instances.append(self)
        self.timer = self.wm.event_timer_add(0.10, window=self.window)
        self.redraw()

    def history_prepare(self):
        self.cancel_pending_edits()
        self.history_suspended = True
        self.scene = self.area = self.region = self.window = self.wm = None
        self.cache.clear(); self.retry.clear(); self.requested.clear(); self.fallback.clear()
        self.preview_queue.clear(); self.preview_signatures.clear(); self.dirty_previews.clear()
        self.native_stamps.clear(); self.manual_previews.clear(); self.hit.clear()
        self.draw_batches.clear()
        for name in ('drag_origin','resize_origin','quick_pressed','face_pressed','slot_press',
                     'drop_cursor','drop_texture','last_click','pending_slot_rename','object_selection_key',
                     'slot_state','hover_name','pick_bounds','assign_bounds','custom_material','live_slot_signature'):
            setattr(self,name,None)
        self.assign_pressed = self.drop_drag = self.eyedropper = self.hover_visible = False
        self.preview_size_bounds.clear(); self.quick_bounds.clear(); self.face_bounds.clear(); self.tool_bounds.clear()
        self.live_slot_bounds = {}
        self.live_slot_object = self.live_slot_panel = self.custom_panel = self.custom_button = None
        self.bounds = (0,0,0,0)
        self.first_draw = self.pending = True
        self.last_object_sync = self.last_slot_check = self.last_scan = 0.0

    def history_resume(self):
        live = self.live_context()
        if live is None or live[1].scene.name_full != self.scene_name:
            self.close(); return
        self.wm, self.window, self.area, self.region = live
        self.scene = self.window.scene
        self.history_suspended = False

    def safe_draw(self):
        if self.closed or self.handle is None or self.history_suspended: return
        live = self.live_context()
        if live is None: return  # modal cleanup occurs outside the draw callback
        ctx = bpy.context
        if not (ctx.window and ctx.area and ctx.region): return
        if (ctx.window.as_pointer(), ctx.area.as_pointer(), ctx.region.as_pointer()) != (self.window_key, self.area_key, self.region_key): return
        self.wm, self.window, self.area, self.region = live
        try:
            self.draw_grid()
        except Exception:
            import traceback
            traceback.print_exc()
            self.draw_failed = True

    def close(self, redraw=False):
        if self.closed: return
        self.cancel_pending_edits()
        if self.host_sidebar_state is not None:
            try:
                space = self.host_sidebar_space
                live = self.live_context()
                if live is not None:
                    _set_host_sidebar_visibility(live[1], live[2], space, self.host_sidebar_state)
            except (ReferenceError, RuntimeError, AttributeError):
                pass
        self.host_sidebar_state = None
        self.host_sidebar_space = None
        self.closed = True
        from . import bake_ao
        bake_ao.restore_viewport_preview(owner=self)
        handle, self.handle = self.handle, None
        timer, self.timer = self.timer, None
        if self in _grid_instances: _grid_instances.remove(self)
        if handle is not None:
            try: self.space_class.draw_handler_remove(handle,'WINDOW')
            except (ReferenceError, RuntimeError, ValueError): pass
        if timer is not None:
            try:
                wm = bpy.context.window_manager
                if wm is not None and wm.as_pointer() == self.wm_key:
                    wm.event_timer_remove(timer)
            except (ReferenceError, RuntimeError, ValueError, AttributeError): pass
        if not any(g.window_key == self.window_key for g in _grid_instances):
            for key in list(_gpu_previews):
                if key[0] == self.window_key: _gpu_previews.pop(key, None)
        self.drop_texture = self.drop_cursor = None
        self.cache.clear(); self.retry.clear(); self.requested.clear()
        self.fallback.clear(); self.draw_batches.clear(); self.shaders.clear()
        self.preview_queue.clear(); self.preview_signatures.clear()
        self.dirty_previews.clear(); self.native_stamps.clear(); self.manual_previews.clear()
        self.area = self.region = self.window = self.wm = self.scene = None
        # Never redraw a retained area during cleanup. Resolve again only for explicit close.
        if redraw:
            live = _find_live_area(self.window_key, self.screen_key, self.area_key,
                                   self.region_key, self.area_type, self.wm_key)
            if live is not None: live[2].tag_redraw()

    def queue_viewport_action(self, action):
        # A click immediately pauses new thumbnail jobs. Let the existing native
        # job finish without blocking Blender's main thread, then execute once.
        pending = getattr(self, '_pending_viewport_actions', None)
        if pending is None:
            pending = self._pending_viewport_actions = {}
        if action in pending:
            return
        override_args = {}
        layer_key = None
        if action == 'OVERRIDE':
            live = self.live_context()
            if live is None:
                return
            layer = live[1].view_layer
            layer_key = layer.as_pointer()
            previous = layer.material_override
            target = None if previous else material(self.scene)
            if previous is None and target is None:
                return
            override_args = dict(queued=True,
                expected_uid=str(previous.session_uid) if previous else '',
                target_uid=str(target.session_uid) if target else '',
                target_name=target.name_full if target else '')
        now = monotonic()
        deadline = now + 30.0
        _pause_preview_requests(now)
        def finish():
            pending.pop(action, None)
            _viewport_pending.discard(run)
        def run():
            if self.closed or self.history_suspended or _history_in_progress:
                finish()
                return None
            live = self.live_context()
            if live is None or live[1].scene.name_full != self.scene_name:
                finish()
                return None
            if _preview_job_busy(monotonic()):
                if monotonic() < deadline:
                    return 0.15
                finish()
                self.redraw()
                print('Compact Material Editor: viewport action timed out waiting for Blender render job:', action)
                try:
                    _, win, area, region = live
                    with bpy.context.temp_override(window=win, area=area, region=region):
                        bpy.context.window_manager.popup_menu(
                            lambda menu, ctx: menu.layout.label(text='Preview/render still running. Try again when it finishes.'),
                            title='Compact Material Editor', icon='INFO')
                except (RuntimeError, ReferenceError, AttributeError):
                    pass
                return None
            try:
                _, win, area, region = live
                with bpy.context.temp_override(window=win, area=area, region=region):
                    if action == 'OVERRIDE':
                        if win.view_layer.as_pointer() == layer_key and bpy.ops.cme.override_material.poll():
                            bpy.ops.cme.override_material('EXEC_DEFAULT', True, **override_args)
                    elif _viewport_edit_begin():
                        try:
                            _grid_viewport_action(self, bpy.context, action)
                        finally:
                            _viewport_edit_end()
                self.redraw()
            except (RuntimeError, ReferenceError, TypeError, ValueError, AttributeError) as exc:
                print(f'Compact Material Editor {action}: {exc}')
            finally:
                finish()
                _pause_preview_requests(monotonic())
            return None
        pending[action] = run
        _viewport_pending.add(run)
        try:
            bpy.app.timers.register(run, first_interval=0.0)
        except Exception:
            finish()
            raise
        self.redraw()

    def queue_edit(self, operator, execution='EXEC_DEFAULT', *, reveal_new=False, **kwargs):
        if operator == 'override_material':
            return self.queue_viewport_action('OVERRIDE')
        # Execute outside the long-lived overlay modal callback. Explicitly enable
        # native operator undo; never add a second manual undo_push for the same edit.
        pending = getattr(self, '_pending_edits', None)
        if pending is None:
            pending = self._pending_edits = set()
        def run():
            pending.discard(run)
            if self.closed or self.history_suspended or _history_in_progress:
                return None
            live = self.live_context()
            if live is None or live[1].scene.name_full != self.scene_name:
                return None
            _, win, area, region = live
            try:
                with bpy.context.temp_override(window=win, area=area, region=region):
                    op = getattr(bpy.ops.cme, operator)
                    if not op.poll():
                        return None
                    result = op(execution, True, **kwargs)
                    if 'FINISHED' in result and reveal_new:
                        scene = win.scene
                        scene.cme_filter = 'ALL'
                        scene.cme_search = ''
                        mats = filtered(scene)
                        active = material(scene)
                        if active in mats:
                            scene.cme_page = mats.index(active) // max(1, self.capacity)
                self.redraw()
            except (RuntimeError, ReferenceError, TypeError) as exc:
                print(f'Compact Material Editor {operator}: {exc}')
            return None
        bpy.app.timers.register(run, first_interval=0.0)
        pending.add(run)

    def cancel_pending_edits(self):
        pending = getattr(self, "_pending_edits", set())
        for callback in tuple(pending):
            if bpy.app.timers.is_registered(callback):
                bpy.app.timers.unregister(callback)
        pending.clear()
        viewport = getattr(self, '_pending_viewport_actions', {})
        for callback in tuple(viewport.values()):
            if bpy.app.timers.is_registered(callback):
                bpy.app.timers.unregister(callback)
            _viewport_pending.discard(callback)
        viewport.clear()

    def request_next_preview(self, context, now):
        # Only one native render job globally, including a start-up grace period.
        if self.scene.cme_text_tiles or now - self.last_preview_request < .75 or not _preview_can_launch(now):
            return
        active = material(self.scene)
        active_ptr = active.as_pointer() if active else 0
        auto = _auto_native_previews(self.scene)
        queue = sorted(set(self.preview_queue), key=lambda k: (
            k not in self.manual_previews, k not in self.dirty_previews, k[1] in self.requested,
            k[1] != active_ptr, k[0] != self.hover_name, k[0]))
        for key in queue:
            name, pointer = key
            manual = key in self.manual_previews
            dirty = self.dirty_previews.get(key)
            if not (manual or auto) or now < self.requested.get(pointer, 0):
                continue
            if dirty and now < dirty[1]:
                continue
            mat = bpy.data.materials.get(name)
            if mat is None or mat.as_pointer() != pointer or not mat.is_editable:
                continue
            # Snapshot before requesting. A cached native image on a newly
            # opened page may belong to the previous version of the shader.
            if dirty and dirty[0] is None:
                self.dirty_previews[key] = (_native_preview_stamp(mat), *dirty[1:])
            self.last_preview_request = now
            self.requested[pointer] = now + 2.0
            try:
                _start_native_preview(mat, now)
            except (RuntimeError, ReferenceError, TypeError, AttributeError):
                # Do not start a second native preview operator on failure. A
                # later explicit refresh can retry after the current job settles.
                self.manual_previews.discard(key)
                return
            self.manual_previews.discard(key)
            self.requested[pointer] = now + (6.0 if dirty else 15.0)
            self.retry.pop(key, None)
            return

    def modal(self, context, event):
        if self.closed or self.handle is None: return {'CANCELLED'}
        if self.history_suspended: return {'PASS_THROUGH'}
        live = self.live_context()
        if live is None or getattr(self, 'draw_failed', False):
            if live is not None and self.host_previous and live[2].ui_type == "ShaderNodeTree":
                _restore_host_area(self, live[2])
            else:
                self.close()
            return {'CANCELLED'}
        self.wm, self.window, self.area, self.region = live
        # Only recover a genuinely visible sidebar, without starting an animation.
        if self.host_previous and event.type == 'TIMER' and self.area.ui_type == 'ShaderNodeTree':
            space = self.area.spaces.active
            if self.host_sidebar_space is not None and space.as_pointer() == self.host_sidebar_space.as_pointer():
                if space.show_region_ui or space.show_region_toolbar:
                    _hide_host_sidebars(self.window, self.area)
        if not context.window or context.window.as_pointer() != self.window_key:
            return {'PASS_THROUGH'}
        if self.window_key in _rename_dialog_windows:
            return {'PASS_THROUGH'}
        if self.window_key in _image_browser_windows or (context.area and context.area.type == 'FILE_BROWSER') or monotonic() < _image_browser_cooldown.get(self.window_key, 0):
            self.quick_pressed = self.slot_press = self.drop_cursor = self.drop_texture = self.last_click = None
            self.drop_drag = False
            return {'PASS_THROUGH'}
        if context.scene != self.scene:
            self.close(); return {'CANCELLED'}
        if self.host_previous and event.type == 'N' and not (event.ctrl or event.alt or event.shift or event.oskey) and not self.search_editing:
            if (context.area and context.area.as_pointer() == self.area_key
                    and self.region.x <= event.mouse_x < self.region.x + self.region.width
                    and self.region.y <= event.mouse_y < self.region.y + self.region.height):
                return {'RUNNING_MODAL'}
        if event.type == 'Z' and (event.ctrl or event.oskey) and not event.alt:
            self.search_editing = False
            return {'PASS_THROUGH'}
        # Native header clicks must reach Blender even while the grid owns a modal interaction.
        if self.host_previous and event.type in {'LEFTMOUSE', 'RIGHTMOUSE', 'MIDDLEMOUSE', 'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            if any(r.type in {'HEADER', 'TOOL_HEADER'} and r.width > 0 and r.height > 0
                   and r.x <= event.mouse_x < r.x + r.width
                   and r.y <= event.mouse_y < r.y + r.height for r in self.area.regions):
                self.search_editing = False
                return {'PASS_THROUGH'}
        # Release search focus when the pointer leaves this editor.
        if self.search_editing and event.type != 'TIMER' and not (self.region.x <= event.mouse_x < self.region.x + self.region.width and self.region.y <= event.mouse_y < self.region.y + self.region.height):
            self.search_editing = False
        # Capture text only while the toolbar search field has focus.
        if getattr(self, 'search_editing', False):
            if event.type == 'WINDOW_DEACTIVATE':
                self.search_editing = False
            elif event.type == 'LEFTMOUSE' and event.value == 'PRESS':
                x, y = event.mouse_x-self.region.x, event.mouse_y-self.region.y
                bounds = self.preview_size_bounds.get('SEARCH')
                if bounds and bounds[0] <= x < bounds[2] and bounds[1] <= y <= bounds[3]:
                    self.search_select_all = True
                    return {'RUNNING_MODAL'}
                self.search_editing = False
                self.redraw()
            elif event.type not in {'TIMER', 'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE', 'LEFTMOUSE'}:
                if event.value == 'PRESS':
                    q = self.scene.cme_search
                    if event.type in {'RET', 'NUMPAD_ENTER', 'ESC'}:
                        if event.type == 'ESC':
                            self.scene.cme_search = self.search_original
                            self.scene.cme_page = 0
                        self.search_editing = False
                    elif event.ctrl and event.type == 'A':
                        self.search_select_all = True
                    elif event.ctrl and event.type == 'V':
                        value = ''.join(c for c in self.wm.clipboard if c.isprintable())
                        self.scene.cme_search = (value if self.search_select_all else q + value)[:256]
                        self.search_select_all = False
                    elif event.type in {'BACK_SPACE', 'DEL'}:
                        self.scene.cme_search = '' if self.search_select_all or event.type == 'DEL' else q[:-1]
                        self.search_select_all = False
                    elif not event.ctrl and not event.alt and event.unicode and event.unicode.isprintable():
                        self.scene.cme_search = (event.unicode if self.search_select_all else q + event.unicode)[:256]
                        self.search_select_all = False
                    if q != self.scene.cme_search:
                        self.scene.cme_page = 0
                    self.redraw()
                return {'RUNNING_MODAL'}
        if event.type not in {'TIMER', 'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            self.last_input = monotonic()
        elif event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'} and (self.drag_origin is not None or self.assign_pressed):
            self.last_input = monotonic()
        if event.type in {'MOUSEMOVE','INBETWEEN_MOUSEMOVE'}:
            x,y = event.mouse_x-self.region.x,event.mouse_y-self.region.y
            name = next((n for a,b,c,d,n in self.hit if a<=x<=c and b<=y<=d),None) if context.area == self.area and not self.minimized and not self.slot_press and not self.drag_origin and not self.resize_origin and not self.eyedropper and not self.drop_drag else None
            self.hover_cursor = (x,y)
            if name != self.hover_name:
                self.hover_name = name
                self.hover_since = monotonic()
                self.hover_visible = False
                self.redraw()
        elif event.type != 'TIMER' and self.hover_name is not None:
            self.hover_name = None
            self.hover_visible = False
            self.redraw()
        if event.type == 'TIMER':
            if self.hover_name and not self.hover_visible and monotonic()-self.hover_since >= .7:
                self.hover_visible = True
                self.redraw()
            # Blender TIMER events have no public timer identity. Throttle redraws
            # even if another tool also emits TIMER events.
            now = monotonic()
            _release_shader_pins()
            if not self.minimized:
                self.refresh_live_slots(now)
            if (self.slot_press is None and not self.drop_drag and not self.eyedropper
                    and self.drag_origin is None and self.resize_origin is None):
                self.follow_objects(context, now)
            if not self.minimized and now - self.last_redraw >= 0.095 and (self.dirty_previews or now-self.last_input >= 0.12):
                self.last_redraw = now
                windows = {win.as_pointer() for win in self.wm.windows}
                for key in list(_gpu_previews):
                    if key[0] not in windows: _gpu_previews.pop(key, None)
                self.request_next_preview(context, now)
                # Also discover newly created materials while the mouse is idle.
                if self.pending or now - self.last_scan >= 1.0:
                    self.last_scan = now
                    self.redraw()
            return {'PASS_THROUGH'}
        pending_rename = getattr(self, 'pending_slot_rename', None)
        if pending_rename:
            if event.type in {'ESC', 'RIGHTMOUSE', 'WINDOW_DEACTIVATE'}:
                self.pending_slot_rename = None
                return {'RUNNING_MODAL'}
            if event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
                self.pending_slot_rename = None
                name, uid = pending_rename
                with context.temp_override(window=self.window, area=self.area, region=self.region):
                    self.queue_edit('rename_slot_material', 'INVOKE_DEFAULT', material_name=name, material_uid=uid)
                return {'RUNNING_MODAL'}
            if event.type in {'LEFTMOUSE','MOUSEMOVE','INBETWEEN_MOUSEMOVE'}:
                return {'RUNNING_MODAL'}
        if self.resize_origin is not None:
            mx, my, left, bottom, right, top, old_size, old_pos, side = self.resize_origin
            if event.type in {'MOUSEMOVE','INBETWEEN_MOUSEMOVE'}:
                self.last_input = monotonic()
                w,h = self.region.width,self.region.height
                # Keep the opposite top corner fixed for either grip.
                available_w = max(1, right if side == "LEFT" else w-left)
                available_h = max(1, top)
                width = max(min(330,available_w), min(available_w, right-left+(mx-event.mouse_x if side == "LEFT" else event.mouse_x-mx)))
                height = max(min(240,available_h), min(available_h, top-bottom+my-event.mouse_y))
                self.manual_size = (width,height)
                self.position = _grid_drag_position(w,h,width,height,right-width if side == "LEFT" else left,top-height,old_pos)
                self.redraw(); return {'RUNNING_MODAL'}
            if event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
                self.resize_origin = None
                if not self.detached:
                    self.scene.cme_grid_position = self.position
                    if self.manual_size is not None:
                        self.scene.cme_grid_size = self.manual_size
                self.redraw(); return {'RUNNING_MODAL'}
            if event.type in {'ESC','RIGHTMOUSE'} and event.value == 'PRESS':
                self.manual_size = old_size; self.position = old_pos; self.resize_origin = None
                self.redraw(); return {'RUNNING_MODAL'}
            return {'RUNNING_MODAL'}
        # Handle a drag release even when the pointer leaves the editor.
        if self.drag_origin is not None:
            if event.type == 'ESC' and event.value == 'PRESS':
                self.position = self.drag_origin[4]
                self.drag_origin = None
                self.redraw()
                return {'RUNNING_MODAL'}
            if event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
                self.drag_origin = None
                self.scene.cme_grid_position = self.position
                self.redraw()
                return {'RUNNING_MODAL'}
            if event.type == 'MOUSEMOVE':
                mx,my,left,bottom,previous = self.drag_origin
                x1,y1,x2,y2 = self.bounds
                self.position = _grid_drag_position(
                    self.region.width,self.region.height,x2-x1,y2-y1,
                    left+event.mouse_x-mx,bottom+event.mouse_y-my,previous)
                self.redraw()
                return {'RUNNING_MODAL'}
            # Let keyboard shortcuts reach Blender, including the configurable
            # grid toggle. Only the drag's mouse events are consumed.
            return {'PASS_THROUGH'}
        if self.face_pressed is not None:
            if event.type == 'ESC' and event.value == 'PRESS':
                self.face_pressed = None
                return {'RUNNING_MODAL'}
            if event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
                key, self.face_pressed = self.face_pressed, None
                bounds = self.face_bounds.get(key)
                x,y = event.mouse_x-self.region.x,event.mouse_y-self.region.y
                if context.area == self.area and bounds and bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3]:
                    if key in {'NEW','DUPLICATE'}:
                        self.queue_edit('action', 'EXEC_DEFAULT', action=key, reveal_new=True)
                    elif key == 'HIDE_ALL_GRID':
                        self.queue_edit('action', 'EXEC_DEFAULT', action='HIDE_ALL_GRID')
                    elif key == 'REMOVE_ALL':
                        if bpy.ops.cme.remove_all_materials.poll():
                            self.queue_edit('remove_all_materials', 'INVOKE_DEFAULT')
                    elif bpy.ops.cme.select_faces.poll():
                        self.queue_edit('select_faces', deselect=(key == 'DESELECT'))
                self.redraw()
                return {'RUNNING_MODAL'}
        if self.quick_pressed is not None:
            if event.type in {'ESC','RIGHTMOUSE','WINDOW_DEACTIVATE'} and (event.value == 'PRESS' or event.type == 'WINDOW_DEACTIVATE'):
                self.quick_pressed = None
                return {'RUNNING_MODAL'}
            if event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
                key, name = self.quick_pressed
                self.quick_pressed = None
                x,y = event.mouse_x-self.region.x,event.mouse_y-self.region.y
                bounds = self.quick_bounds.get(key)
                mat = bpy.data.materials.get(name)
                if context.area == self.area and bounds and bounds[0]<=x<=bounds[2] and bounds[1]<=y<=bounds[3] and mat and material(self.scene)==mat and (mat.is_editable or key in {'PIN','DELETE','HIDE_GRID','VERTEX_PREVIEW','BACKFACE_CULLING','FACE_ORIENTATION','OVERRIDE'}):
                    with context.temp_override(window=self.window, area=self.area, region=self.region):
                        if key == 'PIN':
                            self.queue_edit('action', 'EXEC_DEFAULT', action='PIN')
                        elif key == 'HIDE_GRID':
                            self.queue_edit('action', 'EXEC_DEFAULT', action='HIDE_GRID')
                        elif key == 'DELETE':
                            if bpy.ops.cme.delete_material.poll(): self.queue_edit('delete_material', 'INVOKE_DEFAULT')
                        elif key in {'VERTEX_BLEND', 'VERTEX_BLEND_LABEL'}:
                            self.queue_edit('vertex_blend', 'INVOKE_DEFAULT')
                        elif key.startswith('ORM_'):
                            if key == 'ORM_SETTINGS': self.queue_edit('orm_settings', 'INVOKE_DEFAULT',material_name=name)
                            elif key == 'ORM_REMOVE': self.queue_edit('remove_orm', 'EXEC_DEFAULT',material_name=name)
                            elif key == 'ORM_OPEN': bpy.ops.cme.browse_channel_image('EXEC_DEFAULT',material_name=name,channel='ORM')
                            elif key in {'ORM_IMAGE', 'ORM_IMAGE_LABEL'}: self.queue_edit('choose_channel_image', 'INVOKE_DEFAULT',material_name=name,channel='ORM')
                        elif key.startswith('AO_'):
                            if key == 'AO_SETTINGS': self.queue_edit('ao_settings', 'INVOKE_DEFAULT',material_name=name)
                            elif key == 'AO_REMOVE': self.queue_edit('remove_ao', 'EXEC_DEFAULT',material_name=name)
                            elif key == 'AO_OPEN': bpy.ops.cme.browse_channel_image('EXEC_DEFAULT',material_name=name,channel='AO')
                            elif key in {'AO_IMAGE', 'AO_IMAGE_LABEL'}: self.queue_edit('choose_channel_image', 'INVOKE_DEFAULT',material_name=name,channel='AO')
                        elif key == 'OVERRIDE':
                            self.queue_edit('override_material')
                        elif key in {'VERTEX_PREVIEW','FACE_ORIENTATION','BACKFACE_CULLING'}:
                            self.queue_viewport_action(key)
                        elif key in {'VIEWPORT','COLOR','SURFACE_SETTINGS','GROUP_INPUTS'}:
                            self.queue_edit('quick_color', 'INVOKE_DEFAULT', material_name=name, channel=key)
                        else:
                            action, channel = key.split(':',1)
                            node = principled(mat)
                            sock = _editable_channel_socket(mat, channel) if node else None
                            images = _channel_images(sock, include_managed=(channel in {'Roughness', 'Metallic'} and _socket_uses_managed_texture(sock, 'ORM'))) if sock and sock.is_linked else []
                            if action == 'OPEN' and sock and (not sock.is_linked or len(images)==1):
                                bpy.ops.cme.browse_channel_image('EXEC_DEFAULT', material_name=name, node_name=images[0].name if images else '', channel=channel)
                            elif action == 'REMOVE':
                                if sock and sock.is_linked:
                                    self.queue_edit('disconnect_channel', 'EXEC_DEFAULT', material_name=name, channel=channel)
                            elif action == 'IMAGE' and sock and (not sock.is_linked or len(images)==1):
                                self.queue_edit('choose_channel_image', 'INVOKE_DEFAULT', material_name=name, node_name=images[0].name if images else '', channel=channel)
                            else:
                                self.queue_edit('quick_color', 'INVOKE_DEFAULT', material_name=name, channel=channel)
                    self.redraw()
                return {'RUNNING_MODAL'}
            return {'PASS_THROUGH'}
        if self.assign_pressed and event.type == 'ESC' and event.value == 'PRESS':
            self.assign_pressed = False
            return {'RUNNING_MODAL'}
        if self.assign_pressed and event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
            self.assign_pressed = False
            x,y = event.mouse_x-self.region.x,event.mouse_y-self.region.y
            bounds = self.assign_bounds
            if (context.area == self.area and bounds and
                bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3]):
                if bpy.ops.cme.assign_material.poll():
                    self.queue_edit('assign_material', 'INVOKE_DEFAULT', linked=event.shift)
            return {'RUNNING_MODAL'}
        if self.slot_press is not None:
            name, mx, my, start_shift = self.slot_press
            if event.type in {'ESC', 'RIGHTMOUSE', 'WINDOW_DEACTIVATE'} and (event.value == 'PRESS' or event.type == 'WINDOW_DEACTIVATE'):
                self.slot_press = None; self.drop_drag = False
                self.drop_cursor = None; self.drop_texture = None
                self.redraw(); return {'RUNNING_MODAL'}
            if event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'} and (self.drop_drag or abs(event.mouse_x-mx)+abs(event.mouse_y-my)>8):
                self.drop_drag = True
                self.last_click = None
                self.drop_cursor = (event.mouse_x-self.region.x, event.mouse_y-self.region.y)
                self.redraw(); return {'RUNNING_MODAL'}
            if event.type == 'LEFTMOUSE' and event.value == 'RELEASE':
                self.slot_press = None
                dragging, self.drop_drag = self.drop_drag, False
                self.drop_cursor = None; self.drop_texture = None
                x,y = event.mouse_x-self.region.x,event.mouse_y-self.region.y
                l,b,r,t = self.bounds
                if dragging and context.area == self.area and not (l<=x<=r and b<=y<=t):
                    ob, _ = viewport_material_hit(context,self.region,x,y)
                    if ob and hasattr(ob.data,'materials') and not ob.hide_select:
                        if event.shift or start_shift:
                            if ob.type == 'MESH' and not any(m.show_viewport for m in ob.modifiers):
                                index = _base_mesh_hit(context,self.region,x,y,ob)
                                if index is not None:
                                    self.queue_edit('drop_material', 'EXEC_DEFAULT',object_name=ob.name,material_name=name,face_index=index)
                            else:
                                context.window_manager.popup_menu(lambda menu, ctx: menu.layout.label(text='Linked drop requires a mesh without active modifiers'), title='Compact Material Editor', icon='INFO')
                        else:
                            self.queue_edit('drop_material', 'INVOKE_DEFAULT',object_name=ob.name,material_name=name)
                self.redraw(); return {'RUNNING_MODAL'}
        if context.area != self.area: return {'PASS_THROUGH'}
        x,y = event.mouse_x-self.region.x,event.mouse_y-self.region.y
        left,bottom,right,top = self.bounds
        inside = left <= x <= right and bottom <= y <= top and top > bottom
        if self.eyedropper:
            if event.type in {'ESC','RIGHTMOUSE'} and event.value == 'PRESS':
                self.eyedropper = False; self.redraw(); return {'RUNNING_MODAL'}
            if event.type == 'LEFTMOUSE' and event.value == 'PRESS' and not inside:
                ob, mat = viewport_material_hit(context,self.region,x,y)
                if mat:
                    remember(self.scene, mat); self.scene.cme_filter = 'ALL'; self.scene.cme_search = ''
                    invalidate_materials(); self.eyedropper = False
                    mats = filtered(self.scene)
                    if mat in mats: self.scene.cme_page = mats.index(mat)//max(1,self.capacity)
                    auto_select_users(context)
                self.redraw(); return {'RUNNING_MODAL'}
        if event.type == 'RIGHTMOUSE' and event.value == 'PRESS' and inside:
            if not self.minimized:
                for target in ('UV', 'SHADER', 'BAKE'):
                    bounds = self.preview_size_bounds.get(target)
                    if bounds and bounds[0] <= x < bounds[2] and bounds[1] <= y <= bounds[3]:
                        with context.temp_override(window=self.window, area=self.area, region=self.region):
                            bpy.ops.cme.assign_editor_shortcut('INVOKE_DEFAULT', target=target)
                        return {'RUNNING_MODAL'}
            for x1,y1,x2,y2,name in self.hit:
                if x1 <= x <= x2 and y1 <= y <= y2:
                    mat = bpy.data.materials.get(name)
                    if mat is not None:
                        # Keep a multi-selection when opening its context menu.
                        # Do not auto-select scene objects on a context click.
                        if mat not in selected(self.scene):
                            choose(self.scene, mat)
                        else:
                            self.scene.cme_active = mat
                        self.last_click = None
                        self.slot_press = None
                        self.drop_drag = False
                        self.redraw()
                        with context.temp_override(window=self.window, area=self.area, region=self.region):
                            bpy.ops.wm.call_menu(name='CME_MT_material_context')
                    break
            return {'RUNNING_MODAL'}
        if event.type == 'DEL' and event.value == 'PRESS' and inside and not self.minimized:
            if bpy.ops.cme.delete_material.poll():
                self.queue_edit('delete_material', 'INVOKE_DEFAULT')
            return {'RUNNING_MODAL'}
        if event.type in {'WHEELUPMOUSE','WHEELDOWNMOUSE'} and inside and not self.minimized:
            panel = getattr(self,'custom_panel',None)
            if panel and panel[0]<=x<=panel[2] and panel[1]<=y<=panel[3]:
                self.custom_offset = max(0,getattr(self,'custom_offset',0)+(1 if event.type=='WHEELDOWNMOUSE' else -1))
                self.redraw(); return {'RUNNING_MODAL'}
            panel = getattr(self,'live_slot_panel',None)
            if panel and panel[0]<=x<=panel[2] and panel[1]<=y<=panel[3]:
                self.live_slot_offset = max(0,getattr(self,'live_slot_offset',0)+(1 if event.type=='WHEELDOWNMOUSE' else -1))
                self.redraw(); return {'RUNNING_MODAL'}
            total = len(filtered(self.scene)); size = self.capacity
            self.scene.cme_page = max(0,min(max(0,(total-1)//size),min(self.scene.cme_page,max(0,(total-1)//size)) + (1 if event.type == 'WHEELDOWNMOUSE' else -1)))
            self.redraw(); return {'RUNNING_MODAL'}
        if event.type == 'LEFTMOUSE' and event.value in {'PRESS','DOUBLE_CLICK'}:
            # Resize must win over the custom-properties and slot hit regions.
            if inside and not self.minimized and not self.detached and (x <= left+24 or x >= right-24) and y <= bottom+24:
                self.resize_origin = (event.mouse_x,event.mouse_y,left,bottom,right,top,self.manual_size,self.position,"LEFT" if x <= left+24 else "RIGHT")
                self.last_click = None
                self.slot_press = None
                self.quick_pressed = None
                return {'RUNNING_MODAL'}
            if inside:
                bounds = getattr(self,'custom_panel',None)
                if bounds and bounds[0]<=x<=bounds[2] and bounds[1]<=y<=bounds[3]:
                    if event.value == 'PRESS' and material(self.scene):
                        with context.temp_override(window=self.window, area=self.area, region=self.region):
                            bpy.ops.cme.custom_properties_popup('INVOKE_DEFAULT')
                    return {'RUNNING_MODAL'}
                for key, bounds in getattr(self,'live_slot_bounds',{}).items():
                    if bounds[0]<=x<=bounds[2] and bounds[1]<=y<=bounds[3]:
                        ob = _slot_object(context)
                        if ob and ob.as_pointer()==self.live_slot_object:
                            if isinstance(key,tuple) and key[0]=='ROW' and key[1]<len(ob.material_slots):
                                sm = ob.material_slots[key[1]].material
                                click_key = ('MATERIAL_SLOT', ob.as_pointer(), key[1], sm.as_pointer() if sm else 0)
                                now = monotonic()
                                double = not (event.ctrl or event.shift) and (event.value == 'DOUBLE_CLICK' or (self.last_click is not None and self.last_click[0] == click_key and now-self.last_click[1] < .5))
                                if double:
                                    self.last_click = None
                                    if sm and sm.is_editable:
                                        self.pending_slot_rename = (sm.name, str(sm.session_uid))
                                    elif sm:
                                        # Linked read-only materials cannot be renamed.
                                        pass
                                elif event.value == 'PRESS':
                                    _activate_shader_slot(context, ob, key[1])
                                    # Slot inspection must not invoke Auto Select Users or assign materials.
                                    if sm is not None:
                                        remember(self.scene, sm)
                                        visible = filtered(self.scene)
                                        if sm not in visible:
                                            if self.scene.cme_filter != 'OBJECT_SLOTS':
                                                self.scene.cme_filter = 'ALL'
                                            self.scene.cme_search = ''
                                            invalidate_materials()
                                            visible = filtered(self.scene)
                                        if sm in visible:
                                            self.scene.cme_page = visible.index(sm) // max(1, self.capacity)
                                    else:
                                        self.scene.cme_selection.clear()
                                        self.scene.cme_active = None
                                    self.object_selection_key = _object_selection_snapshot(context)[0]
                                    self.last_click = (click_key, now)
                                self.redraw(); return {'RUNNING_MODAL'}
                            elif event.value == 'PRESS':
                                if key == 'RENAME':
                                    sm = ob.active_material
                                    if sm and sm.is_editable:
                                        self.pending_slot_rename = (sm.name, str(sm.session_uid))
                                elif key in {'UP','DOWN'}:
                                    self.live_slot_offset=max(0,self.live_slot_offset+(-1 if key=='UP' else 1))
                                elif key in {'ADD','REMOVE','CLEAR'} and bpy.ops.cme.edit_material_slot.poll():
                                    self.queue_edit('edit_material_slot', 'EXEC_DEFAULT',action=key)
                                elif key=='ASSIGN' and bpy.ops.cme.assign_grid_slot.poll():
                                    self.queue_edit('assign_grid_slot', 'EXEC_DEFAULT')
                        self.last_click=None
                        self.redraw(); return {'RUNNING_MODAL'}
                for key, bounds in self.quick_bounds.items():
                    if bounds[0]<=x<=bounds[2] and bounds[1]<=y<=bounds[3]:
                        mat = material(self.scene)
                        if mat and (mat.is_editable or key in {'PIN','DELETE','HIDE_GRID','VERTEX_PREVIEW','BACKFACE_CULLING','FACE_ORIENTATION','OVERRIDE'}) and event.value == 'PRESS':
                            self.quick_pressed = (key, mat.name)
                        self.last_click = None
                        return {'RUNNING_MODAL'}
                for key, bounds in self.tool_bounds.items():
                    if bounds[0]<=x<=bounds[2] and bounds[1]<=y<=bounds[3]:
                        if key == 'DETACH':
                            bpy.ops.cme.detach_grid('EXEC_DEFAULT')
                        elif key == 'PICK':
                            if self.area.type == 'VIEW_3D' and context.mode == 'OBJECT':
                                if not self.eyedropper:
                                    mats = pick_selected_mesh_materials(context)
                                    if mats:
                                        visible = filtered(self.scene)
                                        primary = material(self.scene)
                                        if primary in visible:
                                            self.scene.cme_page = visible.index(primary)//max(1,self.capacity)
                                        self.object_selection_key = _object_selection_snapshot(context)[0]
                                self.eyedropper = not self.eyedropper
                        elif key == 'AUTO_SELECT_USERS':
                            self.scene.cme_auto_select_users = not self.scene.cme_auto_select_users
                        elif key == 'OVERRIDE': self.queue_edit('override_material', )
                        elif key == 'SELECT_USERS':
                            if event.value == 'PRESS' and material(self.scene) and context.mode == 'OBJECT':
                                self.queue_edit('action', 'EXEC_DEFAULT', action='SELECT_USERS')
                                self.object_selection_key = _object_selection_snapshot(context)[0]
                        elif key == 'ASSIGN_SLOT':
                            if event.value == 'PRESS' and bpy.ops.cme.assign_grid_slot.poll():
                                self.queue_edit('assign_grid_slot', 'EXEC_DEFAULT')
                        elif key == 'ADD_SLOT':
                            if event.value == 'PRESS' and bpy.ops.cme.edit_material_slot.poll():
                                self.queue_edit('edit_material_slot', 'EXEC_DEFAULT', action='ADD')
                        elif key == 'STAR': toggle_favorite(self.scene,material(self.scene))
                        elif key == 'OBJECT_SLOTS':
                            restore_object_slots(self.scene, self.window.view_layer.objects.active)
                        else:
                            self.scene.cme_filter = key; self.scene.cme_page = 0
                        self.redraw(); return {'RUNNING_MODAL'}
                for key, bounds in self.face_bounds.items():
                    if bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3]:
                        self.face_pressed = key
                        return {'RUNNING_MODAL'}
            if inside and self.assign_bounds and self.assign_bounds[0] <= x <= self.assign_bounds[2] and self.assign_bounds[1] <= y <= self.assign_bounds[3]:
                self.assign_pressed = True
                return {'RUNNING_MODAL'}
            header_top = top - getattr(self, 'header_extra', 0)
            if inside and not self.detached and header_top < y <= top:
                self.drag_origin = (event.mouse_x,event.mouse_y,left,bottom,self.position)
                self.last_click = None
                return {'RUNNING_MODAL'}
            if inside and right-32 <= x <= right and header_top-32 <= y <= header_top:
                if self.host_previous:
                    area = self.area
                    _restore_host_area(self, area)
                    return {'FINISHED'}
                self.close(redraw=not self.detached)
                if self.detached:
                    _detached_windows.discard(self.window_key)
                    _detached_viewports.pop(self.window_key, None)
                    try: bpy.ops.wm.window_close('EXEC_DEFAULT')
                    except RuntimeError: pass
                return {'FINISHED'}
            if inside and right-64 <= x < right-32 and header_top-32 <= y <= header_top:
                self.minimized = not self.minimized
                if not self.detached: self.scene.cme_grid_minimized = self.minimized
                self.first_draw = not self.minimized
                self.redraw(); return {'RUNNING_MODAL'}
            if inside and self.pick_bounds and self.pick_bounds[0] <= x <= self.pick_bounds[2] and self.pick_bounds[1] <= y <= self.pick_bounds[3]:
                self.queue_edit('action', action='PICK_SCENE')
                self.redraw(); return {'RUNNING_MODAL'}
            if inside and not self.minimized:
                for delta, bounds in getattr(self, 'preview_size_bounds', {}).items():
                    if bounds[0] <= x < bounds[2] and bounds[1] <= y <= bounds[3]:
                        if event.value == 'PRESS':
                            if delta == 'SHADER':
                                bpy.ops.cme.open_shader_window('EXEC_DEFAULT')
                                return {'RUNNING_MODAL'}
                            elif delta == 'BAKE':
                                _grid_viewport_action(self, context, 'BAKE')
                                return {'RUNNING_MODAL'}
                            elif delta == 'UV':
                                bpy.ops.cme.open_uv_window('EXEC_DEFAULT')
                                return {'RUNNING_MODAL'}
                            elif delta == 'TEXT_TILES':
                                self.scene.cme_text_tiles = not self.scene.cme_text_tiles
                                self.scene.cme_page = 0
                                self.preview_queue.clear()
                                self.hover_visible = False
                            elif delta == 'SEARCH':
                                self.search_original = self.scene.cme_search
                                self.search_editing = True
                                self.search_select_all = True
                            elif delta == 'DELAY':
                                self.scene.cme_delayed_preview = not self.scene.cme_delayed_preview
                                if not self.scene.cme_delayed_preview:
                                    now = monotonic()
                                    for k,(stamp,ready,deadline) in list(self.dirty_previews.items()):
                                        self.dirty_previews[k] = (stamp, min(ready,now), deadline)
                                self.pending = True
                            elif delta == 'REFRESH':
                                bpy.ops.cme.refresh_previews('EXEC_DEFAULT', capacity=self.capacity)
                            elif delta in {'SCENE', 'PROJECT'}:
                                self.queue_edit('action', 'EXEC_DEFAULT', action='PICK_'+delta)
                            else:
                                self.scene.cme_preview_size = max(2, min(10, self.scene.cme_preview_size + delta))
                            self.redraw()
                        return {'RUNNING_MODAL'}
            if inside and header_top-32 <= y <= header_top:
                if not self.detached: self.drag_origin = (event.mouse_x,event.mouse_y,left,bottom,self.position)
                return {'RUNNING_MODAL'}
            for x1,y1,x2,y2,name in self.hit:
                if x1 <= x <= x2 and y1 <= y <= y2:
                    mat = bpy.data.materials.get(name)
                    if mat:
                        now = monotonic()
                        double = not (event.ctrl or event.shift) and (event.value == 'DOUBLE_CLICK' or (self.last_click is not None and self.last_click[0] == name and now-self.last_click[1] < .35))
                        if double:
                            self.last_click = None
                            if self.scene.cme_active != mat: choose(self.scene,mat)
                            _show_material_in_shader(context, mat)
                            bpy.ops.cme.material_options('INVOKE_DEFAULT')
                        else:
                            self.last_click = (name,now)
                            choose(self.scene,mat,event.ctrl,event.shift)
                            auto_select_users(context)
                            if not (event.ctrl or event.shift):
                                _follow_grid_material_in_shader(context, mat)
                            if not event.ctrl and context.mode == 'OBJECT' and self.area.type == 'VIEW_3D':
                                self.slot_press = (name,event.mouse_x,event.mouse_y,event.shift)
                                self.drop_drag = False
                                self.drop_cursor = None
                                key = (mat.name, mat.as_pointer())
                                fallback = self.fallback.get(key)
                                self.drop_texture = self.cache.get(key) or (fallback[1] if fallback else None)
                    self.redraw(); return {'RUNNING_MODAL'}
            if inside: return {'RUNNING_MODAL'}
        return {'PASS_THROUGH'}

    def draw_grid(self):
        import gpu, blf
        from gpu_extras.batch import batch_for_shader
        if bpy.context.window != self.window or bpy.context.area != self.area or bpy.context.region != self.region: return
        if not self.shaders:
            self.shaders['color'] = gpu.shader.from_builtin('UNIFORM_COLOR')
            self.shaders['image'] = gpu.shader.from_builtin('IMAGE')
        def draw_color_batch(key, points, color):
            sh = self.shaders['color']
            batch = _cached_draw_batch(self.draw_batches, key,
                lambda: batch_for_shader(sh, 'TRI_FAN', {'pos': points()}))
            gpu.state.blend_set('NONE')
            sh.bind(); sh.uniform_float('color', color); batch.draw(sh)
        def polygon(points, color):
            draw_color_batch(('polygon', tuple(points)), lambda: points, color)
        def rect(x,y,w,h,c):
            draw_color_batch(('rect', x,y,w,h), lambda: [(x,y),(x+w,y),(x+w,y+h),(x,y+h)], c)
        def rounded(x,y,w,h,c,r=7):
            from math import sin, cos, pi
            if w <= 0 or h <= 0: return
            r = min(r,w/2,h/2)
            def points():
                pts = []
                for cx,cy,start in ((x+w-r,y+r,-90),(x+w-r,y+h-r,0),(x+r,y+h-r,90),(x+r,y+r,180)):
                    pts.extend((cx+r*cos((start+i*22.5)*pi/180),cy+r*sin((start+i*22.5)*pi/180)) for i in range(5))
                return pts
            draw_color_batch(('rounded', x,y,w,h,r), points, c)
        def image_batch(a,b,q,r):
            sh = self.shaders['image']
            return _cached_draw_batch(self.draw_batches, ('image',a,b,q,r),
                lambda: batch_for_shader(sh,'TRI_FAN',{'pos':[(a,b),(a+q,b),(a+q,b+r),(a,b+r)],
                    'texCoord':[(0,0),(1,0),(1,1),(0,1)]}))
        def fit_text(label, width):
            return _fit_grid_label(label, width, lambda value: blf.dimensions(0,value)[0])
        def widget(x,y,w,h,c):
            rounded(x,y,w,h,(.32,.32,.32,1),6)
            if w>2 and h>2: rounded(x+1,y+1,w-2,h-2,c,5)
        def pin_icon(x,y,size=15):
            # Diagonal pushpin, drawn as solid strokes without external assets.
            from math import hypot
            points = [(2,2),(6,6),(3,9),(5,11),(8,10),(11,13),(10,15),(12,17),(17,12),(15,10),(13,11),(10,8),(11,5),(9,3),(6,6)]
            scale=size/18
            for (ax,ay),(bx,by) in zip(points,points[1:]):
                dx,dy=bx-ax,by-ay; length=hypot(dx,dy)
                if not length: continue
                nx,ny=-dy/length*.85,dx/length*.85
                polygon([(x+(ax+nx)*scale,y+(ay+ny)*scale),(x+(bx+nx)*scale,y+(by+ny)*scale),(x+(bx-nx)*scale,y+(by-ny)*scale),(x+(ax-nx)*scale,y+(ay-ny)*scale)],(.94,.94,.94,1))
        def action_icon(key,x,y,size=14,enabled=True):
            from math import hypot, sin, cos, pi
            ink = (.91,.91,.91,1) if enabled else (.49,.49,.49,1)
            scale = size/16
            def line(points):
                for (ax,ay),(bx,by) in zip(points,points[1:]):
                    dx,dy=bx-ax,by-ay; length=hypot(dx,dy)
                    if not length: continue
                    nx,ny=-dy/length*.75,dx/length*.75
                    polygon([(x+(ax+nx)*scale,y+(ay+ny)*scale),(x+(bx+nx)*scale,y+(by+ny)*scale),(x+(bx-nx)*scale,y+(by-ny)*scale),(x+(ax-nx)*scale,y+(ay-ny)*scale)],ink)
            def circle(cx,cy,r):
                line([(cx+r*cos(i*pi/8),cy+r*sin(i*pi/8)) for i in range(17)])
            if key in {'HIDE_GRID','HIDE_ALL_GRID','BACKFACE_CULLING'}:
                line([(1,8),(4,11),(8,13),(12,11),(15,8),(12,5),(8,3),(4,5),(1,8)])
                circle(8,8,2.5)
                if key!='BACKFACE_CULLING': line([(1,1),(15,15)])
            elif key in {'FAVORITES','STAR'}:
                line([(8+(7 if i%2==0 else 3.2)*cos(pi/2+i*pi/5),8+(7 if i%2==0 else 3.2)*sin(pi/2+i*pi/5)) for i in range(11)])
            elif key=='PICK':
                line([(2,1),(3,5),(10,12),(12,10),(5,3),(2,1)])
                line([(8,13),(13,8)]); line([(10,13),(12,15),(14,15),(15,14),(15,12),(13,10)])
            elif key=='SELECT_USERS':
                line([(1,5),(1,15),(15,15),(15,1),(6,1)])
                line([(2,1),(2,9),(8,3),(5,3),(7,0)])
            elif key=='PIN': pin_icon(x,y,size)
            elif key in {'NEW','ADD_SLOT'}: line([(2,8),(14,8)]); line([(8,2),(8,14)])
            elif key=='DUPLICATE':
                line([(5,5),(15,5),(15,15),(5,15),(5,5)]); line([(11,3),(11,1),(1,1),(1,11),(3,11)])
            elif key=='DELETE':
                line([(3,11),(4,1),(12,1),(13,11)]); line([(1,12),(15,12)]); line([(5,12),(5,15),(11,15),(11,12)]); line([(7,3),(7,10)]); line([(10,3),(10,10)])
            elif key=='ASSIGN': line([(1,8),(6,3),(15,13)])
            elif key=='SURFACE_SETTINGS':
                line([(8+(7 if i%2==0 else 5)*cos(i*pi/8),8+(7 if i%2==0 else 5)*sin(i*pi/8)) for i in range(17)]); circle(8,8,2.5)
            elif key=='VERTEX_PREVIEW':
                line([(8,1),(3,3),(1,8),(3,13),(8,15),(13,13),(15,9),(12,6),(9,6),(8,1)])
                for a,b in [(5,10),(8,12),(11,10),(4,7)]: circle(a,b,.8)
            elif key=='OVERRIDE':
                circle(8,8,7); line([(8+3*cos(i*pi/8),8+7*sin(i*pi/8)) for i in range(17)]); line([(1,8),(15,8)])
            elif key=='FACE_ORIENTATION':
                line([(1,2),(8,15),(15,2),(1,2)]); line([(8,15),(8,2)])
        def text(x,y,t,size=13,color=(.94,.94,.94,1)):
            gpu.state.blend_set('ALPHA')
            blf.size(0,size); blf.color(0,*color); blf.position(0,x,y,0); blf.draw(0,t)
        def toolbar_label(key,bx,by,cell_w,label,enabled=True):
            blf.size(0,12)
            has_icon = key in {'FAVORITES','STAR','PICK','SELECT_USERS','ADD_SLOT','NEW','ASSIGN'} and cell_w >= 24
            reserve = 18 if has_icon else 0
            while label and blf.dimensions(0,label)[0] > max(0,cell_w-reserve-8):
                label = label[:-1]
            label_w = blf.dimensions(0,label)[0] if label else 0
            start = bx+max(2,(cell_w-label_w-reserve)/2)
            if has_icon: action_icon(key,start,by+4,14,enabled)
            if label: text(start+reserve,by+6,label,12,(.94,.94,.94,1) if enabled else (.49,.49,.49,1))
        first_draw = self.first_draw
        self.first_draw = False
        region_w,region_h = self.region.width,self.region.height
        # Viewport headers can overlap the WINDOW region in hosted areas.
        # Reserve their actual screen-space intersection before laying out tiles.
        host_bottom = 0
        if self.host_previous:
            region_top = self.region.y + region_h
            for r in self.area.regions:
                if r.type not in {'HEADER', 'TOOL_HEADER'} or r.height <= 0 or r.width <= 0:
                    continue
                if r.y >= region_top or r.y + r.height <= self.region.y:
                    continue
                if r.y + r.height / 2 >= self.region.y + region_h / 2:
                    region_top = min(region_top, r.y)
                else:
                    host_bottom = max(host_bottom, r.y + r.height - self.region.y)
            region_h = max(0, region_top - self.region.y - host_bottom - 8)
        w,h = region_w,region_h
        if self.host_previous:
            h = max(0, h - 8)  # reserve docked outer margins before layout
        if self.manual_size and not self.detached:
            w = min(w,max(100,int(self.manual_size[0])))
            h = min(h,max(120,int(self.manual_size[1])))
        self.hit = []
        self.pick_bounds = None
        self.preview_size_bounds = {}
        self.assign_bounds = None
        self.face_bounds = {}
        edit_faces = bpy.context.mode == 'EDIT_MESH'
        object_controls = bpy.context.mode == 'OBJECT'
        bottom_inset = 18
        extra_footer = (26 if edit_faces else 0) + 52
        self.quick_bounds = {}
        active = material(self.scene)
        # Reserve a stable footer even before the first selection; avoid moving
        # the grid underneath a mouse click when a material becomes active.
        # Reserve a compact live slot list below Quick Edit. Keep room for
        # at least one preview row; long lists use a separate scroll offset.
        header_extra = 30 if not self.detached else 0
        quick_target = 348 if h >= 120 + bottom_inset + extra_footer + 348 + header_extra else 300
        if h < 120 + bottom_inset + extra_footer + quick_target + header_extra: quick_target = 0
        remaining = h - (120 + bottom_inset + extra_footer + quick_target + header_extra)
        if self.host_previous:
            remaining = max(0, remaining)
        prop_height = 56 if remaining >= 156 else 28 if remaining >= 28 else 0
        slot_budget = remaining - prop_height
        slot_count = len(bpy.context.object.material_slots) if bpy.context.object else 0
        slot_height = min(max(98, 53 + min(5,slot_count)*24), slot_budget) if slot_budget >= 98 else 0
        quick_height = quick_target
        self.tool_bounds = {}
        self.live_slot_bounds = {}
        self.live_slot_object = None
        self.live_slot_panel = None
        self.custom_panel = None
        self.custom_button = None
        self.pending = False
        self.preview_queue = []
        if w < 100 or h < 120 + bottom_inset + extra_footer + (header_extra if self.host_previous else 0):
            self.bounds = (0,0,0,0)
            return
        grid_w = max(64, w-24)
        grid_h = max(64, h-56-header_extra-bottom_inset-extra_footer-quick_height-slot_height-prop_height)
        preferred_tile = max(64, min(int(self.scene.cme_preview_size*22+28), grid_h))
        # Always fit the overlay grid to the available space and preview size.
        cols = max(1, min(12, grid_w//preferred_tile))
        tile = max(64, min(grid_w//cols, grid_h, preferred_tile*2))
        rows = max(1, min(12, grid_h//tile))
        names_only = self.scene.cme_text_tiles
        row_height = tile
        if names_only:
            cols = max(1, min(12, grid_w // 190))
            tile = max(64, grid_w // cols)
            row_height = 30
            rows = max(1, min(60, grid_h // row_height))
        self.capacity = cols*rows
        mats = filtered(self.scene); page = min(self.scene.cme_page,max(0,(len(mats)-1)//self.capacity))
        visible = mats[page*self.capacity:(page+1)*self.capacity]
        # Keep the entire palette visible, including unused slots.
        draw_rows = rows
        draw_cols = cols
        width=max(draw_cols*tile+16, min(330,w-8)); height=draw_rows*row_height+56+header_extra+bottom_inset+extra_footer+quick_height+slot_height+prop_height
        if self.manual_size and not self.detached:
            # Match the dimensions used by the resize calculation. Otherwise
            # row-count changes alter the rendered height and shift the header.
            width = w
            height = h
        w,h = region_w,region_h
        left,bottom = _grid_position(w,h,width,height,self.position)
        if self.resize_origin is not None and not self.detached:
            _, _, anchor_left, _, anchor_right, anchor_top, _, _, side = self.resize_origin
            left = max(0, min(w-width, anchor_right-width if side == "LEFT" else anchor_left))
            bottom = max(0, min(h-height, anchor_top-height))
        if self.detached:
            left,bottom = 4,max(4,h-height-4)
            width = max(width,w-8)
        if self.minimized:
            height = 32
            left,bottom = (4,max(4,h-36)) if self.detached else _grid_position(w,h,width,height,self.position)
        if self.host_previous:
            if height + 8 > h:
                # The host budget already reserves its outer margins.
                bottom = max(0, h-height)
            bottom += host_bottom
        self.bounds=(left,bottom,left+width,bottom+height)
        # Center the actual tile span after manual/detached width adjustments.
        grid_left = left + (width - draw_cols * tile) / 2
        content_left = left + 18
        content_right = left + width - 18
        content_width = content_right - content_left
        self.header_extra = header_extra if not self.minimized else 0
        # POST_PIXEL overlays must not inherit scene depth testing.
        previous_depth = gpu.state.depth_test_get()
        previous_mask = gpu.state.depth_mask_get()
        previous_blend = gpu.state.blend_get()
        try:
            gpu.state.depth_test_set('NONE')
            gpu.state.depth_mask_set(False)
            gpu.state.blend_set('ALPHA')
            if self.detached: rect(0,host_bottom,w,h,(.16,.16,.16,1))
            rounded(left,bottom,width,height,(.32,.32,.32,1),12)
            rounded(left+1,bottom+1,width-2,height-2,(.115,.115,.115,1),11)
            header_top = bottom+height-self.header_extra
            if self.header_extra:
                rounded(left+2,header_top,width-4,self.header_extra-2,(.16,.16,.16,1),9)
                text(left+12,header_top+10,'Drag to move',13)
                version_label = 'v' + CME_VERSION
                blf.size(0,13)
                text(left+width-12-blf.dimensions(0,version_label)[0],header_top+10,version_label,13)
            rounded(left+2,header_top-32,width-4,32,(.15,.15,.15,1),6)
            count = len(mats)
            title = f'Materials ({count})' if self.header_extra else f'Materials ({count}) · v{CME_VERSION}'
            header_space = width-80
            if not self.minimized and width >= 314:
                # Compact header controls stay available even in narrow grids.
                end_x = left+width-68
                by = header_top-30
                wide = width >= 640
                controls = [('PROJECT','All Project' if wide else 'Proj',112 if wide else 34,self.scene.cme_project_scope),
                            ('SCENE','All Scene' if wide else 'Scene',106 if wide else 38,not self.scene.cme_project_scope),
                            ('REFRESH','↻',28,False),
                            ('DELAY','Delay' if width >= 400 else 'D',45 if width >= 400 else 24,self.scene.cme_delayed_preview),
                            (1,'+',28,False),(-1,'−',28,False),
                            ('SEARCH','Search',120 if width >= 800 else 86 if width >= 460 else 28,False),('SHADER','',32,False),('UV','UV',32,False),('BAKE','',32,False),('TEXT_TILES','',32,names_only)]
                if width < 440:
                    controls = [(k, ('P' if k=='PROJECT' else 'S' if k=='SCENE' else 'Find' if k=='SEARCH' else label), min(bw, max(18, int((width-90)/len(controls)))), on) for k,label,bw,on in controls]
                for key,label,bw,on in controls:
                    bx=end_x-bw
                    enabled = not ((key == -1 and self.scene.cme_preview_size <= 2) or (key == 1 and self.scene.cme_preview_size >= 10))
                    tint=(.23,.40,.66,1) if on else (.29,.29,.29,1) if enabled else (.19,.19,.19,1)
                    widget(bx,by,bw,28,tint)
                    size=16 if key in {'REFRESH',1,-1} else 11
                    blf.size(0,size)
                    if key == 'SEARCH':
                        editing = getattr(self, 'search_editing', False)
                        q = self.scene.cme_search
                        widget(bx,by,bw,28,(*_SLOT_BG,1))
                        if editing:
                            rect(bx,by,bw,1,(.35,.65,.95,1))
                        label = q or ('Search' if bw >= 60 else 'Find')
                        if editing and getattr(self, 'search_select_all', False) and q:
                            rect(bx+3,by+4,bw-6,20,(.23,.40,.66,1))
                        blf.size(0,11)
                        if editing and not getattr(self, 'search_select_all', False):
                            label = q + '|'
                        while len(label)>1 and blf.dimensions(0,label)[0]>bw-8:
                            label = label[1:] if editing else label[:-1]
                        text(bx+4,by+8,label,11)
                    elif key == 'BAKE':
                        # Oven silhouette fitted to the actual button width.
                        ink = (.94,.76,.35,1)
                        cx, cy = bx+bw/2, by+14
                        scale = min(1.0, (bw-4)/18)
                        def oven_rect(x,y,w,h,color):
                            rect(cx+x*scale,cy+y*scale,w*scale,h*scale,color)
                        oven_rect(-9,-7,18,16,ink)
                        oven_rect(-8,3,16,1,tint)
                        oven_rect(-6,-5,12,6,tint)
                        oven_rect(-6,1.8,12,1,tint)
                        oven_rect(-7,-8.5,2,1.5,ink)
                        oven_rect(5,-8.5,2,1.5,ink)
                        for dx in (-5,-1,3):
                            oven_rect(dx,5.2,2,2,tint)
                        # Reflections on the oven glass, drawn as two slanted quads.
                        for dx in (-3,1):
                            pts = [(cx+(dx+u)*scale,cy+v*scale)
                                   for u,v in ((0,-4),(1.2,-4),(3.2,-1),(2,-1))]
                            polygon(pts,ink)
                    elif key == 'TEXT_TILES':
                        # High-contrast bullets and bars, centered at every width.
                        ink = (.93,.94,.96,1)
                        icon_w = min(18, bw-4)
                        ix = bx+(bw-icon_w)/2
                        for yy in (by+18, by+13, by+8):
                            rect(ix, yy, 2.4, 2.4, ink)
                            rect(ix+4.5, yy, icon_w-4.5, 2.4, ink)
                    elif key == 'SHADER':
                        # Material/Shader Editor sphere glyph, matching the native editor icon.
                        from math import sin, cos, pi
                        ink = (.90,.92,.95,1)
                        def disc(cx,cy,r,color):
                            pts = [(cx,cy)] + [(cx+r*cos(2*pi*i/32),cy+r*sin(2*pi*i/32)) for i in range(33)]
                            polygon(pts,color)
                        cx,cy = bx+bw/2,by+14
                        scale = min(1.0,(bw-4)/18)
                        disc(cx,cy,9*scale,ink)
                        disc(cx,cy,7.7*scale,tint)
                        disc(cx-3*scale,cy+3*scale,1.9*scale,ink)
                        disc(cx-0.4*scale,cy+4.5*scale,0.9*scale,ink)
                    else:
                        text(bx+max(2,(bw-blf.dimensions(0,label)[0])/2),by+8,label,size)
                    self.preview_size_bounds[key]=(bx,by,end_x,by+28)
                    end_x=bx-2
                header_space=max(0,end_x-left-12)
            blf.size(0,14)
            if blf.dimensions(0,title)[0] > header_space: title = f'Materials | Drag | {count}'
            if blf.dimensions(0,title)[0] > header_space: title = f'Materials ({count})'
            if blf.dimensions(0,title)[0] > header_space: title = str(count)
            while title and blf.dimensions(0,title)[0] > header_space: title = title[:-1]
            text(left+10,header_top-22,title,14)
            # Close button shares the exact bounds used by the mouse handler.
            widget(left+width-31,header_top-30,29,28,(.29,.19,.19,1))
            text(left+width-22,header_top-22,'×',18)
            widget(left+width-63,header_top-30,29,28,(.29,.29,.29,1))
            text(left+width-54,header_top-22,'+' if self.minimized else '−',18)
            if self.minimized: return
            # Reserve the same content inset at the bottom as on both sides.
            bottom += bottom_inset
            height -= bottom_inset
            if prop_height:
                py = bottom
                widget(left+4,py+3,width-8,prop_height-6,(.18,.18,.18,1))
                keys = _material_custom_keys(active)
                self.custom_panel = (left,py,left+width,py+prop_height)
                title = 'Custom Properties' + (f' ({len(keys)})' if active else '')
                widget(content_left,py+prop_height-25,content_width,21,(.24,.24,.24,1))
                text(content_left+4,py+prop_height-19,title+'  |  Edit / Add / Remove',12)
                if active: self.custom_button = (content_left,py+prop_height-25,content_right,py+prop_height-4)
                if prop_height > 28:
                    offset = getattr(self,'custom_offset',0)
                    sig = active.as_pointer() if active else None
                    if sig != getattr(self,'custom_material',None): offset=0
                    self.custom_material = sig
                    n = max(1,(prop_height-29)//17)
                    offset = max(0,min(offset,max(0,len(keys)-n)))
                    self.custom_offset = offset
                    for i,k in enumerate(keys[offset:offset+n]):
                        y = py+prop_height-48-i*20
                        value = str(active[k])
                        label = k+'  :  '+value[:120]
                        blf.size(0,12)
                        while len(label)>1 and blf.dimensions(0,label)[0]>content_width-8: label=label[:-1]
                        text(content_left+4,y+5,label,12)
                    if not keys: text(content_left+4,py+prop_height-43,'No custom properties' if active else 'Select a material',12)
                bottom += prop_height
                height -= prop_height
            if slot_height:
                sy = bottom
                ob = _slot_object(bpy.context)
                self.live_slot_object = ob.as_pointer() if ob else None
                self.live_slot_panel = (left,sy,left+width,sy+slot_height)
                widget(left+4,sy+3,width-8,slot_height-6,(.18,.18,.18,1))
                def slot_button(key,x,y,bw,label,on=False,enabled=True):
                    widget(x,y,bw,21,(.23,.40,.66,1) if on else ((.36,.19,.21,1) if key=='CLEAR' else (.29,.29,.29,1)) if enabled else (.19,.19,.19,1))
                    blf.size(0,12)
                    while len(label)>1 and blf.dimensions(0,label)[0]>bw-8: label=label[:-1]
                    text(x+4,y+6,label,12)
                    if enabled: self.live_slot_bounds[key]=(x,y,x+bw,y+21)
                count = len(ob.material_slots) if ob else 0
                title = 'Material Slots' + (f' | {ob.name} ({count})' if ob else ' | Select an object')
                blf.size(0,12)
                while len(title)>1 and blf.dimensions(0,title)[0]>content_width-90: title=title[:-1]
                text(content_left+1,sy+slot_height-17,title,12)
                if ob and ob.active_material and ob.active_material.is_editable:
                    slot_button('RENAME',content_right-72,sy+slot_height-23,72,'Rename')
                nrows = max(1,(slot_height-53)//24)
                offset = getattr(self,'live_slot_offset',0)
                idx = ob.active_material_index if ob else 0
                signature = (self.live_slot_object,idx)
                if signature != getattr(self,'live_slot_signature',None):
                    offset = max(0,min(idx,idx-nrows+1 if idx>=nrows else 0))
                    self.live_slot_signature = signature
                offset = max(0,min(offset,max(0,count-nrows)))
                self.live_slot_offset = offset
                for i in range(offset,min(count,offset+nrows)):
                    sm = ob.material_slots[i].material
                    label = f'{i+1}. ' + (sm.name if sm else 'Empty Slot')
                    if sm and sm == active: label += '  *'
                    slot_button(('ROW',i),content_left,sy+slot_height-43-(i-offset)*24,content_width-(24 if count>nrows else 0),label,on=i==idx)
                if not count: text(content_left+1,sy+35,'No material slots',12)
                if count>nrows:
                    slot_button('UP',content_right-20,sy+slot_height-43,20,'^',enabled=offset>0)
                    slot_button('DOWN',content_right-20,sy+slot_height-67,20,'v',enabled=offset+nrows<count)
                can_edit = bpy.ops.cme.edit_material_slot.poll()
                slot_button('ADD',content_left,sy+6,30,'+',enabled=can_edit)
                slot_button('REMOVE',content_left+34,sy+6,30,'-',enabled=can_edit and count>0)
                clear_w = min(110,max(70,(width-98)//3))
                slot_button('CLEAR',content_left+68,sy+6,clear_w,'Clear All Slots',enabled=can_edit and count>0)
                slot_button('ASSIGN',content_left+72+clear_w,sy+6,content_right-(content_left+72+clear_w),'Assign to Selected Slot',enabled=bpy.ops.cme.assign_grid_slot.poll())
                bottom += slot_height
                height -= slot_height
            if quick_height:
                qy = bottom
                widget(left+4,qy+3,width-8,quick_height-6,(.18,.18,.18,1))
                def fit_label(label, space):
                    blf.size(0,13)
                    if len(label) <= 1 or blf.dimensions(0,label)[0] <= space:
                        return label
                    lo, hi = 1, len(label)-1
                    while lo < hi:
                        mid = (lo+hi+1)//2
                        if blf.dimensions(0,label[:mid])[0] <= space: lo = mid
                        else: hi = mid-1
                    return label[:lo]
                def quick_button(key, x, y, bw, label, tint=(.29,.29,.29,1), enabled=True):
                    if bw < 5: return
                    channel_label = key.startswith('VALUE:') or key in {'AO_IMAGE_LABEL','ORM_IMAGE_LABEL','VERTEX_BLEND_LABEL'}
                    # Keep channel identity visible even for unsupported shader trees.
                    # Disabled controls remain non-interactive and use muted text.
                    fill = tint if enabled or channel_label else (.18,.18,.18,1)
                    if channel_label and not enabled:
                        fill = tuple(v*.80 for v in tint[:3]) + (1,)
                    widget(x,y,bw,21,fill)
                    if channel_label:
                        rounded(x+1,y+2,4,17,tuple(min(1,v*1.65) for v in tint[:3])+(1,),2)
                    has_icon = key in {'SURFACE_SETTINGS','VERTEX_PREVIEW','BACKFACE_CULLING','FACE_ORIENTATION','OVERRIDE'} and bw>=30
                    offset = 23 if has_icon else 7 if channel_label else 5
                    if has_icon: action_icon(key,x+5,y+4,13,enabled)
                    text(x+offset,y+5,fit_label(label,bw-offset-5),13, (.97,.98,1,1) if enabled else (.76,.80,.85,1))
                    if enabled: self.quick_bounds[key]=(x,y,x+bw,y+21)
                if active:
                    editable = bool(active.is_editable)
                    targets = set(selected(self.scene) or [active])
                    pinned = {slot.material for slot in self.scene.cme_pinned if slot.material}
                    quick_shift = quick_height - 276
                    node = principled(active)
                    surface_groups = _surface_groups(active)
                    group_button_width = min(210, max(100, width//2)) if surface_groups else 0
                    text(content_left+1,qy+257+quick_shift,fit_label('QUICK EDIT  ·  '+active.name,content_width-8-group_button_width),12)
                    if group_button_width:
                        quick_button('GROUP_INPUTS',content_right-group_button_width,qy+252+quick_shift,group_button_width,'Custom Shader Parameters',tint=(.25,.36,.52,1),enabled=editable)
                    sock = _editable_channel_socket(active, 'Base Color') if node else None
                    half = (content_width-4)//2
                    channel_tints = {'Base Color':(.32,.33,.36,1), 'Normal':(.20,.33,.56,1), 'Roughness':(.43,.34,.17,1), 'Metallic':(.32,.36,.45,1), 'Alpha':(.35,.25,.49,1), 'Emission Color':(.48,.27,.15,1), 'Ambient Occlusion':(.39,.30,.17,1), 'ORM Packed':(.20,.40,.30,1), 'Displacement':(.25,.39,.43,1), 'Subsurface Weight':(.47,.25,.34,1)}
                    def swatch(key, x, label, value, enabled):
                        swatch_tint = (.22,.22,.22,1) if key=='VIEWPORT' else channel_tints.get('Base Color', (.29,.29,.29,1))
                        quick_button(key,x,qy+224+quick_shift,content_right-x if key=='COLOR' else half,label,tint=swatch_tint,enabled=enabled)
                        if value is not None and half>=85:
                            rgb=tuple(max(0.,min(1.,float(v)))**(1/2.2) for v in value[:3])
                            rect((content_right if key=='COLOR' else x+half)-29,qy+227+quick_shift,25,15,(*rgb,1))
                    swatch('VIEWPORT',content_left,'Viewport Color',active.diffuse_color,editable)
                    groups = surface_groups
                    group_channels = {}
                    for group in groups:
                        for inp in _group_inputs(group):
                            group_channels.setdefault(_group_channel(inp), []).append(inp)
                    tint_node = _texture_adjust_node(sock, 'Base Color')
                    if group_channels.get('Base Color'):
                        colors = [inp for inp in group_channels['Base Color'] if inp.type == 'RGBA' and not inp.is_linked and not getattr(inp,'hide_value',False)]
                        swatch('COLOR',content_left+4+half,'Base Color · Group',colors[0].default_value if colors else None,editable)
                    else:
                        swatch('COLOR',content_left+4+half,'Base Color' if sock and not sock.is_linked else 'Diffuse Tint' if sock else 'No BSDF',sock.default_value if sock and not sock.is_linked else tint_node.inputs[2].default_value if tint_node else (1,1,1,1) if sock else None,editable and sock is not None)
                    expanded = quick_shift >= 72
                    row_shift = 72 if expanded else 24
                    channels = [(channel, offset + row_shift) for channel, offset in [('Base Color',198),('Normal',174),('Roughness',150),('Metallic',126),('Alpha',102),('Emission Color',78)]]
                    if expanded:
                        channels += [('Displacement',54),('Subsurface Weight',30)]
                    for channel,offset in channels:
                        y = qy+offset
                        sock = _editable_channel_socket(active, channel) if node else None
                        is_orm = bool(sock and channel in {'Roughness','Metallic'} and _socket_uses_managed_texture(sock, 'ORM'))
                        images = _channel_images(sock) if sock and sock.is_linked and not is_orm else []
                        avail = content_width
                        value_w = min(176,max(88,avail//3))
                        open_w = 42 if avail>=185 else 27
                        remove_w = 22
                        label_w = avail-value_w-open_w-remove_w-12
                        label = 'Subsurface' if channel == 'Subsurface Weight' else channel
                        if channel == 'Normal' and sock and sock.is_linked:
                            normal_nodes = _normal_map_nodes(sock)
                            if len(normal_nodes) == 1 and hasattr(normal_nodes[0], 'convention'):
                                label += ' DX' if normal_nodes[0].convention == 'DIRECTX' else ' GL'
                        if sock and not sock.is_linked and channel in {'Roughness','Metallic','Alpha','Subsurface Weight'}: label += f' {sock.default_value:.3f}'
                        if sock and sock.is_linked and channel in {'Roughness','Metallic'}:
                            adj = _texture_adjust_node(sock, channel)
                            if adj:
                                label += f' ×{adj.inputs[1].default_value:.2f} {adj.inputs[2].default_value:+.2f}'
                            else:
                                label += ' · ORM Adjust' if is_orm else ' · Adjust'
                        if sock and sock.is_linked and channel == 'Subsurface Weight':
                            source = sock.links[0].from_node
                            if source.get('cme_sss_factor'): label += f' {source.inputs[1].default_value:.2f}'
                        if sock and sock.is_linked and channel == 'Displacement':
                            source = sock.links[0].from_node
                            if source.type == 'DISPLACEMENT' and not source.inputs['Scale'].is_linked: label += f' {source.inputs["Scale"].default_value:.3f}'
                        if channel == 'Alpha' and sock and sock.is_linked:
                            source = sock.links[0].from_node
                            if source.get('cme_alpha_factor'): label += f' {source.inputs[1].default_value:.2f}'
                        if channel == 'Emission Color':
                            strength = node.inputs.get('Emission Strength') if node else None
                            label = 'Emission' + (f' {strength.default_value:.2f}' if strength and not strength.is_linked else '')
                        if group_channels.get(channel):
                            label = channel if channel != 'Emission Color' else 'Emission'
                        quick_button('VALUE:'+channel,content_left,y,value_w,label,tint=channel_tints.get(channel, (.29,.29,.29,1)),enabled=editable and sock is not None)
                        if groups and channel != 'Displacement' and (group_channels.get(channel) or not node):
                            matches = group_channels.get(channel, ())
                            if matches:
                                quick_button('VALUE:'+channel,content_left,y,value_w,label,tint=channel_tints.get(channel, (.29,.29,.29,1)),enabled=editable)
                                quick_button('VALUE:'+channel,content_left+4+value_w,y,label_w+open_w+remove_w+8, ' / '.join(inp.name for inp in matches),enabled=editable)
                                # One bound per key: cover both label and input area.
                                if editable: self.quick_bounds['VALUE:'+channel]=(content_left,y,content_left+4+value_w+label_w+open_w+remove_w+8,y+21)
                            else:
                                quick_button('UNAVAILABLE:'+channel,content_left+4+value_w,y,content_right-(content_left+4+value_w),'Not exposed',enabled=False)
                            continue
                        image_label = 'ORM Packed · use channel label to adjust' if is_orm else images[0].image.name if len(images)==1 and images[0].image else 'Choose Image' if not sock or not sock.is_linked or len(images)==1 else 'Linked textures'
                        quick_button('IMAGE:'+channel,content_left+4+value_w,y,label_w,image_label,enabled=editable and sock is not None and not is_orm and (not sock.is_linked or len(images)==1))
                        quick_button('OPEN:'+channel,content_left+8+value_w+label_w,y,open_w,'Open',enabled=editable and sock is not None and not is_orm and (not sock.is_linked or len(images)==1))
                        quick_button('REMOVE:'+channel,content_left+12+value_w+label_w+open_w,y,remove_w,'X',enabled=editable and bool(sock and sock.is_linked))
                    ao_tex = _ao_tex_node(active)
                    avail = content_width
                    value_w = min(176,max(88,avail//3))
                    settings_w = 82; open_w = 42 if avail>=185 else 27; remove_w = 22
                    image_w = avail-value_w-settings_w-open_w-remove_w-16
                    if image_w < 24:
                        settings_w = 62
                        image_w = avail-value_w-settings_w-open_w-remove_w-16
                    x = content_left; y=qy+54+row_shift
                    quick_button('AO_IMAGE_LABEL',x,y,value_w,'Ambient Occlusion',tint=channel_tints['Ambient Occlusion'],enabled=editable and node is not None)
                    x += value_w+4
                    quick_button('AO_IMAGE',x,y,image_w,ao_tex.image.name if ao_tex and ao_tex.image else 'Choose Image',enabled=editable and node is not None)
                    x += image_w+4
                    quick_button('AO_OPEN',x,y,open_w,'Open',enabled=editable and node is not None)
                    x += open_w+4
                    ao_mix = _ao_mix_node(active) if ao_tex else None
                    ao_label = f'AO {ao_mix.inputs[0].default_value:.2f}' if ao_mix and ao_mix.type == 'MIX_RGB' else 'AO Factor'
                    quick_button('AO_SETTINGS',x,y,settings_w,ao_label,enabled=editable and ao_tex is not None)
                    x += settings_w+4
                    quick_button('AO_REMOVE',x,y,remove_w,'X',enabled=editable and ao_tex is not None)

                    tex = _orm_node(active)
                    # Dedicated packed-texture row, aligned with the four shader rows.
                    # Leave the bottom-right resize handle clear of all hit targets.
                    avail = content_width
                    value_w = min(176,max(88,avail//3))
                    settings_w = 82; open_w = 42 if avail>=185 else 27; remove_w = 22
                    image_w = avail-value_w-settings_w-open_w-remove_w-16
                    if image_w < 24:
                        settings_w = 62
                        image_w = avail-value_w-settings_w-open_w-remove_w-16
                    x = content_left; y=qy+30+row_shift
                    quick_button('ORM_IMAGE_LABEL',x,y,value_w,'ORM Packed',tint=channel_tints['ORM Packed'],enabled=editable and node is not None)
                    x += value_w+4
                    quick_button('ORM_IMAGE',x,y,image_w,tex.image.name if tex and tex.image else 'Choose Image',enabled=editable and node is not None)
                    x += image_w+4
                    quick_button('ORM_OPEN',x,y,open_w,'Open',enabled=editable and node is not None)
                    x += open_w+4
                    mix = _orm_role(active,'ao') if tex else None
                    settings_label = f'AO {mix.inputs[0].default_value:.2f} / RGB' if mix and mix.type == 'MIX_RGB' else 'RGB / Metal'
                    quick_button('ORM_SETTINGS',x,y,settings_w,settings_label,enabled=editable and tex is not None)
                    x += settings_w+4
                    quick_button('ORM_REMOVE',x,y,remove_w,'X',enabled=editable and tex is not None)
                    y = qy+6+row_shift
                    quick_button('VERTEX_BLEND_LABEL',content_left,y,value_w,'Vert Paint RGBA',tint=(.25,.22,.35,1),enabled=editable)
                    x = content_left+value_w+4
                    quick_button('VERTEX_BLEND',x,y,content_right-x,'Edit Blend' if active.get('cme_vertex_blend_mode') else 'Configure Blend',enabled=editable)
                    from . import bake_ao
                    target = _grid_target_viewport(self)
                    view = target[2] if target else None
                    preview_on = bake_ao.preview_active(view)
                    buttons = [('SURFACE_SETTINGS','Material Settings','Settings',False,editable),
                               ('OVERRIDE','Material Override','Override',bool(bpy.context.view_layer.material_override),True),
                               ('VERTEX_PREVIEW','Vertex Color','VC',preview_on,view is not None),
                               ('BACKFACE_CULLING','Backface Culling','Cull',bool(view.spaces.active.shading.show_backface_culling) if view else False,view is not None),
                               ('FACE_ORIENTATION','Face Orientation','Faces',bool(view.spaces.active.overlay.show_face_orientation and view.spaces.active.overlay.show_overlays) if view else False,view is not None)]
                    bw = max(1,(content_width-16)//5)
                    for i,(key,label,short,on,enabled) in enumerate(buttons):
                        status = ': Wait' if key in getattr(self, '_pending_viewport_actions', {}) else '' if i==0 else (': On' if on else ': Off')
                        quick_button(key,content_left+i*(bw+4),qy+6,content_right-(content_left+i*(bw+4)) if i==4 else bw,fit_label((label if bw>=180 else short)+status,bw-28),tint=(.29,.34,.43,1) if i==0 else (.23,.40,.66,1) if on else (.29,.29,.29,1),enabled=enabled)
                else:
                    text(content_left+1,qy+43,fit_label('Select a material to edit its color and texture',content_width-8),12)
                bottom += quick_height
                height -= quick_height
            # Single action row: page status, remove all, pin, delete, assign.
            # Keep mouse hit rectangles identical to the painted buttons.
            status_w = min(100, max(40, width//6))
            bx = content_left + status_w
            end = content_right
            gap = 4
            actions = [('DUPLICATE','Duplicate',(.24,.36,.48,1),bool(active))]
            if object_controls: actions.append(('REMOVE_ALL','Clear All Slots',(.36,.19,.21,1),True))
            targets = set(selected(self.scene) or ([active] if active else []))
            pinned_now = {slot.material for slot in self.scene.cme_pinned if slot.material}
            actions += [('PIN','Unpin' if targets and targets <= pinned_now else 'Pin',(.28,.25,.19,1),bool(active and active.is_editable)),
                        ('HIDE_GRID','Hide Slot',(.29,.32,.40,1),bool(targets)),
                        ('HIDE_ALL_GRID','Hide All',(.23,.24,.31,1),True),
                        ('DELETE','Delete',(.43,.19,.21,1),object_controls and any(deletable(m) for m in targets))]
            # Swap creation and visibility button positions, retaining their original actions.
            order = {'HIDE_GRID': 0, 'ADD_SLOT': 1, 'HIDE_ALL_GRID': 2, 'REMOVE_ALL': 3, 'PIN': 4, 'NEW': 5, 'DUPLICATE': 6, 'DELETE': 7, 'ASSIGN': 8}
            actions.sort(key=lambda item: order[item[0]])
            available = max(0,end-bx-gap*(len(actions)-1))
            weights = [2 if key=='REMOVE_ALL' else 1 for key,_,_,_ in actions]
            total_weight = sum(weights)
            for i,(key,label,tint,enabled) in enumerate(actions):
                bw = end-bx if i==len(actions)-1 else available*weights[i]//total_weight
                if bw > 5:
                    bounds=(bx,bottom+2,bx+bw,bottom+23)
                    tint = (.24,.24,.24,1) if key not in {'DELETE','ASSIGN','REMOVE_ALL','ADD_SLOT'} else (.23,.40,.66,1) if key=='ASSIGN' else (.18,.38,.24,1) if key=='ADD_SLOT' else (.36,.19,.21,1)
                    widget(bx,bottom+2,bw,21,tint if enabled else (.19,.19,.19,1))
                    blf.size(0,12)
                    if key=='REMOVE_ALL' and blf.dimensions(0,label)[0]>bw-6: label='Clear Slots'
                    if key=='NEW' and blf.dimensions(0,label)[0]>bw-6: label='New'
                    if blf.dimensions(0,label)[0]>bw-6: label={'NEW':'+','ADD_SLOT':'Slot','DUPLICATE':'Copy','REMOVE_ALL':'Clear','PIN':'Pin','DELETE':'Del','HIDE_GRID':'Hide','HIDE_ALL_GRID':'Hide All','ASSIGN':'Apply'}.get(key,label)
                    icon_space = 18 if key!='REMOVE_ALL' and bw>=30 else 0
                    if key=='NEW': label='New'
                    while len(label)>1 and blf.dimensions(0,label)[0]>bw-6-icon_space: label=label[:-1]
                    if blf.dimensions(0,label)[0]>bw-6-icon_space: label=''
                    start = bx+max(2,(bw-blf.dimensions(0,label)[0]-icon_space)/2)
                    if icon_space: action_icon(key,start,bottom+5,14,enabled)
                    text(start+icon_space,bottom+8,label,12)
                    if enabled:
                        if key=='ADD_SLOT': self.tool_bounds[key]=bounds
                        elif key=='ASSIGN': self.assign_bounds=bounds
                        elif key in {'REMOVE_ALL','NEW','DUPLICATE','HIDE_ALL_GRID'}: self.face_bounds[key]=bounds
                        else: self.quick_bounds[key]=bounds
                bx += bw+gap
            # Mirrored grips at the actual outer bottom corners.
            grip_left, grip_y, grip_x, _ = self.bounds
            if not self.detached:
                rounded(grip_x-24,grip_y+2,22,22,(.24,.24,.24,1),6)
                text(grip_x-19,grip_y+5,'↘',16)
                rounded(grip_left+2,grip_y+2,22,22,(.24,.24,.24,1),6)
                text(grip_left+7,grip_y+5,'↙',16)
            status=f'{page+1}/{max(1,(len(mats)+self.capacity-1)//self.capacity)} · {len(selected(self.scene))} sel.'
            blf.size(0,12)
            while len(status)>1 and blf.dimensions(0,status)[0]>status_w-4: status=status[:-1]
            text(content_left,bottom+8,status,12)
            if edit_faces:
                # Dedicated row above the regular footer; avoids cramped labels
                # even if the palette contains only one material.
                half = (content_width-4)//2
                for i,(key,label) in enumerate((('SELECT','Select Faces'),('DESELECT','Deselect Faces'))):
                    bx = content_left+i*(half+4); by = bottom+26
                    face_w = content_right-bx if i==1 else half
                    self.face_bounds[key] = (bx,by,bx+face_w,by+22)
                    widget(bx,by,face_w,22,(.29,.29,.29,1))
                    blf.size(0,12)
                    if blf.dimensions(0,label)[0] > half-6: label = 'Select' if i == 0 else 'Deselect'
                    text(bx+max(2,(half-blf.dimensions(0,label)[0])/2),by+6,label,12)
            tools_y = bottom + extra_footer
            labels = [('ALL','All'),('AUTO_SELECT_USERS','Auto Select Users' if width >= 820 else 'Auto Users'),('SELECTED','Selected'),('OBJECT_SLOTS','Object Slots' if width >= 820 else 'Slots'),('FAVORITES','Favorites')]
            if not self.detached: labels.append(('PICK','Pick'))
            favorites = {slot.material for slot in self.scene.cme_favorites if slot.material}
            starred = material(self.scene) in favorites
            labels.append(('STAR','Unstar' if starred else 'Star'))
            if not self.detached: labels.append(('DETACH','Window'))
            prefs = cme_prefs()
            tw = (content_width+2)//len(labels)
            for i,(key,label) in enumerate(labels):
                bx=content_left+i*tw
                cell_w=content_right-bx if i==len(labels)-1 else tw-2
                self.tool_bounds[key]=(bx,tools_y,bx+cell_w,tools_y+22)
                on = key == self.scene.cme_filter or (key=='PICK' and self.eyedropper) or (key=='OVERRIDE' and bool(bpy.context.view_layer.material_override)) or (key=='STAR' and starred) or (key=='AUTO_SELECT_USERS' and self.scene.cme_auto_select_users)
                widget(bx,tools_y,cell_w,22,(.23,.40,.66,1) if on else (.29,.29,.29,1))
                toolbar_label(key,bx,tools_y,cell_w,label)
            extra = [('NEW','New Material'), ('ASSIGN','Assign to Selected'), ('ADD_SLOT','New Slot'), ('ASSIGN_SLOT','Assign to Slot'), ('SELECT_USERS','Select Users')]
            row_gap = 4
            row_available = content_width-row_gap*(len(extra)-1)
            extra_tints = {'ASSIGN':(.23,.40,.66,1), 'NEW':(.18,.38,.24,1), 'OVERRIDE':(.20,.30,.56,1), 'ASSIGN_SLOT':(.28,.25,.20,1), 'ADD_SLOT':(.18,.38,.24,1), 'SYNC':(.28,.24,.44,1), 'SELECT_USERS':(.22,.38,.48,1)}
            for i,(key,label) in enumerate(extra):
                bx=content_left+i*row_gap+row_available*i//len(extra); by=tools_y-26
                cell_w=row_available*(i+1)//len(extra)-row_available*i//len(extra)
                enabled = (bpy.ops.cme.edit_material_slot.poll() if key == 'ADD_SLOT' else bpy.ops.cme.assign_grid_slot.poll() if key == 'ASSIGN_SLOT' else bool(material(self.scene) and bpy.context.mode == 'OBJECT') if key == 'SELECT_USERS' else True)
                if enabled:
                    if key == 'NEW': self.face_bounds[key]=(bx,by,bx+cell_w,by+22)
                    elif key == 'ASSIGN': self.assign_bounds=(bx,by,bx+cell_w,by+22)
                    else: self.tool_bounds[key]=(bx,by,bx+cell_w,by+22)
                on = key=='OVERRIDE' and bool(bpy.context.view_layer.material_override)
                tint = (.50,.27,.68,1) if on else extra_tints.get(key, (.29,.29,.29,1))
                widget(bx,by,cell_w,22,tint if enabled else (.19,.19,.19,1))
                toolbar_label(key,bx,by,cell_w,label,enabled)
            if self.eyedropper or self.drop_drag:
                text(left+8,header_top-47,'Click viewport to pick' if self.eyedropper else 'Drop on a viewport object',12)
            pinned = {slot.material for slot in self.scene.cme_pinned if slot.material}
            sel=set(selected(self.scene))
            keys = {(m.name, m.as_pointer()) for m in visible}
            live_pointers = {k[1] for k in keys} | {k[1] for k in self.cache}
            for ptr in list(self.requested):
                if ptr not in live_pointers: self.requested.pop(ptr, None)
            # Keep recently viewed pages, with a strict memory bound.
            limit = max(24, min(144, self.capacity * 2))
            for k in list(self.cache):
                if len(self.cache) <= limit: break
                if k not in keys: self.cache.pop(k, None)
            for k in list(self.retry):
                if k not in keys: self.retry.pop(k, None)
            for k in list(self.preview_signatures):
                if k not in keys and k not in self.cache: self.preview_signatures.pop(k,None)
            for k in list(self.fallback):
                if k not in keys: self.fallback.pop(k, None)
            for k in list(self.native_stamps):
                if k not in keys and k not in self.cache: self.native_stamps.pop(k,None)
            for k in list(self.dirty_previews):
                if k not in keys and k not in self.cache:
                    self.dirty_previews.pop(k,None)
                    self.manual_previews.discard(k)
            now = monotonic()
            uploads = 0
            upload_deadline = monotonic() + 0.012
            probes = 0
            fallback_uploads = 0
            idle = now-self.last_input >= .12
            check_changes = idle and now-self.last_preview_check >= 1.0
            if check_changes: self.last_preview_check = now
            draw_order = [] if names_only else sorted(enumerate(visible), key=lambda item: ((item[1].name,item[1].as_pointer()) not in self.dirty_previews, item[1]!=active, item[1].name!=self.hover_name, item[0]))
            # Empty slots are visual placeholders, never material datablocks or hit targets.
            # Reuse a single procedural sphere and GPU batch texture per open editor.
            empty_texture = None
            if not names_only and len(visible) < self.capacity:
                try:
                    empty_texture = self.shaders.get('empty_slot_texture')
                    if empty_texture is None:
                        pixels = _fallback_sphere((.30,.30,.30), size=96)
                        # Fade only empty placeholders toward the dark preview background.
                        for k in range(0, len(pixels), 4):
                            for c in range(3):
                                pixels[k+c] = _SLOT_BG[c] + max(0.0, pixels[k+c] - _SLOT_BG[c]) * .70
                        buf = gpu.types.Buffer('FLOAT', len(pixels), pixels)
                        empty_texture = gpu.types.GPUTexture((96,96), format='RGBA16F', data=buf)
                        self.shaders['empty_slot_texture'] = empty_texture
                except (RuntimeError, ValueError, TypeError, AttributeError):
                    pass
            for i in range(len(visible), self.capacity):
                x = grid_left+(i%cols)*tile
                y = header_top-32-(i//cols+1)*row_height
                widget(x+3,y+3,tile-6,row_height-6,(*_SLOT_BG,1))
                if empty_texture is not None:
                    side = tile-32
                    a,b = x+(tile-side)/2,y+24
                    sh = self.shaders['image']
                    batch = image_batch(a,b,side,side)
                    gpu.state.blend_set('NONE')
                    sh.bind(); sh.uniform_sampler('image',empty_texture); batch.draw(sh)
                text(x+8,y+8,'Empty',12,(.58,.58,.58,1))
            if names_only:
                for i, mat in enumerate(visible):
                    x = grid_left+(i%cols)*tile
                    y = header_top-32-(i//cols+1)*row_height
                    widget(x+2,y+2,tile-4,row_height-4,(.23,.40,.66,1) if mat in sel or mat == active else (*_SLOT_BG,1))
                    label = ('*  ' if mat in favorites else '') + mat.name
                    if mat in pinned: pin_icon(x+5,y+5,14)
                    label_offset = 23 if mat in pinned else 8
                    blf.size(0,13)
                    label = fit_text(label, tile-label_offset-8)
                    text(x+label_offset,y+9,label,13)
                    self.hit.append((x,y,x+tile,y+row_height,mat.name))
                draw_order = []
            for i,mat in draw_order:
                x=grid_left+(i%cols)*tile; y=header_top-32-(i//cols+1)*tile
                rounded(x+3,y+3,tile-6,tile-6,(.32,.57,.95,1) if mat in sel else (.30,.30,.30,1),9)
                rounded(x+5,y+5,tile-10,tile-10,(*_SLOT_BG,1),7)
                if mat in sel: rounded(x+5,y+5,tile-10,19,(.23,.40,.66,1),5)
                key = (mat.name, mat.as_pointer())
                tex=self.cache.get(key)
                identity = _preview_identity(mat)
                if key not in self.preview_signatures or (check_changes and not _complex_preview(mat)):
                    sig = _preview_signature(mat)
                    previous = self.preview_signatures.get(key)
                    self.preview_signatures[key] = sig
                    if previous is not None and previous != sig:
                        _forget_preview(identity)
                        _mark_grid_preview_dirty(self, mat, key, now)
                dirty = self.dirty_previews.get(key)
                if dirty:
                    baseline, ready, deadline = dirty
                    if now < deadline or key in self.manual_previews:
                        self.pending = True
                    if now >= ready:
                        if (key in self.manual_previews or (_auto_native_previews(self.scene) and key[1] not in self.requested)) and now >= self.requested.get(key[1],0):
                            self.preview_queue.append(key)
                        # Compare content even when the native image size is unchanged.
                        if (key not in self.manual_previews and
                                (baseline is not None or key[1] in self.requested or not _auto_native_previews(self.scene)) and
                                now >= self.retry.get(key,(0,0))[0] and monotonic() < upload_deadline):
                            self.retry[key] = (now+.20,0)
                            data = _native_preview_data(mat)
                            if data is not None and data[0] != baseline:
                                stamp, pixels = data
                                pw, ph = stamp[:2]
                                try:
                                    buf = gpu.types.Buffer('FLOAT',len(pixels),_opaque_preview_pixels(pixels))
                                    texture = gpu.types.GPUTexture((pw,ph),format='RGBA16F',data=buf)
                                    tex = (texture,pw,ph)
                                    _forget_preview(identity)
                                    self.cache[key] = tex
                                    self.native_stamps[key] = stamp
                                    sig = self.preview_signatures[key]
                                    _store_preview(identity,sig,pw,ph,pixels)
                                    _store_gpu_preview(self.window_key,identity,sig,tex)
                                    self.dirty_previews.pop(key,None)
                                    self.retry.pop(key,None)
                                    self.fallback.pop(key,None)
                                    dirty = None
                                    uploads += 1
                                except (RuntimeError,ValueError,TypeError,AttributeError): pass
                            elif now >= deadline:
                                # Unchanged pixels may be a valid result; do not spam jobs.
                                # Release the priority queue, but still monitor this tile.
                                self.retry[key] = (now+.75,0)
                if tex is None and not dirty:
                    tex = _get_gpu_preview(self.window_key, identity, self.preview_signatures[key])
                    if tex is not None: self.cache[key] = tex
                if tex is None and not dirty and (idle or first_draw) and uploads < 8 and probes < 12 and monotonic() < upload_deadline and now >= self.retry.get(key, (0,0))[0] and not _native_render_busy():
                    probes += 1
                    attempts = self.retry.get(key,(0,0))[1] + 1
                    self.retry[key] = (now + min(0.65, 0.10 * attempts), attempts)
                    try:
                        sig = self.preview_signatures[key]
                        # Prefer the native ID image already supplied by Blender.
                        p = mat.preview
                        pw, ph = p.image_size if p is not None else (0,0)
                        pixels = None
                        if min(pw, ph) >= 16:
                            pixels = array('f', p.image_pixels_float)
                            if len(pixels) != pw*ph*4 or not any(pixels[3::4]):
                                pixels = None
                        if pixels is not None:
                            self.native_stamps[key] = (pw,ph,hashlib.blake2b(pixels.tobytes(),digest_size=16).digest())
                            _store_preview(identity, sig, pw, ph, pixels)
                        else:
                            stored = _get_preview(identity, sig)
                            if stored is not None:
                                pw, ph, pixels = stored
                            # Native generation is dispatched exclusively by the scheduler.
                        if pixels is not None:
                            uploads += 1
                            buf = gpu.types.Buffer('FLOAT', len(pixels), _opaque_preview_pixels(pixels))
                            tex = gpu.types.GPUTexture((pw,ph),format='RGBA16F',data=buf)
                            self.cache[key] = (tex,pw,ph)
                            tex = self.cache[key]
                            _store_gpu_preview(self.window_key, identity, sig, tex)
                            self.retry.pop(key, None)
                    except (RuntimeError,ValueError,TypeError,AttributeError): pass
                if not dirty and tex is not None and min(tex[1:]) < 96:
                    p = mat.preview
                    if p is not None and min(p.image_size) >= 96:
                        self.cache.pop(key,None)
                        _forget_preview(identity)
                        self.retry.pop(key,None)
                        self.pending = True
                    elif _auto_native_previews(self.scene) and key[1] not in self.requested:
                        self.preview_queue.append(key)
                        self.pending = True
                approximate = False
                live_values = _live_preview_values(mat) if dirty and (not self.scene.cme_delayed_preview or now >= dirty[1]) else None
                if live_values is not None:
                    entry = self.fallback.get(key)
                    if (entry is None or entry[3] != live_values) and fallback_uploads < 2 and (mat == active or mat.name == self.hover_name or monotonic() < upload_deadline):
                        try:
                            pixels = _live_sphere(live_values)
                            buf = gpu.types.Buffer('FLOAT',len(pixels),pixels)
                            small = gpu.types.GPUTexture((96,96),format='RGBA16F',data=buf)
                            entry = (now,(small,96,96),True,live_values)
                            self.fallback[key] = entry
                            fallback_uploads += 1
                        except (RuntimeError,ValueError,TypeError,AttributeError,ReferenceError): pass
                    if entry is not None and entry[3] == live_values:
                        tex = entry[1]
                        approximate = True
                if tex is None:
                    self.pending = True
                    if not dirty and _auto_native_previews(self.scene) and key[1] not in self.requested:
                        self.preview_queue.append(key)
                    entry = self.fallback.get(key)
                    if not (dirty and self.scene.cme_delayed_preview and now < dirty[1]) and not first_draw and fallback_uploads < 2 and monotonic() < upload_deadline and ((entry is None and idle) or (entry is not None and check_changes and now >= entry[0])):
                        fallback_uploads += 1
                        try:
                            # Never upscale tiny native icons as the main preview.
                            # Keep a sharp, clearly labeled approximation until
                            # Blender supplies a sufficiently large native image.
                            c = tuple(mat.diffuse_color)
                            node = principled(mat)
                            if node:
                                sock = node.inputs.get('Base Color')
                                if sock and not sock.is_linked: c = tuple(sock.default_value)
                            color = tuple(c[:3])
                            if entry is None or len(entry)<4 or entry[3]!=color:
                                pixels = _fallback_sphere(color)
                                buf = gpu.types.Buffer('FLOAT',len(pixels),pixels)
                                small = gpu.types.GPUTexture((192,192),format='RGBA16F',data=buf)
                                entry = (now+1.0,(small,192,192),True,color)
                            else:
                                entry = (now+1.0,*entry[1:])
                            if entry is not None: self.fallback[key] = entry
                        except (RuntimeError, ValueError, TypeError, AttributeError, ReferenceError):
                            pass
                    if entry is not None:
                        tex = entry[1]
                        approximate = entry[2]
                elif not dirty:
                    self.fallback.pop(key, None)
                if tex:
                    texture, pw, ph = tex
                    side = tile-32
                    rect(x+(tile-side)/2, y+24, side, side, (*_SLOT_BG,1))
                    scale = side / max(pw, ph)
                    q, r = pw*scale, ph*scale
                    a = x+(tile-q)/2
                    b = y+24+(side-r)/2
                    sh=self.shaders['image']
                    batch=image_batch(a,b,q,r)
                    gpu.state.blend_set('NONE')
                    sh.bind(); sh.uniform_sampler('image',texture); batch.draw(sh)
                    if dirty:
                        status = ('Live approx.' if approximate else
                                  'Paused' if _viewport_pending or now < _preview_pause_until else
                                  'Refresh needed' if (now >= deadline or
                                    (key[1] in self.requested and now >= self.requested[key[1]]) or
                                    (not _auto_native_previews(self.scene) and key not in self.manual_previews)) else
                                  'Queued' if key[1] not in self.requested else 'Updating...')
                        text(x+8,y+26,status,10)
                    elif approximate: text(x+8,y+26,'Approx.',10)
                else:
                    text(x+8,y+tile//2,'Preview pending',12)
                if mat in pinned:
                    rounded(x+5,y+tile-24,21,21,(.12,.12,.12,1),4)
                    pin_icon(x+8,y+tile-21,15)
                if mat in favorites: text(x+tile-18,y+tile-18,'*',15)
                name=mat.name
                blf.size(0,12)
                name = fit_text(name, tile-16)
                text(x+8,y+8,name,12)
                if mat == active: rect(x+5,y+4,tile-10,2,(.35,.67,1,1))
                self.hit.append((x,y,x+tile,y+tile,mat.name))
            if not names_only and self.hover_visible and self.hover_name and not self.drop_drag and not self.minimized:
                cx,cy = self.hover_cursor
                name = next((n for a,b,c,d,n in self.hit if a<=cx<=c and b<=cy<=d),None)
                mat = bpy.data.materials.get(name) if name == self.hover_name else None
                if mat and w >= 220 and h >= 250:
                    key = (mat.name,mat.as_pointer())
                    entry = self.fallback.get(key)
                    native = self.cache.get(key)
                    dirty_hover = key in self.dirty_previews
                    live_hover = dirty_hover and entry is not None and _live_preview_values(mat) == entry[3]
                    preview = entry[1] if live_hover else native or (entry[1] if entry else None)
                    nodes = mat.node_tree.nodes if mat.node_tree else ()
                    images = {n.image for n in nodes if n.type == 'TEX_IMAGE' and n.image}
                    shader = principled(mat)
                    stats = [f'Users: {mat.users}   Nodes: {len(nodes)}   Images: {len(images)}']
                    if images:
                        dims = max((tuple(im.size) for im in images),key=lambda d:d[0]*d[1])
                        stats.append(f'Largest image: {dims[0]} x {dims[1]}')
                    if shader:
                        for label in ('Roughness','Metallic','Alpha','Emission Strength'):
                            sock = shader.inputs.get(label)
                            if sock is not None: stats.append(label+': '+('Linked' if sock.is_linked else f'{sock.default_value:.3f}'))
                    stats.append('Fake User: '+('Yes' if mat.use_fake_user else 'No'))
                    bw = min(300,w-12); side = min(240,bw-16,max(64,h-64-17*len(stats)))
                    bh = side+52+17*len(stats)
                    gx = max(6,min(w-bw-6,cx+20 if cx+bw+20<w else cx-bw-20))
                    gy = max(6,min(h-bh-6,cy-bh-12))
                    rect(gx,gy,bw,bh,(.10,.10,.10,1))
                    rect(gx+1,gy+bh-27,bw-2,26,(.20,.20,.20,1))
                    label = mat.name
                    blf.size(0,13)
                    while len(label)>1 and blf.dimensions(0,label)[0]>bw-16: label=label[:-1]
                    text(gx+8,gy+bh-18,label,13)
                    py = gy+17*len(stats)+20
                    rect(gx+8,py,bw-16,side,(.05,.05,.05,1))
                    if preview:
                        texture,pw,ph = preview
                        scale=side/max(pw,ph); q,r=pw*scale,ph*scale
                        a,b=gx+(bw-q)/2,py+(side-r)/2
                        sh=self.shaders['image']
                        batch=image_batch(a,b,q,r)
                        gpu.state.blend_set('NONE'); sh.bind(); sh.uniform_sampler('image',texture); batch.draw(sh)
                    text(gx+8,py-13,('Live approximation' if live_hover else 'Updating native preview' if dirty_hover else 'Native preview' if native else 'Approximate preview' if preview else 'Preview pending'),10)
                    for i,line in enumerate(stats): text(gx+8,gy+5+17*(len(stats)-1-i),line,12)
            # Draw the dragged slot last, above the grid and the viewport.
            # Reuse the source texture; never request a preview for the ghost.
            if self.drop_drag and self.slot_press and self.drop_cursor:
                name = self.slot_press[0]
                mat = bpy.data.materials.get(name)
                if mat is not None:
                    cx, cy = self.drop_cursor
                    size = min(112, max(64, tile), w-8, h-8)
                    gx = max(4, min(w-size-4, cx+16 if cx+size+20 <= w else cx-size-16))
                    gy = max(4, min(h-size-4, cy-size-12 if cy-size-16 >= 0 else cy+16))
                    rect(gx,gy,size,size,(.23,.40,.66,1))
                    side = size-26
                    rect(gx+4,gy+22,size-8,side,(.05,.05,.05,1))
                    key = (mat.name, mat.as_pointer())
                    fallback = self.fallback.get(key)
                    preview = None if names_only else self.cache.get(key) or self.drop_texture or (fallback[1] if fallback else None)
                    if preview:
                        texture,pw,ph = preview
                        scale = min(size-8,side)/max(pw,ph)
                        q,r = pw*scale,ph*scale
                        a,b = gx+(size-q)/2,gy+22+(side-r)/2
                        sh = self.shaders['image']
                        batch = image_batch(a,b,q,r)
                        gpu.state.blend_set('NONE')
                        sh.bind(); sh.uniform_sampler('image',texture); batch.draw(sh)
                    else:
                        c = mat.diffuse_color
                        rect(gx+10,gy+28,size-20,max(1,side-12),(*c[:3],1))
                    blf.size(0,12)
                    label = name
                    while len(label)>1 and blf.dimensions(0,label)[0]>size-12: label=label[:-1]
                    text(gx+6,gy+7,label,12)
        finally:
            gpu.state.blend_set(previous_blend)
            gpu.state.depth_mask_set(previous_mask)
            gpu.state.depth_test_set(previous_depth)


class CME_MT_material_context(bpy.types.Menu):
    bl_idname = 'CME_MT_material_context'
    bl_label = 'Material Actions'

    def draw(self, context):
        layout = self.layout
        layout.operator_context = 'INVOKE_DEFAULT'
        scene = context.scene
        mat = material(scene)
        if mat is None:
            layout.label(text='No material selected')
            return
        count = len(selected(scene))
        layout.label(text=mat.name if count <= 1 else f'{count} materials selected', icon='MATERIAL')
        layout.separator()
        layout.operator('cme.material_options', text='Edit Material', icon='PREFERENCES')
        if count > 1:
            layout.operator('cme.batch_edit', text='Edit Selected Materials')
        layout.operator('cme.assign_material', text='Assign Active Material', icon='CHECKMARK')
        if context.mode == 'EDIT_MESH':
            layout.operator('cme.select_faces', text='Select Faces').deselect = False
            layout.operator('cme.select_faces', text='Deselect Faces').deselect = True
        elif context.mode == 'OBJECT':
            action(layout, 'SELECT_USERS', 'Select Users', 'RESTRICT_SELECT_OFF')
        layout.separator()
        layout.operator('cme.copy_properties')
        layout.operator('cme.paste_properties')
        layout.operator('cme.clean_slots')
        if context.area.type == 'VIEW_3D': layout.operator('cme.isolate_users')
        layout.operator('cme.override_material')
        prefs = cme_prefs()
        layout.separator()
        action(layout, 'DUPLICATE', 'Duplicate Active Material', 'DUPLICATE')
        draw_pin_control(layout, scene)
        action(layout, 'HIDE_GRID', 'Remove from Grid (Keep Materials)', 'HIDE_ON')
        action(layout, 'HIDE_ALL_GRID', 'Hide All from Grid', 'HIDE_ON')
        if len(scene.cme_hidden_grid): action(layout, 'RESTORE_GRID', 'Restore Hidden Materials', 'HIDE_OFF')
        favorite = any(slot.material == mat for slot in scene.cme_favorites)
        action(layout, 'FAVORITE', 'Remove from Favorites' if favorite else 'Add to Favorites', 'NONE')
        layout.operator('cme.refresh_previews', text='Refresh Previews', icon='FILE_REFRESH')
        if context.mode == 'OBJECT':
            layout.separator()
            action(layout, 'REMOVE', 'Remove from Selected Objects')
            layout.operator('cme.remove_all_materials', text='Clear All Slots from Selected Objects')
            layout.operator('cme.delete_material', text=f'Delete Selected Materials ({max(1,count)})', icon='TRASH')


_detached_windows = set()

def _open_shader_window(context, mat):
    """Duplicate the live editor without closing or repurposing the grid."""
    wm = context.window_manager
    before = {w.as_pointer() for w in wm.windows}
    with context.temp_override(window=context.window, area=context.area, region=context.region):
        if not bpy.ops.screen.area_dupli.poll():
            raise RuntimeError('This editor cannot be opened in a separate window')
        result = bpy.ops.screen.area_dupli('INVOKE_DEFAULT')
    if 'FINISHED' not in result:
        raise RuntimeError('Blender could not open the Shader Editor window')
    new = [w for w in wm.windows if w.as_pointer() not in before]
    if len(new) != 1:
        raise RuntimeError('New editor window is not available')
    win = new[0]
    area = next((a for a in win.screen.areas if a.type in {'VIEW_3D', 'NODE_EDITOR'}), None)
    if area is None:
        raise RuntimeError('New window has no supported editor')
    area.type = 'NODE_EDITOR'
    area.ui_type = 'ShaderNodeTree'
    space = area.spaces.active
    space.shader_type = 'OBJECT'
    space.show_region_ui = False
    space.show_region_toolbar = False
    tree = mat.node_tree if mat else None
    if tree is not None:
        space.pin = True
        space.node_tree = tree
        space.path.start(tree)
    else:
        space.pin = False
    area.tag_redraw()


def _open_uv_window(context):
    wm = context.window_manager
    before = {w.as_pointer() for w in wm.windows}
    with context.temp_override(window=context.window, area=context.area, region=context.region):
        if not bpy.ops.screen.area_dupli.poll():
            raise RuntimeError('Cannot duplicate this editor')
        result = bpy.ops.screen.area_dupli('INVOKE_DEFAULT')
    if 'FINISHED' not in result:
        raise RuntimeError('Could not open UV Editor window')
    new = [w for w in wm.windows if w.as_pointer() not in before]
    if len(new) != 1: raise RuntimeError('New UV window unavailable')
    area = next((a for a in new[0].screen.areas if a.type in {'VIEW_3D','NODE_EDITOR','IMAGE_EDITOR'}), None)
    if area is None: raise RuntimeError('No supported editor in new window')
    area.type = 'IMAGE_EDITOR'
    area.ui_type = 'UV'
    area.tag_redraw()


class CME_OT_open_shader_window(Operator):
    bl_idname = 'cme.open_shader_window'
    bl_label = 'Open Shader Editor Window'
    bl_description = 'Open a separate Shader Editor window for the current material'

    @classmethod
    def poll(cls, context):
        return bool(context.window and context.area and context.area.type in {'VIEW_3D', 'NODE_EDITOR'})

    def execute(self, context):
        ob = context.view_layer.objects.active
        mat = material(context.scene) or (ob.active_material if ob else None)
        try:
            _open_shader_window(context, mat)
        except (RuntimeError, ReferenceError, AttributeError, TypeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class CME_OT_open_uv_window(Operator):
    bl_idname = 'cme.open_uv_window'
    bl_label = 'Open UV Editor Window'
    bl_description = 'Open a separate UV Editor window without replacing the current editor'

    @classmethod
    def poll(cls, context):
        return bool(context.window and context.area and context.area.type in {'VIEW_3D', 'NODE_EDITOR', 'IMAGE_EDITOR'})

    def execute(self, context):
        try:
            _open_uv_window(context)
        except (RuntimeError, ReferenceError, AttributeError, TypeError, ValueError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


class CME_OT_detach(Operator):
    bl_idname = 'cme.detach_grid'
    bl_label = 'Open Independent Material Window'
    bl_description = 'Open the material grid in a separate Blender window'

    @classmethod
    def poll(cls, context):
        return bool(context.window and context.area and context.area.type in {'VIEW_3D','NODE_EDITOR'})

    def execute(self, context):
        wm = context.window_manager
        source_window, source_area = context.window, context.area
        before = {w.as_pointer() for w in wm.windows}
        _detached_windows.intersection_update(before)
        for key in list(_detached_viewports):
            if key not in before: _detached_viewports.pop(key, None)
        if _detached_windows:
            self.report({'INFO'}, 'An independent material window is already open')
            return {'CANCELLED'}
        try:
            region = next((r for r in source_area.regions if r.type == 'WINDOW'), None)
            if region is None:
                raise RuntimeError('No editor window region available')
            with context.temp_override(window=source_window, area=source_area, region=region):
                if not bpy.ops.screen.area_dupli.poll():
                    raise RuntimeError('This editor cannot be detached; try a normal 3D View or Shader Editor')
                result = bpy.ops.screen.area_dupli('INVOKE_DEFAULT')
            if 'FINISHED' not in result:
                raise RuntimeError('Blender could not duplicate this editor (invocation returned %s)' % result)
            new = [w for w in wm.windows if w.as_pointer() not in before]
            if len(new) != 1:
                raise RuntimeError('New window not available; use the grid shortcut in the duplicated editor')
            win = new[0]
            area = next((a for a in win.screen.areas if a.type in {'VIEW_3D','NODE_EDITOR'}), None)
            if area is None: raise RuntimeError('No supported editor in new window')
            # Use a shader editor as the lightweight host, avoiding a second 3D render.
            area.type = 'NODE_EDITOR'
            area.ui_type = 'ShaderNodeTree'
            space = area.spaces.active
            space.show_region_ui = False
            space.show_region_toolbar = False
            region = next((r for r in area.regions if r.type == 'WINDOW'), None)
            if region is None: raise RuntimeError('No window region in duplicated editor')
            _detached_windows.add(win.as_pointer())
            if source_area.type == 'VIEW_3D':
                source_region = next((r for r in source_area.regions if r.type == 'WINDOW'), None)
                if source_region: _detached_viewports[win.as_pointer()] = (source_window.as_pointer(), source_window.screen.as_pointer(), source_area.as_pointer(), source_region.as_pointer())
            with context.temp_override(window=win, area=area, region=region):
                result = bpy.ops.cme.open_material_grid('INVOKE_DEFAULT')
            if 'RUNNING_MODAL' not in result:
                _detached_windows.discard(win.as_pointer())
                raise RuntimeError('Use the configured Material Grid Shortcut in the duplicated editor to open the grid')
            for grid in list(_grid_instances):
                if grid.live_context() is not None and grid.window_key == source_window.as_pointer() and grid.area_key == source_area.as_pointer():
                    grid.close()
        except (RuntimeError, ReferenceError, AttributeError, TypeError) as exc:
            self.report({'WARNING'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}

class CME_OT_grid_layout(Operator):
    bl_idname = 'cme.grid_layout'
    bl_label = 'Material Grid Layout'
    bl_description = 'Change material thumbnail size; overlay rows and columns auto-fit'

    def invoke(self, context, event):
        return context.window_manager.invoke_popup(self, width=260)

    def draw(self, context):
        layout = self.layout
        layout.prop(context.scene, 'cme_preview_size', text='Preview Size')
        layout.label(text='Rows and columns auto-fit', icon='INFO')

    def execute(self, context):
        return {'FINISHED'}


class CME_OT_grid(Operator):
    bl_idname = 'cme.open_material_grid'
    host_previous: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    bl_label = 'Open Clickable Material Grid'
    bl_description = 'Toggle material grid. Drag header to move; click X or repeat shortcut to close. Ctrl/Shift multi-select; scroll over grid to change pages'

    @classmethod
    def poll(cls, context):
        return bool(context.window and context.area and context.area.type in {'VIEW_3D','NODE_EDITOR'})

    def invoke(self, context, event):
        return self.execute(context)

    def execute(self, context):
        toggled = False
        for instance in list(_grid_instances):
            try:
                if instance.live_context() is None:
                    instance.close()
                    continue
                same = instance.area_key == context.area.as_pointer() and instance.window_key == context.window.as_pointer()
            except (ReferenceError, RuntimeError):
                instance.close()
                continue
            if same:
                if instance.host_previous:
                    _restore_host_area(instance, context.area)
                else:
                    instance.close(redraw=True)
                toggled = True
        if toggled: return {'FINISHED'}
        state = None
        try:
            state = _GridRuntime(context, self.host_previous)
            self._runtime = state
            state.start()
            if context.window_manager.modal_handler_add(self) is False:
                raise RuntimeError('Could not register material grid modal handler')
        except Exception as exc:
            if state is not None: state.close()
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        state = getattr(self, '_runtime', None)
        if state is None: return {'CANCELLED'}
        try:
            return state.modal(context, event)
        except Exception:
            import traceback
            traceback.print_exc()
            state.close()
            return {'CANCELLED'}

    def cancel(self, context):
        state = getattr(self, '_runtime', None)
        if state is not None: state.close()


def _restore_host_area(grid, area):
    previous, subtype = grid.host_previous, grid.host_previous_ui
    grid.close(redraw=True)
    area.type = previous
    if subtype and area.ui_type != subtype:
        area.ui_type = subtype
    area.tag_redraw()


class CME_OT_host_grid(Operator):
    bl_idname = 'cme.host_grid'
    bl_label = 'Compact Material Editor Area'
    bl_description = 'Use this editor area for the material grid, or restore its previous editor'

    @classmethod
    def poll(cls, context):
        return bool(context.window and context.area and context.area.type not in {'TOPBAR','STATUSBAR','PREFERENCES','FILE_BROWSER'})

    def execute(self, context):
        area = context.area
        for grid in list(_grid_instances):
            if grid.area_key == area.as_pointer() and grid.window_key == context.window.as_pointer():
                if grid.host_previous and area.ui_type == "ShaderNodeTree":
                    _restore_host_area(grid, area)
                    return {'FINISHED'}
                grid.close(redraw=True)
        key = (context.window.as_pointer(), area.as_pointer())
        uv_previous = _uv_area_previous.pop(key, None)
        previous, subtype = uv_previous if uv_previous and area.ui_type == "UV" else (area.type, area.ui_type)
        if key in _host_pending:
            old = _host_pending.pop(key)
            _restore_pending_sidebar(old)
            _set_area_type(area, *old[:2])
            return {'FINISHED'}
        screen_key = context.window.screen.as_pointer()
        pending = [previous, subtype, None, None, key, screen_key]
        _host_pending[key] = pending
        try:
            _set_area_type(area, 'NODE_EDITOR', 'ShaderNodeTree')
            space = area.spaces.active
            pending[2] = space
            pending[3] = (space.show_region_ui, space.show_region_toolbar)
            _hide_host_sidebars(context.window, area)
        except Exception as exc:
            _host_pending.pop(key, None)
            _restore_pending_sidebar(pending)
            _set_area_type(area, previous, subtype)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        attempts = 0
        def launch():
            nonlocal attempts
            if _host_pending.get(key) is not pending: return None
            live = _find_live_area(key[0], screen_key, key[1], None, 'NODE_EDITOR')
            if live is None:
                attempts += 1
                if attempts < 20: return 0.1
                _host_pending.pop(key, None)
                _restore_pending_sidebar(pending)
                # Restore only if the user has not switched away from the host.
                for win in bpy.context.window_manager.windows:
                    if win.as_pointer() == key[0] and win.screen.as_pointer() == screen_key:
                        for candidate in win.screen.areas:
                            if candidate.as_pointer() == key[1] and candidate.ui_type == "ShaderNodeTree":
                                _set_area_type(candidate, previous, subtype)
                return None
            _host_pending.pop(key, None)
            if live[2].ui_type != 'ShaderNodeTree':
                _restore_pending_sidebar(pending)
                return None
            wm, win, host, region = live
            try:
                with bpy.context.temp_override(window=win, area=host, region=region):
                    result = bpy.ops.cme.open_material_grid('INVOKE_DEFAULT', host_previous=previous)
                if 'RUNNING_MODAL' not in result:
                    raise RuntimeError('Could not open material editor area')
                grid = next(g for g in _grid_instances if (g.window_key, g.area_key) == key)
                grid.host_previous_ui = subtype
                grid.host_sidebar_space = pending[2]
                grid.host_sidebar_state = pending[3]
                # Region initialization can restore visibility after the initial switch.
                space = host.spaces.active
                grid.host_sidebar_space = space
                _hide_host_sidebars(win, host)
            except Exception as exc:
                _restore_pending_sidebar(pending)
                _set_area_type(host, previous, subtype)
                print('Compact Material Editor host:', exc)
            return None
        bpy.app.timers.register(launch, first_interval=0.0)
        return {'FINISHED'}


_host_pending = {}


def _restore_pending_sidebar(pending):
    if pending[2] is not None and pending[3] is not None:
        try:
            live = _find_live_area(pending[4][0], pending[5], pending[4][1], None, 'NODE_EDITOR')
            if live is not None:
                _set_host_sidebar_visibility(live[1], live[2], pending[2], pending[3])
        except (ReferenceError, RuntimeError, AttributeError):
            pass


def _clear_pending_hosts():
    for pending in _host_pending.values():
        _restore_pending_sidebar(pending)
    _host_pending.clear()



_uv_area_previous = {}


def _uv_area_key(context):
    return (context.window.as_pointer(), context.area.as_pointer())


def _set_area_type(area, kind, subtype):
    area.type = kind
    if subtype and area.ui_type != subtype:
        area.ui_type = subtype
    area.tag_redraw()


class CME_OT_host_uv(Operator):
    bl_idname = 'cme.host_uv'
    bl_label = 'Toggle UV Editor Area'
    bl_description = 'Switch this area to the UV Editor or restore its previous editor'

    @classmethod
    def poll(cls, context):
        return CME_OT_host_grid.poll(context)

    def execute(self, context):
        area = context.area
        key = _uv_area_key(context)
        pending = _host_pending.pop(key, None)
        if pending:
            _restore_pending_sidebar(pending)
            _set_area_type(area, *pending[:2])
        previous = _uv_area_previous.get(key)
        if previous and area.ui_type == 'UV':
            try:
                _set_area_type(area, *previous)
            except (RuntimeError, ValueError, TypeError) as exc:
                self.report({'ERROR'}, str(exc))
                return {'CANCELLED'}
            _uv_area_previous.pop(key, None)
            return {'FINISHED'}
        _uv_area_previous.pop(key, None)
        for grid in list(_grid_instances):
            if (grid.window_key, grid.area_key) == key:
                if grid.host_previous:
                    _restore_host_area(grid, area)
                else:
                    grid.close(redraw=True)
        previous = (area.type, area.ui_type)
        if previous[1] == 'UV':
            return {'FINISHED'}
        try:
            _set_area_type(area, 'IMAGE_EDITOR', 'UV')
        except (RuntimeError, ValueError, TypeError) as exc:
            _set_area_type(area, *previous)
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        _uv_area_previous[key] = previous
        return {'FINISHED'}


_host_headers = []

def _host_header(self, context):
    if not CME_OT_host_grid.poll(context): return
    hosted = any(g.host_previous and not g.closed and g.area_key == context.area.as_pointer() and g.window_key == context.window.as_pointer() for g in _grid_instances)
    self.layout.operator('cme.host_grid', text='', icon='MATERIAL', depress=hosted)
    self.layout.operator('cme.host_uv', text='', icon='UV_DATA', depress=context.area.ui_type == 'UV')


def _register_host_headers():
    for name in ('VIEW3D_HT_header','OUTLINER_HT_header','PROPERTIES_HT_header','IMAGE_HT_header','NODE_HT_header','TEXT_HT_header','CONSOLE_HT_header','DOPESHEET_HT_header','GRAPH_HT_header','NLA_HT_header','SEQUENCER_HT_header','CLIP_HT_header','SPREADSHEET_HT_header','INFO_HT_header','FILEBROWSER_HT_header'):
        header = getattr(bpy.types, name, None)
        if header is not None:
            header.prepend(_host_header)
            _host_headers.append(header)


# Compatibility operator for existing custom keymaps and scripts.
class CME_OT_grid_single_key(Operator):
    bl_idname = 'cme.grid_single_key'
    bl_label = 'Open Clickable Material Grid'
    bl_description = 'Open or close the material grid; right-click to change its keyboard shortcut'

    @classmethod
    def poll(cls, context):
        return CME_OT_grid.poll(context)

    def execute(self, context):
        result = bpy.ops.cme.open_material_grid('INVOKE_DEFAULT')
        return {'CANCELLED'} if 'CANCELLED' in result else {'FINISHED'}



class CME_OT_legacy_grid(Operator):
    bl_idname = 'cme.clickable_grid'
    bl_label = 'Open Clickable Material Grid (Legacy)'
    bl_options = {'INTERNAL'}

    @classmethod
    def poll(cls, context):
        return CME_OT_grid.poll(context)

    def execute(self, context):
        result = bpy.ops.cme.open_material_grid('INVOKE_DEFAULT')
        return {'CANCELLED'} if 'CANCELLED' in result else {'FINISHED'}

_addon_keymaps = []


# EMPTY means an editor-independent keymap *type*, not that every such map
# is active everywhere. In particular animation/Outliner/Text Editor maps
# must not suppress bindings in the 3D View or Node Editor.
_GLOBAL_SHORTCUT_MAPS = frozenset({'Window','Screen','Screen Editing','User Interface','View2D','View2D Buttons List','Frames','Grease Pencil','Annotation'})
_VIEW3D_MODE_MAPS = frozenset({'Object Mode','Object Non-modal','Mesh','Curve','Curves','Sculpt Curves','Sculpt','Armature','Pose','Lattice','Metaball','Font','Vertex Paint','Weight Paint','Image Paint','Particle','Particle Edit','Paint Face Mask (Weight, Vertex, Texture)','Paint Vertex Selection (Weight, Vertex)','Paint Weight','Paint Vertex','Paint Image','3D View Generic'})
_NODE_MODE_MAPS = frozenset({'Node Generic','Node Editor Generic','Node Tool: Select','Node Tool: Tweak'})


def _shortcut_map_applies(km, space):
    if getattr(km,'is_modal',False): return False
    if km.space_type == space: return True
    if km.space_type != 'EMPTY': return False
    name = km.name
    if name in _GLOBAL_SHORTCUT_MAPS: return True
    if space == 'VIEW_3D':
        return name in _VIEW3D_MODE_MAPS or name.startswith(('3D View','Grease Pencil','Sculpt','Paint '))
    return name in _NODE_MODE_MAPS or name.startswith(('Node Editor','Node Tool:'))


def _native_shortcut_conflict(configs, space, binding):
    """Conservative check of applicable loaded, non-modal keymaps."""
    key,ctrl,shift,alt,oskey=binding
    if key=='NONE': return None
    user=getattr(configs,'user',None)
    base=user if user is not None and len(user.keymaps) else getattr(configs,'active',None)
    for config in (base,getattr(configs,'addon',None)):
        if config is None: continue
        for km in config.keymaps:
            if not _shortcut_map_applies(km,space): continue
            for item in km.keymap_items:
                if not item.active or item.idname in _SHORTCUT_OPS.values() or item.idname in _LEGACY_GRID_OPS or item.type!=key: continue
                if item.value not in {'PRESS','ANY','CLICK','DOUBLE_CLICK','CLICK_DRAG','RELEASE'}: continue
                if getattr(item,'key_modifier','NONE')!='NONE': continue
                if getattr(item,'hyper',0) not in (0,-1): continue
                if item.any or all(getattr(item,f) in (int(v),-1) for f,v in zip(_SHORTCUT_FIELDS[1:],(ctrl,shift,alt,oskey))):
                    return km.name+': '+item.idname
    return None


def _effective_shortcut_status(configs, prefix, binding):
    """Read effective native entries, rather than only saved preferences."""
    user = getattr(configs,'user',None)
    if user is None: return ['Effective keymap unavailable']
    out=[]
    for name in ('3D View','Node Editor'):
        if prefix=='bake' and name=='Node Editor': continue
        km=user.keymaps.get(name)
        items=[i for i in km.keymap_items if i.idname==_SHORTCUT_OPS[prefix]] if km else []
        active=[i for i in items if i.active]
        if not active:
            out.append(name+': '+('disabled in native keymap' if items else 'not bound'))
            continue
        labels=[]
        for item in active:
            if item.any or getattr(item,'key_modifier','NONE')!='NONE' or any(getattr(item,f) not in (0,1) for f in _SHORTCUT_FIELDS[1:]):
                labels.append(getattr(item,'name',item.type)+' (native override)')
            else:
                labels.append(_shortcut_text((item.type,)+tuple(bool(getattr(item,f)) for f in _SHORTCUT_FIELDS[1:])))
        out.append(name+': '+', '.join(labels))
    return out

def _register_keymaps(key=None):
    configs = bpy.context.window_manager.keyconfigs
    config = configs.addon
    _shortcut_notices.clear()
    if config is None: return
    prefs = cme_prefs()
    _migrate_shortcut_preferences(prefs)
    bindings={p:_shortcut_binding(prefs,p) if prefs is not None else _SHORTCUT_DEFAULTS[p] for p in _SHORTCUT_TARGETS}
    if key is not None: bindings['grid']=(key,)+bindings['grid'][1:]
    seen={}
    desired={}
    for prefix,binding in bindings.items():
        if binding[0]=='NONE': continue
        if binding in seen:
            _shortcut_notices[prefix]=['Skipped: same shortcut as '+_SHORTCUT_LABELS[seen[binding]]]
            continue
        seen[binding]=prefix
        for name, space in (('3D View','VIEW_3D'),('Node Editor','NODE_EDITOR')):
            if prefix=='bake' and space!='VIEW_3D': continue
            conflict=_native_shortcut_conflict(configs,space,binding)
            if conflict:
                _shortcut_notices.setdefault(prefix,[]).append('Skipped in '+name+': '+conflict)
                continue
            desired[(name,space,_SHORTCUT_OPS[prefix])]=binding

    # Preserve item identity across preference edits. Rebuilding every item
    # creates new IDs and can interact badly with Blender's native user diffs.
    for index in range(len(_addon_keymaps)-1,-1,-1):
        km,kmi=_addon_keymaps[index]
        identity=(km.name,km.space_type,kmi.idname)
        binding=desired.pop(identity,None)
        if binding is None:
            km.keymap_items.remove(kmi)
            del _addon_keymaps[index]
            continue
        if kmi.type != binding[0]: kmi.type=binding[0]
        if kmi.value != 'PRESS': kmi.value='PRESS'
        for field,value in zip(_SHORTCUT_FIELDS[1:],binding[1:]):
            if getattr(kmi,field)!=value: setattr(kmi,field,value)

    maps={}
    for (name,space,op),binding in desired.items():
        if (name,space) not in maps:
            maps[(name,space)]=config.keymaps.new(name=name,space_type=space,region_type='WINDOW')
        km=maps[(name,space)]
        kmi=km.keymap_items.new(op,binding[0],'PRESS',**dict(zip(_SHORTCUT_FIELDS[1:],binding[1:])))
        _addon_keymaps.append((km,kmi))


def _unregister_keymaps():
    for km, kmi in _addon_keymaps:
        try: km.keymap_items.remove(kmi)
        except (ReferenceError, RuntimeError, ValueError): pass
    _addon_keymaps.clear()


_history_in_progress = False

@bpy.app.handlers.persistent
def _reset_runtime(*args):
    _clear_pending_hosts()
    _uv_area_previous.clear()
    global _history_in_progress
    _history_in_progress = False
    from . import bake_ao
    _vertex_live_sessions.clear()
    _vertex_dialogs.clear()
    bake_ao.close_overlays()
    _release_shader_pins(force=True)
    if bpy.app.timers.is_registered(_launch_image_browser):
        bpy.app.timers.unregister(_launch_image_browser)
    _image_browser_pending.clear()
    _image_browser_windows.clear()
    _rename_dialog_windows.clear()
    _image_browser_cooldown.clear()
    for instance in list(_grid_instances): instance.close()
    _reset_preview_scheduler()
    _detached_windows.clear()
    _detached_viewports.clear()
    _clear_preview_pixels()
    invalidate_materials()

def _history_step(label, fn):
    try:
        fn()
        return True
    except Exception as exc:
        print(f'Compact Material Editor history {label}: {exc}')
        return False


@bpy.app.handlers.persistent
def _history_prepare(*args):
    global _history_in_progress
    _history_in_progress = True
    from . import bake_ao
    # Fail closed per component, not for the entire history handler.
    _history_step('cancel bake', bake_ao.cancel_active_bake)
    _history_step('restore previews', bake_ao.restore_viewport_preview)
    _history_step('release pins', lambda: _release_shader_pins(force=True))
    def clear_browser():
        if bpy.app.timers.is_registered(_launch_image_browser):
            bpy.app.timers.unregister(_launch_image_browser)
    _history_step('browser timer', clear_browser)
    _image_browser_pending.clear(); _image_browser_windows.clear()
    _rename_dialog_windows.clear(); _image_browser_cooldown.clear()
    for token in list(_vertex_live_sessions):
        _history_step('restore live material', lambda token=token: _vertex_live_restore(token))
    _vertex_live_sessions.clear(); _vertex_dialogs.clear()
    for instance in list(_grid_instances)+list(bake_ao._overlays):
        if not _history_step('suspend editor', instance.history_prepare):
            _history_step('close unsafe editor', instance.close)
    _history_step('reset preview scheduler', _reset_preview_scheduler)
    _history_step('clear previews', _clear_preview_pixels)
    _history_step('invalidate materials', invalidate_materials)


@bpy.app.handlers.persistent
def _history_resume(*args):
    global _history_in_progress
    try:
        from . import bake_ao
        for instance in list(_grid_instances)+list(bake_ao._overlays):
            if instance.history_suspended:
                if not _history_step('resume editor', instance.history_resume):
                    _history_step('close unsafe editor', instance.close)
    finally:
        _history_in_progress = False


@bpy.app.handlers.persistent
def _preview_cache_updates(scene, depsgraph):
    if _history_in_progress: return
    _release_shader_pins()
    if not _grid_instances: return
    changed = set()
    trees = set()
    image_changed = False
    for update in depsgraph.updates:
        datablock = update.id
        if isinstance(datablock, bpy.types.Material):
            changed.add(datablock.original.as_pointer())
        elif isinstance(datablock, bpy.types.ShaderNodeTree):
            trees.add(datablock.original.as_pointer())
        elif isinstance(datablock, bpy.types.Image):
            image_changed = True
    if not changed and not trees and not image_changed: return
    now = monotonic()
    if now < _viewport_invalidation_until:
        return
    for grid in list(_grid_instances):
        if grid.history_suspended or grid.scene is None or grid.live_context() is None: continue
        active = material(grid.scene)
        for key in list(grid.preview_signatures):
            if key[1] not in changed and not trees and not image_changed: continue
            mat = bpy.data.materials.get(key[0])
            if mat is None or mat.as_pointer()!=key[1]: continue
            direct = key[1] in changed or (mat.node_tree and mat.node_tree.as_pointer() in trees)
            if not direct and not (mat == active and (trees or image_changed)): continue
            if not _complex_preview(mat):
                sig = _preview_signature(mat)
                if sig == grid.preview_signatures[key]: continue
                grid.preview_signatures[key] = sig
            _mark_grid_preview_dirty(grid, mat, key, now)
        try: grid.redraw()
        except (ReferenceError,RuntimeError): pass

classes = (CME_OT_host_uv, CME_OT_host_grid, CME_OT_scene_backface_culling, CME_OT_texture_mapping, CME_OT_extra_maps, CME_OT_apply_extra_map, CME_OT_bake_vertex_displacement, CME_OT_open_uv_window, CME_OT_open_shader_window, CME_OT_assign_editor_shortcut, CME_OT_restore_default_shortcuts, CME_OT_rename_slot_material, CME_OT_vertex_blend_apply_top, CME_OT_vertex_blend, CME_OT_assign_grid_shortcut, CME_OT_grid_layout, CME_OT_custom_properties_popup, CME_OT_assign_grid_slot, CME_OT_edit_material_slot, CME_OT_material_slots_popup, CME_OT_alpha_source, CME_OT_ao_settings, CME_OT_remove_ao, CME_OT_orm_settings, CME_OT_remove_orm, CME_Preferences, CME_OT_quick_color, CME_OT_browse_channel_image, CME_OT_open_channel_image, CME_OT_choose_channel_image, CME_OT_remove_texture, CME_OT_disconnect_channel, CME_OT_reload_texture, CME_OT_override, CME_OT_isolate, CME_OT_clean_slots, CME_OT_copy_properties, CME_OT_paste_properties, CME_Slot, CME_OT_drop_material, CME_OT_detach, CME_OT_grid, CME_OT_grid_single_key, CME_OT_legacy_grid, CME_OT_batch, CME_OT_action, CME_OT_assign_material, CME_OT_remove_all_materials, CME_OT_select_faces, CME_OT_material_options, CME_OT_preview, CME_OT_delete, CME_OT_refresh_previews, CME_MT_material_context, CME_PT_view, CME_PT_shader)
_registered_classes = []
_registered_scene_props = []
_menu_registered = False
_registration_complete = False


def _cleanup_registration():
    global _menu_registered, _registration_complete
    from . import bake_ao
    if _menu_registered:
        bpy.types.UI_MT_button_context_menu.remove(_grid_shortcut_context_menu)
        _menu_registered = False
    if _preview_cache_updates in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_preview_cache_updates)
    for handlers, callback in (
        (bpy.app.handlers.load_pre,_reset_runtime),
        (bpy.app.handlers.undo_pre,_history_prepare), (bpy.app.handlers.redo_pre,_history_prepare),
        (bpy.app.handlers.undo_post,_history_resume), (bpy.app.handlers.redo_post,_history_resume),
    ):
        if callback in handlers: handlers.remove(callback)
    for header in _host_headers:
        header.remove(_host_header)
    _host_headers.clear()
    _clear_pending_hosts()
    _uv_area_previous.clear()
    _unregister_keymaps()
    for name in reversed(_registered_scene_props):
        if hasattr(bpy.types.Scene, name): delattr(bpy.types.Scene, name)
    _registered_scene_props.clear()
    for cls in reversed(_registered_classes): bpy.utils.unregister_class(cls)
    _registered_classes.clear()
    bake_ao.unregister()
    _registration_complete = False


def register():
    global _menu_registered, _registration_complete
    from . import bake_ao
    if _registration_complete: return
    try:
        bake_ao.register()
        for cls in classes:
            bpy.utils.register_class(cls)
            _registered_classes.append(cls)
        bpy.types.UI_MT_button_context_menu.append(_grid_shortcut_context_menu)
        _menu_registered = True
        if _preview_cache_updates not in bpy.app.handlers.depsgraph_update_post:
            bpy.app.handlers.depsgraph_update_post.append(_preview_cache_updates)
        for handlers, callback in (
            (bpy.app.handlers.load_pre,_reset_runtime),
            (bpy.app.handlers.undo_pre,_history_prepare), (bpy.app.handlers.redo_pre,_history_prepare),
            (bpy.app.handlers.undo_post,_history_resume), (bpy.app.handlers.redo_post,_history_resume),
        ):
            if callback not in handlers: handlers.append(callback)
        bpy.types.Scene.cme_shader_mode = bpy.props.EnumProperty(name="Shader Mode", items=[("SIMPLE","Simple","Quick channel and texture editing"),("ADVANCED","Advanced","Detailed shader and mapping settings")], default="SIMPLE")
        _registered_scene_props.append('cme_shader_mode')
        bpy.types.Scene.cme_advanced_shader = BoolProperty(default=False)
        _registered_scene_props.append('cme_advanced_shader')
        bpy.types.Scene.cme_show_textures = BoolProperty(default=True)
        _registered_scene_props.append('cme_show_textures')
        bpy.types.Scene.cme_extra_tools = BoolProperty(default=False)
        _registered_scene_props.append('cme_extra_tools')
        bpy.types.Scene.cme_texture_node = bpy.props.StringProperty(default='')
        _registered_scene_props.append('cme_texture_node')
        bpy.types.Scene.cme_grid_minimized = BoolProperty(default=False)
        _registered_scene_props.append('cme_grid_minimized')
        bpy.types.Scene.cme_auto_select_users = BoolProperty(name='Auto Select Users', description='Select visible selectable objects using any selected material when clicking a material slot (Object Mode)', default=False)
        _registered_scene_props.append('cme_auto_select_users')
        bpy.types.Scene.cme_follow_objects = BoolProperty(name='Follow Object Selection', description='Highlight materials of selected objects while the floating grid is open', default=True)
        _registered_scene_props.append('cme_follow_objects')
        bpy.types.Scene.cme_favorites = CollectionProperty(type=CME_Slot)
        _registered_scene_props.append('cme_favorites')
        bpy.types.Scene.cme_pinned = CollectionProperty(type=CME_Slot)
        _registered_scene_props.append('cme_pinned')
        bpy.types.Scene.cme_hidden_grid = CollectionProperty(type=CME_Slot)
        _registered_scene_props.append('cme_hidden_grid')
        bpy.types.Scene.cme_filter = bpy.props.EnumProperty(name='Material Filter',items=[('ALL','All',''),('SELECTED','Selected Objects',''),('OBJECT_SLOTS','Object Slots','Only materials assigned to the active object, in slot order'),('FAVORITES','Favorites',''),('PINNED','Pinned','')],default='ALL')
        _registered_scene_props.append('cme_filter')
        bpy.types.Scene.cme_selection = CollectionProperty(type=CME_Slot)
        _registered_scene_props.append('cme_selection')
        bpy.types.Scene.cme_rows = IntProperty(default=3,min=1,max=24)
        _registered_scene_props.append('cme_rows')
        bpy.types.Scene.cme_slots = CollectionProperty(type=CME_Slot)
        _registered_scene_props.append('cme_slots')
        bpy.types.Scene.cme_active = PointerProperty(type=bpy.types.Material)
        _registered_scene_props.append('cme_active')
        bpy.types.Scene.cme_page = IntProperty(default=0,min=0)
        _registered_scene_props.append('cme_page')
        bpy.types.Scene.cme_project_scope = BoolProperty(default=False)
        _registered_scene_props.append('cme_project_scope')
        bpy.types.Scene.cme_columns = IntProperty(default=3,min=1,max=12)
        _registered_scene_props.append('cme_columns')
        bpy.types.Scene.cme_text_tiles = BoolProperty(name="Material Names Only", default=False)
        _registered_scene_props.append('cme_text_tiles')
        bpy.types.Scene.cme_preview_size = IntProperty(default=5,min=2,max=10)
        _registered_scene_props.append('cme_preview_size')
        bpy.types.Scene.cme_delayed_preview = BoolProperty(name="Delayed Preview", description="Wait briefly for edits to settle before refreshing thumbnails", default=True)
        _registered_scene_props.append('cme_delayed_preview')
        bpy.types.Scene.cme_search = bpy.props.StringProperty(default="")
        _registered_scene_props.append('cme_search')
        bpy.types.Scene.cme_grid_size = bpy.props.IntVectorProperty(name="Material Grid Size", size=2, default=(0, 0), min=0)
        _registered_scene_props.append('cme_grid_size')
        bpy.types.Scene.cme_grid_position = bpy.props.FloatVectorProperty(name='Material Grid Position', size=2, default=(0.5,0.5), min=0.0,max=1.0)
        _registered_scene_props.append('cme_grid_position')
        _register_host_headers()
        _register_keymaps()
        _registration_complete = True
        _refresh_keyconfigs(bpy.context.window_manager.keyconfigs)
    except Exception:
        _cleanup_registration()
        raise

def unregister():
    from . import bake_ao
    try:
        bake_ao.close_overlays()
        _vertex_dialogs.clear()
        for token in list(_vertex_live_sessions): _vertex_live_restore(token)
        for instance in list(_grid_instances):
            live = instance.live_context()
            if instance.host_previous and live is not None:
                _restore_host_area(instance, live[2])
            else:
                instance.close()
        _release_shader_pins(force=True)
        if bpy.app.timers.is_registered(_launch_image_browser):
            bpy.app.timers.unregister(_launch_image_browser)
        _image_browser_pending.clear()
        _image_browser_windows.clear()
        _rename_dialog_windows.clear()
        _image_browser_cooldown.clear()
        _reset_preview_scheduler()
        _clear_preview_pixels()
        invalidate_materials()
        _detached_windows.clear()
        _detached_viewports.clear()
    finally:
        _cleanup_registration()
