# uptime-monitor

[English](README.md) · **Español**

[![CI](https://github.com/aleeacoosta-maker/uptime-monitor/actions/workflows/ci.yml/badge.svg)](https://github.com/aleeacoosta-maker/uptime-monitor/actions/workflows/ci.yml)
![Versión](https://img.shields.io/badge/versión-0.3.0-3e63dd)
[![Licencia: MIT](https://img.shields.io/badge/licencia-MIT-30a46c)](LICENSE)
![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14-3776AB?logo=python&logoColor=white)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
![mypy: strict](https://img.shields.io/badge/mypy-strict-1f5082)

![Dashboard de uptime-monitor](docs/assets/dashboard.png)

**uptime-monitor** es un servicio personal de monitorización de disponibilidad: comprueba tus
webs y APIs de forma asíncrona, guarda el histórico en SQLite, te avisa por **Discord, Telegram
o email** cuando algo se cae (y cuando vuelve) y expone un **dashboard web**, una **API REST** y
**métricas Prometheus**. También vigila **tus equipos** (una ZimaBlade, un NAS, una Raspberry Pi):
CPU, RAM, discos y temperatura leídos de [Glances](https://github.com/nicolargo/glances). Un solo
proceso, sin dependencias externas de infraestructura.

## Características

- **Checks HTTP/HTTPS asíncronos** con `httpx`: código HTTP esperado, *keyword* opcional en el
  cuerpo, latencia en ms y caducidad del certificado TLS leída del propio socket.
- **Cero falsos positivos, cero spam**: reintentos con *backoff* exponencial dentro de cada check
  + umbral de fallos consecutivos antes de declarar `DOWN`. Una alerta al caer, una al recuperarse.
- **Duración exacta del incidente** en la alerta de recuperación (desde el primer fallo).
- **Alertas de certificado SSL** próximo a expirar, con *cooldown* de 24 h por servicio.
- **Resistente a reinicios**: incidentes abiertos y *cooldowns* se reconstruyen desde SQLite, así
  que reiniciar no duplica alertas ni pierde la hora real de inicio de la caída.
- **Notificaciones en paralelo y aisladas**: si un canal falla o se cuelga, los demás se envían igual.
- **SQLite en modo WAL** con migraciones versionadas, índices y retención automática.
- **Dashboard moderno y responsivo** (HTML/CSS/JS sin *build step* ni dependencias externas):
  tema oscuro/claro, estado en tiempo real, uptime 24 h / 7 d / 30 d, gráfica de latencia de los
  últimos checks con tooltip, barras por hora, cronología de incidentes, búsqueda y filtros (`/`
  para buscar), y favicon y título de pestaña que cambian a rojo cuando algo se cae.
- **Webs que se añaden y se quitan desde el dashboard**: el botón **+** añade una web y la papelera
  la quita, sin reiniciar. Los cambios se guardan en `config.yaml`.
- **Equipos con Glances**: CPU, RAM, temperatura y cada disco de tu servidor casero, con gráfica de
  24 h y avisos cuando algo pasa de su límite (o cuando el equipo deja de responder). Los avisos
  necesitan varias lecturas seguidas y tienen margen de vuelta, así que un pico suelto no molesta.
- **Gadget para [PhoneBox](https://github.com/ersinkoc/phonebox)**: el estado en vivo en el panel
  de escritorio de un móvil viejo, con plugin incluido.
- **Observabilidad**: `/metrics` en formato Prometheus, `/health` para orquestadores y logs
  estructurados (`LOG_FORMAT=json`).
- **Seguro por defecto**: API en `127.0.0.1`, secretos solo en `.env` (enmascarados y nunca
  impresos en logs), CSP estricta, contenedor *non-root* y de solo lectura.
- **Calidad**: `mypy --strict`, `ruff`, 300+ tests y CI en GitHub Actions.

## Arquitectura

```mermaid
flowchart LR
    YAML[/config.yaml/] --> CLI
    ENV[/.env/] --> CLI
    CLI["cli.py<br/>run · status · check-once · validate-config"] --> SCH

    subgraph proceso["Proceso único (asyncio)"]
        SCH["scheduler.py<br/>Monitor · graceful shutdown"]
        CHK["core/checker.py<br/>httpx · Semaphore · backoff · SSL"]
        EVA["core/evaluator.py<br/>máquina de estados pura"]
        GLC["core/glances.py<br/>cliente de Glances"]
        HEV["core/host_evaluator.py<br/>límites con histéresis"]
        DISP["notifications/dispatcher.py"]
        API["api/app.py<br/>FastAPI + uvicorn"]
    end

    SCH --> CHK
    CHK -->|HTTP/S| TARGET(("Servicios<br/>monitorizados"))
    CHK -->|CheckResult| SCH
    SCH <-->|estado · transiciones · alertas| EVA
    SCH --> GLC
    GLC -->|REST :61208| HOSTS(("Equipos<br/>con Glances"))
    SCH <-->|avisos de CPU · RAM · disco| HEV
    SCH --> DB[("storage/repository.py<br/>SQLite · WAL")]
    SCH --> DISP
    DISP --> DC[Discord]
    DISP --> TG[Telegram]
    DISP --> EM[Email SMTP]
    SCH -->|resumen cada 15 s| PB["PhoneBox<br/>/api/push"]
    DB --> API
    API --> DASH["Dashboard /"]
    API --> REST["/api/status"]
    API --> PROM["/metrics · /health"]
```

Cada ciclo de un servicio sigue siempre el mismo camino:
**check → persistir → evaluar → notificar**. El `evaluator` es una función pura (sin I/O ni reloj),
por lo que todas las reglas de negocio se prueban con tests unitarios triviales.

```mermaid
stateDiagram-v2
    [*] --> UNKNOWN
    UNKNOWN --> UP: primer check correcto (sin alerta)
    UNKNOWN --> DOWN: failure_threshold checks fallidos
    UP --> DOWN: failure_threshold checks fallidos seguidos · alerta 🔴
    DOWN --> UP: recovery_threshold checks correctos · alerta 🟢 con duración
```

<details>
<summary>Estructura del proyecto</summary>

```
src/uptime_monitor/
├── cli.py                  # punto de entrada: run · status · check-once · validate-config
├── config.py               # Settings (.env) + AppConfig (config.yaml) con Pydantic
├── scheduler.py            # Monitor: un bucle por servicio, retención y graceful shutdown
├── http_client.py          # fábrica de httpx.AsyncClient (timeouts y headers explícitos)
├── logging_setup.py        # logs texto / JSON
├── domain/models.py        # ServiceConfig, CheckResult, ServiceStatus, Incident, StateTransition...
├── domain/hosts.py         # HostConfig, límites, HostSample (lectura de Glances), avisos activos
├── core/
│   ├── checker.py          # checks HTTP asíncronos con reintentos y backoff
│   ├── evaluator.py        # transiciones de estado puras (anti falsos positivos / anti spam)
│   ├── glances.py          # cliente de la API de Glances (v4, v5 y v3) y lectura tolerante
│   ├── host_evaluator.py   # avisos de equipos: sin respuesta y límites con histéresis
│   └── reporting.py        # resúmenes por servicio y por equipo para la API y el CLI
├── storage/repository.py   # SQLite: checks, incidentes, lecturas de equipos, uptime, p95, retención
├── notifications/          # interfaz Notifier (Strategy) + Discord, Telegram, Email, dispatcher
├── integrations/phonebox.py  # envío del estado al agente de PhoneBox
└── api/                    # FastAPI, esquemas, métricas Prometheus, uvicorn embebido, dashboard

integrations/phonebox/uptime-monitor/   # plugin de PhoneBox (gadget del panel)
scripts/build_phonebox_plugin.py        # comprueba el plugin y genera su .zip
scripts/windows/                        # arranque con doble clic (iniciar.cmd) e icono
```

</details>

## Inicio rápido

### Local con [uv](https://docs.astral.sh/uv/)

```bash
git clone https://github.com/aleeacoosta-maker/uptime-monitor.git
cd uptime-monitor
uv sync                                  # crea .venv e instala dependencias (incluye dev)
cp config.example.yaml config.yaml       # qué monitorizar
cp .env.example .env                     # secretos y ajustes (opcional)

uv run uptime-monitor validate-config    # comprueba la configuración
uv run uptime-monitor check-once         # una ronda de prueba
uv run uptime-monitor run                # monitor + dashboard en http://127.0.0.1:8080
```

> En Windows (PowerShell) usa `Copy-Item` en lugar de `cp`.

### Windows con doble clic

[`scripts/windows/iniciar.cmd`](scripts/windows/iniciar.cmd) hace todo lo anterior. Si no hay `config.yaml`, lo crea a partir del ejemplo. Después valida la configuración, arranca el monitor y abre el dashboard cuando la API responde en `/health`. Puedes crearle un acceso directo en el escritorio con el icono [`scripts/windows/uptime-monitor.ico`](scripts/windows/uptime-monitor.ico). Necesita Python 3.12+ y uv (`pip install uv`). Para pararlo, cierra la ventana.

### Docker Compose

```bash
cp config.example.yaml config.yaml
cp .env.example .env
docker compose up -d --build
docker compose ps                        # STATUS debe pasar a "healthy"
docker compose logs -f                   # logs JSON
```

El dashboard queda en <http://127.0.0.1:8080>. La base de datos vive en el volumen `uptime-data`
y el contenedor corre como usuario sin privilegios, con sistema de ficheros de solo lectura y
todas las *capabilities* eliminadas.

> `config.yaml` debe existir **antes** de `docker compose up`: si no, Docker crearía un
> directorio vacío con ese nombre.

## Configuración

### `config.yaml`: qué se monitoriza

```yaml
monitor:
  concurrency: 10               # peticiones simultáneas como máximo
  retention_days: 90            # días de histórico que se conservan
  host_retention_days: 7        # días de lecturas de equipos (una cada 30 s ocupa más)
  ssl_alert_cooldown_hours: 24

defaults:                       # heredados por todos los servicios
  interval_seconds: 60
  timeout_seconds: 10
  retries: 2
  failure_threshold: 1

services:
  - name: mi-web
    url: https://example.com
    keyword: "Example Domain"
  - name: mi-api
    url: https://api.example.com/health
    expected_status: [200, 204]
    failure_threshold: 2
    headers:
      Authorization: "Bearer solo-si-es-un-token-de-solo-lectura"
```

| Campo | Por defecto | Descripción |
|---|---|---|
| `name` | — | Identificador único (aparece en alertas, API y métricas). |
| `url` | — | URL `http://` o `https://`. |
| `method` | `GET` | `GET` o `HEAD` (`HEAD` no admite `keyword`). |
| `expected_status` | `[200]` | Códigos HTTP considerados correctos. |
| `keyword` | — | Texto que debe aparecer en el cuerpo (se leen como máximo 1 MiB). |
| `interval_seconds` | `60` | Frecuencia del check (mínimo 5). |
| `timeout_seconds` | `10` | Límite duro de cada intento. Nunca hay timeouts infinitos. |
| `retries` | `2` | Reintentos dentro de un check con *backoff* exponencial. |
| `backoff_base_seconds` | `0.5` | Espera antes del primer reintento (se duplica, máx. 30 s). |
| `failure_threshold` | `1` | Checks fallidos consecutivos para declarar `DOWN`. |
| `recovery_threshold` | `1` | Checks correctos consecutivos para volver a `UP`. |
| `follow_redirects` | `true` | Seguir redirecciones. |
| `ssl_expiry_warning_days` | `14` | Avisar si el certificado expira antes (0 = desactivado). |
| `headers` | `{}` | Cabeceras adicionales de la petición. |

Valídalo siempre antes de desplegar: `uptime-monitor validate-config` (sale con código `2` si hay
errores y nunca imprime valores de secretos).

La lista `services` puede estar vacía (`services: []`). Las webs se pueden añadir después desde el
dashboard.

#### Añadir y quitar webs desde el dashboard

- **Añadir:** pulsa la tarjeta **+**, escribe la dirección (`ejemplo.com` vale: se completa con
  `https://`) y, si quieres, un nombre. Si no lo pones, se toma de la dirección.
- **Quitar:** pulsa la papelera de su tarjeta. Se borra también su historial.

El monitor empieza o deja de vigilar la web en el momento, sin reiniciar. El cambio se guarda en
`config.yaml`: la web nueva hereda `defaults` y el resto del archivo se conserva tal cual, con sus
comentarios. Solo se reescribe el bloque `services:`, así que los comentarios *dentro* de ese bloque
se pierden. Si editas el archivo a mano, los cambios se leen antes de cada escritura y no se pisan.

Por seguridad, la API **solo acepta estos cambios desde el propio dashboard y en esta máquina**:

- la conexión y la cabecera `Host` deben ser de *loopback* (`127.0.0.1`, `::1` o `localhost`), lo
  que también frena el *DNS rebinding*;
- la petición debe venir del mismo origen que el dashboard (`Origin` y `Sec-Fetch-Site`), de modo
  que otra web abierta en tu navegador no puede añadir ni borrar nada.

Si la API se abre desde otra máquina, el dashboard sigue funcionando, pero sin botones de edición.
En Docker Compose la edición viene desactivada (`UPTIME_API_READ_ONLY=true`), porque `config.yaml`
se monta en solo lectura: ahí las webs se cambian en el archivo y se reinicia el contenedor. Para
quitar los botones también en local, usa `UPTIME_API_READ_ONLY=true`.

### Equipos (ZimaBlade, NAS, Raspberry Pi…) con Glances

Además de comprobar webs, uptime-monitor puede leer cómo va un equipo de tu red: **CPU, RAM,
temperatura y uso de cada disco**. Los datos salen de [Glances](https://github.com/nicolargo/glances),
un monitor de sistema que publica todo eso en una API REST en el puerto `61208`.

1. **Instala Glances en el equipo.** En ZimaOS o CasaOS está en la tienda de apps (*App Store →
   Glances*): se instala con un clic y ya arranca en modo web en el puerto `61208`. En otro Linux:
   `docker run -d --restart=always -p 61208:61208 -e GLANCES_OPT="-w" --pid host -v /var/run/docker.sock:/var/run/docker.sock:ro nicolargo/glances:latest-full`
   o `pipx install 'glances[web]'` y `glances -w`.
2. **Comprueba que responde** desde el PC del monitor: abre `http://<IP-del-equipo>:61208` y debes
   ver el panel de Glances.
3. **Añádelo a `config.yaml`** y reinicia el monitor:

   ```yaml
   hosts:
     - name: zimablade
       url: http://192.168.1.50:61208
   ```

4. Valídalo con `uptime-monitor validate-config`: lista el equipo con sus límites.

El dashboard muestra una sección **Equipos** encima de los servicios, con una tarjeta por equipo:
barras de CPU, RAM y temperatura, una barra por disco (usado / total) y la gráfica de CPU y RAM de
las últimas 24 h. Cada barra cambia a ámbar cerca del límite y a rojo al pasarlo.

| Campo | Por defecto | Descripción |
|---|---|---|
| `name` | — | Identificador único (no puede coincidir con el de un servicio). |
| `url` | — | Dirección de Glances: `http://<IP>:61208`. Sin usuario ni contraseña en la URL. |
| `interval_seconds` | `30` | Cada cuánto se lee (5–3600). |
| `timeout_seconds` | `5` | Límite de toda la lectura (máx. 60). |
| `failure_threshold` | `2` | Lecturas fallidas seguidas para avisar de que no responde. |
| `username` | `glances` | Usuario si Glances pide contraseña (`glances -w --password`). |
| `password_env` | — | **Nombre** de la variable de `.env` con la contraseña, nunca la contraseña. |
| `disks` | todos | Puntos de montaje o dispositivos que mostrar, p. ej. `["/", "/dev/sda1"]`. Aquí también valen particiones pequeñas. |
| `limits.cpu_percent` | `90` | Aviso si la CPU pasa de este %. `null` lo desactiva. |
| `limits.memory_percent` | `90` | Igual para la RAM. |
| `limits.disk_percent` | `90` | Igual para cada disco. |
| `limits.temperature_c` | `80` | Igual para la temperatura más alta, en °C. |
| `limits.samples` | `3` | Lecturas seguidas por encima del límite antes de avisar de CPU, RAM o temperatura. |

Con contraseña:

```yaml
hosts:
  - name: nas
    url: http://192.168.1.60:61208
    username: glances
    password_env: NAS_GLANCES_PASSWORD   # y en .env: NAS_GLANCES_PASSWORD=...
    disks: ["/", "/mnt/DATA"]
    limits:
      temperature_c: 70
      disk_percent: 85
```

**Cuándo avisa.** Por los mismos canales que las webs (Discord, Telegram, email):

- 🔴 **No responde** tras `failure_threshold` lecturas fallidas (apagado, sin red o Glances parado)
  y 🟢 cuando vuelve, con el tiempo que estuvo sin responder.
- 🟠 **Pasa de un límite**: la CPU, la RAM o la temperatura tras `limits.samples` lecturas seguidas
  por encima (un pico suelto no cuenta); un disco, en cuanto se pasa. 🟢 cuando vuelve a estar
  bien, con margen: la CPU tiene que bajar 10 puntos por debajo del límite, la RAM y la temperatura
  5 y los discos 2, para que un valor que baila justo en el límite no mande un aviso cada minuto.

Los avisos activos se guardan en SQLite: reiniciar el monitor no los repite. Las lecturas se
guardan `host_retention_days` días (7 por defecto).

**Discos.** Se muestra cada disco real una vez: sin sistemas de archivos virtuales, sin la imagen
del sistema (`squashfs`, siempre al 100 %) y sin particiones de menos de 1 GB (arranque, *overlay*…).
Si Glances corre en Docker, como la app de ZimaOS/CasaOS, el contenedor solo ve los discos del
equipo a través de los archivos que se le montan (`/etc/hosts`…); ese disco aparece con el nombre
de su dispositivo, por ejemplo `/dev/sda1`. Del sistema se muestra el kernel (`Linux 6.18.9`),
porque la distribución que informa Glances es la de su contenedor.
Se aceptan las API v4, v5 y v3 de Glances; la versión se detecta sola y se vuelve a detectar si
actualizas Glances.

### `.env`: ajustes de ejecución y secretos

| Variable | Por defecto | Descripción |
|---|---|---|
| `UPTIME_CONFIG_PATH` | `config.yaml` | Ruta del fichero de configuración. |
| `UPTIME_DB_PATH` | `data/uptime.db` | Ruta de la base de datos SQLite. |
| `UPTIME_API_HOST` | `127.0.0.1` | *Bind* de la API (en Docker es `0.0.0.0` dentro del contenedor). |
| `UPTIME_API_PORT` | `8080` | Puerto de la API. |
| `UPTIME_API_READ_ONLY` | `false` | `true` quita el botón **+** y las papeleras del dashboard; la API rechaza los cambios con `403`. |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`. |
| `LOG_FORMAT` | `text` | `text` para desarrollo, `json` para producción. |
| `PHONEBOX_URL` | — | Agente de PhoneBox (`http://127.0.0.1:8765`). Activa el [gadget de PhoneBox](#gadget-para-phonebox). |
| `PHONEBOX_KEY` | `uptime-monitor` | Clave del valor enviado: `uptime-monitor` o `uptime-monitor.<nombre>`. |
| `PHONEBOX_INTERVAL_SECONDS` | `15` | Cada cuántos segundos se envía el estado (5–3600). |

Un canal de notificación **se activa solo cuando sus variables están definidas**.

## Notificaciones

Las alertas incluyen URL, motivo / código HTTP, latencia y marca de tiempo UTC; la de
recuperación añade la duración exacta de la caída.

### Discord

1. En tu servidor: **Ajustes del servidor → Integraciones → Webhooks → Nuevo webhook**.
2. Elige el canal, copia la URL y añádela a `.env`:

   ```dotenv
   DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/<id>/<token>
   ```

Las alertas llegan como *embeds* de color (rojo caída, verde recuperación, naranja SSL) y nunca
mencionan a `@everyone` aunque el texto lo contenga.

### Telegram

1. Habla con [@BotFather](https://t.me/BotFather), ejecuta `/newbot` y copia el token.
2. Escribe cualquier mensaje a tu bot y obtén tu `chat_id` en
   `https://api.telegram.org/bot<TOKEN>/getUpdates` (en grupos el id es negativo; para canales
   usa `@nombre_canal` con el bot como administrador).
3. Añade a `.env`:

   ```dotenv
   TELEGRAM_BOT_TOKEN=123456789:AA...
   TELEGRAM_CHAT_ID=123456789
   ```

### Email (SMTP)

TLS obligatorio: `starttls` (puerto 587) o `ssl` (puerto 465). Con Gmail u Outlook usa una
**contraseña de aplicación**.

```dotenv
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_SECURITY=starttls
SMTP_USERNAME=alertas@example.com
SMTP_PASSWORD=contraseña-de-aplicación
SMTP_FROM=Uptime Monitor <alertas@example.com>
SMTP_TO=tu@example.com,equipo@example.com
```

Se envía en texto plano + HTML.

## Gadget para PhoneBox

[PhoneBox](https://github.com/ersinkoc/phonebox) convierte un móvil viejo en un panel de
escritorio para el PC. uptime-monitor trae un plugin para tener su estado siempre a la vista ahí:
qué está caído, desde cuándo y por qué, con uptime de 24 h y latencia de cada servicio, y la CPU,
la RAM, el disco más lleno y la temperatura de cada equipo (en ámbar si pasa de un límite).

![Vista previa del gadget de PhoneBox](docs/assets/phonebox-widget.png)

*Vista previa con datos de ejemplo, renderizada fuera de PhoneBox: caídas, avisos, tema claro,
otros idiomas y tamaño mínimo.*

- Lo caído va primero, luego los equipos con avisos y después el resto. Si no cabe todo, recorta
  por el final y lo cuenta ("+3 más").
- Se adapta a cualquier tamaño, de 2×1 (solo el resumen) a una página entera.
- Sigue el tema del panel (oscuro o *white*) y su idioma: inglés, español, alemán, francés,
  italiano y portugués; los demás idiomas usan el inglés. Funciona también en árabe y persa
  (de derecha a izquierda).
- Corre en el *sandbox* de PhoneBox: sin red, sin almacenamiento, y todo el texto se escribe con
  `textContent`, así que nada de lo enviado se ejecuta como código.

**Cómo funciona.** Los plugins de PhoneBox no pueden hacer peticiones de red, así que es el
monitor quien envía cada 15 s un resumen al agente de PhoneBox (`POST /api/push/<clave>`) y el
gadget lo pinta. Cada envío lleva un `ttl`: si el monitor se para, PhoneBox descarta el dato y el
gadget muestra "Sin datos" o "Sin actualizar desde hace…" en vez de un falso "todo bien". Si
PhoneBox está cerrado, el monitor sigue funcionando y solo lo anota una vez en el log.

1. Con PhoneBox abierto en el mismo PC, añade a `.env` y arranca el monitor:

   ```dotenv
   PHONEBOX_URL=http://127.0.0.1:8765
   ```

   El log de arranque muestra `phonebox=key=uptime-monitor`.
2. En el editor de PhoneBox (<http://127.0.0.1:8765>), ve a **Settings → General → Plugins**,
   instala `phonebox-uptime-monitor-0.3.0.zip` (de las *releases*, o generado como se explica
   abajo) o elige la carpeta
   [`integrations/phonebox/uptime-monitor`](integrations/phonebox/uptime-monitor), revisa lo que
   lee (solo los valores cuya clave empieza por `uptime-monitor`) y actívalo.
3. En **Pages**, añade el widget **Uptime Monitor**. Tamaño recomendado 4×3, mínimo 2×1.

| Opción | Por defecto | Qué hace |
|---|---|---|
| Clave | `uptime-monitor` | Igual que `PHONEBOX_KEY` del monitor. Con varios monitores, usa `uptime-monitor.<nombre>` en cada uno y un widget por clave. |
| Mostrar | Servicios y equipos | O solo servicios, o solo equipos: dos widgets pueden repartírselos. |
| Mostrar también lo que funciona | sí | Si no, solo lista los problemas y dice "Todo en orden" cuando no hay. |
| Colores | Como el panel | O fuerza colores para panel oscuro o claro. |

**Generar el .zip para compartirlo.** PhoneBox no tiene tienda: los plugins se comparten como
`.zip`. Este script (solo biblioteca estándar) comprueba el plugin con las reglas de PhoneBox
—manifiesto, archivos permitidos y tamaños, traducciones completas, JavaScript ES5 sin red ni
`innerHTML`, y que no haya IPs privadas, correos ni carpetas de usuario— y crea un `.zip`
reproducible en `dist/`:

```bash
python scripts/build_phonebox_plugin.py          # dist/phonebox-uptime-monitor-0.3.0.zip + sha256
python scripts/build_phonebox_plugin.py --check  # solo comprobar
```

Los tests ejecutan las mismas comprobaciones, así que la CI falla si el plugin rompe alguna regla.
Para añadir un idioma, copia `locales/en.json`, tradúcelo manteniendo los `{marcadores}` y añade
su código a `locales` en `plugin.json`.

**Qué envía el monitor** (formato `schema: 2`): los totales (`total`, `up`, `down`), cada servicio
con `status`, `uptime_24h`, `latency_ms`, `down_since`, `reason` y `cause`, y cada equipo con `cpu`,
`memory`, `disk` (el más lleno) y `disk_mount`, `temperature` e `issues` (cada límite superado:
`kind`, `value`, `limit`, `mount`, `since`). `cause` es el motivo de la caída como dato, para
que el gadget lo escriba en el idioma del panel. Para que el envío cada 15 s sea barato, el monitor
calcula solo eso y se salta lo que solo usa el dashboard (uptime de 7 y 30 días, percentiles,
historiales): unos 9 ms por envío en vez de ~400 ms con 8 servicios y 30 días de datos.

Si tu PhoneBox no tiene **Plugins** en Settings (el sistema de plugins es reciente y necesita
Android 10 o superior), el resumen incluye también `value` y `sub`, el formato del ejemplo de
*push* de la guía de PhoneBox, así que su widget integrado de valores enviados puede mostrar
"1 caído · api-pagos" con la clave `uptime-monitor`.

PhoneBox solo acepta envíos sin clave desde el propio PC, así que para el gadget ejecuta el monitor
con uv en esa máquina: desde un contenedor Docker la petición no llega por *loopback*.

## Referencia del CLI

```text
uptime-monitor [-c CONFIG] [--db DB] <comando>
```

| Comando | Descripción | Código de salida |
|---|---|---|
| `run [--no-api] [--host H] [--port P]` | Inicia el monitor y, salvo `--no-api`, la API y el dashboard. Se detiene limpiamente con `Ctrl+C` / `SIGTERM`. | `0` parada limpia · `1` error |
| `status` | Tabla en terminal con estado, latencia (última, media y p95 24 h), uptime 24 h / 7 d / 30 d y SSL; y otra con CPU, RAM, temperatura, disco más lleno y avisos de cada equipo. | `0` |
| `check-once [-s NOMBRE ...]` | Ejecuta una ronda de checks (sin guardar ni notificar) e imprime el resultado. Ideal para CI o *cron*. | `0` todo OK · `1` algún fallo |
| `validate-config` | Valida `config.yaml` y `.env` y muestra los servicios, los equipos con sus límites y los canales activos. Falla si falta la contraseña de un equipo (`password_env`). | `0` válido · `2` inválido |

Las opciones globales `-c/--config` y `--db` tienen prioridad sobre las variables de entorno.

## API

| Método y ruta | Descripción |
|---|---|
| `GET /` | Dashboard web (se refresca cada 10 s y se pausa si la pestaña está oculta). |
| `GET /api/status?incidents=20` | Estado global, detalle por servicio, lecturas de cada equipo (`hosts`) e incidentes recientes (JSON). `editable` indica si este cliente puede añadir y quitar webs. |
| `POST /api/services` | Añade una web: `{"url": "ejemplo.com", "name": "opcional"}`. Devuelve `201`; `409` si el nombre ya existe, `422` si los datos no valen. Solo desde el dashboard local ([ver arriba](#añadir-y-quitar-webs-desde-el-dashboard)). |
| `DELETE /api/services/{nombre}` | Quita la web y su historial. Devuelve `204`, o `404` si no existe. Mismas restricciones. |
| `GET /health` | `200` si la base de datos responde, `503` si no. Lo usa el *healthcheck* de Docker. |
| `GET /metrics` | Métricas en formato de exposición de Prometheus. |
| `GET /docs` | Documentación OpenAPI interactiva. |

<details>
<summary>Ejemplo de <code>/api/status</code></summary>

```json
{
  "generated_at": "2026-12-18T10:15:00Z",
  "overall": "down",
  "services": [
    {
      "name": "mi-api",
      "url": "https://api.example.com/health",
      "status": "down",
      "last_check": {"checked_at": "2026-12-18T10:14:55Z", "success": false, "status_code": 503,
                     "latency_ms": 84.2, "error": "HTTP 503 inesperado (esperado: 200)", "attempts": 3},
      "uptime": {"last_24h": 98.611, "last_7d": 99.802, "last_30d": 99.95},
      "latency": {"last_ms": 84.2, "avg_24h_ms": 91.37, "p95_24h_ms": 140.12},
      "ssl": {"expires_at": "2027-02-11T23:59:59Z", "days_left": 55},
      "open_incident": {"id": 7, "service_name": "mi-api", "started_at": "2026-12-18T10:03:55Z",
                        "ended_at": null, "ongoing": true, "duration_seconds": 665.0,
                        "reason": "HTTP 503 inesperado (esperado: 200)"},
      "hourly_uptime": [100.0, 100.0, "…", 41.67],
      "latency_history": [88.1, 92.4, "…", null]
    }
  ],
  "hosts": [
    {
      "name": "zimablade",
      "url": "http://192.168.1.50:61208/",
      "status": "up",
      "sampled_at": "2026-12-18T10:14:58Z",
      "last_attempt_at": "2026-12-18T10:14:58Z",
      "error": null,
      "hostname": "ZimaBlade",
      "os_name": "ZimaOS 1.3.0 64bit",
      "uptime_seconds": 273906.0,
      "cpu_percent": 12.5, "cpu_cores": 4, "load_1m": 0.52,
      "memory_percent": 47.1, "memory_used_bytes": 8091468595, "memory_total_bytes": 17179869184,
      "temperature_c": 51.0, "temperature_label": "Package id 0",
      "disks": [
        {"mount": "/", "device": "/dev/mmcblk0p8", "fs_type": "ext4",
         "total_bytes": 62277025792, "used_bytes": 22870700851, "percent": 36.7},
        {"mount": "/mnt/DATA", "device": "/dev/sda1", "fs_type": "ext4",
         "total_bytes": 2000398934016, "used_bytes": 1868372603371, "percent": 93.4}
      ],
      "availability_24h": 98.6,
      "limits": {"cpu_percent": 90.0, "memory_percent": 90.0, "disk_percent": 90.0,
                 "temperature_c": 80.0},
      "alerts": [{"key": "disk:/mnt/DATA", "reason": "Disco /mnt/DATA al 93 % (límite 90 %)",
                  "since": "2026-12-18T09:40:12Z"}],
      "cpu_history": [8.4, 9.1, "… 48 tramos de 30 min", 12.5],
      "memory_history": [46.2, 46.0, "…", 47.1]
    }
  ],
  "recent_incidents": ["…"]
}
```

</details>

<details>
<summary>Métricas Prometheus</summary>

| Métrica | Etiquetas | Descripción |
|---|---|---|
| `uptime_monitor_service_up` | `service` | `1` up · `0` down · `-1` sin datos |
| `uptime_monitor_last_check_success` | `service` | Resultado del último check |
| `uptime_monitor_last_check_timestamp_seconds` | `service` | Hora del último check |
| `uptime_monitor_response_time_seconds` | `service` | Latencia del último check |
| `uptime_monitor_response_time_avg_seconds` | `service`, `window` | Latencia media (24 h) |
| `uptime_monitor_response_time_p95_seconds` | `service`, `window` | Latencia p95 (24 h) |
| `uptime_monitor_uptime_ratio` | `service`, `window` | Ratio de checks correctos (24h, 7d, 30d) |
| `uptime_monitor_incident_open` | `service` | `1` si hay un incidente abierto |
| `uptime_monitor_ssl_expiry_timestamp_seconds` | `service` | Caducidad del certificado |
| `uptime_monitor_info` | `version` | Información de la build |
| `uptime_monitor_host_up` | `host` | `1` responde · `0` no responde · `-1` sin datos |
| `uptime_monitor_host_last_sample_timestamp_seconds` | `host` | Hora de la última lectura con datos |
| `uptime_monitor_host_cpu_ratio` | `host` | Uso de CPU (0–1) |
| `uptime_monitor_host_load1` | `host` | Carga media de 1 minuto |
| `uptime_monitor_host_memory_ratio` | `host` | Uso de RAM (0–1) |
| `uptime_monitor_host_memory_used_bytes` · `_total_bytes` | `host` | RAM usada y total |
| `uptime_monitor_host_temperature_celsius` | `host` | Temperatura más alta |
| `uptime_monitor_host_uptime_seconds` | `host` | Tiempo encendido |
| `uptime_monitor_host_disk_used_ratio` | `host`, `mount` | Uso de cada disco (0–1) |
| `uptime_monitor_host_disk_size_bytes` | `host`, `mount` | Tamaño de cada disco |
| `uptime_monitor_host_alerts_active` | `host` | Avisos de límite activos |

Las métricas `uptime_monitor_host_*` solo aparecen si hay equipos en `config.yaml`.

```yaml
# prometheus.yml
scrape_configs:
  - job_name: uptime-monitor
    static_configs:
      - targets: ["127.0.0.1:8080"]
```

</details>

## Fiabilidad y decisiones de diseño

- **Dos capas contra falsos positivos.** Un *check* solo falla tras agotar `retries` con *backoff*
  exponencial; un servicio solo pasa a `DOWN` tras `failure_threshold` checks fallidos seguidos.
- **Una alerta por transición.** Mientras un servicio sigue caído no se envía nada más.
- **Conexión nueva en cada check** (sin *keep-alive*): se mide y se valida DNS + TCP + TLS reales,
  y el certificado se lee de esa misma conexión.
- **Timeouts explícitos en todo**: por fase en `httpx`, límite duro por intento con
  `asyncio.timeout`, timeout por canal en el *dispatcher* y en SMTP.
- **Graceful shutdown** con `SIGINT`/`SIGTERM` (también en Windows): los bucles terminan su check
  en curso (con periodo de gracia), uvicorn drena conexiones y se cierran clientes HTTP y base de datos.
- **SQLite sin bloquear el event loop**: una conexión protegida por *lock*, usada desde el
  *threadpool* de FastAPI y con `asyncio.to_thread` desde el monitor. Todas las consultas están
  parametrizadas.
- **Secretos protegidos**: `SecretStr`, errores de notificación saneados (sin URLs con tokens) y
  los *loggers* de `httpx`/`httpcore` silenciados, porque registrarían esas URLs.

## Desarrollo

```bash
uv sync                      # dependencias + herramientas de desarrollo
uv run ruff format .         # formateo
uv run ruff check .          # lint
uv run mypy                  # tipado estricto (src + tests)
uv run pytest                # tests
```

La suite cubre:

- `evaluator`: transiciones `UP → DOWN → UP`, umbrales, *flapping*, reinicios y SSL.
- `checker` y `notifications`: integración con `respx` y `httpx.MockTransport` (reintentos,
  *backoff*, timeouts, *keyword*, concurrencia, *embeds*, escape HTML, secretos que no se filtran).
- `repository`: SQLite en memoria (`:memory:`), WAL, migraciones (también desde una base de datos
  de la versión anterior), uptime, p95, retención y lecturas de equipos.
- `glances` y `host_evaluator`: respuestas reales de Glances v4/v5, contraseña, errores y cambio de
  versión; avisos con lecturas seguidas, histéresis, límites desactivados y reinicios.
- API con `TestClient`, CLI con códigos de salida y orquestación del `Monitor`.

## Roadmap

- [ ] Checks TCP, ICMP y DNS además de HTTP.
- [ ] Checks desde varias regiones con consenso antes de alertar.
- [ ] Ventanas de mantenimiento programadas (silenciar alertas).
- [ ] Más canales: Slack, Microsoft Teams, ntfy y webhooks genéricos.
- [ ] Página de estado pública de solo lectura.
- [ ] Autenticación opcional del dashboard y de la API (token / OIDC).
- [ ] Recarga de `config.yaml` en caliente (`SIGHUP`).
- [ ] Gráficas de latencia históricas y exportación CSV.
- [ ] Imagen multi-arquitectura publicada en GHCR desde la CI.

Los cambios de cada versión están en [CHANGELOG.md](CHANGELOG.md).

## Licencia

[MIT](LICENSE)
