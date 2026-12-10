# Oracle Cloud Always Free Deployment Guide (ARM64)

> Status: **deployment configuration prepared** — nothing has been deployed.
> Target: a single Oracle Cloud **Always Free** ARM (Ampere A1) VM running the
> entire stack in Docker Compose with persistent data on the host disk.

## 1. Oracle account requirements

- A (free-tier) Oracle Cloud account. **Always Free resources never expire**
  and remain free for the life of the account, even after upgrade to Pay As
  You Go (PAYG upgrade is optional but recommended by Oracle to get better
  A1 capacity availability; Always Free limits still apply).
- A credit/debit card is required at signup for identity verification.

## 2. Always Free VM requirements

| Resource | Requirement | Always Free allowance |
|---|---|---|
| Shape | `VM.Standard.A1.Flex` (ARM) | 4 OCPUs + 24 GB RAM total (up to 2 VMs) |
| Recommended split | **one VM: 2 OCPU / 12 GB RAM** | within free quota |
| Boot volume | ≥ 60 GB OS | 200 GB total block storage free |
| Extra block volume | 50–100 GB mounted at `/opt/ama/data` | included in the 200 GB |
| OS image | **Ubuntu 22.04/24.04 LTS (aarch64)** | free |
| Outbound transfer | 10 TB/month free | ample |

If you hit "out of host capacity" when creating the A1 instance, retry
periodically or try another availability domain — a well-known Always Free quirk.

## 3. ARM64 architecture

The A1 VM is `aarch64`. All images used are official multi-arch
(`linux/arm64`): `python:3.11-slim`, `node:20-slim`, `caddy:2`.

**Dependency verification result (PyPI, latest releases):**

| Package | ARM64 status |
|---|---|
| `ctranslate2` (whisper runtime) | ✅ `manylinux_2_27_aarch64` wheels (cp311) |
| `torch` | ✅ `manylinux_2_28_aarch64` wheels (cp311) |
| `onnxruntime` (chromadb dep) | ✅ `manylinux_2_28_aarch64` wheels |
| `chromadb` | ✅ `manylinux2014_aarch64` wheels |
| `tokenizers` / `numpy` etc. | ✅ aarch64 wheels |
| `faster-whisper`, `pyannote.audio`, `sentence-transformers` | ✅ pure Python (platform-independent) |
| `ffmpeg` | ✅ Ubuntu arm64 repo package |

No x86 emulation, no source builds required. Full functionality retained:
local faster-whisper STT, pyannote diarization, ChromaDB RAG, SQLite.

## 4–5. VM setup & Docker installation

```bash
ssh -i <key> ubuntu@<VM_PUBLIC_IP>
sudo apt-get update && sudo apt-get -y upgrade
sudo apt-get -y install git curl
curl -fsSL https://get.docker.com | sudo sh     # supports arm64
sudo usermod -aG docker ubuntu && newgrp docker
docker version    # confirm client+server, linux/arm64
```

## 6. Firewall ports

Open in BOTH layers:

1. **OCI Console** → VCN → Security List (or NSG): ingress TCP **80** and
   **443** from `0.0.0.0/0`; keep TCP 22 restricted to your IP.
2. **VM iptables** (Ubuntu OCI images ship restrictive rules):

```bash
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
sudo netfilter-persistent save
```

Nothing else is exposed — Caddy is the only published service; the app is
reachable only on the internal compose network.

## 7. Persistent disk setup

All mutable data lives on the host at `/opt/ama/data` (put it on the extra
block volume so the boot volume doesn't limit recordings):

```bash
# After attaching the block volume as /dev/sdb:
sudo mkfs.ext4 -F /dev/sdb            # ONLY on first attach, empty volume!
sudo mkdir -p /opt/ama/data
echo '/dev/sdb /opt/ama/data ext4 defaults,_netdev,nofail 0 2' | \
  sudo tee -a /etc/fstab
sudo mount -a
```

Inside containers this appears as `/data`: `/data/local.db`,
`/data/storage/{recordings,processed,emails,chroma}`. No production data is
stored in any container filesystem.

## 8–9. Environment variables & secrets

```bash
git clone https://github.com/preethamofficial/Ai-Meeting-Assistant.git
cd Ai-Meeting-Assistant/deploy
cp .env.production.example .env.production
chmod 600 .env.production
nano .env.production   # set DOMAIN, ADMIN_PASSWORD, SECRET_KEY,
                       # GEMINI_API_KEY, HF_TOKEN
```

Secrets exist only in `.env.production` on the VM (mode 600) and reach the
app via compose `env_file`. They are never committed and never baked into
images. The required pyannote model gates (`speaker-diarization-3.1` +
`segmentation-3.0`) are already accepted by the configured HF account.

## 10–11. Compose startup & migrations

```bash
docker compose up -d --build      # first build ~10-20 min (torch layer)
docker compose logs -f app        # alembic migrations run automatically at boot
docker compose ps                 # both services healthy?
```

Migrations run inside the app container before uvicorn starts (alembic
upgrade head against `/data/local.db`). Never run more than ONE app replica —
SQLite is single-writer.

## 12–13. HTTPS + domain finding

Caddy obtains/renews a Let's Encrypt certificate automatically for `$DOMAIN`.

**IMPORTANT:** Let's Encrypt does not issue certificates for bare public IPs,
so HTTPS requires a hostname — but no purchase is needed: create a free
subdomain at https://www.duckdns.org (e.g. `yourteam.duckdns.org`), point it
at the VM's public IP, and set `DOMAIN=yourteam.duckdns.org`. Raw-IP HTTP
works for smoke checks, but login cookies are `Secure`, so **login requires
the HTTPS domain**.

## 14–21. Smoke-test checklist

```bash
BASE=https://yourname.duckdns.org
curl -s $BASE/api/health          # 14: status ok; whisper/diarization/chroma true
# 15: login via UI with ADMIN_PASSWORD (or POST /api/auth/login)
# 16–17: upload a short WAV → transcript appears
# 18: transcript shows multiple speaker labels
# 19: summary + action items generated (Gemini)
# 20: chat/search over the meeting returns cited chunks (Chroma round-trip)
# 21: docker compose restart app → meetings/recordings/chat survive (/data)
```

First request after cold start is slow while models load (~1–3 min).

## 22. Backup recommendations

```bash
sudo sqlite3 /opt/ama/data/local.db ".backup '/tmp/local.db.bak'"   # hot DB backup
tar czf /opt/ama/backups/ama-$(date +%F).tar.gz -C /opt/ama/data .   # full snapshot
```

Copy archives off-box periodically (OCI Object Storage free tier: 10 GB).

## 23. Troubleshooting

| Symptom | Fix |
|---|---|
| Caddy gets no certificate | DNS not propagated / port 80 blocked in Security List or iptables |
| Login fails over HTTP | Cookies are `Secure`; must use the HTTPS domain |
| `diarization_available:false` | Wrong/expired HF_TOKEN or model gates not accepted |
| OOM during transcription | Keep `TRANSCRIBE_DIARIZE_CONCURRENT=false`; drop to `WHISPER_MODEL=base` |
| "Meetings (0)" after rebuild | Data dir not mounted — check the volume line in compose |
| Upload fails mid-transfer | Check `MAX_UPLOAD_MB`; Caddy has no default body limit |
| "Out of host capacity" creating VM | A1 shortage: retry later / other AD / optional PAYG upgrade |

