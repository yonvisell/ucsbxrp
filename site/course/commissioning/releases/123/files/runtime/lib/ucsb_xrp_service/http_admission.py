"""Bounded course HTTP transport installed around the pinned Phew routes.

Phew remains the route/response registry. This module owns socket admission and
parsing limits without modifying the vendored library. All responses have an
explicit byte boundary; only the authenticated telemetry route may stream.
"""

import json
try:
    from time import ticks_ms
except ImportError:
    from time import monotonic

    def ticks_ms():
        return int(monotonic() * 1000)
try:
    from uasyncio import TimeoutError
except ImportError:
    from asyncio import TimeoutError

MAX_REQUEST_BODY_BYTES = 131072
MAX_CONNECTIONS = 8
MAX_BODY_READERS = 1
MAX_HEADER_BYTES = 4096
MAX_HEADERS = 24
MAX_LINE_BYTES = 1024
READ_TIMEOUT_MS = 1500
BODY_TIMEOUT_MS = 5000
WRITE_TIMEOUT_MS = 3000
IDLE_TIMEOUT_MS = 5000
MAX_IDLE_CONNECTIONS = 3
MAX_REQUESTS_PER_CONNECTION = 200
MAX_JSON_DEPTH = 16
MAX_JSON_TOKENS = 1024
READ_CHUNK_BYTES = 8192
COALESCED_RESPONSE_BODY_BYTES = 1024


class PreparedStreamFrame:
    start = 14

    def __init__(self, capacity):
        self.capacity = capacity
        self.buffer = bytearray(self.start + capacity + 2)
        self.buffer[8:10] = b"\r\n"
        self.length = 0
        self.wire = None

    def finish(self, length):
        import struct
        if not 0 < length <= self.capacity:
            raise ValueError("Invalid prepared telemetry frame size")
        if length != self.length:
            self.length = length
            self.buffer[:8] = ("%08x" % (length + 4)).encode()
            struct.pack_into("<I", self.buffer, 10, length)
            self.wire = memoryview(self.buffer)[:self.start + length + 2]
        self.buffer[self.start + length:self.start + length + 2] = b"\r\n"


class StreamingResponse:
    """One bounded producer; it never owns an unbounded outbound queue."""
    status = 200

    def __init__(self, headers, maximum_frame_bytes):
        self.headers = headers
        self.maximum_frame_bytes = maximum_frame_bytes
        self.cancel = None
        self.aborted = False

    def abort(self):
        self.aborted = True
        if self.cancel is not None:
            self.cancel()

    def valid(self):
        return not self.aborted

    def close(self):
        self.aborted = True


class HttpError(Exception):
    def __init__(self, status, code, detail):
        self.status = status
        self.code = code
        self.detail = detail


class BufferedRequestReader:
    """Read socket chunks while preserving HTTP line and body boundaries.

    MicroPython's Stream.read yields to the socket poller on every call, even
    when more bytes are already available. Reading headers one byte at a time
    therefore delays every command by hundreds of event-loop turns.
    """

    def __init__(self, reader):
        self.reader = reader
        self.buffer = b""

    async def line(self, limit):
        while True:
            newline = self.buffer.find(b"\n")
            if newline >= 0:
                if newline > limit + 1:
                    raise HttpError(431, "headers_too_large", "The HTTP request line is too long")
                value = self.buffer[:newline + 1]
                self.buffer = self.buffer[newline + 1:]
                if not value.endswith(b"\r\n"):
                    raise HttpError(400, "invalid_request", "HTTP lines require CRLF")
                return value[:-2]
            if len(self.buffer) > limit + 1:
                raise HttpError(431, "headers_too_large", "The HTTP request line is too long")
            chunk = await self.reader.read(min(READ_CHUNK_BYTES, MAX_LINE_BYTES))
            if not chunk:
                if not self.buffer:
                    return None
                raise HttpError(400, "incomplete_request", "The HTTP line ended early")
            self.buffer += chunk

    async def read(self, count):
        if self.buffer:
            value = self.buffer[:count]
            self.buffer = self.buffer[count:]
            return value
        return await self.reader.read(min(count, READ_CHUNK_BYTES))


