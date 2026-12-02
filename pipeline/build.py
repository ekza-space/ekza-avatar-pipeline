"""Build the Shape Parade library in Blender using the approved Set 01 rig.

Run Blender headless with this file and pass --only after Blender's -- separator
to iterate on one or more roster IDs. The unsuffixed VRM faces +Z in glTF.
"""
from argparse import ArgumentParser
import json
from math import cos, sin, pi, radians, copysign
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace

import bmesh
import bpy
from mathutils import Matrix, Vector

ROOT = Path(__file__).resolve().parents[1]
STUDIO = "343849"
INK = "282432"
PAPER = "F4EBDB"
RED = "E95849"

# (relative height, width factor, front/back depth factor, lateral sweep)
HEADS = {
    "seed": ((-.49,.44,.49,-.10),(-.37,.84,.77,-.09),(-.15,1,1,-.06),
             (.17,.99,.93,.035),(.38,.79,.73,.11),(.49,.26,.43,.16)),
    "shield": ((-.49,.31,.57,0),(-.31,.76,.82,0),(-.03,1,1,0),
               (.29,1,.92,0),(.44,.84,.72,.02),(.49,.26,.34,.04)),
    "wedge": ((-.49,.49,.55,0),(-.39,.84,.88,-.05),(-.15,1,1,-.10),
              (.17,.80,.80,.04),(.36,.51,.54,.14),(.49,.13,.25,.23)),
    "visor": ((-.46,.57,.62,-.05),(-.36,.83,.87,-.07),(-.105,1,1,-.04),
              (.20,.99,.87,.02),(.41,.65,.70,.07),(.49,.26,.40,.10)),
    "petal": ((-.49,.28,.51,0),(-.35,.58,.76,-.03),(-.06,.94,1,-.08),
              (.22,1,.85,.02),(.42,.73,.55,.19),(.49,.18,.29,.28)),
    "loaf": ((-.47,.78,.71,-.035),(-.35,.96,.92,-.04),(-.10,1,1,-.025),
             (.25,.99,.94,.025),(.45,.84,.71,.055),(.49,.57,.55,.07)),
    "disc": ((-.495,.18,.35,0),(-.40,.60,.81,0),(-.22,.91,1,0),
             (.14,1,1,0),(.36,.72,.79,0),(.49,.29,.40,0)),
    "anvil": ((-.48,.50,.68,0),(-.36,.64,.87,0),(-.08,.67,1,.01),
              (.08,.89,1,0),(.36,1,.91,-.025),(.49,.85,.60,-.04)),
    "diamond": ((-.50,.16,.41,0),(-.30,.65,.78,.01),(-.05,1,1,.03),
                (.14,.87,.87,-.005),(.35,.48,.55,-.03),(.49,.17,.27,-.065)),
    "flame": ((-.48,.36,.50,-.07),(-.37,.72,.76,-.08),(-.14,1,1,-.12),
              (.12,.86,.91,.035),(.34,.57,.66,.24),(.50,.13,.26,.39)),
    "orb": ((-.49,.28,.41,0),(-.34,.72,.77,.01),(-.13,.97,.97,-.01),
            (.15,1,1,.02),(.36,.72,.74,.04),(.49,.28,.43,.03)),
}

# Height is relative to the pelvis. Wider lower pieces make the visible legs short
# while the standard OMOBA humanoid still has its full knee and ankle travel.
TORSOS = {
    "drop": ((.54,.43),(.61,.78),(.81,1),(1.01,.90),(1.22,.73),(1.32,.62),(1.41,.39),(1.445,.30)),
    "bell": ((.65,.73),(.70,.96),(.84,1),(1.04,.77),(1.22,.60),(1.39,.43),(1.43,.33)),
    "block": ((.71,.78),(.75,.96),(.90,1),(1.12,.93),(1.28,.94),(1.39,.73),(1.43,.36)),
    "boulder": ((.68,.61),(.75,.88),(.94,1),(1.16,.97),(1.33,.88),(1.41,.62),(1.44,.36)),
    "kite": ((.68,.42),(.77,.66),(.99,.92),(1.18,1),(1.31,.84),(1.40,.48),(1.44,.32)),
    "column": ((.73,.73),(.76,.91),(.96,1),(1.15,.94),(1.35,.82),(1.42,.48),(1.45,.33)),
}


def material(name, hex_value, roughness=.72):
    source = [int(hex_value[j:j+2], 16)/255 for j in (0,2,4)]
    rgba = (*[c/12.92 if c <= .04045 else ((c+.055)/1.055)**2.4 for c in source],1)
    result=bpy.data.materials.new(name)
    result.diffuse_color=rgba
    result.use_nodes=True
    shader=next(n for n in result.node_tree.nodes if n.type=="BSDF_PRINCIPLED")
    shader.inputs["Base Color"].default_value=rgba
    shader.inputs["Roughness"].default_value=roughness
    return result


def mesh(name, points, faces, mat, target, smooth=False):
    geo=bpy.data.meshes.new(name)
    geo.from_pydata(points,[],faces)
    if mat:
        geo.materials.append(mat)
    bm=bmesh.new()
    bm.from_mesh(geo)
    bmesh.ops.recalc_face_normals(bm,faces=list(bm.faces))
    bm.to_mesh(geo)
    bm.free()
    for face in geo.polygons:
        face.use_smooth=smooth
    obj=bpy.data.objects.new(name,geo)
    target.objects.link(obj)
    return obj


