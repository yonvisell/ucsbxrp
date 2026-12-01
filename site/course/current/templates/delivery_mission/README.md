# Challenge 4 · Delivery Mission

## The delivery

Drive the XRP to the delivery point without contacting a wall or an obstacle. The robot knows its starting pose, the arena boundaries and the delivery coordinates. It must discover obstacles along the way using its forward ultrasound range sensor. The default destination is at (1174, 100) mm, 350 mm from the far end wall and 100 mm to the left of the arena centerline as seen from the start. A successful delivery ends with the axle midpoint within 50 mm of the destination, at any heading.

In Challenge 3 your controller could drive to a specified waypoint. Here a newly observed obstacle can make that waypoint unsafe to approach directly. **Your assignment is to implement two methods in [grid_replanner.py](grid_replanner.py).** In `update_route` you decide whether the XRP can keep driving toward its active waypoint. In `expand_one` you implement the step that A* repeats to find a path around an obstruction. Your existing controller then drives the replacement route.

## 1. Bring forward your earlier work

Copy your completed `sensor_processor.py`, `differential_drive.py`, `localization.py` and `navigation_controller.py` from Challenge 3 into the files of the same names here. Together they measure wheel travel, estimate pose using wheel travel and camera-based GPS, and steer the robot toward a waypoint. Keep your heading gain (`K_Heading`) and steering filter (`STEERING_FILTER_TIME_S`) with your controller. The library supplies wheel-speed control.

In [settings.py](settings.py), enter your team's `LEFT_START_COMMAND`, `RIGHT_START_COMMAND`, `LEFT_SPEED_COMMAND_GAIN` and `RIGHT_SPEED_COMMAND_GAIN`, together with your `WHEEL_DIAMETER_MM`, `ENCODER_COUNTS_PER_REVOLUTION` and `TRACK_WIDTH_MM`. These calibrate your physical robot. Virtual XRP uses its own calibration. Keep this project's settings file so the mapping and delivery settings remain available. For the first run, use its navigation defaults. When tuning, compare `CRUISE_SPEED_MM_S`, `STEERING_RATE_RAD_S`, `APPROACH_SPEED_RATIO` and `SLOWDOWN_DISTANCE_MM` with the values that worked for your team in Challenge 3.

From *Reactive Driving and Mapping*, paste your completed `update_occupancy(grid, crossed_cells, hit_cell)` into [occupancy_update.py](occupancy_update.py). Keep this project's `CLEAR_PASSES` setting. By default, two scans must cross a previously occupied cell after its last hit before it can be marked free. A new hit resets the count.

## 2. Decide when to replace the route

Initially the controller has one waypoint, the delivery point. The straight segment from the estimated axle position to the waypoint currently being pursued is the **active leg**. On each new ultrasound range estimate, the program uses the pose to project the beam onto the **occupancy grid**. Your map update records what this observation indicates about the 50 mm cells along the beam. On a long direct approach the XRP steers gently left and right as it advances, so its narrow beam samples a wider region.

Whether the axle can travel along a leg depends on the width of the chassis as well as the position of the obstacles. The clearance calculation checks the space swept by a disk enclosing the chassis, with a small allowance for tracking error, against the walls and occupied cells. Unknown cells remain available for travel while the robot continues to observe them. In Figure 1 the direct leg crosses space excluded for the axle. A search on a coarser **planning grid** can connect S to G using north, south, east and west steps that give the chassis room to pass.

![A blocked direct leg and the grid path and temporary waypoints that replace it.](figures/cells-to-waypoints.svg)

*Figure 1. The ten-step grid path on the right changes direction three times. The controller receives the three circled turns and G as waypoints in arena coordinates. For example, all five eastward steps from (2, 4) to (7, 4) form one leg. With 100 mm cells, those five steps span 500 mm. Measured from the southwest corner of the grid, the center of cell (7, 4) is at (750, 450) mm.*

Implement `update_route(axle, active_waypoint)`. Both arguments are arena positions expressed as `(x_mm, y_mm)`. The mission calls this method when the active waypoint changes, a cell becomes or ceases to be occupied, or the axle has moved 25 mm since the previous check. Use `self.clearance.clear_leg(axle, active_waypoint)` to test the segment on the current map. If it is clear, return `None` to keep the current route. An obstacle observed alongside a leg may leave the leg entirely usable.

