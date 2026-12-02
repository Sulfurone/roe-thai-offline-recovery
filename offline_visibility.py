"""Thai static source primitives where matched, bounds fallback elsewhere."""
import math
from pathlib import Path
from offline_bot_navigation import foot_surface


class StaticVisibility:
    CELL=10000
    LOCAL_CELL=3000
    LOCAL_RANGE=8000

    def __init__(self,terrain,bounds,instances=None,assets=None):
        self.terrain=terrain
        self.instances=instances or {}
        self.assets=assets
        self.doors=None
        self.glass=None
        self.destructibles=None
        self.bounds=tuple(dict.fromkeys(tuple(row) for row in bounds))
        self.grid={}
        self.local_grid={}
        if len(self.bounds)>100000:raise ValueError('Too many static bounds')
        for index,(x,y,z,radius) in enumerate(self.bounds):
            if (not all(math.isfinite(v) and abs(v)<2000000 for v in (x,y,z,radius))
                    or not 0<radius<100000):
                raise ValueError('Invalid static collision bound')
            for cell,grid in ((self.CELL,self.grid),(self.LOCAL_CELL,self.local_grid)):
                for gx in range(math.floor((x-radius)/cell),math.floor((x+radius)/cell)+1):
                    for gy in range(math.floor((y-radius)/cell),math.floor((y+radius)/cell)+1):
                        grid.setdefault((gx,gy),[]).append(index)

    @classmethod
    def from_scene(cls,terrain,path,archives=None):
        from offline_client_map import read_scene
        from offline_collision import Instance
        from offline_collision_assets import CollisionAssets
        root=read_scene(Path(path),'RigidStaticInPxScene')
        bounds=[];instances={}
        for row in root.iter('mItems'):
            if not row.get('mID'):continue
            bound=tuple(float(row.get(k)) for k in ('mBoundingX','mBoundingY','mBoundingZ','mBoundingRadius'))
            bounds.append(bound)
            if archives is not None:
                try:
                    instance=Instance(row.get('mModelFullPath',''),
                        tuple(float(row.get('mPos'+axis)) for axis in 'XYZ'),
                        tuple(float(row.get('mRotate'+axis)) for axis in 'XYZ'),float(row.get('mScale')))
                except (ValueError,TypeError):instance=None
                entries=instances.setdefault(bound,[])
                if instance not in entries:entries.append(instance)
        if not bounds:raise ValueError('Static scene has no occlusion bounds')
        assets=CollisionAssets(archives) if archives is not None else None
        doors=[];panes={};destructibles={}
        entity_path=Path(path).with_name('ENTITYSTATUSINPXSCENE.XML')
        if assets is not None:
            if entity_path.is_file():
                from offline_dynamic_doors import read_destructibles,read_doors
                from offline_glass import read_glass_instances
                doors=read_doors(entity_path)
                panes=read_glass_instances(entity_path)
                destructibles=read_destructibles(entity_path)
            assets.prepare([i.path for rows in instances.values() for i in rows if i is not None]
                           +[door.instance.path for door in doors]
                           +[item.instance.path for item in (*panes.values(),*destructibles.values())])
        result=cls(terrain,bounds,instances,assets)
        if doors or panes or destructibles:
            from offline_dynamic_doors import DynamicDoors
            if doors:result.doors=DynamicDoors(doors,assets)
            if panes:result.glass=DynamicDoors(panes.values(),assets)
            if destructibles:result.destructibles=DynamicDoors(destructibles.values(),assets)
        return result

    def candidates(self,start,end,padding=0):
        if max(abs(end[0]-start[0]),abs(end[1]-start[1]))<=self.LOCAL_RANGE:
            cell,grid=self.LOCAL_CELL,self.local_grid
        else:
            cell,grid=self.CELL,self.grid
        result=set()
        for gx in range(math.floor((min(start[0],end[0])-padding)/cell),
                        math.floor((max(start[0],end[0])+padding)/cell)+1):
            for gy in range(math.floor((min(start[1],end[1])-padding)/cell),
                            math.floor((max(start[1],end[1])+padding)/cell)+1):
                result.update(grid.get((gx,gy),()))
        return (self.bounds[i] for i in result)

    @staticmethod
    def distance_to_segment(point,start,end):
        x,y,z=(b-a for a,b in zip(start,end))
        u,v,w=(p-a for p,a in zip(point,start))
        length=x*x+y*y+z*z
        t=max(0,min(1,(u*x+v*y+w*z)/length)) if length else 0
        return math.hypot(u-t*x,v-t*y,w-t*z)

    def clear(self,start,end,padding=0):
        return self._clear(start,end,padding,'solid')

    def sight_clear(self,start,end):
        return self._clear(start,end,0,'sight')

    def _clear(self,start,end,padding,mode):
        if (len(start)!=3 or len(end)!=3 or not 0<=padding<=100
                or any(not math.isfinite(v) or abs(v)>=2000000 for v in (*start,*end))
                or math.dist(start,end)>100000):return False
        if not self.geometry_clear(start,end,padding,mode,self.candidates(start,end,padding)):
            return False
        steps=max(1,math.ceil(math.dist(start,end)/100))
        sx,sy,sz=start
        dx,dy,dz=end[0]-sx,end[1]-sy,end[2]-sz
        height_at=self.terrain.height_at
        for i in range(steps+1):
            height=height_at(sx+dx*i/steps,sy+dy*i/steps)
            if height is None or not math.isfinite(height) or sz+dz*i/steps<=height+5:return False
        return True

    def geometry_clear(self,start,end,padding,mode,bounds):
        if self.doors is not None and self.doors.blocks(start,end,padding,mode):return False
        if self.destructibles is not None and self.destructibles.blocks(start,end,padding,mode):return False
        for bound in bounds:
            x,y,z,radius=bound
            if self.distance_to_segment((x,y,z),start,end)>radius+padding:continue
            if self.assets is None:return False
            entries=self.instances.get(bound)
            if not entries:return False
            for instance in entries:
                if instance is None:return False
                model=self.assets.get(instance.path)
                if model is None:return False
                a,b=instance.local_ray(start,end)
                if model.blocks(a,b,padding/instance.scale,mode):return False
        return True

    def loot_support(self,x,y,height):
        """Find terrain or an upward-facing solid close to the player's feet."""
        from offline_collision import bounds_entry
        from offline_indoor_loot import vertical_interval

        bottom,top=height-180,height+60
        floor=self.terrain.height_at(x,y)
        support=floor if floor is not None and bottom<=floor<=top else None
        if self.assets is None:
            return support
        start,end=(x,y,top),(x,y,bottom)
        for bound in self.candidates(start,end):
            if self.distance_to_segment(bound[:3],start,end)>bound[3]:
                continue
            for instance in self.instances.get(bound,()):
                if instance is None:
                    continue
                model=self.assets.get(instance.path)
                if model is None:
                    continue
                local_start,local_end=instance.local_ray(start,end)
                nodes=[model.root]
                while nodes:
                    node=nodes.pop()
                    if bounds_entry(local_start,local_end,node.lower,node.upper) is None:
                        continue
                    nodes.extend(node.children)
                    for shape in node.shapes:
                        hit=vertical_interval(instance,shape,x,y,bottom,top)
                        if hit is not None and hit[2]>=.85 and (support is None or hit[1]>support):
                            support=hit[1]
        return support

    def travel(self,start,end):
        if getattr(self.terrain,'bot_water_height',None) is None:
            return self.walk(start,end)
        return self.walk(start,end,water=True)

    def walk(self,start,end,*,water=False):
        if (len(start)!=3 or len(end)!=3 or any(not math.isfinite(v) or abs(v)>=2000000 for v in (*start,*end))
                or math.dist(start,end)>2500):return None
        # Validate the same whole-centimetre destination that the actor will
        # occupy. Rounding after the checks can put its feet inside a collider.
        end=(round(end[0]),round(end[1]),end[2])
        distance=math.dist(start[:2],end[:2])
        steps=max(1,math.ceil(distance/50))
        padding=35
        start_xy,end_xy=(*start[:2],0),(*end[:2],0)
        # A vertical body sample cannot hit a bound beyond the entire walk's
        # horizontal sweep. Screen those once before testing each sample.
        bounds=[bound for bound in self.candidates(start,end,padding)
                if self.distance_to_segment((*bound[:2],0),start_xy,end_xy)<=bound[3]+padding]
        previous=start[2]
        for i in range(steps+1):
            x,y=(a+(b-a)*i/steps for a,b in zip(start[:2],end[:2]))
            floor=self.terrain.height_at(x,y)
            if water:
                surface=foot_surface(self.terrain,floor)
                if surface is None:return None
                height,swimming=surface
            else:
                if floor is None or not math.isfinite(floor) or floor<6500:return None
                height,swimming=floor+5,False
            if abs(height-previous)>50:return None
            a,b=(x,y,height+35),(x,y,height+(100 if swimming else 135))
            if abs(b[2])>=2000000 or not self.geometry_clear(a,b,padding,'solid',bounds):return None
            previous=height
        return end[0],end[1],round(previous)
