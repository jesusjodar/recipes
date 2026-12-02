# Inkling 2 Mini on a single RTX 3060

The daily driver is OpenCode Build with `inkling-2-mini-fast#interactivo`. A Linux PC serves the model and a Mac connects over Tailscale. The gateway loads one backend on demand, serializes generation and releases the GPU after 60 idle seconds. Listing models leaves the GPU idle.

| | Fast · daily driver | 96K · fallback |
|---|---|---|
| Engine and weights | NInfer-all, GSQ-RCO IQ2_S, bundled DFlash2 | ExLlamaV3, Grant 2.5 bpw EXL3, bundled DFlash2 |
| OpenCode input / output budgets | 196,608 / 65,536 tokens | 81,792 / 16,384 tokens |
| Engine context | 262,144 tokens | 98,304 tokens |
| Default effort for this setup | Interactive, low effort, 256 thinking tokens, temperature 0.15 | Medium |
| Cache | RK4V4, per-pass loop KV, 4,480 MiB GPU expert cache, 2 GiB prompt cache surviving backend unload | Shared loop cache, 4-bit keys and 3-bit values |

The budgets include prompt and tool overhead. The fast profile retrieved an identifier from 83,242 input tokens. The configured output ceiling is separate from the lengths generated in the trials. The selected DFlash2 configuration proposes up to seven tokens, stops at confidence 0.85 and also looks for four-token matches in the existing context.

## Launch the fast backend