If the leg is blocked, return the result of the supplied `self.find_detour()`. Its destination is always `self.goal`, the original **delivery point**, even when the blocked leg leads to a temporary waypoint. While the XRP holds position, this method checks for a clear direct connection. If the direct leg is blocked, it uses a snapshot of the map to find nearby grid centers with clear connections to the axle and to the delivery point. For a pair of such centers, `search_grid` returns an ordered list of integer cell indices. The call `grid.route_waypoints(path, latest_axle, self.goal)` converts this path into waypoint positions `(x, y)` in mm and checks each leg against the latest map. The list retains the necessary turns and ends at the exact delivery coordinates. The mission passes that list to the waypoint follower, which starts the Challenge 3 controller on the replacement route.

An empty list means no usable route was found for the tested connections on this map. If a short retreat along its recent approach can restore room to turn, the XRP can back up and try again. Otherwise it stops.

## 3. Search the grid with A*

In [grid_replanner.py](grid_replanner.py), the supplied `search_grid` method sets the entry cell's cost to zero and places it in the **open set**, the cells discovered but still awaiting expansion. It then calls your `expand_one(grid, goal_cell, open_set, g, parent)` repeatedly. Expanding a cell means selecting it and examining the legal steps from it to its neighbors. The robot holds position throughout the search. Figure 2 shows three stages of the computation.

![A* selects a cell, searches a passage and recovers a shortest grid path.](figures/astar-grid-search.svg)

*Figure 2. The green line in the left panel leads from S to the selected cell in four steps. The dashed line counts seven more steps to G if walls are ignored. The middle panel shows cells of different priorities still in the open set. In the last panel G is selected, and its parent links give a path of 13 steps.*

Here `grid` is the planning grid used for this search, and `goal_cell` is the index of the cell connected to the destination. Each planning cell has an integer index. For cell `c`, `g[c]` holds the smallest number of steps found so far from the entry to `c`, and `parent[c]` identifies the preceding cell on that path. Each legal step costs one. Before the search, every cell except the entry has `g[c] = grid.size`. A shortest path never needs to revisit a cell, so this initial value exceeds the cost of any shortest path on the grid.

1. **Select the next cell.** If `open_set.count` is zero, no path connects this pair of endpoints. Return `[]`. Otherwise call `open_set.remove_lowest_priority()` to obtain the cell with the smallest value of \(f=g+h\). The heuristic \(h\) is the Manhattan distance to the goal cell. Compute \(h\) from the absolute difference in columns plus the absolute difference in rows, using `grid.column(cell)` and `grid.row(cell)`. Each step changes only one coordinate by one, so \(h\) is a lower bound on the remaining number of steps.
2. **Recover the path if the goal was selected.** Starting at `goal_cell`, follow the predecessor indices in `parent` to the entry. The entry's parent is `NO_PARENT` (−1), which marks the end of this backward search. Return the cell indices in driving order, from entry to goal, including both endpoints.
3. **Otherwise examine the neighboring cells.** For each neighbor in `grid.traversable_neighbors(cell)`, calculate the cost of reaching it through the selected cell. If that improves its stored cost, record the new cost and predecessor, then call `open_set.insert_or_update(neighbor, priority)` with the neighbor's new \(g+h\). After examining the neighbors, return `None` so `search_grid` makes the next call on the same arrays.

For example, the selected cell in the left panel of Figure 2 has \(g=4\) and \(h=7\). The white cell immediately above it is reachable in one more step. That step leads farther from G, giving the neighbor \(g=5\), \(h=8\) and a priority of 13. Its parent is the selected cell. This neighbor is now a candidate for expansion. The next selection depends on the priorities of *all* cells in the open set.

Blue cells in Figure 2 have already been expanded (the **closed set**). You do not need a second collection for them. Along one grid step, Manhattan distance can decrease by at most one, the cost of taking that step. With this heuristic, a minimum-priority cell already has its shortest-path cost when selected. Updating a neighbor only for a strictly lower cost therefore prevents a closed cell from being added again.

## 4. Check the search before driving

Use two small cases to trace the return values of `expand_one`. If the entry and goal are the same cell, the open set initially contains the goal with cost zero. The search should return a one-element path containing that index. If the entry and goal are distinct and the entry has no traversable neighbors, the first call selects the entry and adds no neighbors. The next call should return `[]`. The first case succeeds without taking a step. In the second, the search has exhausted the cells it can reach.

## 5. Run and interpret the delivery

