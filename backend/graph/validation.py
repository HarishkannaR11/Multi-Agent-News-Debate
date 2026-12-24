from threading import Lock
from ..services.metrics import metrics, measure

_lock = Lock()


def validate(guard, text: str, stage="output") -> str:
    with measure("guard", stage):
        try:
            value = _validate(guard, text)
        except ValueError:
            metrics.event(stage + "_rejected")
            raise
        metrics.event(stage + ("_corrected" if value != text.strip() else "_passed"))
        return value


def _validate(guard, text):
    if not text or not text.strip():
        raise ValueError("Empty content")
    try:
        with _lock:
            result = guard.validate(text)
    except Exception as exc:
        raise ValueError("Content validation failed") from exc
    if not result.validation_passed or not result.validated_output:
        raise ValueError("Rejected content")
    return result.validated_output.strip()


def checked(text: str) -> str:
    from .guardrails.output_guard import output_guard
    return validate(output_guard, text)
