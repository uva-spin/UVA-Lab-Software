"""LabVIEW entry: Ps spectrum to a generator list sweep.

Call ``InitModel()`` once per Python session, then

    main(ps, address, f_min, f_max)

``InitModel`` loads ``results/rf_profile_rl_batch_32_v3/actor.pt``, the
trained spectrum-to-power-profile network. Pass a path only to load a
different checkpoint.

``ps`` is the 500-point NMR spectrum. ``address`` is an IP, ``host:port``,
or a VISA ``TCPIP::host::...`` resource (raw SCPI port 5025 unless the
resource gives a numeric port). ``f_min`` and ``f_max`` are the generator
frequencies at the first and last point.

Returns ``(frequency, amplitude, duration)``. Amplitudes are the model
rates written to ``SOUR:LIST:POW``, not calibrated dBm.
"""
import socket
import sys
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn

_DIR = Path(__file__).resolve().parent
if str(_DIR) not in sys.path:
    sys.path.insert(0, str(_DIR))

from utils.constants import DEVICE

SCPI_PORT = 5025
_DEFAULT_MODEL = _DIR.parent / "results" / "rf_profile_rl_batch_32_v3" / "actor.pt"

N_STEP = None
R_MIN  = None
R_MAX  = None
actor = None
checkpoint = None
device = DEVICE


class Actor(nn.Module):
    """Same network as ``ml/profile_mlp.py``."""

    def __init__(self, obs_dim, action_dim, hidden=256):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(obs_dim, hidden),
            nn.ReLU(),
            nn.Linear(hidden, hidden),
            nn.ReLU(),
            nn.Linear(hidden, action_dim),
        )

    def forward(self, obs):
        return self.net(obs).clamp(0.0, 1.0)


def InitModel(model_path=None, n_step=500, r_min=-4.0, r_max=+4.0):
    """Load the trained power-profile network once per LabVIEW Python session."""
    global N_STEP, R_MIN, R_MAX
    global actor, checkpoint, device
    N_STEP = n_step
    R_MIN  = r_min
    R_MAX  = r_max
    device = DEVICE
    path = _DEFAULT_MODEL if model_path is None or str(model_path).strip() == "" else Path(model_path)
    try:
        loaded = torch.load(path, map_location=device, weights_only=False)
    except TypeError:
        loaded = torch.load(path, map_location=device)
    hidden = int(loaded.get("hidden", 256))
    net = Actor(int(loaded["obs_dim"]), int(loaded["action_dim"]), hidden=hidden).to(device)
    net.load_state_dict(loaded["state_dict"])
    net.eval()
    actor = net
    checkpoint = loaded


def parse_address(address, default_port=SCPI_PORT):
    text = str(address).strip()
    if not text:
        raise ValueError("Generator address is empty")
    if text.upper().startswith("TCPIP"):
        parts = text.split("::")
        if len(parts) < 2 or not parts[1]:
            raise ValueError(f"Unrecognized VISA address {address!r}")
        port = default_port
        if len(parts) >= 3 and parts[2].isdigit():
            port = int(parts[2])
        return parts[1], port
    if text.count(":") == 1:
        host, port_text = text.rsplit(":", 1)
        if port_text.isdigit():
            return host, int(port_text)
    return text, default_port


def profile_from_ps(ps, f_min, f_max):
    if actor is None or checkpoint is None:
        raise RuntimeError("Call InitModel before main")
    spectrum = np.asarray(ps, dtype=np.float32).reshape(-1)
    n_bins = int(checkpoint["obs_dim"])
    if spectrum.size != n_bins:
        raise ValueError(f"Ps must have length {n_bins}, got {spectrum.size}")
    f0 = float(f_min)
    f1 = float(f_max)
    if not f0 < f1:
        raise ValueError("Require f_min < f_max")
    with torch.no_grad():
        x = torch.from_numpy(spectrum.reshape(1, -1)).to(device)
        action = actor(x).squeeze(0).detach().cpu().numpy()
    u_norm = np.clip(action[:-1], 0.0, 1.0)
    t_norm = float(np.clip(action[-1], 0.0, 1.0))
    amplitude = u_norm * float(checkpoint["u_max"])
    duration = float(checkpoint["t_min"]) + t_norm * (
        float(checkpoint["t_max"]) - float(checkpoint["t_min"])
    )
    frequency = np.linspace(f0, f1, amplitude.size)
    return frequency, amplitude, duration


def scpi_commands(frequency, amplitude, duration):
    freq = ",".join(format(float(v), ".8g") for v in frequency)
    amp = ",".join(format(float(v), ".8g") for v in amplitude)
    dwell = ",".join(format(float(duration), ".8g") for _ in range(frequency.size))
    return (
        "SOUR:FREQ:MODE LIST",
        f"SOUR:LIST:FREQ {freq}",
        f"SOUR:LIST:POW {amp}",
        f"SOUR:LIST:DWEL {dwell}",
        "*OPC?",
    )


def send_scpi(address, commands, timeout=10.0):
    host, port = parse_address(address)
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        reply = ""
        for command in commands:
            sock.sendall((command + "\n").encode("ascii"))
            if command.endswith("?"):
                reply = _read_line(sock)
        if reply.strip() != "1":
            raise RuntimeError(f"Generator at {host}:{port} rejected the list ({reply!r})")
    return host, port

def send_rf_info(frequency, amplitude, duration, wait_op=0):
    """ Send the RF info to the ssRF computer.
    """
    freq_MHz = 1.0068 * frequency + 32.68 # ND3, 5 T
    host_svr = "192.168.24.100" # ssRF computer.  socket.gethostname() for tests
    port_svr = 11111
    try:
        soc = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        soc.settimeout(1.0)
        soc.connect((host_svr, port_svr))
        soc.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        msg = ( "SOUR:LIST:FREQ " + ",".join(format(float(v), ".8g") for v in freq_MHz) + "\n" 
              + "SOUR:LIST:POW  " + ",".join(format(float(v), ".8g") for v in amplitude) + "\n"
              + "SOUR:LIST:DWEL " + ",".join(format(float(duration), ".8g") for _ in range(frequency.size)) + "\n" )
        if wait_op > 0:
            msg += "FINISHED?\n"
        msg += "EOT\n"
        soc.sendall(msg.encode("ascii"))
        if wait_op > 0:
            for i_try in range(10):
                buffer = soc.recv(16)
                if "FINISHED\n" in buffer:
                    break
        soc.close()
    except (ConnectionRefusedError):
        print("Connection refused.")

def _read_line(sock):
    chunks = []
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        chunks.append(chunk)
        if b"\n" in chunk:
            break
    return b"".join(chunks).decode("ascii", errors="replace").strip()


def main(ps, send_tcp=0, wait_op=0):
    """Infer the profile and send it to the generator.

    Returns ``(frequency, amplitude, duration)``.
    """
    global N_STEP, R_MIN, R_MAX
    frequency, amplitude, duration = profile_from_ps(ps, R_MIN, R_MAX)
    print(frequency)
    #send_scpi(address, scpi_commands(frequency, amplitude, duration))
    if send_tcp > 0:
        send_rf_info(frequency, amplitude, duration, wait_op)
    return (
        np.ascontiguousarray(frequency, dtype=np.float64),
        np.ascontiguousarray(amplitude, dtype=np.float64),
        float(duration),
    )

if __name__ == "__main__":
    ps = np.linspace(0.1, 0.2, n_step)
    InitModel("actor.pt", 500, -4.0, +4.0)
    main(ps, 1)