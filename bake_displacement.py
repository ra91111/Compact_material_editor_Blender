# SPDX-License-Identifier: GPL-3.0-or-later
"""Evaluate supported scalar displacement graphs on mesh corners."""
import numpy as np


def displacement_values(mesh, mat, corners, vertices, uv, image_cache):
    tree = mat.node_tree
    outputs = [n for n in tree.nodes if n.type == 'OUTPUT_MATERIAL' and n.is_active_output]
    output = next((n for n in outputs if n.target == 'ALL'), outputs[0] if outputs else None)
    if not output or not output.inputs['Displacement'].is_linked:
        return None
    disp = output.inputs['Displacement'].links[0].from_node
    if disp.type != 'DISPLACEMENT':
        raise ValueError(f'{mat.name}: unsupported displacement graph')
    cache = {}
    def scalar(a):
        a = np.asarray(a)
        return a[..., :3].mean(axis=-1) if a.ndim == 2 else a
    def inp(s):
        if s.is_linked:
            return evaluate(s.links[0].from_socket)
        return float(s.default_value)
    def evaluate(s):
        key = s.as_pointer()
        if key in cache: return cache[key]
        n = s.node; typ = n.type
        if typ == 'VALUE': out = float(s.default_value)
        elif typ == 'VERTEX_COLOR':
            attr = mesh.color_attributes.get(n.layer_name)
            if attr is None: raise ValueError(f'Missing vertex color attribute: {n.layer_name}')
            if attr.domain not in {'POINT','CORNER'}: raise ValueError('Unsupported color attribute domain')
            a = np.empty(len(attr.data)*4, dtype=np.float32)
            attr.data.foreach_get('color', a)
            a = a.reshape(-1,4)[vertices if attr.domain == 'POINT' else corners]
            out = a[:,3] if s.name == 'Alpha' else a
        elif typ == 'SEPARATE_COLOR' and n.mode == 'RGB':
            out = evaluate(n.inputs[0].links[0].from_socket)[:, {'Red':0,'Green':1,'Blue':2}[s.name]]
        elif typ == 'TEX_IMAGE':
            image = n.image
            if image is None or image.source not in {'FILE','GENERATED'} or n.projection != 'FLAT':
                raise ValueError('Only ordinary 2D image textures are supported (no UDIM, movies or procedural mapping)')
            def mapped_uv(socket, depth=0):
                if depth > 16: raise ValueError('UV mapping chain too complex')
                if not socket.is_linked: return uv
                link = socket.links[0]; node = link.from_node
                if node.type == 'UVMAP':
                    if not node.uv_map: return uv
                    layer = mesh.uv_layers.get(node.uv_map)
                    if layer is None: raise ValueError('Missing UV map: '+node.uv_map)
                    arr = np.empty(len(mesh.loops)*2, dtype=np.float32)
                    layer.data.foreach_get('uv', arr)
                    return arr.reshape(-1,2)[corners]
                if node.type == 'TEX_COORD' and link.from_socket.name == 'UV': return uv
                if node.type == 'MAPPING' and node.vector_type == 'POINT':
                    if any(node.inputs[k].is_linked for k in ('Scale','Rotation','Location')):
                        raise ValueError('Linked mapping parameters are not supported')
                    sx, sy, sz = node.inputs['Scale'].default_value
                    rx, ry, rz = node.inputs['Rotation'].default_value
                    tx, ty, tz = node.inputs['Location'].default_value
                    if abs(rx)>1e-7 or abs(ry)>1e-7 or abs(tz)>1e-7:
                        raise ValueError('Only planar UV Mapping transforms are supported')
                    coords = mapped_uv(node.inputs['Vector'], depth+1)
                    x,y = coords[:,0]*sx, coords[:,1]*sy
                    c,d = np.cos(rz), np.sin(rz)
                    return np.column_stack((c*x-d*y+tx,d*x+c*y+ty))
                raise ValueError('Displacement conversion requires supported UV mapping')
            sample_uv = mapped_uv(n.inputs['Vector'])
            ik = image.as_pointer()
            if ik not in image_cache:
                w,h = image.size[:]
                if not w or not h: raise ValueError(f'Image unavailable: {image.name}')
                if len(image.pixels) != w*h*4: raise ValueError(f'Unsupported image buffer: {image.name}')
                a = np.empty(w*h*4, dtype=np.float32); image.pixels.foreach_get(a)
                image_cache[ik] = a.reshape(h,w,4)
            a = image_cache[ik]; h,w = a.shape[:2]
            x=sample_uv[:,0]*w-.5; y=sample_uv[:,1]*h-.5
            def fetch(ix,iy):
                if n.extension == 'REPEAT': return a[iy%h,ix%w]
                if n.extension == 'EXTEND': return a[np.clip(iy,0,h-1),np.clip(ix,0,w-1)]
                if n.extension == 'CLIP':
                    valid=(ix>=0)&(ix<w)&(iy>=0)&(iy<h)
                    return a[np.clip(iy,0,h-1),np.clip(ix,0,w-1)]*valid[:,None]
                raise ValueError('Unsupported texture extension: '+n.extension)
            if n.interpolation == 'Closest': out=fetch(np.floor(x+.5).astype(np.int64),np.floor(y+.5).astype(np.int64))
            elif n.interpolation == 'Linear':
                ix=np.floor(x).astype(np.int64); iy=np.floor(y).astype(np.int64)
                fx=(x-ix)[:,None]; fy=(y-iy)[:,None]
                out=(fetch(ix,iy)*(1-fx)+fetch(ix+1,iy)*fx)*(1-fy)+(fetch(ix,iy+1)*(1-fx)+fetch(ix+1,iy+1)*fx)*fy
            else: raise ValueError('Use Linear or Closest texture interpolation for conversion')
            if s.name == 'Alpha': out=out[:,3]
        elif typ == 'RGBTOBW':
            a=evaluate(n.inputs[0].links[0].from_socket); out=a[:,:3] @ np.array([.2126,.7152,.0722],dtype=np.float32)
        elif typ == 'MATH':
            a,b=scalar(inp(n.inputs[0])),scalar(inp(n.inputs[1])); op=n.operation
            if op=='ADD': out=a+b
            elif op=='SUBTRACT': out=a-b
            elif op=='MULTIPLY': out=a*b
            elif op=='DIVIDE': out=np.divide(a,b,out=np.zeros(np.broadcast(a,b).shape),where=b!=0)
            elif op=='MINIMUM': out=np.minimum(a,b)
            elif op=='MAXIMUM': out=np.maximum(a,b)
            elif op=='POWER': out=np.power(np.maximum(a,0),b)
            elif op=='MULTIPLY_ADD': out=a*b+scalar(inp(n.inputs[2]))
            else: raise ValueError('Unsupported shader math: '+op)
            if n.use_clamp: out=np.clip(out,0,1)
        elif typ=='CLAMP':
            out=np.clip(scalar(inp(n.inputs[0])),scalar(inp(n.inputs[1])),scalar(inp(n.inputs[2])))
        elif typ=='MIX' and n.data_type=='FLOAT':
            f=scalar(inp(n.inputs[0])); a=scalar(inp(n.inputs[2])); b=scalar(inp(n.inputs[3])); f=np.clip(f,0,1) if n.clamp_factor else f; out=a+(b-a)*f
        elif typ=='MAP_RANGE' and n.data_type=='FLOAT' and n.interpolation_type=='SMOOTHSTEP':
            a,lo,hi,low,high=[scalar(inp(n.inputs[j])) for j in range(5)]
            f=np.clip(np.divide(a-lo,hi-lo,out=np.zeros(np.broadcast(a,lo,hi).shape),where=hi!=lo),0,1); out=low+(high-low)*f*f*(3-2*f)
        else: raise ValueError('Unsupported displacement node: '+typ)
        cache[key]=out; return out
    if disp.inputs['Normal'].is_linked or disp.space != 'OBJECT': raise ValueError('Only object-space displacement along mesh normals is supported')
    out=(scalar(inp(disp.inputs['Height']))-scalar(inp(disp.inputs['Midlevel'])))*scalar(inp(disp.inputs['Scale']))
    if not np.all(np.isfinite(out)): raise ValueError('Non-finite displacement values')
    return np.broadcast_to(out,(len(corners),))
