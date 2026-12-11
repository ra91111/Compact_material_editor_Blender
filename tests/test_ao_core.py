# SPDX-License-Identifier: GPL-3.0-or-later
# Focused tests using stand-ins for Blender RNA collections; no Blender runtime required.
import ast, numpy as np, math
from types import SimpleNamespace as NS
from pathlib import Path
source=(Path(__file__).resolve().parents[1]/'bake_ao.py').read_text(); tree=ast.parse(source)
names={'_array','_smooth_pairs','_smooth_pairs_steps','_smooth_steps','_commit','_samples'}
ns={'np':np,'math':math};exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names],type_ignores=[]),'test','exec'),ns)
class Coll(list):
 def foreach_get(self,p,o): o[:]=np.asarray([getattr(x,p) for x in self]).ravel()
mesh=NS(edges=Coll([NS(vertices=v,use_edge_sharp=(i==1)) for i,v in enumerate([(0,1),(1,2),(2,0),(1,3),(3,2)])]),loops=Coll([NS(vertex_index=v,edge_index=e) for v,e in [(0,0),(1,1),(2,2),(2,1),(1,3),(3,4)]]),polygons=[NS(loop_start=0,loop_total=3),NS(loop_start=3,loop_total=3)],corner_normals=Coll([NS(vector=(0,0,1)) for _ in range(6)]))
for mode,expected in [('FACE',6),('CONNECTED',8),('SHARP',6)]:
 pairs=ns['_smooth_pairs'](mesh,'CORNER',mode);assert len(pairs)==expected,(mode,pairs)
 g=ns['_smooth_steps'](pairs,np.array([0,0,0,1,1,1],np.float32),1,1)
 try:
  while True: next(g)
 except StopIteration as e: values=e.value
 assert (values[:3].max()>0)==(mode=='CONNECTED'),(mode,values)
 print('PASS smoothing',mode)
mesh.edges[1].use_edge_sharp=False
assert len(ns['_smooth_pairs'](mesh,'CORNER','SHARP'))==8
mesh.corner_normals[3].vector=(0,1,0)
assert len(ns['_smooth_pairs'](mesh,'CORNER','SHARP'))==7
print('PASS normal-boundary and shared-edge smoothing')
class Data:
 def __init__(self,a,fail=False): self.a=np.array(a,dtype=np.float32);self.fail=fail
 def __len__(self):return len(self.a)
 def foreach_get(self,p,o):o[:]=self.a.ravel()
 def foreach_set(self,p,o):
  if self.fail: self.fail=False;raise RuntimeError('simulated write failure')
  self.a[:]=o.reshape(-1,4)
class Attrs(dict):
 def __init__(self,a=None):
  super().__init__();self.active_color=a;self.active_color_index=0;self.render_color_index=0
  if a:self[a.name]=a
 def new(self,name,type,domain):
  a=NS(name=name,domain=domain,data=Data([[1,1,1,1],[1,1,1,1]]));self[name]=a;return a
 def remove(self,a):del self[a.name]
def ob(existing=True,fail=False):
 a=NS(name='AO',domain='POINT',data=Data([[.1,.2,.3,.4],[.5,.6,.7,.8]],fail)) if existing else None
 attrs=Attrs(a);mesh=NS(color_attributes=attrs,attributes=attrs,is_editable=True,users=1,update=lambda:None)
 return NS(data=mesh,mode='OBJECT',name='Mesh')
s=NS(channel='Red',blend=1,storage='FLOAT_COLOR');o=ob();original=o.data.color_attributes['AO'].data.a.copy();v=np.array([.8,.9]);ns['_commit']([(o,v,'POINT')],'AO',s)
a=o.data.color_attributes['AO'].data.a;assert np.allclose(a[:,0],v) and np.array_equal(a[:,1:],original[:,1:]);print('PASS channel isolation')
for existing in (True,False):
 o1=ob(existing);o2=ob(True,True);original=o1.data.color_attributes['AO'].data.a.copy() if existing else None
 try:ns['_commit']([(o1,v,'POINT'),(o2,v,'POINT')],'AO',s)
 except RuntimeError as e:assert 'simulated' in str(e),e
 else:raise AssertionError('failure expected')
 if existing: assert np.array_equal(o1.data.color_attributes['AO'].data.a,original)
 else: assert 'AO' not in o1.data.color_attributes
 print('PASS transactional rollback', 'existing' if existing else 'new attribute')
assert len(ns['_samples'](64))==64 and all(abs(sum(x*x for x in d)-1)<1e-8 for d in ns['_samples'](64));print('PASS sample directions')
# Clique aggregation must match explicit pairwise non-manifold smoothing.
from itertools import combinations
ids=np.arange(128,dtype=np.int32)
values=np.random.default_rng(42).random(len(ids)).astype(np.float32)
def drain(gen):
 while True:
  try:next(gen)
  except StopIteration as e:return e.value
pairs=np.array(list(combinations(ids,2)),dtype=np.int32)
a=drain(ns['_smooth_steps'](pairs,values,.7,3))
b=drain(ns['_smooth_steps'](np.empty((0,2),dtype=np.int32),values,.7,3,[ids]))
assert np.allclose(a,b,atol=1e-6);print('PASS non-manifold clique smoothing equivalence')
