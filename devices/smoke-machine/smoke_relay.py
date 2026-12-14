#!/usr/bin/env python3
"""Machine à fumée — un relais électronique piloté par Klixa via le compagnon.

Le Raspberry Pi ferme un relais (GPIO) pendant une durée BORNÉE : l'impulsion fait partir la machine
à fumée. Klixa la déclenche depuis la console, une automatisation (follow, raid, récompense…) ou une
commande de chat. Le script se connecte AU compagnon (WebSocket sortant, aucun port à ouvrir sur le Pi).

Variables d'environnement (voir .env.example) :
  COMPANION_URL   ws://<ip-du-compagnon>:8786/devices/ws
  DEVICE_TOKEN    token généré dans l'app Klixa Companion (page « Appareils LAN »)
  DEVICE_ID       DOIT correspondre à l'identifiant choisi à la génération du token
  DEVICE_NAME     nom affiché côté Klixa (optionnel)
  SMOKE_GPIO_PIN  broche BCM du relais (défaut 17)
  SMOKE_MIN_MS, SMOKE_MAX_MS, SMOKE_DEFAULT_MS   bornes de la durée d'impulsion (max ≤ 4000 ms)
  SMOKE_COOLDOWN_MS            repos minimal entre deux impulsions (défaut 2000 ms)
  SMOKE_MAX_ON_MS_PER_MINUTE   temps de relais fermé autorisé sur 60 s glissantes (défaut 6000, ≤ 30000)

Garde-fous : la durée est toujours bornée (trop courte, elle est refusée), une seule impulsion à la fois (une commande reçue pendant
une impulsion échoue clairement), un repos minimal et un budget par minute limitent la cadence, et le
relais retombe à « off » dans un `finally`. Ces limites vivent ICI, seul point qui commande le matériel :
ni Klixa ni le compagnon ne limitent la fréquence des déclenchements (une rafale de follows, un raid,
un clic répété dans la console).
"""
import os
import threading
from collections import deque
from time import monotonic, sleep

ELEMENT_ID = "relay"
ACTION = "trigger"

# Plafond dur d'une impulsion : sous le délai de commande par défaut du compagnon (5 s), sinon il
# déclare un échec alors que l'impulsion a bien lieu, et un nouvel essai en relance une.
MAX_PULSE_MS_LIMIT = 4000
# Plafond dur du budget : le relais ne peut jamais être fermé plus de la moitié du temps.
MAX_ON_MS_PER_MINUTE_LIMIT = 30000
BUDGET_WINDOW_MS = 60000


def validate_limits(min_ms, max_ms, default_ms, cooldown_ms, max_on_ms_per_minute):
    """Refuse au démarrage une configuration incohérente ou dangereuse (message explicite)."""
    if not 1 <= min_ms <= max_ms:
        raise ValueError(f"SMOKE_MIN_MS ({min_ms}) doit être ≥ 1 et ≤ SMOKE_MAX_MS ({max_ms})")
    if max_ms > MAX_PULSE_MS_LIMIT:
        raise ValueError(f"SMOKE_MAX_MS ({max_ms}) dépasse le plafond de {MAX_PULSE_MS_LIMIT} ms")
    if not min_ms <= default_ms <= max_ms:
        raise ValueError(f"SMOKE_DEFAULT_MS ({default_ms}) doit être entre {min_ms} et {max_ms}")
    if cooldown_ms < 0:
        raise ValueError(f"SMOKE_COOLDOWN_MS ({cooldown_ms}) ne peut pas être négatif")
    if not max_ms <= max_on_ms_per_minute <= MAX_ON_MS_PER_MINUTE_LIMIT:
        raise ValueError(
            f"SMOKE_MAX_ON_MS_PER_MINUTE ({max_on_ms_per_minute}) doit être entre SMOKE_MAX_MS ({max_ms})"
            f" et {MAX_ON_MS_PER_MINUTE_LIMIT}"
        )


def log_line(message):
    # flush : journalctl affiche la ligne au moment de l'impulsion, pas à la vidange du tampon.
    print(f"[relais] {message}", flush=True)


