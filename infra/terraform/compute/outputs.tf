# Consumido por backend-deploy.yml (host por tenant) y observability-deploy.yml.

output "app_hosts" {
  description = "Por tenant: IP pública (EIP) + dominio. backend-deploy SSHea acá."
  value = {
    for t, m in module.app : t => {
      public_ip   = m.public_ip
      domain      = m.domain
      instance_id = m.instance_id
    }
  }
}

output "observability_host" {
  description = "IP pública de la caja SigNoz (UI por túnel/admin CIDR; OTLP solo desde las apps). null si var.observability.enabled = false."
  value = length(module.observability) == 0 ? null : {
    public_ip   = module.observability[0].public_ip
    instance_id = module.observability[0].instance_id
    otlp_grpc   = "${module.observability[0].private_ip}:4317"
    otlp_http   = "${module.observability[0].private_ip}:4318"
  }
}

output "graphagents_host" {
  description = "Caja GraphAgents. graphagents-deploy SSHea acá; el puente fase-B llama agentspan en la IP privada."
  value = {
    public_ip     = module.graphagents.public_ip
    instance_id   = module.graphagents.instance_id
    agentspan_url = "http://${module.graphagents.private_ip}:6767"
    explorer      = "http://${module.graphagents.public_ip}:8900"
  }
}

output "lab_host" {
  description = "Caja del laboratorio (null si var.lab.enabled = false). Sin IP: se opera por SSM."
  value = length(module.lab) == 0 ? null : {
    instance_id = module.lab[0].instance_id
    bucket      = module.lab[0].bucket
  }
}
