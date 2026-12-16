"""Lampes éteintes à la connexion tant que rien n'est demandé (`off_by_default`), contre le firmware simulé."""
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fake_mesh import FakeBle, FakeLamp  # noqa: E402
from test_mesh_client import make_state, run  # noqa: E402

from klixa_mesh_light import lq_protocol as lq  # noqa: E402
from klixa_mesh_light import store  # noqa: E402
from klixa_mesh_light.lamps import LampController, keep_connected  # noqa: E402

RED = {"on": True, "color": "#FF0000", "brightness": 50}
BLUE = {"on": True, "color": "#0000FF", "brightness": 50}
RED_FRAME, BLUE_FRAME, OFF_FRAME = lq.encode_hsi(0, 100, 50), lq.encode_hsi(240, 100, 50), lq.encode_lum_off()


class GatedBle(FakeBle):
    """Lampe injoignable (débranchée) tant que `reachable` est faux."""

    reachable = True

    async def open_proxy_connection(self, candidate, on_data):
        if not self.reachable:
            raise RuntimeError("lampe éteinte")
        self.conn = await super().open_proxy_connection(candidate, on_data)
        return self.conn


class OffByDefaultTests(unittest.TestCase):
    def setUp(self):
        self.lamp = FakeLamp()
        self.uuid = self.lamp.device_uuid.hex()

    def make(self, off_by_default=True):
        state = make_state(self.lamp)
        self.ble = GatedBle([self.lamp], lambda: state)
        self.controller = LampController(mesh_state_json=store.serialize_mesh_state(state), ble=self.ble,
                                         off_by_default=off_by_default)
        return self.controller

    def play(self, scenario):
        """Joue `scenario` avec le maintien de connexion actif."""
        async def wrapped():
            keeper = asyncio.ensure_future(keep_connected(self.controller, interval_s=0.01, max_backoff_s=0.02))
            try:
                return await scenario()
            finally:
                keeper.cancel()
                await asyncio.gather(keeper, return_exceptions=True)
                await self.controller.stop()
        return run(wrapped())

    async def settle(self):
        await asyncio.sleep(0.2)

    async def replug(self):
        self.ble.conn.connected = False
        await self.settle()

    def test_the_lamp_is_turned_off_once_at_connection(self):
        self.make()
        self.play(self.settle)
        self.assertEqual(self.lamp.received_lq, [OFF_FRAME])

    def test_a_color_asked_before_the_connection_is_applied_instead_of_off(self):
        self.make()

        async def scenario():
            self.ble.reachable = False
            for wanted in (BLUE, RED):
                with self.assertRaises(Exception):
                    await self.controller.set_state(self.uuid, wanted)
            state = await self.controller.get_state(self.uuid)
            self.ble.reachable = True
            await self.settle()
            return state

        self.assertEqual(self.play(scenario), RED)
        self.assertEqual(self.lamp.received_lq, [RED_FRAME])  # la dernière demande, sans extinction ni rejeu

    def test_a_command_queued_during_the_connection_is_not_overridden(self):
        self.make()

        async def scenario():
            await asyncio.sleep(0)  # le maintien de connexion démarre le premier
            await self.controller.set_state(self.uuid, RED)
            await self.settle()

        self.play(scenario)
        self.assertEqual(self.lamp.received_lq, [RED_FRAME])

    def test_a_command_after_the_initial_off_is_applied(self):
        self.make()

        async def scenario():
            await self.settle()
            await self.controller.set_state(self.uuid, RED)
            await self.settle()

        self.play(scenario)
        self.assertEqual(self.lamp.received_lq, [OFF_FRAME, RED_FRAME])

    def test_a_lamp_that_comes_back_gets_its_last_wanted_state(self):
        self.make()

        async def scenario():
            await self.settle()
            await self.replug()
            await self.controller.set_state(self.uuid, RED)
            await self.replug()
            await self.controller.set_state(self.uuid, {"on": False})
            await self.replug()

        self.play(scenario)
        self.assertEqual(self.lamp.received_lq, [OFF_FRAME, OFF_FRAME, RED_FRAME, RED_FRAME, OFF_FRAME, OFF_FRAME])

    def test_a_missed_temporary_effect_is_not_replayed(self):
        self.make()

        async def scenario():
            self.ble.reachable = False
            before = await self.controller.get_state(self.uuid)  # le compagnon lit l'état puis pose l'alerte
            with self.assertRaises(Exception):
                await self.controller.set_state(self.uuid, RED)
            self.ble.reachable = True
            await self.settle()
            return before

        self.assertEqual(self.play(scenario), {"on": False})
        self.assertEqual(self.lamp.received_lq, [OFF_FRAME])

    def test_a_missed_restoration_is_caught_up_at_reconnection(self):
        self.make()

        async def scenario():
            await self.controller.set_state(self.uuid, BLUE)
            before = await self.controller.get_state(self.uuid)
            await self.controller.set_state(self.uuid, RED)
            self.ble.reachable = False
            self.ble.conn.connected = False
            with self.assertRaises(Exception):
                await self.controller.set_state(self.uuid, before)
            self.ble.reachable = True
            await self.settle()

        self.play(scenario)
        self.assertEqual(self.lamp.received_lq, [BLUE_FRAME, RED_FRAME, BLUE_FRAME])

    def test_one_shot_commands_never_turn_a_lamp_off(self):
        self.make(off_by_default=False)
        self.play(self.settle)
        self.assertEqual(self.lamp.received_lq, [])


if __name__ == "__main__":
    unittest.main()
