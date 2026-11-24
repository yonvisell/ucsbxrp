# Exercise · Reactive Driving and Mapping

## Summary of Exercise

A fundamental problem in robot navigation is mapping an unknown or partially known environment. To map the space, the robot must determine which locations are free and which are occupied by objects or walls. Commonly, the map is an *occupancy grid*, a discrete representation of the space in which each grid cell is assigned a value indicating whether it contains an obstacle. If there is an obstacle in the cell, the cell is said to be *occupied*.

The robot navigates in the space, localizes itself, and maps the space. When the robot estimates its pose and the map jointly, this process is called *simultaneous localization and mapping* (SLAM). While navigating, the robot scans the environment using sensors such as lidar, radar, ultrasound range sensors, or cameras. Each scan provides information about whether the grid cells that were scanned are occupied. **Our task for this exercise is to implement the map update based on ultrasound scans.** The robot pose is known for this exercise.

## Task Summary

The XRP is in an arena that contains obstacles at unknown locations. Its task is to drive around the arena while avoiding walls and obstacles, and to map the locations of obstacles using the front-facing ultrasound range sensor. The robot constructs a map of \(N \times M\) square grid cells covering the arena. The side length of each cell is `CELL_MM`, in millimeters, in [settings.py](settings.py). Each cell has a state that can be read with `grid.state(cell)` and set with `grid.set_state(cell, state)`:

- **`UNKNOWN`** — It is unknown whether the cell is free or occupied. All cells have this state initially.
- **`FREE`** — The map indicates that the cell is free of obstacles.
- **`OCCUPIED`** — The map indicates that an obstacle occupies at least part of the cell.

The robot navigates using a variation of the Roomba-Style Avoidance demonstration. As it advances, it periodically steers to either side of its direction of travel. This allows it to scan a wider region than the narrow ultrasound beam covers at a single heading (±7.5° about the beam centerline). To avoid collisions with walls and mapped obstacles, the program accounts for the size of the robot when checking a proposed motion.

## Your Task: Implement occupancy_update.py to update the grid cell map from ultrasound scans

You will implement the entire function `update_occupancy` in [occupancy_update.py](occupancy_update.py). The program supplies the grid cell indices for each scan. The following example shows how those indices relate to an obstacle in the arena.

During execution, the robot pose \((x_{\rm robot}, y_{\rm robot}, \theta)\) is known. The position is the axle midpoint in millimeters, and the heading \(\theta\) is measured counterclockwise from the positive \(x\) axis. The unit vector in the heading direction is \(\mathbf{u}=(\cos\theta,\sin\theta)\). Suppose a scan yields an *ultrasound range estimate* \(r\), the distance from the sensor to the point on the obstacle that reflected the pulse. The sensor is mounted a distance \(d\) ahead of the axle midpoint. Its position \(S\) and the approximate position \(E\) of the point of reflection are

\[
S=(x_{\rm robot}, y_{\rm robot})+d\,\mathbf{u},\qquad E=S+r\,\mathbf{u}.
\]

![Sensor position, heading, beam centerline and point of reflection.](figures/echo-geometry.svg)

*Figure 1. The range estimate gives a distance from the sensor at S. The reflection could have come from any point on the arc. The program approximates its position by the point E on the beam centerline.*

If the scan detects an obstacle in the arena, the grid cell containing \(E\) is marked `OCCUPIED`. Its index is `hit_cell`. Between the sensor and this cell, the beam centerline passes through a sequence of grid cells. Their indices form the list `crossed_cells`, in order from the sensor toward the obstacle (Figure 2).

![Five numbered cells along the beam centerline and the cell containing the point of reflection.](figures/beam-crossings.svg)

*Figure 2. The white dot marks the ultrasound range sensor. The beam centerline passes through cells 1–5, including a short segment in the corner of cell 2. The dark dot marks E, the calculated point of reflection on the beam centerline. The cell containing that point is separate from the five numbered cells.*

For the scan in Figures 2 and 3a–b, the two cell-index arguments have the following values. Each pair is a `(column, row)` index into the grid.

```python
crossed_cells = [(8, 7), (8, 6), (9, 6), (9, 5), (10, 5)]
hit_cell = (10, 4)
```

### Arguments to update_occupancy

`update_occupancy(grid, crossed_cells, hit_cell)` updates the occupancy grid in place and returns `None`.

- **`grid`** — The map of all \(N \times M\) cells, including their states from previous scans.
- **`crossed_cells`** — A sequence of indices of the cells the beam centerline passed through, excluding `hit_cell`. It can be empty, for example when the point of reflection and the sensor lie in the same cell.
- **`hit_cell`** — The index of the cell containing the point of reflection calculated for an obstacle, or `None` when the scan provides no obstacle cell. For example, a known arena wall can account for the reflection. The scan can still identify free space between the sensor and the wall.