def check_json_shape(body):
    """Bound decoder nesting and project keys without materializing values.

    This is an admission scan, not a second JSON decoder. The standard decoder
    still checks syntax. Only bounded object keys are decoded here; Python
    source strings are skipped without copying or interpreting their content.
    """
    stack = []
    index = 0
    tokens = 0
    while index < len(body):
        byte = body[index]
        if byte == 34:  # string
            start = index
            index += 1
            while True:
                closing = body.find(b'"', index)
                if closing < 0:
                    raise HttpError(400, "invalid_json", "A JSON string ended early")
                # Native search skips project source without a Python iteration
                # per character. A quote terminates only after an even number
                # of backslashes; the JSON decoder validates escape syntax.
                preceding = closing - 1
                while preceding >= start and body[preceding] == 92:
                    preceding -= 1
                if (closing - 1 - preceding) % 2 == 0:
                    index = closing
                    break
                index = closing + 1
            if stack and stack[-1][0] == 123 and stack[-1][2]:
                frame = stack[-1]
                frame[1] += 1
                if frame[4] == ("project", "files") and frame[1] > 48:
                    raise HttpError(413, "project_too_large", "The project contains more than 48 files")
                # Long keys cannot be project/files; avoid allocating them.
                frame[3] = json.loads(bytes(body[start:index + 1])) if index - start <= 64 else None
                frame[2] = False
            tokens += 1
        elif byte in (123, 91):  # object or array
            path = ()
            if stack:
                parent = stack[-1]
                path = parent[4] + (parent[3] if parent[0] == 123 else None,)
            stack.append([byte, 0, byte == 123, None, path])
            if len(stack) > MAX_JSON_DEPTH:
                raise HttpError(413, "request_too_complex", "JSON nesting exceeds the course limit")
            tokens += 1
        elif byte in (125, 93):
            if stack:
                stack.pop()
        elif byte == 44:
            if stack and stack[-1][0] == 123:
                stack[-1][2] = True
            tokens += 1
        if tokens > MAX_JSON_TOKENS:
            raise HttpError(413, "request_too_complex", "The request contains too many JSON fields")
        index += 1


