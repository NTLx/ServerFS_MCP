"""Fixed, independently operated tunnel Connectors in a managed Compose project.

The Core operator declares and inspects the connector but never starts, stops,
recreates or rotates it. The administrator uses the explicit Compose service.
External tunnel resources and route readiness remain operator-owned.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .managed_operator import OperatorRefusal

OPENAI_SERVICE = "openai-tunnel"
OPENAI_IMAGE_KEY = "SERVERFS_OPENAI_IMAGE_ID"
OPENAI_ID_KEY = "SERVERFS_OPENAI_TUNNEL_ID"
OPENAI_CONTROL_NAME = "openai-control-plane.key"
OPENAI_BEARER_NAME = "openai-core-bearer.key"
OPENAI_CONTROL_TARGET = "/run/secrets/openai-control-plane-key"
OPENAI_BEARER_TARGET = "/run/secrets/serverfs-core-bearer"
# Preserve the published direct-HTTP overlay's nonsecret operational defaults.
OPENAI_ENVIRONMENT = {
    "CONTROL_PLANE_BASE_URL": "https://api.openai.com",
    "MCP_STARTUP_WAIT_TIMEOUT": "60s",
    "LOG_LEVEL": "info",
    "LOG_FORMAT": "json",
}

SERVICE = "cloudflared"
ORIGIN = "connector_origin"
EGRESS = "connector_egress"
IMAGE_KEY = "SERVERFS_CLOUDFLARE_IMAGE_ID"
HOST_KEY = "SERVERFS_CLOUDFLARE_HOSTNAME"
TOKEN_NAME = "cloudflare.token"
TOKEN_TARGET = "/run/secrets/cloudflare-tunnel-token"
ENTRYPOINT = ["cloudflared"]
COMMAND = ["tunnel", "--no-autoupdate", "run", "--token-file", TOKEN_TARGET]
DEPLOYMENT_KEYS = {
    IMAGE_KEY: r"sha256:[0-9a-f]{64}",
    HOST_KEY: r"[A-Za-z0-9.-]+",
    OPENAI_IMAGE_KEY: r"sha256:[0-9a-f]{64}",
    OPENAI_ID_KEY: r"tunnel_[A-Za-z0-9_-]{8,128}",
}


def validate_deployment(values):
    for image_key, identity_key in ((IMAGE_KEY, HOST_KEY), (OPENAI_IMAGE_KEY, OPENAI_ID_KEY)):
        if (image_key in values) != (identity_key in values):
            raise ValueError("incomplete Connector deployment")
    if HOST_KEY in values:
        host = values[HOST_KEY]
        if len(host) > 253 or not all(
            re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
            for label in host.split(".")
        ):
            raise ValueError("invalid Connector hostname")


@dataclass(frozen=True)
class Connector:
    image: str
    root: Path
    service: str
    profile: str
    origin: str
    egress: str
    entrypoint: tuple[str, ...]
    command: tuple[str, ...]
    mounts: tuple[tuple[str, str], ...]
    hosts: tuple[str, ...] = ()

    def private_inputs(self, read_private, bearer: str):
        result = []
        for name, _ in self.mounts:
            raw = read_private(self.root, name)
            if name == OPENAI_BEARER_NAME:
                valid = raw == f"Bearer {bearer}".encode("ascii")
            elif name == TOKEN_NAME:
                valid = re.fullmatch(rb"[A-Za-z0-9_+/=-]{16,8192}\n?", raw) is not None
            else:
                valid = re.fullmatch(rb"[A-Za-z0-9_+./=-]{16,8192}", raw) is not None
            if not valid:
                raise OperatorRefusal("PRIVATE_INPUT_UNSAFE")
            result.append(raw)
        return tuple(result)

    def environment(self):
        return OPENAI_ENVIRONMENT.copy() if self.service == OPENAI_SERVICE else {}

    def spec(self, *, owner, user, owner_label):
        return {
            "image": self.image,
            "entrypoint": list(self.entrypoint),
            "command": list(self.command),
            "user": user,
            "restart": "unless-stopped",
            "labels": {owner_label: owner},
            "profiles": [self.profile],
            **({"environment": self.environment()} if self.environment() else {}),
            "volumes": [
                {
                    "type": "bind",
                    "source": str(self.root / name).replace("$", "$$"),
                    "target": target,
                    "read_only": True,
                    "bind": {"create_host_path": False},
                }
                for name, target in self.mounts
            ],
            "networks": [self.origin, self.egress],
            "read_only": True,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
        }

    def check_resolved(self, service, *, owner, user, owner_label):
        expected = self.spec(owner=owner, user=user, owner_label=owner_label)
        mounts = service.get("volumes") or []
        if (
            any(
                service.get(k) != expected[k]
                for k in (
                    "image",
                    "entrypoint",
                    "command",
                    "user",
                    "restart",
                    "read_only",
                    "cap_drop",
                    "security_opt",
                )
            )
            or service.get("labels", {}).get(owner_label) != owner
            or set(service.get("networks") or {}) != {self.origin, self.egress}
            or service.get("ports")
            or (service.get("environment") or {}) != self.environment()
            or service.get("privileged")
            or service.get("cap_add")
            or len(mounts) != len(self.mounts)
            # Compose normalizes create_host_path: false to an empty bind map.
            or any(
                actual.get("bind") not in ({}, {"create_host_path": False})
                or any(actual.get(k) != v for k, v in declared.items() if k != "bind")
                for actual, declared in zip(
                    sorted(mounts, key=lambda m: m["target"]),
                    sorted(expected["volumes"], key=lambda m: m["target"]),
                    strict=True,
                )
            )
        ):
            raise OperatorRefusal("NOT_VERIFIED")

    def check_record(self, record, *, project, user, image_environment):
        cfg, host = record["Config"], record["HostConfig"]
        networks = {f"{project}_{name}" for name in (self.origin, self.egress)}
        mounts = record.get("Mounts") or []
        expected_environment = dict(item.split("=", 1) for item in image_environment)
        expected_environment.update(self.environment())
        observed_environment = cfg.get("Env") or []
        if (
            record.get("Image") != self.image
            or cfg.get("User") != user
            or cfg.get("Entrypoint") != list(self.entrypoint)
            or cfg.get("Cmd") != list(self.command)
            or sorted(observed_environment)
            != sorted(f"{key}={value}" for key, value in expected_environment.items())
            or host.get("Privileged") is not False
            or host.get("ReadonlyRootfs") is not True
            or host.get("CapAdd")
            or "ALL" not in (host.get("CapDrop") or [])
            or not any(v.startswith("no-new-privileges") for v in host.get("SecurityOpt") or [])
            or host.get("PortBindings")
            or host.get("Devices")
            or host.get("DeviceRequests")
            or host.get("PidMode") not in (None, "")
            or host.get("IpcMode") == "host"
            or host.get("RestartPolicy", {}).get("Name") != "unless-stopped"
            or host.get("NetworkMode") not in networks
            or set(record["NetworkSettings"]["Networks"]) != networks
            or len(mounts) != len(self.mounts)
            or {(m.get("Source"), m.get("Destination")) for m in mounts}
            != {(str(self.root / name), target) for name, target in self.mounts}
            or any(m.get("Type") != "bind" or m.get("RW") is not False for m in mounts)
        ):
            raise OperatorRefusal("OWNER_AUTH_REQUIRED")
        state = record["State"]
        if type(state.get("Running")) is not bool or not isinstance(state.get("StartedAt"), str):
            raise OperatorRefusal("NOT_VERIFIED")
        return record["Id"], state["Running"], state["StartedAt"]


def installed_connectors(values, root: Path) -> dict[str, Connector]:
    """Only the two fixed provider layouts; no arbitrary Compose or command input."""
    result = {}
    if IMAGE_KEY in values:
        result[SERVICE] = Connector(
            values[IMAGE_KEY],
            root,
            SERVICE,
            "cloudflare",
            ORIGIN,
            EGRESS,
            tuple(ENTRYPOINT),
            tuple(COMMAND),
            ((TOKEN_NAME, TOKEN_TARGET),),
            (values[HOST_KEY],),
        )
    if OPENAI_IMAGE_KEY in values:
        result[OPENAI_SERVICE] = Connector(
            values[OPENAI_IMAGE_KEY],
            root,
            OPENAI_SERVICE,
            "openai-http",
            "openai_origin",
            "openai_egress",
            ("/usr/bin/tunnel-client",),
            (
                "run",
                "--control-plane.tunnel-id",
                values[OPENAI_ID_KEY],
                "--control-plane.api-key",
                f"file:{OPENAI_CONTROL_TARGET}",
                "--mcp.server-url",
                "url=http://serverfs-mcp:8000/mcp",
                "--mcp.extra-headers",
                f"Authorization: file:{OPENAI_BEARER_TARGET}",
                "--mcp.discovery-extra-headers",
                f"Authorization: file:{OPENAI_BEARER_TARGET}",
                "--health.listen-addr",
                "127.0.0.1:8080",
            ),
            (
                (OPENAI_CONTROL_NAME, OPENAI_CONTROL_TARGET),
                (OPENAI_BEARER_NAME, OPENAI_BEARER_TARGET),
            ),
        )
    return result
