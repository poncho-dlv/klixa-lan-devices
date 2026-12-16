"""Contrôleur des lampes LED Bluetooth Mesh : une instance = un état mesh (clés, nœuds, séquences) persisté.

Pilote UNE lampe à la fois (chaque lampe est un élément `light` de l'appareil LAN). Le maintien temporaire et la
restauration sont faits par le compagnon : ce contrôleur ne fournit que `set_state` et `get_state`."""
import asyncio
import logging
import time

from .mesh_client import MeshClient
from .store import parse_mesh_state, serialize_mesh_state

log = logging.getLogger("mesh_light")

DEFAULT_INTENSITY = 85
KELVIN_RANGE = {"min": 2500, "max": 10000}  # valeurs usuelles du blanc réglable de la lampe, non confirmées sur matériel
LAMP_CAPABILITIES = ("onoff", "dimming", "color", "color_temperature")

# Effets matériels de la lampe (modes Lq 1-12) : l'id d'effet annoncé à Klixa est le numéro de mode.
FX_MODES = {
    "1": "Paparazzi (flash appareil photo)", "2": "Cycle de couleurs", "3": "Éclair", "4": "Pulsation (respiration)",
    "5": "SOS", "6": "Soudure", "7": "Alarme", "8": "Feu d’artifice", "9": "Aléatoire", "10": "Feu",
    "11": "Scintillement TV", "12": "Ampoule défectueuse",
}

# Lecture de snapshot : timeout court, best-effort (aucun état si les deux lectures échouent).
_SNAPSHOT_READ = {"timeout_s": 1.2, "close_on_timeout": False}
_STATUS_READ = {"timeout_s": 12.0}

# État d'une lampe à laquelle rien n'a encore été demandé (contrôleur `off_by_default`).
OFF_BASELINE = {"status": None, "poweredOn": False}
# Le compagnon lit l'état (`getState`) juste avant un effet temporaire, et seulement là : un `set` reçu dans ce délai
# après une lecture est donc temporaire (le protocole ne le dit pas explicitement).
TEMPORARY_SET_WINDOW_S = 5.0


def is_hex_color(value):
    return isinstance(value, str) and len(value) == 7 and value[0] == "#" and all(
        c in "0123456789abcdefABCDEF" for c in value[1:])


def clamp(value, low, high, fallback):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if number != number:  # NaN
        return fallback
    return max(low, min(high, number))


