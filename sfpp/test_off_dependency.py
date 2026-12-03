"""An off control waits for the on run whose roles it replays."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from . import campaign_runner as CR


class OffDependency(unittest.TestCase):
    def test_an_off_control_never_starts_before_its_on_run_finishes(self):
        spec = CR.normalize(
            {
                "name": "dependency",
                "tool": "bench",
                "base": ["--scenario", "T2"],
                "arms": {"a": []},
                "cells": {"standard": []},
                "seeds": [1],
                "paired": True,
                "parallel": 2,
                "world": "none",
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            jobs = [job for job in CR.plan(spec, out, "x", []) if job["kind"] in ("on", "off")]
            self.assertTrue(any(job["kind"] == "on" for job in jobs))
            self.assertTrue(any(job["kind"] == "off" for job in jobs))
            started = []

            def fake(spec, snapshot, python, job, use_systemd):
                started.append(job["kind"])
                if job["kind"] == "on":
                    time.sleep(0.05)
                    Path(job["path"]).parent.mkdir(parents=True, exist_ok=True)
                    Path(job["path"]).write_text("{}", encoding="utf-8")
                    return {"job": job, "status": 0}
                if not Path(job["roles_from"]).exists():
                    return {"job": job, "status": 3, "reason": "missing"}
                return {"job": job, "status": 0}

            with mock.patch.object(CR, "run_job", side_effect=fake):
                outcomes = CR.execute(spec, out, "python", jobs, use_systemd=False)
        self.assertEqual([row.get("status") for row in outcomes], [0, 0])
        self.assertEqual(started, ["on", "off"])
