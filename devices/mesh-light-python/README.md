# Lampes LED Bluetooth Mesh (version Python)

Lampes LED **Bluetooth Mesh** (protocole « Lq ») exposées à Klixa comme un **appareil LAN**, en **Python**.

C'est le portage de [`devices/mesh-light`](../mesh-light) (Node.js, conservé) : mêmes couches (crypto mesh, réseau,
transport, provisioning, protocole Lq des lampes), même format de fichier d'état, même comportement côté Klixa.
Seule la liaison Bluetooth change : `bleak` (BlueZ sous Linux) à la place de `webbluetooth` + correctif GATT
Windows, et le SDK Python [`klixa_device_agent.py`](../../sdk/python) pour parler au compagnon.

```
Klixa (cloud) ⇄ Klixa Companion ⇄ ce script ⇄ (Bluetooth Mesh) ⇄ lampes
```

> **Statut :** les couches du protocole sont vérifiées **octet pour octet** contre l'implémentation Node.js et contre
> les vecteurs de la spécification Bluetooth Mesh ; provisioning, configuration, commandes, segmentation et
> Segment Ack sont testés de bout en bout contre un firmware simulé. En revanche, le script **n'a pas été validé
> sur une lampe réelle** (ni la version Node, ni celle-ci) : la plage de température (2500–10000 K) est une valeur
> usuelle non confirmée.

## Prérequis

- Python ≥ 3.9 et un adaptateur Bluetooth LE actif, sur la machine à portée des lampes (souvent un nano-ordinateur Linux).
- Sous Linux : BlueZ (`bluetoothd` actif).

## Installation (Linux, Debian ou dérivée)

```bash
sudo apt update && sudo apt install -y git bluez python3-venv
git clone https://github.com/poncho-dlv/klixa-lan-devices.git
cd klixa-lan-devices/devices/mesh-light-python
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
install -m 600 .env.example .env   # lisible par vous seul (token) ; puis renseigner COMPANION_URL et DEVICE_TOKEN
```

Dans l'app **Klixa Companion** (sur le PC) : activer « Autoriser les appareils LAN à se connecter », ouvrir la page
« Appareils LAN », générer un token pour l'identifiant `mesh-light` (= `DEVICE_ID`), le coller dans `.env`.
`COMPANION_URL` doit pointer vers l'IP du PC : `ws://<ip-du-pc>:8786/devices/ws`.

## Appairage

1. Réinitialiser la lampe (selon son mode d'emploi) pour qu'elle se remette à annoncer qu'elle est à appairer.
2. `.venv/bin/python -m klixa_mesh_light scan` pour vérifier qu'elle est vue, puis
   `.venv/bin/python -m klixa_mesh_light pair --name "Bureau"`.
3. `.venv/bin/python -m klixa_mesh_light run` : la lampe apparaît dans Klixa.

L'identifiant d'une lampe est son uuid matériel : il ne change pas quand on la ré-appaire.

## Utilisation

```bash
python -m klixa_mesh_light run                       # expose les lampes au compagnon (à laisser tourner)
python -m klixa_mesh_light scan [--timeout 8]        # lampes à portée
python -m klixa_mesh_light pair [--index N] [--name X]   # appairer une nouvelle lampe (la réinitialiser d'abord)
python -m klixa_mesh_light list                      # lampes appairées
python -m klixa_mesh_light reconfigure <uuid>        # si une lampe est appairée mais ignore les commandes
python -m klixa_mesh_light forget <uuid> [--force]   # oublier une lampe (--force : sans la réinitialiser)
python -m klixa_mesh_light status <uuid>             # état et batterie
```

**Un seul processus à la fois** utilise l'état mesh : arrêtez `run` avant `pair`, `forget`, `reconfigure`, `set` ou
`status`. Un verrou (`<fichier d'état>.lock`) l'impose : la commande refuse de démarrer en nommant le processus qui
tient l'état. `list` et `scan` restent possibles pendant `run`. Le verrou est partagé avec la version Node.js (même
fichier d'état par défaut). Celui d'un processus arrêté brutalement est repris automatiquement sur la même machine.

Pour démarrer avec la machine : [`klixa-mesh-light.service`](klixa-mesh-light.service) (adapter l'utilisateur et les
chemins), puis

```bash
sudo cp klixa-mesh-light.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now klixa-mesh-light
journalctl -u klixa-mesh-light -f
```

## Ce que Klixa voit

| Élément | Valeur |
| --- | --- |
| Appareil | `DEVICE_ID` (défaut `mesh-light`) |
| Élément (une lampe) | `type: "light"`, `id` = uuid mesh de la lampe |
| Capacités | `onoff`, `dimming`, `color`, `color_temperature` |
| Effets | les 12 effets matériels de la lampe (`fx` = numéro de mode, « 1 » à « 12 ») |
| `getState` | dernier état demandé à ce script, « éteinte » si aucun (restauration après un effet temporaire) |

La restauration après un effet temporaire est faite par le compagnon (`getState` puis `set`). Un état changé hors de
ce script (app du fabricant, boutons de la lampe) n'est pas vu : la lampe revient au dernier état écrit.

### Éteinte par défaut

Une lampe peut s'allumer d'elle-même à la mise sous tension. À chaque connexion Bluetooth (démarrage du service ou de la
machine, lampe rebranchée ou revenue à portée), `run` met donc chaque lampe dans l'état voulu :

- rien n'a été demandé depuis le démarrage du service : la lampe est **éteinte** et attend une consigne ;
- une couleur, un blanc, un effet ou une extinction a été demandé, même avant que la lampe soit connectée : c'est le
  **dernier état demandé** qui est appliqué. Un effet temporaire (alerte) arrivé trop tôt n'est pas rejoué.

Les demandes ne sont pas conservées d'un démarrage à l'autre : relancer le service éteint les lampes. Ce comportement
exige `MESH_LIGHT_KEEP_CONNECTED=1` (défaut). Limite avec plusieurs lampes : une seule porte la connexion et relaie vers
les autres ; si une **autre** lampe est rebranchée pendant ce temps, le script ne le voit pas et ne l'éteint pas.

La liste des lampes est lue au démarrage : après un `pair` ou un `forget`, relancer `run`.

## Compatibilité avec la version Node.js

Le fichier d'état (`mesh-light-state.json`, clés réseau + lampes + séquences) a **le même format** : un état
produit par l'une des versions est relu par l'autre, sans réappairer les lampes. Copiez-le simplement sur l'autre
machine (et n'utilisez jamais les deux en parallèle : les numéros de séquence seraient réutilisés).

## Sécurité

- `mesh-light-state.json` contient les clés du réseau mesh : droits `0600`, jamais versionné.
- Le token d'appareil ne permet de se faire passer que pour cet appareil auprès du compagnon.
- Réseau local uniquement : n'exposez rien sur Internet.

## Tests

```bash
pip install -r requirements.txt
python -m unittest discover -s tests
```

`tests/node_vectors.json` fige les sorties de l'implémentation Node (`devices/mesh-light/src/ble`) pour une série
d'entrées ; le test de parité casse si le portage s'en écarte. Seule la liaison Bluetooth réelle (`ble.py`) n'est
pas testable sans matériel.