def hex_to_hue_sat(hex_color):
    """#RRGGBB -> (teinte 0-360, saturation 0-100) : modèle HSI natif des lampes, l'intensité reste séparée."""
    r, g, b = (int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    high, low = max(r, g, b), min(r, g, b)
    delta = high - low
    hue = 0.0
    if delta:
        if high == r:
            hue = 60 * (((g - b) / delta) % 6)
        elif high == g:
            hue = 60 * ((b - r) / delta + 2)
        else:
            hue = 60 * ((r - g) / delta + 4)
        if hue < 0:
            hue += 360
    sat = 0 if high == 0 else _round_half_up(delta / high * 100)
    return _round_half_up(hue), sat


def _round_half_up(value):
    return int(value + 0.5)


def _hex2(value):
    return f"{max(0, min(255, _round_half_up(value))):02x}"


def hue_sat_to_hex(hue, sat):
    """Teinte/saturation (0-360 / 0-100, valeur maximale) -> `#RRGGBB`. Inverse de hex_to_hue_sat."""
    s = max(0.0, min(100.0, float(sat or 0))) / 100
    h = (((float(hue or 0) % 360) + 360) % 360) / 60
    c = s
    x = c * (1 - abs((h % 2) - 1))
    m = 1 - c
    r, g, b = [(c, x, 0), (x, c, 0), (0, c, x), (0, x, c), (x, 0, c), (c, 0, x)][int(h) % 6]
    return "#" + "".join(_hex2((channel + m) * 255) for channel in (r, g, b)).upper()


def merge_baseline(previous, patch):
    """Fusion d'un patch de baseline avec l'état précédent d'une lampe."""
    base = previous or {"status": None, "poweredOn": True}
    return {"status": patch["status"] if "status" in patch else base["status"],
            "poweredOn": patch["poweredOn"] if "poweredOn" in patch else base["poweredOn"]}


def baseline_to_payload(baseline):
    """État mémorisé -> charge utile `set` du protocole des appareils LAN, pour que le compagnon puisse restaurer
    l'état d'avant."""
    if not baseline or baseline.get("poweredOn") is False:
        return {"on": False} if baseline else {"on": True}
    status = baseline.get("status") or {}
    kind = status.get("type")
    if kind == "hsi":
        return {"on": True, "color": status.get("hex") or hue_sat_to_hex(status["hue"], status["sat"]),
                "brightness": status["intensity"]}
    if kind == "cct":
        return {"on": True, "kelvin": status["kelvin"], "brightness": status["intensity"]}
    if kind == "rgbw":
        return {"on": True, "color": "#" + "".join(_hex2(status[c]) for c in ("r", "g", "b")).upper()}
    if kind == "fx":
        return {"on": True, "fx": str(status["mode"])}
    return {"on": True}


class LampCommandError(Exception):
    code = "MESH_LIGHT_COMMAND_FAILED"


def assert_light_command_results(command, uuid, batches):
    results = [r for batch in batches for r in (batch if isinstance(batch, list) else [batch]) if r]
    failures = [r for r in results if r.get("ok") is not True]
    if failures or not results:
        details = "; ".join(f.get("error") or "échec inconnu" for f in failures) or "aucun résultat"
        raise LampCommandError(f"{command} incomplète ({uuid}: {details})")
    return results


class LampController:
    def __init__(self, *, mesh_state_json="", on_state_change=None, max_lamps=50, seq_block_size=100, ble=None,
                 off_by_default=False):
        self._max_lamps = max(1, min(200, int(max_lamps) or 50))
        self._on_state_change = on_state_change
        self._state = parse_mesh_state(mesh_state_json)
        # Dernier état ÉCRIT par ce script, par lampe : sert de snapshot de restauration sans aller-retour BLE
        # (la lecture mesh ne subsiste qu'en repli, une fois par lampe et par session). Compromis assumé : un
        # état changé hors de ce script (app du fabricant, boutons) n'est pas vu.
        self._baselines = {}
        # `off_by_default` (service `run`) : à chaque connexion, `sync` éteint la lampe ou lui rend le dernier état
        # demandé. `_baselines` retient alors l'état VOULU, même s'il n'a pas encore pu être émis.
        self._off_by_default = off_by_default
        self._to_sync = set()  # lampes dont l'état réel n'est pas garanti
        self._requests = {}  # numéro de la dernière demande, par lampe
        self._in_flight = {}  # nombre de commandes en cours, par lampe
        self._snapshots = {}  # instant du dernier `get_state`, par lampe

        if ble is None:
            from . import ble as ble_module
            ble = ble_module
        self.client = MeshClient(
            get_state=self._get_state, persist_state=self._persist_state,
            scan_for_lamp_advertisements=ble.scan_for_lamp_advertisements,
            open_provisioning_connection=ble.open_provisioning_connection,
            open_proxy_connection=ble.open_proxy_connection,
            wait_for_proxy_advertisement=ble.wait_for_proxy_advertisement,
            seq_block_size=max(10, int(seq_block_size) or 100), on_session_opened=self._session_opened)

    def _get_state(self):
        return self._state

    async def _persist_state(self, next_state):
        if self._on_state_change:
            try:
                await self._on_state_change(serialize_mesh_state(next_state))
            except Exception as error:
                failure = LampCommandError(f"Échec de la persistance de l’état Mesh : {error}")
                failure.code = "MESH_LIGHT_STATE_PERSIST_FAILED"
                # L'échec ne concerne que l'opération en cours : l'état en mémoire n'a pas été remplacé, et une
                # réservation de SEQ non écrite est annulée par le client mesh (qui condamne aussi la session
                # Proxy). La commande suivante retentera donc la persistance avant toute émission, au lieu de
                # rester bloquée jusqu'au redémarrage du service.
                log.error("%s", failure)
                raise failure from error
        self._state = next_state

    def _assert_known(self, uuid):
        if not any(node["uuid"] == uuid for node in self.client.list_nodes()):
            raise LampCommandError("Lampe inconnue (uuid non trouvé parmi les lampes provisionnées)")

    async def _execute(self, command, uuid, operation, baseline_patch=None):
        assert_light_command_results(command, uuid, [await operation()])
        if baseline_patch:
            self._baselines[uuid] = merge_baseline(self._baselines.get(uuid), baseline_patch)

    def _plan(self, uuid, wanted):
        """`(libellé, opération mesh, patch de baseline)` d'un état demandé. N'émet rien ; lève si l'effet est
        inconnu."""
        fx = wanted.get("fx")
        kelvin = wanted.get("kelvin")
        # Le noir n'a pas de teinte : converti en HSI, il donnerait saturation 0, donc du blanc à l'intensité par
        # défaut. On éteint la lampe (et la baseline le retient comme tel).
        black = fx in (None, "") and is_hex_color(wanted.get("color")) and wanted["color"] == "#000000"
        if wanted.get("on") is False or black:
            return "Extinction", lambda: self.client.set_power([uuid], on=False), {"poweredOn": False}

        intensity = clamp(wanted.get("brightness"), 1, 100, DEFAULT_INTENSITY)

        if fx not in (None, ""):
            try:
                mode = int(float(fx))
            except (TypeError, ValueError):
                mode = 0
            if not 1 <= mode <= 12:
                raise LampCommandError(f"Effet inconnu : {fx}")
            return ("Effet dynamique", lambda: self.client.set_fx([uuid], mode, 0, 0),
                    {"status": {"type": "fx", "mode": mode, "freq": 0, "intensity": 0}, "poweredOn": True})
        if is_hex_color(wanted.get("color")):
            color = wanted["color"].upper()
            hue, sat = hex_to_hue_sat(color)
            return ("Commande couleur", lambda: self.client.set_hsi([uuid], hue, sat, intensity),
                    {"status": {"type": "hsi", "hue": hue, "sat": sat, "intensity": intensity, "hex": color},
                     "poweredOn": True})
        if kelvin is not None and clamp(kelvin, float("-inf"), float("inf"), None) is not None:
            value = _round_half_up(clamp(kelvin, KELVIN_RANGE["min"], KELVIN_RANGE["max"], 5600))
            return ("Commande température", lambda: self.client.set_cct([uuid], value, intensity, 0),
                    {"status": {"type": "cct", "kelvin": value, "intensity": intensity, "gm": 0}, "poweredOn": True})
        brightness = wanted.get("brightness")
        level = None if brightness is None else clamp(brightness, 0, 100, None)
        return "Allumage", lambda: self.client.set_power([uuid], on=True, level=level), {"poweredOn": True}

    async def set_state(self, uuid, wanted=None):
        """Applique un état (`{on, color, brightness, kelvin, fx}`, format de l'élément `light`)."""
        self._assert_known(uuid)
        command, operation, patch = self._plan(uuid, wanted or {})
        if self._off_by_default:
            await self._set_tracked(command, uuid, operation, patch)
        else:
            await self._execute(command, uuid, operation, patch)
        return {"applied": True}

    # --- éteinte par défaut -------------------------------------------------------------------

    def _record(self, uuid, patch):
        self._baselines[uuid] = merge_baseline(self._baselines.get(uuid), patch)

    def _session_opened(self):
        """Nouvelle session Proxy : démarrage, ou lampe revenue (peut-être rallumée d'elle-même)."""
        if self._off_by_default:
            self._to_sync.update(node["uuid"] for node in self.client.list_nodes())

    async def _set_tracked(self, command, uuid, operation, patch):
        """Commande dont l'état est retenu DÈS la demande : si elle échoue (lampe pas encore connectée), `sync`
        l'applique à la connexion. Exception : un effet temporaire raté est oublié, car le compagnon n'en arme alors
        pas la restauration et la lampe resterait dans la couleur de l'alerte."""
        snapshot_at = self._snapshots.pop(uuid, None)
        temporary = snapshot_at is not None and time.monotonic() - snapshot_at <= TEMPORARY_SET_WINDOW_S
        request = self._requests[uuid] = self._requests.get(uuid, 0) + 1
        if not temporary:
            self._record(uuid, patch)
        self._in_flight[uuid] = self._in_flight.get(uuid, 0) + 1
        try:
            await self._execute(command, uuid, operation)
        except Exception:
            if not temporary:
                self._to_sync.add(uuid)
            raise
        finally:
            self._in_flight[uuid] -= 1
        if self._requests[uuid] == request:  # sinon une demande plus récente fait foi
            if temporary:
                self._record(uuid, patch)
            self._to_sync.discard(uuid)

    async def sync(self):
        """Met les lampes fraîchement connectées dans leur état voulu : le dernier demandé, sinon éteintes."""
        for node in self.client.list_nodes():
            uuid = node["uuid"]
            # Une commande déjà en route passe devant : si elle aboutit, il n'y a plus rien à faire.
            while uuid in self._to_sync and self._in_flight.get(uuid):
                await asyncio.sleep(0.05)
            if uuid not in self._to_sync:
                continue
            if node["configuration_pending"] or node["reset_pending"]:
                self._to_sync.discard(uuid)  # non pilotable : `reconfigure` ou `forget` requis
                continue
            request = self._requests.get(uuid, 0)
            wanted = baseline_to_payload(self._baselines.get(uuid, OFF_BASELINE))
            command, operation, _ = self._plan(uuid, wanted)
            try:
                await self._execute(command, uuid, operation)
            except Exception as error:  # noqa: BLE001 - reste à synchroniser : retenté au prochain passage
                log.warning("État initial non appliqué, nouvel essai à suivre : %s", error)
                continue
            if self._requests.get(uuid, 0) == request:
                self._to_sync.discard(uuid)
            log.info("Lampe %s connectée : %s", node["name"] or uuid,
                     "dernier état demandé appliqué" if wanted["on"] else "éteinte")

    async def get_state(self, uuid):
        """État courant au format `set` : baseline logicielle, sinon lecture mesh best-effort. `{}` si les deux
        lectures échouent : le compagnon n'a alors pas d'état à restaurer, au lieu de prendre un « allumée » inventé
        pour l'état d'avant (et de laisser la lampe dans la couleur de l'effet). Avec `off_by_default`, l'état voulu
        est toujours connu : éteinte si rien n'a été demandé."""
        self._assert_known(uuid)
        if self._off_by_default:
            self._snapshots[uuid] = time.monotonic()
            return baseline_to_payload(self._baselines.get(uuid, OFF_BASELINE))
        baseline = self._baselines.get(uuid)
        if baseline is None:
            status = capacity = None
            try:
                status = await self.client.read_status(uuid, **_SNAPSHOT_READ)
            except Exception:  # noqa: BLE001 - best-effort
                pass
            try:
                capacity = await self.client.read_capacity(uuid, **_SNAPSHOT_READ)
            except Exception:  # noqa: BLE001
                pass
            if not status and not capacity:
                return {}  # rien en cache : la prochaine demande retentera la lecture
            baseline = {"status": status, "poweredOn": capacity["powered_on"] if capacity else None}
            self._baselines[uuid] = baseline
        return baseline_to_payload(baseline)

    async def status(self, uuid):
        self._assert_known(uuid)
        try:
            state = await self.client.read_status(uuid, **_STATUS_READ)
        except Exception as error:  # noqa: BLE001
            state = {"error": str(error)}
        try:
            capacity = await self.client.read_capacity(uuid, **_STATUS_READ)
        except Exception as error:  # noqa: BLE001
            capacity = {"error": str(error)}
        return {"state": state, "capacity": capacity}

    async def provision(self, ble_device_id=None, device_uuid=None, name=None):
        if not ble_device_id:
            raise LampCommandError("ble_device_id manquant (relancez la découverte)")
        normalized = (device_uuid or "").strip().lower() or None
        if normalized and (len(normalized) != 32 or any(c not in "0123456789abcdef" for c in normalized)):
            raise LampCommandError("deviceUuid invalide")
        replaces = bool(normalized and any(node["uuid"] == normalized for node in self._state["nodes"]))
        if len(self._state["nodes"]) >= self._max_lamps and not replaces:
            raise LampCommandError(f"Nombre maximum de lampes atteint ({self._max_lamps})")
        result = await self.client.provision(ble_device_id=ble_device_id, device_uuid=normalized,
                                             name=name.strip()[:128] if name else None)
        if result.get("configured") is False:
            log.warning("Lampe provisionnée mais configuration en attente : %s", result)
        return result

    async def reconfigure(self, uuid):
        node = next((n for n in self._state["nodes"] if n["uuid"] == uuid), None)
        if not node:
            raise LampCommandError("Lampe inconnue (uuid non trouvé parmi les lampes provisionnées)")
        await self.client.configure_node(node)
        return {"uuid": uuid, "name": node["name"], "unicast_address": node["unicastAddress"]}

    async def forget(self, uuid, force_local=False):
        result = await self.client.forget(uuid, force_local)
        if result.get("removed"):
            self._baselines.pop(uuid, None)
        return result

    def list(self):
        return self.client.list_nodes()

    @property
    def connected(self):
        return self.client.connected

    async def ensure_connected(self):
        """Ouvre la session Proxy à l'avance : la première commande n'attend alors plus ni scan ni connexion."""
        await self.client.connect()

    async def discover(self, timeout_ms=6000):
        return await self.client.discover(int(clamp(timeout_ms, 1000, 20000, 6000)))

    async def stop(self):
        await self.client.stop()


async def keep_connected(controller, interval_s=5.0, max_backoff_s=10.0):
    """Maintient la session Proxy ouverte : la (re)connecte au démarrage puis dès qu'elle tombe, avec un délai
    croissant en cas d'échec (plafond court : une lampe rebranchée s'allume d'elle-même et attend cette connexion pour
    s'éteindre), puis met les lampes dans leur état voulu. S'arrête avec l'annulation de la tâche."""
    delay = interval_s
    while True:
        try:
            if controller.list() and not controller.connected:
                await controller.ensure_connected()
                log.info("Session Proxy ouverte")
            if controller.connected:
                await controller.sync()
            delay = interval_s
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - lampe éteinte, hors de portée... : on réessaiera
            delay = min(max_backoff_s, delay * 2)
            log.info("Session Proxy indisponible (%s), nouvel essai dans %.0f s", str(error) or type(error).__name__,
                     delay)
        await asyncio.sleep(delay)
