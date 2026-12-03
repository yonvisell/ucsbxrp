import struct

from .http_admission import PreparedStreamFrame


HEADER_BYTES = 28
MAX_RECORD_BYTES = 16384


def _record(magic, run_id, columns, rows, bounds, cell_mm, capacity):
    if not (0 < columns <= 512 and 0 < rows <= 512 and columns * rows <= 65536
            and capacity <= MAX_RECORD_BYTES):
        return None
    record = PreparedStreamFrame(capacity)
    struct.pack_into("<4sIIHHfff", record.buffer, record.start, magic, run_id, 0,
                     columns, rows, bounds[0], bounds[1], cell_mm)
    return record


class OccupancyRecord:
    def __init__(self, run_id, grid):
        self.planes = (grid.rows, grid.free_rows)
        self.width = (grid.columns + 7) // 8
        size = HEADER_BYTES + 2 * len(grid.rows) * self.width
        self.frame = _record(b"XMP1", run_id, grid.columns, len(grid.rows),
                             grid.bounds, grid.cell_mm, size)
        if self.frame:
            self.frame.finish(size)
        self.timestamp = -1

    def read(self, timestamp):
        frame = self.frame
        dest = frame.buffer
        struct.pack_into("<I", dest, frame.start + 8, timestamp)
        pos = frame.start + HEADER_BYTES
        for plane in self.planes:
            for mask in plane:
                width = self.width
                while width >= 8:
                    if width == 8:
                        struct.pack_into("<Q", dest, pos, mask)
                    else:
                        struct.pack_into("<Q", dest, pos, mask & 0xffffffffffffffff)
                        mask >>= 64
                    pos += 8
                    width -= 8
                for offset in range(width):
                    dest[pos] = mask & 255
                    mask >>= 8
                    pos += 1
        return frame


class SearchRecord:
    def __init__(self, run_id, planner, cell_mm, elapsed_ms):
        grid = planner.clearance
        self.queue = planner.open_set
        self.size = grid.size
        self.elapsed_ms = elapsed_ms
        self.path_ms = None
        self.path = None
        self.timestamp = -1
        self.serial = 0
        mask_bytes = (grid.size + 7) // 8
        self.frame = _record(b"XAS1", run_id, grid.columns, grid.height, grid.bounds,
                             cell_mm, min(MAX_RECORD_BYTES, HEADER_BYTES + 8 + mask_bytes + 8 * grid.size))
        if self.frame:
            self.expanded = bytearray(mask_bytes)
            self.empty = bytes(mask_bytes)
            self.queue.before_clear = self.invalidate

    def invalidate(self):
        self.serial += 1
        self.path = None

    def begin(self, planner, entry, goal):
        self.entry, self.goal = entry, goal
        self.expanded[:] = self.empty
        self.queue.selections = self

    def append(self, cell):
        if 0 <= cell < self.size and cell != self.goal:
            self.expanded[cell >> 3] |= 1 << (cell & 7)

    def show(self, planner, path=None):
        if path is None:
            return
        self.queue.selections = None
        self.timestamp = self.elapsed_ms()
        self.path_ms = self.timestamp if path else None
        self.path = path

    def read(self, serial):
        path = self.path
        if path is None:
            return None
        frame = self.frame
        dest = frame.buffer
        count = self.queue.count
        size = HEADER_BYTES + 8 + len(self.expanded) + 6 * count + 2 * len(path)
        if (count < 0 or count > self.size or len(path) > self.size or size > frame.capacity
                or (path and (path[0] != self.entry or path[-1] != self.goal))):
            return None
        struct.pack_into("<I", dest, frame.start + 8, self.timestamp)
        pos = frame.start + HEADER_BYTES
        struct.pack_into("<4H", dest, pos, self.entry, self.goal, count, len(path))
        pos += 8
        dest[pos:pos + len(self.expanded)] = self.expanded
        pos += len(self.expanded)
        for index in range(count):
            cell = self.queue.cells[index]
            if not 0 <= cell < self.size:
                return None
            priority = self.queue.priority[cell]
            if priority < 0:
                return None
            struct.pack_into("<Hi", dest, pos, cell, priority)
            pos += 6
        for cell in path:
            if type(cell) is not int or not 0 <= cell < self.size:
                return None
            struct.pack_into("<H", dest, pos, cell)
            pos += 2
        if self.serial != serial:
            return None
        frame.finish(size)
        return frame


class GridRecords:
    def __init__(self, run_id, grid, planner, cell_mm, elapsed_ms, send_map, send_search):
        self.run_id = run_id
        self.occupancy = None
        self.search = None
        if send_map:
            try:
                self.occupancy = OccupancyRecord(run_id, grid)
            except (MemoryError, ValueError, OverflowError):
                pass
        if send_search:
            try:
                self.search = SearchRecord(run_id, planner, cell_mm, elapsed_ms)
            except (MemoryError, ValueError, OverflowError, AttributeError):
                pass
        if self.occupancy and self.occupancy.frame is None:
            self.occupancy = None
        if self.search and self.search.frame is None:
            self.search = None
