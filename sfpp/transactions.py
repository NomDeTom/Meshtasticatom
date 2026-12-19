"""Transaction intents and reliable-delivery outcomes. Endpoint pairs stay in memory."""
from collections import Counter
import hashlib
import json


class Transactions:
    def __init__(self):
        self.records = {}
        self.packets = {}

    def offer(self, key, sender, target, when, size, hidden=True, paired=True):
        self.records[key] = dict(sender=sender, target=target, when=when, size=size,
                                 hidden=hidden, paired=paired, refusal=None, composed=False,
                                 implicit=False, explicit=False, delivered=False,
                                 exhausted=False, naks=set(), late_explicit=False, unavailable_recipient=False)
        return key

    def compose(self, key, packet):
        self.records[key]["composed"] = True
        self.packets[packet.id] = key

    def originated(self, packet, when):
        if packet.want_ack and packet.id not in self.packets:
            key = self.offer(f"packet-{packet.id}", packet.origin, packet.destination,
                             when, packet.length, hidden=False, paired=False)
            self.compose(key, packet)

    def refuse(self, key, cause):
        self.records[key]["refusal"] = cause

    def record(self, pid):
        return self.records.get(self.packets.get(pid))

    def is_hidden(self, pid):
        row = self.record(pid)
        return bool(row and row["hidden"])

    def delivered(self, rx, packet):
        row = self.record(packet.id)
        if row and rx == row["target"]:
            row["delivered"] = True

    def implicit(self, rx, packet):
        row = self.record(packet.id)
        if row and rx == row["sender"] and not row["exhausted"]:
            row["implicit"] = True

    def routing(self, rx, packet):
        row = self.record(packet.request_id)
        if not row or rx != row["sender"] or packet.destination != rx or packet.origin != row["target"]:
            return
        if packet.kind == "ack":
            row["late_explicit" if row["exhausted"] else "explicit"] = True
        elif packet.kind == "nak":
            row["naks"].add("PKI_UNKNOWN_PUBKEY")

    def exhausted(self, rx, pid):
        row = self.record(pid)
        if row and rx == row["sender"]:
            row["exhausted"] = True

    def intent_hash(self, warmup=0):
        intents = [(key, row["sender"], row["target"], row["when"], row["size"])
                   for key, row in sorted(self.records.items())
                   if row["paired"] and row["when"] >= warmup]
        return hashlib.sha256(json.dumps(intents, separators=(",", ":")).encode()).hexdigest()

    def report(self, warmup, hidden_only=False):
        rows = [row for row in self.records.values()
                if row["when"] >= warmup and (not hidden_only or row["hidden"])]
        composed = [row for row in rows if row["composed"]]
        outcomes = Counter(cause for row in composed for cause in row["naks"])
        success = sum(row["implicit"] or row["explicit"] for row in composed)
        explicit = sum(row["explicit"] for row in composed)
        directed = sum(row["target"] != 0xFFFFFFFF for row in composed)
        pending = sum(not (row["implicit"] or row["explicit"] or row["naks"]
                           or row["exhausted"]) for row in composed)
        return {
            "intents": len(rows), "composed": len(composed),
            "refusals": dict(Counter(row["refusal"] for row in rows if row["refusal"])),
            "destination_delivery": sum(row["delivered"] for row in composed),
            "directed_composed": directed,
            "unavailable_recipient": sum(row["unavailable_recipient"] for row in rows),
            "implicit_ack": sum(row["implicit"] for row in composed),
            "explicit_success": explicit, "combined_success": success,
            "late_explicit": sum(row["late_explicit"] for row in composed),
            "naks": dict(outcomes),
            "retry_exhausted": sum(row["exhausted"] for row in composed),
            "expiry": None, "right_censored": pending,
            "combined_success_rate": success / len(composed) if composed else None,
            "explicit_success_rate": explicit / directed if directed else None,
        }
