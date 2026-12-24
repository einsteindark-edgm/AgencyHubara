"""`infra/scripts/vacation_box.sh`: apaga y prende, por SSM, los servicios de la
caja que no hacen falta con la tienda de vacaciones (2026-12-24).

Con la tienda cerrada quedan el panel (api + caddy), quien contesta el aviso
(worker de ventas) y su proxy de LLM. Se prueba con un `aws` falso.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.infra.test_bot_control_script import _calls, box  # noqa: F401 — fixture

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _ROOT / "infra" / "scripts" / "vacation_box.sh"
_COMPOSE = _ROOT / "infra" / "compose" / "docker-compose.prod.yml"
_STAY_ON = {"api", "caddy", "litellm", "worker-chats-sales"}


def _run(box: dict, *args: str, status: str = "Success") -> subprocess.CompletedProcess:  # noqa: F811
    env = {**box["env"], "STATUS": status}
    return subprocess.run(["bash", str(_SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)


def _sent(box: dict) -> list[str]:  # noqa: F811
    return [c for c in _calls(box) if "send-command" in c]


def test_it_stops_every_service_but_the_ones_that_answer_and_show_the_chats(box: dict) -> None:  # noqa: F811
    out = _run(box, "apagar")

    assert out.returncode == 0, out.stderr
    [send] = _sent(box)
    stopped = set(re.search(r"docker compose stop ([a-z0-9_ -]+)", send)[1].split())
    services = set(yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))["services"])
    assert stopped == services - _STAY_ON  # un servicio nuevo obliga a decidir aquí


def test_it_starts_the_same_services_again(box: dict) -> None:  # noqa: F811
    _run(box, "apagar")
    _run(box, "prender")

    stop, start = _sent(box)
    names = r"docker compose {} ([a-z0-9_ -]+)"
    assert re.search(names.format("start"), start)[1].split() == re.search(names.format("stop"), stop)[1].split()


@pytest.mark.parametrize("args", [[], ["borrar"], ["apagar", "api"], ["apagar; rm -rf /"]])
def test_anything_else_never_reaches_the_box(box: dict, args: list[str]) -> None:  # noqa: F811
    assert _run(box, *args).returncode == 2
    assert _sent(box) == []


def test_a_failure_in_the_box_is_a_failure_here(box: dict) -> None:  # noqa: F811
    assert _run(box, "apagar", status="Failed").returncode != 0