def path_geometry(rows, sides, exponent=1.0):
    """Elliptic or squircle rings along a vector path, with closed caps."""
    points=[]
    centers=[Vector(row[0]) for row in rows]
    tangents=[(centers[min(i+1,len(rows)-1)]-centers[max(i-1,0)]).normalized() for i in range(len(rows))]
    axes=tuple(Vector(axis) for axis in ((1,0,0),(0,1,0),(0,0,1)))
    pole=min(axes,key=lambda axis:max(abs(axis.dot(tangent)) for tangent in tangents))
    for (center,rx,ry),tangent in zip(rows,tangents):
        across=(pole-tangent*tangent.dot(pole)).normalized()
        breadth=tangent.cross(across)
        for j in range(sides):
            t=(j+.5)*2*pi/sides
            x,y=sin(t),cos(t)
            points.append(Vector(center)+across*rx*copysign(abs(x)**exponent,x)+
                          breadth*ry*copysign(abs(y)**exponent,y))
    faces=[tuple(reversed(range(sides)))]
    for i in range(len(rows)-1):
        for j in range(sides):
            n=(j+1)%sides
            k=i*sides
            faces.append((k+j,k+n,k+sides+n,k+sides+j))
    faces.append(tuple(range(len(points)-sides,len(points))))
    return points,faces


def collection(name, scene):
    target=bpy.data.collections.new(name)
    scene.collection.children.link(target)
    return target


