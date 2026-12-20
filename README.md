# Vani — Nepal Police & Emergency Services SIP PBX

**Vani** is a lightweight, containerized SIP PBX and sequential call-distribution system built for **Nepal Police (`100`)** and emergency services (**`101` Fire, `102` Ambulance, `103` Traffic**).

## Key Features
- **Real SIP PBX (Asterisk PJSIP)**: Supports hardware IP phones (Yealink, Grandstream, Cisco, Fanvil) and softphones (Linphone, Zoiper) over LAN/WAN, plus external SIP trunks.
- **Sequential Hunt-Group Failover**:
  - Incoming calls to `100` (or `101`, `102`, `103`) ring **Phone 1 → Phone 2 → Phone 3 → ...** in priority order.
  - If **Phone 1** is busy or talking, the call **immediately** routes to **Phone 2**.
  - If **Phone 2** is talking, it routes to **Phone 3**, and so on.
- **Simple Web Dashboard (`http://localhost:8080`)**:
  - Live phone status (`IDLE`, `RINGING`, `TALKING / BUSY`, `OFFLINE`).
  - Add/remove IP phones and reorder hunt-group priority (`↑` / `↓`).
  - Built-in **Incoming Call Simulator** & **Local SIP UDP Engine** so you can test locally without physical IP phones or a SIP trunk.
  - Auto-generates and reloads Asterisk `pjsip.conf` and `extensions.conf`.
- **Containerized (Low Laptop Load)**: Single lightweight Docker container (`Asterisk` + `Python 3` stdlib) with persistent SQLite volume.

---

## Quick Start (Local Test Mode — No Docker or IP Phones Needed)

```bash
chmod +x vani.sh
./vani.sh local
```
Open **http://localhost:8080** in your browser:
1. Click **Simulate Incoming Call** (to `100 - Nepal Police Control`).
2. **Phone 1 (`1001`)** answers and becomes `TALKING / BUSY`.
3. Click **Simulate Incoming Call** again — Vani automatically skips Phone 1 and routes to **Phone 2 (`1002`)**!
4. Click **Simulate Incoming Call** a third time — Vani routes to **Phone 3 (`1003`)**!

You can also test with real SIP UDP packets:
```bash
python3 tests/sip_test_client.py --port 5062
```

---

## Quick Start (Docker Container — Production / Low Load)

```bash
./vani.sh docker-build
./vani.sh docker-up
```
- **Web Dashboard**: `http://<server-ip>:8080`
- **SIP Server (UDP/TCP)**: `<server-ip>:5060`
- **Stop Container**: `./vani.sh docker-down`
- **View Logs**: `./vani.sh docker-logs`

*(Or with Docker Compose: `docker compose up -d --build`)*

---

## Connecting Physical IP Phones (Yealink / Grandstream / Linphone)
1. Open the Vani Web UI (`http://<server-ip>:8080`).
2. Check an extension card (e.g. `1001`, password `vani1001`) or add a new phone.
3. On your IP phone's web admin page, enter:
   - **SIP Server / Registrar**: `<your-linux-ip>` (Port `5060` in Docker, or `5062` in local mode)
   - **Username / Auth ID**: `1001`
   - **Password**: `vani1001`
4. Dial `100` from any registered phone or incoming trunk to test sequential failover!

---

## Run Automated Tests

```bash
./vani.sh test
```
