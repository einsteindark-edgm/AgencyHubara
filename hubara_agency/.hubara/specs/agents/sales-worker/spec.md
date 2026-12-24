# Agent: sales-worker

> Behavior contract — bootstrap inicial 2026-05-25.
> Fuente: `hubara_agency/src/plugins/chats/workers/sales.py` +
> `hubara_agency/src/plugins/chats/agent/sales/`.

## Purpose

El **sales-worker** es el agente LLM (Claude/OpenAI) que conduce
conversaciones de venta vía WhatsApp para Hubara. Recibe inbounds del
cliente, los acumula en un workflow Temporal (`HubaraSalesSessionWorkflow`)
que decide cuándo responder, qué tools usar (catálogo, registro de
orden, escalación, UI rica) y cuándo terminar. Single-tenant por phone:
cada `wa_{phone}/` es un workspace aislado con su workflow + memoria.

## Requirements

### Requirement: Workspace por conversación

El sistema MUST aislar cada conversación en su propio workspace bajo
`hubara_vault/wa_{phone}/` con archivos canónicos: `IDENTITY.md`,
`SOUL.md`, `USER.md`, `TOOLS.md`, `AGENTS.md`, `memory/`, `skills/`,
`session_history.json`, `metadata.json`.

#### Scenario: Primera conversación con un phone

- GIVEN un phone `+57311XXX` sin workspace previo
- WHEN llega el primer inbound
- THEN `bootstrap_sales_session_activity` crea `wa_57311XXX/` con templates canónicos copiados de `hubara_vault/_templates/sales/`
- AND `metadata.json` se inicializa con `{active_route: "ventas", created_at: <ts>}` (default ROUTE_VENTAS de `platform/constants.py`)

#### Scenario: Conversación existente

- GIVEN `wa_57311XXX/` ya existe
- WHEN llega un nuevo inbound
- THEN `LoadOrStartSalesSession` lee `metadata.json` y decide:
  - si `active_route="ventas"` → arranca/signala workflow sales
  - si `active_route="humano"` → corta (no procesa, espera intervención)
  - si `active_route="remarketing"` → cancela remarketing scheduled + transfiere a sales y signala

### Requirement: Workflow turn-based con LLM

El `HubaraSalesSessionWorkflow` SHALL operar en **turn-based**: por cada
inbound nuevo (signal `add_user_message`), construye prompt con history +
tools disponibles, llama LLM (`llm_chat` activity), procesa response
(texto + tool calls), ejecuta tools secuencialmente, envía mensajes
outbound, y queda esperando el próximo signal.

#### Scenario: Turn simple con respuesta texto

- GIVEN un workflow activo y un signal `add_user_message("¿Tenés velas?")`
- WHEN el workflow procesa
- THEN llama `build_prompt` activity con history + tools registradas
- AND llama `llm_chat` activity → response `{text: "Sí, mirá:", tool_calls: []}`
- AND llama `send_whatsapp_message_activity("Sí, mirá:")`
- AND `record_turn` activity persiste sender=assistant
- AND queda esperando próximo signal

#### Scenario: Turn con tool calls

- GIVEN inbound `"mostrame velas de soya"`
- WHEN el LLM responde con tool call `search_products(query="soya")`
- THEN `execute_tool` activity ejecuta la tool y devuelve resultados
- AND el LLM se re-invoca con tool results en el contexto
- AND devuelve respuesta final con `present_products(handles=[...])` (decision tool)
- AND `flush_pending_ui_intents_activity` renderiza el catalog list message en WA

#### Scenario: Idle timeout (ghosting)

- GIVEN un workflow esperando signal sin recibir uno en > `idle_timeout_seconds`
- WHEN el timeout dispara
- THEN se invoca `decide_ghosting_action(workspace, ghosting_count)`
- AND si action="wait_longer" → workflow continúa esperando con timeout extendido
- AND si action="schedule_remarketing" → se invoca `schedule_remarketing_workflow_activity` y el sales workflow cierra
- AND si action="close_silently" → workflow cierra sin más outreach

#### Scenario: Cliente responde durante el turno de ghosting (corrientazo)

- GIVEN el idle timeout disparó y el turno de auto-etiquetado del ghosting está corriendo (`_force_shutdown` programado)
- WHEN llega un mensaje real del cliente antes de que ese turno toque outbound
- THEN el turno se interrumpe y se recompone con el mensaje del cliente (corrientazo)
- AND el shutdown programado por ghosting se CANCELA (el cliente volvió — la premisa del ghosting quedó invalidada)
- AND `flush_pending_ui_intents_activity` corre normalmente tras el turno recompuesto (los UI intents del turno SÍ llegan a WhatsApp)
- AND la sesión sigue viva esperando la próxima respuesta

#### Scenario: Idle timeout dinámico por Flow pendiente

- GIVEN un WhatsApp Flow fue enviado (e.g., `RequestShippingDetailsTool`) y el cliente no respondió
- WHEN se llega al timeout
- THEN `read_idle_timeout_seconds_activity` detecta el Flow pendiente y devuelve timeout extendido (default 5min → 30min)
- AND el workflow waitea más antes de decidir ghosting

### Requirement: El turno sobrevive a una caída total del LLM (2026-10-15)

Incidente 2026-10-15: DeepSeek se colgó, el respaldo `gemini-backup` no alcanzó
a entrar, `llm_chat` agotó sus reintentos y el `ActivityError` tumbó el workflow
con los mensajes del cliente adentro; el equipo los levantó a mano. En el
`HubaraSalesSessionWorkflowV2`, cuando `llm_chat` agota sus reintentos, el turno
SHALL NOT caerse: Temporal espera con un timer durable (1, 2, 4, 8 y después
10 min entre vueltas) y vuelve a llamar al modelo con el mismo turno. Cada
vuelta lee de nuevo la metadata (`read_reply_window`). El turno MUST rendirse
sin enviar nada (ni texto, ni componentes, ni el saludo, ni la verificación ③)
cuando una persona tomó el chat (`active_route == humano`) o cuando, después de
la espera, la respuesta ya no alcanzaría a salir 5 min antes de que cierre la
ventana de 24 h (`service_window_expires_at_ms`; sin ventana conocida, un día
desde la primera falla). Rendirse no pasa el chat al equipo (una falla técnica
no es un traspaso): deja un log de ERROR (`llm_outage_gave_up`), la traza del
turno con `suppressed_reason = llm_unavailable` y la razón, y lo que escribió el
cliente grabado en el historial del LLM. Cada vuelta deja un paso `llm_outage`
en la traza y un log de ERROR (`llm_outage_waiting`). Gate del turno compartido:
`llm-outage-wait-v1`. El V1 (congelado), remarketing y ETA no cambian.

#### Scenario: El modelo vuelve antes de que cierre la ventana

- GIVEN DeepSeek y el respaldo caídos: `llm_chat` falla del todo dos veces
- WHEN el turno espera 1 min, vuelve a llamar, espera 2 min y vuelve a llamar
- AND el modelo responde
- THEN el cliente recibe la respuesta y la sesión sigue viva
- AND la traza del turno trae dos pasos `llm_outage` con `retry: true`

#### Scenario: Lo que el cliente escribe durante la caída entra en la misma respuesta

- GIVEN el turno espera a que vuelva el modelo
- WHEN el cliente escribe otro mensaje durante la espera y el modelo vuelve
- THEN el turno se recompone (corrientazo) y el modelo lee los dos mensajes
- AND sale UNA respuesta

#### Scenario: La ventana de 24 h está por cerrar

- GIVEN el modelo sigue caído y la ventana cierra en 3 min
- WHEN `llm_chat` agota sus reintentos
- THEN el turno se rinde sin enviar nada y la sesión no falla
- AND la traza dice `suppressed_reason = llm_unavailable`, razón `window_closing`
- AND lo que escribió el cliente queda en el historial del LLM (sin respuesta del asistente)

#### Scenario: Una persona tomó el chat durante la caída

- GIVEN el chat pasó a `humano` (escalar, comprobante o reverso de pago solo escriben la metadata; «Intervenir» además termina el workflow)
- WHEN el turno vuelve a leer la metadata
- THEN se rinde con razón `human_took_over`: no envía texto, ni componentes, ni el saludo de primer contacto, ni le pide a Jev verificar o complementar

#### Scenario: La ruta de remarketing pegada no corta la espera

- GIVEN el ciclo de reactivación reclamó el chat (`active_route == remarketing`) y su turno murió por la misma caída
- WHEN el turno de ventas vuelve a leer la metadata
- THEN sigue esperando y responde cuando el modelo vuelve

#### Scenario: Un caso del laboratorio no espera

- GIVEN un turno del banco del laboratorio con el LLM caído
- WHEN `llm_chat` agota sus reintentos
- THEN el sandbox dice que la ventana ya cerró (`read_reply_window` falso) y el turno se rinde de una con su traza

### Requirement: Tools de catálogo

El sales-worker MUST tener acceso a tools que consulten el snapshot de
catálogo (mantenido por `catalog_sync`, plugin `catalog`) — NO consulta
Medusa live durante la conversación (latency + cuota).

#### Scenario: search_products

- GIVEN el snapshot del catálogo cargado en memoria
- WHEN el LLM invoca `search_products(query="soya", limit=5)`
- THEN se devuelve lista de productos matching (handle, title, price, variant_summary, thumbnail_url)
- AND la búsqueda es fuzzy + lemmatizada (matchea "velas de soya", "vela de cera de soja", etc.)

#### Scenario: filtro por categoría (determinista, typo-tolerante)

- GIVEN el snapshot con categorías `velas-religiosas` ("Velas Religiosas") y `velas-aromaticas` ("Velas Aromáticas")
- WHEN el cliente pide una categoría y el LLM invoca `search_products(q="", category="velas religosas")`
- THEN el resolver determinista (`platform/catalog/categories.py`) resuelve a `velas-religiosas` tolerando typo, plural y nombre parcial
- AND se devuelven SOLO los productos que pertenecen a esa categoría (pertenencia real, NO substring contra description)
- AND el envelope trae `category.matched` con el NOMBRE real de la categoría
- AND si la query es ambigua (ej. "velas") `matched` es null y `candidates` trae las categorías empatadas
- AND si no resuelve, `available` trae la lista CERRADA de categorías existentes — el agente NUNCA niega una categoría sin mirarla

#### Scenario: list_categories

- GIVEN el snapshot del catálogo cargado
- WHEN el LLM invoca `list_categories()`
- THEN se devuelve la lista cerrada de categorías con su nombre real y `product_count`
- AND el orden es estable (alfabético por nombre) entre turnos

#### Scenario: signo en otro color — la foto es referencia (Duo Zodiacal, 2026-09-23)

- GIVEN un producto multi-variante cuyo mapeo signo→color vive en `product.metadata["colores"]` (el color de la FOTO de cada signo; ej. Leo=naranja, Aries=rojo)
- WHEN el cliente pide un color que NO es el de la foto del signo elegido (ej. "Leo en rojo") y el LLM invoca `set_order_slot(diseno="Leo", color="rojo")`
- THEN se guardan los dos: la vela del Duo se hace en cualquier color de la paleta, en cualquier signo y sin costo extra (regla del operador, 2026-09-23)
- AND el envelope trae `custom_color` (`sign`, `photo_colors`, `color`) y el `summary` instruye a confirmar "la foto es de referencia; te la hacemos en rojo" — NUNCA hacerle elegir entre su signo y su color
- AND si el cliente da color sin signo, el envelope trae `signs_for_color` (qué foto muestra ese color) como referencia visual, sin empujar ese signo
- AND el color sigue siendo closed-list contra la paleta real (variantes, no tags stale); tolerante a género/número/acentos ("ROJAS" → "rojo")
- AND `get_product_by_handle` expone el mapeo como `variant_colors` en el detalle del producto

#### Scenario: Duo con signos distintos en plato y vela (2026-09-22)

- GIVEN una clienta que pide "el plato con el signo de Leo y la vela con el de Escorpio"
- THEN el agente confirma que SÍ se hace, al mismo precio; el signo de la vela va en `diseno` y el del plato en `notas`
- AND si no hay en stock, informa elaboración de 1 a 2 días (hasta 2 del mismo signo; 3 o más del mismo signo, el equipo confirma el tiempo) y que le envían foto al estar lista
- AND no confunde el color de la vela con el del plato (si no está claro, lo pregunta en una línea)

#### Scenario: tono pedido dentro de una familia de color (tolerancia de gama)

- GIVEN un producto cuyo catálogo ofrece una FAMILIA de color (tag `Color: Azul`, o alias `azul petróleo` en `variant_colors`)
- AND la tabla de familias del tenant (`config/color_families/families.yaml`, override por `COLOR_FAMILIES_PATH`, hot-reload por mtime) declara los tonos de cada familia en español (celeste, azul mar, marino… → azul; fucsia → rosado; lavanda → lila)
- WHEN el cliente pide un tono ("azul clarito", "azul mar", "celeste") y el LLM invoca `set_order_slot(color=<palabras del cliente>)`
- THEN el color se resuelve determinísticamente a la familia del catálogo y se persiste el color REAL (`Azul` / `azul petróleo`) — NO se rechaza
- AND el tono pedido queda en `notas` del draft para el operador ("Tono de color pedido por el cliente: 'azul clarito' (registrado como Azul)")
- AND el envelope trae `color_family` (`requested`, `captured`, `family`, `shade_requested`) y el `summary` instruye al agente a confirmar que SÍ manejamos ese color y a mostrar el tono real (`present_product_detail`) sin negarlo ni prometer el tono exacto
- AND una variación de género/número ("azules") se captura sin ceremonia de tono (`shade_requested: false`, sin nota)
- AND si la gama tiene VARIOS colores en el producto (ej. `Lila` y `Morado` para "lila o morado") el slot NO se adivina: `rejected` con `reason: color_family_ambiguous` y `candidates` para ofrecerlos
- AND si la familia pedida no existe en el producto ("vinotinto" con paleta Azul/Blanco) → `rejected` con `reason: color_family_not_offered`, `family: Rojo` y la paleta `available`
- AND una palabra sin familia conocida ("chartreuse") conserva el rechazo legacy; sin archivo de familias el matcheo vuelve a ser exacto (degrada abierto)
- AND los guiones de etapa (descubrimiento, variantes, FAQ del sales_script) MUST NOT responder "ese tono no lo manejo" cuando la familia existe

#### Scenario: opción del catálogo con « y » en el nombre (pedido #78, 2026-10-13)

- GIVEN un producto cuya opción o etiqueta real trae un separador en el nombre (Velas de deseos: `Color` = «Multicolor» / «Rojo y verde»)
- WHEN el LLM invoca `set_order_slot(diseno="Rojo y verde")` (o `color=` con una etiqueta `Color: Rojo y verde`)
- THEN el valor se guarda entero — el separador de elecciones múltiples («, », « y », « e », «/», «;») MUST NOT partir una opción que existe en la lista del producto
- AND una elección doble se reparte por la opción más larga que exista («Multicolor y Rojo y verde» → `Multicolor, Rojo y verde`); «Drakar y Café» se sigue partiendo en dos
- AND si el valor es de otro producto del catálogo, el rechazo trae `belongs_to` con ese producto

#### Scenario: la opción de Medusa se escoge antes de cerrar (···0686, 2026-10-14)

- GIVEN un producto con una opción de Medusa de dos valores o más y sin etiquetas que la nombren (Velas de deseos: `Color` = «Rojo y verde» / «Multicolor», etiqueta solo `Aroma: Navidad`; Duo Zodiacal: `Signo`)
- WHEN el LLM invoca `set_order_slot(producto=…, cantidad=…)` sin la opción
- THEN el borrador la anota en `order_draft.por_elegir` (no en `sin_opciones`), la etapa se queda en `etapa_variantes` hasta que el color, el diseño o el aroma del ítem tenga uno de sus valores, y el sobre trae `to_choose` y le pide preguntarla con `present_variant_picker` antes del resumen
- AND el color se valida contra esa opción si el producto no tiene etiquetas `Color:` ni `metadata.colores`
- AND una marca vieja (`sin_opciones: color` de antes del arreglo) se corrige en la siguiente llamada; un borrador sin `por_elegir` se lee como antes
- AND `present_order_confirmation` y `register_order` (este, solo con `closing_guard`: el operador del panel no se frena) MUST NOT salir sin uno de sus valores en la línea (color, diseño, aroma o `variant_label`) o en el borrador: vuelven con `variant_not_chosen` y lo que falta escoger. Sin catálogo o sin el producto, no frenan
- AND en `ventas-7`, en `etapa_variantes`, preguntar cómo pagar, dar los datos de envío o confirmar pide `present_variant_picker` en ese turno (fila del contrato); el envío sigue pidiendo sus tarifas

#### Scenario: la cantidad de un producto que se cobra por caja son cajas (···0686, 2026-10-14)

- GIVEN un producto que se cobra por caja, que la tienda declara en su paquete (`domain.yaml: sold_by_box`; decisión del operador: SOLO las velas de deseos, 12 las cuadradas y 10 las onduladas): las Velas de deseos cuadradas a $25.000 la caja de 12
- WHEN el LLM invoca `set_order_slot(cantidad="24")` (o una línea de `lineas`) tras «Dos cajas de 12, ¿cómo sería el envío y el pago?»
- THEN desde una caja entera (24 de 12, no 2) decide la capacidad `cajas` (ventas-7): Jev lee lo último de la charla y las dos cuentas («24 cajas = 288 velas, $600.000» / «24 velas = 2 cajas, $50.000») y dice si pide esa cantidad de CAJAS
- AND «velas» anota las cajas que son (`cantidad: "2"`) y el sobre lo dice; «cajas» deja la cantidad
- AND la duda (sin Jev, la regla siempre duda) no anota la cantidad: vuelve al modelo con las dos cuentas UNA vez por mensaje del cliente (`cajas_revisadas`); el segundo intento con la misma cantidad se anota
- AND menos de una caja, cualquier otro producto (aunque su descripción hable de una caja) y `ventas-6` no cambian; en las velas de deseos el sobre dice que la cantidad es de cajas. La descripción de `cantidad`, `TOOLS.md` y `escalate_to_human` no hablan de cajas
- AND en las velas de deseos una cantidad en palabras («3 cajas (36 unidades)») no se anota: vuelve al modelo para que mande solo el número de cajas (quien lee el borrador solo entiende números)
- AND con un ítem del borrador sin cantidad (36 velitas de las onduladas no son cajas enteras y no se anotaron), el revisor de hechos de `send_reply` no juzga el pago ni la cifra del cliente: sin cantidad no hay subtotal (antes contaba 1 caja, $22.500, y el bot «corrigió» que el contra entrega no aplicaba)

#### Scenario: el catálogo que lee el bot dice la caja de lo que se cobra por caja (laboratorio, 2026-10-14)

- GIVEN las velas de deseos declaradas en `domain.yaml: sold_by_box` (12 la cuadrada, 10 la ondulada)
- WHEN el LLM invoca `search_products` o `get_product_by_handle` y el resultado trae una de ellas
- THEN el producto lleva `por_caja` y `se_vende_por_caja` («caja de 12 unidades: el precio es el de la caja y la cantidad del pedido es el número de cajas (36 unidades → cantidad 3); al por mayor se cuenta en cajas (más de 20)»)
- AND los demás productos y `ventas-6` no cambian (sin `sold_by_box`, nada lo lleva)
- AND sin esto, en el laboratorio: «una caja de las de 12 y una de las de 10» → «no manejamos cajas de 12 ni de 10»; «Dos cajas de 12» → las onduladas; «me vendes 36 velitas?» → a un colega como pedido al por mayor

#### Scenario: el cliente nombra la caja de otro producto (···0686, 2026-10-14)

- GIVEN el cliente escribió «Dos cajas de 12, ¿cómo sería el envío y el pago?» (la caja de 12 es la de las Velas de deseos cuadradas)
- WHEN el LLM invoca `set_order_slot(producto="Velas de deseos onduladas", …)` (o con `lineas`) y las onduladas, que traen 10, aún no están en el pedido
- THEN como el cliente nombró el tamaño de la caja de otro producto y no el de este (`pack_quantity.other_box_named`), decide la capacidad `caja_nombrada` (ventas-7): Jev lee lo último de la charla y dice si quiere el otro producto
- AND «otro» y la duda (sin Jev, la regla siempre duda) no anotan el producto (los datos de envío de la misma llamada sí): el sobre dice cuál es la caja que nombró, UNA vez por mensaje del cliente (`caja_nombrada_revisada`); el segundo intento se anota
- AND «este», un cliente que nombró la caja de este producto, un producto que ya está en el pedido, lo que no va por caja y `ventas-6` se anotan como siempre

#### Scenario: unas velas sueltas no son un pedido al por mayor (laboratorio, 2026-10-14)

- GIVEN el cliente escribió «Hola! me vendes 36 velitas?» y las velas de deseos se cobran por caja (`sold_by_box`)
- WHEN el LLM invoca `escalate_to_human(reason_category="BULK_ORDER", …)`
- THEN si el cliente dio una cifra que pasa de 20 pero, contada en velas, cabe en 20 cajas o menos (`pack_quantity.candle_counts`: 36 = 3 cajas de 12), decide la capacidad `por_mayor` (ventas-7): Jev lee la charla con la nota del asesor para el colega y dice si pide uno de los productos que van por caja y si su número cuenta velas sueltas
- AND «velas» y la duda (sin Jev) NO escalan: la ruta no cambia y el modelo recibe lo que se cobra por caja y las cuentas («en Velas de deseos cuadradas, 36 velas = 3 cajas»), UNA vez por mensaje del cliente (`por_mayor_revisado`); el segundo intento escala
- AND «por_mayor» («necesito 25 cajas», «30 velas Luz Serena para un evento»), una cifra que no cabe en 20 cajas (300 velitas), otra razón de escalación y `ventas-6` escalan como siempre
- AND el worker le inyecta a la tool el historial de la sesión (`build_session_history_reader`)
- AND lo mismo ANTES de enviar un texto que le promete un colega por la cantidad sin llamar la tool (laboratorio A/B del 2026-10-15, capas como en producción: «son 3 cajas. Para esa cantidad te coordino con un colega» y la red del relevo prometido lo pasaba al equipo): con una cifra que cabe en cajas y el texto que promete el relevo (`relevo`), `send_reply` y las tarjetas lo retienen con las cuentas si `por_mayor` dice «velas» o duda (`checks: ["por_mayor"]`, una vez por mensaje del cliente, como los demás hechos)

#### Scenario: get_product_by_handle

- GIVEN un handle válido `wax-soja-vainilla`
- WHEN el LLM invoca `get_product_by_handle("wax-soja-vainilla")`
- THEN se devuelve product detail completo (variants, prices, images, description, stock)
- AND si el handle no existe, devuelve `{error: "product_not_found"}`

#### Scenario: medidas de la pieza (2026-09-22)

- GIVEN un producto con `height`/`width`/`length`/`weight` cargados en Medusa (nivel producto; si no, la primera variante que los tenga — misma regla que la web)
- WHEN `catalog_sync` hace el pull
- THEN el snapshot guarda `dimensions` (`height_cm`, `width_cm`, `length_cm`, `weight_g`); un 0 en Medusa es "sin dato", no una medida
- AND `search_products` y `get_product_by_handle` exponen `medidas` como UNA línea ("alto 9 cm, ancho 6 cm") SOLO si hay dato
- AND el agente las cita como aproximadas (pieza hecha a mano); sin `medidas` NO las inventa ni dice que no existen: ofrece la foto y, si la medida decide la compra, `escalate_to_human("CATALOG_GAP")`
- AND las medidas NO viajan a Meta: el item del catálogo y su hash son idénticos con o sin ellas (`tests/catalog_sync/test_meta_ignores_dimensions.py`)

#### Scenario: Snapshot stale

- GIVEN la copia local del catálogo cumplió `CATALOG_MAX_AGE_MINUTES` (30) sin actualizarse
- WHEN se invocan tools de catálogo
- THEN devuelven los datos de la copia: para el bot es la verdad de la conversación
- AND el envelope de `search_products` NO trae `stale` ni `manifest`: la edad de la copia queda en el log y en el dashboard (`GET /api/catalog/snapshot`), con la misma regla (vieja desde que cumple el tope, inclusive)
- AND el refresco de la copia es MANUAL: el botón Sync del dashboard (no hay Schedule ni horario; decisión del operador 2026-10-06)
- AND si el snapshot está corrupto o no cargado, las tools devuelven `{error: "catalog_unavailable"}` y el LLM debe decirle al cliente "estoy verificando..."

