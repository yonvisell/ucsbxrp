# Test axle clearance and relate planning cells to positions in the arena.
from math import ceil, floor, sqrt
from settings import TURN_RADIUS_MM

PLANNING_CELL_MM = 100       # Distance between neighboring planning centers.
TRACKING_ALLOWANCE_MM = 12   # Additional distance beyond the chassis footprint.
CORNER_TOLERANCE_MM = 25     # Acceptance radius for an intermediate waypoint.


def segment_near_cell(x, y, dx, dy, length, left, bottom, right, top, radius, from_axle=False):
    # Return True if the segment comes within radius of this occupied rectangle (mm).
    # First test the two endpoints against their closest points on the rectangle.
    gx = x - min(max(x, left), right)
    gy = y - min(max(y, bottom), top)
    departure = gx * dx + gy * dy
    ex, ey = x + dx, y + dy
    if departure >= 0:
        gap_squared = gx * gx + gy * gy
        if gap_squared > radius * radius:
            return False
        # A new observation may put the existing axle inside the tracking allowance.
        # Permit a departure only if the chassis fits, distance strictly increases,
        # and the endpoint clears the full allowance. Every grid edge remains strict.
        if from_axle and departure > 0 and gap_squared > TURN_RADIUS_MM ** 2:
            gx, gy = ex - min(max(ex, left), right), ey - min(max(ey, bottom), top)
            return gx * gx + gy * gy <= radius * radius
        return True
    gx, gy = ex - min(max(ex, left), right), ey - min(max(ey, bottom), top)
    if gx * dx + gy * dy <= 0:
        return gx * gx + gy * gy <= radius * radius
    # The closest approach lies between the endpoints. Project onto the line normal.
    half_x, half_y = (right - left) / 2, (top - bottom) / 2
    gap = abs((left + half_x - x) * dy - (bottom + half_y - y) * dx)
    return gap <= half_x * abs(dy) + half_y * abs(dx) + radius * length


