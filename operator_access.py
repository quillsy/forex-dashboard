"""Server-only operator session checks for Streamlit."""
import hmac
import secrets


# A restart invalidates sessions. Neither this random key nor the proof
# belongs in a widget, URL, file, cache or client response.
_KEY = secrets.token_bytes(32)
_PROOF = "_fx_operator_session"
_PRIVATE_FIELDS = ("manual_rate_", "cot_m_", "ecb_reference_", "surprise_")


def configured(expected):
    return isinstance(expected, str) and len(expected) >= 16


def _proof(expected, nonce):
    return hmac.digest(_KEY, nonce + expected.encode("utf-8"), "sha256")


def logout(state):
    state.pop(_PROOF, None)
    state.pop("_operator_denied", None)
    state.pop("operator_password", None)
    state.pop("emergency_manual_rates_override", None)
    for name in list(state):
        if isinstance(name, str) and name.startswith(_PRIVATE_FIELDS):
            state.pop(name, None)


def submit(state, expected):
    """Only a submitted form may create a session. Discard either input."""
    supplied = state.pop("operator_password", None)
    logout(state)
    if (not configured(expected) or not isinstance(supplied, str)
            or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))):
        state["_operator_denied"] = True
        return
    nonce = secrets.token_bytes(32)
    state[_PROOF] = (nonce, _proof(expected, nonce))


def authorized(state, expected):
    token = state.get(_PROOF)
    if token is None:
        return False
    if (configured(expected) and type(token) is tuple and len(token) == 2
            and all(type(part) is bytes and len(part) == 32 for part in token)
            and hmac.compare_digest(token[1], _proof(expected, token[0]))):
        return True
    # A missing or replaced secret revokes the existing session immediately.
    logout(state)
    return False
