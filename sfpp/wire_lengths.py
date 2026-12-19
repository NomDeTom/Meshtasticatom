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


def traceroute_payload_field_size(packet):
    """Packed route and SNR arrays, framed as the Data payload."""
    fixed = [4*len(leg or []) for leg in (packet.route, packet.route_back)]
    snr = [sum(10 if value is None or round(value*4) < 0 else _varint_bytes(round(value*4))
               for value in (leg or []))
           for leg in (packet.route_snr, packet.route_back_snr)]
    payload = sum(1 + _varint_bytes(size) + size for size in fixed + snr if size)
    return 1 + _varint_bytes(payload) + payload if payload else 0
