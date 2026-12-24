# Modo vacaciones del tenant (2026-12-24): con una fecha futura, el bot de
# ventas contesta solo el aviso (una vez cada 24 h por cliente) y los mensajes
# quedan en el chat. Ese día (hora de la tienda) el aviso se apaga solo.
# Parámetros SSM `String` en /hubara/<tenant>/<VAR> — los MISMOS nombres que
# lee `sales/config/vacation.py` y que render-env-from-ssm.sh baja al .env.
# Git es la fuente de verdad (sin ignore_changes: un put-parameter a mano lo
# revierte el próximo apply).
#
#   VACATION_UNTIL    AAAA-MM-DD, el día en que la tienda vuelve. Vacío en
#     tfvars = el placeholder de SSM, que el código trata como «abierta».
#   VACATION_MESSAGE  el aviso; {fecha} se cambia por ese día.

variable "tenant" { type = string }
variable "config" {
  description = "Vacaciones del tenant (ver variables.tf → tenants.vacation)."
  type = object({
    until   = string
    message = string
  })
}

locals {
  prefix      = "/hubara/${var.tenant}"
  placeholder = "PLACEHOLDER_set_out_of_band"
  params = {
    VACATION_UNTIL   = var.config.until != "" ? var.config.until : local.placeholder
    VACATION_MESSAGE = var.config.message != "" ? var.config.message : local.placeholder
  }
}

resource "aws_ssm_parameter" "vacation" {
  for_each = local.params

  name        = "${local.prefix}/${each.key}"
  type        = "String"
  value       = each.value
  description = "AgencyHubara ${var.tenant} — vacaciones: ${each.key} (fuente de verdad: Terraform, tenants.auto.tfvars)"
  tier        = "Standard"
}

output "param_names" { value = [for p in aws_ssm_parameter.vacation : p.name] }
output "params" { value = local.params }
