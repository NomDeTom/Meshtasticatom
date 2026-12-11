"""Split a sender set by role and firmware version."""

import collections


def split_by_role_firmware(senders, roles, firmware):
    out = collections.Counter()
    for sender in senders:
        out[(roles.get(sender, "unknown"), firmware.get(sender, "unknown"))] += 1
    return dict(out)
