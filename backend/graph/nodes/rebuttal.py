from ...services.metrics import metrics
from ..validation import checked
from ..state import DebateState
from ...config import llm
from .agents import PERSONAS

MAX_REBUTTAL_RETRIES = 2


def rebuttal_node(state: DebateState) -> DebateState:

    rebuttals = {}
    for persona_key, system in PERSONAS.items():
        others = {k: v for k, v in state["arguments"].items() if k != persona_key}
        prompt = f"""News topic: {state['topic']}

Your opening argument:
{state['arguments'].get(persona_key, '')}

Other analysts' opening arguments:
{others}

Write a rebuttal that defends or sharpens your position against the weakest
points in the other arguments. Max 150 words."""
        rebuttals[persona_key] = llm.invoke(operation="rebuttal." + persona_key, system=system, user=prompt, max_tokens=350)
    state["rebuttals"] = rebuttals

    try:
        safe = {key: checked(text) for key, text in rebuttals.items()}
    except Exception as exc:
        retries = state.get("retries", 0)
        if retries >= MAX_REBUTTAL_RETRIES:
            metrics.event("rebuttal_exhausted")
            raise ValueError("Rebuttal validation failed") from exc
        metrics.event("rebuttal_retries")
        return {"retries": retries + 1, "guardrail_output_pass": False}
    return {"round": 2, "status": "rebuttal", "rebuttals": safe,
            "guardrail_output_pass": True}
