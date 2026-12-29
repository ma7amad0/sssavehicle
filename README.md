# Hikvision ANPR Vehicle Entry Notifier (Pushover)

Production-ready Python webhook service that receives ANPR vehicle-entry events from a **Hikvision DS-2CD7A46G0/P-LZHS** camera (firmware `V5.8.20 build 250808`, IP `10.168.201.70`, operating alongside **HikCentral Professional 2.6.0.20240511**) via **Alarm Server (HTTP Listening)** and dispatches **Pushover** notifications with the vehicle snapshot attached.

---

## Features

- **Fast non-blocking camera webhook (`POST /hikvision/event`)**: Immediately returns `HTTP 200 OK` so the camera never blocks or retries, while Pushover delivery executes in a bounded background worker pool.
- **Flexible payload parsing**: Accepts `multipart/form-data` (`anpr.xml` or any XML part + JPEGs), `multipart/mixed`, and raw XML bodies, stripping XML namespaces cleanly.
- **Smart snapshot selection**: Parses `<pictureInfoList>` and part metadata to prefer the full-scene / detection snapshot (`detectionPicture.jpg` / `vehiclePicture.jpg`) over the cropped plate image (`licensePlatePicture.jpg`).
- **Size-safe Pushover attachment**: Attaches JPEG snapshots up to Pushover's 2.5 MB limit (recompresses if optional `pillow` is installed, otherwise drops oversized attachments cleanly without losing the text alert).
- **Filtering & deduplication**: Supports `ALLOWED_CAMERA_IPS`, `FILTER_DIRECTION`, and per-plate monotonic `COOLDOWN_SECONDS` deduplication.
- **Observability & persistence**:
  - Rotating log file (`logs/app.log`) + console output.
  - SQLite audit log (`data/events.db`) storing `timestamp`, `plate`, `direction`, `vehicle_type`, `region`, `camera_ip`, and `pushover_status`.
  - Health endpoint (`GET /health`) returning JSON status and 24-hour / total event counts.
- **Production Windows WSGI**: Served via **Waitress** by default.

---

## Project Structure

```text
.
├── app.py              # Flask webhook server, XML parser, SQLite store, Pushover worker, Waitress entrypoint
├── config.py           # Environment/configuration loader (.env via python-dotenv)
├── .env.example        # Sample environment configuration
├── requirements.txt    # Runtime dependencies (flask, requests, python-dotenv, waitress)
├── test_event.py       # Local simulator sending multipart ANPR XML + dummy JPEGs
├── README.md           # Setup, firewall, Hikvision camera config, and NSSM service guide
├── data/               # Created automatically at runtime (events.db)
└── logs/               # Created automatically at runtime (app.log)
```

---

## 1. Virtual Environment Setup (Windows PowerShell)

```powershell
cd "c:\Users\mohammed.haider.SSSA\Documents\adapy\vehicle Noti"

# Create and activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# Upgrade pip and install dependencies
python -m pip install --upgrade pip
pip install -r requirements.txt
```

> **Note:** If you want automatic JPEG recompression for snapshots larger than 2.5 MB, also run `pip install pillow`. Without Pillow, oversized attachments are cleanly omitted while the text notification is still sent.

---

## 2. Configuration (`.env`)

Copy `.env.example` to `.env` and fill in your Pushover credentials:

```powershell
Copy-Item .env.example .env
notepad .env
```

| Variable | Default | Description |
| --- | --- | --- |
| `PUSHOVER_TOKEN` | *(required)* | Pushover Application API Token |
| `PUSHOVER_USER` | *(required)* | Pushover User Key or Delivery Group Key |
| `LISTEN_HOST` | `0.0.0.0` | Interface to bind (`0.0.0.0` listens on all NICs) |
| `LISTEN_PORT` | `8080` | TCP port for the HTTP listener |
| `ENDPOINT_PATH` | `/hikvision/event` | Webhook POST path configured on the camera |
| `FILTER_DIRECTION` | *(empty)* | Optional comma-separated directions (e.g. `enter` or `enter,forward`). Empty allows all. |
| `FILTER_PLATES` | *(empty)* | Optional comma-separated watched plates (e.g. `DXB-A-48291` or `*48291`). Ignores hyphens/spaces/case; empty allows all. |
| `COOLDOWN_SECONDS` | `5` | Per-plate suppression window in seconds (`0` disables) |
| `PUSHOVER_PRIORITY` | `0` | Pushover priority (`-2` to `2`) |
| `PUSHOVER_SOUND` | *(empty)* | Optional Pushover sound key (e.g. `incoming`, `siren`, `cashregister`, `vibrate`, `none`, or custom sound name). Empty uses default. |
| `ALLOWED_CAMERA_IPS` | `10.168.201.70` | Comma-separated source IP allowlist. Empty allows all IPs. |

---

## 3. Running & Local Testing

### Start the server (Waitress production server)

