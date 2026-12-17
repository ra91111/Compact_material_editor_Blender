# SPDX-License-Identifier: GPL-3.0-or-later
"""Standalone regressions for bounded draw cache and linked traversal."""
import ast
from collections import OrderedDict
from pathlib import Path

source=ast.parse((Path(__file__).resolve().parents[1]/'__init__.py').read_text())
names={'_cached_draw_batch','_fit_grid_label','_linked_faces'}
functions=[n for n in source.body if isinstance(n,ast.FunctionDef) and n.name in names]
ns={'_DRAW_BATCH_LIMIT':2048}
exec(compile(ast.Module(body=functions,type_ignores=[]),'test','exec'),ns)

cache=OrderedDict()
calls=[]
def make(k):
    calls.append(k)
    return object()
get=lambda k: ns['_cached_draw_batch'](cache,k,lambda:make(k),limit=2)
a=get('a'); b=get('b')
assert get('a') is a
get('c')
assert list(cache)==['a','c'] and calls==['a','b','c']
assert get('b') is not b and len(cache)==2
print('PASS draw geometry reused; LRU bounded and evicts cold entries')

calls.clear()
def measure(label):
    calls.append(label)
    return len(label)
assert ns['_fit_grid_label']('A'*256,24,measure)=='A'*24
assert len(calls)<=10, len(calls)
assert ns['_fit_grid_label']('ABC',0,measure)==''
assert ns['_fit_grid_label']('ABC',3,measure)=='ABC'
print('PASS label fitting avoids repeated linear truncation')

class Vert:
    def __init__(self):
        self.faces=[]
        self.accesses=0
    @property
    def link_faces(self):
        self.accesses+=1
        return self.faces
class Face:
    def __init__(self,vertices,hide=False):
        self.verts=vertices
        self.hide=hide
        for v in vertices:
            v.faces.append(self)
v=[Vert() for _ in range(5)]
a=Face([v[0],v[1]])
b=Face([v[0],v[2]])
c=Face([v[0],v[3]],hide=True)
d=Face([v[3],v[4]])
assert ns['_linked_faces']([a])=={a,b}
assert v[0].accesses==1 and v[3].accesses==0
assert ns['_linked_faces']([a,d])=={a,b,d}
print('PASS linked traversal skips hidden bridges and visits vertex fans once')
