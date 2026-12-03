import asyncio
import ipaddress
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from zepuppeteer.browser_safety import run_guarded_task, verify_browser_route
from zepuppeteer.execution_policy import ProfileBlocked
from zepuppeteer.models import NeedsAttention, Profile
from zepuppeteer.vpn import VPNRoute


class VPNVerificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.profile = Profile("one", Path("/tmp/unused-vpn-profile"))
        self.route = VPNRoute(self.profile, "wireguard", {})
        self.route._ip, self.route._curl = "/ip", "/curl"
        self.route.prefix = ["in-vpn"]
        self.route._probe_url = "https://1.1.1.1/cdn-cgi/trace"
        self.route._wireguard_addresses = ("10.0.0.2/32", "fd00::2/128")
        self.route._wireguard_mtu = 1420
        self.route._wireguard_networks = (ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0"))
        self.interfaces = '[{"ifname":"lo"},{"ifname":"' + self.route.namespace + '"}]'
        self.numeric = self.named = "203.0.113.10"
        self.direct_code = 7
        self.commands = []

        async def command(args, **kwargs):
            self.commands.append((args, kwargs))
            if kwargs["label"] == "Verify isolated VPN interfaces":
                return 0, self.interfaces
            if kwargs["label"] == "Verify VPN-only routes":
                return 0, '[{"dev":"' + self.route.namespace + '"}]'
            if kwargs["label"] == "Verify no egress when VPN is unavailable":
                return self.direct_code, ""
            if "--url" in args:
                return 0, "ip=" + (self.named if "www.cloudflare.com" in args[-1] else self.numeric) + "\n"
            return 0, ""

        self.command = self.enterContext(patch("zepuppeteer.vpn.probe._command", side_effect=command))
        self.probe = self.enterContext(patch("zepuppeteer.vpn.probe._probe", AsyncMock(return_value=20)))

    async def test_interface_loss_restores_routes_and_ipv6_address_before_connectivity_check(self):
        addresses = set(self.route._wireguard_addresses)
        networks = {str(network) for network in self.route._wireguard_networks}
        original = self.command.side_effect

        async def command(args, **kwargs):
            if kwargs["label"] == "Test VPN tunnel loss before navigation":
                networks.clear()
                addresses.discard("fd00::2/128")
            elif "address" in args and "replace" in args:
                addresses.add(args[args.index("replace") + 1])
            elif "route" in args and "replace" in args:
                networks.add(args[args.index("replace") + 1])
            return await original(args, **kwargs)

        async def probe(*args, **kwargs):
            if not networks or "fd00::2/128" not in addresses:
                raise RuntimeError("HTTPS probe through VPN failed (exit 7).")
            return 20

        self.command.side_effect = command
        self.probe.side_effect = probe
        await self.route.verify_safety()
        self.assertEqual(networks, {"0.0.0.0/0", "::/0"})
        self.assertEqual(addresses, set(self.route._wireguard_addresses))
        self.assertTrue(self.route.verification["fail_closed_verified"])

    async def test_checks_dns_exit_and_actual_tunnel_loss_then_restores(self):
        await self.route.verify_safety()
        self.assertEqual(self.route.verification, {"exit_ip": self.numeric, "dns_verified": True, "fail_closed_verified": True})
        args = [args for args, _ in self.commands]
        self.assertTrue(any(command[-1:] == ["down"] for command in args))
        self.assertTrue(any(command[-1:] == ["up"] for command in args))
        self.assertTrue(any("www.cloudflare.com" in " ".join(command) for command in args))

    async def test_rejects_different_dns_exit_or_unexpected_interfaces(self):
        self.named = "203.0.113.11"
        with self.assertRaisesRegex(NeedsAttention, "different VPN exits"):
            await self.route.verify_safety()
        self.named = self.numeric
        self.interfaces = self.interfaces[:-1] + ',{"ifname":"veth0"}]'
        with self.assertRaisesRegex(NeedsAttention, "unexpected network interfaces"):
            await self.route.verify_safety()

    async def test_working_egress_during_tunnel_loss_is_rejected_and_link_restored(self):
        self.direct_code = 0
        with self.assertRaisesRegex(NeedsAttention, "working direct egress"):
            await self.route.verify_safety()
        self.assertTrue(any(args[-1:] == ["up"] for args, _ in self.commands))
        restored = {args[args.index("replace") + 1] for args, _ in self.commands
                    if "route" in args and "replace" in args}
        self.assertEqual(restored, {"0.0.0.0/0", "::/0"})
        self.assertIsNone(self.route.verification)

    async def test_exit_allowlist_and_live_exit_change_are_enforced(self):
        self.route.settings["expected_exit_ips"] = ["198.51.100.0/24"]
        with self.assertRaisesRegex(NeedsAttention, "outside expected_exit_ips"):
            await self.route.verify_safety()
        self.route.settings.clear()
        await self.route.verify_safety()
        self.numeric = "203.0.113.11"
        with self.assertRaisesRegex(NeedsAttention, "changed during"):
            await self.route.check_connection()

    async def test_ipv6_route_outside_vpn_is_rejected(self):
        original = self.command.side_effect
        async def command(args, **kwargs):
            if kwargs["label"] == "Verify VPN-only routes" and "-6" in args:
                return 0, '[{"dev":"eth0","dst":"default"}]'
            return await original(args, **kwargs)
        self.command.side_effect = command
        with self.assertRaisesRegex(NeedsAttention, "non-VPN route"):
            await self.route.verify_safety()

    async def test_cancelled_fail_closed_test_restores_tunnel(self):
        original = self.command.side_effect
        async def command(args, **kwargs):
            if kwargs["label"] == "Verify no egress when VPN is unavailable":
                raise asyncio.CancelledError
            return await original(args, **kwargs)
        self.command.side_effect = command
        with self.assertRaises(asyncio.CancelledError):
            await self.route.verify_safety()
        restored = {args[args.index("replace") + 1] for args, _ in self.commands
                    if "route" in args and "replace" in args}
        self.assertEqual(restored, {"0.0.0.0/0", "::/0"})
        self.assertIsNone(self.route.verification)

    async def test_route_restoration_failure_blocks_connectivity_verification(self):
        original = self.command.side_effect

        async def command(args, **kwargs):
            if "route" in args and "replace" in args:
                raise RuntimeError("Cannot restore VPN route")
            return await original(args, **kwargs)

        self.command.side_effect = command
        with self.assertRaisesRegex(RuntimeError, "Cannot restore VPN route"):
            await self.route.verify_safety()
        self.probe.assert_not_awaited()
        self.assertIsNone(self.route.verification)

    async def test_changed_namespace_dns_resolvers_are_rejected(self):
        self.route._configured_dns = ("1.1.1.1",)
        with self.assertRaisesRegex(NeedsAttention, "DNS settings do not match"):
            await self.route._verify_routes()


class VisibleBrowserVerificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.profile = Profile("one", Path("/tmp/unused-browser-profile"))
        self.control = SimpleNamespace(act=AsyncMock(), capture=AsyncMock())
        self.route = SimpleNamespace(verification={"exit_ip": "203.0.113.10"}, check_connection=AsyncMock(),
                                     probe_url="https://1.1.1.1/cdn-cgi/trace", _exit_ip=AsyncMock(return_value="203.0.113.10"))
        self.reader = SimpleNamespace(capture=AsyncMock(return_value=SimpleNamespace(text="ip=203.0.113.10")))
        self.enterContext(patch("zepuppeteer.tasks.colab_human.screen.ScreenshotReader", return_value=self.reader))
        self.enterContext(patch("zepuppeteer.browser_safety.asyncio.sleep", AsyncMock()))

    async def test_matches_actual_browser_pixels_before_any_workflow_navigation(self):
        await verify_browser_route(self.profile, browser=self.control, route=self.route)
        self.assertEqual(self.route.verification["browser_exit_ip"], "203.0.113.10")
        destinations = [call.args[0]["text"] for call in self.control.act.await_args_list if call.args[0]["action"] == "type"]
        self.assertEqual(destinations, [self.route.probe_url, "https://www.cloudflare.com/cdn-cgi/trace", "about:blank"])

    async def test_mismatched_or_unreadable_exit_blocks_navigation(self):
        for text in ("ip=198.51.100.20", "No usable exit-IP reading"):
            self.reader.capture.return_value = SimpleNamespace(text=text)
            with self.subTest(text=text), self.assertRaises(ProfileBlocked):
                await verify_browser_route(self.profile, browser=self.control, route=self.route)


class VPNMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_initial_vpn_failure_blocks_task_start(self):
        route = SimpleNamespace(check_connection=AsyncMock(side_effect=RuntimeError("tunnel lost")))
        ctx = SimpleNamespace(profile=Profile("one", Path("/tmp/unused")),
                              browser=SimpleNamespace(_zepuppeteer_vpn_route=route))
        work = AsyncMock()
        with self.assertRaisesRegex(ProfileBlocked, "navigation is blocked"):
            await run_guarded_task(work, ctx)
        work.assert_not_awaited()

    async def test_vpn_failure_cancels_running_work_before_more_actions(self):
        stopped = asyncio.Event()
        async def work(ctx):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        route = SimpleNamespace(check_connection=AsyncMock(side_effect=[20, NeedsAttention("tunnel lost")]))
        profile = Profile("one", Path("/tmp/unused-monitor-profile"), settings={"execution": {"vpn_check_interval_seconds": 0.001}})
        ctx = SimpleNamespace(profile=profile, browser=SimpleNamespace(_zepuppeteer_vpn_route=route))
        with self.assertRaisesRegex(ProfileBlocked, "current task was stopped"):
            await run_guarded_task(work, ctx)
        self.assertTrue(stopped.is_set())
