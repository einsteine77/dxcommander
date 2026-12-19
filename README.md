# DX Commander

A Discord bot that connects to a DX cluster and posts live DX spots into your Discord server: DXCC entity, flag, CQ/ITU zones, distance and bearing from your grid, and one-click QRZ / HamQTH / DXHeat lookups.

Built for amateur radio clubs and DX groups that want a cluster feed in Discord that just keeps running.

## Features

- **Live spot feed** from any DXSpider / AR-Cluster / CC Cluster telnet node
- **Rich embeds** — frequency, band, mode, DXCC entity and flag, continent, CQ/ITU zone, Maidenhead grid (when present in the comment)
- **Distance and bearing** from your home grid, short path and long path
- **Separate digital channel** — FT8, FT4, RTTY, PSK, etc. can go to their own channel
- **Personal alerts** — members set alerts by callsign, DXCC entity, band, mode, spotter or comment text and get @mentioned when a match appears
- **Duplicate suppression** — repeat spots of the same call/band/mode are filtered for a configurable window
- **SQLite spot log** — every spot is stored and searchable with slash commands
- **Self-healing cluster connection**
  - TCP keepalive and an idle watchdog detect silently dropped (half-open) links in about 2 minutes
  - automatic failover to backup clusters
  - automatic fail-back to your primary cluster after it recovers

## Slash commands

| Command | What it does |
|---|---|
| `/dx_recent [limit]` | Last 1–10 spots |
| `/dx_call <callsign>` | Recent spots of a callsign |
| `/dx_info <callsign>` | DXCC entity, prefix, zones, distance and bearing |
| `/alert_add <kind> <value>` | Add a personal alert (callsign, DXCC/entity, band, mode, spotter, comment text) |
| `/alert_list` | List your alerts |
| `/alert_remove <id>` | Remove one of your alerts |
| `/cluster_status` | Connected node, last spot age, reconnect count |
| `/bot_status` | Stored spot count and cluster up/down |

All command replies are ephemeral (only the person who ran the command sees them).

## Requirements

- Linux server or Raspberry Pi with Python 3.10+ (tested on Debian 13 / Python 3.13)
- A Discord bot application and a server where you can add it
- A licensed amateur radio callsign (DX clusters require one to log in)

## 1. Create the Discord bot

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and click **New Application**.
2. Open **Bot**, click **Reset Token**, and copy the token. You'll put it in `.env`. Keep it secret.
3. No privileged intents are needed. Leave Message Content, Server Members and Presence off.
4. Open **OAuth2 → URL Generator**:
   - Scopes: `bot`, `applications.commands`
   - Bot permissions: **View Channels**, **Send Messages**, **Embed Links**
5. Open the generated URL and add the bot to your server.
6. In Discord, turn on **Settings → Advanced → Developer Mode**, then right-click to **Copy ID** for:
   - your server (guild ID)
   - the spots channel, and optionally a digital-modes channel and an alerts channel

Make sure the bot's role can see and post in those channels. A `403 Missing Access` error in the log means it can't.

## 2. Install

```bash
# System user and folders
sudo useradd --system --home /opt/dxcommander --shell /usr/sbin/nologin dxcommander
sudo mkdir -p /opt/dxcommander/data

# Code
sudo git clone https://github.com/einsteine77/dxcommander.git /opt/dxcommander/app

# Python virtual environment
sudo apt install -y python3-venv
sudo python3 -m venv /opt/dxcommander/venv
sudo /opt/dxcommander/venv/bin/pip install -r /opt/dxcommander/app/requirements.txt

# DXCC country file (maintained by AD1C at country-files.com)
sudo curl -fsSL -o /opt/dxcommander/data/cty.dat https://www.country-files.com/cty/cty.dat

# Configuration
sudo cp /opt/dxcommander/app/.env.example /opt/dxcommander/.env
sudo nano /opt/dxcommander/.env
sudo chmod 600 /opt/dxcommander/.env

sudo chown -R dxcommander:dxcommander /opt/dxcommander
```

## 3. Configure

Edit `/opt/dxcommander/.env`. Every setting is documented in [`.env.example`](.env.example).

