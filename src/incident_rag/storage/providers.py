"""ONNX Runtime execution provider resolution with fail-loud CUDA validation."""

from typing import Any, Literal

from incident_rag.core.exceptions import EmbeddingError

InferenceDevice = Literal["auto", "cuda", "cpu"]

CUDA_PROVIDER = "CUDAExecutionProvider"
CPU_PROVIDER = "CPUExecutionProvider"


def get_available_onnx_providers() -> list[str]:
    """Query installed ONNX Runtime for available execution providers."""
    try:
        import onnxruntime as ort

        return list(ort.get_available_providers())
    except ImportError as error:
        raise EmbeddingError(
            "ONNX Runtime is not installed. Install 'fastembed' (CPU) or 'fastembed-gpu' (CUDA)."
        ) from error


def ensure_cuda_libraries_loaded() -> None:
    """Preload bundled NVIDIA CUDA/cuDNN shared libraries for ONNX Runtime if supported."""
    try:
        import onnxruntime as ort

        if hasattr(ort, "preload_dlls"):
            ort.preload_dlls()
    except Exception:
        # Downstream session binding verification will fail loudly if CUDA cannot initialize
        return


def resolve_onnx_providers(
    device: InferenceDevice = "auto",
    available_providers: list[str] | None = None,
) -> list[str]:
    """Resolve ordered ONNX execution providers for the requested inference device.

    Raises EmbeddingError loudly when device='cuda' is requested without CUDA support
    so CPU fallback never silently invalidates GPU latency benchmarks.
    """
    if device not in ("auto", "cuda", "cpu"):
        raise EmbeddingError(
            f"Unsupported inference device '{device}'. Expected one of: 'auto', 'cuda', 'cpu'."
        )

    if device == "cpu":
        return [CPU_PROVIDER]

    providers = (
        available_providers
        if available_providers is not None
        else get_available_onnx_providers()
    )
    has_cuda = CUDA_PROVIDER in providers

    if device == "cuda":
        if not has_cuda:
            raise EmbeddingError(
                "CUDA inference requested (--device cuda), but 'CUDAExecutionProvider' is "
                f"unavailable (found: {providers}). Uninstall CPU 'onnxruntime' and 'fastembed', "
                "then install 'fastembed-gpu' with CUDA 12/13 and cuDNN 9 libraries."
            )
        return [CUDA_PROVIDER, CPU_PROVIDER]

    # device == "auto": prefer CUDA when available, otherwise fall back to CPU
    if has_cuda:
        return [CUDA_PROVIDER, CPU_PROVIDER]
    return [CPU_PROVIDER]


def extract_session_providers(fastembed_wrapper: Any) -> list[str]:
    """Inspect active ONNX ExecutionProviders on a loaded FastEmbed model wrapper."""
    inner_model = getattr(fastembed_wrapper, "model", None)
    session = getattr(inner_model, "model", None)
    get_providers = getattr(session, "get_providers", None)
    if callable(get_providers):
        return [str(provider) for provider in get_providers()]
    return []


def verify_requested_device(
    device: InferenceDevice,
    active_providers: list[str],
    model_name: str,
) -> None:
    """Fail loudly if CUDA was explicitly requested but the session fell back to CPU."""
    if device != "cuda":
        return
    if active_providers and CUDA_PROVIDER not in active_providers:
        raise EmbeddingError(
            f"CUDA inference requested (--device cuda) for '{model_name}', "
            f"but ONNX session initialized with {active_providers} instead of '{CUDA_PROVIDER}'."
        )