class ClearanceMap:
    # Use the measured cell areas and inset arena walls to decide where the axle can go.
    def __init__(self, measured):
        # measured owns the live occupancy rows. Search uses a copy taken while stopped.
        self.measured = measured
        self.bounds = measured.bounds
        xmin, ymin, xmax, ymax = self.bounds
        self.radius = TURN_RADIUS_MM + TRACKING_ALLOWANCE_MM
        self.columns = ceil((xmax - xmin) / PLANNING_CELL_MM)
        self.height = ceil((ymax - ymin) / PLANNING_CELL_MM)
        self.size = self.columns * self.height
        # Precompute the axis coordinates once, including centers of partial edge cells.
        self.x = [0.5 * (xmin + i * PLANNING_CELL_MM + min(xmax, xmin + (i + 1) * PLANNING_CELL_MM))
                  for i in range(self.columns)]
        self.y = [0.5 * (ymin + i * PLANNING_CELL_MM + min(ymax, ymin + (i + 1) * PLANNING_CELL_MM))
                  for i in range(self.height)]
        self.search_rows = measured.rows[:]  # Occupied measuring cells at search start.

    def snapshot(self):
        # Freeze occupancy for one A* search so its graph stays fixed between expansions.
        for row in range(len(self.search_rows)):
            self.search_rows[row] = self.measured.rows[row]

    def column(self, cell):
        # Return the planning column for this integer cell index.
        return cell % self.columns

    def row(self, cell):
        # Return the planning row for this integer cell index.
        return cell // self.columns

    def center(self, cell):
        # Return the planning center (x_mm, y_mm) for a waypoint or endpoint connection.
        return self.x[self.column(cell)], self.y[self.row(cell)]

    def clear_leg(self, start, end):
        # Test the continuous leg from the actual axle to a waypoint against the live map.
        return self.segment_clear(start[0], start[1], end[0], end[1], self.measured.rows, True)

    def segment_clear(self, x, y, ex, ey, rows, from_axle=False):
        # Return True if the swept disk clears all occupied cell areas and known walls.
        xmin, ymin, xmax, ymax = self.bounds
        radius = self.radius
        left, right = min(x, ex) - radius, max(x, ex) + radius
        bottom, top = min(y, ey) - radius, max(y, ey) + radius
        # If the axle starts inside the tracking allowance along a wall, it may
        # move back into the arena provided the chassis itself fits at the start.
        start_radius = TURN_RADIUS_MM if from_axle else radius
        if not (xmin + start_radius < x < xmax - start_radius and
                ymin + start_radius < y < ymax - start_radius and
                xmin + radius < ex < xmax - radius and ymin + radius < ey < ymax - radius):
            return False
        size = self.measured.cell_mm
        first = max(0, ceil((left - xmin) / size) - 1)
        last = min(self.measured.columns - 1, floor((right - xmin) / size))
        mask = ((1 << (last - first + 1)) - 1) << first
        dx, dy = ex - x, ey - y
        length = sqrt(dx * dx + dy * dy)
        for row in range(max(0, ceil((bottom - ymin) / size) - 1),
                         min(len(rows), floor((top - ymin) / size) + 1)):
            occupied = rows[row] & mask
            if occupied:
                by = ymin + row * size
                for col in range(first, last + 1):
                    if occupied & self.measured.column_bits[col]:
                        bx = xmin + col * size
                        if segment_near_cell(x, y, dx, dy, length, bx, by,
                                             min(bx + size, xmax), min(by + size, ymax), radius, from_axle):
                            return False
        return True

    def traversable_neighbors(self, cell):
        # Yield the cells one legal north, south, east or west step from cell on the search map.
        col, row = self.column(cell), self.row(cell)
        for dc, dr in ((1, 0), (0, 1), (-1, 0), (0, -1)):
            nc, nr = col + dc, row + dr
            if 0 <= nc < self.columns and 0 <= nr < self.height:
                if self.segment_clear(self.x[col], self.y[row], self.x[nc], self.y[nr], self.search_rows):
                    yield nr * self.columns + nc

    def connections(self, point, from_axle=False):
        # Return nearby planning centers with a clear segment to point, nearest first.
        x, y = point
        xmin, ymin, _, _ = self.bounds
        col = floor((x - xmin) / PLANNING_CELL_MM)
        row = floor((y - ymin) / PLANNING_CELL_MM)
        options = []  # At most nine (squared distance, cell index) pairs.
        for nr in range(max(0, row - 1), min(self.height, row + 2)):
            for nc in range(max(0, col - 1), min(self.columns, col + 2)):
                cx, cy = self.x[nc], self.y[nr]
                if self.segment_clear(x, y, cx, cy, self.search_rows, from_axle):
                    options.append(((cx - x) ** 2 + (cy - y) ** 2, nr * self.columns + nc))
        options.sort()
        return [pair[1] for pair in options]

    def route_waypoints(self, path, axle, goal):
        # Keep changes of grid direction and the exact delivery point. Return None if
        # the live map or corner tolerance makes any required connection unusable.
        turns = [self.center(path[0])]  # Entry center is needed only for some off-grid starts.
        for i in range(1, len(path) - 1):
            if path[i] - path[i - 1] != path[i + 1] - path[i]:
                turns.append(self.center(path[i]))
        if len(path) > 1:
            turns.append(self.center(path[-1]))
        if len(turns) > 1 and self.clear_leg(axle, turns[1]):
            turns.pop(0)
        previous = turns[-2] if len(turns) > 1 else axle
        if self.segment_clear(previous[0], previous[1], goal[0], goal[1], self.measured.rows, len(turns) == 1):
            turns[-1] = goal
        elif turns[-1] != goal:
            turns.append(goal)
        while len(turns) > 1:
            dx, dy = axle[0] - turns[0][0], axle[1] - turns[0][1]
            if dx * dx + dy * dy > CORNER_TOLERANCE_MM ** 2:
                break
            turns.pop(0)  # The controller would accept this corner immediately.
        previous = axle
        for i, point in enumerate(turns):
            if not self.segment_clear(previous[0], previous[1], point[0], point[1], self.measured.rows, i == 0):
                return None
            previous = point
        return turns
