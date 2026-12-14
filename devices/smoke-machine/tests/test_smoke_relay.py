import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from smoke_relay import MAX_PULSE_MS_LIMIT, SmokeRelay, validate_limits  # noqa: E402


class FakeRelay:
    def __init__(self):
        self.events = []

    def on(self):
        self.events.append("on")

    def off(self):
        self.events.append("off")


class FakeClock:
    """Horloge monotone simulée : `sleep` l'avance, `advance` simule l'attente entre deux commandes."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def advance(self, ms):
        self.now += ms / 1000.0


class SmokeRelayTest(unittest.TestCase):
    def make(self, **kwargs):
        relay = FakeRelay()
        clock = FakeClock()
        kwargs.setdefault("log", lambda _message: None)
        smoke = SmokeRelay(relay, sleeper=clock.sleep, clock=clock, **kwargs)
        return smoke, relay, clock.sleeps, clock

    def test_duree_plafonnee_et_defaut_si_absente_ou_illisible(self):
        smoke, _, _, _ = self.make(min_ms=50, max_ms=1500, default_ms=300)
        self.assertEqual(smoke.resolve_ms(50), 50)
        self.assertEqual(smoke.resolve_ms(99999), 1500)
        self.assertEqual(smoke.resolve_ms("700"), 700)
        for value in (None, "", "n'importe quoi", float("nan"), float("inf")):
            with self.subTest(value=value):
                self.assertEqual(smoke.resolve_ms(value), 300)

    def test_une_duree_trop_courte_est_refusee_sans_toucher_au_relais(self):
        lines = []
        smoke, relay, _, _ = self.make(min_ms=50, log=lines.append)
        for value in (0, 1, -5, 49, "0"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "minimum 50 ms"):
                smoke.trigger({"durationMs": value}, {})
        self.assertEqual(relay.events, [])
        self.assertEqual(lines, [])
        # Un refus ne consomme ni repos ni budget.
        self.assertEqual(smoke.trigger({"durationMs": 300}, {}), {"durationMs": 300})

    def test_chaque_impulsion_est_journalisee_les_refus_de_cadence_non(self):
        lines = []
        smoke, _, _, _ = self.make(log=lines.append)
        smoke.trigger({"durationMs": 99999}, {})
        with self.assertRaises(RuntimeError):
            smoke.trigger({"durationMs": 300}, {})
        self.assertEqual(lines, ["Impulsion : 1500 ms (durée demandée : 99999)"])

    def test_impulsion_ferme_puis_ouvre_le_relais(self):
        smoke, relay, sleeps, _ = self.make()
        result = smoke.trigger({"durationMs": 400}, {})
        self.assertEqual(result, {"durationMs": 400})
        self.assertEqual(relay.events, ["on", "off"])
        self.assertEqual(sleeps, [0.4])

    def test_sans_parametre_la_duree_par_defaut_s_applique(self):
        smoke, _, sleeps, clock = self.make(default_ms=300)
        self.assertEqual(smoke.trigger({}, {}), {"durationMs": 300})
        clock.advance(2000)
        self.assertEqual(smoke.trigger(None, {}), {"durationMs": 300})
        self.assertEqual(sleeps, [0.3, 0.3])

    def test_le_relais_retombe_meme_si_l_impulsion_echoue(self):
        relay = FakeRelay()

        def broken_sleep(_seconds):
            raise OSError("interrompu")

        clock = FakeClock()
        smoke = SmokeRelay(relay, sleeper=broken_sleep, clock=clock)
        with self.assertRaises(OSError):
            smoke.trigger({"durationMs": 100}, {})
        self.assertEqual(relay.events, ["on", "off"])
        # et le verrou est libéré : l'impulsion suivante n'est pas bloquée (après le repos)
        clock.advance(2000)
        smoke._sleep = lambda _seconds: None
        self.assertEqual(smoke.trigger({"durationMs": 100}, {}), {"durationMs": 100})

    def test_une_impulsion_pendant_une_autre_est_refusee(self):
        relay = FakeRelay()
        started = threading.Event()
        release = threading.Event()

        def slow_sleep(_seconds):
            started.set()
            release.wait(timeout=2)

        smoke = SmokeRelay(relay, sleeper=slow_sleep)
        first = threading.Thread(target=smoke.trigger, args=({"durationMs": 500}, {}))
        first.start()
        self.assertTrue(started.wait(timeout=2))

        with self.assertRaisesRegex(RuntimeError, "déjà en cours"):
            smoke.trigger({"durationMs": 500}, {})

        release.set()
        first.join(timeout=2)
        # La deuxième tentative refusée n'a jamais touché au relais.
        self.assertEqual(relay.events, ["on", "off"])

    def test_un_declenchement_pendant_le_repos_est_refuse_sans_toucher_au_relais(self):
        smoke, relay, _, clock = self.make(cooldown_ms=2000)
        smoke.trigger({"durationMs": 300}, {})
        clock.advance(1500)
        with self.assertRaisesRegex(RuntimeError, "Refroidissement en cours : réessayer dans 501 ms"):
            smoke.trigger({"durationMs": 300}, {})
        self.assertEqual(relay.events, ["on", "off"])
        clock.advance(500)
        self.assertEqual(smoke.trigger({"durationMs": 300}, {}), {"durationMs": 300})

    def test_une_rafale_ne_depasse_pas_le_budget_par_minute(self):
        # Rafale de follows : une commande toutes les 2 s, impulsions max (1500 ms).
        smoke, relay, sleeps, clock = self.make(cooldown_ms=0, max_on_ms_per_minute=6000)
        accepted = 0
        start = clock.now
        for index in range(60):
            clock.now = start + 2 * index
            try:
                smoke.trigger({"durationMs": 1500}, {})
                accepted += 1
            except RuntimeError as error:
                self.assertIn("Budget de fumée atteint", str(error))
        # 60 commandes sur ~2 min : au plus 4 impulsions de 1,5 s par fenêtre de 60 s.
        self.assertLessEqual(sum(sleeps), 12.0 + 1e-9)
        self.assertEqual(accepted, 8)
        self.assertEqual(relay.events.count("on"), accepted)

    def test_le_budget_se_libere_apres_la_fenetre_glissante(self):
        smoke, _, _, clock = self.make(cooldown_ms=0, max_on_ms_per_minute=3000)
        smoke.trigger({"durationMs": 1500}, {})
        smoke.trigger({"durationMs": 1500}, {})
        with self.assertRaisesRegex(RuntimeError, "Budget de fumée atteint"):
            smoke.trigger({"durationMs": 100}, {})
        clock.advance(60000)
        self.assertEqual(smoke.trigger({"durationMs": 1500}, {}), {"durationMs": 1500})

    def test_une_impulsion_interrompue_consomme_son_budget_et_declenche_le_repos(self):
        relay = FakeRelay()
        clock = FakeClock()

        def broken_sleep(_seconds):
            raise OSError("interrompu")

        smoke = SmokeRelay(relay, sleeper=broken_sleep, clock=clock, cooldown_ms=2000)
        with self.assertRaises(OSError):
            smoke.trigger({"durationMs": 100}, {})
        with self.assertRaisesRegex(RuntimeError, "Refroidissement"):
            smoke.trigger({"durationMs": 100}, {})

    def test_une_configuration_dangereuse_est_refusee(self):
        validate_limits(50, 1500, 300, 2000, 6000)
        cases = [
            (50, MAX_PULSE_MS_LIMIT + 1, 300, 2000, 30000),  # impulsion au-delà du délai du compagnon
            (2000, 1500, 1500, 2000, 6000),  # min > max
            (0, 1500, 300, 2000, 6000),  # min nul
            (50, 1500, 2000, 2000, 6000),  # défaut hors bornes
            (50, 1500, 300, -1, 6000),  # repos négatif
            (50, 1500, 300, 2000, 1000),  # budget plus petit qu'une impulsion max
            (50, 1500, 300, 2000, 30001),  # budget au-delà de 50 % du temps
        ]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(ValueError):
                validate_limits(*args)
        with self.assertRaises(ValueError):
            SmokeRelay(FakeRelay(), max_ms=600000)


if __name__ == "__main__":
    unittest.main()