Measured on Linux with a Ryzen 5 5600X, 32 GiB RAM, RTX 3060 12 GiB (SM86), driver 620.73.04 and NInfer CUDA 13.4. The tested build was `2026-12-02.1`. Its source is pinned below. For an exact rebuild follow the Linux build guide at that commit and select SM86. Set `NINFER_DIR` to the directory containing the resulting `ninfer-serve` executable. For a release bundle use the extracted directory containing both the executable and `backends/cuda13`. [Pinned build guide](https://github.com/iamwavecut/ninfer-all/blob/d5af4f38be41384ad13444aa26b2bc1dd5a12eb6/docs/build-linux.md)

```bash
export NINFER_DIR=/absolute/path/to/ninfer
./recipes download inkling
./recipes serve inkling --print-command --port 19390
./recipes serve inkling --port 19390
```

The download verifies the pinned 10,472,926,720-byte artifact by SHA-256. It includes the drafter. The launcher binds to Linux loopback and uses the original expert profile. The API model identifier is `inkling-2-mini-fast`. Stop this foreground run before starting the on-demand services. [Weights](https://huggingface.co/WaveCut/Inkling-2-Mini-GSQ-RCO-IQ2_S-NInfer-v3/tree/9f6294a755b91687b74a88231ed4e4133624ce3c) · [Launch parameters and digest](../profiles/inkling.json)

## Serve OpenCode over Tailscale

The supplied systemd user units assume the checkout lives at `~/.local/share/recipes`. On the Linux host, sign in to Tailscale, install the gateway dependencies and generate a local bearer key once.

```bash
cd ~/.local/share/recipes
python3 -m venv .runtime/inkling-gateway
.runtime/inkling-gateway/bin/pip install 'aiohttp>=3.12,<4'
install -d -m 700 ~/.config/recipes
(umask 077; set -C; openssl rand -hex 32 > ~/.config/recipes/inkling.key)
# Use the same absolute NINFER_DIR as in the foreground test.
printf 'NINFER_DIR=%s\n' "$NINFER_DIR" > ~/.config/recipes/inkling.env
mkdir -p ~/.config/systemd/user
install -m 644 clients/inkling/recipes-inkling-*.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now recipes-inkling-gateway.service
curl -fsS -H "Authorization: Bearer $(cat ~/.config/recipes/inkling.key)" \
  "http://$(tailscale ip -4):8180/v1/models"
```

On the Mac, merge the [OpenCode v2 provider and Build settings](../clients/inkling/opencode-v2.json) into the existing configuration. Replace `YOUR-LINUX-HOST` with the Linux host's MagicDNS name and the key placeholder with the locally generated key. Run `opencode reload` and open a new Build session. The provider display name is editable. The model IDs route requests to Linux.

**Optional 96K fallback.** The reference machine has a separate, authenticated `inkling-agent.service` serving the Grant model on loopback port 18181. The fast installation above is self-contained. To connect an existing compatible fallback, add `INKLING_96K_KEY_FILE=/absolute/path/to/backend-key` to `inkling.env` and restart the gateway. Otherwise remove the 96K entry from the example client. [Fallback weights and drafter](https://huggingface.co/grant-ai/Inkling-2-Mini-EXL3)

### Reproduce the optional fallback

The [EXL3 adapter](../clients/inkling/exl3) includes the host-side conversion script, packed vocabulary projection, DFlash2 hookup and HTTP server from the reference machine. Use Python 3.12 and a CUDA development toolchain compatible with PyTorch 2.10.0+cu128. On the reference host the engine was [ExLlamaV3 at 58ae302](https://github.com/turboderp-org/exllamav3/tree/58ae302767e128f24b1debfc70e67a0d36159de4). The model files came from [Grant revision 4817f55](https://huggingface.co/grant-ai/Inkling-2-Mini-EXL3/tree/4817f55213852ac0d34f18c6d289dec8ddef07d2).

From the repository root on Linux, prepare the optional backend in its own directory. The conversion retains the original weights and writes the CUDA layout alongside them.

```bash
ROOT="$PWD"
mkdir -p .runtime/inkling-exl3
cp clients/inkling/exl3/*.py .runtime/inkling-exl3/
cd .runtime/inkling-exl3
uv venv --python 3.12 --seed .venv
. .venv/bin/activate
pip install torch==2.10.0 --index-url https://download.pytorch.org/whl/cu128
pip install setuptools wheel ninja packaging jinja2 safetensors==0.8.0 fastapi==0.165.0 uvicorn==0.55.0 huggingface_hub
git clone https://github.com/turboderp-org/exllamav3 engine
git -C engine checkout --detach 58ae302767e128f24b1debfc70e67a0d36159de4
TORCH_CUDA_ARCH_LIST=8.6 pip install --no-build-isolation ./engine
hf download grant-ai/Inkling-2-Mini-EXL3 --revision 4817f55213852ac0d34f18c6d289dec8ddef07d2 --local-dir grant
python prepare.py
(umask 077; set -C; openssl rand -hex 32 > agent.key)
printf 'INKLING_96K_KEY_FILE=%s/agent.key\n' "$PWD" >> ~/.config/recipes/inkling.env
install -m 644 "$ROOT/clients/inkling/inkling-agent.service" ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user restart recipes-inkling-gateway.service
```

The published fallback settings were deployed on the reference host. The clean-install sequence above has not been rerun from an empty CUDA environment.

## What the measurements mean

Each profile ran the same two OpenCode tasks twice in cold and warm states. The cold total includes backend startup. The warm run reuses the loaded model and matching prompt prefix. The allocation task had 14 checks and the p-limit regression had 22. Generation rates below are medians across the eight sessions, including reasoning tokens.

| Profile | Median OpenCode generation | Total time, eight sessions | Sessions passing every check |
|---|---:|---:|---:|
| Previous, six drafts, threshold 0.70, three-token matches | 92.42 tok/s | 224.16 s | 8/8 |
| Selected, seven drafts, threshold 0.85, four-token matches | 98.15 tok/s | 201.78 s | 8/8 |
| Seven drafts, threshold 0.85, context lookup off | 101.75 tok/s | 213.20 s | 7/8 |

The selected profile reached 101.35 tok/s in a separate six-sample short-code benchmark. The production Build check passed 14/14 in 20.89 s at 97.97 tok/s. All three profiles used the same target weights. These timings distinguish engine decode from the time spent reading files, editing and running tools. [Sweep](../evidence/inkling/inkling-dflash2-barrido.csv) · [Per-session results](../evidence/inkling/inkling-dflash2-opencode.csv) · [Confirmation and production check](../evidence/inkling/inkling-dflash2-verificacion.json)
