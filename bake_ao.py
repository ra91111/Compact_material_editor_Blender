# SPDX-License-Identifier: GPL-3.0-or-later
"""Geometry-based ambient occlusion for mesh color attributes."""
import bpy
import math
import hashlib
from time import monotonic
from types import SimpleNamespace
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from bpy.props import (BoolProperty, EnumProperty, FloatProperty, IntProperty,
                       StringProperty, PointerProperty)

_overlays = []

class CME_AO_Settings(bpy.types.PropertyGroup):
    attribute: StringProperty(name='Color Attribute', default='AO')
    channel: EnumProperty(name='Channel', items=[(k,k,k) for k in ('RGB','Red','Green','Blue','Alpha')], default='RGB')
    domain: EnumProperty(name='New Attribute Domain', items=[('POINT','Vertex','One color per vertex'),('CORNER','Face Corner','Separate colors at face corners')], default='POINT')
    storage: EnumProperty(name='New Attribute Type', items=[('FLOAT_COLOR','Float Color','High precision'),('BYTE_COLOR','Byte Color','8-bit storage')], default='FLOAT_COLOR')
    scope: EnumProperty(name='Occluders', items=[('SELF','Self','Only the target mesh'),('SELECTED','Selected','Selected meshes'),('SCENE','Visible Scene','All visible mesh objects in the view layer')], default='SELF')
    samples: IntProperty(name='Samples', default=32, min=4, max=4096)
    distance: FloatProperty(name='Distance', default=0.5, min=0.00001, subtype='DISTANCE')
    bias: FloatProperty(name='Ray Bias', default=0.001, min=0.000001, subtype='DISTANCE')
    intensity: FloatProperty(name='Intensity', default=1.0, min=0, max=100)
    contrast: FloatProperty(name='Contrast', default=1.0, min=0.01, max=100)
    smoothing: FloatProperty(name='Smoothing', default=0.0, min=0, max=1)
    smooth_mode: EnumProperty(name='Corner Smoothing', items=[('FACE','Per Face','Original smoothing within each polygon'),('CONNECTED','Connected Surface','Blend across shared mesh edges'),('SHARP','Preserve Sharp Edges','Blend across shared edges with matching split normals')], default='FACE')
    iterations: IntProperty(name='Smooth Iterations', default=3, min=1, max=100)
    brightness: FloatProperty(name='Brightness', default=0, min=-1, max=1)
    falloff_power: FloatProperty(name='Falloff Power', default=1, min=0.01, max=100)
    blend: FloatProperty(name='Bake Mix', default=1, min=0, max=1)
    falloff: BoolProperty(name='Distance Falloff', default=True)
    invert: BoolProperty(name='Invert', default=False)
    selected_only: BoolProperty(name='All Selected Meshes', default=False)


def _tree_steps(objects):
    verts, tris = [], []
    for ob in objects:
        mesh = ob.data
        mesh.calc_loop_triangles()
        offset = len(verts)
        matrix=ob.matrix_world
        coords=_array(mesh.vertices,'co',3)
        world=coords @ np.asarray(matrix.to_3x3()).T + np.asarray(matrix.translation)
        verts.extend(world.tolist())
        tris.extend((_array(mesh.loop_triangles,'vertices',3,np.int32)+offset).tolist())
        yield None
    return BVHTree.FromPolygons(verts,tris,all_triangles=True) if tris else None


def _samples(n):
    golden = math.pi*(3-math.sqrt(5))
    return [(math.sqrt((i+.5)/n)*math.cos(i*golden), math.sqrt((i+.5)/n)*math.sin(i*golden), math.sqrt(1-(i+.5)/n)) for i in range(n)]


def _array(collection, prop, width, dtype=np.float32):
    out = np.empty(len(collection)*width, dtype=dtype)
    if len(collection):
        try: collection.foreach_get(prop, out)
        except (AttributeError,RuntimeError,TypeError,ValueError):
            # Some computed RNA properties are not exposed through bulk reads.
            out=np.asarray([getattr(item,prop) for item in collection],dtype=dtype)
    return out.reshape(-1, width)


def _geometry_stamp(ob):
    mesh = ob.data
    h = hashlib.blake2b(digest_size=16)
    for collection, prop, width, dtype in (
        (mesh.vertices, 'co', 3, np.float32),
        (mesh.edges, 'vertices', 2, np.int32),
        (mesh.loops, 'vertex_index', 1, np.int32),
        (mesh.polygons, 'loop_total', 1, np.int32),
        (mesh.corner_normals, 'vector', 3, np.float32),
        (mesh.vertices, 'normal', 3, np.float32),
        (mesh.edges, 'use_edge_sharp', 1, np.bool_),
    ):
        h.update(_array(collection, prop, width, dtype).tobytes())
    h.update(np.asarray(ob.matrix_world, dtype=np.float64).tobytes())
    return (ob.session_uid, mesh.session_uid, ob.mode, h.digest())


