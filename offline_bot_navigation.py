"""Small collision-checked routes for bots blocked by local obstacles."""
import heapq
import math
import time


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
