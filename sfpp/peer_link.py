"""Measured link quality to each peer archive, transcribed from SfppPeerLink.{h,cpp}.

Inbound loss comes from the spacing of a peer's adverts once its cadence is known; round-trip loss
comes from how much of each request the asked peer delivered. Both are decaying averages, and a
peer is rated only after enough samples.
"""

GAP_HISTORY = 7
RATED_SAMPLES = 3
MIN_WEIGHT = 1.0 / 8
MAX_PEERS = 32
MIN_GAP_MS = 60 * 1000
MIN_GAPS = 3
MAX_MISSES_PER_GAP = 8


class PeerLink:
    def __init__(self, peer):
        self.peer = peer
        self.heard = False
        self.last_advert_ms = 0
        self.base_interval_ms = 0
        self.gaps_ms = [0] * GAP_HISTORY
        self.gap_count = 0
        self.gap_next = 0
        self.inbound_loss = 0.0
        self.round_trip_loss = 0.0
        self.inbound_samples = 0
        self.round_trip_samples = 0


class PeerLinks:
    def __init__(self):
        self.links = []

    def entry(self, peer):
        for link in self.links:
            if link.peer == peer:
                return link
        if len(self.links) >= MAX_PEERS:
            oldest = min(self.links, key=lambda link: link.last_advert_ms)
            self.links.remove(oldest)
        link = PeerLink(peer)
        self.links.append(link)
        return link

    def find(self, peer):
        for link in self.links:
            if link.peer == peer:
                return link
        return None

    @staticmethod
    def fold(average, samples, sample, weight):
        """A running mean until eight samples, then each new one moves the average by an eighth."""
        result = average
        count = samples
        for _ in range(int(weight)):
            if count < 0xFFFF:
                count += 1
            w = max(MIN_WEIGHT, 1.0 / count)
            result += (sample - result) * w
        return result, count

    @staticmethod
    def median_gap(link):
        gaps = sorted(link.gaps_ms[: link.gap_count])
        return gaps[link.gap_count // 2]

    def note_advert(self, peer, now_ms):
        link = self.entry(peer)
        if link.heard:
            gap = int(now_ms - link.last_advert_ms)
            if gap >= MIN_GAP_MS:
                link.gaps_ms[link.gap_next] = gap
                link.gap_next = (link.gap_next + 1) % GAP_HISTORY
                if link.gap_count < GAP_HISTORY:
                    link.gap_count += 1
                link.base_interval_ms = (
                    self.median_gap(link) if link.gap_count >= MIN_GAPS else 0
                )
            if link.base_interval_ms > 0 and gap >= MIN_GAP_MS:
                # An extra advert is no sample either way.
                intervals = int(
                    min(
                        MAX_MISSES_PER_GAP + 1,
                        max(
                            1,
                            (gap + link.base_interval_ms // 2)
                            // link.base_interval_ms,
                        ),
                    )
                )
                link.inbound_loss, link.inbound_samples = self.fold(
                    link.inbound_loss, link.inbound_samples, 0.0, 1
                )
                link.inbound_loss, link.inbound_samples = self.fold(
                    link.inbound_loss, link.inbound_samples, 1.0, intervals - 1
                )
        link.heard = True
        link.last_advert_ms = now_ms

    def note_exchange(self, peer, expected, arrived):
        if expected == 0:
            return
        link = self.entry(peer)
        sample = 1.0 - float(min(arrived, expected)) / float(expected)
        link.round_trip_loss, link.round_trip_samples = self.fold(
            link.round_trip_loss, link.round_trip_samples, sample, 1
        )

    def rated(self, peer):
        link = self.find(peer)
        return link is not None and (
            link.inbound_samples >= RATED_SAMPLES
            or link.round_trip_samples >= RATED_SAMPLES
        )

    def loss_percent(self, peer):
        link = self.find(peer)
        if link is None:
            return 0
        loss = 0.0
        if link.inbound_samples >= RATED_SAMPLES:
            loss = max(loss, link.inbound_loss)
        if link.round_trip_samples >= RATED_SAMPLES:
            loss = max(loss, link.round_trip_loss)
        return int(min(100.0, loss * 100.0 + 0.5))

    def samples(self, peer):
        link = self.find(peer)
        if link is None:
            return 0
        return link.inbound_samples + link.round_trip_samples