![Occupancy grid before and after applying the scan shown in Figure 2.](figures/beam-update.svg)

*Figure 3. Before the update (3a), cells 1–4 are already free. The two outlined cells, cell 5 and the cell containing the point of reflection, are unknown. After the update (3b), cell 5 is free and the cell at `(10, 4)` is occupied. Cells beyond the obstacle retain their previous states.*

## Implementing update_occupancy

Replace the final `pass` in [occupancy_update.py](occupancy_update.py) with the body of your function. In Python, `pass` does nothing. It lets you run the starter before you implement the map update.

Although a cell may have previously been marked as `OCCUPIED`, subsequent scans may observe it to be free: the beam can pass through the cell before reflecting from an obstacle farther away. In Figure 2, the beam centerline crosses only one corner of cell 2. An obstacle elsewhere in that cell could go undetected. For this reason, the map requires repeated crossings to clear a cell that was previously `OCCUPIED`. The parameter `CLEAR_PASSES`, at the top of `occupancy_update.py`, is the number of scans that must cross that cell after its most recent hit before you mark it `FREE`. The default is three. Each new hit resets that cell’s count to zero.

1. **Update each cell in `crossed_cells`.** Read its previous state with `grid.state(cell)`. If the cell is unknown, mark it free. If it is already free, leave it unchanged. If it is occupied, call `grid.increment_scan_count(cell)` once and mark it free when the returned count reaches `CLEAR_PASSES`. A scan elsewhere in the arena leaves this cell’s count unchanged.
2. **Update `hit_cell` if present.** Use `grid.set_state(hit_cell, OCCUPIED)` to mark the obstacle and `grid.reset_scan_count(hit_cell)` to set its count to zero. A new hit restarts the count even if the cell was already occupied. A scan can produce a hit with an empty `crossed_cells` sequence, or it can cross cells with no `hit_cell`.

| Method | Effect and return value |
| --- | --- |
| `grid.state(cell)` | Returns the current state of the cell at `(column, row)`. |
| `grid.set_state(cell, state)` | Sets the cell to `UNKNOWN`, `FREE`, or `OCCUPIED`. Returns `True` if its state changed. Its scan count is unchanged. |
| `grid.increment_scan_count(cell)` | Adds one to the cell’s scan count and returns the new count, up to `CLEAR_PASSES`. Its occupancy state is unchanged. |
| `grid.reset_scan_count(cell)` | Sets the cell’s scan count to zero. Returns `None`. |

(Earlier projects may use `grid.count_clear_pass(cell)` for the same increment, and `grid.record_hit(cell)` to mark a cell occupied and reset its count in one call.)

At the default settings, Virtual XRP obtains a new range estimate at 12.5 Hz when echoes are available. The control program runs twice as often. It uses the scan number to process each scan once, even when the same range estimate is available on consecutive control steps (Figure 4).

![Map updates from individual scans and motion commands computed on each control step.](figures/mapping-loop.svg)

*Figure 4. For each new scan, the program calculates `crossed_cells` and `hit_cell` from the known pose and the range estimate. If the scan supplies any cell indices, it calls `update_occupancy`. The obstacle avoidance controller uses the occupancy grid, robot pose, and latest range estimate to compute the motion command.*

## Checking your update in Virtual XRP

Select **Virtual XRP** and **Side by side**. In Monitor’s **World**, choose **Course arena** with **Posts and boxes**. Use the default settings and leave **Show obstacles** unchecked. With the unfinished function, the XRP can drive and turn, but both map counters stay at zero.

1. **Check one cell.** Select **Compile**, open **Program output**, and select **Run**. The two **One-cell example** lines show successive observations of the same cell. In the output, `cross` means the cell was in `crossed_cells`, and `hit` means it was `hit_cell`. The first line ends with two crossings after a hit. The second line begins with another hit. Check that it takes three more crossings to clear the cell: the printed states after those crossings should be *occupied, occupied, free*.
2. **Check the robot’s response to a mapped obstacle.** Stop after the first **blocked by a mapped surface** message. Drag **World time** to the beginning of the recording. Use **Right Arrow** to advance to the first map update. On the opening approach, nine free cells lead to one occupied cell. Advance through the first turn and compare the two views in Figure 5.

![The same occupied cell during a turn and on the following approach.](figures/turning-map.svg)

*Figure 5. The brackets mark the same cell in both views. During the turn, a scan marked it occupied. On the following approach, that cell lies within the dashed outline of the space needed by the chassis. Why does the robot back away even though the current range estimate exceeds the obstacle reaction distance?*
