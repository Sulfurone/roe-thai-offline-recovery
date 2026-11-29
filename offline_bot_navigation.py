"""Small collision-checked routes for bots blocked by local obstacles."""
import heapq
import math
import time


class ZoneNavigation:
    """Share one terrain route map for all bots heading to the same circle."""

    CELL = 3200
    STEPS = ((1,0),(-1,0),(0,1),(0,-1),(1,1),(1,-1),(-1,1),(-1,-1))

    def __init__(self, terrain):
        self.terrain = terrain
        self.cells = math.ceil(terrain.width / self.CELL)
        self.heights = {}
        self.target = None
        self.frontier = []
        self.costs = {}
        self.routes = {}

    def point(self, node):
        return tuple(min(self.terrain.width-1, index*self.CELL+self.CELL/2) for index in node)

    def node(self, x, y):
        return int(x//self.CELL), int(y//self.CELL)

    def height(self, node):
        if node not in self.heights:
            self.heights[node] = self.terrain.height_at(*self.point(node))
        return self.heights[node]

    def prepare(self, target):
        if target == self.target:
            return
        self.target = target
        self.frontier.clear()
        self.costs.clear()
        self.routes.clear()
        x,y = self.node(*target)
        candidates = [(x+dx,y+dy) for dx in range(-2,3) for dy in range(-2,3)
                      if 0<=x+dx<self.cells and 0<=y+dy<self.cells]
        for node in sorted(candidates,key=lambda node:math.dist(self.point(node),target)):
            height = self.height(node)
            if height is not None and math.isfinite(height) and height >= 6500:
                heapq.heappush(self.frontier,(0.,node,None))
                self.costs[node]=0.
                break

    def advance(self):
        deadline = time.perf_counter() + .003
        for _ in range(140):
            if not self.frontier or time.perf_counter() >= deadline:
                break
            cost,node,following = heapq.heappop(self.frontier)
            if node in self.routes:
                continue
            self.routes[node] = following
            x,y = self.point(node)
            z = self.height(node)
            for dx,dy in self.STEPS:
                other = node[0]+dx,node[1]+dy
                if (not 0<=other[0]<self.cells or not 0<=other[1]<self.cells
                        or other in self.routes):
                    continue
                px,py = self.point(other)
                end = self.height(other)
                distance = math.hypot(x-px,y-py)
                if end is None or not math.isfinite(end) or end<6500 or abs(end-z)>.55*distance:
                    continue
                middle = self.terrain.height_at((x+px)/2,(y+py)/2)
                if (middle is None or not math.isfinite(middle) or middle<6500
                        or max(abs(middle-z),abs(middle-end))>.32*distance):
                    continue
                length = cost+distance+2*(abs(middle-z)+abs(middle-end))
                if length < self.costs.get(other,math.inf):
                    self.costs[other] = length
                    heapq.heappush(self.frontier,(length,other,node))

    def waypoint(self, point, destination, blocked=()):
        node = self.node(*point[:2])
        next_node = self.routes.get(node)
        if node not in self.routes or (node,next_node) in blocked:
            next_node = None
            # A coast or ridge can make a cell center unwalkable while the
            # bot stands on dry ground near the edge of the same cell.
            adjacent = [(node[0]+dx,node[1]+dy) for dx,dy in self.STEPS]
            reachable = [other for other in adjacent if other in self.routes and (node,other) not in blocked]
            for other in sorted(reachable,key=lambda other:self.costs[other]):
                x,y = self.point(other)
                distance = math.dist((x,y),point[:2])
                middle = self.terrain.height_at((x+point[0])/2,(y+point[1])/2)
                if (middle is not None and math.isfinite(middle) and middle>=6500
                        and max(abs(middle-point[2]),abs(middle-self.height(other)))<=.32*distance):
                    next_node = other
                    break
        if next_node is None or math.dist(point[:2],destination[:2]) < self.CELL:
            return destination
        return (*self.point(next_node),point[2])


class ZoneDetour:
    """Resume the local collision search over several AI updates."""

    STEP = 300
    LIMIT = 180
    EXTENT = 20

    def __init__(self, start, destination):
        self.start = start
        self.destination = destination
        self.positions = {(0,0): start}
        self.parents = {}
        self.costs = {(0,0): 0.}
        self.frontier = [(math.dist(start[:2],destination[:2]),(0,0))]
        self.visited = set()
        self.best = (0,0)
        self.best_distance = math.dist(start[:2],destination[:2])
        self.edges = iter(())

    def advance(self, visibility):
        deadline = time.perf_counter() + .004
        for _ in range(6):
            edge = next(self.edges,None)
            if edge is None:
                while self.frontier and len(self.visited)<self.LIMIT:
                    _,cell = heapq.heappop(self.frontier)
                    if cell not in self.visited:
                        break
                else:
                    return self.route()
                self.visited.add(cell)
                point = self.positions[cell]
                distance = math.dist(point[:2],self.destination[:2])
                if distance<self.best_distance:
                    self.best,self.best_distance=cell,distance
                if distance<=self.STEP or (math.dist(point[:2],self.start[:2])>=1400
                        and distance+1000<math.dist(self.start[:2],self.destination[:2])):
                    return self.route()
                self.edges=iter([(cell,(cell[0]+dx,cell[1]+dy)) for dx,dy in ZoneNavigation.STEPS])
                edge=next(self.edges)
            cell, following = edge
            if max(map(abs,following))<=self.EXTENT and following not in self.visited:
                point=self.positions[cell]
                target=(self.start[0]+following[0]*self.STEP,
                        self.start[1]+following[1]*self.STEP,point[2])
                accepted=visibility.walk(point,target)
                if accepted is not None:
                    cost=self.costs[cell]+math.dist(point,accepted)
                    if cost<self.costs.get(following,math.inf):
                        self.costs[following]=cost
                        self.positions[following]=accepted
                        self.parents[following]=cell
                        heapq.heappush(self.frontier,
                            (cost+math.dist(accepted[:2],self.destination[:2]),following))
            if time.perf_counter()>=deadline:
                break
        return None

    def route(self):
        route=[]
        cell=self.best
        while cell!=(0,0):
            route.append(self.positions[cell])
            cell=self.parents[cell]
        return list(reversed(route))


def local_route(visibility, start, destination):
    step = 200
    extent = 5
    distance = math.dist(start[:2], destination[:2])
    if distance < 1:
        return []
    reach = min(distance, step * extent)
    goal = tuple(start[i] + (destination[i] - start[i]) * reach / distance for i in (0, 1))
    goal_cell = tuple(round((goal[i] - start[i]) / step) for i in (0, 1))
    frontier = [(math.dist(start[:2], goal), (0, 0))]
    positions = {(0, 0): start}
    costs = {(0, 0): 0.}
    parents = {}
    visited = set()
    best=(0,0)
    deadline = time.perf_counter() + .004
    while frontier and len(visited) < 64 and time.perf_counter() < deadline:
        _, cell = heapq.heappop(frontier)
        if cell in visited:
            continue
        visited.add(cell)
        point = positions[cell]
        if math.dist(point[:2],goal)<math.dist(positions[best][:2],goal):
            best=cell
        if cell == goal_cell:
            best=cell
            break
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
            following = cell[0] + dx, cell[1] + dy
            if max(map(abs, following)) > extent or following in visited:
                continue
            target = (start[0] + following[0] * step, start[1] + following[1] * step, point[2])
            accepted = visibility.walk(point, target)
            if accepted is None:
                continue
            cost = costs[cell] + math.dist(point, accepted)
            if cost >= costs.get(following, math.inf):
                continue
            positions[following] = accepted
            costs[following] = cost
            parents[following] = cell
            heapq.heappush(frontier, (cost + math.dist(accepted[:2], goal), following))
    route=[]
    while best!=(0,0):
        route.append(positions[best])
        best=parents[best]
    return list(reversed(route))