#### Scenario: «¿Qué productos tienen?» (incidente 2026-10-06)

- GIVEN el cliente pide ver qué hay o el catálogo
- WHEN el LLM llama `present_products` sin handles (sin buscar antes)
- THEN la tool lee el catálogo completo de la copia local y, si cabe en la lista de productos de WhatsApp (hasta 30 productos en hasta 10 secciones), lo encola en UN intent por categoría: el cliente lo recibe en UN mensaje
- AND si no cabe, el cliente recibe sus categorías en una lista (una fila por categoría con cuántos productos tiene, id `categoria:<slug>`; con más de 10, las 10 con más productos y las demás nombradas en el texto; los productos sin categoría, y los de una categoría «Otros» real, en UNA fila «Otros»); con una sola categoría el menú sobra y salen sus primeros 30
- AND cuando elige una, el LLM recibe `[el cliente eligió la categoría: <nombre> (category="categoria:<slug>")]` y `present_products(category=…)` le muestra los de esa categoría (hasta 30; si hay más, la tool lo dice): con el id de la fila, sin preguntarle al motor; con lo que escribió el cliente, lo decide la capacidad `categoria` del motor, igual que en `search_products`
- AND un producto sin precio no entra al mensaje; con el catálogo de WhatsApp conectado tampoco uno sin foto (el criterio del push a Meta; la lista de respaldo, que es texto, no la necesita): queda un warning y el envelope lo dice (`incomplete`); si ninguno de una categoría puede ir, el LLM recibe cuáles existen y qué les falta
- AND sin el catálogo de Meta (o si Meta lo rechaza), la lista de respaldo (`interactive.list`) sale en páginas de a 10 filas: nada se recorta en silencio; una página que no llega queda en `ui_intents_failures` y las citas apuntan a la primera
- AND el historial del dashboard (que también lee Jev) dice qué menú de categorías vio el cliente y de qué categoría era una lista

### Requirement: Tool de cierre — register_order

El sales-worker MUST poder cerrar la venta vía `register_order` tool que
crea una draft order en Medusa (o stub local si Medusa no configurado).

#### Scenario: Registration exitosa contra Medusa

- GIVEN env `MEDUSA_REGION_ID` + `MEDUSA_SALES_CHANNEL_ID` configuradas
- WHEN el LLM invoca `register_order` con payload completo (customer, items, shipping)
- THEN `MedusaOrderRegistration` adapter hace `POST /admin/draft-orders`
- AND devuelve `{success: true, order_id: "draft_01HXX...", total, currency}`
- AND `dispatch_event_activity` publica `OrderRegistered` al EventLog
- AND el LLM continúa con `present_order_confirmation` para mostrar resumen al cliente

#### Scenario: Stub fallback (Medusa no configurado)

- GIVEN Medusa no configurado
- WHEN se invoca `register_order`
- THEN `StubOrderRegistration` adapter persiste el payload en `metadata.json[failed_order_registrations[]]` con `order_id="HUB-{uuid}"`
- AND devuelve `{success: true, order_id: "HUB-...", warning: "stub_mode"}`
- AND el cliente recibe confirmación normalmente (no se entera del stub)
- AND el `vault-orders` endpoint expone el stub para reconciliación manual

#### Scenario: Medusa rechaza el payload

- GIVEN Medusa configurado pero rechaza el `POST /admin/draft-orders` (5xx o validation error)
- WHEN la tool corre
- THEN se persiste el payload en `metadata.json[failed_order_registrations[]]` con `kind="failed"`, `error_detail`
- AND la tool devuelve `{success: false, error_detail: "..."}`
- AND el LLM debe decirle al cliente "tuvimos un problema, te confirmamos en un momento"

#### Scenario: Nota operativa del portavelas viaja al humano (solo si el pedido lo incluye)

- GIVEN `register_order` devolvió `registered=true`
- AND algún ítem del pedido es un producto que trae portavela según el catálogo (`metadata.portavelas` explícito, o mención "portavela" en título/description — hoy el Dúo Zodiacal)
- WHEN la tool arma el `order_registered_decision.motivo` (el texto que la red de seguridad `ensure_payment_pending_closure` escribe en `metadata.motivo` al escalar)
- THEN el envelope SHALL traer `portavelas.included=true` + `order_registered.portavelas_included=true`
- AND el motivo SHALL incluir la nota "enviarle al cliente foto de los colores disponibles del portavelas para que escoja"
- AND el envelope instruye al LLM a incluir la misma nota en el `summary` de `escalate_to_human(PAYMENT_VERIFICATION_PENDING)`
- AND a avisarle al comprador en la despedida que le enviarán una foto con los colores disponibles del portavelas para que escoja (nunca "al finalizar el pago": quien paga contra entrega no entiende cuándo)

#### Scenario: Pedido sin portavelas — nadie habla del portavelas (run 943e6bff, 2026-09-07)

- GIVEN `register_order` devolvió `registered=true`
- AND ningún ítem del pedido trae portavela (o el catálogo no está disponible / el handle no resuelve — la tool es conservadora)
- THEN el envelope SHALL traer `portavelas.included=false` y el motivo MUST NOT mencionar el portavelas
- AND el envelope instruye al LLM a NO mencionar el portavelas ni sus colores, ni al cliente ni en el summary
- AND si igual el LLM escribe una oración sobre el portavelas en la despedida, el workflow (gate `portavelas-notice-guard-v1`) SHALL removerla antes de enviar y de persistir, dejando el resto del mensaje intacto (si no queda texto, envía la despedida mínima "Listo, tu pedido quedó registrado 🤍. Gracias por elegir a Hubara.")

### Requirement: Política de color del portavelas

El sales-worker MUST responder a la pregunta por el color del portavelas
(el "plato") que se escoge después, con una foto de los colores disponibles
(regla del operador 2026-09-23), y MUST NOT tratarlo como variante
del pedido (no se fija con `set_order_slot` ni se ofrece con picker). La
política aplica SOLO a los productos que traen portavela (hoy el Dúo
Zodiacal); el agente MUST NOT mencionar el portavelas por su cuenta cuando
el pedido no incluye uno.

#### Scenario: Cliente pregunta el color del portavelas

- GIVEN una conversación en cualquier etapa del funnel
- WHEN el cliente pregunta de qué color es el portavelas
- THEN el agente responde que el color del portavelas lo escoge después: le envían una foto con los colores disponibles
- AND MUST NOT decir "al finalizar el pago" (2026-09-22: la clienta pagaba contra entrega y preguntó dos veces de qué color quedaba)
- AND NO promete un color específico ni lo registra como slot del pedido

### Requirement: Datos de envío — quién recibe (2026-08-31)

El formulario de datos de envío (WhatsApp Flow `shipping_v2` y su fallback
de texto plano) MUST incluir el **nombre de quien recibe** (obligatorio) y
el **número de cédula de quien recibe** (opcional). `register_order` MUST
rechazar (`registered=false`, `error_detail=missing_receiver_name`) un
registro sin `shipping.receiver_name`; el nombre viaja a
`shipping_address.first_name/last_name` de la draft order Medusa y la
cédula (si está) a `metadata.receiver_national_id`.

#### Scenario: Registro sin nombre de quien recibe

- GIVEN el LLM invoca `register_order` sin `shipping.receiver_name`
- WHEN la tool corre
- THEN devuelve `registered=false` con `error_detail=missing_receiver_name` SIN llamar al port
- AND el summary instruye recolectar el dato (`set_order_slot(nombre_recibe=...)`) y reintentar

#### Scenario: Cédula opcional

- GIVEN el cliente no dio cédula
- WHEN se registra el pedido con los demás datos completos
- THEN el registro procede normalmente y ningún campo de cédula viaja a Medusa

### Requirement: Formas de pago informadas (2026-08-31)

El sales-worker MUST informar exactamente TRES formas de pago, con sus
condiciones: **contra entrega** (compras desde $45.000 COP en productos,
umbral INCLUSIVO — `config/shipping.py`; el valor del envío se calcula con la
transportadora), **pago anticipado** (Nequi o llave
3229041190) y **link de pago** (recargo adicional de 1,5% sobre la venta
con Nequi o Bancolombia, 2,69% con otros bancos). "Tarjeta" ya NO es una
opción directa (queda cubierta por el link de pago). Los ids de método en
`register_order` son `cash_on_delivery` / `transfer` / `payment_link`
(`card` queda solo como legacy de lectura).

#### Scenario: Instrucciones deterministas de pago anticipado

- GIVEN un pedido registrado con `payment_method=transfer`
- WHEN el flush procesa el intent `payment_instructions`
- THEN el mensaje incluye la llave/Nequi (default 3229041190, override `PAYMENT_NEQUI_NUMBER`) y, si `PAYMENT_TRANSFER_*` está completo en env, el bloque bancario verbatim
- AND con la llave desactivada (`PAYMENT_NEQUI_NUMBER=""`) y sin config bancaria completa NO se envía nada (fail-closed)

#### Scenario: Desglose de lo que paga el cliente (2026-09-07)

- GIVEN un pedido registrado con `payment_method` transfer o payment_link (montos validados por SEC-07: subtotal = Σ ítems, total = subtotal + envío)
- WHEN el flush renderiza el intent `payment_instructions`
- THEN el mensaje muestra `*Productos*`, `*Envío*` (o "sin costo" si es 0, que solo alcanza un intent encolado antes de la regla "Sin envío gratis") y `*Total*` (`*Total sin recargo*` para link de pago), en ese orden, antes de la referencia del pedido
- AND un intent sin `subtotal_cop`/`shipping_cop` (encolado antes del deploy) sigue mostrando la línea única `*Valor*` — el sistema nunca inventa un reparto

#### Scenario: Aviso determinista del link de pago

- GIVEN un pedido registrado con `payment_method=payment_link`
- WHEN el flush procesa el intent
- THEN el cliente recibe el aviso de que el link llega por el chat, con el recargo (1,5% / 2,69%) y el valor sin recargo
- AND el link real lo genera el humano tras la escalación `PAYMENT_VERIFICATION_PENDING`

### Requirement: El valor del envío nunca es definitivo (2026-09-07)

Las tarifas de envío publicadas ($7.900 Bogotá y municipios cercanos,
$16.940 nivel nacional) son MÍNIMAS: el valor final lo recalcula la
transportadora antes de despachar según tamaño y peso. El sistema MUST NOT
darle al cliente un valor de envío como definitivo. Con **contra entrega**
el envío se paga al recibir, así que el resumen del pedido MUST NOT mostrar
valor de envío ni total; con **pago anticipado / link de pago** el envío se
cobra por adelantado con la tarifa mínima y el resumen MUST aclararlo como
tal. Los textos viven en `config/shipping.py` (`SHIPPING_RATES_MESSAGE`,
`ORDER_SUMMARY_SHIPPING_NOTE`); el LLM no los redacta.

#### Scenario: Pregunta por el valor del envío → mensaje estándar

- GIVEN el cliente pregunta cuánto vale / cuesta el envío
- WHEN el LLM invoca `send_shipping_rates` (sin parámetros)
- THEN el flush envía EXACTAMENTE `SHIPPING_RATES_MESSAGE` (tarifas mínimas Bogotá / nacional + "el valor definitivo se confirma al despachar"), ignorando cualquier param del intent
- AND la tool corta el turno (L-11): el mensaje ES la respuesta, sin burbuja adicional reformulando tarifas
- AND el historial del dashboard registra el texto real enviado

#### Scenario: Resumen del pedido contra entrega — envío "Por confirmar"

- GIVEN el LLM invoca `present_order_confirmation` con `payment_method=cash_on_delivery` y `shipping_cop` (la tarifa mínima publicada; ver "Sin envío gratis")
- WHEN el flush renderiza el intent `order_confirmation`
- THEN el body muestra los ítems, `Subtotal productos: $X COP`, `Envío: Por confirmar*`, `📍 Dirección: …`, `💳 Medio de pago: Contra entrega` y la nota `📌 El valor final del envío se recalculará directamente con la transportadora antes de despachar y te lo confirmaremos para cerrar tu pedido.`
- AND NO aparece el valor del envío ni una línea de total
- AND `shipping_cop`/`total_cop` siguen viajando en el intent (analytics + consistencia con `register_order`) y el envelope al LLM no trae un total con envío

#### Scenario: Resumen del pedido pago anticipado / link — envío como tarifa mínima

- GIVEN el LLM invoca `present_order_confirmation` con `payment_method` transfer o payment_link
- WHEN el flush renderiza el intent `order_confirmation`
- THEN el body muestra `Subtotal productos: $X COP`, `Envío (tarifa mínima): $Y COP` y `Total: $Z COP`, seguidos de dirección y medio de pago (el render de `Envío: sin costo` para 0 solo lo alcanza un intent encolado antes de la regla "Sin envío gratis")
- AND NO aparece "Por confirmar" ni la nota 📌 (solo aplican a contra entrega)
- AND el envelope al LLM trae el total y le pide aclarar "tarifa mínima" si menciona el envío

#### Scenario: Sin envío gratis — el envío es siempre una tarifa publicada (decisión del operador, 2026-09-23)