class Character:
    def __init__(self, style, template):
        self.style=style
        self.scene=bpy.context.scene
        self.root=collection("Avatar · editable skin and rig",self.scene)
        self.studio=collection("Studio · cameras and cyclorama",self.scene)
        with bpy.data.libraries.load(str(template),link=False) as (source, destination):
            candidates=[name for name in source.objects if name.endswith("_Rig")]
            if len(candidates)!=1:
                raise ValueError(f"{template} needs exactly one *_Rig object")
            destination.objects=candidates
        self.arm=destination.objects[0]
        self.root.objects.link(self.arm)
        self.arm.name=f'{style["id"]}_Rig'
        self.arm.animation_data_clear()
        self.arm.show_in_front=True
        self.arm.data.pose_position="POSE"
        for pose in self.arm.pose.bones:
            pose.matrix_basis=Matrix.Identity(4)
        self.humanoid=json.loads(self.arm["vrm_humanoid_map"])
        self.skin=[]
        self.width=style["width"]
        self.primary,self.color,self.accent=[material(name,value) for name,value in
            zip(("Head enamel","Main enamel","Accent enamel"),style["colors"])]
        self.boot_material = material("Boot leather", style["boots"]) if "boots" in style else None
        self.ink=material("Graphite","292837",.80)
        self.ink_face=material("Face charcoal",INK,.67)
        self.paper=material("Ivory highlight",PAPER)
        self.red=material("Vermilion cheek",RED)
        self.head_rotation=Matrix.Rotation(radians(style["tilt"]),3,"Y")
        w,h,d=style["head_size"]
        self.head_center=Vector((0,.018,1.407+h*.48))
        self.head_size=(w,h,d)

    def weighted(self, name, points, faces, mat, weights, smooth=False):
        obj=mesh(name,points,faces,mat,self.root,smooth)
        if isinstance(weights,str):
            weights=[{weights:1.0}]*len(points)
        groups={}
        if len(points)!=len(weights):
            raise ValueError(f"Weight count mismatch for {name}")
        for i, values in enumerate(weights):
            if abs(sum(values.values())-1)>1e-6:
                raise ValueError(f"Weight sum differs from 1 for {name}:{i}")
            for key,value in values.items():
                if value<1e-7:
                    continue
                if key not in groups:
                    groups[key]=obj.vertex_groups.new(name=key)
                groups[key].add([i],value,"REPLACE")
        obj.parent=self.arm
        modifier=obj.modifiers.new("Humanoid skin","ARMATURE")
        modifier.object=self.arm
        self.skin.append(obj)
        return obj

    def loft(self,name,rows,mat,weights,sides=14,exponent=1.0,smooth=False,transform=None):
        points,faces=path_geometry(rows,sides,exponent)
        if transform:
            points=[transform(p) for p in points]
        if not isinstance(weights,str):
            weights=[weight for weight in weights for _ in range(sides)]
        return self.weighted(name,points,faces,mat,weights,smooth)

    def ornament(self,name,points,radius,mat,bone):
        return self.loft(name,[(tuple(p),radius,radius) for p in points],mat,bone,10,smooth=True)

    def world_head(self, point):
        return self.head_center+self.head_rotation@Vector(point)

    def wide_brim_hat(self):
        w, h, d = self.head_size
        self.loft("Head · shaded face beneath hat", [
            ((0, 0, -.48*h), .14*w, .20*d),
            ((0, -.03*d, -.36*h), .24*w, .29*d),
            ((0, 0, -.15*h), .28*w, .34*d),
            ((0, 0, .19*h), .25*w, .30*d),
        ], self.ink_face, "head", 12, transform=self.world_head)
        self.loft("Hat · broad brim and tapered crown", [
            ((0, 0, .04*h), .79*w, .70*d),
            ((0, 0, .10*h), .83*w, .73*d),
            ((0, 0, .21*h), .35*w, .39*d),
            ((0, .04*d, .58*h), .23*w, .26*d),
            ((0, .05*d, .64*h), .16*w, .20*d),
        ], self.primary, "head", 16, transform=self.world_head)

    def pointed_cowl(self):
        w, h, d = self.head_size
        # Front diamond, rear taper, and a single crest from peak to brow.
        opening = [
            (0, -.38*d, .26*h), (.22*w, -.31*d, -.05*h),
            (0, -.39*d, -.46*h), (-.22*w, -.31*d, -.05*h),
        ]
        shell = opening + [
            (0, -.27*d, .76*h), (.33*w, -.02*d, -.04*h),
            (0, .56*d, .01*h), (-.33*w, -.02*d, -.04*h),
        ]
        self.weighted("Cowl · faceted shell", [self.world_head(p) for p in shell], [
            (4, 0, 1, 5), (5, 1, 2), (5, 2, 6), (4, 5, 6),
            (4, 7, 3, 0), (7, 2, 3), (7, 6, 2), (4, 6, 7),
        ], self.primary, "head")
        rim = [(x, y-.016, z) for x, y, z in opening]
        inner = [(x*.83, y-.015, -.06*h+(z+.06*h)*.86) for x, y, z in opening]
        self.weighted("Cowl · diamond trim and crest", [
            self.world_head(p) for p in rim + inner + [(0, -.28*d-.008, .76*h)]
        ], [(i, (i+1)%4, (i+1)%4+4, i+4) for i in range(4)] +
            [(8, 0, 1), (8, 3, 0)], self.accent, "head")
        self.weighted("Cowl · shaded recess", [
            self.world_head(p) for p in inner + [(0, -.17*d, -.06*h)]
        ], [(i, (i+1)%4, 4) for i in range(4)], self.ink_face, "head")

    def head(self):
        if self.style["head"] == "wide_brim_hat":
            self.wide_brim_hat()
            return
        if self.style["head"] == "pointed_cowl":
            self.pointed_cowl()
            return
        w,h,d=self.head_size
        profile=HEADS[self.style["head"]]
        expo=.69 if self.style["head"] in {"anvil","loaf","visor","shield"} else .94
        # Match full width by making the head cross-sections horizontal. The crown
        # sweep is built from offset centers so all four views use real geometry.
        sides=14
        pts=[]
        for z,a,b,x in profile:
            for j in range(sides):
                angle=(j+.5)*2*pi/sides
                ca,sa=cos(angle),sin(angle)
                pts.append((w*(x+a*.5*copysign(abs(sa)**expo,sa)),
                            d*(b*.5*copysign(abs(ca)**expo,ca)),h*z))
        _,faces=path_geometry([((0,0,j),1,1) for j in range(len(profile))],sides)
        ob=self.weighted("Head · main silhouette",[self.world_head(p) for p in pts],faces,self.primary,"head")
        bpy.context.view_layer.update()
        self.face(ob)
        self.crown_detail()

    def face(self, head):
        w,h,d=self.head_size
        style=self.style["face"]
        transform=self.world_head
        direction=self.head_rotation @ Vector((0,1,0))
        mat=self.paper if self.style["id"] in ("mage","veilstalker") else self.ink_face
        def surface(x,z,offset=.012):
            hit,p,_,_=head.ray_cast(transform((x,-1,z)),direction)
            if not hit:
                raise RuntimeError(f'Face paint misses head on {self.style["id"]}: {(x,z)}')
            return p-direction*offset
        def stamp(name,x,z,rx,rz,mat,angle=0,shape=1,*,sample=surface,rings=1):
            outline=[]
            for i in range(20):
                t=i*2*pi/20
                a=rx*copysign(abs(cos(t))**shape,cos(t))
                b=rz*copysign(abs(sin(t))**shape,sin(t))
                outline.append((a*cos(angle)-b*sin(angle),a*sin(angle)+b*cos(angle)))
            sides=len(outline)
            pts=[sample(x,z)]
            faces=[(0,i+1,(i+1)%sides+1) for i in range(sides)]
            for ring in range(1,rings+1):
                scale=ring/rings
                pts.extend(sample(x+a*scale,z+b*scale) for a,b in outline)
                if ring > 1:
                    outer=1+(ring-1)*sides
                    inner=outer-sides
                    for i in range(sides):
                        next_i=(i+1)%sides
                        faces.append((inner+i,outer+i,outer+next_i,inner+next_i))
            # Paint plane faces toward the exterior. Back-face culling is allowed.
            if (pts[faces[0][1]]-pts[0]).cross(pts[faces[0][2]]-pts[0]).dot(direction)>0:
                faces=[tuple(reversed(face)) for face in faces]
            return self.weighted(name,pts,faces,mat,"head")
        z=-h*.10
        if style=="hood":
            profile=HEADS[self.style["head"]]

            def hood_surface(x,z):
                height=z/h
                start,end=next((a,b) for a,b in zip(profile,profile[1:]) if a[0]<=height<=b[0])
                blend=(height-start[0])/(end[0]-start[0])
                width=(1-blend)*start[1]+blend*end[1]
                sweep=(1-blend)*start[3]+blend*end[3]
                return surface(w*sweep+x*width,z,offset=.023)

            stamp("Face · dark hood opening",0,-h*.035,w*.38,h*.35,self.ink_face,
                  shape=2,sample=hood_surface,rings=6)
        elif style=="dash":
            stamp("Face · offset short visor",-.05*w,z,.20*w,.053*h,mat,shape=.50)
        elif style=="frame":
            stamp("Face · small window",0,z,.204*w,.13*h,mat,shape=.40)
            stamp("Face · window glint",-.059*w,z+.009,.069*w,.030*h,self.accent,shape=.59)
        else:
            for side in (-1,1):
                eye_x=side*w*.147
                eye_z=z+(side*.008 if style=="moon" else 0)
                if style=="bold":
                    stamp("Face · angled eye",eye_x,eye_z,.061*w,.046*h,mat,side*radians(17),.59)
                elif style=="moon":
                    stamp("Face · angled seed eye",eye_x,eye_z,.042*w,.075*h,mat,side*radians(21))
                else:
                    stamp("Face · oval eye",eye_x,eye_z,.033*w,.070*h if style=="smile" else .053*h,mat)
            if style in {"smile","sun"}:
                self.ornament("Face · curved smile",[surface(w*a,h*b) for a,b in
                    ((-.068,-.205),(-.035,-.236),(0,-.247),(.038,-.234),(.072,-.201))],
                    .0085 if style=="smile" else .006,mat,"head")
            if self.style["detail"]=="cheek":
                stamp("Face · vermilion cheek",w*.248,z-h*.086,w*.052,h*.021,self.red,shape=.54)
            elif style=="sun":
                stamp("Face · amber cheek",w*.251,z-h*.086,w*.036,h*.025,self.accent)

    def crown_detail(self):
        w,h,d=self.head_size
        detail=self.style["detail"]
        transform=self.world_head
        if detail in {"halo","orbit","rays"}:
            if detail=="halo":
                points=[transform((.39*w*sin(i*.28),.061*cos(i*.28),.63*h+.032*cos(i*.28))) for i in range(22)]
                self.ornament("Crown · floating ivory arc",points,.023,self.accent,"head")
            elif detail=="orbit":
                points=[transform((.59*w*cos(-.18+i*.145),-.29*d*sin(-.18+i*.145),
                                  h*(.27+.32*sin(-.18+i*.145)))) for i in range(33)]
                self.ornament("Crown · broken gold orbit",points,.022,self.accent,"head")
            else:
                for x in (-.30,.01,.32):
                    self.ornament("Crown · short sun ray",[
                        transform((x*w+(i*.018 if x>.1 else -i*.015),.048,(.39+i*.082)*h))
                        for i in range(3)],.022,self.accent,"head")
        elif detail in {"antenna","antennae","comet"}:
            sides=[-1,1] if detail=="antennae" else [1]
            for side in sides:
                pts=[transform((side*x*w,.075+y,z*h)) for x,y,z in
                     ((.33,0,.19),(.43,.01,.43),(.45,.035,.62))]
                self.ornament("Crown · curved aerial",pts,.022,self.accent,"head")
                if detail=="antenna":
                    p=pts[-1]
                    self.loft("Crown · receiver",[(p+Vector((0,0,dz)),r,r) for dz,r in
                              ((-.034,.018),(-.016,.041),(.016,.042),(.037,.012))],
                              self.accent,"head",10)
        elif detail in {"brim","brow"}:
            target=self.paper if detail=="brim" else self.accent
            pts=[transform((x*w,-d*(.40+.16*(1-abs(x)*2)),h*(.11+x*.16)))
                 for x in (-.46,-.29,0,.28,.48)]
            self.ornament("Crown · angled short brow",pts,.034 if detail=="brim" else .030,target,"head")

    def lower_body(self):
        w=self.width
        body=self.style["body"]
        profile=TORSOS[body]
        depth=w*(.75 if body in {"drop","boulder"} else .66)
        torso_rows=[((0,.016,z),scale*w*.5,scale*depth*.5) for z,scale in profile]
        layers=[]
        for z,_ in profile:
            if z<=.95:
                layers.append({"hips":1.0})
            elif z<1.18:
                a=(z-.95)/.23
                layers.append({"hips":1-a,"spine":a})
            elif z<1.30:
                a=(z-1.18)/.12
                layers.append({"spine":1-a,"chest":a})
            else:
                a=min(1,(z-1.30)/.12)
                layers.append({"chest":1-a,"upper_chest":a})
        self.loft("Body · original silhouette",torso_rows,self.color,layers,16,.76 if body=="block" else .96)
        top=.29*w if body!="boulder" else .25*w
        self.loft("Neck · inset base",[
            ((0,.015,1.365),top*.65,top*.68),((0,.014,1.42),top*.69,top*.72),
            ((0,.017,1.475),top*.57,top*.65)],self.ink,"neck",12)
        self.loft("Accent · small collar",[
            ((0,.012,1.387),top*.82,top*.76),((0,.012,1.410),top*1.02,top*.93),
            ((0,.012,1.446),top*.92,top*.81),((0,.014,1.455),top*.65,top*.64)],
            self.accent,"upper_chest",14)
        self.body_detail(w,depth)
        for suffix,side in (("L",1),("R",-1)):
            self.limb(suffix,side)

    def cape_panel(self, name, rows, weights, edged=False):
        if edged:
            # Share the cloth geometry and skin weights across the trim.
            rows = [[row[0], Vector(row[0]).lerp(Vector(row[1]), .20), *row[1:-1],
                     Vector(row[-1]).lerp(Vector(row[-2]), .20), row[-1]] for row in rows]
            hem = [Vector(end).lerp(Vector(previous), .16) for end, previous in zip(rows[-1], rows[-2])]
            before, after = weights[-2:]
            hem_weights = {bone: .16*before.get(bone, 0)+.84*after.get(bone, 0)
                           for bone in sorted(before.keys() | after.keys())}
            rows = [*rows[:-1], hem, rows[-1]]
            weights = (*weights[:-1], hem_weights, weights[-1])
        columns = len(rows[0])
        surface = [point for row in rows for point in row]
        thickness = .006
        points = [(x, y + offset, z) for offset in (0, thickness) for x, y, z in surface]
        row_weights = [weight for weight in weights for _ in range(columns)]
        faces = []
        trim_faces = []
        for row in range(len(rows) - 1):
            for column in range(columns - 1):
                if edged and (row == len(rows)-2 or column in (0, columns-2)):
                    trim_faces.extend((len(faces), len(faces)+1))
                top = row * columns + column
                bottom = top + columns
                faces.extend(((top, bottom, top + 1), (top + 1, bottom, bottom + 1)))
        count = len(surface)
        side_count = len(faces)
        faces += [tuple(index + count for index in reversed(face)) for face in faces]
        boundary = [
            *range(columns),
            *range(2 * columns - 1, count, columns),
            *range(count - 2, count - columns - 1, -1),
            *range(count - 2 * columns, 0, -columns),
        ]
        for current, following in zip(boundary, boundary[1:] + boundary[:1]):
            faces.append((current, following, following + count, current + count))
        part = self.weighted(name, points, faces, self.color if edged else self.accent, row_weights * 2)
        if edged:
            part.data.materials.append(self.accent)
            for front_index in trim_faces:
                part.data.polygons[front_index].material_index = 1
                part.data.polygons[front_index+side_count].material_index = 1

    def cape(self, width, depth):
        # The neckline follows the upper chest. The hem follows the spine and
        # hips to stay behind the legs without a cloth simulation at runtime.
        back = (
            ((-.16,.19,1.433),(-.07,.26,1.456),(.04,.27,1.456),(.15,.22,1.431),(.23,.17,1.402)),
            ((-.43,.40,1.299),(-.21,.57,1.339),(.02,.59,1.348),(.26,.53,1.330),(.45,.33,1.292)),
            ((-.51,.63,1.066),(-.25,.73,1.084),(.05,.81,1.101),(.33,.73,1.073),(.57,.62,1.018)),
            ((-.43,.80,.815),(-.25,.85,.764),(.03,.91,.766),(.39,.83,.714),(.62,.74,.740)),
            ((-.43,.89,.712),(-.16,.94,.620),(.12,.99,.686),(.37,.92,.556),(.67,.80,.680)),
        )
        front = (
            ((-.18,-.19,1.424),(-.10,-.24,1.439),(-.02,-.27,1.448),(.13,-.24,1.446),(.22,-.20,1.422)),
            ((-.44,-.40,1.312),(-.29,-.52,1.315),(-.10,-.57,1.330),(.15,-.55,1.350),(.30,-.48,1.371)),
            ((-.49,-.43,1.210),(-.33,-.55,1.244),(-.13,-.62,1.268),(.14,-.59,1.315),(.33,-.52,1.351)),
        )

        def scaled(rows):
            return [[(x * width, y * depth, z) for x, y, z in row] for row in rows]

        detail = self.style["detail"]
        self.cape_panel("Cape · faceted back drape", scaled(back), (
            {"upper_chest": 1},
            {"upper_chest": .72, "chest": .28},
            {"chest": .40, "spine": .60},
            {"spine": .55, "hips": .45},
            {"spine": .35, "hips": .65},
        ), edged=detail != "cape")
        self.cape_panel("Cape · cross-body mantle", scaled(front), (
            {"upper_chest": 1}, {"upper_chest": .70, "chest": .30}, {"chest": .60, "upper_chest": .40},
        ), edged=detail == "edged_cape")

    def body_detail(self,w,depth):
        detail=self.style["detail"]
        if detail in {"cape", "edged_cape", "contrast_mantle"}:
            self.cape(w,depth)
        if detail in {"shoulder","sash","crescent","petal"}:
            sx=-1 if detail in {"sash","petal"} else 1
            points=[(sx*x*w,-depth*(.42+.10*cos(x*3)),z)
                    for x,z in ((.40,1.318),(.29,1.273),(.10,1.222),(-.15,1.172),(-.32,1.160))]
            self.ornament("Accent · diagonal surface band",points,.032 if detail=="sash" else .040,self.accent,"chest")
        if detail in {"apron","latch"}:
            rx=w*(.31 if detail=="apron" else .17)
            y=-depth*.50
            top=1.135 if detail=="apron" else 1.20
            base=.86 if detail=="apron" else 1.055
            self.loft("Accent · inset apron or latch",[
                ((0,y+.028,base),rx*.64,.021),((0,y+.002,base+.036),rx,.037),
                ((0,y+.008,top-.027),rx,.038),((0,y+.023,top),rx*.73,.022)],
                self.accent,"spine",12,.55)

    def compact_proportions(self):
        ratio={"drop":.61,"boulder":.66,"bell":.72,"block":.72,"kite":.82,"column":.83}[self.style["body"]]
        def mapped(source):
            pos=Vector(source)
            z=pos.z
            pos.z=z*ratio if z<=1 else z-(1-ratio)
            return pos
        for part in self.skin:
            for vertex in part.data.vertices:
                vertex.co=mapped(vertex.co)
        select([self.arm],self.arm)
        bpy.ops.object.mode_set(mode="EDIT")
        for joint in self.arm.data.edit_bones:
            head,tail=mapped(joint.head),mapped(joint.tail)
            joint.head=head
            joint.tail=tail
        bpy.ops.object.mode_set(mode="OBJECT")

    def limb(self,suffix,side):
        key=lambda name: f"{name}.{suffix}"
        def weight(name):
            return {key(name):1}
        thick=.071 + max(0,self.width-.49)*.105
        y=.018
        self.loft(f'Arm · rounded sleeve {suffix}',[
            ((side*x,y,z),r,r*.91) for x,z,r in
            ((.142,1.343,thick*.45),(.218,1.342,thick),(.311,1.341,thick),
             (.413,1.341,thick*.85),(.448,1.341,thick*.80),(.525,1.34,thick*.69),(.609,1.34,thick*.63))],
            self.ink,[weight("upper_arm")]*3+[{key("upper_arm"):.70,key("forearm"):.30},
                {key("upper_arm"):.20,key("forearm"):.80},weight("forearm"),weight("forearm")],12)
        detail=self.style["detail"]
        if detail == "plate":
            self.loft(f'Armor · beveled pauldron {suffix}', [
                ((side*x,y,z),thick*height,thick*depth) for x,z,height,depth in
                ((.141,1.370,.59,.68),(.179,1.374,1.31,1.42),(.293,1.367,1.53,1.44),
                 (.346,1.338,1.06,1.03),(.359,1.331,.72,.72))
            ], self.accent,key("upper_arm"),8,.58)
        if detail in {"cuff", "plate"}:
            scale=1.27 if detail=="plate" else 1
            self.loft(f'Accent · ivory arm plate {suffix}',[
                ((side*x,y,z),r*scale,r*.94*scale) for x,z,r in
                ((.464,1.342,thick*.7),(.492,1.342,thick*1.02),(.572,1.342,thick*.97),(.602,1.342,thick*.54))],
                self.accent,key("forearm"),10,.65)
        big=self.style["detail"]=="mitts"
        r=thick*(1.08 if big else .70)
        self.loft(f'Hand · tapered mitten {suffix}',[
            ((side*x,y,z),r*k,r*k*.85) for x,z,k in
            ((.596,1.341,.55),(.635,1.341,.82),(.681,1.338,1),(.715,1.323,.70),(.741,1.306,.22))],
            self.accent if big else self.ink,[weight("hand")]*3+[
                {key("hand"):.82,key("middle_proximal"):.18},
                {key("hand"):.70,key("middle_proximal"):.30}],12)
        self.loft(f'Leg · upper and lower segment {suffix}',[
            ((side*x,y,z),r,r*.94) for x,y,z,r in
            ((.153,.019,.090,.071),(.151,.015,.229,.067),(.135,-.008,.431,.072),
             (.128,-.009,.49,.072),(.116,.004,.653,.079),(.107,.017,.873,.090),(.104,.021,.965,.083))],
            self.ink,[weight("shin")]*3+[{key("thigh"):.51,key("shin"):.49},
                weight("thigh"),weight("thigh"),weight("thigh")],12)
        boot_color = self.boot_material or (self.accent if detail=="plate" else self.color)
        for arch,mat,rows in (("outsole",self.ink,((.010,.105,.151),(.017,.126,.167),(.051,.129,.168),(.064,.106,.156))),
                              ("upper",boot_color,((.052,.118,.161),(.080,.121,.166),(.131,.103,.152),(.185,.081,.101),(.201,.056,.066)))):
            self.loft(f'Boot · {arch} {suffix}',[
                ((side*(.164+(z-.06)*.018),-.076+(max(z-.10,0)*.69),z),x,y)
                for z,x,y in rows],mat,key("foot"),14,.77)


