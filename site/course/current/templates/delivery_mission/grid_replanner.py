# Plan a route from the XRP's axle position to the delivery point using the measured map.
from array import array
from clearance_map import ClearanceMap, CORNER_TOLERANCE_MM
from open_set import OpenSet

NO_PARENT = -1           # The entry cell has no predecessor on its path.
EXPANSIONS_PER_STEP = 4  # Service sensing and localization after this many A* expansions.


class GridReplanner:
    # Keep a clear waypoint leg or replace it with waypoints around mapped obstacles.

    def __init__(self, measured, goal, hold_position):
        # measured is the MeasuredMap updated by ultrasound. goal is the fixed delivery position (x, y) in mm.
        # hold_position() applies a stop command for one control step and returns the latest
        # axle position in mm. It keeps the robot's sensors and pose estimate current during search.
        self.clearance = ClearanceMap(measured)
        self.goal = goal
        self.hold_position = hold_position
        size = self.clearance.size  # Number of cells on the planning grid.
        self.g = array('i', [size] * size)           # Best path cost from the entry, in steps.
        self.parent = array('i', [NO_PARENT] * size)  # Preceding cell on each best path.
        self.open_set = OpenSet(size, self.g)         # Discovered cells awaiting expansion.

    def update_route(self, axle, active_waypoint):
        # Decide whether to replace the current route. Called by the mission when the map,
        # axle position or active waypoint changes enough to warrant a clearance check.
        # Inputs
        #   axle, active_waypoint  Estimated axle position and current waypoint, each (x, y) in mm.
        # Output
        #   None preserves the route. A list of (x, y) waypoints replaces it.
        #   An empty list means no usable route to the delivery point was found.
        # Test the segment to active_waypoint with self.clearance.clear_leg(axle, active_waypoint).
        # If it is obstructed, self.find_detour() plans from the axle to the original delivery point.
        raise NotImplementedError("Complete GridReplanner.update_route in grid_replanner.py")

    def expand_one(self, grid, goal_cell, open_set, g, parent):
        # Select one planning cell for A* and examine the paths through it to its neighbors.
        # Inputs
        #   grid       Planning grid for this search. A cell is an integer index; grid.column(cell)
        #              and grid.row(cell) give its coordinates. grid.traversable_neighbors(cell)
        #              gives the side-adjacent cells that the chassis can safely reach in one step.
        #   goal_cell  Index of the cell connected to the delivery point for this search.
        #   open_set   Priority queue of cells to examine. open_set.count is its current size.
        #   g, parent  Arrays indexed by cell: best known cost in grid steps and preceding cell.
        #              The entry has cost 0 and parent NO_PARENT. grid.size denotes an unreached cost.
        # Output
        #   Return None to continue searching, [] when the open set is exhausted, or the
        #   ordered list of cell indices from entry to goal_cell when the goal is selected.
        #   Update the open set, costs and parents in place when a shorter path is found.
        # Check whether the queue has a cell to select before open_set.remove_lowest_priority().
        # If the selected cell is the goal, use the predecessors to recover the path in driving order.
        #
        # For any other cell, consider one grid step to each traversable neighbor. Which steps
        # improve g? Use the new cost and Manhattan distance to the goal to assign a priority
        # with open_set.insert_or_update(neighbor, priority).
        raise NotImplementedError("Complete GridReplanner.expand_one in grid_replanner.py")

    def find_detour(self):
        # Supplied routing procedure. Return waypoints (x, y) in mm ending at self.goal,
        # or [] if no tested connection yields a route on the current map.
        grid = self.clearance
        axle = self.hold_position()
        for attempt in range(2):
            if grid.clear_leg(axle, self.goal):
                return [self.goal]
            grid.snapshot()  # Keep the graph fixed while A* searches; motion checks use the live map.
            entries = grid.connections(axle, from_axle=True)
            exits = grid.connections(self.goal)
            latest_axle = axle
            isolated = []  # Entries from which none of the exits can be reached.
            for exit_cell in exits:
                disconnected = []  # Entries already known to have no path to this exit.
                for entry in entries:
                    if entry in isolated or entry in disconnected:
                        continue
                    path = self.search_grid(entry, exit_cell)
                    latest_axle = self.hold_position()
                    if path:
                        route = grid.route_waypoints(path, latest_axle, self.goal)
                        if route is not None:
                            return route
                    else:
                        # An exhausted open set identifies the entire region reachable from entry.
                        # Skip other entries in that region when they would repeat a failed search.
                        any_exit = any(self.g[cell] < grid.size for cell in exits)
                        skip = disconnected if any_exit else isolated
                        for cell in entries:
                            if self.g[cell] < grid.size:
                                skip.append(cell)
            # The latest map or pose can invalidate a path during a search. Try once more
            # if either changed enough to affect the choice of endpoint connections.
            moved = (latest_axle[0] - axle[0]) ** 2 + (latest_axle[1] - axle[1]) ** 2
            if grid.measured.rows == grid.search_rows and moved <= CORNER_TOLERANCE_MM ** 2:
                break
            axle = latest_axle
        return []

    def search_grid(self, entry, goal_cell):
        # Supplied A* loop. entry and goal_cell are indices on one snapshot of the planning grid.
        # Return a path of cell indices in driving order, or [] if these cells are disconnected.
        grid = self.clearance
        self.open_set.clear()
        for cell in range(grid.size):
            self.g[cell] = grid.size  # A shortest path can use at most grid.size - 1 steps.
        self.g[entry] = 0
        self.parent[entry] = NO_PARENT
        h = abs(grid.column(entry) - grid.column(goal_cell)) + abs(grid.row(entry) - grid.row(goal_cell))
        self.open_set.insert_or_update(entry, h)

        # With unit steps and Manhattan distance, A* expands each cell at most once.
        # The final call can report exhaustion. The bound also catches a stalled student search.
        for count in range(1, grid.size + 2):
            path = self.expand_one(grid, goal_cell, self.open_set, self.g, self.parent)
            if path is not None:
                return path
            if count % EXPANSIONS_PER_STEP == 0:
                self.hold_position()
        raise RuntimeError("Check expand_one: select a minimum-priority cell, update only shorter "
                           "paths, and return [] when the open set is empty.")
