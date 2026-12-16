// Erreur « session GATT perdue », partagée entre le transport (qui la lève quand la
// lampe Proxy a décroché) et le mesh-client (qui ferme alors la session pour en rouvrir
// une à la commande suivante). Module sans dépendance : le mesh-client ne doit pas
// charger ble-transport.js, importé paresseusement par lamps.js.

export const GATT_DISCONNECTED_CODE = 'MESH_LIGHT_GATT_DISCONNECTED';

/**
 * @param {string} [message]
 * @returns {Error & { code: string }}
 */
export function gattDisconnectedError(message = 'Connexion GATT perdue') {
  const error = new Error(message);
  error.code = GATT_DISCONNECTED_CODE;
  return error;
}