def select(objects, active=None):
    bpy.ops.object.select_all(action="DESELECT")
    for obj in objects:
        obj.select_set(True)
    bpy.context.view_layer.objects.active=active


def write_glb(path, document, binary):
    block=json.dumps(document,separators=(",",":"),ensure_ascii=False).encode()
    block+=b" "*(-len(block)%4)
    path.write_bytes(struct.pack("<4sIII4s",b"glTF",2,20+len(block)+len(binary),len(block),b"JSON")+block+binary)


def export_skin(char):
    # Flatten authored colors to a single material/draw primitive for the game.
    duplicates=[]
    for source in char.skin:
        dup=source.copy()
        dup.data=source.data.copy()
        char.root.objects.link(dup)
        duplicates.append(dup)
    select(duplicates,duplicates[0])
    bpy.ops.object.join()
    skin=bpy.context.object
    skin.name=char.style["id"]+"_Skin"
    geo=skin.data
    palette=geo.color_attributes.new(name="Palette",type="BYTE_COLOR",domain="CORNER")
    for poly in geo.polygons:
        color=geo.materials[poly.material_index].diffuse_color
        for i in poly.loop_indices:
            palette.data[i].color=color
    geo.materials.clear()
    geo.materials.append(material("Runtime · matte vertex palette","FFFFFF",.72))
    for poly in geo.polygons:
        poly.material_index=0
    geo.color_attributes.active_color=palette

    with tempfile.TemporaryDirectory(prefix="omoba-skin-") as tmp:
        src=Path(tmp)/"skin.glb"
        select([char.arm,skin],char.arm)
        options=dict(filepath=str(src),export_format="GLB",use_selection=True,export_yup=True,
            export_animations=False,export_apply=False,export_texcoords=False,export_cameras=False,
            export_lights=False,export_all_influences=False,export_vertex_color="NAME",export_vertex_color_name="Palette")
        bpy.ops.export_scene.gltf(**options)
        raw=src.read_bytes()
    bpy.data.objects.remove(skin,do_unlink=True)
    json_size=struct.unpack_from("<I",raw,12)[0]
    doc=json.loads(raw[20:20+json_size])
    binary=raw[20+json_size:]
    nodes=doc["nodes"]
    # Blender decomposes edited rest transforms into f32 TRS. Eliminate only
    # numerical unit-scale drift; runtime requires a positive uniform bone scale.
    for node in nodes:
        scale=node.get("scale")
        if scale is None:
            continue
        if not all(abs(value-1.0)<1e-4 for value in scale):
            raise ValueError(f'Unexpected non-unit rest scale on {node.get("name")}: {scale}')
        node.pop("scale")
    avatar=next(i for i,n in enumerate(nodes) if "skin" in n)
    roots=doc["scenes"][0]["nodes"]
    for node in nodes:
        children=node.get("children",[])
        if avatar in children:
            children.remove(avatar)
    roots[:]=[i for i in roots if i!=avatar]+[avatar]
    names={n["name"]:i for i,n in enumerate(nodes)}
    bones={semantic:{"node":names[bone]} for semantic,bone in char.humanoid.items()}
    if not all(x["node"] in doc["skins"][0]["joints"] for x in bones.values()):
        raise ValueError("VRM humanoid bones are missing from the skin")
    doc.setdefault("extensionsUsed",[]).append("VRMC_vrm")
    doc.setdefault("extensions",{})["VRMC_vrm"]={
        "specVersion":"1.0",
        "meta":{
            "name":char.style["name"],"version":"1.0","authors":[char.style["rights"]["author"]],
            "licenseUrl":"https://vrm.dev/licenses/1.0/",
            "avatarPermission":char.style["rights"]["avatarPermission"],
            "allowRedistribution":char.style["rights"]["allowRedistribution"],
            "commercialUsage":char.style["rights"]["commercialUsage"],
            "modification":"allowModification",
        },
        "humanoid":{"humanBones":bones},
    }
    return doc,binary