1. **Check direct driving.** In Virtual XRP, open **Monitor → World** and choose **No obstacles** under **Obstacles**. After transferring the earlier code and completing `update_route`, select **Compile** and **Run**. The route should retain the delivery point as its only waypoint, so you can run this trial before implementing `expand_one`.
2. **Check a detour.** Complete `expand_one` and run **Two delivery obstacles**. Look for an occupied region that blocks the active leg, then a change in the dashed blue waypoint route. The orange ring identifies the active waypoint. As the XRP rounds a corner, additional observations can reveal another part of the same obstacle and cause a second replan. Use **Show obstacles** to compare the mapped cells with the actual fixtures. This changes only the display.
3. **Evaluate the finish.** The final line of program output gives the reason for stopping, elapsed time and estimated axle position. The controller accepts the final waypoint within 35 mm in the estimated pose. To assess the 50 mm delivery criterion in Virtual XRP, compare Monitor's **ground truth x** and **ground truth y** with the delivery coordinates. For the default destination the position error in mm is \(\sqrt{(x-1174)^2+(y-100)^2}\). Watch for **Contact** in World during the run.
4. **Improve a successful route.** Use **Round post** to check how the replanner responds to a different obstacle shape. If the robot approaches turns too fast, reduce **Cruise speed** in Live Controls and compare its trajectory at the same corner. If it spends much of the run turning in place, try increasing **Max. turn rate** at the same cruise speed and watch how accurately the XRP settles onto the next leg. Compare elapsed times on the same layout once the robot reaches the destination reliably without contact.

The **Center wall** spans 30% of the arena width and leaves about 427 mm on either side. **Two offset gates** has clear openings of about 433 mm and 413 mm. The staggered squares, round posts and ovals give different ultrasound returns as the robot approaches them.

If the direct trial succeeds but the obstructed trial fails, look first for occupied cells where the leg approaches the obstacle. If they never appear, inspect your occupancy update. If the map shows the obstruction, follow the results of `update_route` and `expand_one` to see where a replacement route should have been produced.

## Project files

| Work | Files | Purpose |
| --- | --- | --- |
| Implement | [grid_replanner.py](grid_replanner.py) | Decide whether the active leg needs replacement and implement one A* expansion. The class also contains the supplied code that starts and repeats the search. |
| Transfer from Challenge 3 | [sensor_processor.py](sensor_processor.py), [localization.py](localization.py) | Convert sensor inputs to measurements and estimate axle position and heading. |
| Transfer from Challenge 3 | [navigation_controller.py](navigation_controller.py), [differential_drive.py](differential_drive.py) | Follow an arena waypoint and convert the motion command to left and right wheel speeds. |
| Transfer from Reactive Driving and Mapping | [occupancy_update.py](occupancy_update.py) | Update cell states and scan counts from each observation. |
| Configure | [settings.py](settings.py) | Set the delivery coordinates (`DELIVERY_X_MM`, `DELIVERY_Y_MM`), calibration, speed, steering and mapping parameters. |
| Supplied | [occupancy_map.py](occupancy_map.py), [measured_map.py](measured_map.py) | Represent grid cells, project a range estimate onto the map and apply the occupancy update. |
| Supplied | [clearance_map.py](clearance_map.py), [open_set.py](open_set.py) | Check clearance for planning steps and waypoint legs, convert a cell path to waypoints, and maintain the A* open set. |
| Supplied | [main.py](main.py), [waypoint_follower.py](waypoint_follower.py) | Run the mission and give the issued waypoints to the Challenge 3 controller. |
| Supplied | [robot_setup.py](robot_setup.py), [supplied_settings.py](supplied_settings.py), [world.json](world.json) | Assemble the robot, select the target configuration, and define the arena and starting pose. |
| Supplied | [occupancy_display.py](occupancy_display.py) | Send the measured grid to Virtual XRP's World display. |

## Appendix · The navigation loop

At startup, [main.py](main.py) gives the follower one waypoint and gives the replanner the same delivery point. The follower passes the active waypoint to your Challenge 3 navigation controller, which computes forward speed and steering rate. Each call to `robot.step` applies the command, reads the sensors and updates the estimated pose. Wheel travel supplies successive pose estimates between 1 Hz camera-based GPS fixes. On a physical XRP the mission waits for the first accepted camera fix and stops if fixes are lost. A new range estimate can change the occupancy grid, which can in turn trigger a check of the active leg.

During a grid search the robot continues receiving measurements and updating its pose between groups of four cell expansions. Before issuing waypoints, the replanner checks the proposed segments against the latest map and axle position. Once the follower accepts a temporary waypoint within 25 mm, the leg to the next waypoint is checked from the current estimated axle position. Driving resumes toward that waypoint or along a newly planned route.
