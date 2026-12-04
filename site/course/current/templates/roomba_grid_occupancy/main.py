# Update the occupancy grid from ultrasound scans and compute obstacle avoidance commands.

from avoidance import Avoidance
from map_example import show_cell_example
from measured_map import MeasuredMap
from occupancy_display import map_publisher
from robot_setup import make_robot
from settings import RUN_LIMIT_S
from ucsb_xrp import STOP_COMMAND, elapsed_time_s, load_world


show_cell_example()
world = load_world()
grid = MeasuredMap.for_world(world)
publish_grid = map_publisher(grid)
robot = make_robot()
elapsed_ms = 0
try:
    start_ms = robot.start(world.initial_pose).measurements.time_ms
    publish_grid(0)
    state = robot.step(STOP_COMMAND, read_range=True)
    avoidance = Avoidance(state)
    while True:
        elapsed_ms = round(1000 * elapsed_time_s(state.measurements.time_ms, start_ms))
        changed = grid.observe(robot.range_sample_seq, state)
        publish_grid(elapsed_ms, changed)
        if elapsed_ms >= RUN_LIMIT_S * 1000:
            print("Mapping run complete at {:g} s.".format(RUN_LIMIT_S))
            break
        command = avoidance.command(state, grid)
        if avoidance.phase == "blocked":
            print("Mapping stopped. No clear turn within the allowed retreat.")
            break
        state = robot.step(command, read_range=True)
finally:
    robot.stop()
    publish_grid(elapsed_ms)
