"""Today's SF++ chain: announce, scratch, a serialised walk, and re-injection.

The protocol as `SFPP-SR` @ 01c069d01 implements it:

  CANON_ANNOUNCE   the stratum-0 authority broadcasts its tip.
  LINK_REQUEST     addressed, naming the commit this node wants.
  LINK_PROVIDE     the link, with its parent; a link over 180 B is sent in two halves 30 s apart.
  scratch          a follower's live-heard texts, offered upstream one per authority announce.

A follower walks backwards one link per round trip. A writer that was off-air recovers a text
another node heard only when that node offers its scratch and the writer commits it; the sim models
that path, the re-injection of every recovered original, the BacklogLimit reset and the split halves.
"""

from . import traffic as T
from .sketchindex import (  # noqa: F401  (parity with the SR path)
    checksum_contribution,
    short_id,
)

# Wire sizes. A tip is small on purpose; the cost of this protocol is round trips, not bytes.
ANNOUNCE_BYTES = 2 + 6 + 16 + 4  # type + scope + commit hash + counter
LINK_REQUEST_BYTES = 2 + 6 + 16  # type + scope + the commit being asked for
LINK_OVERHEAD = 2 + 6 + 16 + 16 + 4  # type + scope + commit + parent + counter
SPLIT_LINK_BYTES = 180
SPLIT_DELAY_MS = 30_000.0


class ChainServer:
    """One node's canon chain, scratch and the objects behind them."""

    def __init__(self, index, store):
        self.index = index
        self.store = store
        self.held = {}  # message_hash -> counter
        self.parent = {}  # message_hash -> the hash committed before it, or None at the root
        self.tip = None
        self.counter = 0
        self.scratch = []  # live-heard texts on a follower, oldest first
        self.sent_scratch = set()  # scratch offers in flight, not yet committed
        self.canon_scratch = {}  # hash -> announced tip it could not be placed after
        self.split_pending = {}  # commit -> first half payload
        self.walking = {}  # peer -> the commit currently being requested
        self.walk_buffer = {}  # peer -> links received tip-first, awaiting the root
        self.next_wanted = {}  # peer -> the parent the walk is waiting for

    def commit(self, message_hash, counter=None):
        """Append to the local chain. Returns the counter assigned, or None if already held."""
        if message_hash in self.held:
            return None
        self.counter = self.counter + 1 if counter is None else int(counter)
        self.held[message_hash] = self.counter
        self.parent[message_hash] = self.tip
        self.tip = message_hash
        return self.counter

    def holds(self, message_hash):
        return message_hash in self.held

    def scratch_add(self, message_hash):
        if message_hash not in self.scratch and message_hash not in self.held:
            self.scratch.append(message_hash)

    def scratch_pop(self, message_hash=None):
        if not self.scratch:
            return None
        if message_hash is None:
            return self.scratch.pop(0)
        if message_hash in self.scratch:
            self.scratch.remove(message_hash)
            return message_hash
        return None


