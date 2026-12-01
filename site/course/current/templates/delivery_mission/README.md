# Challenge 4 · Delivery Mission

## Task

**Drive the XRP from the start box to the delivery point without contacting any obstacle or arena wall.** The delivery is successful when the axle midpoint finishes within 50 mm of the point, at any heading. The robot knows its starting pose, the arena boundaries and the delivery coordinates. Obstacle locations are unknown. As the XRP drives, it uses its forward ultrasound range sensor to map obstacles that could block the route. The default delivery point is at \((1174, 100)\) mm, near the far end of the arena.

**Implement two methods in [grid_replanner.py](grid_replanner.py).** In `update_route`, determine whether the current waypoint can still be approached safely. In `expand_one`, implement one step of A\* search so the robot can find a detour when an obstacle blocks the route. The supplied program converts the resulting grid path into waypoints. Your Challenge 3 controller drives the robot toward each waypoint in turn.

## 1. Prepare your project

Five editable files receive work you have already completed. The new programming is in `grid_replanner.py`.

1. **Transfer your Challenge 3 modules.** Copy your completed `sensor_processor.py`, `differential_drive.py`, `localization.py` and `navigation_controller.py` into the files with the same names here. Copy the complete navigation controller, including the heading gain (`K_Heading`) and steering filter time constant (`STEERING_FILTER_TIME_S`) you used in Challenge 3.
2. **Transfer your map update.** Copy the function `update_occupancy(grid, crossed_cells, hit_cell)` into [occupancy_update.py](occupancy_update.py). Retain the Challenge 4 value of `CLEAR_PASSES`. Two subsequent scans must cross a previously occupied cell before it is marked free. Another hit in that cell restarts the count. (See *Exercise · Reactive Driving and Mapping*, “Implementing update_occupancy.”)
3. **For the physical XRP, enter your team's calibration** in [settings.py](settings.py). Copy the wheel diameter, encoder counts per revolution, track width, and the left and right start commands and speed-command gains from Challenge 3. Preserve the other Challenge 4 settings. For Virtual XRP, the supplied virtual calibration is already in effect.

### Project files

<div class="delivery-file-inventory">

| File | Role in the mission |
| --- | --- |
| [grid_replanner.py](grid_replanner.py) | **Implement** `update_route` and `expand_one`. The supplied methods in this class choose grid connections and run the search. |
| [sensor_processor.py](sensor_processor.py), [localization.py](localization.py) | **Transfer** from Challenge 3. Compute wheel measurements and estimate pose from wheel travel and camera-based GPS. |
| [navigation_controller.py](navigation_controller.py), [differential_drive.py](differential_drive.py) | **Transfer** from Challenge 3. Steer toward the active waypoint and convert the motion command into left and right wheel speeds. |
| [occupancy_update.py](occupancy_update.py) | **Transfer** your function from Reactive Driving and Mapping. It updates cell states and scan counts. |
| [settings.py](settings.py) | **Configure** physical calibration here. This file also sets the destination, drive speeds and mapping range. |
| [main.py](main.py), [waypoint_follower.py](waypoint_follower.py) | **Supplied.** The mission loop checks the route. The follower passes waypoints to the controller and varies the steering to scan while driving. |
| [occupancy_map.py](occupancy_map.py), [measured_map.py](measured_map.py) | **Supplied.** The grid stores cell states. The mapper identifies the cells along the beam and calls your occupancy update. |
| [clearance_map.py](clearance_map.py), [open_set.py](open_set.py) | **Supplied.** The clearance map checks grid steps and waypoint legs and converts a cell path to waypoints. The open set orders cells by A\* priority. |
| [robot_setup.py](robot_setup.py), [supplied_settings.py](supplied_settings.py), [world.json](world.json) | **Supplied.** Setup connects the course modules and library wheel-speed controller, checks the map update and search before driving, and applies target settings. The world file defines the arena and starting pose. |
| [occupancy_display.py](occupancy_display.py) | **Supplied.** Sends the measured map and issued route to Monitor. In Virtual XRP it also records the search for replay. |