```powershell
.\.venv\Scripts\python.exe app.py
```

Verify health endpoint:

```powershell
Invoke-RestMethod http://127.0.0.1:8080/health
```

### Simulate a camera ANPR event (`test_event.py`)

> **Important for local testing:** Because `.env` restricts `ALLOWED_CAMERA_IPS=10.168.201.70`, a local `test_event.py` run originates from `127.0.0.1`. Temporarily set `ALLOWED_CAMERA_IPS=10.168.201.70,127.0.0.1` (or clear it) in `.env` during local testing, then restore `ALLOWED_CAMERA_IPS=10.168.201.70` for production.

```powershell
.\.venv\Scripts\python.exe test_event.py
```

Optional flags:

```powershell
.\.venv\Scripts\python.exe test_event.py --plate "DXB-B-99102" --direction enter --vehicle-type suv --country ARE
.\.venv\Scripts\python.exe test_event.py --raw-xml
```

Check `logs\app.log` and `GET /health` afterward to confirm the event was recorded in `data\events.db` and queued to Pushover.

---

## 4. Windows Firewall Rule (TCP 8080)

Run PowerShell **as Administrator** to allow inbound traffic on TCP port `8080` from the camera (`10.168.201.70`):

```powershell
New-NetFirewallRule `
  -DisplayName "Hikvision ANPR Webhook (TCP 8080)" `
  -Direction Inbound `
  -Protocol TCP `
  -LocalPort 8080 `
  -RemoteAddress 10.168.201.70 `
  -Action Allow `
  -Profile Any
```

*(If you also want to test from another LAN host, omit `-RemoteAddress 10.168.201.70` or add the extra IP.)*

---

## 5. Hikvision DS-2CD7A46G0/P-LZHS Configuration (Firmware V5.8.20)

Configuring **Alarm Server (HTTP Listening)** allows the camera (`10.168.201.70`) to push ANPR events directly to this server independently alongside **HikCentral Professional 2.6.0.20240511** (which receives events through its own device connection).

1. Log in to the camera web interface at `http://10.168.201.70`.
2. Navigate to **Configuration > Network > Advanced Settings > Alarm Server** (on some V5.8 views: **Integration Protocol / HTTP Listening**).
3. Configure the Alarm Server destination:
   - **Enable**: Checked
   - **Destination IP / Server Address**: IP address of the Windows machine running this app (on the `10.168.201.x` / reachable subnet)
   - **Protocol**: `HTTP`
   - **Port**: `8080`
   - **URL**: `/hikvision/event`
4. Verify ANPR / Road Traffic event linkage:
   - Navigate to **Configuration > Road Traffic > Detection Configuration** (or **VCA / Vehicle Detection**).
   - Under **Linkage Method**, ensure **Notify Surveillance Center** and **Upload Picture** (full scene / detection picture + plate picture) are enabled so the camera includes both `anpr.xml` and JPEG snapshots in the Alarm Server POST.
5. Click **Save** and verify with a test vehicle pass while watching `logs\app.log`.

> **Direction filtering note:** Different Hikvision firmware builds and lane configurations report `<direction>` as `enter`, `leave`, `forward`, `reverse`, `approach`, `away`, `1`, or `2`. Leave `FILTER_DIRECTION=` blank initially, inspect the actual `direction=...` value logged in `logs\app.log` or `data\events.db`, and then set `FILTER_DIRECTION` to the exact value observed.

---

## 6. Optional: Run as a Windows Service via NSSM

1. Download **NSSM** (Non-Sucking Service Manager) and extract `nssm.exe` (e.g., `C:\Tools\nssm\win64\nssm.exe`).
2. Run PowerShell **as Administrator**:

```powershell
$ServiceName = "HikvisionANPRNotifier"
$ProjectDir  = "c:\Users\mohammed.haider.SSSA\Documents\adapy\vehicle Noti"
$PythonExe   = "$ProjectDir\.venv\Scripts\python.exe"
$NssmExe     = "C:\Tools\nssm\win64\nssm.exe"

& $NssmExe install $ServiceName $PythonExe "app.py"
& $NssmExe set $ServiceName AppDirectory $ProjectDir
& $NssmExe set $ServiceName DisplayName "Hikvision ANPR Pushover Notifier"
& $NssmExe set $ServiceName Description "Receives Hikvision ANPR Alarm Server webhooks and sends Pushover alerts."
& $NssmExe set $ServiceName Start SERVICE_AUTO_START
& $NssmExe set $ServiceName AppStdout "$ProjectDir\logs\service_stdout.log"
& $NssmExe set $ServiceName AppStderr "$ProjectDir\logs\service_stderr.log"
& $NssmExe set $ServiceName AppRotateFiles 1
& $NssmExe set $ServiceName AppRotateBytes 5242880

& $NssmExe start $ServiceName
Get-Service $ServiceName
```

To restart or stop the service later:

