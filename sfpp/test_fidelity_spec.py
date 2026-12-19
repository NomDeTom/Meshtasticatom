"""The paired campaign must change only the specified treatments in its six arms."""
import hashlib
import json
from pathlib import Path
import unittest

from . import campaign, campaign_runner, replay

ROOT = Path(__file__).resolve().parent
DATA = ROOT/"fidelity"


class FidelitySpec(unittest.TestCase):
    def test_matrix(self):
        doc = json.loads((ROOT/"campaigns/v44m-fidelity-paired.json").read_bytes())
        spec = campaign_runner.normalize(doc)
        jobs = campaign_runner.plan(spec, Path("unused"), "local", [])
        self.assertEqual(len(jobs), 120)
        parser = campaign.build_parser()
        for cell in doc["cells"].values():
            for label, arm in doc["arms"].items():
                opts = parser.parse_args(doc["base"]+cell+arm)
                self.assertEqual(opts.replay, opts.source_fit)
                self.assertEqual(opts.payload_free_texts, "count")
                self.assertTrue(opts.paired_demand)
                self.assertEqual(opts.protocol, "none")
                self.assertEqual(opts.replay_text_identity == "on", label.endswith(("-text","-full")))
                self.assertEqual(opts.length_model == "empirical", label.endswith(("-generator","-lengths","-full")))
                self.assertEqual(opts.replay.endswith("-pplen.json"), label.endswith(("-replay","-lengths","-full")))

    def test_publication(self):
        manifest = json.loads((DATA/"manifest.json").read_bytes())["files"]
        self.assertEqual(set(manifest), {p.name for p in DATA.glob("*.json")} - {"manifest.json"})
        for name, digest in manifest.items():
            data = (DATA/name).read_bytes()
            self.assertEqual(digest, hashlib.sha256(data).hexdigest())
            doc = json.loads(data)
            if "window" not in doc:
                continue
            lo, hi = doc["window"]
            self.assertEqual(hi-lo, 21600)
            self.assertFalse(1796256000 <= lo < 1797638400)
            for spans in doc["mask"].values():
                self.assertTrue(all(lo-300 <= a <= b <= hi+300 for a, b in spans))
            if not name.endswith("-legacy.json"):
                continue
            other = json.loads((DATA/name.replace("-legacy", "-pplen")).read_bytes())
            self.assertEqual(doc["window"], other["window"])
            self.assertEqual(doc["mask"], other["mask"])
            self.assertEqual(len(doc["packets"]), len({r["sampling_ref"] for r in doc["packets"]}))
            for a, b in zip(doc["packets"], other["packets"], strict=True):
                self.assertTrue(lo <= a["t"] < hi)
                self.assertFalse({"packet_id", "payload", "from_node_id", "to_node_id"} & a.keys())
                self.assertEqual(replay._invisible_clones(.5, a), replay._invisible_clones(.5, b))
                for key in ("length", "length_source", "bitfield_source"):
                    a.pop(key, None)
                    b.pop(key, None)
                self.assertEqual(a, b)

    def test_paired_world_inputs(self):
        spec = json.loads((ROOT/"campaigns/v44m-fidelity-paired.json").read_bytes())
        opt = campaign.build_parser()
        hashes = set()
        for treatment in ("control", "full"):
            args = spec["base"]+spec["cells"]["v44m-r1"]+spec["arms"]["packet-m150-"+treatment]
            opts = opt.parse_args(args)
            for field in ("source_fit", "replay", "topology_file", "observer_uptime_mask", "length_profile"):
                if getattr(opts, field, None):
                    setattr(opts, field, str(ROOT.parent/getattr(opts, field)))
            c = campaign.Campaign(opts, 7)
            c.generator.schedule(3600_000)
            hashes.add(c.generator.demand.hexdigest())
        self.assertEqual(len(hashes), 1)
