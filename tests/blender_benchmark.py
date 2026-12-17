# SPDX-License-Identifier: GPL-3.0-or-later
"""Run inside Blender: blender -b --factory-startup --python-exit-code 1 -P tests/blender_benchmark.py."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from blender_runtime import cme, bpy, bmesh
import math
from statistics import median
from time import perf_counter

def benchmark(label, fn, repetitions=5):
    fn()
    times=[]
    for _ in range(repetitions):
        start=perf_counter()
        fn()
        times.append((perf_counter()-start)*1000)
    print(f"BENCH {label}: {median(times):.3f} ms (median of {repetitions})",flush=True)

cme.register()
bm=bmesh.new()
center=bm.verts.new((0,0,0))
rim=[bm.verts.new((math.cos(i*math.tau/1800),math.sin(i*math.tau/1800),0)) for i in range(1800)]
faces=[bm.faces.new((center,rim[i],rim[(i+1)%len(rim)])) for i in range(len(rim))]
def fan():
    assert len(cme._linked_faces([faces[0]]))==len(faces)
benchmark("linked 1800-face fan",fan)
bm.free()
bm=bmesh.new()
bmesh.ops.create_grid(bm,x_segments=225,y_segments=225,size=1)
bm.faces.ensure_lookup_table()
def grid():
    assert len(cme._linked_faces([bm.faces[0]]))==len(bm.faces)
benchmark("linked 50625-face grid",grid)
mesh=bpy.data.meshes.new("Benchmark grid")
bm.to_mesh(mesh)
bm.free()
def smoothing():
    pairs=cme.bake_ao._smooth_pairs(mesh,'CORNER','FACE')
    assert len(pairs)==len(mesh.loops)
benchmark("AO FACE adjacency 202500 corners",smoothing)
for i in range(7500):
    bpy.data.materials.new(f"Benchmark Material {i:05d}")
scene=bpy.context.scene
scene.cme_project_scope=True
scene.cme_search='07499'
def search():
    assert len(cme.filtered(scene))==1
benchmark("project search 7500 materials",search,15)
cme.unregister()