def embed_portrait(doc, binary, portrait):
    buffer=doc["buffers"][0]
    content=binary[8:8+buffer["byteLength"]]
    content+=b"\0"*(-len(content)%4)
    views=doc["bufferViews"]
    images=doc.setdefault("images",[])
    images.append({"name":"Avatar portrait","mimeType":"image/png","bufferView":len(views)})
    views.append({"buffer":0,"byteOffset":len(content),"byteLength":len(portrait)})
    doc["extensions"]["VRMC_vrm"]["meta"]["thumbnailImage"]=len(images)-1
    content+=portrait
    buffer["byteLength"]=len(content)
    content+=b"\0"*(-len(content)%4)
    return struct.pack("<I4s",len(content),b"BIN\0")+content


def write_skin_exports(output, slug, doc, binary, portrait):
    if portrait:
        binary=embed_portrait(doc,binary,portrait)
    write_glb(output/(slug+".vrm"),doc,binary)
    nodes=doc["nodes"]
    roots=doc["scenes"][0]["nodes"]
    skin=next(i for i in roots if "skin" in nodes[i])
    nodes.append({"name":"Omoba_Facing","rotation":[0,1,0,0],"children":[i for i in roots if i!=skin]})
    roots[:]=[len(nodes)-1,skin]
    write_glb(output/(slug+"-omoba.glb"),doc,binary)


