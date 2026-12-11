"""Break the daily-active gap into in-world, no-bit, outside-boundary and never-heard parts."""


def split_senders(in_world, heard, no_bit, outside, daily_active):
    """Counts with the no-bit/outside overlap made explicit."""
    in_world_heard = max(0, heard - outside)
    never_heard = max(0, daily_active - heard)
    overlap = min(no_bit, outside)
    return {
        "in_world": in_world_heard,
        "no_bit": no_bit,
        "heard_but_outside": outside,
        "never_heard": never_heard,
        "overlap_no_bit_outside": overlap,
    }
