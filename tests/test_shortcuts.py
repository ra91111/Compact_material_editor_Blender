# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure Python regression tests for bindings, conflict detection and migration."""
import ast
from pathlib import Path
from types import SimpleNamespace as NS
source=ast.parse((Path(__file__).resolve().parents[1]/'__init__.py').read_text())
constants={'_SHORTCUT_FIELDS','_SHORTCUT_TARGETS','_SHORTCUT_LABELS','_SHORTCUT_OPS','_SHORTCUT_DEFAULTS','_LEGACY_GRID_OPS','_shortcut_notices','_GRID_KEYS','_editing_editor_shortcut','_addon_keymaps','_GLOBAL_SHORTCUT_MAPS','_VIEW3D_MODE_MAPS','_NODE_MODE_MAPS'}
functions={'_shortcut_binding','_shortcut_conflict','_shortcut_text','_apply_shortcut','_restore_grid_binding','_register_keymaps','_unregister_keymaps','_native_shortcut_conflict','_migrate_shortcut_preferences','_refresh_keyconfigs','_shortcut_map_applies','_effective_shortcut_status'}
nodes=[n for n in source.body if (isinstance(n,ast.FunctionDef) and n.name in functions) or (isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id in constants for t in n.targets))]
class Items(list):
 def new(self,op,key,event,**kwargs):
  defaults=dict(ctrl=False,shift=False,alt=False,oskey=False,any=False,hyper=0,key_modifier='NONE',active=True)
  defaults.update(kwargs)
  item=NS(idname=op,type=key,value=event,**defaults);self.append(item);return item
class Maps(dict):
 def __iter__(self): return iter(self.values())
 def new(self,name,space_type='EMPTY',**kwargs):
  if name not in self:self[name]=NS(name=name,space_type=space_type,is_modal=False,keymap_items=Items())
  return self[name]
class Prefs(NS):
 def is_property_set(self,name):return name in self.explicit
km=Maps();user=Maps(); updates=[]
configs=NS(addon=NS(keymaps=km),user=NS(keymaps=user),active=NS(keymaps=Maps()),update=lambda **kwargs:updates.append(kwargs))
prefs=Prefs(shortcut_defaults_migrated=False,shortcut_shift_defaults_migrated=False,explicit=set())
ns={'cme_prefs':lambda:prefs,'bpy':NS(context=NS(window_manager=NS(keyconfigs=configs)))}
exec(compile(ast.Module(body=nodes,type_ignores=[]),'test','exec'),ns)
for prefix,binding in ns['_SHORTCUT_DEFAULTS'].items():
 for field,val in zip(ns['_SHORTCUT_FIELDS'],binding):setattr(prefs,prefix+'_'+field,val)