def aim(obj,point):
    obj.rotation_euler=(Vector(point)-obj.location).to_track_quat("-Z","Y").to_euler()


def relaxed_pose(char, handheld=False):
    scene=char.scene
    arm=char.arm
    for pose in arm.pose.bones:
        pose.rotation_mode="QUATERNION"
        pose.rotation_quaternion=(1,0,0,0)
        pose.keyframe_insert(data_path="rotation_quaternion",frame=1,group=pose.name)

    def set_direction(name,direction):
        joint=arm.pose.bones[name]
        joint.rotation_quaternion=(1,0,0,0)
        bpy.context.view_layer.update()
        direction=joint.matrix.to_3x3().inverted() @ Vector(direction).normalized()
        joint.rotation_quaternion=Vector((0,1,0)).rotation_difference(direction)
        bpy.context.view_layer.update()

    for suffix,side in (("L",1),("R",-1)):
        set_direction("upper_arm."+suffix,(side*(.34+char.width*.26),.045,-.89))
        set_direction("forearm."+suffix,(side*.25,-.07,-.96))
        set_direction("hand."+suffix,(side*.19,-.16,-.92))
    for pose in arm.pose.bones:
        pose.keyframe_insert(data_path="rotation_quaternion",frame=30,group=pose.name)
    arm.animation_data.action.name="Preview · bind to relaxed stance"
    scene.frame_start=1
    scene.frame_end=30
    scene.timeline_markers.new("VRM bind",frame=1)
    scene.timeline_markers.new("Turnaround",frame=30)
    scene.frame_set(30)
    if handheld:
        set_direction("upper_arm.R", (-.39, -.18, -.90))
        set_direction("forearm.R", (-.34, -.91, .15))
        set_direction("hand.R", (-.30, -.94, .12))
        for pose in arm.pose.bones:
            pose.keyframe_insert(data_path="rotation_quaternion", frame=60, group=pose.name)
        scene.frame_end = 60
        scene.timeline_markers.new("Handheld presentation", frame=60)
        scene.frame_set(60)


