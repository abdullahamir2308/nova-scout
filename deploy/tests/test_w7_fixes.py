"""W7 fixes to deploy/ found by the docs review (2026-12-25), tested without Docker.   python deploy/tests/test_w7_fixes.py

1. cloud-up: the PC's newest backup is resolved before anything runs (no literal `pc/<newest>`, a PC without a
   backup fails before the server is touched), and WireGuard is installed as root BEFORE harden turns root off.
2. lock_of(peer) accepts only the peer's own site_lock row: on the server the PC's container name is the cloud's,
   and reading the cloud's own row as "the PC" put the cloud on standby at every start.
3. start_decision: a cloud that cannot reach the PC keeps its own lock; the PC still treats an unreachable cloud as
   "standby" (docs/tenancy.md section 6).
"""
import os
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from scoutdeploy import cloudup, switch  # noqa: E402
from scoutdeploy.common import DeployError  # noqa: E402


class CloudUpPlan(unittest.TestCase):
    def test_no_placeholder_and_every_shell_step_parses(self):
        steps = cloudup.plan("203.0.113.9", newest="daily-20261225T030000Z")
        text = " ".join(" ".join(c) for _, c in steps)
        self.assertNotIn("<newest>", text)
        self.assertIn("pc/daily-20261225T030000Z", text)
        for what, cmd in steps:
            if cmd[:2] == ["sh", "-c"]:
                r = subprocess.run(["sh", "-n", "-c", cmd[2]], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, "%s: %s" % (what, r.stderr))

    def test_wireguard_goes_in_as_root_before_harden(self):
        names = [w for w, _ in cloudup.plan("203.0.113.9", newest="daily-x")]
        wg = next(i for i, n in enumerate(names) if n.startswith("install WireGuard"))
        harden = next(i for i, n in enumerate(names) if n.startswith("harden"))
        self.assertLess(wg, harden)
        cmd = dict(cloudup.plan("203.0.113.9", newest="daily-x"))[names[wg]]
        self.assertTrue(cmd[1].startswith("root@"), cmd)
        self.assertIn("shred -u /root/wg0.conf", cmd[-1])   # the server's private key does not linger in /root

    def test_real_run_refuses_before_touching_the_server_without_a_backup(self):
        ran = []
        with mock.patch.object(cloudup, "ensure_base_secrets", return_value={}), \
                mock.patch("scoutdeploy.switch.latest_backup", side_effect=DeployError("no backups of pc")), \
                mock.patch("scoutdeploy.common.run", side_effect=lambda *a, **k: ran.append(a)):
            with self.assertRaises(DeployError):
                cloudup.cloud_up(host="203.0.113.9", site="cloud")
        self.assertEqual(ran, [], "a command ran although the PC has no backup")


class LockOf(unittest.TestCase):
    def _lock(self, site):
        return {"site": site, "state": "active", "epoch": 3, "peer": "", "changed_at": "", "changed_by": "", "note": ""}

    def _patched(self, row):
        pg = mock.Mock()
        pg.ready.return_value = True
        pg.db_exists.return_value = True
        return mock.patch.multiple("scoutdeploy.switch", Pg=mock.Mock(return_value=pg)), \
            mock.patch("scoutdeploy.switch.sites.reachable", return_value=True), \
            mock.patch("scoutdeploy.switch.control.get_lock", return_value=row)

    def test_only_the_peers_own_row(self):
        a, b, c = self._patched(self._lock("cloud"))
        with a, b, c:
            self.assertIsNone(switch.lock_of("pc"), "the cloud's own row was read as the PC's")
            self.assertEqual(switch.lock_of("cloud")["site"], "cloud")


class StartDecision(unittest.TestCase):
    def _run(self, site, own_state, peer_lock):
        own = {"site": site, "state": own_state, "epoch": 4, "peer": "", "changed_at": "", "changed_by": "",
               "note": ""}
        with mock.patch("scoutdeploy.switch.Pg"), \
                mock.patch("scoutdeploy.switch.control.get_lock", return_value=own), \
                mock.patch("scoutdeploy.switch.sites.config", return_value={"exists": True}), \
                mock.patch("scoutdeploy.switch.lock_of", return_value=peer_lock):
            return switch.start_decision(site)

    def test_cloud_keeps_its_lock_when_the_pc_is_unreachable(self):
        self.assertEqual(self._run("cloud", "active", None)[0], "active")
        self.assertEqual(self._run("cloud", "standby", None)[0], "standby")

    def test_pc_never_assumes_it_may_send(self):
        self.assertEqual(self._run("pc", "active", None)[0], "standby")

    def test_paused_stays_paused(self):
        self.assertEqual(self._run("cloud", "paused", None)[0], "paused")

    def test_cloud_still_yields_to_an_active_pc_at_a_newer_epoch(self):
        pc = {"site": "pc", "state": "active", "epoch": 5, "peer": "", "changed_at": "", "changed_by": "", "note": ""}
        self.assertEqual(self._run("cloud", "active", pc)[0], "standby")


class ChildEnv(unittest.TestCase):
    """4. new-tenant's child scripts get the site's container AND database: amitrix's settings sync defaults to
    the pre-tenancy `novascout` database, which does not exist in a deploy/ site's Postgres (cutover finding)."""

    def test_amitrix_sync_targets_the_sites_database(self):
        from scoutdeploy import tenantops, sites
        cfg = sites.config("pc")
        env = tenantops.child_env("pc", "amitrix", cfg, "novascout")
        self.assertEqual(env["NOVASCOUT_PG_CONTAINER"], sites.pg_container(cfg))
        self.assertEqual(env["NOVASCOUT_DB"], "db_amitrix")
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "n8n", "sendtrack"))
        import sync_settings
        with mock.patch.dict(os.environ, env):
            c, d, _ = sync_settings.target("amitrix", "pc", None, None)
        self.assertEqual((c, d), (sites.pg_container(cfg), "db_amitrix"))


if __name__ == "__main__":
    unittest.main(verbosity=1)