</div>

## 2. Check the active leg

### Supplied sensing and navigation

The XRP begins with one waypoint, the delivery point. Its **active leg** is the straight segment from the current estimated axle midpoint to the waypoint the controller is pursuing. The supplied clearance calculation checks whether the chassis could follow that segment without touching a wall or an occupied cell. It uses a disk enclosing the chassis and allows for tracking error.

The occupancy grid has 50 mm cells. The mapper projects each new range estimate along the beam centerline, up to 500 mm from the sensor. A reflection attributed to an obstacle within that distance can mark a cell occupied. A more distant reflection gives free-space evidence only along the first 500 mm. Unknown space remains available for planning, so a leg that is clear on the current map may become blocked as the robot approaches. While driving more than 220 mm from its active waypoint, the follower steers alternately left and right to scan a wider region. It limits the sweep to the turn rate available after steering toward the waypoint and ends the sweep near the waypoint.

### Your task · Implement `update_route`

The mission calls `update_route(axle, active_waypoint)` on the first leg, when the active waypoint or set of occupied cells changes, or when the estimated axle midpoint moves 25 mm from its position at the previous check. Both arguments are positions in the arena, in mm.

1. Test the active leg with `self.clearance.clear_leg(axle, active_waypoint)`. If the leg is clear, return `None`. The controller continues on its existing route.
2. If the leg is blocked, return the result of `self.find_detour()`. This supplied method plans to the original delivery point, even when the obstruction was encountered on the way to an intermediate waypoint.

### Supplied replanning · From a blocked leg to a new route

The mission checks the active leg while the XRP drives. If the leg is blocked, your `update_route` calls the supplied `find_detour` in [grid_replanner.py](grid_replanner.py). This method commands zero wheel speeds and checks the direct leg from the latest estimated position to the delivery point. If that leg is clear, the delivery point becomes the only waypoint.

Otherwise, the method takes a snapshot of the occupied cells. It tests nearby planning-cell centers for a clear connection to the robot at one end and to the delivery point at the other. A\* searches between a pair of these centers using horizontal and vertical steps on the 100 mm planning grid. After every four expansions that continue the search, [main.py](main.py) takes a control step with zero wheel speeds, reads the sensors, and updates the map and pose estimate. A\* continues on its original snapshot. Before issuing the waypoints, the replanner checks their legs against the latest map and estimated position. If the XRP coasted closer to a different entry cell while stopping, the replanner checks that connection before directing it back to the original entry center.

![A blocked direct leg, the grid path around the obstacle, and the waypoints issued to the controller.](figures/cells-to-waypoints.svg)

_Figure 1. At left, the direct leg from S to G crosses the obstacle. At right, follow the dashed A\* path one cell east, then one cell north. The first solid blue leg reaches the same center, (2, 3), on a clear diagonal. The controller then drives to (2, 4), follows the straight grid section to (7, 4), and turns toward G. The circles mark the intermediate waypoints._

**From cells to waypoints.** The supplied `route_waypoints` replaces successive grid steps with one straight leg if the segment intersects the intervening planning squares in path order and the chassis clears walls and occupied cells along the entire leg. In Figure 1 the first diagonal touches the corner of the intervening square. Extending that diagonal directly from S to (2, 4) would miss the square at (2, 2), so the command preserves the waypoint at (2, 3). It needs no intermediate waypoint along the straight section from (2, 4) to (7, 4).

In this example S and G lie at cell centers. In the arena the issued route starts at the latest estimated axle position and ends at the exact delivery point. The connections at those ends can extend beyond the dashed line, which joins only grid centers. The controller receives the waypoints in arena coordinates (mm).