def studio(char, samples):
    scene=char.scene
    # Radial sweep removes the scene horizon from all orthographic directions.
    sides=96
    profile=[(.02,-.009),(3.7,-.009),(4,-.009)]
    profile.extend((4+2*sin(i*pi/32),2-2*cos(i*pi/32)-.009) for i in range(1,17))
    profile.append((6,6))
    pts=[(1.84*r*cos(j*2*pi/sides),1.84*r*sin(j*2*pi/sides),z) for r,z in profile for j in range(sides)]
    faces=[tuple(range(sides))]
    for i in range(len(profile)-1):
        for j in range(sides):
            k=i*sides
            n=(j+1)%sides
            faces.append((k+j,k+n,k+sides+n,k+sides+j))
    mesh("Studio · charcoal sweep",pts,faces,material("Studio charcoal",STUDIO,.92),char.studio,True)
    for name,location,power,size,color in (
            ("Warm key",(-3.8,-4.5,5.4),345,4.0,(1,.91,.80)),
            ("Cool fill",(3.2,-3.8,3.8),175,4.1,(.80,.87,1)),
            ("Rim",(0,3.3,4.8),270,4.2,(1,.91,.89))):
        data=bpy.data.lights.new(name,"AREA")
        data.energy=power
        data.size=size
        data.color=color
        obj=bpy.data.objects.new(name,data)
        char.studio.objects.link(obj)
        obj.location=location
        aim(obj,(0,0,1))
    scene.world=bpy.data.worlds.new("Studio ambient")
    scene.world.use_nodes=True
    world=next(n for n in scene.world.node_tree.nodes if n.type=="BACKGROUND")
    world.inputs["Color"].default_value=(.44,.48,.58,1)
    world.inputs["Strength"].default_value=.43
    scene.render.engine="CYCLES"
    scene.cycles.samples=samples
    scene.cycles.use_denoising=True
    try:
        scene.view_settings.view_transform="Khronos PBR Neutral"
    except TypeError:
        scene.view_settings.view_transform="AgX"
        scene.view_settings.look="AgX - Medium High Contrast"
    scene.view_settings.exposure=.20
    scene.render.image_settings.file_format="PNG"
    scene.render.image_settings.color_mode="RGB"
    cam_data=bpy.data.cameras.new("Avatar preview camera")
    camera=bpy.data.objects.new("Avatar preview camera",cam_data)
    char.studio.objects.link(camera)
    camera.data.type="ORTHO"
    camera.data.ortho_scale=2.55
    camera.location=(3.7,-7,2.0)
    aim(camera,(0,0,.94))
    scene.camera=camera
    scene.render.resolution_x=896
    scene.render.resolution_y=1080
    return camera


def bake_portrait(char, camera):
    head=char.arm.matrix_world @ char.arm.pose.bones[char.humanoid["head"]].head
    target=head+Vector((0,0,.17))
    camera.location=target+Vector((1.8,-7,.42))
    aim(camera,target)
    camera.data.ortho_scale=1.19
    if char.style.get("head") == "wide_brim_hat":
        camera.data.ortho_scale = max(camera.data.ortho_scale, 1.8*char.head_size[0])
    scene=char.scene
    scene.render.resolution_x=512
    scene.render.resolution_y=512
    with tempfile.TemporaryDirectory(prefix="avatar-portrait-") as temporary:
        path=Path(temporary)/"portrait.png"
        scene.render.filepath=str(path)
        bpy.ops.render.render(write_still=True)
        return path.read_bytes()


