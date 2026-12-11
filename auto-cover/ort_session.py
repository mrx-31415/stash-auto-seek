"""The few calls Auto Cover needs from ONNX Runtime's C API, through ctypes.

Same approach as Auto Seek's ``ort_api``: ONNX Runtime ships as one shared
library per platform, and its C API is a table of function pointers that only
ever grows, so a fixed position names the same function in every release since
``API_VERSION``. No compiled code and no Python packages beyond the standard
library.
"""

import ctypes
from array import array

API_VERSION = 17  # everything used below exists since ONNX Runtime 1.17

# Positions in the OrtApi table (onnxruntime_c_api.h).
GET_ERROR_MESSAGE = 2
CREATE_ENV = 3
CREATE_SESSION_FROM_ARRAY = 8
RUN = 9
CREATE_SESSION_OPTIONS = 10
SET_INTRA_OP_THREADS = 24
SET_INTER_OP_THREADS = 25
CREATE_TENSOR_WITH_DATA = 49
GET_TENSOR_MUTABLE_DATA = 51
CREATE_CPU_MEMORY_INFO = 69
RELEASE_STATUS = 93
RELEASE_VALUE = 96
RELEASE_SESSION_OPTIONS = 100

LOG_ERROR = 3
FLOAT = 1
UINT8 = 2
_CTYPE = {FLOAT: ctypes.c_float, UINT8: ctypes.c_uint8}

_P = ctypes.c_void_p


class Session:
    """One ONNX model. ``run`` takes named inputs and returns named outputs as
    flat lists of floats (or bytes)."""

    def __init__(self, library: str, model: bytes, threads: int = 1):
        self._lib = ctypes.CDLL(library)
        self._lib.OrtGetApiBase.restype = _P
        base = ctypes.cast(self._lib.OrtGetApiBase(), ctypes.POINTER(_P))
        api = ctypes.CFUNCTYPE(_P, ctypes.c_uint32)(base[0])(API_VERSION)
        if not api:
            raise RuntimeError("The ONNX Runtime library is older than 1.17")
        self._table = ctypes.cast(api, ctypes.POINTER(_P))
        self._message = self._fn(GET_ERROR_MESSAGE, ctypes.c_char_p, _P)
        self._release_status = self._fn(RELEASE_STATUS, None, _P)
        self._release_value = self._fn(RELEASE_VALUE, None, _P)
        out = ctypes.POINTER(_P)

        self._env = _P()
        self._check(
            self._fn(CREATE_ENV, _P, ctypes.c_int, ctypes.c_char_p, out)(
                LOG_ERROR, b"auto-cover", ctypes.byref(self._env)
            )
        )
        options = _P()
        self._check(self._fn(CREATE_SESSION_OPTIONS, _P, out)(ctypes.byref(options)))
        try:
            self._check(
                self._fn(SET_INTRA_OP_THREADS, _P, _P, ctypes.c_int)(options, max(1, threads))
            )
            self._check(self._fn(SET_INTER_OP_THREADS, _P, _P, ctypes.c_int)(options, 1))
            # From memory rather than a path: paths are wide strings on Windows.
            buffer = ctypes.create_string_buffer(model, len(model))
            self._session = _P()
            create = self._fn(CREATE_SESSION_FROM_ARRAY, _P, _P, _P, ctypes.c_size_t, _P, out)
            self._check(create(self._env, buffer, len(model), options, ctypes.byref(self._session)))
        finally:
            self._fn(RELEASE_SESSION_OPTIONS, None, _P)(options)
        self._memory = _P()
        self._check(
            self._fn(CREATE_CPU_MEMORY_INFO, _P, ctypes.c_int, ctypes.c_int, out)(
                0, 0, ctypes.byref(self._memory)
            )
        )
        self._tensor = self._fn(
            CREATE_TENSOR_WITH_DATA, _P, _P, _P, ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_int64), ctypes.c_size_t, ctypes.c_int, out,
        )  # fmt: skip
        names = ctypes.POINTER(ctypes.c_char_p)
        self._run = self._fn(
            RUN, _P, _P, _P, names, out, ctypes.c_size_t, names, ctypes.c_size_t, out
        )
        self._data = self._fn(GET_TENSOR_MUTABLE_DATA, _P, _P, out)

    def _fn(self, index: int, result, *arguments):
        return ctypes.CFUNCTYPE(result, *arguments)(self._table[index])

    def _check(self, status) -> None:
        if status:
            message = (self._message(status) or b"").decode("utf-8", "replace")
            self._release_status(status)
            raise RuntimeError(f"ONNX Runtime: {message}")

    def _value(self, buffer, shape: tuple[int, ...], kind: int):
        dims = (ctypes.c_int64 * len(shape))(*shape)
        value = _P()
        self._check(
            self._tensor(
                self._memory, ctypes.cast(buffer, _P), ctypes.sizeof(buffer),
                dims, len(shape), kind, ctypes.byref(value),
            )
        )  # fmt: skip
        return value

    def run(self, inputs: dict, outputs: dict) -> dict:
        """``inputs``: name -> (data, shape, kind), data as bytes (UINT8), or
        an ``array("f")``, float32 bytes or a list of floats (FLOAT).
        ``outputs``: name -> element count (a list of floats back), or
        (size in bytes, UINT8) for the output's raw bytes."""
        buffers, values = [], []
        try:
            for data, shape, kind in inputs.values():
                if kind == UINT8:
                    buf = (ctypes.c_uint8 * len(data)).from_buffer_copy(data)
                elif isinstance(data, array):
                    buf = (_CTYPE[kind] * len(data)).from_buffer_copy(data)
                elif isinstance(data, (bytes, bytearray, memoryview)):
                    buf = (_CTYPE[kind] * (len(data) // ctypes.sizeof(_CTYPE[kind]))).from_buffer_copy(data)
                else:
                    buf = (_CTYPE[kind] * len(data))(*data)
                buffers.append(buf)
                values.append(self._value(buf, tuple(shape), kind))
            ins = (_P * len(values))(*values)
            outs = (_P * len(outputs))()
            try:
                self._check(
                    self._run(
                        self._session, None,
                        (ctypes.c_char_p * len(inputs))(*(n.encode() for n in inputs)), ins, len(inputs),
                        (ctypes.c_char_p * len(outputs))(*(n.encode() for n in outputs)), len(outputs), outs,
                    )
                )  # fmt: skip
                return {n: self._output(outs[i], c) for i, (n, c) in enumerate(outputs.items())}
            finally:
                for value in outs:
                    if value:
                        self._release_value(value)
        finally:
            for value in values:
                self._release_value(value)

    def _output(self, value, count):
        pointer = _P()
        self._check(self._data(value, ctypes.byref(pointer)))
        if isinstance(count, tuple):  # (size in bytes, UINT8): raw bytes
            return ctypes.string_at(pointer, count[0])
        return ctypes.cast(pointer, ctypes.POINTER(ctypes.c_float))[:count]