class SmokeRelay:
    """Logique de l'impulsion, indépendante du matériel (`relay` = tout objet avec on()/off())."""

    def __init__(self, relay, min_ms=50, max_ms=1500, default_ms=300, cooldown_ms=2000,
                 max_on_ms_per_minute=6000, sleeper=sleep, clock=monotonic, log=log_line):
        validate_limits(min_ms, max_ms, default_ms, cooldown_ms, max_on_ms_per_minute)
        self.relay = relay
        self.min_ms = min_ms
        self.max_ms = max_ms
        self.default_ms = default_ms
        self.cooldown_ms = cooldown_ms
        self.max_on_ms_per_minute = max_on_ms_per_minute
        self._sleep = sleeper
        self._clock = clock
        self._log = log
        self._last_end = None  # instant (s, horloge monotone) de la fin de la dernière impulsion
        self._history = deque()  # (début en s, durée en ms) des impulsions de la fenêtre glissante
        # Une seule impulsion à la fois (rejet si occupé) : jamais de relais bloqué sur « on » à cause
        # de commandes qui se chevauchent.
        self._lock = threading.Lock()

    def resolve_ms(self, value):
        """Durée à appliquer : défaut si absente ou illisible, plafonnée au maximum, refusée sous le minimum."""
        try:
            ms = int(value)
        except (TypeError, ValueError, OverflowError):
            return self.default_ms
        # Surtout pas remontée au minimum : le relais claquerait brièvement sans faire partir la fumée.
        if ms < self.min_ms:
            raise ValueError(f"Durée trop courte : {ms} ms (minimum {self.min_ms} ms)")
        return min(self.max_ms, ms)

    def _check_rate(self, now, duration_ms):
        if self._last_end is not None:
            remaining = self.cooldown_ms - (now - self._last_end) * 1000
            if remaining > 0:
                raise RuntimeError(f"Refroidissement en cours : réessayer dans {int(remaining) + 1} ms")
        while self._history and (now - self._history[0][0]) * 1000 >= BUDGET_WINDOW_MS:
            self._history.popleft()
        used = sum(ms for _, ms in self._history)
        if used + duration_ms > self.max_on_ms_per_minute:
            oldest = self._history[0][0] if self._history else now
            wait_ms = BUDGET_WINDOW_MS - (now - oldest) * 1000
            raise RuntimeError(
                f"Budget de fumée atteint ({used} ms sur {self.max_on_ms_per_minute} ms par minute) :"
                f" réessayer dans {int(wait_ms) + 1} ms"
            )

    def trigger(self, payload, data):
        requested = (payload or {}).get("durationMs")
        duration_ms = self.resolve_ms(requested)
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("Impulsion déjà en cours")
        try:
            # Sous le verrou : deux commandes simultanées ne passent pas le contrôle ensemble.
            start = self._clock()
            self._check_rate(start, duration_ms)
            # Comptée avant d'ouvrir : une impulsion interrompue consomme quand même son budget.
            self._history.append((start, duration_ms))
            # Seule trace d'une impulsion réussie : un claquement du relais sans cette ligne ne vient pas d'une
            # commande (parasite, câblage, redémarrage du service).
            self._log(f"Impulsion : {duration_ms} ms (durée demandée : {requested!r})")
            try:
                self.relay.on()
                self._sleep(duration_ms / 1000.0)
            finally:
                self.relay.off()
                self._last_end = self._clock()
        finally:
            self._lock.release()
        return {"durationMs": duration_ms}


def main():
    # Imports ici : ce fichier reste importable (tests) sans gpiozero ni websockets.
    from gpiozero import OutputDevice
    from klixa_device_agent import DeviceAgent

    pin = int(os.environ.get("SMOKE_GPIO_PIN", "17"))
    min_ms = int(os.environ.get("SMOKE_MIN_MS", "50"))
    max_ms = int(os.environ.get("SMOKE_MAX_MS", "1500"))
    default_ms = int(os.environ.get("SMOKE_DEFAULT_MS", "300"))
    cooldown_ms = int(os.environ.get("SMOKE_COOLDOWN_MS", "2000"))
    max_on_ms_per_minute = int(os.environ.get("SMOKE_MAX_ON_MS_PER_MINUTE", "6000"))
    # Validée AVANT d'ouvrir le GPIO : une configuration refusée ne touche pas au relais.
    validate_limits(min_ms, max_ms, default_ms, cooldown_ms, max_on_ms_per_minute)

    smoke = SmokeRelay(
        OutputDevice(pin, active_high=True, initial_value=False),
        min_ms, max_ms, default_ms, cooldown_ms, max_on_ms_per_minute,
    )

    agent = DeviceAgent(
        companion_url=os.environ["COMPANION_URL"],
        token=os.environ["DEVICE_TOKEN"],
        device_id=os.environ.get("DEVICE_ID", "smoke-machine"),
        name=os.environ.get("DEVICE_NAME", "Machine à fumée"),
    )
    agent.action(
        ELEMENT_ID, ACTION,
        element_name="Relais fumée",
        params={"durationMs": {"min": min_ms, "max": max_ms, "default": default_ms}},
    )(smoke.trigger)
    agent.run()


if __name__ == "__main__":
    main()