def _smooth_pairs_steps(mesh, domain, mode, cliques=None):
    if domain == 'POINT':
        return _array(mesh.edges, 'vertices', 2, np.int32)
    if mode == 'FACE':
        # Polygon loops are stored in consecutive ranges. Construct their
        # ring adjacency in bulk, in bounded chunks, instead of creating one
        # Python tuple per corner and reading unused vertex/edge indices.
        starts = _array(mesh.polygons, 'loop_start', 1, np.int32).ravel()
        totals = _array(mesh.polygons, 'loop_total', 1, np.int32).ravel()
        pairs = np.empty((len(mesh.loops), 2), dtype=np.int32)
        for start in range(0, len(pairs), 65536):
            end = min(start + 65536, len(pairs))
            ids = np.arange(start, end, dtype=np.int32)
            pairs[start:end, 0] = ids
            pairs[start:end, 1] = ids + 1
            yield None
        valid = totals > 0
        pairs[starts[valid] + totals[valid] - 1, 1] = starts[valid]
        return pairs
    pairs = []
    loops = _array(mesh.loops, 'vertex_index', 1, np.int32).ravel()
    edge_loops = _array(mesh.loops, 'edge_index', 1, np.int32).ravel()
    edge_corners = {}
    normals = _array(mesh.corner_normals, 'vector', 3) if mode == 'SHARP' else None
    sharp = _array(mesh.edges, 'use_edge_sharp', 1, np.bool_).ravel() if mode == 'SHARP' else None
    # Copy topology before yielding; don't hold an RNA collection iterator across events.
    starts=_array(mesh.polygons,'loop_start',1,np.int32).ravel()
    totals=_array(mesh.polygons,'loop_total',1,np.int32).ravel()
    for pi, (start,total) in enumerate(zip(starts,totals)):
        start,end=int(start),int(start+total)
        for i in range(start, end):
            j = start if i + 1 == end else i + 1
            pairs.append((i,j))
            if mode != 'FACE':
                e = int(edge_loops[i])
                if sharp is None or not sharp[e]:
                    for c in (i,j):
                        edge_corners.setdefault((e,int(loops[c])), []).append(c)
            if i % 2048 == 2047: yield None
        if pi % 512 == 511: yield None
    comparisons=0
    for gi,corners in enumerate(edge_corners.values()):
        # Represent a high-valence clique by its members, not O(n²) pairs.
        # The sharp mode can use this only when all split normals are identical.
        if cliques is not None and len(corners)>2:
            ids=np.asarray(corners,dtype=np.int32)
            if normals is None or (np.all(normals[ids]==normals[ids[0]]) and float(np.dot(normals[ids[0]],normals[ids[0]]))>=.999):
                cliques.append(ids)
                if gi % 512 == 511: yield None
                continue
        # Mixed split normals still need individual comparisons.
        for k, i in enumerate(corners):
            for jj in range(k+1,len(corners)):
                j=corners[jj]
                if normals is None or float(np.dot(normals[i],normals[j])) >= .999:
                    pairs.append((i,j))
                comparisons+=1
                if comparisons % 2048 == 0: yield None
        if gi % 512 == 511: yield None
    return np.asarray(pairs,dtype=np.int32).reshape(-1,2)


def _smooth_pairs(mesh, domain, mode):
    # Synchronous adapter for tests and non-modal callers.
    steps=_smooth_pairs_steps(mesh,domain,mode)
    while True:
        try: next(steps)
        except StopIteration as stop: return stop.value


def _smooth_steps(pairs, values, strength, iterations, cliques=()):
    if not len(pairs) and not cliques: return values
    a=np.concatenate((pairs[:,0],pairs[:,1])); b=np.concatenate((pairs[:,1],pairs[:,0]))
    degree=np.bincount(a,minlength=len(values))
    for ids in cliques: np.add.at(degree,ids,len(ids)-1)
    valid=degree>0
    v=values.copy()
    for _ in range(iterations):
        sums=np.bincount(a,weights=v[b],minlength=len(v)).astype(np.float64,copy=False)
        for ids in cliques:
            vv=v[ids].astype(np.float64)
            np.add.at(sums,ids,vv.sum()-vv)
        v[valid]=(1-strength)*v[valid]+strength*sums[valid]/degree[valid]
        yield None
    return v


def _calculate_steps(ob, domain, tree, s, directions, job):
    mesh = ob.data
    # Bulk RNA reads once per target; all ray work uses copied geometry.
    coords = _array(mesh.vertices,'co',3)
    if domain == 'POINT':
        normals = _array(mesh.vertices,'normal',3)
    else:
        coords = coords[_array(mesh.loops,'vertex_index',1,np.int32).ravel()]
        normals = _array(mesh.corner_normals,'vector',3)
    matrix = ob.matrix_world.copy()
    normal_matrix = matrix.to_3x3().inverted_safe().transposed()
    world_coords = coords @ np.asarray(matrix.to_3x3()).T + np.asarray(matrix.translation)
    world_normals = normals @ np.asarray(normal_matrix).T
    pairs=None; cliques=[]
    if s.smoothing > 0:
        job.phase='Preparing smoothing'
        yield None
        pairs=yield from _smooth_pairs_steps(mesh,domain,s.smooth_mode,cliques)
    count = len(coords)
    result = np.ones(count,dtype=np.float32)
    job.phase = 'Casting rays'
    ray_cast = tree.ray_cast if tree is not None else None
    distance, power, falloff = s.distance, s.falloff_power, s.falloff
    n_samples=len(directions)
    for i in range(count):
        n=Vector(world_normals[i])
        if n.length_squared > 1e-16 and ray_cast is not None:
            n.normalize()
            t=n.cross(Vector((0,0,1) if abs(n.z)<.9 else (0,1,0))).normalized()
            b=n.cross(t)
            origin=Vector(world_coords[i])+n*s.bias
            occ=0.0
            # Yield even inside a high-sample site to bound UI latency.
            for k,(x,y,z) in enumerate(directions,1):
                hit=ray_cast(origin,t*x+b*y+n*z,distance)
                if hit[3] is not None:
                    occ += max(0.0,1.0-hit[3]/distance)**power if falloff else 1.0
                if k % 64 == 0: yield None
            ao=max(0.0,1.0-s.intensity*occ/n_samples)**s.contrast
            result[i]=1.0-ao if s.invert else ao
        elif s.invert: result[i]=0.0
        job.done += 1
        if i % 16 == 15: yield None
    if pairs is not None:
        job.phase='Smoothing'
        result=yield from _smooth_steps(pairs,result,s.smoothing,s.iterations,cliques)
    return np.clip(result+s.brightness,0,1)


