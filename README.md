# RoboKube Node Agent

Edge node runtime and Hardware Abstraction Layer (HAL) daemon for **RoboKube**.

Runs on Linux robot nodes (for example ARM/x86 single-board computers and hosts, with Windows support for local UVC camera development) to discover attached hardware, apply declarative manifests from the control plane, stream telemetry and LiveKit video, and translate high-level commands into hardware signals.

## Architecture

- `src/robokube_node_agent/agent.py` — main control loop, control-plane registration/sync, manifest lifecycle, command dispatch (`set_mode`, `set_targets`, `set_zero`, `set_control`, `run_action`, `set_io`).
- `src/robokube_node_agent/discovery.py` — local hardware & capability discovery:
  - CAN interfaces (`/sys/class/net/can*`) and bus scan
  - USB cameras (V4L2 on Linux, DirectShow on Windows)
  - GPIO character chips (`/dev/gpiochip*` via Linux ioctl ABI)
  - Supported firmware protocol schemas (`supportedProtocols`)
- `src/robokube_node_agent/hal/transports/can.py` — shared SocketCAN bring-up (`can0`), `CanTransport` with TX buffer backoff, and `CanBusMux` (per-actuator firmware dispatch on a shared CAN socket).
- `src/robokube_node_agent/hal/protocols/` — per-firmware CAN translators (e.g. `berkeley_recoil_can.py`) declaring schema primitives (`number_in`, `enum_in`, `action`, `number_out`, `text_out`) and REP-103 / `ros2_control` semantics.
- `src/robokube_node_agent/hal/drivers/gpio_pin.py` — Linux `/dev/gpiochip*` IO channel (`digital_out`, `digital_in`) via `gpiod` or `libgpiod` CLI fallback.
- `src/robokube_node_agent/relay.py` — LiveKit WebRTC camera publisher.

## Setup (Linux)

### 1. System dependencies

```bash
sudo apt update
sudo apt install -y python3-venv can-utils ffmpeg python3-libgpiod
```

### 2. Python environment

```bash
python3 -m venv .venv --system-site-packages
source .venv/bin/activate
pip install -e ".[all]"
```

*(Use `--system-site-packages` if `python3-libgpiod` is installed via `apt`.)*

### 3. Configuration & Run

```bash
cp .env.example .env
# Fill in ROBOKUBE_SERVER_URL, ROBOKUBE_TENANT_ID, ROBOKUBE_REGISTRATION_SECRET, ROBOKUBE_NODE_ID

.venv/bin/node-agent
```

To enable verbose logs:

```bash
ROBOKUBE_LOG_LEVEL=INFO .venv/bin/node-agent
```

*(Legacy entrypoint `.venv/bin/robokube-worker` is kept as an alias.)*
