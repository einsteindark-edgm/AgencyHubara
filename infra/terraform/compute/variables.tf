variable "region" {
  type    = string
  default = "us-east-1"
}

variable "aws_endpoint" {
  description = "VACÍO = AWS real. http://localhost:4566 = robotocore."
  type        = string
  default     = ""
}

variable "ami_id" {
  description = "AMI a usar. VACÍO = buscar la última Amazon Linux 2023 x86_64. En robotocore pasá un id dummy (ej. ami-12345678) porque el data source no resuelve."
  type        = string
  default     = ""
}

variable "ssh_public_key" {
  description = "Clave pública SSH para el key pair de las cajas (la privada va al GH secret EC2_SSH_KEY). VACÍO = no crear key pair (deploy solo por SSM)."
  type        = string
  default     = ""
}

variable "ssh_ingress_cidrs" {
  description = "CIDRs que pueden entrar por SSH (22). Los deploys por CI (appleboy/ssh-action) entran desde runners de GitHub con IPs dinámicas, por eso el default es amplio — la auth es por key. Migrar a SSM SendCommand para poder cerrarlo (ver DEPLOY_RUNBOOK)."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "admin_ui_ingress_cidrs" {
  description = "SEC-04: CIDRs que pueden llegar a las UIs admin internas (SigNoz :8080, Explorer :8900, AgentSpan :6767). Default [] = CERRADO (solo túnel SSM/SSH). Poné tu IP/VPN admin para acceso directo. NUNCA 0.0.0.0/0: estas UIs tienen auth débil o nula."
  type        = list(string)
  default     = []
}

variable "image_repo" {
  description = "Imagen del backend en GHCR (sin tag). El deploy le pasa el tag por SSH."
  type        = string
  default     = "ghcr.io/einsteindark-edgm/agencyhubara"
}

variable "alarm_email" {
  description = "Mail que recibe la alarma de memoria de las cajas de app (monitoring.tf). VACÍO = sin suscriptor. Va en un tfvars NO versionado o como TF_VAR_alarm_email (no commitear el mail)."
  type        = string
  default     = ""
}

# ── Tenants (cajas de app) ──────────────────────────────────────────────────
# Hubara ~4GB → t3.medium ; Vincenzo ~8GB → t3.large (mapeo del doc §4).
variable "tenants" {
  description = "Por tenant: tipo de instancia + dominio público (para el Caddyfile) + plugins habilitados."
  type = map(object({
    instance_type   = string
    domain          = string # dominio público del FastAPI (Caddy auto-TLS)
    enabled_plugins = optional(string, "ads,agents_admin,catalog,chats,eta,marketing,mba,order_sentinel,orders,reengagement,system_map")
    root_volume_gb  = optional(number, 30)
    vault_volume_gb = optional(number, 10) # EBS dedicado del vault (SEC-09-full); agrandar es online, achicar imposible
  }))
}

# ── Observabilidad (caja SigNoz compartida) ─────────────────────────────────
variable "observability" {
  description = "Caja única de SigNoz para todos los tenants (off-critical-path, doc §3.10). enabled = false no crea nada."
  type = object({
    enabled        = optional(bool, true)
    instance_type  = optional(string, "t3.large") # ~8GB; subir a r-family si ClickHouse pide holgura
    root_volume_gb = optional(number, 60)         # disco de ClickHouse = el driver de costo
  })
  default = {}
}

# ── GraphAgents (caja compartida, full durable: postgres + agentspan + app) ──
# off-critical-path (analiza Meta Ads). AgentSpan es la columna vertebral (task
# graph durable) → corre el motor real, no LocalRuntime. self-host (OSS/MIT).
variable "graphagents" {
  description = "Caja única de GraphAgents. t3.large por la JVM de AgentSpan (heap 1536m) + postgres + app; t3.medium es el mínimo justo."
  type = object({
    instance_type  = optional(string, "t3.large")                              # 8GB cómodo; t3.medium (4GB) = budget, tight para la JVM
    root_volume_gb = optional(number, 40)                                      # datos de postgres (estado durable de Conductor)
    image_repo     = optional(string, "ghcr.io/einsteindark-edgm/graphagents") # imagen de la app (≠ la de hubara); agentspan/postgres son oficiales
  })
  default = {}
}

# ── Laboratorio de conversaciones (caja bajo demanda + S3 privado) ───────────
# LABORATORIO_CONVERSACIONES_PLAN.md §3 / PR 6. `enabled = false` no crea nada.
variable "lab" {
  description = "Caja del laboratorio: t3.large (8 GB) con Temporal dev + LiteLLM + worker sales_lab; se apaga sola sin trabajo."
  type = object({
    enabled               = optional(bool, false)
    instance_type         = optional(string, "t3.large")
    root_volume_gb        = optional(number, 40)
    autostop_idle_minutes = optional(number, 10)
    # Tope de una corrida: el autoapagado detiene un runner colgado pasado este
    # tiempo, y un apagado de respaldo corta la caja una hora después. Una
    # corrida de decisión (≈3.600 turnos + el juez) pasa de 12 h; 20 h + 1 de
    # respaldo quedan dentro de las 24 h que el lanzador espera a la caja.
    max_run_hours = optional(number, 20)
    # Tenants que usan el laboratorio. El bucket es uno solo (sin prefijo por
    # tenant): la política de lanzar corridas y el LAB_BUCKET van SOLO a estos.
    # Por defecto ninguno; cada tenant del laboratorio se declara en el tfvars.
    tenants = optional(list(string), [])
  })
  default = {}
  validation {
    condition     = var.lab.max_run_hours >= 1 && var.lab.max_run_hours <= 48
    error_message = "lab.max_run_hours debe estar entre 1 y 48."
  }
}