If the entry center is already within the controller’s 25 mm waypoint tolerance, the replanner can join the first grid edge partway along it. It checks clearance to that point and along the next leg. The final waypoint is always the exact delivery point. If no tested connection yields a usable route, `find_detour` returns `[]`. The mission can retry after a short retreat along its recent approach if that restores room to turn. Otherwise it stops.

## 3. Find a cell path with A\*

### What A\* computes

Treat the planning grid as a graph. Each cell center is a vertex. Two side-adjacent centers are connected by an edge if the chassis has clearance along the step between them. Each edge costs one. Given the entry and goal cells and the occupied cells at the start of this search, A\* finds a path with the fewest legal steps, or determines that the goal is unreachable from this entry.

The **open set** contains the cells discovered so far that are awaiting expansion. To select which cell to expand, A\* uses two quantities. For cell `c`, \(g(c)\) is the smallest cost found so far from the entry to that cell. The heuristic \(h(c)\) estimates the remaining cost to the goal. If \((j,k)\) and \((j_G,k_G)\) are the column and row of the cell and goal, respectively, then

\[
h(c)=|j-j_G|+|k-k_G|,\qquad f(c)=g(c)+h(c).
\]

Here \(h\) is the **Manhattan distance (city block distance)**. Each grid step changes one coordinate by one, so reaching the goal requires at least \(h\) more steps. The supplied open set selects the cell with the smallest \(f\), breaking ties in favor of the larger \(g\). Figure 2 shows how the cost already incurred and the distance still to go determine that priority.

The grid cost is measured in steps. The controller drives in continuous space. For the first leg of Figure 1, A\* takes two grid steps and the controller drives toward the diagonal waypoint, a straight-line distance of \(\sqrt{2}\) cell widths.

![Three stages of A-star search showing the selected cell, open cells and the recovered grid path.](figures/astar-grid-search.svg)

_Figure 2. In the left panel, the dashed line follows four grid steps from S to the selected cell. The purple dimensions give the remaining displacement to the goal, six columns right and one row down. Their sum gives the Manhattan distance of seven steps. The middle panel shows the priorities of the open cells. In the right panel the search has selected the goal. Its parent links recover a shortest path of 13 steps._

### Your task · Implement `expand_one`

The supplied `search_grid` sets `g[entry]` to zero, inserts the entry in `open_set` with priority `h(entry)`, and calls your `expand_one(grid, goal_cell, open_set, g, parent)` repeatedly. The arguments `grid` and `goal_cell` specify the planning grid and goal cell index for this search. Array `g` stores the best cost found for each cell. Unreached cells start at `grid.size`, greater than the length of any shortest path. Array `parent` records the preceding cell on each improved path. On each call, select the next cell, then either recover the path or examine its neighbors.

1. **Select a cell.** If `open_set.count` is zero, return `[]`. No path connects this entry and goal. Otherwise use `open_set.remove_lowest_priority()` to select the next cell.
2. **If the selected cell is the goal, return its path.** Follow `parent` from the goal back to the entry, whose parent is `NO_PARENT`. Return the indices in order from entry to goal, including both.
3. **For any other selected cell, examine its neighbors.** Use `grid.traversable_neighbors(cell)` to get the neighbors reachable in one step. For each, compare the cost through the selected cell with the neighbor's stored cost. For a strictly shorter path, update the cost and parent, compute \(h\) using `grid.column` and `grid.row`, and call `open_set.insert_or_update(neighbor, priority)` with the neighbor's new \(g+h\). Return `None` after examining all neighbors so that `search_grid` continues.

For example, in Figure 2 the selected cell at left has \(g=4\) and \(h=7\). Moving one cell upward leads farther from the goal, giving that neighbor \(g=5\), \(h=8\), and priority 13. If this is the shortest path found so far to that neighbor, store the selected cell as its parent and give it priority 13.

Blue cells have already been expanded (the **closed set**). Your method can use the supplied cost array without maintaining a separate closed set. Manhattan distance changes by at most one along a single step. With this heuristic, a minimum-priority cell has already attained its shortest-path cost when selected, so a later path cannot lower its cost and reinsert it.