class Admission:
    def __init__(self, server, wait_for=None, on_error=None):
        self.server = server
        self.on_error = on_error
        self.connections = 0
        self.idle_connections = 0
        self.body_readers = 0
        if wait_for is None:
            import uasyncio
            wait_for = uasyncio.wait_for_ms
        self.wait_for = wait_for

    async def line(self, reader, limit=MAX_LINE_BYTES):
        return await reader.line(limit)

    async def read_headers(self, reader):
        headers = {}
        total = 0
        for _ in range(MAX_HEADERS + 1):
            line = await self.line(reader)
            if line is None:
                raise HttpError(400, "incomplete_request", "HTTP headers ended early")
            total += len(line) + 2
            if total > MAX_HEADER_BYTES:
                raise HttpError(431, "headers_too_large", "HTTP headers exceed the course limit")
            if not line:
                return headers
            try:
                name, value = line.decode("ascii").split(":", 1)
            except (ValueError, UnicodeError):
                raise HttpError(400, "invalid_request", "An HTTP header is malformed")
            name = name.strip().lower()
            if not name or name in headers:
                raise HttpError(400, "invalid_request", "Duplicate or empty HTTP header")
            headers[name] = value.strip()
        raise HttpError(431, "headers_too_large", "Too many HTTP headers")

    async def read_body(self, reader, count):
        body = bytearray()
        while len(body) < count:
            chunk = await reader.read(min(READ_CHUNK_BYTES, count - len(body)))
            if not chunk:
                raise HttpError(400, "incomplete_request", "The project transfer ended early")
            body.extend(chunk)
        try:
            check_json_shape(body)
            result = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise HttpError(400, "invalid_json", "The request is not valid JSON")
        if not isinstance(result, dict):
            raise HttpError(400, "invalid_json", "The request must be a JSON object")
        # Enforce envelope complexity before dispatch and secondary compilation
        # allocations. The transport byte cap bounds the initial decoder heap.
        project = result.get("project")
        if isinstance(project, dict):
            files = project.get("files")
            if isinstance(files, dict) and len(files) > 48:
                raise HttpError(413, "project_too_large", "The project contains more than 48 files")
        return result

    async def parse(self, reader, idle=False):
        line = await self.wait_for(self.line(reader), IDLE_TIMEOUT_MS if idle else READ_TIMEOUT_MS)
        if line is None:
            return None
        try:
            method, uri, protocol = line.decode("ascii").split()
        except (ValueError, UnicodeError):
            raise HttpError(400, "invalid_request", "The HTTP request line is malformed")
        if protocol not in ("HTTP/1.0", "HTTP/1.1") or method not in ("GET", "POST", "OPTIONS"):
            raise HttpError(405, "unsupported_request", "Use a supported course HTTP operation")
        headers = await self.wait_for(self.read_headers(reader), READ_TIMEOUT_MS)
        if "transfer-encoding" in headers:
            raise HttpError(400, "unsupported_encoding", "Chunked requests are not supported")
        raw_length = headers.get("content-length", "0")
        if not raw_length.isdigit() or len(raw_length) > 7:
            raise HttpError(400, "invalid_length", "Content-Length must be a bounded nonnegative integer")
        count = int(raw_length)
        if count > MAX_REQUEST_BODY_BYTES:
            raise HttpError(413, "project_too_large", "The encoded request exceeds 128 KiB; remove large project files")
        if count and (method != "POST" or headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json"):
            raise HttpError(415, "unsupported_content", "Course requests use application/json")
        try:
            request = self.server.Request(method, uri, protocol)
        except (ValueError, UnicodeError):
            raise HttpError(400, "invalid_request", "The request address is malformed")
        request.headers = headers
        if count:
            if request.path in ("/api/v1/check", "/api/v1/prepare", "/api/v1/run"):
                request.upload_started_ms = ticks_ms()
            transfer = count > 2048
            if transfer and self.body_readers >= MAX_BODY_READERS:
                raise HttpError(503, "transfer_busy", "Another project transfer is in progress; retry shortly")
            if transfer:
                self.body_readers += 1
            try:
                request.data = await self.wait_for(self.read_body(reader, count), BODY_TIMEOUT_MS if transfer else READ_TIMEOUT_MS)
            finally:
                if transfer:
                    self.body_readers -= 1
        return request

    def internal_error(self, error, request, phase):
        failure = HttpError(500, "internal_error", "The XRP service could not complete this operation")
        failure.fault_id = None
        if self.on_error is not None:
            try:
                failure.fault_id = self.on_error(error, request, phase)
            except Exception:
                pass  # Diagnostic failures must not hide the HTTP failure.
        return failure

    def dispatch(self, request):
        try:
            route = self.server._match_route(request)
            handler = route.call_handler if route else self.server.catchall_handler
            if handler is None:
                raise HttpError(404, "not_found", "Unknown course endpoint")
            return handler(request)
        except HttpError as error:
            if error.status < 500:
                raise
            raise self.internal_error(error, request, "http_handler")
        except Exception as error:
            # An OSError raised by a route (for example, an I2C failure) is an
            # internal error, not evidence that the browser closed its socket.
            raise self.internal_error(error, request, "http_handler")

    async def send(self, writer, response, keep_alive=False, request=None):
        try:
            body = response.body
            if isinstance(body, str):
                body = body.encode("utf-8")
            if not isinstance(body, (bytes, bytearray)):
                raise TypeError("The course service returned an invalid response body")
            headers = {key: value for key, value in response.headers.items() if key.lower() not in ("content-length", "connection")}
            headers["Content-Length"] = len(body)
            headers["Connection"] = "keep-alive" if keep_alive else "close"
            status = response.status
            message = self.server.status_message_map.get(status, "Error")
            head = "HTTP/1.1 {} {}\r\n".format(status, message)
            for name, value in headers.items():
                head += "{}: {}\r\n".format(name, value)
            head = (head + "\r\n").encode("ascii")
        except Exception as error:
            raise self.internal_error(error, request, "http_response")
        # Finish response serialization before writing any bytes. A malformed
        # response can then receive one complete 500, rather than two headers.
        # A small reply fits with its headers in one socket write. Separate
        # writes can leave its body waiting for TCP's delayed acknowledgement.
        # Keep large bodies separate so response framing does not copy them.
        if len(body) <= COALESCED_RESPONSE_BODY_BYTES:
            writer.write(head + body)
        else:
            writer.write(head)
            writer.write(body)
        await self.wait_for(writer.drain(), WRITE_TIMEOUT_MS)

    async def send_stream(self, writer, response):
        import struct
        try:
            import uasyncio as asyncio
        except ImportError:
            import asyncio
        task = asyncio.current_task()
        response.cancel = task.cancel
        head = "HTTP/1.1 200 OK\r\n"
        for name, value in response.headers.items():
            if name.lower() not in ("content-length", "connection", "transfer-encoding"):
                head += "{}: {}\r\n".format(name, value)
        head += "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
        writer.write(head.encode("ascii"))
        await self.wait_for(writer.drain(), WRITE_TIMEOUT_MS)
        while response.valid():
            payload = await response.next_frame()
            if not response.valid():
                return
            if payload is None:
                writer.write(b"0\r\n\r\n")
                await self.wait_for(writer.drain(), WRITE_TIMEOUT_MS)
                return
            if isinstance(payload, PreparedStreamFrame):
                if not 0 < payload.length <= response.maximum_frame_bytes:
                    raise ValueError("Invalid prepared telemetry frame size")
                writer.write(payload.wire)
                await self.wait_for(writer.drain(), WRITE_TIMEOUT_MS)
                continue
            if not isinstance(payload, (bytes, bytearray)) or not 0 < len(payload) <= response.maximum_frame_bytes:
                raise ValueError("Telemetry stream frame exceeds its bounded contract")
            # One bounded coalescing allocation avoids tiny length-prefix writes.
            # The producer cannot build another frame until this one drains.
            prefix = ("{:x}\r\n".format(len(payload) + 4)).encode("ascii")
            chunk = bytearray(len(prefix) + 4 + len(payload) + 2)
            chunk[:len(prefix)] = prefix
            struct.pack_into("<I", chunk, len(prefix), len(payload))
            chunk[len(prefix) + 4:-2] = payload
            chunk[-2:] = b"\r\n"
            payload = None
            writer.write(chunk)
            # The pinned MicroPython writer attempts an immediate socket write;
            # a partial write copies only the unsent suffix into out_buf. Drain
            # must complete before another chunk is encoded. Both that suffix
            # and this bounded chunk can coexist until drain completes.
            await self.wait_for(writer.drain(), WRITE_TIMEOUT_MS)
            chunk = None
            if not response.valid():
                return

    def error_response(self, error):
        detail = {"code": error.code, "detail": error.detail}
        fault_id = getattr(error, "fault_id", None)
        if fault_id:
            detail["faultId"] = fault_id
        body = json.dumps({"ok": False, "error": detail}).encode()
        return self.server.Response(body, status=error.status, headers={
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Private-Network": "true",
        })

    async def handle(self, reader, writer):
        reader = BufferedRequestReader(reader)
        request = None
        idle_reserved = False
        stream_response = None
        stream_started = False
        admitted = self.connections < MAX_CONNECTIONS
        if admitted:
            self.connections += 1
        try:
            if not admitted:
                raise HttpError(503, "service_busy", "The XRP has too many open connections; retry shortly")
            for index in range(MAX_REQUESTS_PER_CONNECTION):
                request = None
                try:
                    request = await self.parse(reader, idle=index > 0)
                finally:
                    if idle_reserved:
                        self.idle_connections -= 1
                        idle_reserved = False
                if request is None:
                    return
                response = self.dispatch(request)
                if isinstance(response, StreamingResponse):
                    stream_response = response
                    if request.path != "/api/v1/telemetry/stream" or request.protocol != "HTTP/1.1":
                        raise HttpError(400, "unsupported_stream", "Telemetry streaming requires HTTP/1.1")
                    stream_started = True
                    await self.send_stream(writer, response)
                    return
                keep_alive = request.protocol == "HTTP/1.1" and request.headers.get("connection", "").lower() != "close" and index + 1 < MAX_REQUESTS_PER_CONNECTION
                # Idle keep-alive sockets may wait five seconds, but leave
                # capacity for a new Stop even when browsers retain connections.
                keep_alive = keep_alive and self.idle_connections < MAX_IDLE_CONNECTIONS
                if keep_alive:
                    # Reserve before drain yields, so simultaneous responses
                    # cannot all decide that the idle pool still has space.
                    self.idle_connections += 1
                    idle_reserved = True
                await self.send(writer, response, keep_alive, request)
                if not keep_alive:
                    return
        except Exception as error:
            if stream_started:
                # Once chunked headers are on the wire, errors are EOF only.
                # A second status line would corrupt the application stream.
                if not isinstance(error, (TimeoutError, OSError, EOFError)):
                    self.internal_error(error, request, "http_stream")
                return
            # Host asyncio can use an OSError-derived TimeoutError. Classify
            # deadlines before disconnected sockets so they retain HTTP 408.
            if isinstance(error, TimeoutError):
                error = HttpError(408, "request_timeout", "The request or response did not complete in time")
            elif isinstance(error, (OSError, EOFError)):
                return
            elif not isinstance(error, HttpError):
                if isinstance(error, MemoryError):
                    import gc
                    gc.collect()
                    error = HttpError(503, "memory_busy", "The XRP has insufficient memory for this request")
                else:
                    error = self.internal_error(error, request, "http_admission")
            try:
                await self.send(writer, self.error_response(error))
            except Exception:
                pass
        finally:
            if stream_response is not None:
                stream_response.close()
            if idle_reserved:
                self.idle_connections -= 1
            if admitted:
                self.connections -= 1
            writer.close()
            try:
                await self.wait_for(writer.wait_closed(), WRITE_TIMEOUT_MS)
            except BaseException:
                # MicroPython close() is a no-op; wait_closed() closes its raw
                # socket. Cancellation during cleanup must still release it.
                socket = getattr(writer, "s", None)
                if socket is not None:
                    socket.close()


def install(server, on_error=None):
    """Use bounded I/O with the unchanged pinned Phew route registry."""
    if not hasattr(server, "_handle_request"):
        return None  # Protocol-only test doubles have no socket transport.
    admission = Admission(server, on_error=on_error)
    server._handle_request = admission.handle
    return admission
