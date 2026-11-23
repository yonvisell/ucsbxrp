# Update the occupancy grid using data from one ultrasound scan.

from occupancy_map import FREE, OCCUPIED, UNKNOWN

# Number of scans that must cross a previously occupied cell after its last hit
# before the cell can be marked FREE.
CLEAR_PASSES = 3


def update_occupancy(grid, crossed_cells, hit_cell):
    # Update the occupancy grid using data from a new ultrasound scan.
    # Inputs
    #   grid           Occupancy grid. Read a cell's state (UNKNOWN, FREE, or
    #                  OCCUPIED) with grid.state(cell). Set it with grid.set_state(cell, state).
    #                  For each occupied cell, the grid also keeps a count of scans
    #                  whose beam centerline crossed that cell since its last hit.
    #   crossed_cells  Sequence of (column, row) indices of cells crossed by the
    #                  beam centerline, nearest to farthest. Excludes hit_cell and may be empty.
    #   hit_cell       (column, row) index of the cell containing the calculated
    #                  point of reflection from an obstacle, or None if there is no obstacle cell.
    # Output
    #   None. The function updates grid in place.

    # Loop over crossed_cells. For each cell, use previous = grid.state(cell)
    # to determine how this scan affects its state.
    #   UNKNOWN: Mark the cell FREE. A cell already marked FREE needs no change.
    #   OCCUPIED: Call grid.increment_scan_count(cell) once. Mark the cell FREE
    #             only when the returned count reaches CLEAR_PASSES.

    # If hit_cell is not None, mark it OCCUPIED and use grid.reset_scan_count(hit_cell)
    # to start its count at zero. Reset the count even if the cell was already occupied.
    pass  # Replace this placeholder with your map update.