```powershell
nssm restart HikvisionANPRNotifier
nssm stop HikvisionANPRNotifier
```

---

## 7. Troubleshooting `[WinError 10013]` on Windows

If startup fails with `PermissionError: [WinError 10013] An attempt was made to access a socket in a way forbidden by its access permissions`, port `8080` is either already held by another service (such as IIS / `http.sys` PID `4` or HikCentral) or reserved in Windows' excluded port range.

Check what is using or reserving the port:

```powershell
Get-NetTCPConnection -LocalPort 8080 -ErrorAction SilentlyContinue
netsh interface ipv4 show excludedportrange protocol=tcp
```

To avoid interfering with existing IIS/Windows services, set an unused port in `.env` (for example `LISTEN_PORT=8081`), update your Windows Firewall rule (`-LocalPort 8081`), and set the camera's **Alarm Server Port** to `8081`.

---

## 8. Ubuntu Server Deployment (Coexisting with Existing Running Servers)

### A. Push to Git (from Windows)

`.gitignore` already excludes `.env`, `.venv/`, `data/`, `logs/`, and `__pycache__/`.

```powershell
git remote add origin <YOUR_GIT_REPO_URL>
git push -u origin main
```

### B. Check Used Ports on Ubuntu First

Because your Ubuntu server already runs other services, inspect listening ports before choosing `LISTEN_PORT`:

```bash
ss -tulpn
```

Pick an unused port (for example `8085` or `8090`).

### C. Clone & Install on Ubuntu

```bash
sudo apt update && sudo apt install -y git python3-venv python3-pip
sudo mkdir -p /opt/hikvision-anpr
sudo chown "$USER:$USER" /opt/hikvision-anpr

git clone <YOUR_GIT_REPO_URL> /opt/hikvision-anpr
cd /opt/hikvision-anpr

python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

cp .env.example .env
nano .env
```

### D. Choose How to Expose the Endpoint Alongside Existing Servers

#### Option 1 — Direct Dedicated Port (Recommended for LAN Camera)

Bind Waitress directly on an unused port (e.g., `8090`):

- In `.env`:
  ```env
  LISTEN_HOST=0.0.0.0
  LISTEN_PORT=8090
  ALLOWED_CAMERA_IPS=10.168.201.70
  TRUST_PROXY_HEADERS=false
  ```
- Open the port in UFW for the camera only (if UFW is active: `sudo ufw status`):
  ```bash
  sudo ufw allow from 10.168.201.70 to any port 8090 proto tcp
  ```
- Point the Hikvision camera's **Alarm Server** to the Ubuntu server IP and port `8090`, path `/hikvision/event`.

#### Option 2 — Behind an Existing Nginx Reverse Proxy (No Extra Public Port)

If your Ubuntu server already exposes Nginx on port `80` or `443` and you want to route `/hikvision/event` through it:

- In `.env` (bind loopback only and trust local proxy headers so `ALLOWED_CAMERA_IPS` still sees `10.168.201.70`):
  ```env
  LISTEN_HOST=127.0.0.1
  LISTEN_PORT=8090
  ALLOWED_CAMERA_IPS=10.168.201.70
  TRUST_PROXY_HEADERS=true
  ```
- Add inside your existing Nginx `server { ... }` block (or a dedicated LAN HTTP server block):
  ```nginx
  location /hikvision/event {
      client_max_body_size 10m;
      proxy_pass http://127.0.0.1:8090/hikvision/event;
      proxy_http_version 1.1;
      proxy_set_header Host $host;
      proxy_set_header X-Real-IP $remote_addr;
      proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
      proxy_read_timeout 10s;
  }
  ```
- Validate and reload Nginx without interrupting running sites:
  ```bash
  sudo nginx -t && sudo systemctl reload nginx
  ```

### E. Verify Locally on Ubuntu

```bash
cd /opt/hikvision-anpr
.venv/bin/python app.py
```

In a second terminal (temporarily include `127.0.0.1` in `ALLOWED_CAMERA_IPS` if testing locally, then restore `10.168.201.70`):

```bash
cd /opt/hikvision-anpr
.venv/bin/python test_event.py
curl -s http://127.0.0.1:8090/health
```

### F. Run as a Background `systemd` Service

Use the provided [deploy/hikvision-anpr.service](deploy/hikvision-anpr.service) unit (adjust `User`/`Group` or `WorkingDirectory` if needed, and ensure that user owns `/opt/hikvision-anpr/data` and `/opt/hikvision-anpr/logs`):

```bash
sudo chown -R www-data:www-data /opt/hikvision-anpr
sudo cp /opt/hikvision-anpr/deploy/hikvision-anpr.service /etc/systemd/system/hikvision-anpr.service
sudo systemctl daemon-reload
sudo systemctl enable --now hikvision-anpr
sudo systemctl status hikvision-anpr
sudo journalctl -u hikvision-anpr -f
```