def _commit(outputs, name, s):
    # Stage original data and output buffers before changing any mesh.
    records=[]
    for ob,values,domain in outputs:
        mesh=ob.data; attrs=mesh.color_attributes; attr=attrs.get(name)
        if not mesh.is_editable or mesh.users>1 or ob.mode!='OBJECT':
            raise RuntimeError(f'{ob.name}: mesh is no longer editable and single-user')
        if attr is None and mesh.attributes.get(name) is not None:
            raise RuntimeError(f'{ob.name}: target name is no longer available')
        if attr is not None and (attr.domain!=domain or len(attr.data)!=len(values)):
            raise RuntimeError(f'{ob.name}: target attribute changed during bake')
        original=_array(attr.data,'color',4) if attr is not None else None
        colors=original.copy() if original is not None else np.ones((len(values),4),dtype=np.float32)
        if s.channel=='RGB': colors[:,:3]=colors[:,:3]*(1-s.blend)+values[:,None]*s.blend
        else:
            ch={'Red':0,'Green':1,'Blue':2,'Alpha':3}[s.channel]
            colors[:,ch]=colors[:,ch]*(1-s.blend)+values*s.blend
        active=attrs.active_color.name if attrs.active_color else None
        active_index=attrs.active_color_index
        render_index=attrs.render_color_index
        records.append((mesh,domain,original,colors,active,active_index,render_index))
    touched=[]
    try:
        for record in records:
            mesh,domain,original,colors,active,active_index,render_index=record
            attrs=mesh.color_attributes; attr=attrs.get(name)
            touched.append(record)
            if attr is None:
                attr=attrs.new(name=name,type=s.storage,domain=domain)
                if attr.name!=name:
                    attrs.remove(attr)
                    raise RuntimeError('Color attribute name changed unexpectedly')
            attr.data.foreach_set('color',colors.ravel())
            attrs.active_color=attr
            mesh.update()
    except Exception as exc:
        failures=[]
        for mesh,domain,original,colors,active,active_index,render_index in reversed(touched):
            try:
                attrs=mesh.color_attributes; attr=attrs.get(name)
                if original is None:
                    if attr is not None: attrs.remove(attr)
                elif attr is not None:
                    attr.data.foreach_set('color',original.ravel())
                if active and attrs.get(active): attrs.active_color=attrs.get(active)
                else: attrs.active_color_index=active_index
                attrs.render_color_index=render_index
                mesh.update()
            except Exception as rollback_exc: failures.append(str(rollback_exc))
        if failures: raise RuntimeError(f'{exc}; rollback incomplete: {failures}') from exc
        raise


_active_job = None
_last_bake_status = ''


class _AOJob:
    def __init__(self, context):
        source=context.scene.cme_ao_bake
        self.s=SimpleNamespace(**{key:getattr(source,key) for key in (
            'attribute','channel','domain','storage','scope','samples','distance','bias','intensity',
            'contrast','smoothing','smooth_mode','iterations','brightness','falloff_power','blend','falloff','invert','selected_only')})
        s=self.s; self.name=s.attribute.strip()
        selected=[o for o in context.view_layer.objects if o.type=='MESH' and o.select_get(view_layer=context.view_layer)]
        targets=selected if s.selected_only else [context.view_layer.objects.active]
        if not self.name or not targets: raise ValueError('Choose a color attribute and target mesh')
        self.jobs=[]
        for ob in targets:
            m=ob.data
            if ob.mode!='OBJECT' or not m.is_editable or m.users>1:
                raise ValueError(f'{ob.name}: use an editable, single-user mesh in Object Mode')
            attr=m.color_attributes.get(self.name)
            if attr is None and m.attributes.get(self.name) is not None: raise ValueError(f'{ob.name}: name belongs to a non-color attribute')
            domain=attr.domain if attr else s.domain
            if domain not in {'POINT','CORNER'}: raise ValueError('Unsupported color attribute domain')
            self.jobs.append((ob,domain))
        self.total=sum(len(o.data.vertices) if d=='POINT' else len(o.data.loops) for o,d in self.jobs)
        if not self.total: raise ValueError('No vertices or corners to bake')
        occluders=selected if s.scope=='SELECTED' else [o for o in context.view_layer.objects if o.type=='MESH' and o.visible_get(view_layer=context.view_layer)]
        self.occluders=list(dict.fromkeys(occluders+targets)) if s.scope!='SELF' else targets
        self.stamps=[]
        self.scene_uid=context.scene.session_uid
        self.wm=context.window_manager; self.window=context.window; self.timer=None
        self.done=0; self.phase='Checking geometry'; self.started=monotonic(); self.last_update=0; self.last_slice=0
        self.finished=False; self.progress_started=False; self.generator=self.run()

    def run(self):
        s=self.s; directions=_samples(s.samples)
        # Enter the modal loop before expensive preparation; yield between meshes.
        for ob in self.occluders:
            self.stamps.append((ob.name,_geometry_stamp(ob)))
            yield None
        self.phase='Preparing BVH'
        shared_tree=None
        if s.scope!='SELF': shared_tree=yield from _tree_steps(self.occluders)
        yield None
        outputs=[]
        for ob,domain in self.jobs:
            self.phase='Preparing BVH'
            tree=shared_tree
            if s.scope=='SELF': tree=yield from _tree_steps([ob])
            yield None
            values=yield from _calculate_steps(ob,domain,tree,s,directions,self)
            outputs.append((ob,values,domain))
        self.phase='Validating geometry'
        yield None
        # No event-loop yield between final validation and commit.
        for name,stamp in self.stamps:
            ob=bpy.data.objects.get(name)
            if ob is None or _geometry_stamp(ob)!=stamp:
                raise RuntimeError('Mesh or occluder changed during bake; retry')
        self.phase='Writing colors'
        _commit(outputs,self.name,s)

    def start_progress(self):
        self.wm.progress_begin(0,1000); self.progress_started=True

    def update(self):
        now=monotonic()
        if now-self.last_update<.10: return
        self.last_update=now
        self.wm.progress_update(min(999,int(1000*self.done/self.total)))
        _redraw_baking()

    def close(self, status):
        global _active_job,_last_bake_status
        if self.finished: return
        self.finished=True
        if _active_job is self: _active_job=None
        _last_bake_status=status
        try: self.generator.close()
        finally:
            if self.timer is not None:
                try: self.wm.event_timer_remove(self.timer)
                except (ReferenceError,RuntimeError,ValueError): pass
                self.timer=None
            if self.progress_started:
                try: self.wm.progress_end()
                except (ReferenceError,RuntimeError): pass
                self.progress_started=False
            self.jobs.clear(); self.occluders.clear(); self.stamps.clear()
            self.window=self.wm=None


