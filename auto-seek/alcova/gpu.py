"""The models on an NVIDIA graphics card, where setup.sh installed what that needs.

They are the same trained models in half precision. The ones for the processor
are squeezed to 8 bits, which a card can't use well, so these are files of
their own.
"""

from __future__ import annotations

HF = "https://huggingface.co/mrx-31415/stash-models/resolve/0f6ccbfc31f13faa3c353882447431c6930f4cbf/auto-seek/"
MODELS = {
    "fast": {
        "path": "models/auto-seek-acts-b32-jtf-fp16.onnx",
        "url": HF + "auto-seek-acts-b32-jtf-fp16.onnx",
        "sha256": "6e9c8634bcc6571696fe1253b8967fc01df2760fddf3926f93cfeb7543cb2a1b",
        "size": 175961558,
    },
    "accurate": {
        "path": "models/auto-seek-acts-pecb16-jt2-fp16.onnx",
        "url": HF + "auto-seek-acts-pecb16-jt2-fp16.onnx",
        "sha256": "82cc2e08c8aff7039cedb898946cf3aa1384b75656b5892b7128ced2aab553bc",
        "size": 189114178,
    },
    "large": {
        "path": "models/auto-seek-acts-pecl14-jtl-fp16.onnx",
        "url": HF + "auto-seek-acts-pecl14-jtl-fp16.onnx",
        "sha256": "d2b578df2028b3c1d4403798aa81f0d19ae8f218740da35a0443142fcbc675e8",
        "size": 637838552,
    },
}
MEMORY = 2 << 30  # at most


class Session:
    """Scores frames as ort_api.Session does."""

    def __init__(self, path: str):
        import onnxruntime

        onnxruntime.preload_dlls()  # those that came with it, not the system's
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 1
        options.log_severity_level = 4
        card = {"gpu_mem_limit": str(MEMORY), "arena_extend_strategy": "kSameAsRequested", "cudnn_conv_use_max_workspace": "0"}
        self._session = onnxruntime.InferenceSession(path, options, providers=[("CUDAExecutionProvider", card)])
        # Without a card that works it says nothing and takes the processor, where this model is slow.
        if "CUDAExecutionProvider" not in self._session.get_providers():
            raise RuntimeError("The graphics card can't be used")

    def _frame(self, pixels: bytes, features: list[float], names: list[str]) -> list[list[float]]:
        import numpy

        image = numpy.frombuffer(pixels, numpy.uint8).reshape(1, 224, 224, 3)
        return [out[0].tolist() for out in self._session.run(names, {"pixels": image, "q": numpy.array([features], numpy.float32)})]

    def score(self, pixels: bytes, features: list[float]) -> tuple[float, list[float]]:
        started, acts = self._frame(pixels, features, ["started", "acts"])
        return started, acts

    def score_embedding(self, pixels: bytes, features: list[float]) -> tuple[float, list[float], list[float]]:
        started, acts, embedding = self._frame(pixels, features, ["started", "acts", "emb"])
        return started, acts, embedding


class WithFallback:
    """The card while it works. Another program can fill its memory at any
    moment; the rest of the video is then scored on the processor."""

    def __init__(self, card: Session, processor, failed):
        self._card, self._processor, self._failed = card, processor, failed

    def _try(self, name: str, *given):
        if self._card is not None:
            try:
                return getattr(self._card, name)(*given)
            except Exception as error:  # noqa: BLE001 - whatever it is, the processor can do it
                self._card = None
                self._failed(error)
        return getattr(self._processor, name)(*given)

    def score(self, *given):
        return self._try("score", *given)

    def score_embedding(self, *given):
        return self._try("score_embedding", *given)