class ChainProtocol:
    """The chain half of a campaign."""

    def __init__(self, campaign):
        self.c = campaign
        self.servers = {}
        self.backlog_limit = int(getattr(campaign.opts, "backlog_limit", 100))
        self.rebroadcast_timeout_s = float(
            getattr(campaign.opts, "rebroadcast_timeout_s", 3600.0)
        )

    def attach(self, index, store):
        self.servers[index] = ChainServer(index, store)
        return self.servers[index]

    def _authority(self, server):
        return server.index == self.c.authority

    def _sync(self, server):
        """Keep the campaign's per-server view on the chain's own held map."""
        self.c.servers[server.index].held = server.held

    def on_text(self, server, message_hash):
        """The authority commits; a follower keeps it in scratch (SFPP-SR handleEncrypted)."""
        if self._authority(server):
            counter = server.commit(message_hash)
            if counter is None:
                return
            server.store.insert(self.c.generator.objects[message_hash], counter)
            self._sync(server)
            return
        server.scratch_add(message_hash)

    # ---- announce ---------------------------------------------------------------------

    def announce(self, server):
        # A follower announces its own tip too; the authority's announce is what triggers a
        # follower's scratch offer (SFPP-SR runOnce).
        if server.tip is None:
            return
        self.c.counters.adverts += 1
        self.c.counters.advert_bytes += ANNOUNCE_BYTES
        self.c._sr_send(
            server.index,
            "chain:announce",
            {
                "src": server.index,
                "dst": None,
                "tip": server.tip,
                "counter": server.counter,
                "hash": server.tip,
            },
            ANNOUNCE_BYTES,
        )

    def on_announce(self, server, payload):
        """A follower compares the announced tip with its own and acts (SFPP-SR :811-921)."""
        self.c.counters.exchanges += 1
        self.c.counters.adverts_heard += 1
        tip = payload["tip"]
        peer = payload["src"]
        announced_counter = int(payload.get("counter", 0))
        if self._authority(server):
            # An authority that hears a follower's tip sends the next link it holds (T16).
            if tip in server.held:
                nxt = self._next_after(server, tip)
                if nxt is not None:
                    self._provide(server, nxt, server.parent.get(nxt), peer)
            return
        if server.tip == tip:
            self.send_from_scratch(server)
            return
        if server.held:
            behind = announced_counter - server.counter
            if behind > self.backlog_limit:
                self._clear_chain(server)
                self._request(server, peer, tip)
                return
        if tip in server.scratch:
            self._commit_scratch_to(server, tip)
            if server.tip == tip:
                self.send_from_scratch(server)
                return
        wanted = server.next_wanted.get(peer)
        if wanted is not None and not server.holds(wanted):
            server.walking.pop(peer, None)
            self._request(server, peer, wanted)
            return
        if tip in server.held:
            self.send_from_scratch(server)
            return
        # The next announce is the retry: a request or link lost during the walk left `walking`
        # set, and SFPP-SR has no per-link retry (bench T2 lossy, 750-803 s).
        server.walking.pop(peer, None)
        # A run of scratch may reach the announced tip: speculate before walking.
        if self._speculate_to(server, tip):
            self.send_from_scratch(server)
            return
        self._request(server, peer, tip)

    def _next_after(self, server, tip):
        children = [h for h, p in server.parent.items() if p == tip]
        return children[0] if children else None

    def _commit_scratch_to(self, server, target):
        if target not in server.scratch:
            return False
        while server.scratch:
            message_hash = server.scratch.pop(0)
            counter = server.commit(message_hash)
            if counter is not None:
                server.store.insert(self.c.generator.objects[message_hash], counter)
            server.sent_scratch.discard(message_hash)
            if message_hash == target:
                self._sync(server)
                return True
        return False

    def _speculate_to(self, server, target):
        """Commit a scratch run whose order reaches the announced tip (speculateScratchChain)."""
        if target not in server.scratch:
            return False
        before = server.counter
        if self._commit_scratch_to(server, target):
            self.c.counters.links_speculated += server.counter - before
            self._sync(server)
            return True
        return False

    # ---- scratch push -----------------------------------------------------------------

    def send_from_scratch(self, server):
        if getattr(self.c.opts, "chain_scratch", "on") != "on":
            return
        """Offer one scratch object upstream. Keep it until the authority commits it."""
        message_hash = next(
            (h for h in server.scratch if h not in server.sent_scratch), None
        )
        if message_hash is None:
            return False
        server.sent_scratch.add(message_hash)
        self.c.counters.scratch_sent += 1
        obj = self.c.generator.objects[message_hash]
        override = int(getattr(self.c.opts, "chain_link_bytes", 0) or 0)
        length = override or min(233, obj.wire_size + LINK_OVERHEAD)
        self.c._sr_send(
            server.index,
            "chain:link_provide",
            {
                "src": server.index,
                "dst": None,
                "commit": None,
                "parent": None,
                "hash": message_hash,
                "heard_ago_s": 0,
                "scratch": True,
            },
            length,
        )
        return True

    # ---- the walk ---------------------------------------------------------------------

    def _request(self, server, peer, commit):
        if commit is None or server.holds(commit) or server.walking.get(peer) == commit:
            return
        server.walking[peer] = commit
        self.c.counters.item_requests += 1
        self.c.counters.item_request_bytes += LINK_REQUEST_BYTES
        self.c.counters.chain_round_trips += 1
        self.c._sr_send(
            server.index,
            "chain:link_request",
            {"src": server.index, "dst": peer, "commit": commit},
            LINK_REQUEST_BYTES,
            dst=peer,
        )

    def on_link_request(self, server, payload):
        commit = payload["commit"]
        if not server.holds(commit):
            return
        self._provide(server, commit, server.parent.get(commit), payload["src"])

    def _provide(self, server, commit, parent, peer):
        obj = self.c.generator.objects[commit]
        override = int(getattr(self.c.opts, "chain_link_bytes", 0) or 0)
        length = override or min(233, obj.wire_size + LINK_OVERHEAD)
        self.c.counters.provides += 1
        self.c.counters.provide_bytes += length
        payload = {
            "src": server.index,
            "dst": peer,
            "commit": commit,
            "parent": parent,
            "hash": commit,
            "heard_ago_s": 0,
            "counter": server.held.get(commit, 0),
        }
        if length <= SPLIT_LINK_BYTES:
            self.c._sr_send(server.index, "chain:link_provide", payload, length)
            return
        # One global slot, two halves, 30 s apart (SFPP-SR broadcastLink :1381-1407).
        self.c.counters.split_links_sent += 1
        self.c._sr_send(
            server.index,
            "chain:link_provide",
            dict(payload, half=1),
            length // 2,
        )
        self.c.mesh.at(
            self.c.mesh.now + SPLIT_DELAY_MS,
            lambda p=payload: self.c._sr_send(
                server.index, "chain:link_provide", dict(p, half=2), length
            ),
        )

    def on_link_provide(self, server, payload):
        message_hash = payload.get("hash")
        if message_hash is None:
            return
        if payload.get("half") == 1:
            server.split_pending[message_hash] = payload
            return
        if payload.get("half") == 2:
            first = server.split_pending.pop(message_hash, None)
            if first is None:
                return
            self.c.counters.split_links_received += 1
        if payload.get("scratch"):
            if self._authority(server):
                counter = server.commit(message_hash)
                if counter is not None:
                    server.store.insert(self.c.generator.objects[message_hash], counter)
                    self.c.counters.objects_moved += 1
                    server.sent_scratch.discard(message_hash)
                    self._reinject(server, message_hash)
                    self._sync(server)
                return
            server.scratch_add(message_hash)
            return
        commit = payload.get("commit")
        if commit is None:
            server.scratch_add(message_hash)
            return
        peer = payload["src"]
        if server.holds(message_hash):
            server.walking.pop(peer, None)
            return
        announced_counter = int(payload.get("counter", 0))
        if server.held and announced_counter - server.counter > self.backlog_limit:
            self._clear_chain(server)
        # The walk arrives tip-first. Keep it until its parent is held, then commit root-first so
        # the chain's order and counter are the chain's, not the arrival order's.
        buffer = server.walk_buffer.setdefault(peer, [])
        if all(item["hash"] != message_hash for item in buffer):
            buffer.append(payload)
        server.walking.pop(peer, None)
        parent = payload.get("parent")
        if parent is not None and not server.holds(parent):
            if self.c.counters.chain_round_trips > self.c.opts.chain_walk_cap * len(
                self.c.generator.text_order or [1]
            ):
                self.c.counters.chain_walks_abandoned += 1
                server.walk_buffer.pop(peer, None)
                return
            server.next_wanted[peer] = parent
            self._request(server, peer, parent)
            return
        for item in reversed(buffer):
            item_hash = item["hash"]
            if server.holds(item_hash):
                continue
            counter = server.commit(item_hash)
            if counter is None:
                continue
            server.store.insert(self.c.generator.objects[item_hash], counter)
            if item_hash in server.scratch:
                server.scratch.remove(item_hash)
                server.sent_scratch.discard(item_hash)
            else:
                self._reinject(server, item_hash)
            self.c.counters.objects_moved += 1
        server.walk_buffer.pop(peer, None)
        server.next_wanted.pop(peer, None)
        self._sync(server)
        self.c.counters.chain_walks_completed += 1

    def _clear_chain(self, server):
        """BacklogLimit: more than 100 links behind, dump the chain and canon scratch."""
        self.c.counters.chain_cleared_backlog += 1
        server.held.clear()
        server.parent.clear()
        server.tip = None
        server.counter = 0
        server.canon_scratch.clear()
        self._sync(server)

    def _reinject(self, server, message_hash):
        """Re-broadcast a recovered original, as rebroadcastLinkObject does."""
        obj = self.c.generator.objects[message_hash]
        if self.c.mesh.now - obj.rx_time > self.rebroadcast_timeout_s * 1000.0:
            return
        packet = self.c.mesh.originate(
            server.index,
            T.TEXT_MESSAGE_APP,
            obj.wire_size,
            kind="text",
            payload=message_hash,
        )
        if packet is not None:
            self.c.counters.texts_rebroadcast += 1