def _redraw_baking():
    for overlay in list(_overlays):
        live=overlay.live()
        if live:
            try: live[2].tag_redraw()
            except (ReferenceError,RuntimeError): pass


def cancel_active_bake():
    if _active_job is not None: _active_job.close('Bake cancelled')


class CME_OT_bake_ao(bpy.types.Operator):
    bl_idname='cme.bake_ao'
    bl_label='Bake Ambient Occlusion to Vertex Color'
    bl_description='Bake geometric AO to the chosen color attribute/channel; Escape cancels before writing'
    bl_options={'REGISTER','UNDO'}

    @classmethod
    def poll(cls, context):
        ob=context.view_layer.objects.active if context.view_layer else None
        return bool(_active_job is None and ob and ob.type=='MESH' and ob.mode=='OBJECT')

    def execute(self, context):
        global _active_job
        if _active_job is not None: return {'CANCELLED'}
        job=None
        try:
            restore_viewport_preview()
            job=_AOJob(context); self._job=job; _active_job=job
            job.start_progress()
            if not bpy.app.background and context.window:
                job.timer=context.window_manager.event_timer_add(.01,window=context.window)
                if context.window_manager.modal_handler_add(self) is False: raise RuntimeError('Could not start AO bake')
                return {'RUNNING_MODAL'}
            for _ in job.generator: job.update()
            return self._finish(job)
        except Exception as exc:
            if job: job.close('Bake failed')
            self.report({'ERROR'},f'AO bake failed: {exc}'); return {'CANCELLED'}

    def _finish(self,job):
        message=f'Baked AO to {job.name}: {job.total:,} sample sites on {len(job.jobs)} mesh(es)'
        job.close('Bake complete'); _redraw_baking()
        self.report({'INFO'},message); return {'FINISHED'}

    def modal(self,context,event):
        job=getattr(self,'_job',None)
        if job is None or job.finished: return {'CANCELLED'}
        if event.type=='ESC' and event.value=='PRESS':
            job.close('Bake cancelled'); _redraw_baking(); return {'CANCELLED'}
        if event.type!='TIMER':
            # Keep the originating window read-only during computation.
            return {'RUNNING_MODAL'}
        # Event.timer is not exposed in every supported Blender version.
        # When available, ignore other add-ons' timers; otherwise throttle by time.
        event_timer=getattr(event,'timer',None)
        if event_timer is not None and job.timer is not None and event_timer!=job.timer:
            return {'PASS_THROUGH'}
        try:
            if context.scene is None or context.scene.session_uid!=job.scene_uid:
                raise RuntimeError('Scene changed during bake')
            now=monotonic()
            if now-job.last_slice<.009: return {'PASS_THROUGH'}
            job.last_slice=now
            deadline=now+.008
            while monotonic()<deadline: next(job.generator)
            job.update()
            return {'PASS_THROUGH'}
        except StopIteration: return self._finish(job)
        except Exception as exc:
            job.close('Bake failed'); _redraw_baking()
            self.report({'ERROR'},f'AO bake failed: {exc}'); return {'CANCELLED'}

    def cancel(self,context):
        job=getattr(self,'_job',None)
        if job: job.close('Bake cancelled')


# Soft slider ranges; typed input can exceed these within RNA limits.
_SLIDERS={'distance':(0.00001,10.0),'intensity':(0,10),'samples':(4,512),'contrast':(.01,10),'bias':(.000001,.1),'smoothing':(0,1),'iterations':(1,20),'brightness':(-1,1),'falloff_power':(.01,5),'blend':(0,1)}
_INTS={'samples','iterations'}

_preview_states = {}
_preview_colors = {}

def preview_active(area):
    return bool(area and area.type == 'VIEW_3D' and area.spaces.active.as_pointer() in _preview_states)

