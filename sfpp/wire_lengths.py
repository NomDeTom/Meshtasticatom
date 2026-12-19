"""Calculated Data and encryption lengths for firmware routing and heartbeat frames."""

def _varint_bytes(value):
    return max(1, (value.bit_length() + 6) // 7)


def routing_data_length(error_reason=0, proof=False, pki=False):
    # Selected error_reason oneof, including NONE; proof is a framed bytes field.
    routing = 1 + _varint_bytes(error_reason) + (10 if proof else 0)
    return 2 + 5 + 2 + 1 + _varint_bytes(routing) + routing + (12 if pki else 0)


def heartbeat_data_length(period=900):
    # ROUTER_HEARTBEAT with period set and default secondary omitted.
    heartbeat = 1 + _varint_bytes(period) if period else 0
    app = 2 + 1 + _varint_bytes(heartbeat) + heartbeat
    return 2 + 2 + 1 + _varint_bytes(app) + app


