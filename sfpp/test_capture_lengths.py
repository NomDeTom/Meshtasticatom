import hashlib
import json
from pathlib import Path
import random
import tempfile
import unittest

from sfpp import campaign as C, mesh as M, traffic as T


class CaptureModels(unittest.TestCase):
    def test_bound_model_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            top, index = root/"topology.json", root/"index_map.json"
            top.write_text('{"nodes":[0,1]}')
            index.write_text('{"old_to_new":{"0":0,"1":1}}')
            profile = {"name": "neutral"}
            model = {"schema": "sfpp-length-v2", "scope": "world", "profile": "neutral",
                     "nodes_count": 2, "classes": {"text": {"20": 30}}, "nodes": {},
                     "profile_sha256": hashlib.sha256(json.dumps(profile,sort_keys=True,separators=(",",":")).encode()).hexdigest(),
                     "topology_sha256": hashlib.sha256(top.read_bytes()).hexdigest(),
                     "index_map_sha256": hashlib.sha256(index.read_bytes()).hexdigest()}
            raw = json.dumps(model).encode()
            profile["length_model"] = {"sha256": hashlib.sha256(raw).hexdigest()}
            C.validate_length_model(model, raw, profile, "neutral", 2, top)
            index.write_text('{"old_to_new":{"0":1,"1":0}}')
            with self.assertRaises(ValueError):
                C.validate_length_model(model, raw, profile, "neutral", 2, top)

    def test_traceroute_growth_uses_origin_length(self):
        mesh = M.build(M.make_config(), 4, 1000, random.Random(7))
        mesh.origin_trace_lengths = True
        packet = mesh.send_traceroute(0, 3, 4)
        mesh._record_traceroute_hop(1, packet)
        self.assertEqual(packet.length, 12)
        mesh._record_traceroute_hop(2, packet)
        self.assertEqual(packet.length, 16)

    def test_directed_lengths_do_not_borrow_when_observed(self):
        mesh = M.build(M.make_config(), 4, 1000, random.Random(7))
        g = T.Generator(mesh, random.Random(7), b"root")
        g.configure_lengths({"schema":"sfpp-length-v2", "classes":{"text":{"20":30}, "pki_dm":{"80":30}}})
        cls = T.Class("pki_dm", 1, 1, 50, 0, 1.0, directed=True)
        self.assertEqual(g.draw_length(cls, 0, random.Random(1)), (80, "empirical_class"))

    def test_publication_and_profile_bindings(self):
        from sfpp import replay
        root = Path(__file__).resolve().parent
        directory = root/"fidelity-v2"
        manifest = json.loads((directory/"manifest.json").read_bytes())
        self.assertEqual(manifest["schema"], "v44-fidelity-v2")
        for name, digest in manifest["files"].items():
            self.assertEqual(hashlib.sha256((directory/name).read_bytes()).hexdigest(), digest)
        for name, digest in manifest["reused"].items():
            self.assertEqual(hashlib.sha256((root/"fidelity"/name).read_bytes()).hexdigest(), digest)
        for path in directory.glob("*-pplen.json"):
            new = replay.load(path)
            old = json.loads((root/"fidelity"/path.name.replace("-pplen", "-legacy")).read_bytes())
            actual = hashlib.sha256(json.dumps(new, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            self.assertEqual(actual, manifest["resolved_sha256"][path.name])
            self.assertEqual(new["window"], old["window"])
            self.assertEqual(new["window"][1]-new["window"][0], manifest["duration_s"])
            self.assertEqual(new["mask"], old["mask"])
            self.assertEqual(C.check_run_coverage(6, 1, new["window"], old["window"])["measured_h"], 5)
            with self.assertRaises(ValueError):
                C.check_run_coverage(7, 1, new["window"], old["window"])
            for a,b in zip(old["packets"],new["packets"],strict=True):
                self.assertEqual(replay._invisible_clones(.5,a), replay._invisible_clones(.5,b))
                self.assertTrue(1 <= b["length"] <= 239)
                self.assertEqual({k:v for k,v in a.items() if k not in ("length","length_source","bitfield_source")},
                                 {k:v for k,v in b.items() if k not in ("length","length_source","bitfield_source")})
        model = directory/"westcoast-v4-4-length-model.json"
        raw = model.read_bytes()
        profile = T.profile_document("westcoast-v4-4-relays-measured")
        C.validate_length_model(json.loads(raw), raw, profile, profile["name"], 275,
                                root/"worlds/275_westcoast-v4-4/topology.json")
        eastern = (root/"length-models/eastcoast.json").read_bytes()
        C.validate_length_model(json.loads(eastern), eastern, T.profile_document("eastcoast"),
                                "eastcoast", 15, None)
        self.assertEqual(T.load_profile("eastcoast"), T.mix_for_profile("eastcoast"))
        hidden = T.profile_document("hidden-dm-v44")
        encoded = json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(hidden["profile_sha256"], hashlib.sha256(encoded).hexdigest())

    def test_traceroute_reply_growth(self):
        mesh = M.build(M.make_config(), 4, 1000, random.Random(7))
        mesh.origin_trace_lengths = True
        request = mesh.send_traceroute(0, 3, 4)
        mesh._record_traceroute_hop(1, request)
        reply = mesh._perhaps_traceroute_reply(3, request)
        self.assertEqual(reply.length, request.length+5)
        mesh._record_traceroute_hop(2, reply)
        self.assertEqual(reply.length, request.length+5+6)

    def test_traceroute_growth_respects_frame_limit(self):
        mesh = M.build(M.make_config(), 4, 1000, random.Random(7))
        mesh.origin_trace_lengths = True
        packet = mesh.send_traceroute(0, 3, 235)
        mesh._record_traceroute_hop(1, packet)
        self.assertEqual(packet.length, 235)
        self.assertEqual(packet.route, [])
        self.assertIsNone(mesh._perhaps_traceroute_reply(3, packet))

    def test_linked_model_load_on_covered_replay(self):
        root = Path(__file__).resolve().parent
        spec = json.loads((root/"campaigns/v44m-fidelity-paired.json").read_bytes())
        args = spec["base"] + spec["cells"]["v44m-r1"] + spec["arms"]["packet-m150-full"]
        offset = args.index("--length-profile")
        del args[offset:offset+2]
        for flag in ("--source-fit", "--replay"):
            offset = args.index(flag)+1
            args[offset] = args[offset].replace("sfpp/fidelity/", "sfpp/fidelity-v2/")
        opts = C.build_parser(length_defaults="legacy").parse_args(args)
        for field in ("source_fit", "replay", "topology_file", "observer_uptime_mask"):
            setattr(opts, field, str(root.parent/getattr(opts, field)))
        c = C.Campaign(opts, 7)
        self.addCleanup(c.close)
        self.assertTrue(c.mesh.origin_trace_lengths)
        self.assertEqual(c.coverage["replay_coverage_h"], 6)
        self.assertEqual(c.coverage["mask_coverage_h"], 6)
        self.assertIn((None, "traceroute"), c.generator.histograms)

    def test_length_overlay_binds_base_and_preserves_schedule(self):
        from sfpp import replay
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root/"fidelity").mkdir()
            (root/"fidelity-v2").mkdir()
            base = root/"fidelity/demo-legacy.json"
            doc = {"window":[10,20],"mask":{},"packets":[{"t":11,"src":2,"portnum":1,
                    "sampling_ref":"example","length":20,"length_source":"fallback"}]}
            base.write_text(json.dumps(doc))
            path = root/"fidelity-v2/demo-pplen.json"
            overlay = {"schema":"sfpp-replay-length-overlay-v1","base":base.name,
                       "base_sha256":hashlib.sha256(base.read_bytes()).hexdigest(),
                       "length_note":"test","lengths":[[35,"decoded_reconstructed","observed"]]}
            path.write_text(json.dumps(overlay))
            effective = replay.load(path)
            self.assertEqual(effective["window"],doc["window"])
            self.assertEqual(effective["packets"][0]["sampling_ref"],"example")
            self.assertEqual(effective["packets"][0]["length"],35)
            base.write_text(json.dumps(doc)+" ")
            with self.assertRaises(ValueError):
                replay.load(path)
