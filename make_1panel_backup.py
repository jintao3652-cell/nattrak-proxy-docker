#!/usr/bin/env python3
"""Generate a container backup package compatible with 1Panel's container import.

1Panel expects:
  <archive>.tar.gz
  └── <archive-basename>/
      ├── inspect.json   (docker inspect response, single object)
      ├── meta.json      (containerBackupMeta)
      ├── network.json   (optional)
      └── mounts/...     (bind/volume data)
"""

import io
import json
import os
import tarfile

ROOT = os.path.dirname(os.path.abspath(__file__))
ARCHIVE_NAME = "nattrak-proxy-docker-20261209"
OUT = os.path.join(ROOT, ARCHIVE_NAME + ".tar.gz")

CONTAINER_NAME = "nattrak-proxy-docker"
IMAGE = "python:3.13-alpine"
HOST_APP_PATH = "/opt/nattrak-proxy-docker/app.py"  # where 1Panel writes app.py on the target
CONTAINER_APP_PATH = "/app/app.py"
HOST_DATA_PATH = "/opt/nattrak-proxy-docker/data"
CONTAINER_DATA_PATH = "/app/data"

env = [
    "TZ=Asia/Shanghai",
    "PYTHONUNBUFFERED=1",
    "UPSTREAM_URL=https://api.flycharts.app/track",
    "FAA_NAT_URL=https://nms.aim.faa.gov/datanat/nat.json",
    "VATSIM_NAT_URL=https://nattrak.vatsim.net/api/tracks",
    "ACCESS_TOKEN=admin123456",
    "PORT=1674",
    "FETCH_MINUTE=0",
    "RETRY_INTERVAL=60",
    "NAT_CACHE_FILE=/app/data/nat_cache.json",
]

config = {
    "Image": IMAGE,
    "Env": env,
    "Cmd": ["python", CONTAINER_APP_PATH],
    "WorkingDir": "/app",
    "ExposedPorts": {"1674/tcp": {}},
    "Labels": {},
    "AttachStdin": False,
    "AttachStdout": False,
    "AttachStderr": False,
    "Tty": False,
}

host_config = {
    "Binds": [
        f"{HOST_APP_PATH}:{CONTAINER_APP_PATH}:rw",
        f"{HOST_DATA_PATH}:{CONTAINER_DATA_PATH}:rw",
    ],
    "PortBindings": {"1674/tcp": [{"HostIp": "0.0.0.0", "HostPort": "1674"}]},
    "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
    "NetworkMode": "bridge",
    "Privileged": False,
    "AutoRemove": False,
    "PublishAllPorts": False,
    "ReadonlyRootfs": False,
}

mount = {
    "Type": "bind",
    "Source": HOST_APP_PATH,
    "Destination": CONTAINER_APP_PATH,
    "Mode": "rw",
    "RW": True,
    "Propagation": "rprivate",
}

data_mount = {
    "Type": "bind",
    "Source": HOST_DATA_PATH,
    "Destination": CONTAINER_DATA_PATH,
    "Mode": "rw",
    "RW": True,
    "Propagation": "rprivate",
}

inspect = {
    "Id": "nattrak-proxy-1panel-import",
    "Name": "/" + CONTAINER_NAME,
    "Created": "2026-12-09T00:00:00Z",
    "Path": "python",
    "Args": [CONTAINER_APP_PATH],
    "State": {"Status": "running", "Running": True, "Paused": False, "Restarting": False,
              "OOMKilled": False, "Dead": False, "Pid": 1, "ExitCode": 0},
    "Image": "sha256:nattrak-proxy-import",
    "ResolvConfPath": "/etc/resolv.conf",
    "HostnamePath": "/etc/hostname",
    "HostsPath": "/etc/hosts",
    "LogPath": "",
    "Name": "/" + CONTAINER_NAME,
    "RestartCount": 0,
    "Driver": "overlay2",
    "Platform": "linux",
    "MountLabel": "",
    "ProcessLabel": "",
    "AppArmorProfile": "",
    "Config": config,
    "HostConfig": host_config,
    "NetworkSettings": {
        "Bridge": "",
        "SandboxID": "",
        "Networks": {"bridge": {}},
        "Ports": {"1674/tcp": [{"HostIp": "0.0.0.0", "HostPort": "1674"}]},
    },
    "Mounts": [mount, data_mount],
}

meta = {
    "containerName": CONTAINER_NAME,
    "containerID": "nattrak-proxy-1panel-import",
    "createdAt": "2026-12-09 12:55:00",
    "image": IMAGE,
    "hostConfig": host_config,
    "config": config,
    "mounts": [
        {
            "type": "bind",
            "source": HOST_APP_PATH,
            "destination": CONTAINER_APP_PATH,
            "mode": "rw",
            "rw": True,
            "propagation": "rprivate",
            "backupPath": "mounts/00_app/data",
            "status": "backed_up",
        },
        {
            "type": "bind",
            "source": HOST_DATA_PATH,
            "destination": CONTAINER_DATA_PATH,
            "mode": "rw",
            "rw": True,
            "propagation": "rprivate",
            "backupPath": "mounts/01_data/data",
            "status": "backed_up",
        },
    ],
}

network = {
    "Bridge": "",
    "SandboxID": "",
    "HairpinMode": False,
    "LinkLocalIPv6Address": "",
    "LinkLocalIPv6PrefixLen": 0,
    "Ports": {"1674/tcp": [{"HostIp": "0.0.0.0", "HostPort": "1674"}]},
    "Networks": {"bridge": {}},
}

with open(os.path.join(ROOT, "app.py"), "rb") as f:
    app_py = f.read()


def add(tf, name, data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mtime = 0
    info.mode = 0o644
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    tf.addfile(info, io.BytesIO(data))


base = ARCHIVE_NAME + "/"
with tarfile.open(OUT, "w:gz", compresslevel=9) as tf:
    add(tf, base + "inspect.json", json.dumps(inspect, indent=2, ensure_ascii=False))
    add(tf, base + "meta.json", json.dumps(meta, indent=2, ensure_ascii=False))
    add(tf, base + "network.json", json.dumps(network, indent=2, ensure_ascii=False))
    add(tf, base + "mounts/00_app/data/app.py", app_py)
    add(tf, base + "mounts/01_data/data/.gitkeep", "")

print("created", OUT, os.path.getsize(OUT), "bytes")
with tarfile.open(OUT, "r:gz") as tf:
    for m in tf.getmembers():
        print(m.name, m.size)
