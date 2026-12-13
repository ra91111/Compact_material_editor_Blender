# SPDX-License-Identifier: GPL-3.0-or-later
"""Mock tests for deferred dispatch; not a Blender undo integration test."""
import ast
from pathlib import Path
from types import SimpleNamespace as NS
from contextlib import nullcontext
source=ast.parse((Path(__file__).resolve().parents[1]/'__init__.py').read_text())
cls=next(n for n in source.body if isinstance(n,ast.ClassDef) and n.name=='_GridRuntime')
methods=[n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name in {'queue_edit','cancel_pending_edits'}]
callbacks=[]; calls=[]
class Op:
    def poll(self): return True
    def __call__(self,*args,**kwargs): calls.append((args,kwargs)); return {'FINISHED'}
timers=NS(register=lambda f,**kw:callbacks.append(f),is_registered=lambda f:f in callbacks,unregister=lambda f:callbacks.remove(f))
ns={'bpy':NS(app=NS(timers=timers),context=NS(temp_override=lambda **kw:nullcontext()),ops=NS(cme=NS(drop_material=Op()))),'_history_in_progress':False}
exec(compile(ast.Module(body=methods,type_ignores=[]),'test','exec'),ns)
grid=NS(closed=False,history_suspended=False,scene_name='Scene',live_context=lambda:(None,NS(scene=NS(name_full='Scene')),None,None),redraw=lambda:None)
for name in ('queue_edit','cancel_pending_edits'): setattr(grid,name,ns[name].__get__(grid))
grid.queue_edit('drop_material','EXEC_DEFAULT',material_name='A'); grid.queue_edit('drop_material','EXEC_DEFAULT',material_name='B')
assert not calls
while callbacks: callbacks.pop(0)()
assert calls==[(('EXEC_DEFAULT',True),{'material_name':'A'}),(('EXEC_DEFAULT',True),{'material_name':'B'})]
assert not grid._pending_edits
print('PASS independent deferred dispatch with explicit native undo')
grid.queue_edit('drop_material'); grid.cancel_pending_edits(); assert not callbacks
print('PASS pending callbacks cancelled on cleanup')
grid.queue_edit('drop_material'); grid.history_suspended=True; callbacks.pop(0)(); assert len(calls)==2
print('PASS suspended history blocks pending edits')
