"""Kubernetes manifests: the invariants the service relies on, checked without a cluster."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).parent.parent
BASE = ROOT / "deploy" / "base"


def _load(name: str) -> dict[str, Any]:
    data = yaml.safe_load((BASE / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _pod(spec: dict[str, Any]) -> dict[str, Any]:
    pod = spec["template"]["spec"]
    assert isinstance(pod, dict)
    return pod


def _check_pod(pod: dict[str, Any], args: list[str]) -> None:
    sc = pod["securityContext"]
    assert sc["runAsNonRoot"] is True and sc["runAsUser"] == 10001 and sc["fsGroup"] == 10001
    assert sc["seccompProfile"]["type"] == "RuntimeDefault"
    assert pod["automountServiceAccountToken"] is False
    (container,) = pod["containers"]
    assert container["args"] == args
    csc = container["securityContext"]
    assert csc["readOnlyRootFilesystem"] is True and csc["allowPrivilegeEscalation"] is False
    assert csc["capabilities"]["drop"] == ["ALL"]
    assert container["envFrom"] == [{"secretRef": {"name": "radar-secrets"}}]
    assert "env" not in container  # secrets only via the Secret
    mounts = {m["name"]: m for m in container["volumeMounts"]}
    assert mounts["data"]["mountPath"] == "/data"
    assert mounts["config"]["readOnly"] is True
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["data"]["persistentVolumeClaim"]["claimName"] == "radar-data"
    assert volumes["config"]["configMap"]["name"] == "radar-config"


def test_cronjob_schedule_and_pod() -> None:
    cron = _load("cronjob.yaml")
    spec = cron["spec"]
    assert spec["schedule"] == "30 7 * * *"
    assert spec["timeZone"] == "Europe/Athens"
    assert spec["concurrencyPolicy"] == "Forbid"
    _check_pod(_pod(spec["jobTemplate"]["spec"]), ["run"])


def test_bot_is_a_single_recreated_replica() -> None:
    bot = _load("bot.yaml")
    spec = bot["spec"]
    assert spec["replicas"] == 1 and spec["strategy"]["type"] == "Recreate"
    labels = spec["template"]["metadata"]["labels"]
    assert spec["selector"]["matchLabels"].items() <= labels.items()
    _check_pod(_pod(spec), ["bot"])


def test_pvc_is_shared_rwo() -> None:
    pvc = _load("pvc.yaml")
    assert pvc["metadata"]["name"] == "radar-data"
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]


def test_kustomization_lists_every_manifest_and_no_secret() -> None:
    kust = _load("kustomization.yaml")
    assert set(kust["resources"]) == {"namespace.yaml", "pvc.yaml", "cronjob.yaml", "bot.yaml"}
    assert "secretGenerator" not in kust
    ns = _load("namespace.yaml")
    assert ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"


def test_secret_template_is_empty() -> None:
    secret = yaml.safe_load((ROOT / "deploy" / "secret.example.yaml").read_text(encoding="utf-8"))
    assert secret["kind"] == "Secret"
    assert set(secret["stringData"]) >= {
        "RADAR_TELEGRAM_TOKEN",
        "RADAR_TELEGRAM_CHAT_ID",
        "RADAR_IMAP_USER",
        "RADAR_IMAP_PASSWORD",
        "ANTHROPIC_API_KEY",
    }
    assert all(value == "" for value in secret["stringData"].values())


def test_example_overlay_config_matches_example_config() -> None:
    overlay = ROOT / "deploy" / "overlays" / "example"
    assert (overlay / "config.yaml").read_bytes() == (ROOT / "config.example.yaml").read_bytes()
    kust = yaml.safe_load((overlay / "kustomization.yaml").read_text(encoding="utf-8"))
    assert kust["namespace"] == "freelance-radar"
    assert kust["configMapGenerator"][0]["name"] == "radar-config"