def _restore_preview_key(key):
    state=_preview_states.pop(key,None)
    record=_preview_colors.pop(key,None)
    if record:
        mesh, original, original_index, render_index, temporary=record
        try:
            attrs=mesh.color_attributes
            if temporary:
                attr=attrs.get(temporary)
                if attr is not None: attrs.remove(attr)
            if original and attrs.get(original): attrs.active_color=attrs.get(original)
            else: attrs.active_color_index=original_index
            attrs.render_color_index=render_index
            mesh.update()
        except (ReferenceError, RuntimeError, TypeError, ValueError, AttributeError) as exc:
            print('Compact Material Editor preview restore:',exc)
    if state:
        space, values, owner=state
        for name, value in values.items():
            try: setattr(space.shading, name, value)
            except (ReferenceError, AttributeError, TypeError, RuntimeError, ValueError): pass


def restore_viewport_preview(area=None, owner=None):
    for key, (space, values, previous_owner) in list(_preview_states.items()):
        if area is not None and key != area.spaces.active.as_pointer(): continue
        if owner is not None and previous_owner is not owner: continue
        _restore_preview_key(key)


def toggle_viewport_preview(context, area, owner, attribute=None, channel="RGB"):
    if not area or area.type != 'VIEW_3D': return 'Open a 3D viewport'
    if preview_active(area):
        restore_viewport_preview(area); area.tag_redraw(); return ''
    ob=context.view_layer.objects.active
    if not ob or ob.type != 'MESH': return 'Select a mesh'
    mesh=ob.data
    if channel != 'RGB' and ob.mode != 'OBJECT': return 'Switch to Object Mode for isolated channel preview'
    if not mesh.is_editable: return 'Mesh is not editable'
    if channel not in {'RGB','R','G','B','A'}: return 'Unknown color channel'
    attrs=mesh.color_attributes
    if attribute and attrs.get(attribute) is None: return 'Attribute not on active mesh'
    # A mesh can expose only one active color attribute at a time. Transfer
    # ownership atomically rather than creating conflicting temporary attributes.
    for key, record in list(_preview_colors.items()):
        try: same_mesh=record[0].session_uid==mesh.session_uid
        except ReferenceError: same_mesh=False
        if same_mesh: _restore_preview_key(key)
    attr=attrs.get(attribute) if attribute else attrs.active_color
    if attr is None and len(attrs): attr=attrs[0]
    if attr is None: return 'Choose an existing color attribute first'
    space=area.spaces.active
    key=space.as_pointer()
    settings={'type':'SOLID','light':'FLAT','color_type':'VERTEX','show_shadows':False,'show_cavity':False,'show_object_outline':False,'show_specular_highlight':False,'show_xray':False}
    values={name:getattr(space.shading,name) for name in settings if hasattr(space.shading,name)}
    _preview_states[key]=(space,values,owner)
    try:
        original=attrs.active_color.name if attrs.active_color else None
        record=(mesh,original,attrs.active_color_index,attrs.render_color_index,None)
        _preview_colors[key]=record
        if channel != 'RGB':
            source=np.empty(len(attr.data)*4,dtype=np.float32)
            attr.data.foreach_get('color',source)
            values_channel=source.reshape(-1,4)[:,{'R':0,'G':1,'B':2,'A':3}[channel]]
            pixels=np.ones((len(values_channel),4),dtype=np.float32)
            pixels[:,:3]=np.clip(values_channel[:,None],0,1)
            temp=attrs.new(name='CME Preview (Temporary)',type='FLOAT_COLOR',domain=attr.domain)
            _preview_colors[key]=record[:-1]+(temp.name,)
            temp.data.foreach_set('color',pixels.ravel())
            attr=temp
        attrs.active_color=attr
        mesh.update()
        for name,value in settings.items():
            if name in values: setattr(space.shading,name,value)
    except Exception as exc:
        _restore_preview_key(key); return str(exc)
    area.tag_redraw(); return ''

def _attribute_names(context):
    active=context.view_layer.objects.active
    local=set()
    scene=set()
    for ob in context.scene.objects:
        if ob.type != 'MESH': continue
        names={a.name for a in ob.data.color_attributes if not a.name.startswith('CME Preview (Temporary)')}
        scene.update(names)
        if ob == active: local.update(names)
    return sorted(local,key=str.casefold), sorted(scene-local,key=str.casefold)

