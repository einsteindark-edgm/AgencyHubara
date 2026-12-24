"""El modo vacaciones nace en Terraform, por tenant (2026-12-24).

La fecha de regreso y el texto del aviso son datos de la tienda: viven en
`tenants.<t>.vacation` y llegan al bot por SSM (`modules/vacation-config`, git
= verdad). El código no trae ni la fecha ni el texto. Un tenant nuevo nace
abierto.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

from src.plugins.chats.agent.sales.config.vacation import MESSAGE_ENV, UNTIL_ENV, vacation_notice

_TERRAFORM = Path(__file__).resolve().parents[3] / "infra" / "terraform" / "platform"


def _hcl(path: Path) -> str:
    return "\n".join(re.sub(r"(^|\s)#.*", "", line) for line in path.read_text(encoding="utf-8").splitlines())


def test_the_date_and_the_text_are_tenant_parameters_born_empty() -> None:
    module = _TERRAFORM / "modules" / "vacation-config" / "main.tf"
    assert module.exists(), "falta modules/vacation-config"
    for key in (UNTIL_ENV, MESSAGE_ENV):
        assert re.search(rf"^\s*{key}\s*=", _hcl(module), re.M), f"vacation-config no declara {key}"

    variables = _hcl(_TERRAFORM / "variables.tf")
    assert re.search(r'until\s*=\s*optional\(string,\s*""\)', variables), "un tenant nuevo nace abierto"
    assert "t.vacation.until" in variables and "t.vacation.message" in variables, "falta validar fecha y texto"
    assert re.search(r'source\s*=\s*"\./modules/vacation-config"', _hcl(_TERRAFORM / "main.tf"))


def test_a_vacation_in_the_tfvars_is_one_the_bot_understands() -> None:
    """Una fecha o un texto que el código no entiende dejaría al bot vendiendo
    con la tienda cerrada, sin que nadie lo note."""
    tfvars = _hcl(_TERRAFORM / "tenants.auto.tfvars")
    for block in re.findall(r"^\s*vacation\s*=\s*\{(.*?)^\s*\}", tfvars, re.M | re.S):
        values = dict(re.findall(r'(\w+)\s*=\s*"([^"]*)"', block))
        if not values.get("until"):
            continue
        env = {UNTIL_ENV: values["until"], MESSAGE_ENV: values.get("message", "")}
        long_before = int(datetime(2020, 1, 1, tzinfo=UTC).timestamp() * 1000)
        notice = vacation_notice(long_before, env)
        assert notice, f"el bot no entiende esta vacación: {values}"
        assert "{" not in notice, notice
