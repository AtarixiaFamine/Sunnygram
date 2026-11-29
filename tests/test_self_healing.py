"""A home connection that dies is rebuilt by the invoker, not by the next call.

The connection ends itself when a ping goes unanswered, or when its socket
breaks, and from then on it refuses everything. Rebuilding it used to happen only
when a call needed it. A program that mostly listens makes no calls, so it sat
deaf until the idle watchdog in the update layer fired a quarter of an hour
later. These tests pin the other behaviour: the invoker notices at once, rebuilds,
and says something on the new session so the server starts sending to it.
"""

from __future__ import annotations

import asyncio

import pytest

from mtproto_server import NEAREST, a_call
from sunnygram.errors import SunnygramError
from sunnygram.raw import functions, types
from test_connection import live as live_connection
from test_invoker import Network, _until, live, seeded, server_for

STATE = types.updates.State(pts=10, qts=0, date=1, seq=1, unread_count=0)


def logged_in():
    """A seeded storage whose session has been through a login."""
    storage = seeded()
    storage._state.user_id = 777000  # noqa: SLF001 - a test building a fixture
    return storage


async def _settle(network: Network, wires: int, quiet: float = 0.15) -> None:
    """Wait for the expected number of connections, then prove no more come."""
    await _until(lambda: len(network.wires) == wires)
    await asyncio.sleep(quiet)
    assert len(network.wires) == wires, "more connections were built than needed"


class TestConnectionWaitDown:
    async def test_it_returns_when_the_socket_breaks(self):
        async with live_connection() as (connection, server):
            waiter = asyncio.create_task(connection.wait_down())
            await asyncio.sleep(0.01)
            assert not waiter.done(), "it returned while the connection was up"
            server.wire.break_it()
            await asyncio.wait_for(waiter, 5)
            assert not connection.running

    async def test_it_returns_when_a_ping_goes_unanswered(self):
        async with live_connection(ping_interval=0.01, pong_timeout=0.1) as (
            connection,
            _server,
        ):
            await asyncio.wait_for(connection.wait_down(), 5)
            assert not connection.running

    async def test_it_returns_when_the_connection_is_closed(self):
        async with live_connection() as (connection, _server):
            waiter = asyncio.create_task(connection.wait_down())
            await asyncio.sleep(0.01)
            await connection.close()
            await asyncio.wait_for(waiter, 5)

    async def test_a_close_that_is_cancelled_still_closes_the_socket(self):
        # The invoker closes connections from a task that can be cancelled. A
        # close that stops halfway used to leave the transport open with
        # nothing holding a reference to it.
        async with live_connection() as (connection, server):
            closer = asyncio.create_task(connection.close())
            await asyncio.sleep(0)
            closer.cancel()
            await asyncio.gather(closer, return_exceptions=True)
            assert server.wire.closed
            assert not connection.running

    async def test_it_returns_at_once_for_a_connection_already_down(self):
        async with live_connection() as (connection, server):
            server.wire.break_it()
            await _until(lambda: not connection.running)
            await asyncio.wait_for(connection.wait_down(), 1)


class TestRebuildingOnItsOwn:
    async def test_a_dead_connection_is_rebuilt_with_no_call_in_flight(self):
        async with live() as (invoker, network):
            network.latest.break_it()
            await _settle(network, 2)
            assert invoker.connection is not None and invoker.connection.running

    async def test_it_keeps_rebuilding_each_time_it_dies(self):
        async with live() as (invoker, network):
            for expected in (2, 3, 4):
                network.latest.break_it()
                await _settle(network, expected)
                assert invoker.connection is not None and invoker.connection.running

    async def test_the_new_session_is_told_to_speak_so_updates_flow(self):
        # A session the server has never heard from gets no updates. Saying
        # something is what makes it send new_session_created.
        async with live(logged_in()) as (invoker, network):
            network.latest.break_it()
            await _until(lambda: len(network.wires) == 2)
            server = server_for(invoker, network)
            request = await asyncio.wait_for(server.take(), 5)
            assert isinstance(request.query, functions.updates.GetState)
            await server.answer(request.msg_id, STATE)

    async def test_a_session_that_never_logged_in_is_not_poked(self):
        async with live() as (invoker, network):
            network.latest.break_it()
            await _settle(network, 2)
            server = server_for(invoker, network)
            await asyncio.sleep(0.05)
            assert not server.wire.to_server.qsize(), "an anonymous session spoke"

    async def test_it_retries_while_the_network_is_down(self):
        async with live(logged_in()) as (invoker, network):
            network.refuse = 3
            network.latest.break_it()
            await _until(lambda: len(network.wires) == 2, timeout=10)
            assert network.refuse == 0
            assert invoker.connection is not None and invoker.connection.running

    async def test_the_poke_failing_does_not_stop_the_supervisor(self):
        async with live(logged_in()) as (invoker, network):
            network.latest.break_it()
            await _until(lambda: len(network.wires) == 2)
            server = server_for(invoker, network)
            request = await asyncio.wait_for(server.take(), 5)
            await server.refuse(request.msg_id, 400, "SOMETHING_ELSE")
            # Still watching: kill it again and it comes back.
            await asyncio.sleep(0.05)
            network.latest.break_it()
            await _settle(network, 3)


