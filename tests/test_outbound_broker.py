"""Managed outbound qualification with disposable loopback services only."""

import asyncio
from contextlib import asynccontextmanager
from ipaddress import ip_address
import unittest
from unittest.mock import AsyncMock, patch

from wippen.safety.outbound_broker import OutboundBroker, _Invocation
from wippen.safety.outbound_http import parse_request
from wippen.safety.outbound_policy import Destination, EndpointGrant, decide_destination


_LOCAL = ip_address("127.0.0.1")


class DestinationTests(unittest.TestCase):
    def test_exact_match_and_expiry(self):
        target = Destination("Packages.Test.", 443)
        self.assertEqual(target, Destination("packages.test", 443))
        grant = EndpointGrant(target, 10)
        for other in (Destination("sub.packages.test", 443), Destination("packages.test", 444)):
            self.assertEqual(decide_destination(other, grant, None, now=1).effect, "ask")
        self.assertEqual(decide_destination(target, grant, None, now=10).effect, "ask")
        self.assertEqual(decide_destination(target, grant, None, now=9).effect, "allow")

    def test_dns_addresses_are_filtered_before_dial(self):
        target = Destination("packages.test", 443)
        blocked = tuple(map(ip_address, (
            "127.0.0.1", "10.0.0.1", "169.254.1.2", "::1", "::ffff:127.0.0.1", "fe80::1",
            "fc00::1", "224.0.0.1", "0.0.0.0", "64:ff9b::7f00:1", "2002:7f00:1::",
        )))
        grant = EndpointGrant(target, 10)
        self.assertEqual(decide_destination(target, grant, blocked, now=1).effect, "deny")
        public = ip_address("93.184.216.34")  # Policy data only. No socket uses it.
        self.assertEqual(decide_destination(target, grant, (*blocked, public), now=1).addresses, (public,))
        granted = EndpointGrant(target, 10, frozenset({_LOCAL}))
        self.assertEqual(decide_destination(target, granted, blocked, now=1).addresses, (_LOCAL,))
        self.assertEqual(decide_destination(target, granted, blocked, now=10).effect, "deny")
        self.assertEqual(decide_destination(Destination("localhost", 80), None, None, now=1).effect, "deny")

    def test_request_requires_a_single_consistent_authority_and_body_length(self):
        for target, headers in (
            (b"http://user:password@packages.test/", b"Host: packages.test"),
            (b"http://packages.test/", b"Host: second.test"),
            (b"http://packages.test//different.test/", b"Host: packages.test"),
            (b"http://packages.test/", b"Host: packages.test\r\nHost: packages.test"),
            (b"http://packages.test/", b"Host: packages.test\r\nContent-Length: 1\r\nContent-Length: 2"),
            (b"http://packages.test/", b"Host: packages.test\r\nTransfer-Encoding: chunked"),
        ):
            with self.subTest(headers=headers), self.assertRaises(ValueError):
                parse_request(b"GET " + target + b" HTTP/1.1\r\n" + headers + b"\r\n\r\n")


class BrokerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.resolve = AsyncMock(return_value=(_LOCAL,))
        self.events = []
        self.broker = OutboundBroker(resolve=self.resolve, audit=self.events.append)
        await self.broker.__aenter__()
        self.addAsyncCleanup(self.broker.__aexit__, None, None, None)

    def deadline(self, seconds=5):
        return asyncio.get_running_loop().time() + seconds

    def grant(self, destination, *, seconds=5):
        return EndpointGrant(destination, self.deadline(seconds), frozenset({_LOCAL}))

    @asynccontextmanager
    async def origin(self, handler):
        clients = set()

        async def serve(reader, writer):
            clients.add(writer)
            try:
                await handler(reader, writer)
            finally:
                clients.remove(writer)
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        try:
            yield server.sockets[0].getsockname()[1]
        finally:
            server.close()
            for writer in clients:
                writer.close()
            await server.wait_closed()

    @asynccontextmanager
    async def client(self, endpoint):
        reader, writer = await asyncio.open_connection(*endpoint)
        try:
            yield reader, writer
        finally:
            writer.close()
            await writer.wait_closed()

    async def send(self, writer, host, port, *, path="/", connect=False):
        authority = f"{host}:{port}"
        line = f"CONNECT {authority}" if connect else f"GET http://{authority}{path}"
        writer.write(f"{line} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode())
        await writer.drain()

    async def response(self, reader):
        return await asyncio.wait_for(reader.read(), 2)

    async def http_request(self, proxy, host, port):
        async with self.client(proxy) as (reader, writer):
            await self.send(writer, host, port)
            return await self.response(reader)

    async def test_http_forwarding_and_independent_redirect(self):
        requests = []

        async def serve(reader, writer):
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 302 Found\r\nContent-Length: 0\r\nLocation: "
                         + f"http://second.test:{port}/next\r\n\r\n".encode())

        async with self.origin(serve) as port:
            target = Destination("packages.test", port)
            async with self.broker.invocation("first", deadline=self.deadline(), grants=[self.grant(target)]) as proxy:
                initial = await self.http_request(proxy, target.host, port)
                self.assertIn(b"302 Found", initial)
                self.assertIn(b"Location: http://second.test:", initial)
                self.assertIn(b"403 Forbidden", await self.http_request(proxy, "second.test", port))

        self.assertEqual(len(requests), 1)
        self.assertTrue(requests[0].startswith(b"GET / HTTP/1.1\r\n"))
        self.resolve.assert_awaited_once_with(target)
        self.assertEqual([event.outcome for event in self.events], ["allowed", "ungranted"])

    async def test_marked_connections_ask_once_per_invocation_for_a_preapproved_endpoint(self):
        async def serve(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")

        async with self.origin(serve) as port:
            target = Destination("127.0.0.1", port)
            initial = self.grant(target)

            async def approve(destination):
                return EndpointGrant(destination, self.deadline(), by="user", scope="once")

            ask = AsyncMock(side_effect=approve)
            async with self.broker.invocation("marked", deadline=self.deadline(), grants=[initial],
                                              approve=ask, require_human=lambda: True) as proxy:
                for _ in range(2):
                    self.assertIn(b"200 OK", await self.http_request(proxy, target.host, port))
                self.assertEqual(ask.await_count, 1)
                # A long-lived route ends each tool invocation this way.
                await self.broker.close_connections()
                self.assertIn(b"200 OK", await self.http_request(proxy, target.host, port))
            self.assertEqual(ask.await_count, 2)
            async with self.broker.invocation("next", deadline=self.deadline(), grants=[initial],
                                              approve=ask, require_human=lambda: True) as proxy:
                self.assertIn(b"200 OK", await self.http_request(proxy, target.host, port))
            self.assertEqual(ask.await_count, 3)
            async with self.broker.invocation("unattended", deadline=self.deadline(), grants=[initial],
                                              require_human=lambda: True) as proxy:
                self.assertIn(b"403 Forbidden", await self.http_request(proxy, target.host, port))
            self.assertEqual([event.outcome for event in self.events], ["allowed"] * 4 + ["human_required"])

    async def test_closing_connections_ends_an_open_tunnel_without_closing_the_listener(self):
        received = []

        async def echo(reader, writer):
            while data := await reader.read(100):
                received.append(data)
                writer.write(data)
                await writer.drain()

        async with self.origin(echo) as port:
            target = Destination("127.0.0.1", port)
            grant = EndpointGrant(target, None, frozenset({_LOCAL}), by="preapproved")

            async def approve(destination):
                return EndpointGrant(destination, None, by="user", scope="once")

            async def tunnel(proxy):
                reader, writer = await asyncio.open_connection(*proxy)
                await self.send(writer, target.host, port, connect=True)
                self.assertIn(b"200 Connection Established", await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2))
                return reader, writer

            ask = AsyncMock(side_effect=approve)
            # An MCP route has no deadline and lives as long as its server.
            async with self.broker.invocation("mcp:fixture", deadline=None, grants=[grant],
                                              approve=ask, require_human=lambda: True) as proxy:
                reader, writer = await tunnel(proxy)
                writer.write(b"first")
                self.assertEqual(await asyncio.wait_for(reader.read(100), 2), b"first")
                await self.broker.close_connections()
                try:
                    writer.write(b"second")
                    self.assertEqual(await asyncio.wait_for(reader.read(100), 2), b"")
                except ConnectionError:
                    pass
                writer.close()
                # The listener still accepts, and the next connection asks again.
                _, writer = await tunnel(proxy)
            writer.close()
            self.assertEqual(ask.await_count, 2)
        self.assertEqual(received, [b"first"])
        # Closing an allowed tunnel ends it without a second record.
        self.assertEqual([event.outcome for event in self.events], ["allowed", "allowed"])

    async def test_private_resolution_requires_explicit_address_grant(self):
        accessed = asyncio.Event()

        async def serve(reader, writer):
            accessed.set()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")

        async with self.origin(serve) as port:
            target = Destination("packages.test", port)
            normal = EndpointGrant(target, self.deadline())
            async with self.broker.invocation("first", deadline=self.deadline(), grants=[normal]) as proxy:
                response = await self.http_request(proxy, target.host, port)
                self.assertIn(b"403 Forbidden", response)
                self.assertFalse(accessed.is_set())
            async with self.broker.invocation("second", deadline=self.deadline(), grants=[self.grant(target)]) as proxy:
                self.assertIn(b"200 OK", await self.http_request(proxy, target.host, port))
                self.assertTrue(accessed.is_set())

    async def test_pending_approval_grants_only_the_current_scope(self):
        arrived = asyncio.Event()
        allow = asyncio.Event()
        requests = []

        async def approve(destination):
            arrived.set()
            await allow.wait()
            return self.grant(destination)

        async def serve(reader, writer):
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")

        async with self.origin(serve) as port:
            target = Destination("packages.test", port)
            async with self.broker.invocation("first", deadline=self.deadline(), approve=approve) as first:
                async with self.broker.invocation("second", deadline=self.deadline()) as second:
                    async with self.client(first) as (reader, writer):
                        await self.send(writer, target.host, port)
                        await asyncio.wait_for(arrived.wait(), 2)
                        self.resolve.assert_not_called()
                        self.assertFalse(requests)
                        self.assertIn(b"403 Forbidden", await self.http_request(second, target.host, port))
                        allow.set()
                        self.assertIn(b"200 OK", await self.response(reader))
                    self.assertIn(b"200 OK", await self.http_request(first, target.host, port))
                    self.assertIn(b"403 Forbidden", await self.http_request(second, target.host, port))
        self.assertEqual(len(requests), 2)

    async def test_parallel_clients_share_one_approval_and_one_refusal(self):
        for approved in (True, False):
            with self.subTest(approved=approved):
                entered = asyncio.Event()
                requests = 0
                original = _Invocation.wait_for_approval

                async def arrival(invocation, destination, client):
                    nonlocal requests
                    requests += 1
                    if requests == 4:
                        entered.set()
                    return await original(invocation, destination, client)

                async def choose(destination):
                    await asyncio.wait_for(entered.wait(), 1)
                    return self.grant(destination) if approved else None

                async def serve(reader, writer):
                    await reader.readuntil(b"\r\n\r\n")
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")

                approval = AsyncMock(side_effect=choose)
                with patch.object(_Invocation, "wait_for_approval", arrival):
                    async with self.origin(serve) as port:
                        async with self.broker.invocation("scope", deadline=self.deadline(), approve=approval) as proxy:
                            replies = await asyncio.gather(*(self.http_request(proxy, "packages.test", port) for _ in range(4)))
                            expected = b"200 OK" if approved else b"403 Forbidden"
                            self.assertTrue(all(expected in reply for reply in replies), replies)
                            if not approved:
                                self.assertIn(expected, await self.http_request(proxy, "packages.test", port))
                approval.assert_awaited_once()

    async def test_failed_dial_retains_the_approved_destination(self):
        destination = Destination("packages.test", 443)
        approve = AsyncMock(return_value=self.grant(destination))
        with patch("wippen.safety.outbound_broker._dial", side_effect=OSError):
            async with self.broker.invocation("scope", deadline=self.deadline(), approve=approve) as proxy:
                for _ in range(2):
                    self.assertIn(b"502 Bad Gateway", await self.http_request(proxy, destination.host, destination.port))
        approve.assert_awaited_once_with(destination)
        self.assertEqual([event.outcome for event in self.events], ["upstream_failed"] * 2)

    async def test_failure_after_an_allowed_connection_adds_no_record(self):
        async def hold(reader, writer):
            await reader.read()

        async with self.origin(hold) as port:
            target = Destination("127.0.0.1", port)
            # A reset after the tunnel is established only ends that relay.
            with patch("wippen.safety.outbound_broker._tunnel", AsyncMock(side_effect=ConnectionResetError)):
                async with self.broker.invocation("scope", deadline=self.deadline(), grants=[self.grant(target)]) as proxy:
                    async with self.client(proxy) as (reader, writer):
                        await self.send(writer, target.host, port, connect=True)
                        self.assertIn(b"200 Connection Established", await self.response(reader))
        self.assertEqual([event.outcome for event in self.events], ["allowed"])

    async def test_ending_a_call_ends_its_once_answers_and_their_relays(self):
        async def echo(reader, writer):
            while data := await reader.read(100):
                writer.write(data)
                await writer.drain()

        async def approve(destination):
            if destination.host == "refused.test":
                return None
            return EndpointGrant(destination, None, frozenset({_LOCAL}), by="user", scope="once")

        async def tunnel(proxy, host, port):
            reader, writer = await asyncio.open_connection(*proxy)
            await self.send(writer, host, port, connect=True)
            self.assertIn(b"200 Connection Established", await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2))
            return reader, writer

        async def echoed(reader, writer, data):
            writer.write(data)
            await writer.drain()
            try:
                return await asyncio.wait_for(reader.read(100), 2)
            except ConnectionError:
                return b""

        ask = AsyncMock(side_effect=approve)
        async with self.origin(echo) as port:
            preapproved = EndpointGrant(Destination("127.0.0.1", port), None, frozenset({_LOCAL}), by="preapproved")
            # An MCP route lives as long as its server and serves many calls.
            async with self.broker.invocation("mcp:fixture", deadline=None, grants=[preapproved],
                                              approve=ask) as proxy:
                kept = await tunnel(proxy, "127.0.0.1", port)
                once = await tunnel(proxy, "packages.test", port)
                for _ in range(2):
                    self.assertIn(b"403 Forbidden", await self.http_request(proxy, "refused.test", port))
                self.assertEqual(ask.await_count, 2)  # A refusal holds for the rest of the call.
                await self.broker.end_call()
                self.assertEqual(await echoed(*kept, b"kept"), b"kept")
                self.assertEqual(await echoed(*once, b"once"), b"")
                # The next call asks again about both destinations.
                again = await tunnel(proxy, "packages.test", port)
                self.assertIn(b"403 Forbidden", await self.http_request(proxy, "refused.test", port))
                self.assertEqual(ask.await_count, 4)
                for _, writer in (kept, once, again):
                    writer.close()
        self.assertEqual([(event.destination.host, event.outcome) for event in self.events], [
            ("127.0.0.1", "allowed"), ("packages.test", "allowed"), ("refused.test", "refused"),
            ("refused.test", "refused"), ("packages.test", "allowed"), ("refused.test", "refused"),
        ])

    async def test_ambiguous_numeric_hosts_never_reach_the_prompt(self):
        approve = AsyncMock(return_value=None)
        async with self.broker.invocation("scope", deadline=self.deadline(), approve=approve) as proxy:
            for host in ("127.1", "2130706433", "0x7f.1", "0x7f000001"):
                self.assertIn(b"403 Forbidden", await self.http_request(proxy, host, 80))
        approve.assert_not_called()
        self.resolve.assert_not_called()
        self.assertEqual([event.outcome for event in self.events], ["address_denied"] * 4)

    async def test_refusal_does_not_resolve_or_dial(self):
        approve = AsyncMock(return_value=None)
        async with self.broker.invocation("scope", deadline=self.deadline(), approve=approve) as proxy:
            response = await self.http_request(proxy, "packages.test", 80)
            self.assertIn(b"403 Forbidden", response)
        approve.assert_awaited_once_with(Destination("packages.test", 80))
        self.resolve.assert_not_called()
        self.assertEqual(self.events[0].outcome, "refused")

    async def test_disconnect_discards_late_approval(self):
        pending, cancelled, release, completed = (asyncio.Event() for _ in range(4))
        calls = 0

        async def approve(destination):
            nonlocal calls
            calls += 1
            if calls > 1:
                return None
            pending.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
                completed.set()
                return self.grant(destination)

        async with self.broker.invocation("scope", deadline=self.deadline(), approve=approve) as proxy:
            try:
                async with self.client(proxy) as (_, writer):
                    await self.send(writer, "packages.test", 80)
                    await asyncio.wait_for(pending.wait(), 2)
                await asyncio.wait_for(cancelled.wait(), 2)
                release.set()
                await asyncio.wait_for(completed.wait(), 2)
                self.assertIn(b"403 Forbidden", await self.http_request(proxy, "packages.test", 80))
            finally:
                release.set()
        self.assertEqual(calls, 2)
        self.resolve.assert_not_called()

    async def test_pending_expiry_and_invocation_cancellation_close_the_client(self):
        for expired in (True, False):
            with self.subTest(expired=expired):
                pending = asyncio.Event()
                cancelled = asyncio.Event()

                async def approve(_destination):
                    pending.set()
                    try:
                        await asyncio.Future()
                    finally:
                        cancelled.set()

                deadline = self.deadline(0.25 if expired else 5)
                async with self.broker.invocation("scope", deadline=deadline, approve=approve) as proxy:
                    reader, writer = await asyncio.open_connection(*proxy)
                    try:
                        await self.send(writer, "packages.test", 80)
                        await asyncio.wait_for(pending.wait(), 2)
                        if expired:
                            self.assertIn(b"408 Request Timeout", await self.response(reader))
                    except BaseException:
                        writer.close()
                        raise
                self.assertEqual(await self.response(reader), b"")
                writer.close()
                await writer.wait_closed()
                await asyncio.wait_for(cancelled.wait(), 2)
        self.resolve.assert_not_called()
        self.assertEqual([event.outcome for event in self.events], ["expired", "cancelled"])

    async def test_connect_transfers_opaque_bytes_and_stops_at_grant_expiry(self):
        async def serve(reader, writer):
            writer.write(await reader.readexactly(4))
            await writer.drain()
            await reader.read()

        async with self.origin(serve) as port:
            target = Destination("packages.test", port)
            async with self.broker.invocation(
                "scope", deadline=self.deadline(), grants=[self.grant(target, seconds=1)],
            ) as proxy:
                async with self.client(proxy) as (reader, writer):
                    await self.send(writer, target.host, port, connect=True)
                    self.assertIn(b"200 Connection Established", await reader.readuntil(b"\r\n\r\n"))
                    writer.write(b"test")
                    await writer.drain()
                    self.assertEqual(await reader.readexactly(4), b"test")
                    self.assertEqual(await self.response(reader), b"")
        self.assertEqual([event.outcome for event in self.events], ["allowed", "expired"])

    async def test_audit_excludes_credentials_paths_and_bodies(self):
        requests = []

        async def serve(reader, writer):
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            requests.append(await reader.readexactly(12))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")

        async with self.origin(serve) as port:
            target = Destination("packages.test", port)
            async with self.broker.invocation("scope", deadline=self.deadline(), grants=[self.grant(target)]) as proxy:
                async with self.client(proxy) as (reader, writer):
                    writer.write((f"POST http://{target.host}:{port}/private-path HTTP/1.1\r\n"
                                  f"Host: {target.host}:{port}\r\nAuthorization: destination-key\r\n"
                                  "Proxy-Authorization: proxy-key\r\nConnection: keep-alive, X-Hop\r\n"
                                  "X-Hop: hop-value\r\nContent-Length: 12\r\n\r\nsynthetic-db").encode())
                    await writer.drain()
                    self.assertIn(b"200 OK", await self.response(reader))
        self.assertIn(b"authorization: destination-key", requests[0])
        self.assertNotIn(b"proxy-key", requests[0])
        self.assertNotIn(b"hop-value", requests[0])
        self.assertEqual(requests[1], b"synthetic-db")
        self.assertEqual(len(self.events), 1)
        for text in ("destination-key", "proxy-key", "synthetic-db", "private-path"):
            self.assertNotIn(text, repr(self.events))
