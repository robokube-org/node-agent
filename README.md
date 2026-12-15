# RoboKube Worker

Universal thin hardware edge agent for Ubuntu / Orange Pi / WSL.

## Quick Start (WSL / Ubuntu)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
cp .env.example .env
robokube-worker
```

For real hardware (CAN + USB cameras):

```bash
pip install -e ".[all]"
```

