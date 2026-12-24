# Tenants del doc (§4): Hubara + Vincenzo. Single-tenant = borrá el bloque vincenzo.
#
# `domain_aliases` / `acm_certificate_arn` vacíos = CloudFront sirve por su dominio
# *.cloudfront.net con el cert default (funciona YA, real y local). Cuando tengas
# dominio propio: validá un cert ACM en us-east-1, poné su ARN y el alias acá.
#
# `callback_urls` / `logout_urls` = a dónde redirige Cognito tras login/logout.
# Ajustá al dominio real de cada dashboard.

tenants = {
  hubara = {
    # URLs REALES del deploy actual (interim por sslip.io / CloudFront). build_config
    # las expone a frontend-deploy.yml: api_url → VITE_API_URL, y la callback de
    # CloudFront va al app client de Cognito. Cuando haya dominio propio, reemplazá.
    api_url         = "https://98-88-237-207.sslip.io"
    callback_urls   = ["https://d1hvhzkh01tri0.cloudfront.net/callback", "http://localhost:5174/callback"]
    logout_urls     = ["https://d1hvhzkh01tri0.cloudfront.net/", "http://localhost:5174/"]
    enabled_plugins = "ads,agents_admin,catalog,chats,eta,orders,system_map"

    # Meta Business Agent (F0): SOLO teléfonos nuestros. Cambiar esta lista es un
    # PR + `terraform apply` de platform + redeploy (render del .env desde SSM).
    # standby_enabled = true (2026-09-11, D3.2): enciende el plugin en Hubara —
    # el sync puede escribir la config en Meta y el webhook guarda los ecos
    # `standby` SOLO de la lista cerrada. NO enciende el agente en Meta: eso es
    # `rollout.enabled`, que se decide desde la tab (dos pasos) en D4.5.
    mba = {
      standby_enabled    = true
      customer_allowlist = ["+573125671604"]
    }

    # Paquete de decisión de la tienda (PAQUETES_DE_DECISION.md §9): promover
    # una versión (ya desplegada) = nombrarla aquí + `terraform apply` de
    # platform + dispatch de Backend deploy, que no se dispara con Terraform
    # (render del .env desde SSM → SALES_DECISIONS_BUNDLE; certifica el paquete
    # en la imagen antes de cambiar containers). `ventas-2` (2026-10-02) es
    # `ventas` con la regla ② de `promocion`. `ventas-3` (2026-10-07, #390) es
    # `ventas-2` con los arreglos de la conversación de prueba del 2026-10-06
    # (cortesía, compra, afirmación, cantidad, asunto `gusto`): solo cambia lo
    # que decide Jev, es decir, los números de prueba con `prueba-jev si`.
    # `ventas-4` (2026-10-07, #402) es `ventas-3` con la política `turno-v4`: si
    # el cliente escribe desde la ficha del catálogo (o la página de la web),
    # la guía de descubrimiento le dice al LLM que responda sobre ese producto
    # en vez de «ayúdale a escoger un producto». Promovido sin pasar por el
    # laboratorio (decisión del operador). `ventas-5` (2026-10-09) es
    # `ventas-4` con la pregunta de `compra` ampliada a la propuesta de cierre
    # («Si dale» a «te paso el formulario… y dejamos el pedido listo» ya no se
    # retira) y la de `relevo` sin el aviso puro de un evento del pedido
    # («nuestro equipo te avisa cuando despachemos» ya no escala; un colega
    # que coordina algo cuando sale el pedido sí). Incidente del 2026-10-09;
    # medido con una sonda contra Jev, sin caja del laboratorio. `ventas-6`
    # (2026-10-09/10) es `ventas-5` con: la política `turno-v5` (en post-venta,
    # cuando el cliente manda o cita su comprobante, mirar el pago con
    # check_order_status en vez de «el equipo revisa el pago»: pedido #64), la
    # tabla de `cierre` (confirmó sin datos de envío → INTERESADO), la fila
    # `catalogo` (pide present_products, no list_categories) y el cuestionario
    # `rafaga-v7` («me regalas…» es pedir; «¿a qué huele?» no trae el selector).
    # El detalle, en la cabecera de su bundle.yaml. El resto de `lab` queda en
    # sus defaults (todo apagado). `ventas-7` (2026-10-15, #426) es `ventas-6`
    # con 12 capacidades nuevas: lo que el bot afirma se revisa contra el
    # catálogo y el pedido (aroma, color, variante, precio, pago, estado,
    # cupón, la cifra del cliente, la negación falsa) y las cajas de las velas
    # de deseos (`cajas`, `caja_nombrada`, `por_mayor`); más `turno-v6` y
    # `rafaga-v9`. Las 12 nacen en reglas: a Jev las sube el control por
    # comando. Volver atrás = "ventas-6". `ventas-8` (2026-11-04, #465) es
    # `ventas-7` con el saludo v2 (la burbuja pide la hora y la marca, y solo
    # sale si la tienda nunca escribió) y tres capacidades nuevas: la
    # bienvenida repetida (`saludo_repetido`) y las frases que la tienda no
    # dice al cerrar (`despedida`), en el egreso de V2, y el dato que el pedido
    # ya tiene (`repregunta`), en `send_reply`. Las tres nacen en reglas; el
    # saludo cambia al promover. Volver atrás = "ventas-7".
    #
    # `internal_numbers`: teléfonos del equipo; sus conversaciones no entran al
    # banco del laboratorio. El del operador (2026-10-05) es el número con el
    # que se prueba el bot nuevo: sus pruebas no deben volverse casos del banco.
    #
    # Techos en `canary` (decisión del operador, 2026-10-05) para probar el bot
    # nuevo con ese número. Un techo NO enciende nada: el modo lo pone el
    # control del dashboard (vault `_rollout/`), que nace en `off`, y en canary
    # solo actúa sobre los números de prueba y el porcentaje que fije el
    # control. Subir percepción o capacidades a canary exige además la vara
    # (7 días en sombra, etc.). `signal_inbound_meta`: el 4.º argumento de la
    # señal; se aplica DESPUÉS del primer deploy de #372 (worker antes que la
    # API). Volver atrás = "off" + apply + Backend deploy.
    #
    # `prompt_turn_context` (2026-10-06): las notas del turno (hora, DATOS DEL
    # PEDIDO) salen de las instrucciones para que el caché de DeepSeek cubra
    # instrucciones + tools. Piloto `team` (solo internal_numbers); con la
    # calidad vista en Calidad LLM → "on". Volver atrás = "off" + apply + Backend
    # deploy.
    lab = {
      decisions_bundle        = "ventas-8"
      internal_numbers        = ["+573125671604"]
      perception_mode_ceiling = "canary"
      capabilities_ceiling    = "canary"
      workflow_v2_ceiling     = "canary"
      signal_inbound_meta     = true
      prompt_turn_context     = "team"
      # VACACIONES (operador, 2026-12-24): nadie recibe reactivación hasta el
      # 25 de enero de 2027. Al volver: 5.
      remarketing_max_touches = 0
    }
    # VACACIONES (operador, 2026-12-24): hasta el 25 de enero de 2027 el bot
    # contesta solo este aviso y los mensajes quedan en el chat. Ese día se apaga
    # solo; aun así, ANTES de volver: borrar este bloque, `remarketing_max_touches
    # = 5`, `reviews.mode = "on"`, apply de platform y Backend deploy (que prende
    # los servicios apagados con infra/scripts/vacation_box.sh).
    vacation = {
      until   = "2027-01-25"
      message = "¡Hola! 🤍 Estamos de vacaciones y volvemos el {fecha}. Tu mensaje quedó guardado; escríbenos desde ese día y con gusto te atendemos."
    }
    # Reseñas tras la entrega (#428): encendido para todos de una vez
    # (decisión del operador, 2026-10-22: «corregimos en el vuelo»). Invita a
    # calificar cada pedido entregado (formulario en la ventana de 24 h; si no,
    # la plantilla desde las 20 h). Apagar = "off" + apply + Backend deploy.
    # VACACIONES (2026-12-24): apagado hasta el 25 de enero de 2027. Al volver: "on".
    reviews = {
      mode = "off"
    }
    # Alertas del scorecard de ventas (Ciclo Colossus F4, 2026-11-03): los
    # issues [ALR] con la etiqueta origen:alerta van al repo PRIVADO del ciclo
    # (AgencyHubara es público); la recepción del ciclo los vuelve tarjetas.
    # Necesita además el token SCORECARD_ALERTS_GITHUB_TOKEN (fuera de banda);
    # sin él no se abre nada. Apagar = repo "" + apply + Backend deploy.
    eval_alerts = {
      repo = "einsteindark-edgm/hubara-ciclo"
    }
  }

  vincenzo = {
    api_url         = "https://api.vincenzo.example"
    callback_urls   = ["https://dashboard.vincenzo.example/callback", "http://localhost:5174/callback"]
    logout_urls     = ["https://dashboard.vincenzo.example/", "http://localhost:5174/"]
    enabled_plugins = "ads,agents_admin,catalog,chats,eta,orders,system_map"
  }
}