register=ns['_register_keymaps'];unregister=ns['_unregister_keymaps'];register()
assert len(ns['_addon_keymaps'])==7
assert all(kmi.ctrl and kmi.alt for _,kmi in ns['_addon_keymaps'])
assert [item.type for item in km['3D View'].keymap_items]==['M','U','E','B']
assert all(item.idname!='cme.open_baking' for item in km['Node Editor'].keymap_items)
assert km['3D View'].keymap_items[-1].shift
print('PASS four default bindings, seven scoped keymap entries')
unregister();native=user.new('3D View',space_type='VIEW_3D').keymap_items.new('view3d.clear_render_border','B','PRESS',ctrl=True,alt=True)
register();assert len(ns['_addon_keymaps'])==7;assert native.active
unregister();conflict=user['3D View'].keymap_items.new('other.command','M','PRESS',ctrl=True,alt=True,shift=True)
register();assert len(ns['_addon_keymaps'])==6 and 'grid' in ns['_shortcut_notices'];assert conflict.active
assert not any(item.idname=='cme.open_material_grid' for item in km['3D View'].keymap_items)
assert any(item.idname=='cme.open_material_grid' for item in km['Node Editor'].keymap_items)
print('PASS default conflict protection without editing existing shortcuts')
unregister(); user.clear()
window=user.new('Window').keymap_items
window.new('screen.userpref_show','U','PRESS',ctrl=True,alt=True)
user.new('Unrelated Editor').keymap_items.new('other.command','M','PRESS',ctrl=True,shift=True,alt=True)
register();assert len(ns['_addon_keymaps'])==7
assert all(kmi.shift for _,kmi in ns['_addon_keymaps'])
print('PASS native Preferences binding and unrelated EMPTY map do not suppress new defaults')
unregister();user.clear()
window=user.new('Window').keymap_items
native=window.new('screen.userpref_show','U','PRESS',ctrl=True,alt=True,shift=True)
register();assert len(ns['_addon_keymaps'])==5 and native.active
assert 'uv' in ns['_shortcut_notices']
print('PASS genuine global conflict remains protected')
unregister();user.clear()
items=user.new('3D View',space_type='VIEW_3D').keymap_items
native=items.new('other.operator','M','PRESS',is_user_defined=True)
cme=items.new('cme.grid_single_key','K','PRESS',is_user_defined=True)
other_cme=items.new('cme.open_uv_window','J','PRESS',is_user_defined=True)
register()
originals={ (m.name,i.idname):i for m,i in ns['_addon_keymaps'] }
ns['_restore_grid_binding'](None,'F8',reset_prefixes=('grid',))
assert len(ns['_addon_keymaps'])==7
assert all(originals[m.name,i.idname] is i for m,i in ns['_addon_keymaps'])
assert all(i.type=='F8' for m,i in ns['_addon_keymaps'] if i.idname=='cme.open_material_grid')
assert list(items)==[native,cme,other_cme]
assert cme.type=='K' and other_cme.type=='J'
ns['_restore_grid_binding'](None,'M')
assert all(originals[m.name,i.idname] is i for m,i in ns['_addon_keymaps'])
print('PASS in-place binding changes retain native identities and never edit user keymaps')
unregister();user.clear()
prefs.shortcut_shift_defaults_migrated=False;prefs.shortcut_defaults_migrated=False;prefs.grid_key='K';prefs.explicit={'grid_key'};ns['_migrate_shortcut_preferences'](prefs)
assert prefs.grid_key=='K' and not prefs.grid_ctrl and not prefs.grid_alt and not prefs.grid_shift
prefs.shortcut_shift_defaults_migrated=False;prefs.shortcut_defaults_migrated=False;prefs.uv_key='NONE';prefs.explicit={'uv_key'};ns['_migrate_shortcut_preferences'](prefs);assert prefs.uv_key=='NONE'
print('PASS saved custom key and explicit unassigned migration')
reports=[];operator=NS(key='M',ctrl=True,shift=True,alt=False,oskey=False,report=lambda level,text:reports.append(text))
apply=ns['_apply_shortcut']; assert apply(operator,None,'grid')=={'FINISHED'}
assert len(ns['_addon_keymaps'])==5
assert all(item.ctrl and item.shift and not item.alt and item.type=='M' for _,item in ns['_addon_keymaps'] if item.idname=='cme.open_material_grid')
assert apply(operator,None,'uv')=={'CANCELLED'} and prefs.uv_key=='NONE'
operator.alt=True;assert apply(operator,None,'uv')=={'FINISHED'};assert len(ns['_addon_keymaps'])==7
operator.oskey=True;assert apply(operator,None,'shader')=={'FINISHED'};assert len(ns['_addon_keymaps'])==7
operator.key='NONE';assert apply(operator,None,'grid')=={'FINISHED'};assert len(ns['_addon_keymaps'])==5
assert updates
unregister();assert all(not x.keymap_items for x in km.values());print('PASS modifiers, duplicate protection, immediate refresh, removal and cleanup')

# Ensure the default grid key points at the modal operator itself, not the old wrapper.
classes={n.name:n for n in source.body if isinstance(n,ast.ClassDef)}
grid=classes['CME_OT_grid']
assert any(isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='bl_idname' for t in n.targets) and ast.literal_eval(n.value)==ns['_SHORTCUT_OPS']['grid'] for n in grid.body)
assert any(isinstance(n,ast.FunctionDef) and n.name=='modal' for n in grid.body)
assert 'CME_OT_legacy_grid' in classes and 'CME_OT_grid_single_key' in classes
print('PASS direct modal operator registration and legacy aliases')