![Flowchart of the route check showing the two student methods and their calls within the supplied replanner.](figures/route-check.svg)

_Figure 3. A route check that retains the current route or finds a replacement. Shaded boxes are your methods. Reaching the goal cell produces a candidate path. If its waypoint legs fail the clearance check, the supplied replanner can try another grid connection or repeat the search on an updated map._

## 4. Check your solution

Complete both methods and transfer your earlier code before running. At startup, the program checks a hit on a separate one-cell map and calls your expansion with an empty open set. An unfinished starter stops before driving.

1. **Trace two search outcomes by hand.** Use your implementation of `expand_one` to predict the return value for each call. With identical entry and goal cells, the first call should return a list containing just that index. With a distinct goal and no reachable neighbor of the entry, the first call should return `None` with an empty open set. The second should return `[]`.
2. **Check the direct route.** Select **No obstacles** in **Monitor → World → Obstacles**, then **Compile** and **Run**. The delivery point should remain the only waypoint.
3. **Drive around an obstacle.** Choose **Two delivery obstacles** and run again. Identify the first occupied cells that block the active leg and use **World time** to inspect the next route check. Find a corner where the dashed cell path and the solid commanded route diverge. Follow the robot trajectory through that corner to see which waypoint the controller pursued. New observations from a different angle can reveal more of the same obstacle and require another detour.
4. **Assess the delivery.** Check for **Contact** in World and read the result and elapsed time in the program output. The mission stops within 35 mm in its estimated position to allow for localization error. In Virtual XRP, use Monitor's **ground truth x** and **ground truth y** to assess the 50 mm scoring radius. For the default goal, the final position error in mm is \(\sqrt{(x-1174)^2+(y-100)^2}\).

### Reading the World view

| Display | What to look for |
| --- | --- |
| **Occupancy map** | Green shading shows measured free space and orange shows occupied cells. Turn off **A\* search** to see the 50 mm grid lines. **Show obstacles** shows the simulator fixtures in Virtual XRP or the selected reference layout in physical mode. A reflection can originate off the beam centerline, so the mapped edge can extend past an actual corner. |
| **A\* search** (Virtual XRP) | Lines enclose 100 mm planning cells. Yellow cells are open, labeled with \(f=g+h\) in steps. Pale blue cells have been expanded. Gray marks centers excluded by clearance. Search cells may extend into space the sensor has yet to observe. |
| **A\* cell path** (Virtual XRP) | The dashed line joins side-adjacent cell centers. During a search it leads to the selected cell. When the search succeeds it reaches the goal cell. |
| **Commanded waypoint route** | The solid blue line joins the waypoints of the current issued route, starting where the replanner issued it. A hollow blue marker identifies the next intermediate waypoint. The dot at the center of **Goal** marks the delivery point. |
| **Robot trajectory** | The trace joins recorded positions of the axle midpoint. Virtual XRP shows the simulated ground truth in teal. On a physical XRP the trace uses the estimated pose. |

At delivery the temporary route and search annotations clear. Move **World time** back to inspect them. On a physical XRP the map, issued route, waypoints and driven path are available. Localization combines wheel travel with 1 Hz camera-based GPS. The mission waits for the first accepted camera fix before driving and stops if fixes are lost.

### Optional experiments

In **Three breakwaters**, three walls project into the arena from alternating sides. Compare the A\* cell path and the commanded route as each successive opening comes into view. For a contrast in obstacle shape, try **Freight sheds** or **Three oval basins** and examine where a newly occupied cell first blocks the active leg.

For a tuning experiment, compare runs on the same layout. If the driven path overshoots a corner, reduce **Cruise speed** and compare the traces. If a turn takes a long time while the steering command is at its limit, increase **Max. turn rate** and examine the approach to the next waypoint.