def bake_turnaround(char, camera, out, pixels, props=()):
    presentation=collection("Scratch · four frozen mesh views",char.scene)

    def snapshot(sources):
        graph = bpy.context.evaluated_depsgraph_get()
        result = []
        for source in sources:
            evaluated = source.evaluated_get(graph)
            result.append((bpy.data.meshes.new_from_object(evaluated), evaluated.matrix_world.copy()))
        return result

    char.scene.frame_set(30)
    baked = snapshot(char.skin)
    if props:
        char.scene.frame_set(60)
    equipped = snapshot([*char.skin, *props]) if props else baked
    for source in [*char.skin, *props]:
        source.hide_render=True
    half_width, highest = 2.77, 0
    for index, (shift,angle) in enumerate(zip((-2.20,-.733,.733,2.20),(0,-90,180,-45))):
        transform=Matrix.Translation((shift,0,0)) @ Matrix.Rotation(radians(angle),4,"Z")
        for model, rest in equipped if index == 3 else baked:
            obj=bpy.data.objects.new("Frozen camera view",model)
            presentation.objects.link(obj)
            obj.matrix_world=transform@rest
            if char.style.get("recipe_version") == 2:
                for vertex in model.vertices:
                    point = obj.matrix_world @ vertex.co
                    half_width = max(half_width, abs(point.x) + .10)
                    highest = max(highest, point.z)
    camera.location=(0,-7.0,1.56)
    aim(camera,(0,0,.93))
    camera.data.ortho_scale=5.54
    if char.style.get("recipe_version") == 2:
        target = highest * .47
        camera.location.z = target + .40
        aim(camera, (0, 0, target))
        camera.data.ortho_scale = max(half_width*2, highest*2.35)
    elif char.style.get("head") == "wide_brim_hat":
        camera.data.ortho_scale = max(camera.data.ortho_scale, 2*(2.30 + .83*char.head_size[0]))
    char.scene.render.resolution_x=pixels
    char.scene.render.resolution_y=pixels//2
    char.scene.render.filepath=str(out)
    bpy.ops.render.render(write_still=True)


def build(style,template,pixels,samples,render):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    custom = style.get("recipe_version") == 2
    if custom:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from geometry import build_geometry, export_and_pose_prop
        style = {**style, "head_size": (.75, .59, .52), "tilt": 0, "body": "column", "detail": "none",
                 "colors": (style["clothing"], style["clothing"], style["clothing"])}
    char=Character(style,template)
    char.scene.name=style["name"]
    char.scene.unit_settings.system="METRIC"
    props = []
    if custom:
        char.loft("Head · base mesh", [
            ((0, -.006, 1.44), .046, .047),
            ((0, -.012, 1.49), .081, .073),
            ((0, -.013, 1.58), .109, .092),
            ((0, .006, 1.69), .104, .089),
            ((0, .012, 1.74), .066, .065),
        ], char.ink_face, "head", 12)
        props = build_geometry(char, style, mesh, material, collection)
        char.lower_body()
    else:
        char.head()
        char.lower_body()
        char.compact_proportions()
    out=ROOT/style["id"]
    out.mkdir(exist_ok=True)
    skin_doc,skin_bin=export_skin(char)
    relaxed_pose(char, handheld=bool(props))
    if props:
        export_and_pose_prop(char, props, out, select, write_glb)
    cam=studio(char,samples)
    select([],None)
    for screen in bpy.data.screens:
        for area in screen.areas:
            if area.type=="VIEW_3D":
                view=area.spaces.active
                view.shading.color_type="MATERIAL"
                view.overlay.show_overlays=False
                view.region_3d.view_rotation=cam.rotation_euler.to_quaternion()
                view.region_3d.view_location=Vector((0,0,1.04))
                view.region_3d.view_distance=3.0
                view.region_3d.view_perspective="ORTHO"
    bpy.context.preferences.filepaths.save_version=0
    bpy.ops.wm.save_as_mainfile(filepath=str(out/(style["id"]+".blend")),compress=True)
    for prop in props:
        prop.hide_render = True
    portrait=bake_portrait(char,cam) if render else None
    for prop in props:
        prop.hide_render = False
    write_skin_exports(out,style["id"],skin_doc,skin_bin,portrait)
    if render:
        bake_turnaround(char,cam,out/(style["id"]+"-turnaround.png"),pixels,props)
    print(f"PACKED {style['id']} · {len(char.humanoid)} humanoid mappings",flush=True)


def main():
    parser=ArgumentParser(description=__doc__)
    parser.add_argument("--template",type=Path,required=True)
    parser.add_argument("--only",nargs="+")
    parser.add_argument("--pixels",type=int,default=1600)
    parser.add_argument("--samples",type=int,default=14)
    actions=parser.add_mutually_exclusive_group()
    actions.add_argument("--no-render",action="store_true")
    actions.add_argument("--render-only",action="store_true")
    args=parser.parse_args(sys.argv[sys.argv.index("--")+1:] if "--" in sys.argv else [])
    roster=json.loads((ROOT/"roster.json").read_text())["avatars"]
    ids={entry["id"] for entry in roster}
    unknown=set(args.only or ())-ids
    if unknown:
        parser.error(f"Unknown avatars: {', '.join(sorted(unknown))}")
    for entry in roster:
        if not args.only or entry["id"] in args.only:
            if args.render_only:
                out=ROOT/entry["id"]
                bpy.ops.wm.open_mainfile(filepath=str(out/(entry["id"]+".blend")),load_ui=False)
                scene=bpy.context.scene
                scene.cycles.samples=args.samples
                objects=bpy.data.collections["Avatar · editable skin and rig"].objects
                char=SimpleNamespace(scene=scene,skin=[o for o in objects if o.type=="MESH"])
                bake_turnaround(char,scene.camera,out/(entry["id"]+"-turnaround.png"),args.pixels)
            else:
                build(entry,args.template,args.pixels,args.samples,not args.no_render)


if __name__=="__main__":
    main()
