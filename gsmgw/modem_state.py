"""Распознавание состояния chan_quectel для проверок и интерфейса."""

import re


def modem_state_is_healthy(state: str) -> bool:
    """Распознать штатные состояния, включая составной вывод драйвера."""
    state = state.strip().lower()
    if state in {"free", "busy", "ring", "dialing", "incoming", "outgoing"}:
        return True
    return bool(re.fullmatch(
        r"(?:ring|dialing|waiting|active [1-9]\d*|held [1-9]\d*|"
        r"incoming sms|outgoing sms)+",
        state,
    ))