class TestNoDoubleBuilds:
    async def test_a_call_and_the_supervisor_build_one_connection_between_them(self):
        async with live() as (invoker, network):
            call = asyncio.create_task(invoker.invoke(a_call()))
            first = server_for(invoker, network)
            await asyncio.wait_for(first.take(), 5)
            first.wire.break_it()
            await _settle(network, 2)
            second = server_for(invoker, network)
            again = await asyncio.wait_for(second.take(), 5)
            await second.answer(again.msg_id, NEAREST)
            assert (await asyncio.wait_for(call, 5)).country == "IT"
            assert not network.latest.closed, "the live connection was torn down"

    async def test_many_callers_noticing_the_same_break_build_one_connection(self):
        async with live() as (invoker, network):
            invoker.connection._die(RuntimeError("gone"))  # noqa: SLF001
            callers = [asyncio.create_task(invoker._live()) for _ in range(8)]  # noqa: SLF001
            found = await asyncio.wait_for(asyncio.gather(*callers), 5)
            await _settle(network, 2)
            assert len({id(each) for each in found}) == 1
            assert found[0].running and not network.latest.closed

    async def test_a_late_failure_does_not_take_down_its_replacement(self):
        # A call that failed on the old connection reports it after the
        # supervisor has already built a new one. It must put down the old
        # connection and leave the new one alone.
        async with live() as (invoker, network):
            old = invoker.connection
            network.latest.break_it()
            await _settle(network, 2)
            new = invoker.connection
            assert new is not old
            await invoker._forget(old, invoker.state.dc_id)  # noqa: SLF001
            assert invoker.connection is new and new.running
            assert not network.latest.closed

    async def test_forgetting_the_current_connection_puts_it_down_and_heals(self):
        async with live() as (invoker, network):
            current = invoker.connection
            await invoker._forget(current, invoker.state.dc_id)  # noqa: SLF001
            assert network.wires[0][1].closed
            await _settle(network, 2)
            assert invoker.connection is not current
            assert invoker.connection is not None and invoker.connection.running

    async def test_migrating_does_not_cause_a_second_rebuild(self):
        storage = seeded(keys={2: bytes(range(256)), 4: bytes(range(256))})
        async with live(storage) as (invoker, network):
            await invoker.migrate(4)
            await _settle(network, 2)
            assert network.datacenters == [2, 4]


class TestShuttingDown:
    async def test_closing_stops_the_supervisor(self):
        async with live() as (invoker, network):
            supervisor = invoker._supervisor  # noqa: SLF001
            assert supervisor is not None and not supervisor.done()
        assert supervisor.done()
        assert invoker._supervisor is None  # noqa: SLF001
        count = len(network.wires)
        await asyncio.sleep(0.05)
        assert len(network.wires) == count

    async def test_closing_does_not_hang_on_a_supervisor_that_swallowed_the_cancel(
        self,
    ):
        # Before Python 3.12 a wait_for finishing at the moment its task was
        # cancelled could swallow the cancellation, and the task carried on. The
        # supervisor has to be able to find its own way out of that, which means
        # the connection it waits on is closed before it is waited for.
        async with live() as (invoker, _network):
            real = invoker._supervisor  # noqa: SLF001
            assert real is not None
            real.cancel()
            await asyncio.gather(real, return_exceptions=True)

            async def stubborn() -> None:
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    pass  # swallowed, once
                connection = invoker.connection
                if connection is not None:
                    await connection.wait_down()

            invoker._supervisor = asyncio.create_task(stubborn())  # noqa: SLF001
            await asyncio.sleep(0.01)
            await asyncio.wait_for(invoker.close(), 3)

    async def test_nothing_is_rebuilt_after_closing(self):
        async with live() as (invoker, network):
            pass
        with pytest.raises(SunnygramError, match="closed"):
            await invoker._revive()  # noqa: SLF001
        assert len(network.wires) == 1

    async def test_a_break_while_closing_does_not_resurrect_the_connection(self):
        async with live() as (invoker, network):
            network.latest.break_it()
            await asyncio.sleep(0)
        await asyncio.sleep(0.1)
        assert invoker.connection is None
        assert all(wire.closed for _where, wire in network.wires)