| Setting | Required | Description |
|---|---|---|
| `DISCORD_TOKEN` | ✅ | Bot token from the Developer Portal |
| `DISCORD_GUILD_ID` | ✅ | Your server ID |
| `DISCORD_SPOTS_CHANNEL_ID` | ✅ | Channel for spots |
| `DISCORD_DIGITAL_CHANNEL_ID` | | Channel for digital-mode spots (defaults to spots channel) |
| `DISCORD_ALERTS_CHANNEL_ID` | | Channel for alert @mentions (defaults to spots channel) |
| `DX_CALLSIGN` | ✅ | Your callsign, used to log in to the cluster |
| `HOME_GRID` | | Your Maidenhead grid, e.g. `FN02`, for distance and bearing |
| `DX_CLUSTER_1` | | Primary cluster `host:port` |
| `DX_CLUSTER_2`, `DX_CLUSTER_3` | | Backup clusters |
| `DX_DUP_SECONDS` | | Duplicate window, default `120` |
| `DX_MIN_POST_INTERVAL` | | Seconds between posts, default `1.0` |
| `DX_IDLE_SECONDS` | | Idle time before probing the cluster, default `300` |
| `DX_FAILBACK_SECONDS` | | Time on a backup before retrying the primary, default `1800` |

**Picking a cluster:** choose a node near you. Many nodes filter spots by region. For example, W1NR (`usdx.w1nr.net:7300`) only shows spots from spotters in CQ zones 2–8 (North America), which keeps the feed relevant for NA stations. A worldwide node will be much busier.

## 4. Run as a service

```bash
sudo cp /opt/dxcommander/app/dxcommander.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dxcommander
sudo systemctl status dxcommander --no-pager
```

Watch the log:

```bash
journalctl -u dxcommander -f
```

A healthy start looks like:

```
[discord] synced 8 guild commands
[discord] logged in as DX Commander#1234
[dxcc] loaded 346 CTY entities
[cluster] connecting to usdx.w1nr.net:7300
[cluster] TCP connected: usdx.w1nr.net:7300
[cluster] DX de K0DG:      21075.4  7Q2TB                                       2124Z
```

## How the connection stays up

DX cluster telnet sessions sometimes die silently. A NAT timeout or a node restart can leave the socket looking open while no data arrives. Without protection, a bot sits "online" in Discord and never posts again.

DX Commander handles this in layers:

1. **TCP keepalive** probes an idle connection and raises an error if the far end is gone.
2. **Idle watchdog**: if nothing arrives for `DX_IDLE_SECONDS`, the bot sends a newline to the node. No reply within 60 seconds means the link is dead and the bot reconnects.
3. **Failover**: when a connection fails, the bot moves to the next cluster in the list, with backoff from 5 to 60 seconds.
4. **Fail-back**: when running on a backup, the bot retries the primary every `DX_FAILBACK_SECONDS`.
5. **Post timeout**: each Discord post has a 60-second limit, so one stuck post can't stall the feed.
6. **systemd** `Restart=always` covers hard crashes.

What it looks like in the log when a link drops:

```
[cluster] usdx.w1nr.net:7300 failed: TimeoutError(110, 'Connection timed out')
[cluster] connecting to dxc.hamserve.uk:7300
[cluster] TCP connected: dxc.hamserve.uk:7300
...
[cluster] failing back to primary usdx.w1nr.net:7300 (1800s on backup dxc.hamserve.uk:7300)
```

## Updating

```bash
cd /opt/dxcommander/app && sudo -u dxcommander git pull
sudo /opt/dxcommander/venv/bin/pip install -r requirements.txt
sudo systemctl restart dxcommander
```

Refresh `cty.dat` now and then. AD1C updates it before major contests and DXpeditions.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `[config] ... is required` and exit | A required setting is missing from `.env` |
| `CTY file not found` | Download `cty.dat` to the path in `DX_CTY` |
| `403 Forbidden (50001): Missing Access` | The bot can't see or post in a channel. Check channel permissions for its role |
| `Forbidden control character detected in headers` | The token in `.env` has a stray character or line break. Re-paste it on one line |
| Slash commands don't appear | Wrong `DISCORD_GUILD_ID`, or the bot was invited without the `applications.commands` scope |
| No spots, cluster shows a login prompt | `DX_CALLSIGN` is missing or the node rejected it. Some nodes require registration |
| Many `[87B blob data]` lines in journald | Old version. Update; control characters are now stripped |

## License

MIT. See [LICENSE](LICENSE).

73 de N2UGS

---

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20me%20a%20coffee-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/jmedinacs)