# Viewport-only floating overlay, matching the material grid palette.
class _BakingOverlay:
    def __init__(self, context):
        self.keys=(context.window.as_pointer(),context.window.screen.as_pointer(),context.area.as_pointer(),next(r.as_pointer() for r in context.area.regions if r.type=='WINDOW'))
        self.scene=context.scene
        self.scene_name=context.scene.name_full
        self.history_suspended=False
        self.position=tuple(self.scene.cme_baking_position)
        self.handle=None; self.drag=None; self.edit=None; self.buffer=''; self.advanced=False; self.bounds={}; self.shader=None; self.frame=(0,0,0,0); self.status=''; self.slide=None; self.scroll=0; self.preview_state=None; self.preview_channel="RGB"; self.preview_attribute=""; self.picker=None; self.picker_offset=0
    def live(self):
        from . import _find_live_area
        return _find_live_area(*self.keys,area_type='VIEW_3D')
    def history_prepare(self):
        self.history_suspended=True
        self.scene=None
        self.drag=self.edit=self.slide=self.picker=None
        self.bounds.clear()
        self.frame=(0,0,0,0)
        self.status=''
    def history_resume(self):
        live=self.live()
        if not live or live[1].scene.name_full!=self.scene_name:
            self.close(); return
        self.scene=live[1].scene
        self.history_suspended=False
    def restore_preview(self):
        restore_viewport_preview(owner=self)
    def toggle_preview(self,context,area):
        self.status=toggle_viewport_preview(context,area,self,self.preview_attribute or None,self.preview_channel)
    def change_preview(self,context,area):
        if preview_active(area): restore_viewport_preview(area)
        self.toggle_preview(context,area)
    def close(self, redraw=False):
        handle, self.handle = self.handle, None
        if self in _overlays: _overlays.remove(self)
        try:
            self.restore_preview()
        finally:
            if handle is not None:
                try: bpy.types.SpaceView3D.draw_handler_remove(handle,'WINDOW')
                except (ReferenceError, RuntimeError, ValueError): pass
        if redraw:
            live=self.live()
            if live: live[2].tag_redraw()
    def draw(self):
        if self.history_suspended or self.scene is None: return
        import gpu, blf
        from gpu_extras.batch import batch_for_shader
        from . import _grid_position
        live=self.live()
        if not live or bpy.context.area!=live[2] or bpy.context.region!=live[3] or bpy.context.window!=live[1]: return
        if bpy.context.scene!=self.scene: return
        r=live[3]; w=min(380,r.width); h=min((790 if self.advanced else 490),r.height)
        if w<180 or h<150: return
        x,y=_grid_position(r.width,r.height,w,h,self.position); self.frame=(x,y,w,h); self.bounds={}
        if self.shader is None: self.shader=gpu.shader.from_builtin('UNIFORM_COLOR')
        sh=self.shader
        def rect(a,b,c,d,ink):
            sh.bind(); sh.uniform_float('color',ink); batch_for_shader(sh,'TRI_FAN',{'pos':[(a,b),(a+c,b),(a+c,b+d),(a,b+d)]}).draw(sh)
        def text(a,b,t,size=12):
            blf.size(0,size); blf.color(0,.94,.94,.94,1); blf.position(0,a,b,0); blf.draw(0,str(t))
        def button(key,a,b,c,d,label,ink=(.20,.22,.25,1)):
            if b<y: return
            rect(a,b,c,d,ink); text(a+6,b+max(4,(d-12)/2),label); self.bounds[key]=(a,b,a+c,b+d)
        s=self.scene.cme_ao_bake; top=y+h
        old=(gpu.state.depth_test_get(),gpu.state.depth_mask_get(),gpu.state.blend_get())
        try:
            gpu.state.depth_test_set('NONE'); gpu.state.depth_mask_set(False); gpu.state.blend_set('ALPHA')
            rect(x,y,w,h,(.094,.094,.094,1)); text(x+9,top-16,'Drag to move',11); text(x+9,top-38,'Baking',15)
            button('CLOSE',x+w-30,top-44,28,25,'X',(.35,.15,.17,1)); self.bounds['MOVE']=(x,top-22,x+w,top)
            rect(x+4,top-70,w-8,22,(.19,.25,.34,1)); text(x+10,top-63,'Ambient Occlusion  /  Vertex Color')
            yy=top-96+self.scroll
            def field(key,label,value):
                nonlocal yy
                if y+151<=yy and yy+22<=top-71:
                    button('label_'+key,x+4,yy,108,22,label,(.19,.21,.24,1)); self.bounds.pop('label_'+key,None)
                    button(key,x+114,yy,w-118,22,self.buffer+'|' if self.edit==key else '' if key in _SLIDERS else str(value))
                    if key in _SLIDERS and self.edit!=key:
                        lo,hi=_SLIDERS[key]; fraction=max(0,min(1,(getattr(s,key)-lo)/(hi-lo)))
                        rect(x+114,yy,(w-118)*fraction,22,(.15,.34,.57,1)); text(x+120,yy+5,str(value))
                yy-=25
            ob=bpy.context.view_layer.objects.active
            field('attribute','Color Attribute',s.attribute+'  >'); field('channel','Channel',s.channel); field('distance','Distance',f'{s.distance:.4g} m'); field('intensity','Intensity',f'{s.intensity:.3f}'); field('samples','Samples',s.samples); field('smoothing','Smoothing',f'{s.smoothing:.2f}'); field('iterations','Smooth Passes',s.iterations)
            if y+151<=yy and yy+22<=top-71: button('selected_only',x+4,yy,w-8,22,'[x] All Selected Meshes' if s.selected_only else '[ ] All Selected Meshes')
            yy-=25
            if y+151<=yy and yy+22<=top-71: button('ADV',x+4,yy,w-8,22,('−' if self.advanced else '+')+' Advanced')
            yy-=25
            if self.advanced:
                field('smooth_mode','Corner Smooth',{'FACE':'Per Face','CONNECTED':'Connected Surface','SHARP':'Preserve Sharp Edges'}[s.smooth_mode]); field('scope','Occluders',s.scope); field('contrast','Contrast',f'{s.contrast:.3f}'); field('bias','Ray Bias',f'{s.bias:.4g}'); field('domain','New Domain',s.domain); field('storage','New Storage',s.storage); field('brightness','Brightness',f'{s.brightness:.2f}'); field('falloff_power','Falloff Power',f'{s.falloff_power:.2f}'); field('blend','Bake Mix',f'{s.blend:.2f}')
                if y+151<=yy and yy+22<=top-71: button('falloff',x+4,yy,(w-10)/2,22,('[x]' if s.falloff else '[ ]')+' Falloff'); button('invert',x+5+(w-10)/2,yy,(w-10)/2,22,('[x]' if s.invert else '[ ]')+' Invert'); yy-=25
            status=self.status or _last_bake_status
            if _active_job is not None:
                job=_active_job
                elapsed=monotonic()-job.started
                pct=min(99,100*job.done/max(1,job.total))
                eta=max(0,elapsed*(job.total-job.done)/job.done) if job.done else 0
                status=f'{job.phase}: {pct:.0f}%' + (f' | ~{eta:.0f}s left' if job.done and job.done<job.total else '')
            if status: text(x+8,y+134,status[:48],11)
            names=[a.name for a in ob.data.color_attributes if not a.name.startswith('CME Preview (Temporary)')] if ob and ob.type=='MESH' else []
            source=self.preview_attribute or s.attribute
            if not self.preview_attribute and source not in names: source=names[0] if names else 'No color attribute'
            button('PREVIEW_ATTR',x+4,y+111,w-8,22,'Preview: '+source[:38]+'  >')
            bw=(w-16)/5
            for i,ch in enumerate(('RGB','R','G','B','A')):
                button('PREVIEW_'+ch,x+4+i*(bw+2),y+84,bw,23,ch,(.15,.34,.57,1) if self.preview_channel==ch else (.20,.22,.25,1))
            button('PREVIEW',x+4,y+34,w-8,22,'Vertex Color Preview: '+('ON' if preview_active(live[2]) else 'OFF'),(.15,.34,.57,1) if preview_active(live[2]) else (.20,.22,.25,1))
            button('BAKE',x+4,y+5,w-8,27,('Baking — Esc to cancel' if _active_job is not None else 'Bake Ambient Occlusion'),(.17,.34,.25,1) if ob and ob.type=='MESH' and ob.mode=='OBJECT' else (.22,.22,.22,1))
            if self.picker:
                local,others=_attribute_names(bpy.context)
                entries=[(n,True) for n in local]+[(n,False) for n in others]
                rows=max(1,min(9,int((h-80)//25)))
                self.picker_offset=max(0,min(self.picker_offset,max(0,len(entries)-rows)))
                py=top-46; px=x+8; pw=w-16
                rect(px,py-(rows+1)*25-5,pw,(rows+1)*25+5,(.09,.10,.12,1))
                self.bounds.clear()
                button('PICK_CANCEL',px,py-25,pw-32,24,'Choose color attribute')
                button('PICK_CANCEL_X',px+pw-30,py-25,30,24,'X')
                for i,(name,available) in enumerate(entries[self.picker_offset:self.picker_offset+rows]):
                    label=name[:32]+('' if available else ' [scene]')
                    button(('PICK',name),px,py-50-i*25,pw,24,label,(.20,.22,.25,1) if available else (.15,.16,.18,1))
                if not entries: text(px+6,py-43,'No color attributes in scene',11)
        finally:
            gpu.state.depth_test_set(old[0]); gpu.state.depth_mask_set(old[1]); gpu.state.blend_set(old[2])
    def modal(self,context,event):
        from . import _grid_drag_position
        if self.history_suspended or _active_job is not None: return {'PASS_THROUGH'}
        live=self.live()
        if self.handle is None or not live or context.scene!=self.scene: self.close(); return {'CANCELLED'}
        _,win,area,r=live
        if context.window!=win: return {'PASS_THROUGH'}
        x,y=event.mouse_x-r.x,event.mouse_y-r.y; a,b,w,h=self.frame; s=self.scene.cme_ao_bake
        inside=context.area==area and a<=x<=a+w and b<=y<=b+h
        if self.edit:
            if event.value=='PRESS':
                if event.type in {'RET','NUMPAD_ENTER'}:
                    try:
                        key=self.edit; val=self.buffer.strip(); setattr(s,key,val if key=='attribute' else int(float(val)) if key in _INTS else float(val))
                    except (ValueError,TypeError,OverflowError): pass
                    self.edit=None
                elif event.type=='ESC': self.edit=None
                elif event.type=='BACK_SPACE': self.buffer=self.buffer[:-1]
                elif event.type=='LEFTMOUSE': self.edit=None
                elif event.unicode and event.unicode.isprintable(): self.buffer+=event.unicode
                area.tag_redraw()
            return {'RUNNING_MODAL'}
        if self.slide:
            key, start, initial, width = self.slide
            if event.type in {'MOUSEMOVE','INBETWEEN_MOUSEMOVE'}:
                lo,hi=_SLIDERS[key]; value=initial+(x-start)*(hi-lo)/max(1,width)*(.1 if event.shift else 1)
                value=max(lo,value); setattr(s,key,round(value) if key in _INTS else value); area.tag_redraw()
            elif event.type=='LEFTMOUSE' and event.value=='RELEASE': self.slide=None
            return {'RUNNING_MODAL'}
        if self.drag:
            if event.type in {'MOUSEMOVE','INBETWEEN_MOUSEMOVE'}:
                ox,oy,px,py=self.drag; self.position=_grid_drag_position(r.width,r.height,w,h,px+x-ox,py+y-oy,self.position); self.scene.cme_baking_position=self.position; area.tag_redraw()
            elif event.type=='LEFTMOUSE' and event.value=='RELEASE': self.drag=None
            return {'RUNNING_MODAL'}
        if self.picker:
            if event.type=='ESC' and event.value=='PRESS': self.picker=None; area.tag_redraw(); return {'RUNNING_MODAL'}
            if event.type in {'WHEELUPMOUSE','WHEELDOWNMOUSE'} and inside:
                self.picker_offset=max(0,self.picker_offset+(1 if event.type=='WHEELDOWNMOUSE' else -1)); area.tag_redraw(); return {'RUNNING_MODAL'}
            if event.type=='LEFTMOUSE' and event.value=='PRESS':
                key=next((k for k,(l,d,rr,t) in self.bounds.items() if l<=x<=rr and d<=y<=t),None) if inside else None
                if isinstance(key,tuple) and key[0]=='PICK':
                    if self.picker=='attribute': s.attribute=key[1]
                    else:
                        self.preview_attribute=key[1]; self.change_preview(context,area)
                self.picker=None; area.tag_redraw(); return {'RUNNING_MODAL'}
            if inside: return {'RUNNING_MODAL'}
        if not inside: return {'PASS_THROUGH'}
        if event.type in {'WHEELUPMOUSE','WHEELDOWNMOUSE'}:
            self.scroll=max(0,min(max(0,(790 if self.advanced else 490)-h),self.scroll+(25 if event.type=='WHEELDOWNMOUSE' else -25))); area.tag_redraw(); return {'RUNNING_MODAL'}
        if event.type=='LEFTMOUSE' and event.value=='PRESS':
            key=next((k for k,(l,d,rr,t) in self.bounds.items() if l<=x<=rr and d<=y<=t),None)
            if key=='CLOSE': self.close(); return {'FINISHED'}
            if key=='MOVE': self.drag=(x,y,a,b)
            elif key=='ADV': self.advanced=not self.advanced; self.scroll=0
            elif key=='PREVIEW': self.toggle_preview(context,area)
            elif key=='PREVIEW_ATTR': self.picker='preview'; self.picker_offset=0
            elif key in {'PREVIEW_RGB','PREVIEW_R','PREVIEW_G','PREVIEW_B','PREVIEW_A'}:
                self.preview_channel=key.split('_')[1]; self.change_preview(context,area)
            elif key=='BAKE':
                self.status=''
                if bpy.ops.cme.bake_ao.poll(): bpy.ops.cme.bake_ao('EXEC_DEFAULT')
            elif key in {'selected_only','falloff','invert'}: setattr(s,key,not getattr(s,key))
            elif key in {'channel','scope','domain','storage','smooth_mode'}:
                options={'channel':['RGB','Red','Green','Blue','Alpha'],'scope':['SELF','SELECTED','SCENE'],'domain':['POINT','CORNER'],'storage':['FLOAT_COLOR','BYTE_COLOR'],'smooth_mode':['FACE','CONNECTED','SHARP']}[key]; setattr(s,key,options[(options.index(getattr(s,key))+1)%len(options)])
            elif key=='attribute' and not event.ctrl: self.picker='attribute'; self.picker_offset=0
            elif key in _SLIDERS and not event.ctrl: self.slide=(key,x,getattr(s,key),self.bounds[key][2]-self.bounds[key][0])
            elif key=='attribute' or key in _SLIDERS: self.edit=key; self.buffer='' 
            area.tag_redraw(); return {'RUNNING_MODAL'}
        if event.type in {'LEFTMOUSE','RIGHTMOUSE','WHEELUPMOUSE','WHEELDOWNMOUSE','MIDDLEMOUSE'}: return {'RUNNING_MODAL'}
        return {'PASS_THROUGH'}


def close_overlays():
    cancel_active_bake()
    for overlay in list(_overlays): overlay.close()
    restore_viewport_preview()


class CME_OT_open_baking(bpy.types.Operator):
    bl_idname='cme.open_baking'; bl_label='Open Baking Window'
    bl_description='Open movable Baking overlay inside the 3D viewport'
    @classmethod
    def poll(cls,context): return bool(context.window and context.area and context.area.type=='VIEW_3D')
    def execute(self,context):
        for overlay in list(_overlays):
            if not overlay.live(): overlay.close()
            elif overlay.keys[2]==context.area.as_pointer(): overlay.close(redraw=True); return {'FINISHED'}
        state=_BakingOverlay(context); self._state=state
        try:
            state.handle=bpy.types.SpaceView3D.draw_handler_add(state.draw,(),'WINDOW','POST_PIXEL'); _overlays.append(state)
            if context.window_manager.modal_handler_add(self) is False: raise RuntimeError('Cannot register Baking overlay')
            context.area.tag_redraw()
        except Exception as exc:
            state.close(); self.report({'ERROR'},str(exc)); return {'CANCELLED'}
        return {'RUNNING_MODAL'}
    def modal(self,context,event):
        try: return self._state.modal(context,event)
        except Exception as exc:
            self._state.close(); self.report({'ERROR'},str(exc)); return {'CANCELLED'}
    def cancel(self,context): self._state.close()

classes=(CME_AO_Settings,CME_OT_bake_ao,CME_OT_open_baking)

_registered_classes = []
_registered_props = []


def register():
    if _registered_classes: return
    try:
        for cls in classes:
            bpy.utils.register_class(cls)
            _registered_classes.append(cls)
        bpy.types.Scene.cme_ao_bake=PointerProperty(type=CME_AO_Settings)
        _registered_props.append('cme_ao_bake')
        bpy.types.Scene.cme_baking_position=bpy.props.FloatVectorProperty(size=2,default=(.04,.35),min=0,max=1)
        _registered_props.append('cme_baking_position')
    except Exception:
        unregister()
        raise


def unregister():
    close_overlays()
    for name in reversed(_registered_props):
        if hasattr(bpy.types.Scene,name): delattr(bpy.types.Scene,name)
    _registered_props.clear()
    for cls in reversed(_registered_classes): bpy.utils.unregister_class(cls)
    _registered_classes.clear()
