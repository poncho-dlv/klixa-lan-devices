import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from klixa_mesh_light.state_lock import StateLockedError, acquire_state_lock  # noqa: E402

NODE_LOCK_MODULE = Path(__file__).resolve().parents[2] / "mesh-light" / "src" / "state-lock.js"


def dead_pid():
    process = subprocess.Popen([sys.executable, "-c", ""])
    process.wait()
    return process.pid


class StateLockTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix="mesh-light-lock-")
        self.state_file = os.path.join(self.directory, "mesh-light-state.json")
        self.lock_file = self.state_file + ".lock"

    def tearDown(self):
        shutil.rmtree(self.directory, ignore_errors=True)

    def write_lock(self, holder):
        Path(self.lock_file).write_text(json.dumps(holder), encoding="utf-8")

    def test_second_preneur_refuse_puis_accepte_apres_release(self):
        first = acquire_state_lock(self.state_file, command="run")
        holder = json.loads(Path(self.lock_file).read_text(encoding="utf-8"))
        self.assertEqual((holder["pid"], holder["runtime"], holder["command"]), (os.getpid(), "python", "run"))
        if os.name != "nt":
            self.assertEqual(os.stat(self.lock_file).st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(StateLockedError, r"python run \(pid \d+"):
            acquire_state_lock(self.state_file, command="pair", pid=os.getpid() + 1)
        first.release()
        self.assertFalse(os.path.exists(self.lock_file))
        acquire_state_lock(self.state_file, command="pair").release()

    def test_verrou_d_un_processus_mort_repris(self):
        self.write_lock({"pid": dead_pid(), "host": socket.gethostname(), "runtime": "node", "command": "run"})
        lock = acquire_state_lock(self.state_file, command="forget")
        self.assertEqual(json.loads(Path(self.lock_file).read_text(encoding="utf-8"))["pid"], os.getpid())
        lock.release()

    def test_verrou_d_une_autre_machine_ou_d_un_processus_vivant_jamais_repris(self):
        self.write_lock({"pid": dead_pid(), "host": "autre-machine", "runtime": "node", "command": "run"})
        with self.assertRaises(StateLockedError):
            acquire_state_lock(self.state_file)
        self.write_lock({"pid": os.getppid(), "host": socket.gethostname(), "runtime": "node", "command": "run"})
        with self.assertRaisesRegex(StateLockedError, r"node run \(pid"):
            acquire_state_lock(self.state_file)

    def test_verrou_illisible_repris_apres_le_delai_de_grace(self):
        Path(self.lock_file).write_text("", encoding="utf-8")
        with self.assertRaises(StateLockedError):
            acquire_state_lock(self.state_file)
        acquire_state_lock(self.state_file, now=lambda: time.time() + 10).release()

    def test_release_ne_retire_pas_un_verrou_repris(self):
        lock = acquire_state_lock(self.state_file)
        self.write_lock({"pid": os.getppid(), "host": socket.gethostname()})
        lock.release()
        self.assertTrue(os.path.exists(self.lock_file))

    @unittest.skipUnless(shutil.which("node") and NODE_LOCK_MODULE.exists(), "node ou l'agent Node absent")
    def test_l_agent_node_et_l_agent_python_s_excluent(self):
        script = (
            f"import {{ acquireStateLock }} from {json.dumps(NODE_LOCK_MODULE.as_uri())};"
            f"acquireStateLock({json.dumps(self.state_file)}, {{ command: 'run' }});"
            "console.log('locked'); setInterval(() => {}, 1000);"
        )
        child = subprocess.Popen(["node", "--input-type=module", "-e", script], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "locked")
            with self.assertRaisesRegex(StateLockedError, rf"node run \(pid {child.pid}"):
                acquire_state_lock(self.state_file, command="pair")
        finally:
            child.kill()
            child.wait()
        acquire_state_lock(self.state_file, command="pair").release()


if __name__ == "__main__":
    unittest.main()
