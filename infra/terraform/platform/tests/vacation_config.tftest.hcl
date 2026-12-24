# Modo vacaciones por tenant (modules/vacation-config + validación de
# variables.tf), con el provider SIMULADO: no toca AWS ni robotocore.
#
#   terraform -chdir=infra/terraform/platform init -backend=false
#   terraform -chdir=infra/terraform/platform test
#
# En CI lo corre infra/robotocore/test-local.sh (workflow local-aws-test).

mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
}

run "la_fecha_y_el_texto_viajan_a_ssm" {
  command = plan
  module { source = "./modules/vacation-config" }
  variables {
    tenant = "t1"
    config = { until = "2030-01-15", message = "Volvemos el {fecha}." }
  }
  assert {
    condition     = aws_ssm_parameter.vacation["VACATION_UNTIL"].value == "2030-01-15" && aws_ssm_parameter.vacation["VACATION_MESSAGE"].value == "Volvemos el {fecha}."
    error_message = "VACATION_UNTIL y VACATION_MESSAGE llevan los datos del tenant."
  }
  assert {
    condition     = aws_ssm_parameter.vacation["VACATION_UNTIL"].name == "/hubara/t1/VACATION_UNTIL" && aws_ssm_parameter.vacation["VACATION_UNTIL"].type == "String"
    error_message = "VACATION_UNTIL va en /hubara/<tenant>/, tipo String (render-env-from-ssm.sh lo baja al .env)."
  }
}

run "un_tenant_nuevo_nace_abierto" {
  command = plan
  variables {
    tenants = {
      t = {
        api_url       = "https://x.example"
        callback_urls = ["https://x.example/callback"]
        logout_urls   = ["https://x.example/"]
      }
    }
  }
  assert {
    condition     = module.vacation_config["t"].params["VACATION_UNTIL"] == "PLACEHOLDER_set_out_of_band"
    error_message = "Sin bloque vacation la fecha es el placeholder: el bot vende."
  }
}

run "una_fecha_mal_escrita_no_pasa_el_plan" {
  command = plan
  variables {
    tenants = {
      t = {
        api_url       = "https://x.example"
        callback_urls = ["https://x.example/callback"]
        logout_urls   = ["https://x.example/"]
        vacation      = { until = "2030-02-31", message = "Volvemos el {fecha}." }
      }
    }
  }
  expect_failures = [var.tenants]
}

run "una_fecha_sin_texto_no_pasa_el_plan" {
  command = plan
  variables {
    tenants = {
      t = {
        api_url       = "https://x.example"
        callback_urls = ["https://x.example/callback"]
        logout_urls   = ["https://x.example/"]
        vacation      = { until = "2030-01-15" }
      }
    }
  }
  expect_failures = [var.tenants]
}
