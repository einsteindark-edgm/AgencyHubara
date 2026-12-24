ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDuRdHjMDtKzrMPdh9+aYBVvyW1OHKxYqrRelQ+lD9u0 hubara-ops"

# AMI PINNEADO (incidente 2026-07-08): con ami_id vacío, el data source
# `most_recent` resuelve "el último AL2023 de HOY" — cada release de Amazon
# convertía el próximo apply en un `forces replacement` de las 3 cajas (y el
# vault vivía en el root EBS → pérdida total). Upgrade de AMI = cambiar este
# pin A PROPÓSITO, con snapshot previo. (robotocore lo pisa con su tfvars.)
ami_id = "ami-07ab13a91f7d7a8af" # AL2023 x86_64 — el que corren las cajas desde 2026-07-08

tenants = {
  hubara = {
    instance_type   = "t3.medium"
    domain          = "98-88-237-207.sslip.io" # ← poné tu dominio REAL si lo tenés; sino lo dejamos y arreglamos DNS al final
    enabled_plugins = "ads,agents_admin,catalog,chats,costs,eta,marketing,mba,order_sentinel,orders,reengagement,reviews,system_map"
    root_volume_gb  = 30
  }
}

# APAGADA (operador, 2026-12-24): llevaba detenida desde julio y su disco y su IP
# costaban ~US$8/mes. Copia del disco: snapshot snap-04e349e17c8cb1005. Volver a
# prenderla crea una caja NUEVA y vacía.
observability = {
  enabled        = false
  instance_type  = "t3.large"
  root_volume_gb = 60
}

# Laboratorio de conversaciones (LABORATORIO_CONVERSACIONES_PLAN.md §3, PR 6).
# APAGADO (decisión del operador, 2026-10-05): las corridas van en local
# (docs/laboratorio/README.md); la caja en AWS gastaba recursos sin necesidad.
# Con `false` ningún apply de compute la crea, y en producción la sección
# Laboratorio responde «apagado» (sin LAB_BUCKET). Prenderla: `true` + apply de
# compute + los 4 secretos `/hubara-lab/*` (las llaves de LLM, `*_LAB`).
lab = {
  enabled = false
  tenants = ["hubara"] # solo sus cajas de app lanzan corridas y leen el banco
}