El envío lo cobra la transportadora a su tarifa y no lleva descuentos ni
"envío gratis" (la promoción de remarketing "Envío Gratis por objeción de
precio" se eliminó). El `shipping_cop` que manda el LLM es un monto (L-19):
el sistema lo compara contra la tabla (`config/shipping.py`).

- GIVEN el LLM llama `present_order_confirmation` con un `shipping_cop` que no es una tarifa publicada ($7.900 / $16.940), p. ej. 0
- THEN responde `queued=false, error=shipping_mismatch` con las tarifas publicadas y NO encola nada
- AND GIVEN el LLM llama `register_order` con un envío que no es tarifa publicada, o con la nacional para Bogotá
- THEN responde `registered=false, error_detail=shipping_mismatch` y el pedido NO llega a Medusa (aunque subtotal + envío = total)
- AND fuera de Bogotá valen $7.900 (municipio cercano) y $16.940 (nacional): no hay lista de municipios cercanos y lo decide el bot con la política publicada
- AND con contra entrega el bot igual pasa la tarifa publicada y registra total = subtotal + envío − cupón (la confirmación no le da un total)
- AND los rechazos de validación de `register_order` (`shipping_mismatch`, `amount_mismatch`, `price_mismatch`, `missing_receiver_name`) llevan `error`: el bot corrige y reintenta, y solo el rechazo de Medusa (sin `error`) escala `ORDER_REGISTRATION_FAILED`
- AND remarketing NUNCA ofrece envío gratis ni descuentos, tampoco si el cliente dijo que estaba caro; lo único que puede recordar es el cupón que ya le dio la campaña que abrió la conversación, tal como vino

### Requirement: El precio sale del catálogo, nunca del anuncio ni del cliente (2026-09-16)

Incidente run ebbc203d: el referral del anuncio traía "$45.000", el catálogo
tenía el set a $49.500, el bot cotizó el del anuncio, el formulario de envío
ocultó "Contra entrega" (umbral estricto) y el resumen salió a $49.500 sin
explicación. El sales-worker MUST tomar todo precio de producto del catálogo
(snapshot o live verificado); ningún monto que provenga del LLM, del anuncio
o del cliente MUST llegar a un componente, al resumen ni a Medusa.

#### Scenario: El anuncio no es fuente de precio

- GIVEN un primer inbound con referral CTWA cuyo headline/body trae montos ("💲 $45.000")
- WHEN el ingest arma el banner `[el cliente vino desde un anuncio…]`
- THEN los montos del creative van enmascarados (`[precio omitido: usa el del catálogo]`) y el resto del texto se conserva

#### Scenario: El formulario de envío calcula el total desde el catálogo

- GIVEN el LLM invoca `request_shipping_details(items=[{handle, quantity}])`
- WHEN la tool resuelve los handles en el catálogo
- THEN el total del Flow, el resumen del header y la disponibilidad de contra entrega (desde $45.000 en productos, inclusive) salen del catálogo
- AND un `order_total_cop` que aún mande el LLM se ignora; un handle inexistente devuelve `unknown_handle` sin mostrar nada al cliente

#### Scenario: La verificación fija los precios y detecta lo cotizado en el chat

- GIVEN el LLM invoca `verify_order_for_checkout`
- WHEN la verificación live responde
- THEN el envelope trae `unit_price_cop` por ítem y `subtotal_cop` (live si Medusa cambió, si no snapshot) y el ledger `metadata.checkout_verification` queda persistido
- AND si el bot escribió en el episodio un monto que no es precio de catálogo (ni múltiplo/suma de líneas, ni monto de política en su contexto), el envelope trae `quoted_price_mismatch=true` con los montos y la instrucción de aclararlo ANTES de presentar la confirmación

#### Scenario: Confirmación y registro rechazan cualquier otro precio

- GIVEN `present_order_confirmation` o `register_order` reciben un `unit_price_cop` distinto del catálogo (snapshot) y del live verificado
- WHEN la tool valida los ítems
- THEN responde `price_mismatch` con el precio esperado, no encola el resumen ni registra en Medusa
- AND con el catálogo caído (sin referencia) degrada a SEC-07 + gate humano de pago en vez de bloquear la venta

#### Scenario: Umbral de contra entrega inclusivo y único

- GIVEN un pedido con $45.000 exactos en productos
- WHEN el formulario de envío (Flow o texto plano) arma las formas de pago
- THEN "Contra entrega" aparece; el umbral vive en `config/shipping.py` y los prompts lo citan como "desde $45.000 en productos"

#### Scenario: Los precios de lo que buscó y mostró sobreviven el historial (2026-10-26)

- GIVEN el historial que leen los turnos siguientes (complemento, ghost, el próximo mensaje) guarda cada resultado de tool cortado a 500 caracteres (`exoclaw_conversation`)
- WHEN `search_products` o `present_products` (con handles, una categoría o el catálogo completo) responden
- THEN su resultado trae, antes de la lista, `prices`: el rango («de $47.000 a $54.000») y el precio de cada producto, del catálogo
- AND con una lista que no cabe en el corte, el rango queda (incidente: el turno de complemento solo veía el primer precio y el bot escribió «desde $47.000 hasta $89.900»)

### Requirement: Tools de UI rica (decision tools)

El sales-worker MUST tener 11 decision tools que emiten UI intents
renderizados post-LLM como mensajes WhatsApp nativos:
`present_product_detail`, `present_products`, `present_product_gallery`,
`present_variant_picker`, `present_order_confirmation`,
`request_shipping_details`, `react_to_message`, `send_quick_replies`,
`send_contact_card`, `send_cta_url`, `send_shipping_rates`.

#### Scenario: present_products renderiza catalog list message

- GIVEN el LLM invocó `present_products(handles=["a", "b", "c"])`
- WHEN el workflow flushea UI intents
- THEN se envía un mensaje WA tipo `interactive.list` con header, body, footer, sections
- AND cada section item incluye title, description, image_url del producto
- AND el cliente puede tappear → genera inbound con `list_reply.id=<handle>`

#### Scenario: present_variant_picker para >=4 variants

- GIVEN un producto con ≥4 variantes (aromas, colores)
- WHEN el LLM invoca `present_variant_picker(product_handle, variants)`
- THEN se renderiza una lista WA tappable con un emoji curado por variant (de `variant_emoji.py`)
- AND el emoji NO lo elige el LLM (closed-list interno, evita repetición fea de 🌿🌿🌿)

#### Scenario: send_quick_replies en saludo inicial

- GIVEN primera conversación, mensaje "hola"
- WHEN el LLM responde con saludo + `send_quick_replies([{title: "Ver catálogo"}, {title: "Promos"}, {title: "Hablar con alguien"}])`
- THEN se envía un mensaje WA tipo `interactive.button` con 3 botones
- AND el cliente puede tappear → genera inbound con `button_reply.title`

### Requirement: Saludo garantizado en el primer contacto (2026-09-11)

En el PRIMER intercambio de una conversación (el historial que ve el LLM no
tiene ningún mensaje del agente), el cliente MUST recibir la Burbuja 1 del
guion de apertura (saludo según la hora de Bogotá + propuesta de valor) ANTES
de cualquier menú o componente visual, sin depender de dónde el LLM puso el
texto. Motivación: runs dc32f7fe y 3ce50ef3 (CTWA "amor y
amistad") — el LLM saludó como content junto a `search_products` (descartado
por el default-deny) y cerró el turno con `present_products` → menú sin saludo.
La decisión es pura (`first_contact_greeting.should_send_first_contact_greeting`)
y la hora vive en la activity `build_first_contact_greeting` (R-DET). Gated por
`workflow.patched("first-contact-greeting-v1")`.

Primer contacto = el cliente nunca había hablado con la tienda (`ep_001`).
Delta 2026-10-06 (PR #390): un cliente que VUELVE (episodio nuevo después de
otro; el historial del LLM se corta al empezarlo y su primer mensaje llega con
«[Conversación anterior con este cliente, ya cerrada: …]» adelante, así que
PARECE nuevo) NO es primer contacto. El workflow no le inyecta la Burbuja 1
(`returning-customer-no-welcome-v1`) y el guion (`SOUL.md`,
`etapa_descubrimiento`) le dice al LLM que no dé la bienvenida de marca ni la
propuesta de valor y que siga la nota del turno: episodio nuevo, cortesía o
respuesta a campaña. El guion no le ordena saludar ni preguntar en qué ayudar:
la nota de la campaña dice «No vuelvas a saludar» y la de cortesía «no
preguntes en qué más puedes ayudar».

#### Scenario: primer contacto que sale por present_products sin saludo

- GIVEN el historial no tiene mensajes del agente (primer contacto)
- AND el LLM saluda como content junto a `search_products` y termina el turno con `present_products(intro_text="Estas son nuestras piezas para amor y amistad:")`
- WHEN el workflow procesa el turno
- THEN envía la burbuja "¡Buenas noches! Bienvenido a *Hubara*, velas artesanales hechas a base de cera de palma, a mano en Colombia." (saludo según hora) ANTES del flush del menú
- AND la persiste al dashboard como mensaje del agente
- AND la envía UNA sola vez (el turno de ghosting no re-saluda)

#### Scenario: cliente con conversación previa no recibe re-saludo

- GIVEN el historial ya tiene mensajes del agente
- WHEN un turno termina con `present_products`
- THEN NO se inyecta ninguna burbuja de saludo (regla del guion: retomar el hilo)

#### Scenario: cliente que vuelve con un saludo (2026-10-06)

- GIVEN el cliente cerró un episodio hace 11 días y escribe «Buenas»
- AND su primer mensaje del episodio nuevo llega con «[Conversación anterior…]» adelante
- WHEN el LLM responde ese turno y los siguientes
- THEN ningún texto del episodio trae «Bienvenido a *Hubara*» ni la propuesta de valor (APE-04)
- AND el turno sigue la nota que trae (con `ventas-3`: si Jev dice que es solo un saludo, `cortesia` no lo marca y la nota es la del episodio nuevo, no la de cortesía)

#### Scenario: el saludo ya viajó en el canal legítimo

- GIVEN primer contacto
- AND el `intro_text` de la tool (o una burbuja de texto del turno) ya contiene "Buenas noches" / "Bienvenido" / "Hola"
- WHEN el workflow procesa el turno
- THEN NO duplica el saludo

#### Scenario: turno de texto solo

- GIVEN primer contacto
- WHEN el LLM responde solo texto (sin tools outbound), ej. "¡Buenas tardes! Bienvenido a *Hubara*... ¿Buscas algo para ti o es para regalo?"
- THEN el texto sale como siempre y no se inyecta nada (caso run a15bb71c)

Delta 2026-11-03 (`ventas-8`, saludo v2; informe de huecos de producción, bot
V2). Con Jev decidiendo `saludo`:

- Un «hola» o una bienvenida sin la hora NO cuentan como saludo: Jev contesta
  si algún mensaje saluda con la hora del día Y nombra a la tienda; si no, sale
  la Burbuja 1 (APE-01).
- El primer contacto de verdad es «la tienda nunca escribió»: el egreso lee del
  historial las horas desde el último mensaje de la tienda (`hours_since_store`,
  la cuenta de la vista `reply_gap`). Si la tienda ya escribió (una campaña, un
  colega, otro episodio), la Burbuja 1 NO sale.
- Fuera de ese primer contacto, `saludo_repetido` SHALL quitar del texto que
  sale (también el de `send_reply`) las oraciones que dan la bienvenida o
  presentan la tienda como si fuera la primera vez (APE-04: el modelo, no la
  burbuja, le escribía «Bienvenido a *Hubara*, velas artesanales…» al cliente
  que volvía). La regla de palabras del paquete propone; Jev decide; si todo el
  texto es la bienvenida, sale igual. Sin Jev no revisa.

#### Scenario: «¡Hola!» ya no deja sin la burbuja (ventas-8)

- GIVEN primer contacto y la tienda nunca escribió
- WHEN el único texto del turno es «¡Hola! ¿En qué te ayudo?»
- THEN Jev contesta que no saluda con la hora ni nombra a la tienda y sale la Burbuja 1

#### Scenario: el cliente contesta una campaña (ventas-8)

- GIVEN el historial del LLM no tiene mensajes del agente, pero la tienda le escribió hace 20 horas
- WHEN el turno sale
- THEN NO sale la Burbuja 1
- AND si el texto le da la bienvenida a Hubara, `saludo_repetido` la quita

#### Scenario: el cliente vuelve en otro episodio (informe de huecos, 2026-11-03)

- GIVEN el primer turno del segundo episodio
- WHEN el modelo escribe «Buenos días. Bienvenido a *Hubara*, velas artesanales hechas a base de cera de palma… ¿Buscas algo para regalar o para tu casa?»
- THEN sale «Buenos días. ¿Buscas algo para regalar o para tu casa?» (guarda `regreeting_guard`)

### Requirement: Lo que la tienda no dice y lo que el pedido ya tiene (`ventas-8`, 2026-11-03)

Con `ventas-8`, el egreso de V2 (que ve el texto final y el de `send_reply`)
SHALL pasar el texto por `despedida`: las oraciones con una frase que la tienda
no dice (dar la compra o el pago por hechos, «caso cerrado», «pedido
transferido», «te confirmo en un rato», «ahí te dejé», «te cuadro el pedido»;
frases del paquete) que Jev confirma se quitan, y si no queda nada con el pedido
registrado, sale la despedida aprobada del dominio (CIE-05). Sin pedido
registrado y sin nada que quede, el texto sale igual.

`send_reply` SHALL devolver UNA vez por mensaje del cliente el texto que le
vuelve a pedir un dato que el pedido ya tiene (`repregunta`: la cantidad de cada
producto y los datos de envío y de pago del borrador; VAR-06, ENV-04), con lo
que ya está en el pedido (sin el valor de un dato personal). Solo si el texto
pregunta algo; los datos salen del borrador (nunca uno que falta). El segundo
intento sale. Sin Jev, con un paquete anterior o si algo falla, el texto sale.

Las tres decisiones nuevas nacen apagadas (`reglas`) y se encienden por comando.

#### Scenario: «ahí te dejé el formulario» (informe de huecos, 2026-11-03)

- GIVEN un turno que pide los datos de envío
- WHEN el texto es «Con gusto, ahí te dejé el formulario. Cuando lo llenes, seguimos con tu pedido 🤍»
- THEN sale «Cuando lo llenes, seguimos con tu pedido 🤍» (guarda `closing_phrase_guard`)

#### Scenario: la cantidad ya estaba en el pedido (VAR-06)

- GIVEN el borrador con 1 × Velas de deseos cuadradas
- WHEN `send_reply` recibe «¿Te sirve la caja completa o prefieres ajustar la cantidad?»
- THEN el texto vuelve al modelo con «el pedido ya tiene la cantidad: 1 × Velas de deseos cuadradas»
- AND el segundo intento sale

### Requirement: La objeción del cliente se anota y nada más (`ventas-9`, 2026-11-10)

Con `ventas-9`, el ingest SHALL pedir la decisión `objecion` por cada mensaje
que el cliente escribió: Jev dice si puso una objeción para comprar y de qué
tipo (lista cerrada: `precio`, `envio`, `tiempo_entrega`, `confianza`,
`producto`; «ninguna» se anota como leída y sin tipo). Queda en las decisiones
de la conversación (`evals/decisions.jsonl`, etapa `ingest`, con su mensaje) y
el informe de estrategia la cuenta por tipo y por lo que pasó después.

La decisión MUST NOT cambiar nada del turno, en ningún modo: su valor no entra
a las lecturas del mensaje (`Readings`), no escribe campos del metadata y no va
a la cola de desacuerdos. Nace apagada (`reglas`: Jev no se consulta); se
enciende en sombra por comando (con los números de prueba que deciden con Jev
y en el bot nuevo del laboratorio, Jev la contesta sin el comando; igual solo
anota). Corre junto a las lecturas del mensaje y el ingest la espera como
mucho `OBSERVATION_WAIT_S` (la vara de p95 de Jev, 1,5 s): si falla o tarda
más, el mensaje sigue sin la nota. Con un paquete anterior no existe.

#### Scenario: el cliente objeta el precio (sombra)

- GIVEN `objecion` en sombra y el paquete `ventas-9`
- WHEN el cliente escribe que la vela le parece muy cara
- THEN queda una decisión `objecion` con lo que leyó Jev (`precio`) en la conversación
- AND las lecturas del mensaje son las mismas que con `ventas-8`

#### Scenario: Jev se cuelga en la objeción

- GIVEN `objecion` en sombra
- WHEN Jev no contesta esa pregunta
- THEN el ingest no la espera más que su tope y el mensaje sigue sin la nota

### Requirement: Todo turno lleva la hora de Bogotá (2026-09-29)

Cada turno que llega al LLM MUST traer en `plugin_context` el bloque «Hora
actual en Colombia (America/Bogota)» (`context.build_bogota_context_string`):
la hora local, el saludo de la franja y la regla de no volver a saludar si ya
hay conversación. El mensaje del cliente lo trae desde el ingest
(`load_or_start_sales_session`); los turnos de SISTEMA que arma el workflow sin
mensaje del cliente — el traspaso de remarketing (al arrancar, con la sesión
dormida o a mitad de sesión), el cierre por abandono y el complemento de la
capa ③ — lo calculan con la activity `compute_bogota_context` (R-DET; en el
laboratorio lee la hora del turno original). Si la activity falla, el turno
sale sin el bloque: nunca tumba la conversación. V1 y V2, los dos gated por
`workflow.patched("system-turn-bogota-clock-v1")` (ambos tienen sesiones en vuelo). Motivación: caso 4567 del
laboratorio (corrida caso-fotos-0929-r3) — el complemento dijo «Buenas tardes
🤍» a las 08:55 porque el LLM solo veía la hora del contenedor, en UTC (13:55).

#### Scenario: complemento de la mañana

- GIVEN un turno del cliente a las 08:55 (Bogotá) cuya verificación agenda un complemento
- WHEN el workflow arma el turno del complemento
- THEN su `plugin_context` trae «Hora actual en Colombia (America/Bogota): 08:55…» con el saludo «Buenos días»
- AND la traza del turno lo nombra `clock` en `context_notes`

#### Scenario: traspaso de remarketing sin mensaje del cliente

- GIVEN un traspaso de remarketing con borrador del pedido y sin mensaje del cliente en la ráfaga
- WHEN el workflow arma el turno
- THEN el `plugin_context` trae el traspaso, la hora de Bogotá y la nota del pedido, en ese orden

#### Scenario: la hora no se pudo calcular

- GIVEN la activity `compute_bogota_context` falla
- WHEN el workflow arma un turno de sistema
- THEN el turno sale sin el bloque de hora y la respuesta llega igual

### Requirement: Escalación a humano

El sales-worker MUST tener `escalate_to_human` tool que cierra la
conversación agéntica, setea `active_route="humano"` y devuelve el
control al operador via dashboard.

#### Scenario: LLM determina escalación

- GIVEN el LLM detectó una pregunta fuera de scope (legal, devolución compleja, queja)
- WHEN invoca `escalate_to_human(reason)`
- THEN se setea `metadata.json[tag]="HUMANO"`, `active_route="humano"`
- AND la tool devuelve `{escalation_decision, customer_message}`
- AND el workflow envía el `customer_message` como despedida y cierra
- AND inbounds subsecuentes NO arrancan workflow (espera intervención manual)

#### Scenario: El relevo no delata al bot (run 5ed9af2d)

El cliente NUNCA debe notar cuándo lo atiende el bot y cuándo una persona: el
relevo se nombra "un colega / un compañero del equipo", jamás con vocabulario
que oponga persona vs. sistema ("humano", "bot", "IA", "asistente virtual",
"automático").

- GIVEN el LLM decide escalar (p. ej. `BULK_ORDER`, ~100 unidades)
- WHEN invoca `escalate_to_human(reason_category, summary, customer_message)`
- THEN la escalación TERMINA el turno: el workflow NO pide otro `llm_chat` tras el tool result (antes ese `llm_chat` forzado producía un acuse al sistema — "Listo, la conversación quedó en manos del equipo humano." — y se enviaba al cliente)
- AND el único texto que recibe el cliente es el `customer_message` que devuelve la tool
- AND el `content` que el LLM emita junto a la tool call se descarta (default-deny)

#### Scenario: customer_message ausente o que rompe la persona

- GIVEN el LLM llama `escalate_to_human` sin `customer_message` (sesión en vuelo con el schema viejo) o con oraciones que `breaks_human_persona` / `looks_like_admin_leak` marcan
- WHEN la tool arma el envelope
- THEN se caen SOLO las oraciones marcadas (el aviso del portavelas sobrevive a un "un humano verificará tu pago")
- AND si falta el texto o lo que queda tiene menos de 4 palabras, `customer_message` es la despedida aprobada de la categoría (default: "Un colega del equipo te responde en este mismo chat 🤍")
- AND el cliente nunca queda sin respuesta ni recibe la oración marcada

#### Scenario: La despedida sale aunque el batch traiga un picker

- GIVEN un batch `[present_variant_picker, escalate_to_human]`
- THEN la supresión "el picker ya es el mensaje" NO aplica: el `customer_message` se envía igual

#### Scenario: La escalación rechazada NO corta el turno

- GIVEN la guarda de Sales rechaza la escalación (`escalated: false`, sin `escalation_decision`)
- WHEN el tool-loop procesa el result
- THEN el turno continúa y el LLM decide el siguiente paso con el error en contexto

#### Scenario: Los guiones propios no dictan la palabra prohibida

- GIVEN cualquier línea DICTADA al agente (`*"…"*` en el workspace, `customer_message='…'` o "despide … con: '…'" en strings de Python)
- THEN `breaks_human_persona(línea)` es False (guard `test_scripted_customer_lines_keep_persona.py`)

### Requirement: El cierre comercial termina el turno (run b06636a6)

`manage_conversation_tag` MUST declarar en su envelope (`tag_closure`) si el
tag aplicado es AUTOSUFICIENTE (`ends_turn`). Un tag autosuficiente
(`INTERESADO`, `RECHAZO`, `COMPRA_EXITOSA`, o un `CONFIRMADO_SIN_DATOS`
degradado a `INTERESADO`) MUST terminar el turno sin otro `llm_chat` cuando ya
no queda nada que pedirle al modelo. Los tags combo (`CONFIRMADO_SIN_DATOS`,
`CONFIRMADO_PAGO_PENDIENTE`) MUST NOT terminarlo: exigen `escalate_to_human` y
ahí el modelo todavía tiene trabajo (el resumen para el colega).

El texto para el cliente MUST viajar en el param `customer_message` de la tool
y validarse DENTRO de la tool (activity), nunca en el workflow.

#### Scenario: Cierre por ghosting (turno admin)

- GIVEN el cliente dejó de responder y el sistema inyectó el trigger de ghosting
- WHEN el LLM llama `manage_conversation_tag("INTERESADO" | "RECHAZO", motivo)`
- THEN el turno termina ahí: el workflow NO pide otro `llm_chat` (antes ese `llm_chat` forzado producía el acuse "Etiqueta registrada.", ~55K prompt tokens por cierre)
- AND ningún texto llega al cliente

#### Scenario: El cliente se despide (turno de cliente)

- GIVEN el cliente dice "no gracias" o "lo voy a pensar"
- WHEN el LLM llama `manage_conversation_tag(tag, motivo, customer_message)`
- THEN el único texto que recibe el cliente es ese `customer_message`, una sola vez
- AND el `content` que el LLM emita junto a la tool call se descarta (default-deny)
- AND el workflow NO pide otro `llm_chat`

#### Scenario: customer_message con oraciones inseguras

- GIVEN el `customer_message` trae oraciones que `breaks_human_persona` / `looks_like_admin_leak` marcan
- WHEN la tool arma el envelope
- THEN se caen SOLO esas oraciones
- AND si no sobrevive ninguna, el `customer_message` viaja VACÍO (≠ ausente) y el turno termina en silencio: al modelo que confundió al destinatario no se le reabre el canal

#### Scenario: Tag de cierre sin customer_message en turno de cliente

- GIVEN el LLM llama la tool sin `customer_message` (sesión en vuelo con el schema viejo, o prefiere responder aparte)
- THEN el turno NO se corta: el cliente sigue esperando respuesta y el siguiente `llm_chat` es legítimo
- AND el tool result describe un hecho y nombra al destinatario ("Tu próximo mensaje lo lee el cliente"), sin forma de parte interno

#### Scenario: Etiqueta degradada

- GIVEN el LLM manda `CONFIRMADO_SIN_DATOS` con `customer_message`, pero no hay confirmación de compra y la tool degrada a `INTERESADO`
- THEN el envelope NO declara `customer_message`: el modelo lo redactó bajo una premisa que la tool rechazó ("un colega te escribe por los datos de envío") y nadie va a escalar
- AND en turno de cliente el turno NO se corta: el modelo responde con el aviso de degradación a la vista
- AND en turno admin se corta igual, sin texto

#### Scenario: Picker en el mismo batch

- GIVEN un batch `[present_variant_picker, manage_conversation_tag(..., customer_message)]`
- THEN gana el corte L-11: el picker ES el mensaje del turno (igual que antes de este requirement)
- AND la despedida no se envía, no se persiste al dashboard y el LLM no la recuerda
- AND (contraste) con `escalate_to_human` es al revés — la despedida sobrevive al picker — porque la escalación es definitiva

#### Scenario: Una tool del batch falló

- GIVEN cualquier tool del batch devolvió `error` (p. ej. dos tags y el último rebota por precondición)
- THEN el turno NO se corta aunque otro tag del batch haya declarado su cierre: el modelo tiene que leer el error

#### Scenario: CONFIRMADO_SIN_DATOS en el cierre por ghosting

- GIVEN el LLM marca `CONFIRMADO_SIN_DATOS` (con confirmación de compra registrada)
- THEN el turno continúa para que llame `escalate_to_human("ORDER_PENDING_SHIPPING_DETAILS", summary)`
- AND si en vez de escalar acusa recibo, la red `ensure_closing_escalation` escala por él; el acuse no sale

#### Scenario: Pedido a medio cerrar y el cliente se queda callado (2026-10-09)

- GIVEN el cliente confirmó y no dio los datos de envío, o los dio y no tocó «Confirmar»
- WHEN llega el cierre por ghosting
- THEN el aviso de ghosting y el guion (`TOOLS.md`, `sales_script`) piden `INTERESADO` con un motivo que diga qué falta, sin escalar
- AND el episodio sigue abierto con el pedido guardado y el Window Strategist lo retoma (gancho transaccional: 30–75 min de silencio)
- AND ningún silencio pasa solo al equipo (decisión del operador); desde `ventas-6` la lectura del paquete `cierre` también decide `INTERESADO` cuando Jev lee «confirmó sin datos» (con `ventas-5` todavía era `CONFIRMADO_SIN_DATOS` + relevo)

### Requirement: Lo que no salió, el LLM no lo recuerda (run b06636a6 → 5ed9af2d)

El historial que el LLM lee en la sesión siguiente MUST NOT contener como
mensaje `assistant` un texto final que nunca llegó al cliente por ser de un
turno admin o por oler a parte interno. El resto del turno (mensaje del
cliente, tool calls, tool results) MUST conservarse.

#### Scenario: Acuse de un turno admin

- GIVEN un cierre por ghosting en el que el LLM escribe texto (acuse, resumen, o la despedida de una escalación)
- THEN ese texto no se envía Y no se persiste con `record_turn`
- AND queda en la traza del turno (`llm_text`, `suppressed_reason: admin_turn`)

#### Scenario: Texto bloqueado por el tripwire en un turno de cliente

- GIVEN el texto final huele a parte interno (`looks_like_admin_leak`)
- THEN no se envía Y no se persiste como `assistant`

#### Scenario: La abstención explícita sí se recuerda

- GIVEN un turno de cliente o de handoff (NO admin) en el que el LLM responde el sentinel `NO_MESSAGE`
- THEN no se envía, pero SÍ queda en el historial: es el canal correcto de abstención y verlo usado es el few-shot bueno
- AND en un turno admin se recorta como cualquier otro texto (ahí la respuesta correcta era la tool call, no el sentinel)

#### Scenario: Turno admin sin ninguna tool call

- GIVEN un cierre por ghosting en el que el LLM escribe prosa y NO llama ninguna tool
- THEN `record_turn` se agenda igual pero con la lista VACÍA: el turno "nunca pasó"
- AND el trigger `[SISTEMA]` de ghosting NO queda en el historial sin cerrar (la sesión siguiente lo leería pegado al mensaje nuevo del cliente y podría aplicarle esa orden vieja)

### Requirement: Transcripción de audio inbound

La entrada durable (`InboundMessageWorkflow`, worker `sales`) MUST transcribir
las notas de voz inbound en su propio paso (`transcribe_inbound_audio`, que
corre `IngestInboundMessage.transcribe_audio`) antes de entregarlas, para que el
LLM reciba texto en vez de bytes. La nota de voz entra como un mensaje de texto
sintético (`<wamid>_transcribed`) por los mismos pasos del ingest.

#### Scenario: Audio en español

- GIVEN un inbound con `type="audio"` y su `media_id`
- WHEN el workflow de entrada lo procesa
- THEN el paso de la nota de voz la baja de Meta (resuelve el `media_id` en ese momento), la transcribe y deja el resultado en `recent_transcriptions` (sacando SOLO su `pending_transcription`: el de otra nota de voz que llegó mientras tanto se queda)
- AND el texto entra al historial y a la sesión como un mensaje normal del cliente (`<wamid>_transcribed`), con la llegada de la nota de voz como reloj
- AND el costo queda en `audio_usage` del episodio

#### Scenario: Transcripción falla

- GIVEN el proveedor devuelve error, vacío o un audio demasiado largo
- THEN el cliente recibe UNA vez el pedido de que lo escriba (`send:` reclamado antes de enviar: un reintento no lo repite)
- AND la nota de voz no llega al bot y queda en `transcription_failures`
- AND si el paso lanza, se reintenta hasta 3 veces (sin reintentar errores de programación)

### Requirement: Memoria persistente del agente

El sistema SHOULD permitir al sales-worker leer/escribir a su workspace
memory vía `workspace/memory/*.md` files para retener context entre
conversaciones del mismo phone (notas del operador, preferencias del
cliente, intentos previos de venta).

#### Scenario: Cliente vuelve después de meses

- GIVEN un workspace con `memory/customer_notes.md` que dice "prefiere velas grandes"
- WHEN llega un nuevo inbound de este phone
- THEN el sistema prompt incluye contenido relevante de memory/
- AND el LLM puede usarlo para personalizar (mostrar primero velas grandes)

### Requirement: Pedido con varios productos (2026-09-23)

El borrador del pedido (`episodes[-1].order_draft`) MUST guardar un ítem por
producto en `items` (producto, aroma, color, diseno, cantidad), con los datos
del pedido (envío, pago, `notas`) en `slots`. `slots` MUST seguir exponiendo la
vista plana previa: con un producto, IDÉNTICA a la forma anterior; con varios,
`producto` junta los nombres ("A + B"). Un borrador sin `items` (anterior al
cambio) MUST leerse como un solo ítem (`shared/draft_items.draft_items`) y
migrarse en la primera escritura.

#### Scenario: el signo de un segundo producto (run 2026-09-22, ep_002)

- GIVEN un pedido con la Trilogía del Terror
- WHEN el LLM invoca `set_order_slot(producto="Duo Zodiacal", diseno="Escorpio")`
- THEN el Duo entra como un segundo ítem con su signo, validado contra las opciones del DUO (no contra la Trilogía)
- AND si el LLM manda solo `diseno="Escorpio"` sin `producto`, el valor va al ítem del pedido donde existe; si no existe en ninguno, el rechazo trae `belongs_to` con el producto del catálogo que lo tiene y el `summary` dicta `set_order_slot(producto=..., diseno=...)` para agregarlo

#### Scenario: el color de un producto no pisa el de otro (orden #31)

- GIVEN un pedido con Duo Zodiacal (color Morado)
- WHEN el cliente elige verde para el Velón Amor Eterno
- THEN el Duo sigue en Morado y el Velón queda en verde

#### Scenario: lo que ve el LLM y lo que mide el scorecard

- THEN `[DATOS DEL PEDIDO YA CONFIRMADOS POR EL CLIENTE]` lista un renglón por producto con SUS variantes; la etapa `variantes` dura hasta que CADA producto tenga aroma, color y cantidad, menos lo que el catálogo no le ofrece (`order_draft.sin_opciones`)
- AND un producto con UNA sola opción de aroma o de color la trae anotada por `set_order_slot` (`auto_filled`, la paleta real de `metadata.colores` manda sobre los tags) si el modelo no la dio, no la borró y no se la rechazaron (incidente del 2026-10-09: con un solo aroma y un solo color, la etapa se quedó en `variantes` todo el episodio)
- AND la captura determinista de cantidad escribe en el producto en curso y NUNCA pisa la cantidad de otro
- AND `quitar=true` saca un producto del pedido (el cliente lo descartó o lo cambió)
- AND un `set_order_slot` que no guardó nada se traza como fallo (`slots_rejected`), no en verde

### Requirement: Un producto en varias variantes, una línea por variante (2026-09-30)

Cuando el cliente reparte las unidades de un producto entre variantes, el
borrador MUST guardar una línea por variante con SU cantidad
(`set_order_slot(lineas=[{color, aroma, diseno, cantidad}, ...])`), no la
cantidad total con un color y la otra variante en `notas`. Cada línea MUST
validarse contra el producto; si una no sirve, no se escribe ninguna. Lo que
todas las líneas anteriores compartían (el aroma) MUST conservarse, y las
líneas con la misma variante se juntan. La confirmación y el registro MUST
llevar una línea por cada una: completan el color y el aroma de cada línea con
la del borrador cuando el LLM no los manda, y MUST rechazar
(`split_lines_mismatch`) un pedido que junta las líneas. Un pedido sin
productos repartidos MUST salir igual que antes.

#### Scenario: «Mejor 2, una lila y otra azul» (laboratorio, caso 4567, turnos 22–23)

- GIVEN un borrador con Velón Gorrión en Lavanda y color Lila
- WHEN el cliente escribe «Mejor 2, una lila y otra azul» y el LLM invoca `set_order_slot(producto="Velón Gorrión", lineas=[{color: "Lila", cantidad: "1"}, {color: "Azul", cantidad: "1"}])`
- THEN el borrador queda con dos líneas (1× Lila · Lavanda, 1× Azul · Lavanda) y la nota del turno las lista con «va en 2 líneas… una línea por cada una»
- AND `present_order_confirmation` con `{velon-gorrion, Lila, quantity 2}` NO encola la tarjeta (`split_lines_mismatch`, con las líneas del borrador)
- AND con dos líneas de cantidad 1 la tarjeta dice «1× Velón Gorrión (Lila · Lavanda)» y «1× Velón Gorrión (Azul · Lavanda)», y `register_order` registra dos líneas con su color y su aroma

#### Scenario: escribir sobre un producto repartido sin las líneas

- GIVEN Velón Gorrión repartido en 1× Lila y 1× Azul
- WHEN el LLM manda `set_order_slot(color="Rosado")` o una cantidad distinta de la que suman
- THEN no se guarda (`split_lines`) y el `summary` le pide `lineas` con TODAS las líneas
- AND lo que todas comparten (`aroma="Limoncillo"`) se cambia en todas, la cantidad que ya suman no cambia nada y `quitar=true` saca todas sus líneas

### Requirement: Confirmación de compra antes del cierre

El sistema SHALL registrar de forma determinista la confirmación de compra del
cliente (`episode.order_draft.confirmed_at_ms`): un mensaje afirmativo ("sí",
"dale", "lo quiero", "dame 2") o el botón Confirmar, con un producto ya elegido
en el draft del episodio activo. Sin esa confirmación (ni orden registrada):
`manage_conversation_tag(CONFIRMADO_SIN_DATOS)` SHALL degradar a `INTERESADO`
sin cerrar el episodio ni escalar; y
`escalate_to_human(ORDER_PENDING_SHIPPING_DETAILS)` SHALL rechazarse. La
confirmación es episodio-scoped (incidente runs 01a0a0eb / 01a0a0f1, 2026-09-14).

`request_shipping_details` NO SHALL exigir esa confirmación (incidente del
2026-10-09, criterio del operador: el formulario no espera confirmación de
nada): solo SHALL rechazar con `customer_deferred` si el último mensaje del
cliente aplazó. La confirmación vive donde compromete: la tarjeta ✅ y
`register_order` (requirement siguiente).

#### Scenario: El cliente eligió y sigue con la compra sin decir «sí»

- GIVEN un draft con producto, ciudad y método de pago y sin `confirmed_at_ms`
- WHEN el LLM llama `request_shipping_details`
- THEN el formulario queda en la cola (`queued=true`)
- AND si el ghosting etiqueta `CONFIRMADO_SIN_DATOS`, queda `INTERESADO` y la sesión sigue en ruta ventas

#### Scenario: El cliente acaba de aplazar

- GIVEN el último inbound "voy apenas en camino a casa"
- WHEN el LLM llama `request_shipping_details`
- THEN la tool devuelve `queued=false, error=customer_deferred` y no encola nada

#### Scenario: Cliente que vuelve con un pedido de una compra anterior (2026-10-09)

- GIVEN `registered_order` exitoso registrado ANTES de que empezara el episodio abierto, y el draft de hoy sin `confirmed_at_ms`
- THEN no hay confirmación de compra: el pedido viejo no confirma la compra nueva
- AND `CONFIRMADO_SIN_DATOS` degrada a `INTERESADO`, `escalate_to_human(ORDER_PENDING_SHIPPING_DETAILS)` se rechaza y la conversación sigue en ruta ventas

#### Scenario: El cliente dijo que sí

- GIVEN un draft con producto y el inbound "sí, déjalo en azul"
- WHEN el ingest procesa el mensaje
- THEN `order_draft.confirmed_at_ms` queda registrado

### Requirement: Lo que el texto promete, el turno lo hace (2026-10-09)

Incidente del 2026-10-09: el bot V2 cerró dos turnos con «Te paso el
formulario para los datos de envío» por `send_reply` y nunca llamó
`request_shipping_details`; el operador lo mandó a mano. Un texto que le
promete al cliente un componente PARA AHORA SHALL ir con la tool que lo manda:

| Lo que promete | Lo cumple |
|---|---|
| el formulario de envío | `request_shipping_details` |
| las tarifas de envío | `send_shipping_rates` |
| el resumen del pedido | `present_order_confirmation` |
| el catálogo | `present_products` / `list_categories` / `present_product_gallery` |
| las fotos | `present_product_detail` / `present_product_gallery` / `present_products` |
| las opciones (aromas, colores) | `present_variant_picker` |
| «tu pedido quedó registrado» | `register_order` (una orden registrada) |

`send_reply` SHALL grabar en su resultado (`promises`: kind, tools, nota) lo
que el texto promete y el estado todavía no cumple: un componente ya en la cola
del turno, el formulario ya entregado en el episodio o una orden registrada lo
cumplen. Después del paso COMPLETO del modelo, `run_agent_turn` SHALL retener
el texto y dar UNA ronda más con la nota que nombra la tool si ninguna tool del
turno que salió (no rechazada) lo cumple; el orden del paso no importa. Si la
ronda se contesta solo con la tool prometida, el texto retenido sale
(`promised_action_text_kept`). Si el modelo insiste sin la tool, o es la última
vuelta del turno, el texto sale. No hay ronda si la puerta del contrato ya pidió
otra, si el turno espera al cliente o si una etiqueta lo cierra. Va detrás del
parche `promised-actions-round-v1` y aplica a los dos bots (V1 y V2 comparten
`send_reply` y `run_agent_turn`); remarketing y ETA no tienen `send_reply`.

No son promesas: una oferta («si quieres te envío las fotos»), una pregunta
(«¿te paso el formulario?»), un condicional antes o después («cuando me
confirmes el color te paso el resumen», «te paso el formulario apenas elijas el
aroma»), un pedido al cliente («dime el color y te paso el formulario») ni lo
que ya salió («te dejo el formulario arriba»). El historial del LLM no guarda
las notas (`promises` se quita del resultado de `send_reply`). El scorecard lo
mide con TAG-09; el paso a paso lo muestra en palabras.

#### Scenario: El bot promete el formulario sin la tool

- GIVEN un borrador listo para el envío
- WHEN el modelo llama solo `send_reply` con «Perfecto, contra entrega. Te paso el formulario para los datos de envío 🤍»
- THEN el texto no sale en esa ronda y el modelo recibe «Tu send_reply NO se envió.» con la nota que nombra `request_shipping_details`
- AND si la ronda siguiente llama `request_shipping_details`, sale el texto retenido y después el formulario

#### Scenario: La tool va en el mismo paso

- GIVEN el modelo llama `send_reply` («te paso el formulario») y `request_shipping_details` en el mismo paso, en cualquier orden
- WHEN termina el paso
- THEN no hay ronda extra

#### Scenario: Una oferta no es promesa

- WHEN el texto dice «Si quieres te envío las fotos del Velón Koala.»
- THEN `send_reply` no graba `promises` y el turno sigue como siempre

### Requirement: Lo que el bot afirma antes de enviar se sostiene en los hechos (bot nuevo, 2026-11-03)

Huecos del 10-07 al 11-03: el bot nuevo afirmó hechos que nunca consultó (69
casos en 51 conversaciones; 25 la última semana: CON-03, POS-01, DES-10,
ENV-05, EST-05). El egreso del V2 corre antes de grabar y de enviar y SHALL
poder devolver `retain_note` («retener, con esta nota»). Con nota, `run_agent_turn`
SHALL no enviar ni grabar el texto del modelo (suelto o de `send_reply`) y dar
UNA ronda más con «Tu respuesta NO se envió. <nota>»; el texto nuevo vuelve a
pasar por el egreso. Una segunda nota no retiene otra vez (el texto sale), y no
hay ronda en un turno administrativo ni sin otra vuelta del modelo (el texto
sale como antes). Va detrás del parche `egress-retain-round-v1` (solo se
consulta cuando hay nota).

La nota sale de dos lugares:

- la capacidad `afirmacion_previa` del paquete (el catálogo la pide desde la
  versión 8; entró en `ventas-8` ya vivo, el 2026-11-04): Jev dice QUÉ afirma el texto y la tabla decide con los hechos
  (`order_registered_fact`, `paid_in_turn_fact`, `unexplained_amounts_fact`,
  `bank_details_fact`, `shipping_amounts_fact`, `approved_delivery_time_fact`).
  Nace apagada (`reglas`: ni retiene ni le pregunta a Jev);
- el texto final SUELTO pasa por las mismas revisiones que `send_reply`
  (`SendReplyTool.held_reason`: la foto verificada, «te confirmo después», los
  hechos y la lista para el selector), con la misma marca: una retención por
  mensaje del cliente entre los dos caminos.

#### Scenario: Afirma un pedido registrado sin pedido

- GIVEN el paquete trae `afirmacion_previa` encendida y no hay pedido registrado
- WHEN el texto dice «¡Listo! Tu pedido quedó registrado 🤍»
- THEN el texto no sale y el modelo recibe la nota del paquete en una ronda más
- AND lo que escribe después sale (aunque vuelva a afirmarlo)

#### Scenario: La frase aprobada de tiempos no es una promesa

- GIVEN el dominio de la tienda trae `delivery_time_phrases: "1 a 2 dias habiles"`
- WHEN el texto dice «En Bogotá llega en 1 a 2 días hábiles»
- THEN la puerta no retiene

#### Scenario: El texto suelto que promete revisar después

- WHEN el modelo contesta sin `send_reply` «Déjame revisar y te confirmo en un momento»
- THEN el texto no sale y el modelo recibe el mismo mensaje con que lo retendría `send_reply`

### Requirement: El formulario y las tarifas que el texto promete salen

Detrás de la ronda (por si el modelo insiste sin la tool), antes de enviar el
texto final del turno (`ensure_promised_handoff_activity`): si el texto le
promete al cliente el formulario de envío ("te paso el formulario", "te envío
el formulario", "ahí te va el formulario"; una pregunta no promete) y en el
episodio activo el formulario no está en la cola ni salió, el sistema SHALL
encolarlo con `request_shipping_details` y los ítems del borrador (producto del
catálogo y cantidad). Sus guardas siguen valiendo (un
aplazamiento no lo recibe; un formulario por turno). Si el borrador no se cruza
con el catálogo, falta la cantidad o falta elegir una variante con varias
opciones, no se adivina. Las tarifas prometidas («te comparto las tarifas de
envío») que no están en la cola SHALL encolarse con `send_shipping_rates` (la
tarjeta no lleva argumentos). Cada red es best-effort: su falla no tumba la del
relevo. Incidente del 2026-10-09: el bot prometió el formulario dos turnos
seguidos sin llamar la tool y el operador lo mandó a mano.

#### Scenario: El bot promete el formulario sin la tool

- GIVEN un draft con «Calabaza» × 3 y ningún formulario en el episodio
- WHEN el texto final dice «Te paso el formulario para tus datos de envío»
- THEN el formulario queda en la cola con `calabaza` × 3 y sale después del texto

#### Scenario: El formulario ya salió en este episodio

- GIVEN un formulario entregado después del inicio del episodio activo
- WHEN el texto vuelve a decir «te paso el formulario»
- THEN no se encola otro

#### Scenario: El bot promete las tarifas sin la tarjeta

- WHEN el texto final dice «Te comparto las tarifas de envío 🚚» y la tarjeta no está en la cola
- THEN la tarjeta de tarifas queda en la cola y sale después del texto
- AND TAG-09 la cuenta como enviada (la burbuja entregada en el paso a paso)

### Requirement: Un formulario de envío por compra, y sus datos en el pedido al llegar (2026-11-03)

Informe de huecos del 2026-11-03 (ENV-01, 7 conversaciones desde el 10-07): el
bot V2 volvía a llamar `request_shipping_details` turnos después de que el
formulario ya le había llegado al cliente (#393 ya había quitado los
duplicados por carrera; la red de las promesas no los causaba: ya contaba el
formulario entregado como cumplido). Desde entonces `request_shipping_details`
SHALL rechazar con `queued=false, error=shipping_form_already_sent` si en el
episodio activo el formulario ya se entregó (una fila `ok` del registro de
entregas desde que empezó el episodio); el mensaje le dice al modelo que un
dato que falte o que el cliente corrija se pide por texto (`send_reply`) y se
anota con `set_order_slot`. El rechazo no corta el turno. NO SHALL frenar: el
primer formulario, uno cuyo envío falló, uno de un episodio anterior, otra
llamada en el mismo turno (ya está en la cola) ni el operador desde la app
(`api/operator_tools.py`, `once_per_episode=False`: decide él).

ENV-03: los datos del formulario (`nfm_reply`: ciudad, barrio, dirección,
teléfono, quien recibe, cédula, forma de pago) SHALL quedar en el borrador del
episodio activo apenas llegan (el ingest, como el carrito web), sin depender
de que el modelo llame `set_order_slot`. Un campo vacío no borra lo que había.
No se escribe con un humano al mando ni en un episodio con pedido registrado.
La forma de pago queda con el id del formulario (`cash_on_delivery`,
`transfer`, `payment_link`), el mismo que recibe `register_order`. El
scorecard (ENV-03, registro v12) pasa si cada dato que trajo el formulario
quedó en el pedido de ese turno.

#### Scenario: El modelo pide el formulario otra vez

- GIVEN un formulario entregado en el episodio activo
- WHEN el modelo llama `request_shipping_details`
- THEN la tool devuelve `queued=false, error=shipping_form_already_sent` y no encola nada
- AND el modelo sigue en el turno y le pide por texto lo que falte

#### Scenario: El primer envío falló

- GIVEN una fila del registro de entregas del formulario con `ok=false`
- WHEN el modelo llama `request_shipping_details`
- THEN el formulario queda en la cola

#### Scenario: Llegan los datos del formulario

- GIVEN un borrador con producto y cantidad
- WHEN llega `nfm_reply` con ciudad, dirección, teléfono, quien recibe y forma de pago
- THEN el borrador los tiene antes del turno del bot y la nota del pedido se los muestra

### Requirement: Guardas del cierre en el registro, el resumen y la etiqueta de venta

Desde el 2026-10-07 (`purchase_signals.closing_blocker`): con un episodio
activo, `register_order` SHALL rechazar con `customer_deferred` si el último
mensaje del cliente aplazó, y con `purchase_not_confirmed` si no hay
confirmación: ni la anotada en el episodio ni un «Confirmar» o un «sí» en el
último mensaje (que cuenta aunque el borrador no tenga el producto, para no
frenar una venta legítima). Sin episodio no frena. `present_order_confirmation`
SHALL rechazar con `customer_deferred` si el último mensaje aplazó.
`manage_conversation_tag` SHALL rechazar `COMPRA_EXITOSA` con `human_only_tag`:
la pone el equipo al verificar el pago (y le manda a Meta la compra por CAPI).
Las guardas son del bot: el pedido que el operador crea desde el panel
(`api/session_actions.py`, `closing_guard=False`) NO pasa por ellas.

#### Scenario: Registro sin confirmación

- GIVEN un episodio activo sin `confirmed_at_ms` y un último mensaje sin afirmación
- WHEN el LLM llama `register_order`
- THEN devuelve `registered=false, error=purchase_not_confirmed` y no llama al puerto de órdenes
- AND si el último mensaje fue el botón Confirmar, registra aunque el borrador no tenga el producto

#### Scenario: El bot intenta cerrar como compra exitosa

- GIVEN un pedido registrado
- WHEN el LLM llama `manage_conversation_tag(tag=COMPRA_EXITOSA)`
- THEN devuelve `error=human_only_tag`, no cambia la etiqueta y no encola ninguna compra para Meta

### Requirement: Aplazamiento del cliente

Cuando el ÚLTIMO inbound es un aplazamiento ("voy en camino", "luego",
"mañana", "ahora no"), el sistema SHALL: inyectar al `plugin_context` la nota
`[SISTEMA — EL CLIENTE APLAZÓ]` (respuesta breve, sin tools de cierre);
rechazar `request_shipping_details` con `customer_deferred`; y, si el turno lo
maneja remarketing, prefijar el resumen del handoff con `[EL CLIENTE APLAZÓ]`
para que ventas no avance el cierre.

Qué lee como aplazamiento la regla (`purchase_signals.detect_deferral`, el
respaldo de `compra` cuando Jev duda o cae; premortem del 2026-10-09): las
frases inequívocas («voy en camino», «ahora no», «lo pienso», «déjame
pensarlo», «cuando llegue a la casa»), dejar algo para después con un momento
(«luego te digo», «mañana te confirmo», «más tarde lo pido»), cerrar el
mensaje con «te aviso», o un mensaje que solo dice un momento («Luego»,
«Mañana», «Luego miro»). NO lo son: una pregunta («¿me llega mañana?»), decir
cuándo paga («lo pago mañana», «lo pago cuando me llegue»), «ahorita» (ya
mismo) ni un dato con «te confirmo» («te confirmo: lavanda»).

#### Scenario: "Voy apenas en camino a casa" tras el gancho de remarketing

- WHEN remarketing transfiere a ventas
- THEN el handoff empieza con `[EL CLIENTE APLAZÓ]` y prohíbe pedir datos de envío
- AND ventas responde texto y no manda el formulario

#### Scenario: Una pregunta o un pago diferido no aplazan

- GIVEN el cliente escribe «¿Me llega mañana?» o «Listo, lo pago mañana por nequi»
- WHEN la regla lee el mensaje
- THEN no es un aplazamiento y el formulario, el resumen y el registro no se frenan por eso

### Requirement: Lo que no existe en el catálogo se dice (2026-09-23, revisado 2026-09-29)

Cuando el mensaje del cliente (incluida la descripción de una foto) pide o
muestra un producto, forma, envase, diseño o presentación que no aparece por
nombre en el catálogo, el ingest SHALL detectarlo sin LLM (`unavailable_terms`
de `chats/shared/product_truth`, el mismo detector de la guarda del
remarketing) e inyectar al `plugin_context` una nota que NOMBRA esos términos.
El detector es literal: la nota MUST NOT afirmar que el producto no existe.
El agente MUST buscarlo con `search_products` (por el nombre y por lo que
describe) antes de responder; si aparece algo que puede ser, MUST mostrarlo y
preguntar si es ese, sin decir que no lo manejamos. Solo si no aparece nada
parecido MUST decirle al cliente que no lo manejamos y ofrecer la alternativa
real más cercana; MUST NOT responder solo con el catálogo. Sin catálogo o con
el catálogo caído no hay nota y el turno sigue (nunca bloquea). Con la
conversación en manos de un humano no se calcula.

#### Scenario: Foto con una vela de dragón y «¿y en vaso también?»

- GIVEN ningún producto del catálogo viene en vaso ni tiene diseño de dragón
- WHEN el cliente manda la foto y escribe «Estás y en vaso también»
- THEN el turno lleva la nota con «dragón» y «vaso»
- AND tras buscar sin encontrar nada parecido, la respuesta dice que eso no lo manejamos y ofrece lo más parecido (Cubo Love, Cilindro Love, Cubo de corazón)

#### Scenario: Foto de un producto nuestro descrito con otras palabras (caso 6543, laboratorio 2026-09-29)

- GIVEN la foto es una captura del Sacrificio de Amor y la visión la describe como «vela gris con detalles dorados en forma de cruz y rostro de Jesús»
- AND «jesús» no aparece escrito en el catálogo
- WHEN el cliente pregunta «tienes esta?»
- THEN la nota nombra «jesús» sin afirmar que no existe y pide buscarlo antes de responder
- AND la respuesta no dice que no lo manejamos antes de buscar en el catálogo

#### Scenario: Pregunta por un producto real

- WHEN el cliente pregunta «¿El cubo de corazón viene en azul?» y el catálogo tiene azul
- THEN el turno no lleva la nota

#### Scenario: Foto ya reconocida como un producto nuestro (2026-09-30)

- GIVEN la foto se reconoció como el Sacrificio de Amor (ver «La foto del cliente se reconoce contra el catálogo»)
- WHEN el cliente pregunta «tienes esta?»
- THEN la descripción de esa foto no propone términos («jesús») y el turno no lleva la nota por ella
- AND lo que el cliente escribió en la foto se sigue leyendo («¿y en vaso?» sí lleva la nota)

### Requirement: La foto del cliente se reconoce contra el catálogo (2026-09-30)

Cuando llega una foto que no es un comprobante, el ingest SHALL intentar
reconocer qué producto NUESTRO es, sin que el LLM empareje texto contra texto:

1. Texto visible: la visión devuelve por campo el texto que se lee (nombre,
   precio, URL, código). Un código (SKU) de una variante, un enlace de NUESTRA
   tienda (`/products/<handle>`, aunque venga cortado; un enlace de otra
   tienda nunca cuenta) o el nombre exacto o casi exacto (≥ 0,90 y 0,08 por
   encima del segundo) identifican el producto. El precio MUST NOT decidir;
   si se lee un precio que no es el nuestro, la imagen confirma.
2. Imagen, solo en fotos de producto y si el texto no decidió: los 5
   productos más parecidos por embedding de imagen (índice de fotos del
   catálogo junto al snapshot) y un verificador que dice cuál es el mismo
   diseño o ninguno, con tiempo máximo. MUST preferir «ninguno» a un producto
   equivocado.
3. Sin identificación, la foto entra como hoy (con su descripción).

Si se reconoce, la foto SHALL entrar a la conversación nombrando el producto y
cómo se supo (`… (es nuestro producto «X»: se lee su nombre en la imagen)]`;
queda en el historial y en el dashboard) y el turno SHALL llevar la nota
`[FOTO DEL CLIENTE, metadata…]` que prohíbe negarlo; si fue por la imagen, la
nota pide mostrarlo y preguntar si es ese. El reconocimiento MUST NOT frenar
el ingest: cualquier falla deja la foto como hoy. El índice de fotos se
completa en segundo plano.

#### Scenario: Captura del catálogo con el nombre (caso 6543)

- GIVEN la foto es una captura de nuestro catálogo donde se lee «Sacrificio de Amor» y COP 20,000
- WHEN llega con el texto «tienes esta?»
- THEN entra como «[el cliente envió una foto: … (es nuestro producto «Sacrificio de Amor»: se lee su nombre en la imagen)]»
- AND el turno lleva la nota con «Sacrificio de Amor» (handle sacrificio-de-amor) y la orden de no negarlo

#### Scenario: Foto sin texto de un producto nuestro

- GIVEN la foto muestra dos velas lila y azul con pájaros en una rama, sin texto
- WHEN la visión no lee nombre, enlace ni código
- THEN el verificador elige el Velón Gorrión entre los 5 más parecidos
- AND la nota pide mostrarlo y preguntar si es ese

#### Scenario: Captura de otra tienda

- GIVEN la captura muestra «Vela Aurora Boreal» y un enlace de otra tienda que termina en `/products/angel`
- WHEN se busca el producto
- THEN no se reconoce ninguno (ni por el enlace ni por la imagen) y la foto entra como hoy

### Requirement: Lo verificado de las fotos vale el resto del episodio (2026-09-30)

La foto reconocida SHALL quedar en `recent_image_descriptions` con su episodio y
el producto (handle, cómo se supo y nombre). Cada mensaje del cliente que NO es
una foto SHALL llevar la nota `[FOTOS DEL CLIENTE YA RECONOCIDAS, metadata…]`
con las fotos reconocidas del episodio activo: es un hecho verificado, el bot
MUST NOT decir que no los tenemos, corrige con amabilidad si antes se dijo lo
contrario y, si el cliente dice que falta alguno, revisa lo que ya le mostró.
Las fotos no reconocidas no entran (no son un hecho).

La nota sola perdió contra el historial (r8: el bot ya lo había negado antes y
lo repitió). Por eso `send_reply` SHALL retener UNA vez por mensaje del
cliente una respuesta que diga que no tenemos un producto («no la tenemos»,
«la única que manejamos», «no están en el catálogo») cuando el episodio tiene
fotos verificadas, y devolverle al modelo la lista de lo verificado; el
segundo intento MUST salir (si habla de otro producto, lo reenvía igual). Una
oración sobre un cupón, un código, un descuento, un color, un aroma, el envío
o el pago no niega un producto.

#### Scenario: «No están todas» (laboratorio caso-fotos-0930-r7, 4567 t13)

- GIVEN las cuatro fotos del cliente se reconocieron como Velón Gorrión, Luz de Belén, Luz Serena y Sacrificio de Amor
- WHEN el cliente escribe «me gustaría esas, pero no están todas»
- THEN el turno lleva la nota con las cuatro y la orden de no negarlas
- AND si el bot igual responde «la única que manejamos es el Velón Gorrión», `send_reply` la retiene con la lista de lo verificado y el bot la corrige

### Requirement: No promete revisar y responder después (2026-09-30)

El bot no puede volver a escribir por su cuenta (AGENTS.md). `send_reply` SHALL
retener UNA vez por mensaje del cliente una respuesta que prometa revisar o
confirmar después («dame un momento y te confirmo», «déjame revisar», «voy a
consultar», «ahora vuelvo») y pedirle al modelo que lo revise AHORA con las
herramientas; el segundo intento MUST salir. «Te confirmo que sí la tenemos» o
«ya te muestro las opciones» no son promesas.

#### Scenario: «Dame un momento y te confirmo» (laboratorio caso-fotos-0930-r9, 4567 t13)

- WHEN el bot responde «Déjame revisar bien las cuatro que me enviaste… Dame un momento y te confirmo»
- THEN no sale y el modelo revisa con las herramientas y responde en el mismo turno

### Requirement: El mensaje que sigue a una foto espera a la foto (2026-09-30)

Mientras la visión lee una foto del cliente (1,5 a ~4,5 s), cualquier otro
mensaje suyo SHALL esperar a que la foto entre al bot antes de pasar al
workflow, con tope de 10 s: así la foto y el «¿tienes esta?» van en la misma
ráfaga y en orden. Las fotos no se esperan entre sí y otro cliente no espera.

#### Scenario: Foto y enseguida «¿tienes esta?»

- GIVEN el cliente manda una foto y 1 s después «¿tienes esta?»
- WHEN la visión tarda 3 s
- THEN el workflow recibe primero la foto y después el texto, en la misma ráfaga

### Requirement: La ráfaga espera la foto que se está leyendo (texto antes de la foto, 2026-09-30)

Cuando el texto llega ANTES que la foto, el texto ya está en el workflow. El
ingest SHALL avisarle al workflow de ventas (señal `photo_reading(wamid)`) que
empezó a leer una foto del cliente y, después de que la foto entró como mensaje,
que terminó (`done=True`). Sin arrancar nada: sin workflow vivo, la foto entra
como hoy. El inicio va solo a la ruta de ventas; el fin va siempre (un
comprobante pasa la conversación a una persona mientras se lee). El workflow
(V1 y V2):
- SHALL esperar la foto cuando la ráfaga iba a cerrar con una foto leyéndose
  (tope 15 s; una foto que no llega se da por perdida y no se vuelve a esperar);
- SHALL tratar la foto que empieza a leerse mientras el modelo piensa como algo
  nuevo del cliente: si el turno todavía no le mostró nada, vuelve a empezar y
  espera la foto (una sola respuesta que ve las dos cosas). La traza marca el
  reinicio con `photo: true`.
Las histories sin la señal re-juegan igual (patch `burst-waits-for-photo-v1`,
consultado solo cuando hay una foto leyéndose).

#### Scenario: «¿tienes esta en azul?» y la foto 1 s después

- GIVEN el cliente escribe «¿tienes esta en azul?» y enseguida manda una foto
- WHEN la visión tarda 6 s (más que el silencio de 1,5 s de la ráfaga)
- THEN el bot responde UNA vez, con el texto y la foto en el mismo turno

#### Scenario: La foto empieza a leerse mientras el modelo piensa

- GIVEN la ráfaga ya cerró con el texto y el modelo está en su primera ronda
- WHEN el ingest avisa que está leyendo una foto del cliente
- THEN la respuesta sin la foto no sale, el turno espera la foto y responde con las dos cosas

### Requirement: Una ráfaga recibe una sola respuesta aunque el cliente siga escribiendo (bot nuevo, 2026-10-06)

Incidente 2026-10-06 (bot nuevo): el cliente mandó la dirección en 6 mensajes
en 14 s; el turno se recompuso 2 veces (el tope), respondió a mitad y los 3
últimos formaron otro turno con la nota «desde tu última respuesta», que el bot
leyó como respuesta a su pregunta («No te entendí bien, ¿me confirmas el
teléfono?»). El bot nuevo (`HubaraSalesSessionWorkflowV2`):
- SHALL seguir recomponiendo el turno, pasado el tope de 2 reinicios, mientras
  la ráfaga no pase 30 s y sin pasar de 6 reinicios (7 intentos: techo de
  costo). Los 30 s cuentan desde que el turno empieza a juntar la ráfaga; si
  son mensajes que sobraron del turno anterior, desde el fin de ese turno;
- SHALL esperar, antes de relanzar un turno cortado, a que el cliente termine
  de escribir (1,5 s de silencio, dentro de lo que quede de los 30 s); la
  traza lo dice en el paso `restart` (`settle_ms`);
- SHALL revisar la bandeja justo antes de grabar la respuesta: si el cliente
  escribió y el turno todavía no le mostró nada (ninguna herramienta que le
  llega ni nada encolado para él, como una reacción; el texto de
  `send_reply` aún no salió) ni tomó una decisión (pedido, cierre,
  escalación), la respuesta no sale, el modelo no la recuerda y el turno
  vuelve a empezar con todo (corte `before_record`). Lo que llega después de
  grabar y antes de enviar (la guarda de variantes, la verificación ③, la red
  del relevo) ya no corta: la respuesta sale y esos mensajes van al turno
  siguiente, con la nota de continuación;
- SHALL registrar al episodio el costo de cada intento cortado, sin tumbar la
  sesión si ese registro falla;
- SHALL avisarle al turno siguiente, cuando lo que el cliente escribió no
  alcanzó a entrar (techo, presupuesto, un turno que ya le mostró algo, o
  llegó entre grabar y enviar), que esos mensajes llegaron mientras preparaba
  la respuesta anterior y pueden continuarla: la nota
  `[CONTINUACIÓN DE RÁFAGA…]` cita lo anterior, enumera los mensajes nuevos si
  son varios, pide no tomarlos como respuesta a su última pregunta y
  reemplaza a la nota de ráfaga («…desde tu última respuesta», falsa aquí);
  en la traza, `continuation_note`. Solo cuenta lo que llegó ANTES de la
  primera salida del turno (saludo, texto o componentes): lo que llega
  después pudo ser una respuesta a eso y la nota no lo da por continuación
  (si llegan juntos, la nota dice cuál es cuál).
El V1 no cambia. Las sesiones vivas del V2 re-juegan igual (gates
`burst-time-budget-v1`, `turn-interrupt-before-record-v1` y
`turn-interrupt-cost-v1`, protegidos por una historia congelada con control
negativo). La traza llama `burst_note` solo a la nota de ráfaga de verdad (la
hora de Bogotá es `clock`; las demás notas del turno, `turn_context`).

#### Scenario: La dirección en seis mensajes

- GIVEN el cliente manda la dirección en varios mensajes seguidos mientras el modelo piensa
- WHEN cada mensaje llega antes de que salga la respuesta
- THEN el bot responde UNA vez, con todos los mensajes en el mismo turno

#### Scenario: Un mensaje mientras se decide el envío

- GIVEN el modelo ya escribió la respuesta y el motor está decidiendo el envío
- WHEN el cliente escribe otra cosa
- THEN esa respuesta no sale ni queda en el historial del modelo, y el turno responde a los dos mensajes

#### Scenario: El cliente no para de escribir

- GIVEN el turno ya se recompuso 6 veces (o la ráfaga pasó los 30 s)
- WHEN llega otro mensaje
- THEN el bot responde con lo que tenía y el mensaje forma el turno siguiente, con la nota de continuación

#### Scenario: El turno ya le mostró algo al cliente

- GIVEN el turno ya pidió el catálogo
- WHEN el cliente escribe mientras se decide el envío
- THEN el turno no se corta y el mensaje va al turno siguiente, con la nota de continuación

#### Scenario: El cliente contesta después de que la respuesta salió

- GIVEN el bot ya envió «¿Me confirmas el teléfono?»
- WHEN el cliente contesta mientras el turno termina (el outbox de Meta, la traza)
- THEN su mensaje forma el turno siguiente SIN la nota de continuación: es su respuesta

### Requirement: El reinicio no repite lo que ya leyó y la nota del contrato dice qué falta (2026-10-09)

Turno 1 de …7392 (2026-10-08, bot nuevo): el modelo buscó la colección de
Halloween (`search_products`) y pidió la lista con botones (`present_products`);
el cliente escribió («Que viene incluido») antes de que corriera y el turno
volvió a empezar desde cero. El reinicio repitió la búsqueda (una ronda más,
~2 s y ~29 mil tokens), contestó con un texto que listaba los productos, la
segunda puerta lo retuvo con «… No le escribas al cliente hasta tener el dato
de la herramienta» y el modelo, que ya tenía el dato, volvió a escribir el
mismo texto: el catálogo con botones no salió. El bot nuevo
(`HubaraSalesSessionWorkflowV2`):
- SHALL pasarle al reinicio de un turno cortado (Checkpoint A o antes de
  grabar) las llamadas a las tools que solo leen (`sales/read_only_tools.py`:
  `search_products`, `get_product_by_handle`, `list_categories`,
  `list_promotions`, `check_order_status`, `load_skill`; cada clase lo declara
  con `read_only = True`), cada una con su resultado, si no falló. El modelo
  las ve como hechas y no las repite, cuentan como usadas para el contrato
  del turno, quedan en el historial del turno y la traza las muestra (paso
  `carry`: «ya tenía: …»). Lo que muestra o cambia algo (las tarjetas,
  `set_order_slot`, `send_reply`) no viaja: el mensaje nuevo puede cambiar
  qué hay que hacer;
- SHALL decirle al modelo que su respuesta no salió también cuando la segunda
  puerta retiene un texto suelto («Tu respuesta NO se envió. [CONTRATO DEL
  TURNO] …»), como ya lo hacía con `send_reply`;
- SHALL cerrar la nota de la segunda puerta según lo que falta: si la fila
  acepta una tool que solo lee, pide un dato («No le escribas al cliente hasta
  tener el dato de la herramienta.»); si no, pide mostrarle algo al cliente
  («Esa herramienta es la que se lo muestra al cliente: llámala en esta misma
  respuesta, tu texto solo no basta.»). Si faltan de las dos, las dos frases.
El V1 no cambia. Las sesiones vivas del V2 re-juegan igual: el reinicio con
lecturas va detrás del gate `restart-carries-reads-v1` (dentro de
`run_agent_turn`), protegido por dos historias congeladas con control negativo.
El «Paso a paso» dibuja lo que el modelo pidió y el corte no dejó correr como
«no se ejecutó» (PR #419).

#### Scenario: El cliente escribe después de la búsqueda

- GIVEN el modelo buscó en el catálogo y está pensando la siguiente ronda
- WHEN el cliente escribe y el turno vuelve a empezar
- THEN la búsqueda no se repite: el modelo la recibe hecha y responde con los dos mensajes

#### Scenario: Lo que el turno cortado iba a mostrar no viaja

- GIVEN el modelo pidió la lista de productos y anotó el producto en el pedido
- WHEN el turno se corta antes de que la lista salga
- THEN el reinicio recibe solo la búsqueda; la lista y la anotación las decide de nuevo

#### Scenario: El contrato pide el catálogo y el modelo contesta con texto

- GIVEN la fila del contrato solo acepta tools que le muestran algo al cliente (`present_products`) y el modelo ya tiene los productos
- WHEN cierra con un texto que los lista
- THEN el texto no sale y la nota le dice que no se envió y que esa herramienta es la que se los muestra

### Requirement: El carrito llega con los nombres del catálogo (2026-09-30)

Cada ítem del carrito de WhatsApp (`product_retailer_id`: SKU o id de variante)
SHALL resolverse contra el catálogo: `2× Trilogía del Terror a $95.900 c/u
(HUB-TRILOGIA)`, con la variante si el producto tiene variantes reales y el
precio del catálogo (nunca el `item_price` de Meta). El turno SHALL llevar la
nota `[CARRITO DEL CLIENTE…]` con el handle de cada producto. Un ítem que el
catálogo no tiene sale `(no está en el catálogo)`; sin catálogo, el carrito
sale con sus códigos como antes.

#### Scenario: Carrito con una variante

- GIVEN el carrito trae `1× variant_leo` del Duo Zodiacal
- WHEN llega al ingest
- THEN el bot y el operador leen `1× Duo Zodiacal · Leo a $49.500 c/u (variant_leo)`

### Requirement: Variantes siempre en formato picker

Si el texto final del turno enumera 4 o más aromas o colores del catálogo y el
turno no emitió `present_variant_picker`, el workflow SHALL encolar el picker
(mismo intent que la tool) y suprimir el texto plano (run 9bd495be). La guarda
solo cambia el FORMATO de la lista (2026-09-30): lo que el bot escribió antes
de la lista SHALL encabezar el selector y lo que escribió después SHALL
cerrarlo (en vez de la línea por defecto). La traza guarda el texto que recibió
el cliente.

#### Scenario: Lista de 11 aromas en texto

- WHEN el LLM responde "Tenemos 11 aromas disponibles: Caballero de la noche, …" sin picker
- THEN el cliente recibe el picker curado con los 11 aromas y no la lista plana

#### Scenario: La respuesta va antes de la lista (laboratorio 4567 t19)

- WHEN el LLM responde «Jengibre no está entre los aromas de la Luz Serena. Los que maneja son: <11 aromas>. ¿Alguno de esos te llama la atención?»
- THEN el cliente recibe «Jengibre no está entre los aromas de la Luz Serena. Los que maneja son:», el selector y «¿Alguno de esos te llama la atención?»

#### Scenario: El selector de un producto muestra todas sus opciones (2026-10-09)

- GIVEN Encanto Silvestre tiene 11 colores en el catálogo
- WHEN el LLM llama `present_variant_picker(variant_type="color", handle="encanto-silvestre")` con 3 de ellos
- THEN el cliente recibe los 11 (los que el LLM no pasó van al final, en su grupo) y el resumen de la tool dice cuáles se agregaron: el cliente lee el selector como todo lo que hay

### Requirement: La lista de opciones vuelve al modelo antes de salir (2026-09-30)

La protección de arriba decide DESPUÉS del turno. Antes, `send_reply` SHALL
preguntarle al motor si el texto es una lista de aromas o colores para escoger
(capacidad `enumeracion`: la regla en el bot actual, Jev en el nuevo, con las
etiquetas del catálogo) y, si lo es, devolverlo UNA vez por mensaje del cliente
(`option_list`) con lo que tiene que hacer: `present_variant_picker` con el
tipo, las opciones, el handle del producto y en `intro_text` lo que iba a decir
antes de la lista. El segundo intento MUST salir (la protección sigue como red).
Sin catálogo, sin vault o con cualquier falla, el texto sale como siempre. Las
tools llegan al motor por su fachada (`decisions/guards.option_list`).

El contrato del turno (`turno-v3`) SHALL aceptar `present_variant_picker` para
el asunto «variante» en cualquier etapa (antes pedía la ficha fuera de la etapa
de variantes): el selector trae las opciones del catálogo.

#### Scenario: «mejor la de los pajaritos / en lila» (laboratorio caso-fotos-0930-r10, 4567 t20)

- GIVEN el bot anotó el Velón Gorrión en lila
- WHEN responde con `send_reply` «¿Qué aroma quieres? Maneja Caballero de la noche, Limoncillo, …»
- THEN el texto no sale y el modelo manda `present_variant_picker` con los aromas del Velón Gorrión
- AND la protección no tiene que actuar (r11: los dos bots, t19 y t20)

#### Scenario: Una lista que no es para escoger

- WHEN el bot escribe «Ese color no lo manejamos, pero sí el lila» o nombra dos opciones
- THEN el texto sale como está

### Requirement: Lo que el bot ofrece de un producto es de ese producto (`ventas-7`, 2026-10-13)

Antes de enviar, `send_reply` y las tarjetas con texto del modelo (el cuerpo
de la lista y del selector, el pie de la ficha, el texto sobre los botones y
sobre el enlace) SHALL preguntarle al motor, en paralelo y con los hechos
armados UNA vez (`tools/fact_check.py`), si el texto le ofrece al producto en
foco algo que no es suyo:

- **Aromas o colores de otro producto** (`aroma_ajeno`, `color_ajeno`). El
  error es tomar prestado el nombre real de otro producto, y eso lo sabe el
  catálogo. La regla propone las etiquetas del catálogo que el texto nombra y
  no son del foco. Tolera la escritura con distancias de RapidFuzz y la regla
  de género y número del catálogo (`catalogkit.stem_word`): «Drakkar», «Ylang
  Ylang» frente al «Ylan ylang» del catálogo, «moradas» por «Morado»,
  «azules» por «Azul»; ningún error en nombres cortos, uno en medianos y dos
  en largos (según la más corta de las dos palabras: «canela» no es un
  «Chanel» mal escrito), y un nombre tal cual gana el lugar a uno parecido de
  las mismas palabras. Deja fuera los nombres que
  están en las dos dimensiones («Café») y lo que su cláusula niega («no vienen
  en Chanel ni en Drakar»). Gana el nombre más largo: «Rojo y verde» no es
  también «verde». Los colores del producto son la paleta de sus variantes si
  la tiene (Duo Zodiacal); si no, sus etiquetas «Color: …» y su opción
  «Color» (Multicolor, Rojo y verde). El nombre del cliente (su perfil de
  WhatsApp y quien recibe) no es un aroma ni un color: «Gracias Lila». Sin
  Jev (`reglas`, sombra), la regla SHALL juzgar solo las oraciones que ofrecen
  algo (frases del paquete: «viene en», «te las dejo», «¿cuál prefieres?») y
  no hablan del empaque, de las notas de un aroma ni de otro producto
  («caja azul con moño amarillo», «notas de sándalo», «¿agregas una de
  lavanda?»). Con Jev, por cada etiqueta ajena que el texto nombra (en
  cualquier oración) Jev solo QUITA los avisos falsos (otro producto, una
  fecha, el color de la caja), y solo con certeza (umbral 0,15).
- **Una presentación, signo, diseño o tamaño que no tiene** (`variante_ajena`).
  Lo inventado no está en ningún catálogo, así que no hay qué buscar: Jev lee
  la ficha de cada producto en foco que tiene presentaciones para escoger
  (aromas, colores y presentaciones) y contesta (marca desde 0,60, duda entre
  0,40 y 0,60). La regla no marca nada: sin Jev no revisa. La ficha de un
  producto de una sola presentación («el Cubo Love también viene en vaso»)
  solo se pregunta si el texto nombra una presentación (las palabras van en el
  paquete: vaso, tamaño, caja, set…); la de uno con presentaciones, si además
  el texto ofrece algo («Quedo atenta» no gasta la llamada).

El foco son los productos del pedido, los que el texto nombra por su título y
los que nombra con una palabra que solo tienen uno o dos títulos («la
plegaria»; si la palabra es también del producto del pedido, habla de ese y
no de su hermano). Lo encontrado MUST volver al modelo (`fact_check`, con las
decisiones que lo encontraron en `checks`), con lo que el producto sí tiene y
la salida: si hablaba de otro producto o le decía que no lo tiene, reenvía el
mismo texto. Lo que ya se le dijo en ese mensaje del cliente MUST salir al
segundo intento (un aviso falso cuesta un reenvío); algo NUEVO se retiene otra
vez, y como mucho dos veces por mensaje del cliente (`send_reply` y las
tarjetas juntas). Si en el mismo paso una tarjeta que deja al cliente
esperando salió y `send_reply` volvió al modelo, el turno MUST seguir una
ronda más (`held-reply-round-v1`): el cliente nunca recibe solo la tarjeta.

Sin catálogo, sin vault, sin producto en foco o con un paquete anterior a las
decisiones (`ventas-6` y antes), el texto sale como siempre. El catálogo las
pide desde `ventas-7` (`capabilities_since`): las versiones publicadas no las
traen y siguen certificando.

Límites conocidos:
- Los aromas y colores del foco se juntan: con Velas de deseos y Plegaria en
  el pedido, «las de deseos vienen en Drakar» sale (Drakar es de la Plegaria).
- Un color inventado que no tiene ningún producto («dorado» en la Plegaria)
  solo lo ve `variante_ajena`, y solo en productos con presentaciones.
- La regla sola de precios todavía marca el precio de un producto que el
  texto nombra solo por su aroma («las de lavanda cuestan…») o un rango del
  catálogo («desde $18.000 hasta $49.500»); con Jev, lo quita.

### Requirement: Los hechos que el bot afirma coinciden con el sistema (`ventas-7`, 2026-10-13)

Con la misma revisión (y la misma retención única), el motor SHALL comparar
lo que el texto le afirma al cliente con lo que sabe el código. En
`precio_ajeno` la regla propone y decide (Jev solo QUITA, umbral 0,15). En
`pago_ajeno`, `estado_ajeno`, `cupon_ajeno` y `negacion_falsa` la regla es de
palabras: solo PROPONE y decide Jev con la comparación ya armada; en `reglas`
y en sombra no retienen nada (revisión del 2026-10-13: «te he enviado el
link», «una vez despachado…» o «las velas de Halloween en promoción» no
pueden frenar un mensaje por una palabra). Futuro y condicional («será»,
«apenas», «si agregas otra…»), la regla general («desde $45.000», «en
adelante») y los modismos («no hay problema») no se proponen. Las frases que
buscan esas cuatro reglas MUST vivir en el paquete (el `with:` de los ítems de
cada capacidad, como las palabras de presentación de `variante_ajena`): un
falso positivo se corrige con otra frase en una versión nueva del paquete, no
en el código, y las mismas frases deciden si se consulta el pedido o los
cupones. Una frase del paquete son palabras (`*`, `a/b`, `…`), nunca un regex.

- `precio_ajeno`: los montos que no son el precio del catálogo del producto en
  foco (por unidad o por la cantidad, en vivo, con el cupón aplicado o con un
  cupón vigente que el texto le ofrece, con el recargo del link, y sus sumas),
  ni el total del pedido en OrderFacts, ni un monto de política en una
  oración que lo dice (frases del paquete: «envío», «desde», «total»…). Si el
  texto no nombra ningún producto ni hay pedido, los precios se miran contra
  los productos de la charla: lo que el bot acaba de mostrar (2026-10-26).
- `pago_ajeno`: contra entrega ofrecida a un pedido cuyo subtotal de productos
  no llega al mínimo (no la regla general: «contra entrega es desde $45.000»),
  y un recargo del link distinto del vigente o «sin recargo».
- `estado_ajeno`: el pago dado por confirmado o el pedido dado por despachado o
  entregado cuando OrderFacts dice otra cosa. Lo que todavía no pasó cuenta
  solo dicho antes de la frase («apenas recibamos tu pago»), no después («tu
  pago quedó confirmado y te avisamos cuando…»). Solo se consulta el pedido
  si, con un pedido sin pagar ni despachar, el texto diría algo, o si dice un
  monto (el total real del pedido).
- `cupon_ajeno`: un código que Medusa conoce y no rige para el cliente, o un
  porcentaje de descuento que ningún cupón vigente da. Si los cupones no se
  pudieron leer, no se juzga ninguno (no saber no es «no hay»). Solo se consulta Medusa
  si el texto habla de cupones o descuentos, o escribe algo como un código
  («Usa AMOR2026 al pagar», en mayúsculas, sin la palabra «cupón»).
- `negacion_falsa`: lo que el texto niega tener (con un verbo de tenerlo; para
  un aroma, color o presentación también «no viene en») y el catálogo tiene.

Lo que quede MUST volver en la misma retención con lo cierto (las mismas
frases que leyó Jev). El foco de una tarjeta es su producto (la ficha, el
selector, la lista), no el pedido. El pedido se lee FRESCO de OrderFacts (se
invalida su caché antes) y un valor viejo o sin confirmar no se juzga. Si una
fuente no responde (Medusa, OrderFacts), ese hecho no se revisa y el texto no
espera más de 3 s por ellas (se consultan en paralelo). Con un paquete que no
trae ninguna de estas decisiones no se lee nada. `send_reply` lee el catálogo
UNA vez por texto: lo comparten esta revisión y la de la lista de opciones.

#### Scenario: «las cuadradas en $23.000» (producción, 2026-10-13, turno 3)

- GIVEN las Velas de deseos cuadradas a $25.000 en el catálogo
- WHEN el bot escribe «Las cuadradas te quedan en $23.000 cada una»
- THEN el texto vuelve una vez con el precio del catálogo
- AND «las dos te quedan en $50.000» o «el total con envío es $66.940» salen

#### Scenario: Un rango inventado sobre la lista que mostró (producción, 2026-10-25/26)

- GIVEN el bot acaba de mostrar la lista de los navideños ($47.000 a $54.000), sin pedido anotado
- WHEN escribe «Los precios van desde $47.000 hasta $89.900 según el motivo» (no nombra ningún producto)
- THEN el texto vuelve una vez con el precio de cada producto de la lista
- AND «van desde $47.000 hasta $54.000» sale

#### Scenario: Contra entrega a un pedido que no llega al mínimo

- GIVEN una vela de $25.000 en el pedido y `pago_ajeno` con Jev (sombra o canary)
- WHEN el bot escribe «Claro, puedes pagar contra entrega»
- THEN el texto vuelve con «este pedido suma $25.000 en productos y contra entrega es desde $45.000»
- AND «contra entrega es desde $45.000; te paso el link» sale (la regla no lo propone)
- AND sin Jev (`reglas`) el texto sale

#### Scenario: Un falso positivo de una regla de palabras se corrige en el paquete

- GIVEN `estado_ajeno` propone «su pedido ya salió o va en camino» para «Mañana a primera hora tu pedido va en camino»
- WHEN el operador agrega «mañana» a `todavia_no` en una versión nueva del paquete
- THEN la regla ya no lo propone, sin un cambio de código

#### Scenario: Una tarjeta y una respuesta que volvió en el mismo paso

- GIVEN el modelo llama en un paso `send_reply` (retenido por los hechos) y el selector de aromas
- WHEN el selector sale
- THEN el turno sigue una ronda más y el modelo reenvía su texto corregido
- AND el cliente recibe el selector y el texto

#### Scenario: «Tu pago quedó confirmado» con el pago pendiente

- GIVEN el pedido #67 en preparación y sin pago según OrderFacts (leído fresco) y `estado_ajeno` con Jev
- WHEN el bot escribe «¡Listo! Tu pago quedó confirmado»
- THEN el texto vuelve con «el pago del pedido #67 está pendiente»
- AND «te avisamos apenas esté en camino» sale (Jev: 0,06)

#### Scenario: «vienen en Chanel, Drakar y Ylang Ylang» (producción, 2026-10-13)

- GIVEN 2 Velas de deseos cuadradas en el pedido, con un solo aroma en el catálogo
- WHEN el bot responde con `send_reply` «Las de deseos cuadradas vienen en Chanel, Drakar y Ylang Ylang»
- THEN el texto no sale y el modelo recibe que esos aromas no son del producto y cuál es el real
- AND si insiste con el mismo texto, sale

#### Scenario: Aroma y color ajenos en una sola retención

- GIVEN las Velas de deseos en el pedido (presentaciones Multicolor y Rojo y verde)
- WHEN el bot escribe «Las de deseos te las dejo en Drakar y en azul»
- THEN el texto vuelve una vez con «Drakar» como aroma y «Azul» como color, y lo que el producto tiene

#### Scenario: Un signo que no existe (con Jev)

- GIVEN un Duo Zodiacal en el pedido y `variante_ajena` en sombra o canary
- WHEN el bot escribe «Lo tenemos en Ofiuco»
- THEN el texto vuelve una vez con las presentaciones reales del producto
- AND sin Jev (`reglas`), el texto sale

#### Scenario: Habla de otro producto o lo niega

- GIVEN las Velas de deseos en el pedido
- WHEN el bot escribe «La plegaria sí viene en Drakar» o «Las de deseos no vienen en Chanel»
- THEN el texto sale: el producto nombrado entra al foco, o la cláusula niega el aroma

#### Scenario: Un aviso falso con la regla sola

- GIVEN una Plegaria de Luz en el pedido y las decisiones en `reglas`
- WHEN el bot escribe «Tu Plegaria de Luz te llega antes de la noche de Navidad»
- THEN el texto vuelve una vez con la salida «reenvía el mismo texto» y el segundo intento sale
- AND con Jev el aviso no ocurre (Jev lee que es una fecha: 0,06–0,11 en la sonda)

### Requirement: El bot no le da la razón al cliente en una cuenta equivocada (`ventas-7`, 2026-10-14)

En la misma revisión de los hechos (y la misma retención única), `cifra_del_cliente`
SHALL comparar las cifras de dinero que el cliente acaba de escribir (su ráfaga:
lo que escribió desde la última respuesta de la tienda, leído del historial)
con las cifras ciertas de su pedido: el precio de cada producto del borrador
(catálogo y en vivo), cada línea por su cantidad, lo que suman, las tarifas de
envío y la suma con cada una, con el descuento aplicado y el total registrado
(OrderFacts). El mínimo de contra entrega NO es una cifra cierta: una suma falsa
puede ser justo esa cifra. Sin pedido anotado (en el laboratorio el bot casi
nunca lo anotaba antes de la cuenta del cliente), las cifras ciertas son los
precios del catálogo de los productos de lo último de la charla (textos y
tarjetas del historial), sus sumas con uno de cada uno y las tarifas; con un
pedido registrado sin borrador, no se juzga. La regla solo PROPONE las cifras
que no coinciden; Jev lee el mensaje del cliente, la respuesta y lo cierto, y
dice si la respuesta le da la razón («sí», «así es», «correcto», o repetir la
cifra como lo que suma, aunque después ponga otro número). Jev solo QUITA
(umbral 0,35). Sin Jev, sin historial o sin un precio, no se juzga nada.

Lo que quede MUST volver al modelo con lo cierto y el tono de la tienda
(`vocabulary.correction_tone`: con cariño, un emoji, sin culpar nunca al
cliente). Con el pedido anotado su cuenta no da: que no le diga «sí» ni «así
es» y le muestre cómo da, con el ejemplo de la tienda (`sum_correction_examples`,
con huecos, sin cifras). Sin pedido anotado no se sabe: PRIMERO la salida (si da
su cifra o era de otra cosa, el mismo texto) y después cómo corregir; con el
ejemplo primero, al cliente que sumó bien el bot le contestó «Casi 😊».

El texto final que el modelo escribe sin `send_reply` no pasa por esta revisión
(ni por ninguna de `send_reply`): en el laboratorio salió así una vez «Sí,
exacto: $25.000 + $22.500 = $45.000». Ese camino es el pendiente de llevar el
texto final suelto por `send_reply`.

#### Scenario: «1 cuadrada + 1 ondulada me da $45.000, ¿no?» (laboratorio, 2026-10-14)

- GIVEN 1 Vela de deseos cuadrada ($25.000) y 1 ondulada ($22.500) en el pedido
- WHEN el cliente escribe «eso me da $45.000 en total, ¿no?» y el bot contesta
  «Así es: … $47.500» o «Sí, las dos suman $45.000»
- THEN el texto vuelve una vez con «su pedido (1 × $25.000 + 1 × $22.500) suma
  $47.500 en productos» (`precio_ajeno` no lo ve: $45.000 es 2 × $22.500)
- AND «Casi 😊 … serían $47.500» sale
- AND sin pedido anotado, vuelve con los precios de las dos velas de la charla y
  «haz la cuenta», y «me da $47.500, ¿cierto?» no se juzga (una de cada una)

#### Scenario: La cifra del cliente era de otra cosa

- GIVEN el mismo pedido
- WHEN el cliente pregunta «¿el mínimo para contra entrega es de 45 mil?» y el bot contesta «Así es, … desde $45.000»
- THEN el texto sale (Jev: 0,13–0,18 en la sonda)
- AND «más el envío de $7.900» no se le pregunta a Jev: la tarifa es una cifra cierta

### Requirement: Lo que se cobra por caja no se cotiza por unidad (`ventas-7`, 2026-10-16)

En la misma revisión de los hechos (y la misma retención única), con un producto
que la tienda cobra por caja en foco (`domain.yaml: sold_by_box`, hoy las velas
de deseos), `caja_por_unidad` SHALL revisar si el texto le pone a cada vela o
unidad el precio de la caja. `precio_ajeno` no lo ve: el monto es el del
catálogo; lo falso es a qué se lo pone. La regla (frases del paquete:
`por_unidad`, `habla_de_caja`) solo PROPONE una cláusula que dice un precio por
unidad («cada una», «por unidad», «cada velita») sin nombrar la caja y sin
negarlo; Jev, con lo que dice el sistema de la caja, decide (umbral 0,5; lo que
Jev no contestó no se retiene, porque «cada una» también habla de cajas). Sin
Jev, o sin un producto por caja en foco, no se juzga nada. Lo que quede MUST
volver al modelo con el precio de la caja y cuántas unidades trae, sin empezar
con «así es», y reconociendo el error si antes le dijo que era por unidad.

El carrito del catálogo de WhatsApp SHALL decir la caja de lo que se cobra por
caja («a $25.000 la caja de 12 unidades», no «c/u») y su nota, que la cantidad
son cajas.

#### Scenario: «el precio es por unidad, cada velita vale $25.000» (producción, 2026-10-16)

- GIVEN una caja de Velas de deseos cuadradas ($25.000 la caja de 12) en el pedido
- WHEN el cliente pregunta si cada vela vale eso y el bot contesta «Así es, $25.000 cada una»
  o «el precio es por unidad, cada velita vale $25.000»
- THEN el texto vuelve una vez con «$25.000 es el precio de la caja de 12 unidades»
  (Jev: 0,73 y 0,94 en la sonda)
- AND «si llevas dos cajas, te quedan a $25.000 cada una» sale (Jev: 0,05)
- AND «cada caja trae 12 velitas y vale $25.000» no se le pregunta a Jev

### Requirement: «Enviar mensaje a la empresa» dice de qué producto le escriben (2026-09-30)

Cuando el cliente escribe desde la ficha de un producto del catálogo de
WhatsApp, Meta manda el producto en `context.referred_product` (el SKU de la
variante, o su id si no tiene SKU). El ingest SHALL leer solo un código de
catálogo válido, resolverlo contra el catálogo como el carrito (nombre y
variante; SKU, id de la variante o del producto) y guardarlo en el mismo estado
del botón de la web (`web_product_ref`, por episodio, `origin:
catalogo_whatsapp`). Mientras el episodio no tenga pedido, el turno SHALL llevar
la nota `[PRODUCTO DE LA FICHA DEL CATÁLOGO…]` con el producto; un producto que
el catálogo no tiene MUST NOT llegar al prompt. Una conversación en manos de una
persona no se toca. El dashboard SHALL mostrar la cita con el producto
(«Ficha del catálogo · Luz Serena»).

El texto del catálogo (lista nativa de productos, primera página) SHALL decir
cómo se usan los dos botones de la ficha, que no se pueden cambiar: «Añadir a la
solicitud de pedido» para pedirla y «Enviar mensaje a la empresa» para preguntar
por ella.

#### Scenario: «Hola, ¿la tienen disponible?» desde la ficha de la Luz Serena

- GIVEN el cliente toca «Enviar mensaje a la empresa» en la ficha de la Luz Serena
- WHEN el ingest recibe el texto con `referred_product.product_retailer_id = HUB-SERENA`
- THEN el bot recibe la nota de que escribió desde la ficha de la Luz Serena (handle `luz-serena`)
- AND el operador ve en Chats la cita «Ficha del catálogo · Luz Serena»

#### Scenario: Meta manda la ficha sin `context.id` (2026-10-07)

- GIVEN el cliente abrió la Calabaza desde la lista de productos y tocó «Enviar mensaje a la empresa»
- WHEN el webhook trae `referred_product` pero no `context.id`
- THEN el evento del cliente SHALL llevar igual la cita de la ficha (autor `catalog`, el nombre del producto y el código como id)
- AND Jev lee esa cita en el contexto del turno

#### Scenario: El bot nuevo no le pide escoger un producto al que escribe desde uno (2026-10-07)

- GIVEN el paquete de decisión de la tienda usa la política `turno-v4` (`ventas-4`) y el borrador del pedido está vacío (etapa descubrimiento)
- AND el cliente escribió «Me gusta esta» desde la ficha de la Calabaza
- WHEN el motor arma la guía de la etapa
- THEN el siguiente paso SHALL nombrar la Calabaza (responderle sobre ese producto y, si lo quiere, anotarlo con `set_order_slot`)
- AND MUST NOT decir «ayúdale a escoger un producto» (con `turno-v3` lo decía y el bot preguntó «¿Cuál de las cuatro te gustó?»)
- AND la traza nombra la nota `catalog_card` (o `web_product` si viene de la web) y la guía guarda `viewed_product`

### Requirement: El formulario de envío extiende el ghosting

Tras enviar el Flow nativo de datos de envío, el flag
`shipping_flow_awaiting_reply_since_ms` SHALL sobrevivir a la persistencia del
flush, de modo que `read_idle_timeout_seconds` devuelva el timeout extendido
(hasta 10 min) y no los 5 min por defecto (run 01a0a0f1).

### Requirement: Traza por turno para la evaluación (2026-09-15)

Después de enviar, persistir y flushear cada turno, el workflow SHALL escribir
una traza del turno en `<vault>/<sesión>/evals/turn_traces.jsonl` (gate
`turn-trace-v1`) con: disparador (cliente, ghosting o handoff), tools con su
resultado (ok o rechazo y motivo), narración descartada por el default-deny,
texto enviado, texto suprimido y motivo, guardas que actuaron, etapa de
entrada y salida, draft, confirmación, señal del cliente y cambios de estado.
La traza NUNCA SHALL bloquear ni alterar lo que recibe el cliente; un error al
escribirla se registra y el turno sigue. La traza vive fuera del JSONL del
dashboard para no alterar el corte por episodio (`msgs_count_at_start/close`).
La traza SHALL atribuirse al episodio abierto cuando ARRANCÓ el turno (el
último con `started_at_ms ≤ inicio del turno`), no al último de la lista.

#### Scenario: Tool rechazada por su guarda

- GIVEN el cliente aplazó ("voy en camino a casa")
- WHEN el LLM llama `request_shipping_details` y la tool responde `customer_deferred`
- THEN la traza del turno registra la tool con `ok=false` y `error=customer_deferred`
- AND el scorecard marca `CON-05` (la guarda tuvo que actuar) sin marcar `CON-01`

#### Scenario: Texto suprimido por la guarda de variantes

- WHEN el texto final enumera 11 aromas y la guarda lo reemplaza por el picker
- THEN la traza registra `sent_texts=[]`, `suppressed_reason=variant_enumeration_guard` y el texto del LLM

#### Scenario: Turno de ghosting

- WHEN el turno lo dispara el ghosting
- THEN la traza registra `trigger=ghost` y el texto que el LLM produjo como suprimido

#### Scenario: El cliente contesta mientras el turno de cierre todavía envía

- GIVEN el turno cerró `ep_007` y, antes de persistir su traza, el ingest abrió `ep_008` con el mensaje siguiente
- WHEN se persiste la traza del turno
- THEN la traza es de `ep_007` (el episodio abierto al arrancar el turno) y encadena su numeración
- AND `ep_008` no recibe un turno fantasma

### Requirement: La traza guarda los pasos del turno en orden (traza v2, 2026-09-23)

La traza (versión 2) SHALL registrar, además de los campos v1, los `steps` del
turno en el orden en que pasaron, con su tiempo relativo al inicio del turno:
cada `llm_chat` (ronda, motivo de fin, tools pedidas, tokens y qué pasó con su
texto), cada `execute_tool` (con su resultado), cada corte del turno (cliente
esperando, escalación, `send_reply`, cierre de tag, Checkpoints A y B, y en el
bot nuevo el corte antes de grabar `before_record`), cada
guarda con el texto antes y después, cada reinicio por corrientazo y cada
burbuja o componente que salió, con su wamid. SHALL traer también un
`turn_key` determinista (`run:<run_id>/t:<n>`), `source` (`prod` o
`lab:<corrida>:<brazo>:<rep>`) y `mode`. El campo v1 `guards` SHALL seguir igual
(ordenado y sin nombres nuevos), para que el scorecard no cambie. El registro
SHALL armarse en memoria del workflow, sin agregar commands a la history; las
activities de envío SHALL seguir aceptando el resultado que grabaron las
histories anteriores (`None` del envío, un entero del flush). Plan del
laboratorio de conversaciones, §4.1.

#### Scenario: Turno con una búsqueda

- WHEN el LLM pide `search_products`, lee el resultado y responde
- THEN `steps` es `llm → tool → llm → outbound`, la narración junto a la tool figura como descartada y la burbuja trae su wamid

#### Scenario: Corrientazo

- WHEN el cliente escribe mientras el LLM piensa y el turno se reinicia
- THEN `steps` muestra el intento abortado, el corte `checkpoint_a`, el `restart` y el intento que respondió

#### Scenario: Ráfaga con los ids de cada mensaje

- GIVEN `SALES_SIGNAL_INBOUND_META=on` en la API y el worker que acepta el 4.º argumento de `send_message`
- WHEN el cliente manda dos mensajes seguidos
- THEN la traza trae `inbound[]` con el `wamid`, la hora (`ts_ms`) y el tipo de cada mensaje, en orden
- AND una señal de 3 argumentos (history anterior o variable apagada) sigue funcionando, con `wamid` y `ts_ms` en null
- AND un 4.º argumento con otra forma se ignora: nunca se descarta el mensaje del cliente

#### Scenario: Lo que recibe el modelo en cada ronda (2026-09-30)

- WHEN el turno llama al modelo dos veces
- THEN el paso de la primera ronda guarda `sent` con el tamaño de cada parte de las instrucciones, las notas del turno, el historial por rol y el mensaje del cliente como lo lee el modelo (el `Chat ID` enmascarado)
- AND el de la segunda guarda solo lo nuevo: los resultados de las herramientas y las notas del bot
- AND los textos van acotados (notas 6000, mensaje 4000, cada resultado 1500) y el paso de cada tool guarda sus argumentos hasta 600 caracteres (el resumen v1 sigue en 160)

#### Scenario: History anterior a la traza v2

- GIVEN una history que grabó `None` como resultado del envío y un entero como resultado del flush
- WHEN el worker nuevo la re-juega
- THEN no diverge y la burbuja queda con `delivered: null`

### Requirement: Capas del turno con clasificador detrás del modo (laboratorio, PR 14)

El turno de ventas SHALL poder usar el motor de decisiones con Jev (Decisions API de OpenRouter; 100 % Jev desde el 2026-09-28, sin rival OpenAI) en tres capas, SOLO cuando la señal del cliente trae un modo activo (`inbound_meta.perception_mode` = `shadow`, `canary` u `on`), acotado por el techo de Terraform `SALES_PERCEPTION_MODE_CEILING` (default `off`). Sin modo o con `off`, el turno MUST ser el de hoy: no se consulta `workflow.patched("perception-v1")` ni se agenda ninguna activity nueva. El clasificador MUST fallar abierto: un error o timeout deja el turno como hoy.

#### Scenario: Modo apagado — el turno de hoy

- GIVEN una señal sin `perception_mode` (o con `off`)
- WHEN corre el turno
- THEN no corre `perceive_burst` ni `verify_coverage`, la traza dice `mode: off` y las histories anteriores re-juegan sin divergir

#### Scenario: Sombra — se mide sin cambiar la respuesta

- GIVEN modo `shadow`
- WHEN el cliente manda una ráfaga
- THEN la percepción corre en paralelo al LLM y la verificación después de enviar
- AND la respuesta al cliente es la misma que sin modo; la traza guarda `perception`, `plan` y `verify` con `applied: false`

#### Scenario: Encendido — plan, ronda extra y complemento

- GIVEN modo `on` y una ráfaga "¿me mandas el catálogo?" + "¿y el envío a Bogotá?"
- WHEN el clasificador detecta los dos asuntos
- THEN el LLM recibe la nota `[PLAN DEL TURNO]` con cada asunto y su mensaje
- AND si una tool que espera al cliente (ej. `send_shipping_rates`) cortaría el turno sin atender el catálogo, hay UNA ronda más con esa nota (`turn_policy`)
- AND si la verificación dice con claridad que un asunto quedó sin atender, se envía UN complemento como turno de sistema (`trigger: complement`); si hay duda, el asunto queda pendiente para la percepción del turno siguiente
- AND si el cliente escribe antes del complemento, su mensaje manda y el complemento se descarta
- AND la verificación en la traza guarda su costo (`cost_usd`) y `complement_scheduled: true` solo si este turno agendó el complemento (el laboratorio espera ese segundo turno sin adivinar)

#### Scenario: La verificación juzga lo que el cliente recibe en el turno

- GIVEN modo `on` en el primer contacto: el workflow manda el saludo (Burbuja 1) y después el texto del `send_reply`
- WHEN la verificación corre antes de enviar el texto final
- THEN juzga el saludo y el texto final juntos, tal como los recibe el cliente (lo ya enviado en el turno + el texto final si sale, después de las guardas); un texto que una guarda retiene no cuenta como respuesta
- AND en `shadow` juzga exactamente el mismo texto, leído de lo enviado: la vara es la misma en los dos modos

#### Scenario: Las reglas del turno viajan grabadas (motor de decisiones)

- GIVEN modo `on` y el motor detecta asuntos
- WHEN el workflow aplica la capa ①②③
- THEN la nota del turno, las reglas de la ronda extra (qué tool o qué texto atiende cada asunto) y el texto del complemento salen del resultado GRABADO de las activities del motor (`perceive_burst`, `verify_coverage`); el workflow no conoce preguntas, umbrales ni cuestionarios
- AND cambiar una regla del motor solo afecta a los turnos nuevos: una conversación en vuelo re-juega con lo que quedó grabado

#### Scenario: La ronda extra juzga lo que el cliente ve

- GIVEN modo `on` y el LLM corta el turno con una tool que espera al cliente, con narración junto a la tool ("Te comparto el catálogo")
- WHEN la capa ② decide si falta un asunto
- THEN juzga solo lo que el cliente ve (lo validado por `send_reply` y los textos de las tools que no se negaron), nunca la narración que el default-deny descarta
- AND un aplazamiento del cliente queda atendido solo con un texto que le llegue
- AND la verificación ③ cuenta como tarjetas solo las tools que le llegan al cliente (sin `send_reply` ni las que respondieron `queued: false`)

#### Scenario: Clasificador caído

- GIVEN modo `on` y el clasificador responde error o timeout
- WHEN corre el turno
- THEN el turno sale como hoy (sin nota, sin ronda extra, sin complemento) y la traza guarda el motivo en `perception.fallback`

#### Scenario: Bajar el modo llega a la conversación en curso

- GIVEN `SALES_SIGNAL_INBOUND_META=on` y una conversación viva cuyo workflow quedó en `on`
- WHEN el techo baja a `off` (o el control lo apaga) y el cliente escribe
- THEN la señal lleva `perception_mode: off` EXPLÍCITO (el workflow se queda con el último modo recibido) y el siguiente turno corre sin capas, sin esperar a que la sesión termine

#### Scenario: Ningún dato personal sale hacia el clasificador

- GIVEN modo `shadow`, `canary` u `on`
- WHEN la ráfaga y la respuesta del asesor salen hacia OpenRouter o TypeSafe
- THEN van sin teléfonos, correos, direcciones (también sin `#`: "cra 7 45-12"), nombres anunciados ("me llamo …", "a nombre de …"), valores personales del formulario de envío, ni el nombre de quien recibe, la dirección y el barrio del borrador del episodio
- AND el clasificador lee lo que escribió el cliente (`inbound_meta.text`), no la campaña citada ni el resumen del episodio anterior que el turno le agrega al LLM

#### Scenario: La traza mide al clasificador, no al turno

- GIVEN modo `shadow` (la percepción se lee después de enviar)
- WHEN se guarda el paso `perception`
- THEN `latency_ms` y `dur_ms` son la latencia del clasificador (la vara del canary, p95 < 1500 ms, se mide con este valor)

### Requirement: Encendido del bot nuevo por etapas desde Agents (laboratorio, PR 16)

El modo de cada conversación SHALL salir del estado `<vault>/_rollout/perception.json`, que escribe el panel "Bot nuevo" de la sección Agents (contrato `perception-rollout@v1` de chats, consumido por cast `/api/agents/perception/rollout`). El ingest lo lee en cada mensaje y MUST acotarlo al techo de Terraform `SALES_PERCEPTION_MODE_CEILING`. En `canary`, el modo `on` aplica a los números de prueba y a un porcentaje estable de conversaciones (bucket por hash del `session_id`); el resto queda en `shadow`. Apagar y bajar MUST pasar siempre: escriben sin recorrer el vault ni revalidar lo guardado, y el panel muestra Apagar aunque no pueda leer el estado o haya otro cambio en vuelo. Subir MUST exigir los chequeos: `SALES_SIGNAL_INBOUND_META` encendido, dentro del techo, llave presente (el placeholder de Terraform no cuenta), y para `canary`/`on` la vara de la sombra medida con el perfil vigente en las últimas dos semanas y sin la suite golden: 7 días distintos con turnos, al menos 150 turnos, caídas < 1 % y p95 de la latencia del clasificador < 1500 ms. Cada cambio MUST quedar firmado (`updated_by`, el usuario del token) y en el log (`perception.rollout_changed`).

#### Scenario: Apagar es inmediato

- GIVEN modo `on` en el estado
- WHEN el operador pulsa "Apagar" en Agents
- THEN el PUT con `{mode: off}` pasa sin chequeos y el siguiente mensaje de cada conversación, también de las que están en curso, viaja con `perception_mode: off` (turno de hoy)

#### Scenario: Subir sin la vara de la sombra

- GIVEN 3 días de sombra medida
- WHEN el operador pide `on`
- THEN el botón está deshabilitado y el panel dice qué chequeo falla; un PUT directo da 422 `not_ready` con los chequeos que fallan

#### Scenario: Calidad LLM separa los bots durante el encendido (PR 18)

- GIVEN episodios de producción en canary, unos respondidos por el bot nuevo (algún turno con modo `on`/`canary` en la traza) y otros por el actual (sin modo o en `shadow`)
- WHEN el operador elige "Bot nuevo" o "Bot actual" en Calidad LLM
- THEN el resumen y la matriz muestran solo los episodios de ese bot (`?bot=nuevo|actual` en `/evals/checks/stats` y `/evals/scorecards`)

#### Scenario: El techo manda

- GIVEN estado `on` y techo `shadow` en Terraform
- WHEN llega un mensaje
- THEN la conversación corre en `shadow` y el panel dice "Encendido (corre en sombra por el techo)"

#### Scenario: Una subida lenta no pisa un apagado

- GIVEN un operador pide `canary` y las métricas de la sombra tardan
- WHEN mientras tanto otro operador pulsa Apagar
- THEN el apagado se escribe de inmediato y la subida responde 409 `changed` sin tocar el estado

### Requirement: El bot nuevo no tiene reglas de texto fuera del motor (revisión 2026-09-29)

En una conversación del workflow V2 (`HubaraSalesSessionWorkflowV2`), toda lectura semántica del texto del cliente o del LLM SHALL decidirse en el motor de decisiones: una capacidad con su pregunta a Jev, su política y la regla de hoy como respaldo DENTRO del motor. Ninguna regla de texto MUST volver a juzgar después lo que el motor decidió. V1, remarketing y ETA MUST seguir byte a byte como hoy. El laboratorio (brazo B) y el perfil por defecto de producción MUST correr el MISMO perfil del bot nuevo (`jev-v3`).

Excepción (decisión del operador, 2026-10-09, opción B del premortem del incidente del formulario): lo que el texto del bot promete hacer AHORA (el formulario, las tarifas, el resumen, el catálogo, las fotos, las opciones, «tu pedido quedó registrado») lo lee el detector de código `chats/agent/sales/use_cases/promised_actions.py`, en V1 y V2, sin preguntarle a Jev. No juzga lo que el motor decidió: lee el texto que el bot ya decidió enviar, y su único efecto es una ronda más para la tool prometida (`promised-actions-round-v1`, también en V1 porque `run_agent_turn` es compartido) o la red que manda el formulario o las tarifas. Una frase mal leída se arregla ahí, con su caso en `test_promised_actions.py`; no es una capacidad del motor (ver «Lo que el texto promete, el turno lo hace»).

#### Scenario: Lo que el bot promete lo lee el detector, no el motor (excepción 2026-10-09)

- GIVEN una conversación V2 y el texto «Te paso el formulario para los datos de envío» sin `request_shipping_details` en el turno
- WHEN `send_reply` lo valida
- THEN el detector `promised_actions` graba la promesa sin preguntarle a Jev y el turno da UNA ronda más; ninguna capacidad del motor decide si el texto promete

#### Scenario: El envío respeta lo que decidió el motor

- GIVEN una conversación V2 con `destinatario` en Jev y un texto «Usa el código VELAS_10 al pagar» que el egreso aprobó
- WHEN el workflow lo envía
- THEN `send_whatsapp_message_activity` recibe el 3.er argumento `decided_by_engine=True`, no vuelve a pasar el detector de fugas y el texto sale; el panel y el historial del LLM guardan lo que salió
- AND en V1 (dos argumentos) el mismo texto sigue frenado en el envío

#### Scenario: El acuse tras la despedida lo decide el motor (capacidad `acuse`)

- GIVEN un episodio cerrado y el cliente escribe una cortesía larga que la regla no conoce
- WHEN el ingest lee el mensaje con el bot de la sesión en Jev
- THEN solo se absorbe (no abre episodio ni despierta al bot) si Jev está seguro (p ≥ 0,90); con duda, error o un «?» en el mensaje, el bot despierta

#### Scenario: La muletilla del modelo la decide el motor (capacidad `preambulo`)

- GIVEN el LLM empieza su respuesta con una frase de presentación («Aquí tienes:»)
- WHEN el egreso de V2 (o la tool) decide el texto con el bot en Jev
- THEN Jev decide oración por oración (corta con p ≥ 0,85, deja con p ≤ 0,15); si duda, decide la regla de hoy; nunca deja el texto vacío

#### Scenario: El laboratorio mide el bot nuevo completo

- GIVEN una corrida con el brazo B
- WHEN el sandbox corre cada turno real
- THEN usa `jev-v3`, deja la ráfaga en el historial antes del turno, decide cupón y fuera de catálogo con el motor, le da a las lecturas solo lo que escribió el cliente (el texto de la foto, el botón, el carrito) y publica con cada turno las decisiones del motor y las caídas de Jev a la regla

### Requirement: El desglose de datos del LLM se guarda si salió del cliente (2026-09-30)

En V2, `set_order_slot` SHALL guardar cada dato de envío o de pago que el LLM desglosó cuando el valor está en lo que escribió el cliente (en lo último de la conversación, sin tildes, mayúsculas ni signos; teléfono y cédula por sus dígitos), sin preguntarle a Jev, igual que producción. Solo lo que no está en sus palabras SHALL preguntarse a Jev (capacidad `datos`), y la pregunta MUST NOT llevar el valor de un dato personal (quien recibe, dirección, barrio, teléfono, cédula): Jev los ve tapados en la conversación. Un dato que ya estaba guardado con el mismo valor MUST NOT revisarse otra vez. V1 (`reglas`) sigue guardando todo sin revisar.

#### Scenario: Todo en un mensaje (laboratorio caso-fotos-0930, 4567 t22)

- GIVEN el asesor preguntó cuántas quería y el cliente contestó «Mejor 2, una lila y otra azul. Me las mandas a Chía, calle 10 # 5-20 casa 3, recibe <nombre>, cuánto vale el envío? pago contra entrega»
- WHEN el LLM llama `set_order_slot` con ciudad, dirección, quien recibe y método de pago
- THEN se guardan los cuatro sin preguntarle a Jev (antes Jev contestaba 0,08 al nombre porque lo veía como «recibe [nombre]», y el complemento se lo volvía a pedir)

#### Scenario: Un dato que el cliente no escribió

- GIVEN el LLM manda un teléfono que no está en lo que escribió el cliente
- WHEN la capacidad `datos` le pregunta a Jev si el cliente dio o confirmó ese dato (sin el número en la pregunta)
- THEN solo se descarta con p ≤ 0,15 y el LLM se lo pide al cliente; si Jev duda o cae, se guarda

### Requirement: Lo que el cliente elige no es una pregunta (2026-09-30)

En V2 (política `turno-v3`), cuando el cliente responde la pregunta de variantes del asesor (lectura del hilo, respuesta ≥ 0,70) o Jev dice que elige (`variantes.elige` ≥ 0,85, etapa de variantes), un «pregunta por colores o aromas» por debajo de 0,85 SHALL tratarse como la elección: MUST NOT pedir el selector en el contrato ni entrar a la revisión final (no hay complemento por eso), y la guía de etapa SHALL decir que guarde lo que eligió con `set_order_slot` y pida solo lo que siga faltando. Una pregunta clara (≥ 0,85) sigue pidiendo el selector.

#### Scenario: La elección junto con los datos de envío (4567 t22)

- GIVEN Jev leyó que el cliente responde la pregunta de variantes (0,82) y «pregunta por colores» 0,73
- WHEN el motor arma el turno
- THEN el plan solo trae el envío, el contrato solo pide las tarifas y no sale el complemento «Sobre los colores…»

#### Scenario: Responde y además pregunta

- GIVEN «Lila. ¿Y la tienen en rojo?», con «pregunta por colores» 0,95
- WHEN el motor arma el turno
- THEN el contrato sigue pidiendo `present_variant_picker`

### Requirement: Una cortesía no abre venta (2026-09-30)

La capacidad `cortesia` del ingest le pregunta a Jev, con lo que el cliente vio antes: «¿El cliente solo agradece, saluda o comenta algo amable (por ejemplo, que ya recibió el pedido o que le gustó), sin preguntar ni pedir nada y sin responder una pregunta de la tienda?». Sí con p ≥ 0,85; con duda, no. La regla de hoy siempre dice que no: con `reglas` todo sigue igual. Cuando dice que sí:

- la nota del episodio nuevo SHALL pedir una respuesta breve y cálida, sin abrir una venta, sin ofrecer productos y sin preguntar en qué más puede ayudar;
- el resumen del traspaso desde remarketing SHALL decirlo, si la marca `last_inbound_courtesy` es del último mensaje del cliente;
- la guía del bot nuevo MUST NOT empujar la venta en descubrimiento ni en postcierre; a mitad de una venta sigue el siguiente paso.

El sandbox del laboratorio SHALL armar la misma nota del episodio nuevo en el primer turno del episodio, y el scorecard la mide con EST-09 «Cortesía sin empujón de venta».

#### Scenario: Respuesta al «pedido listo» (caso de producción del 2026-09-29)

- GIVEN la conversación anterior terminó en una compra y el ETA avisó «tu pedido ya está listo… ¿Nos confirmas para coordinar la entrega?»
- WHEN el cliente contesta «Hola cómo están? Son geniales. Muchas gracias» y Jev dice que solo agradece (0,92 con Jev real)
- THEN el turno no le pide al LLM «pregunta en qué puedes ayudar hoy», y EST-09 falla si la respuesta lo pregunta

#### Scenario: Un «ok» que confirma no es cortesía

- GIVEN el mismo aviso con «¿Nos confirmas…?»
- WHEN el cliente contesta «ok» (0,04 con Jev real) o «Sí, las puedo recibir hoy en la portería»
- THEN el turno es el de siempre

### Requirement: Remarketing no le escribe a una conversación que terminó (2026-09-30)

Antes de redactar el gancho, la decisión `contactar` SHALL ver, además del episodio activo, cómo terminó la conversación anterior y lo que la tienda le escribió desde el último mensaje del cliente, cuando el episodio abrió tras otro que se cerró. SHALL preguntar «¿Sobra un mensaje proactivo ahora?» y «¿La conversación ya terminó?»; cualquiera de las dos segura (p ≥ 0,85) salta el toque sin redactar nada. El gancho sigue viendo solo el episodio. Con `reglas` no se consulta y decide el LLM, como hoy.

#### Scenario: Ya recibió el pedido y agradeció

- GIVEN la conversación anterior terminó en una compra, el ETA avisó la entrega y el cliente contestó «Ya lo recibí. Muchas gracias»
- WHEN la reactivación le va a escribir
- THEN Jev ve «(Antes de esto, la conversación anterior terminó en una compra.)» y el aviso, dice que la conversación terminó (0,91 con Jev real) y el toque se salta

#### Scenario: Venta abierta

- GIVEN el cliente preguntó el precio y se quedó callado después de la respuesta
- WHEN la reactivación le va a escribir
- THEN la conversación no terminó (0,05 con Jev real) y el gancho se redacta como siempre

### Requirement: Después de una compra, remarketing cierra el ciclo y nunca vende (2026-10-01)

Si la conversación justo anterior terminó en una compra (COMPRA_EXITOSA, CONFIRMADO_PAGO_PENDIENTE, CONFIRMADO_SIN_DATOS) y no hay un pedido nuevo en curso, el gancho MUST usar una instrucción de posventa en lugar de la del gancho de venta:
- si el último mensaje del cliente quedó sin respuesta (`closing`), un cierre breve y cálido que retome lo que dijo, sin ofrecer productos ni preguntar qué más quiere; la decisión `contactar` no lo corta;
- si ya le respondimos (`answered`), NO_MESSAGE, salvo que quedara algo abierto (una pregunta o un producto que pidió).
En los demás casos la instrucción del gancho no cambia.

#### Scenario: La clienta ya recibió su pedido y su gracias quedó sin respuesta (conversación real ···4148)

- GIVEN la conversación anterior terminó en una compra y los últimos mensajes del cliente («Listo.. gracias por los datos..», «te enviaremos fotos») no tienen respuesta
- WHEN la reactivación le va a escribir
- THEN la instrucción dice que ya compró y que se le debe un cierre, nunca «miró productos pero no eligió ninguno», y el mensaje es un cierre sin productos

#### Scenario: Ya le respondimos

- GIVEN la misma conversación, con la respuesta de la tienda al final
- WHEN la reactivación le va a escribir
- THEN no se envía nada (NO_MESSAGE, o el corte de `contactar` con Jev)

### Requirement: Si el bot promete un colega, el humano queda avisado (2026-09-30)

Antes de enviar el texto final de un turno que no escaló, V1 y V2 SHALL preguntarle a la red de seguridad (`ensure_promised_handoff_activity`) si ese texto le promete al cliente que una persona del equipo lo va a contactar, coordinar o confirmar algo (capacidad `relevo`: las frases del relevo son PISO, también con `reglas`; Jev suma paráfrasis). Si lo promete, la red MUST escalar como `escalate_to_human` (ruta humano, HUMANO, motivo con la promesa). El texto sale igual (la promesa ya es cierta) y el workflow termina como cualquier escalación. Un turno que ya escaló no se revisa. En V1 va con el parche `promised-handoff-escalation-v1`. La nota del episodio nuevo, si el anterior cerró con un pedido, SHALL decir que lo que el cliente pida de ese pedido se escala con `escalate_to_human`, sin prometerlo antes. El scorecard lo mide con TAG-08 (y TAG-06 cuando tuvo que actuar la red).

#### Scenario: «Un colega coordina contigo la entrega» (laboratorio caso-cortesia-1001)

- GIVEN la conversación anterior cerró con un pedido y el cliente pide que se lo lleven hoy a la portería
- WHEN el bot cierra el turno con «…un colega del equipo coordina contigo la entrega…» sin `escalate_to_human`
- THEN la red escala antes de enviar, la protección queda en el paso a paso y la conversación pasa a la bandeja humana

#### Scenario: Escaló el LLM

- GIVEN el LLM llamó `escalate_to_human` y su despedida dice «Un colega del equipo te responde en este mismo chat»
- WHEN el workflow envía la despedida
- THEN la red no se consulta

#### Scenario: Un aviso del pedido no es un relevo (premortem 2026-10-09)

- GIVEN el texto dice «Nuestro equipo te avisa cuando despachemos tu pedido» o «El equipo te confirma la guía cuando salga el envío»
- WHEN la red consulta `relevo`
- THEN no escala (el aviso lo manda el sistema al despachar; escalar callaba al bot en plena venta)
- AND «Alguien de despachos te contacta cuando salga tu pedido para coordinar la dirección» SÍ es relevo: coordinar, acordar o tomar algo con el cliente es hacerse cargo, aunque nombre el despacho (ventas-5, regla del bot y TAG-08)

### Requirement: Las notas del turno no cambian las instrucciones (2026-10-06)

El caché de DeepSeek es de prefijo estricto y renderiza las tools después del
system (medido el 2026-10-06: 45 % cacheado en la primera llamada de cada turno
con la hora en las instrucciones, 99 % con instrucciones idénticas). Con
`SALES_PROMPT_TURN_CONTEXT` en `on` (o en `team` para los `LAB_INTERNAL_NUMBERS`),
las notas del turno (hora de Bogotá, DATOS DEL PEDIDO, nota de la percepción)
SHALL viajar en el mensaje del turno, dentro del bloque `[Runtime Context]`, y
las instrucciones MUST ser idénticas de un turno al siguiente mientras no cambie
la etapa. El historial durable MUST guardar solo lo que escribió el cliente.
Con `off` (default) o cualquier otro valor, las notas van en las instrucciones
(`# Retrieved Context`), como antes. La traza de Calidad LLM MUST mostrar las
notas del turno en ambos casos.

#### Scenario: Otro minuto, mismas instrucciones

- GIVEN `SALES_PROMPT_TURN_CONTEXT=on` y dos turnos seguidos en la misma etapa, a las 10:22 y a las 10:23, con un dato nuevo del pedido
- WHEN se arma el prompt de cada turno
- THEN el system de ambos es idéntico y la hora y los DATOS DEL PEDIDO están en el mensaje del turno, antes de lo que escribió el cliente

#### Scenario: El historial no acumula notas viejas

- GIVEN `SALES_PROMPT_TURN_CONTEXT=on` y un turno con la hora de Bogotá y los DATOS DEL PEDIDO (con o sin foto)
- WHEN exoclaw graba el mensaje del turno en el historial
- THEN el historial guarda solo el texto del cliente (y `[image]` si hubo foto)

#### Scenario: Piloto del equipo

- GIVEN `SALES_PROMPT_TURN_CONTEXT=team` y `LAB_INTERNAL_NUMBERS` con el teléfono del operador
- WHEN escriben el operador y un cliente
- THEN solo el turno del operador lleva las notas en el mensaje; el del cliente, en las instrucciones

### Requirement: El bot sabe de qué color es la vela de la foto que manda (2026-10-09)

`present_product_detail` y `present_product_gallery` SHALL preguntar el color de
la vela de cada foto que mandan (lista cerrada = los colores del producto) y
decírselo al bot; el color viaja en el intent y queda en
`outbound_media_index`, así la cita de esa foto lo nombra. Se lee UNA vez por
foto (`<snapshot>/photo_colors/`, alias `gemini-photo-match`) y se vuelve a
leer solo si cambia la paleta del producto. Una foto que no permite decirlo
(varias velas de colores distintos) no lleva color. La foto nunca espera más
de `PHOTO_COLOR_TIMEOUT_S` (4 s) por el color.

#### Scenario: «¿No viene en este color?» citando la foto

- GIVEN el bot mandó la foto de Encanto Silvestre (una ardilla café) y la visión la leyó como «Café»
- WHEN el cliente responde citando esa foto «¿no viene en este color?»
- THEN la nota de la cita dice «la vela de esa foto es color «Café»» y que «este color» o «el de la foto» es ese color
- AND la nota no presenta el nombre del archivo del banner («Copia de hero desktop 2560x1440») como un diseño

### Requirement: El bot ve lo que un colega le escribió al cliente (2026-10-09)

Los mensajes del equipo desde el chat (`sender: human`) van solo al JSONL del
dashboard: el historial del LLM no los tiene. Cuando el bot vuelve a tener el
turno, el ingest SHALL citar en el mensaje del cliente lo que pasó después del
último mensaje del bot si un colega escribió algo: las líneas del colega, lo que
el cliente le contestó y los avisos automáticos, en orden (hasta 8). Queda en
el historial del LLM, como la plantilla citada; el laboratorio arma el mismo
texto y la calificación lee lo del colega como un mensaje nuestro.

#### Scenario: El cliente le contesta al colega

- GIVEN el bot dijo que no había descuento y ofreció mostrar otra línea; un colega tomó el chat, escribió «claro que sí, el descuento de la página» y devolvió el chat al bot
- WHEN el cliente escribe «Si por favor»
- THEN el turno del bot empieza con «[Después de tu último mensaje, un colega del equipo le escribió al cliente…» con la línea del colega y la instrucción de seguir desde ahí sin contradecirlo, y luego «Si por favor»

#### Scenario: La plantilla de seguimiento de un colega se cita una vez

- GIVEN lo último que recibió el cliente es la plantilla de seguimiento que mandó un colega
- WHEN el cliente responde
- THEN la plantilla va dentro de la nota del colega (no además como «[El cliente responde a este mensaje que le enviamos…]»)

#### Scenario: Lo del colega ya llegó al bot

- GIVEN el bot ya respondió después del mensaje del colega
- WHEN el cliente vuelve a escribir
- THEN el turno no lleva la nota

## Out of scope

- Detalle del prompt engineering / SOUL.md / USER.md — viven en `hubara_vault/_templates/sales/`
- Workflow remarketing — `agents/remarketing-worker/spec.md` (pendiente)
- EventLog mechanics — `messaging/spec.md`
- Tool DTOs específicas — código vivo en `agent/sales/tools/*`
- Métricas / observability — `observability/spec.md` (pendiente)

## Dependencias

- **`HubaraSalesSessionWorkflow`** — workflow Temporal turn-based
- **`platform/catalog`** — snapshot consumido por tools
- **`platform/orders`** — `OrderRegistrationPort` para `register_order`
- **`platform/whatsapp`** — outbound activities
- **`exoclaw_temporal`** — `build_prompt`, `llm_chat`, `record_turn`
- **`platform/tool_extensions`** — `register_tool_extension` + `apply_tool_extensions`
- **`platform/orchestration`** — `dispatch_event_activity`

### Requirement: El bot ve el mensaje que cita el cliente (2026-10-09)

Cuando el cliente responde citando un mensaje (`context.id` del webhook), el ingest SHALL resolver la cita contra el historial de la sesión (sus mensajes, como un comprobante o una foto, y los nuestros con `wamid`) y contra `outbound_text_index` (las burbujas del bot), y dejarla en `reply_to` del evento con `author` (`user` · `agent` · `human`), `text` y, si la tiene, `image_url`. Jev la lee del evento («el cliente cita este mensaje: «…»») y el LLM recibe la nota «El cliente escribió este mensaje RESPONDIENDO (citando) a…» (`quote` en la traza). La foto de producto que mandó el bot sigue con su nota propia; la ficha del catálogo, con la suya. El laboratorio SHALL armar la misma nota con la cita del evento.

#### Scenario: Cita su propio comprobante (caso de producción del 2026-10-09, pedido #64)

- GIVEN el cliente mandó su comprobante y la visión lo leyó
- WHEN responde «…» citando ese mensaje
- THEN el evento queda con la cita resuelta y el turno lleva la nota con el texto del comprobante

#### Scenario: Preguntar a qué huele el aroma citado no trae otra vez la lista (`ventas-6`, cuestionario `rafaga-v7`)

- GIVEN el bot recomendó el Caballero de la noche y el cliente cita esa burbuja: «¿Este qué esencia tiene?»
- WHEN Jev lee el turno con la cita (`aroma.notas` ≥ `given`)
- THEN la fila del asunto `aroma` no pide herramienta: el bot responde con las notas del aroma (`notas_olfativas`) y la segunda puerta no lo empuja al selector
- AND con `ventas-5` la misma lectura pedía el selector o la ficha

#### Scenario: «Me regalas…» es pedir, no un regalo (`ventas-6`, cuestionario `rafaga-v7`)

- WHEN el cliente escribe «Me regalas también la de encanto silvestre»
- THEN Jev no lo lee como `gusto` (sonda: 0,94 → 0,10) y el turno no pide recomendar; «es para regalarle a mi mamá» sigue siendo `gusto` (0,95)

### Requirement: El cliente que escribe justo después de comprar está en post-venta (2026-10-09)

Cuando un mensaje abre un episodio nuevo y el anterior cerró con un pedido (COMPRA_EXITOSA, CONFIRMADO_PAGO_PENDIENTE, CONFIRMADO_SIN_DATOS) de los últimos 30 días, el ingest SHALL leer ese pedido en OrderFacts (con tope de 3 s; nunca la copia del vault). Si el pedido sigue en curso (ni entregado ni cancelado):

- la nota del episodio nuevo SHALL decir el número del pedido, su etapa y si el pago está confirmado; MUST NOT pedir «saluda con calidez y pregunta en qué puedes ayudar hoy» ni afirmar que el pago está en verificación cuando ya está pagado; con cortesía, la respuesta breve y cálida de siempre;
- el episodio SHALL quedar marcado con `after_order` (solo `order_id` y `display_id`) y `resolve_funnel_stage` SHALL dar `etapa_postcierre` hasta que el cliente elija un producto (ahí es una venta nueva); la traza (`project_stage`) SHALL decir la misma etapa;
- con `ventas-6` (política `turno-v5`), si Jev lee que el cliente manda o menciona el comprobante, la guía SHALL pedir mirar el pago con `check_order_status` y decir lo que diga, nunca «el equipo revisa el pago» a ciegas;
- la calificación (TAG-09) SHALL aceptar «tu pedido quedó confirmado» en ese episodio: el pedido es el de `after_order`.

Sin datos del pedido (Medusa caído o lento), o con el pedido entregado o cancelado, la nota y la etapa son las de siempre.

#### Scenario: Escribe seis minutos después de que confirmaron su pago (caso de producción del 2026-10-09, pedido #64)

- GIVEN el humano vendió, registró el pedido y «Confirmar pago» devolvió la conversación al bot
- WHEN el cliente escribe citando su comprobante
- THEN la nota dice «su pedido #64 está en preparación. El pago ya está confirmado…», no le da la bienvenida y la etapa es post-venta

#### Scenario: El pedido ya se entregó

- GIVEN el pedido anterior figura entregado en OrderFacts
- WHEN el cliente vuelve a escribir
- THEN la conversación nueva abre como siempre

### Requirement: Al agotar las rondas, el bot responde; nunca una disculpa fabricada (2026-10-14)

Laboratorio del PR #426 (bot V2 + Jev, ventas-6): «¿Tienen velas de cumpleaños
con números para el pastel?» hizo que el modelo llamara `search_products` 19
veces, agotara `max_iterations` y el turno le enviara al cliente «¡Perdón! Justo
se me cortó un segundito. ¿Me repites lo que necesitabas?»: una falla técnica
contada como si fuera de una persona.

En un turno que el cliente espera (`fabricate_fallback_on_empty`), si se agotan
las rondas sin nada para el cliente, `run_agent_turn` MUST abrir UNA ronda de
cierre con solo `send_reply` (sus controles siguen) y una nota de sistema («ya
buscaste; respóndele con lo que encontraste o dile que no lo tenemos»). Si ni
así responde, MUST NOT enviar la disculpa fabricada: no sale nada y queda la
alerta. Los turnos proactivos no cambian. Detrás de
`workflow.patched("closing-round-no-fabricated-apology-v1")`.

#### Scenario: Pide algo que no existe y el modelo busca sin parar
- GIVEN el modelo pide `search_products` en cada ronda hasta agotar `max_iterations`
- WHEN se agotan las rondas
- THEN hay una ronda más que solo ofrece `send_reply`, con la nota
- AND el cliente recibe esa respuesta, nunca «se me cortó un segundito»

### Requirement: Una tool mal llamada o que falla no deja al cliente sin respuesta (2026-10-15)

Incidente del 2026-10-15 (Gemini de respaldo con DeepSeek caído): el modelo llamó `present_products` con un argumento que no existe (`intro_title`), la tool lanzó `TypeError`, `execute_tool` falló sus 2 intentos y el workflow de ventas cayó sin responderle a un cliente que venía de un anuncio.

El dispatch de tools (`src/platform/tool_dispatch.py:dispatch_tool`, dentro de la activity `execute_tool`) SHALL:

- descartar todo argumento que el schema de la tool no declare, con un WARNING (tool, argumento, sesión; nunca el valor), y correr la tool con los demás;
- si falta un argumento obligatorio o un tipo no sirve, no correr la tool y devolverle al modelo el rechazo de las tools outbound (`{"queued": false, "error": "invalid_arguments", "message": …}`). El texto plano MUST NOT usarse: el corte de turno lo toma por «salió» y con una tool que espera al cliente (`present_products`) el bot quedaba callado;
- si la tool lanza `TypeError` (error de programación), no reintentar: ERROR con traceback como alerta y `{"queued": false, "error": "tool_failed", …}` para el modelo.

Si `execute_tool` agota sus reintentos por cualquier otra falla, `run_agent_turn` SHALL darle al modelo el mismo `tool_failed` en vez de dejar que el `ActivityError` tumbe el workflow, con un ERROR como alerta. Una cancelación sigue su curso. Va detrás del parche `tool-failure-to-model-v1` y aplica a todos los workflows que usan `run_agent_turn` (ventas V1 y V2, remarketing, ETA). Nunca pasa la conversación a humano por una falla técnica.

#### Scenario: El modelo se inventa un argumento (caso de producción del 2026-10-15)

- WHEN el modelo llama `present_products(intro_text="Mira nuestros velones:", intro_title="Velones")`
- THEN `intro_title` se descarta con un WARNING y el cliente recibe la lista con su `intro_text`

#### Scenario: Falta un argumento obligatorio

- WHEN el modelo llama `present_products(category="velones")` sin `intro_text`
- THEN la tool no corre, el turno no se corta y el modelo lee que falta `intro_text` y responde en la ronda siguiente

#### Scenario: La tool falla en cada intento

- GIVEN el servicio de una tool está caído
- WHEN el modelo la llama y `execute_tool` agota sus 2 intentos
- THEN el workflow sigue, el modelo lee `tool_failed` y le responde al cliente sin ella

### Requirement: El traspaso de remarketing trae lo que escribió el cliente (2026-10-16)

Caso del 2026-10-16: un colega atendió a un cliente (le aclaró que el precio era por la caja de 12 y le ofreció hacerle el pedido) y devolvió el chat. Remarketing mandó un gancho, el cliente contestó «Si» y remarketing le pasó el chat a Ventas con su resumen. Ventas solo recibió ese resumen: su historial terminaba en un «entonces no» del cliente, no tenía nada de lo que dijo el colega ni el gancho, y el encuadre del traspaso le ofrecía `NO_MESSAGE` «si no hay mensaje del cliente». Contestó `NO_MESSAGE` y el colega tuvo que mandar el formulario a mano.

- Los mensajes que escribe remarketing MUST quedar en el chat (el JSONL del dashboard) con `agent: "remarketing"` (5.º argumento de `persist_assistant_message_activity`). Ventas no los tiene en su historial: `unseen_team_exchange` los cuenta como «Mensaje automático» y no se corta en ellos.
- Al leer un traspaso, Ventas V2 SHALL leer también lo que el cliente escribió al final del chat (`read_handoff_reply`, gate `handoff-customer-reply-v1` en `workflows/handoff_v2.py`). Si escribió, su mensaje entra al turno tal cual (sin recortar ni aplanar: después suelen venir los datos de envío), con la nota de lo que pasó después del último mensaje de Ventas (colega, respuestas del cliente, avisos y gancho); el resumen de remarketing queda como contexto (`[HANDOFF_REMARKETING]`). Un mensaje que también llegó por señal (antes, durante o después de la lectura, o con otro traspaso de la misma corrida) se contesta una sola vez, y lo que el cliente le escribió a remarketing va antes de lo que escribió después.
- Si el turno trae lo que escribió el cliente y el modelo contesta `NO_MESSAGE`, SHALL haber UNA ronda más con la nota de que el cliente espera respuesta (`contract_policy_of(..., customer_waits=True)`).
- Sin mensaje del cliente al final del chat, el turno del traspaso sigue como antes (encuadre, `NO_MESSAGE` permitido). Si la lectura falla, también. El V1 no cambia.

#### Scenario: El cliente contesta al gancho después de que un colega lo atendió (caso del 2026-10-16)

- GIVEN el chat: la última respuesta de Ventas, mensajes del colega y del cliente, el gancho de remarketing y el «Si» del cliente
- WHEN remarketing le pasa el chat a Ventas
- THEN el turno de Ventas es «Si» con la nota adelante: lo que dijo el colega, lo que le contestó el cliente y el gancho
- AND si el modelo contesta `NO_MESSAGE`, tiene una ronda más y el cliente recibe la respuesta

#### Scenario: Traspaso sin mensaje del cliente

- GIVEN remarketing pasa el chat sin que el cliente haya escrito después del último mensaje
- THEN el turno es el encuadre del traspaso y `NO_MESSAGE` sigue suprimiendo el envío

#### Scenario: El mensaje llega también por señal

- GIVEN el «Si» ya entró en el turno del traspaso
- WHEN llega por señal el mismo mensaje (mismo wamid)
- THEN no hay un segundo turno para él

### Requirement: Las promociones son cupones y categorías de promoción (2026-11-12)

`list_promotions` SHALL devolver, además de los cupones vigentes, las
categorías del catálogo que el operador marcó como promoción en Medusa
(`categories`: nombre y cuántos productos), y su resumen MUST pedir mostrarlas
con `present_products(category="<nombre>")` sin sumar un descuento (el precio
es el del catálogo). El resumen MUST decir que no hay promociones solo cuando
no hay cupones NI categorías de promoción. Si los cupones no se pueden leer,
las categorías igual se ofrecen; si el catálogo no se puede leer, la respuesta
de los cupones queda como antes.

#### Scenario: «¿Cuáles son las promociones navideñas?» sin cupones navideños

- GIVEN la categoría «Promociones Navideñas» marcada como promoción y ningún cupón vigente
- WHEN el bot llama `list_promotions`
- THEN el resultado trae `categories: [{name: "Promociones Navideñas", products: 6}]`
- AND el resumen pide `present_products(category="Promociones Navideñas")` y no dice «no hay promociones»

#### Scenario: Sin cupones ni categorías de promoción

- GIVEN ningún cupón vigente y ninguna categoría marcada
- WHEN el bot llama `list_promotions`
- THEN el resumen dice que no hay promociones, como antes

### Requirement: La oferta del cupón de la campaña, con su fecha límite (2026-10-20)

Cuando el episodio tiene guion de campaña (`sales_campaign`) con `cupon`, el
ingest SHALL leer el cupón en Medusa (hasta 3 s; si no responde, el turno
sigue sin oferta) y ofrecerlo solo si está vigente, sin condiciones que el bot
no puede cumplir (colecciones, etiquetas, variantes, mínimo de compra, cupo
por unidad, un descuento fijo por ítem, o productos que no cubren los de la
campaña) y, si es de primera compra, solo a quien no ha comprado (la regla de
`list_promotions`: un pedido de prueba o cancelado no cuenta; si Medusa no
responde, no se ofrece). La fecha
que dice el bot MUST ser la del cupón en Medusa (último día = `ends_at` menos
un día, hora de Bogotá) y solo si vence en 45 días o menos; sin una fecha
que pueda decir, la nota MUST prohibir mencionar fechas, escasez o cupos.
Cuando el cliente aplazó desde nuestra última respuesta («te aviso», «hay
tiempo»; lo lee Jev con `compra`), aunque después haya escrito algo sin señal
de compra («Feliz día»), el guion SHALL pedir contar la oferta en la
respuesta breve, una vez por episodio y por fecha (`sales_campaign_offer`); ya
dicha, solo se repite si el cliente pregunta por descuentos. El aplazamiento
lo guarda `last_inbound_deferral`: una compra lo borra y una respuesta nuestra
lo deja atrás. El resumen del traspaso de remarketing («[EL CLIENTE APLAZÓ]»)
lee el mismo aplazamiento; las guardas del cierre siguen leyendo solo el
último mensaje.
Con un cupón ya aplicado, o mientras el turno lo atiende el remarketing, no se
ofrece. El turno de traspaso de remarketing a Ventas MUST llevar el guion de
la campaña y, con ese aplazamiento, la oferta (`read_order_draft_note`, la
misma regla que el ingest en `use_cases/campaign_turn.py`).

#### Scenario: «Lo pienso y te aviso» con el cupón vigente hasta el 31 de octubre

- GIVEN un episodio de la campaña `velitas-7-dic` y su cupón del 5 % con `ends_at` el 1 de noviembre a las 00:00 de Bogotá
- WHEN el cliente aplaza la compra
- THEN la nota pide contar en esa misma frase el 5 % «hasta el 31 de octubre», una sola vez
- AND un segundo aplazamiento en el mismo episodio no la repite

#### Scenario: El operador mueve la fecha al 15 de noviembre

- WHEN el operador cambia el «hasta» del cupón en Marketing → Cupones
- THEN el bot dice la fecha nueva sin deploy, y como es otra fecha la puede decir otra vez

#### Scenario: Aplaza contestando a un toque de remarketing (2026-10-21)

- GIVEN el toque 2 de remarketing de una conversación de la campaña
- WHEN el cliente contesta «No gracias voy a esperar» y, 6 s después, «Feliz día y bendiciones»
- AND remarketing le pasa la conversación a Ventas
- THEN el turno de traspaso trae el guion con la oferta «hasta el 31 de octubre» y queda marcada como dicha
- AND si el segundo mensaje entró ya con Ventas, el guion de ese mensaje la trae (una sola vez entre los dos)

#### Scenario: Sin anuncio, la foto de la caja y «Luego te aviso» (2026-10-21)

- GIVEN una conversación que empezó con «Hola», sin anuncio
- WHEN el cliente manda la foto de la caja cuadrada (el sistema la reconoce), nombra «velas de deseos cuadradas» o abre su ficha en el catálogo
- THEN la conversación queda en la campaña (`sales_campaign`) y el turno trae su guion
- AND si después escribe «Luego te aviso», el guion trae la oferta
- AND sus pedidos anteriores de prueba o cancelados no le quitan el cupón de primera compra

#### Scenario: Llega por otra campaña y termina hablando de las velitas (2026-10-21)

- GIVEN un episodio marcado con otra campaña (por su anuncio o su producto)
- WHEN el cliente nombra «velas de deseos cuadradas», manda su foto o abre su ficha
- THEN el episodio pasa a `velitas-7-dic` y el guion es el de las velitas
- AND si después aplaza, el guion trae la oferta de VELITAS5
- AND si vuelve a nombrar un producto de la primera campaña, vuelve a esa

#### Scenario: Después de aplazar, el cliente compra o ya le respondimos

- WHEN tras el aplazamiento el cliente escribe «sí, quiero el combo», o nosotros ya le respondimos
- THEN no se le ofrece el cupón por ese aplazamiento

### Requirement: El perfil «interesado sin compra» (2026-10-20)

El ingest SHALL marcar `profile_tags.interesado_sin_compra` (`first_at_ms`,
`at_ms`, `episode_id`, `source`, `campaign`) cuando la lectura de este mensaje
muestra intención de compra (Jev con `compra`: eligió, dio datos o aplazó con
confianza de 0,7 o más; o la decisión final es una afirmación o un
aplazamiento) o el episodio tiene un pedido a medias. MUST NOT marcar un
episodio con su pedido ni uno de posventa (`after_order`, o el anterior cerró
con su pedido hace 30 días o menos). Preguntar el precio no es intención. Si
un humano toma la conversación mientras se esperaba a Jev y el mensaje rotó
el episodio, la marca se descarta con el episodio.

#### Scenario: «Ya te transferí» después de comprar

- GIVEN el episodio anterior cerró con su pedido hace 2 días
- WHEN el cliente vuelve a escribir y Jev lee `da_datos`
- THEN el perfil no se marca y la campaña del 5 % no le llega

### Requirement: Envío gratis desde N cajas de una campaña (2026-10-20)

Cuando un pedido lleva `envio_gratis_desde_cajas` cajas o más de los productos
de una campaña vigente (se pueden mezclar), el sistema SHALL cobrar el pedido
entero sin envío, aunque lleve otros productos; los otros productos no suman
para llegar al mínimo (operador: «ya sean las 6 cajas más otras velitas; lo que
no puede ser gratis es 6 productos de otros sin las 6 cajas»):
`present_order_confirmation`, `register_order` y las puertas sin LLM
(«Crear pedido» del dashboard y la app, el resumen del operador) usan la misma
regla (`sales_campaigns.free_shipping_for`, por el contenido del pedido y no
por la conversación) y MUST rechazar con `shipping_mismatch` otro envío que $0
(con la instrucción exacta al modelo). Con menos cajas, el envío es la tarifa
mínima publicada como siempre y un $0 se rechaza. El pedido lleva la marca
`free_shipping` hasta Medusa (`hubara_free_shipping`) y el reintento de la
reconciliación la conserva. La tarjeta del pedido dice «Envío: gratis (6
cajas o más)» y el total (también con contra entrega, sin envío por
confirmar). En una conversación de la campaña, la tarjeta de tarifas suma el
gancho al final; el texto siempre sale del código, nunca de los parámetros del
intent. El verificador de cifras explica hasta 20 unidades por línea.

#### Scenario: 3 onduladas + 3 cuadradas contra entrega

- GIVEN la campaña `velitas-7-dic` con `envio_gratis_desde_cajas: 6`
- WHEN el bot confirma 3 cajas onduladas y 3 cuadradas con contra entrega
- THEN la tarjeta dice «Envío: gratis (6 cajas o más)» y «Total a pagar al recibir: $142.500 COP»
- AND `register_order` registra `shipping_cop = 0`, `total_cop = 142500` y la marca de envío gratis

#### Scenario: 5 cajas con envío $0

- WHEN el bot pasa `shipping_cop = 0` con 5 cajas
- THEN el resumen y el registro lo rechazan (`shipping_mismatch`) con las tarifas publicadas

#### Scenario: 6 cajas y otro producto

- GIVEN un pedido con 6 cajas onduladas y una Trilogía del Terror
- THEN el envío del pedido entero es $0 y el total es el de los productos

#### Scenario: 6 productos sin las 6 cajas

- GIVEN un pedido con 2 cajas cuadradas y 4 Trilogías del Terror (o 6 Trilogías)
- THEN el envío es la tarifa mínima publicada y un $0 se rechaza (`shipping_mismatch`)

### Requirement: Una tarjeta que no salió, el turno siguiente lo sabe (2026-10-23)

Las tools de UI le responden al modelo al encolar («Producto enviado al cliente: …»); el envío real lo
hace el flush al final del turno. Caso de la celda local de Acktos (el mismo motor): la foto de un
producto tenía una URL `http`, el cliente de WhatsApp la rechazó, no salió nada y en el turno siguiente
el bot le dijo al cliente «Por ahora solo tengo esa foto…» como si la hubiera visto. El fallo quedaba
en `ui_intents_failures` y nadie lo leía.

Todo envío del flush que no llega al cliente (el envío lanza, Meta lo rechaza, no hay nada que mandar
o no llega una página de la lista de respaldo) SHALL quedar como aviso pendiente, en palabras
(`metadata.json[undelivered_ui_intents]`, `use_cases/undelivered_cards.py`). El contexto del turno
siguiente (`build_prompt`) MUST decir qué no le llegó al cliente, en lenguaje llano y sin el error
técnico, una sola vez: también si una ráfaga reinicia ese turno, y el flush del final de ese turno lo
borra. Un aviso que ningún turno cerró (turno de abandono, LLM caído) vence a las 24 h. Lo que manda
el operador desde la app no es aviso: la app ya le responde `send_failed` y el bot no lo prometió.
Marcar el aviso es de mejor esfuerzo: un vault que no deja escribir no tumba el turno. Los avisos del
log `flush_ui_intents.dispatch_failed` y `flush_ui_intents.send_failed` llevan la sesión, el tipo y el
error en el mensaje (el puente a loguru no imprime los `extra`).

No es una capacidad del motor de decisiones: es un hecho que el flush conoce con certeza (un hecho se
arregla donde vive el dato; no se le pregunta a Jev). Tampoco es el detector de promesas: la tool sí
corrió y la falla ocurre después del turno.

#### Scenario: La foto del producto no sale (caso de la celda local)

- GIVEN el bot llamó `present_product_detail` y la foto tiene una URL `http`
- WHEN el flush la intenta enviar y el cliente de WhatsApp la rechaza
- THEN el contexto del turno siguiente dice que la foto del producto «Vela Cruz de Vida» no le llegó al cliente
- AND el log dice `flush_ui_intents.dispatch_failed session=… kind=product_detail error=ValueError('image: link debe ser HTTPS público')`

#### Scenario: Una sola vez, aunque el turno se reinicie

- GIVEN el turno siguiente vio el aviso y una ráfaga del cliente lo reinicia
- THEN el turno reiniciado lo vuelve a ver
- AND después del flush del final de ese turno, el turno de después ya no lo ve

#### Scenario: Una página de la lista que no llegó

- GIVEN la lista de respaldo sale en 3 páginas y la 2 no llega
- THEN el contexto del turno siguiente dice que no le llegó la página 2 de 3 de la lista de productos

### Requirement: El comprobante de pago se revisa en sombra contra el pedido (2026-11-12)

Cuando el cliente manda un comprobante de pago (foto o PDF), el sistema SHALL
anotar qué diría Colossus al compararlo con el pedido: `coincide`,
`no_coincide` (con motivo `monto`, `fecha_vieja`, `cuenta_destino` o
`repetido`), `ilegible` o `sin_pedido`. Es sombra: el mensaje al cliente y el
relevo al equipo (`PAYMENT_VERIFICATION_PENDING`) MUST salir igual que sin el
veredicto, y una falla al anotarlo MUST NOT frenarlos. El total del pedido sale
de `OrderFacts`. La fila guarda solo códigos
(`<sesión>/evals/receipt_checks.jsonl`); de lo leído en el comprobante no se
escribe nada, y de la cuenta de destino la visión solo entrega los últimos 4
dígitos. Un comprobante nunca prueba un pago: el equipo sigue confirmándolo en
la cuenta. El informe del Estratega (`sales_eval/strategy.py`, sección
`comprobantes`) cruza el último veredicto de cada pedido con lo que el equipo
hizo (pagado o cancelado) y solo da el porcentaje con 40 pedidos comparados o
más. Un PDF queda `ilegible` (no pasa por visión, decisión 2026-09-01).

El pedido contra el que se compara es el del último episodio o, si ese está
abierto y sin pedido (el comprobante abrió un episodio nuevo), el del anterior;
solo si cerró con pedido en los últimos 30 días y el pedido todavía espera el
pago (ni pagado, ni entregado, ni cancelado). Si no, `sin_pedido`; si había
pedido pero no se pudieron leer sus datos, `sin_pedido` con motivo
`pedido_no_leido`. Un `coincide` dice además su evidencia: `completa` (monto,
cuenta del negocio y fecha reciente a la vista) o `parcial` (solo el monto).

#### Scenario: Comprobante que coincide

- GIVEN un pedido registrado por $84.000 y un comprobante de hoy por $84.000 a una cuenta del negocio
- WHEN el cliente lo manda
- THEN recibe el mismo «Recibimos tu comprobante» y la conversación pasa al equipo como siempre
- AND queda anotado `coincide`

#### Scenario: Comprobante que no cuadra

- GIVEN el mismo pedido y un comprobante por otro monto, de hace 10 días, a otra cuenta o con una referencia ya usada en otro pedido
- THEN queda anotado `no_coincide` con su motivo
- AND el cliente y el equipo ven lo mismo que hoy

#### Scenario: El comprobante abre un episodio nuevo

- GIVEN un pedido recién registrado (su episodio cerró esperando el pago) y el bot atendiendo
- WHEN llega la foto del comprobante y el ingest abre un episodio nuevo
- THEN el veredicto se compara con ese pedido y queda anotado en el episodio del pedido

#### Scenario: Anotar falla

- GIVEN que no se puede leer el pedido o escribir la fila
- THEN el relevo y el mensaje salen igual

### Requirement: Tienda de vacaciones (2026-12-24)

Mientras `VACATION_UNTIL` (el día del regreso, `tenants.<t>.vacation.until` en
Terraform) esté en el futuro, el bot de ventas MUST NOT tomar el turno: quien
escribe recibe `VACATION_MESSAGE` (con `{fecha}` cambiada por ese día), como
aviso y sin LLM ni Jev, a lo sumo una vez cada 24 h por cliente. El mensaje del
cliente MUST quedar en el chat: el texto, la transcripción de la nota de voz, y
la foto o el PDF guardados sin leerlos. No abre episodio, no programa la
reactivación y no cambia la ruta ni la etiqueta. El origen (anuncio, web) y la
baja de marketing se guardan como siempre; la calificación de un pedido sigue
su camino. El día del regreso, a las 00:00 de Bogotá, el aviso se apaga solo.
Una fecha que no se entiende o un texto vacío no cierran la tienda.

#### Scenario: Un cliente escribe con la tienda cerrada

- GIVEN `VACATION_UNTIL=2027-01-25`
- WHEN un cliente pregunta por una vela el 28 de diciembre
- THEN recibe el aviso con «25 de enero de 2027» y su pregunta queda en el chat
- AND el workflow de ventas no se despierta

#### Scenario: Vuelve a escribir el mismo día

- THEN su mensaje queda en el chat y no recibe el aviso otra vez

#### Scenario: WhatsApp rechaza el aviso

- THEN el próximo mensaje del cliente lo intenta de nuevo

#### Scenario: La nota de voz no se pudo transcribir

- THEN el chat dice que hubo una nota de voz y el cliente recibe el aviso, no «¿me lo escribes?»

#### Scenario: El cliente pide la baja

- WHEN escribe «NO MÁS»
- THEN queda dado de baja y no recibe el aviso

#### Scenario: Llega el día del regreso

- WHEN un cliente escribe el 25 de enero de 2027 a las 00:00 de Bogotá
- THEN lo atiende el bot de ventas, sin aviso
