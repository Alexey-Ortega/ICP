# ICP v0.4 — Planificación financiera

ICP (Iniciativa Crecimiento Personal) es una libreta de finanzas personales para una sola persona. Funciona localmente con FastAPI, Jinja, HTMX y SQLite cifrado mediante SQLCipher. La interfaz, scripts y pruebas no consultan servicios externos.

Registra gastos e ingresos en pesos mexicanos, consulta cuánto queda para la quincena y organiza metas, pagos fijos y tarjetas. Cada instalación comienza con una libreta vacía.

**Uso personal gratuito.** Puedes instalar y adaptar ICP para tus propias finanzas. Consulta la [licencia de uso personal](LICENSE) y los [avisos de terceros](THIRD_PARTY.md) antes de compartirlo o darle otro uso.

## Primera instalación en Linux

Necesitas Git, Python 3 con soporte para entornos virtuales y conexión para descargar las dependencias. Instalación probada en Linux x86-64 con Python 3.14.

```bash
git clone https://github.com/Alexey-Ortega/ICP.git
cd ICP
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8000
```

## Volver a abrir ICP

Desde la carpeta del proyecto ejecuta el siguiente comando.

```bash
.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8000
```

Abre <http://127.0.0.1:8000>. ICP además rechaza conexiones cuyo cliente o encabezado `Host` no sean locales. Ejecuta un solo worker: las sesiones de la llave de cifrado viven en memoria.

El primer arranque muestra **Crear base cifrada**. Crea una contraseña de 12 caracteres o más con mayúscula, minúscula, número y símbolo. Esa contraseña cifra la base y los respaldos. **No se guarda en disco y no hay recuperación ni restablecimiento**; perderla impide abrir esos archivos.

## Archivo y presupuestos

El esquema 2 permite archivar fijos y metas desde sus paneles. Los pagos y abonos siguen en el historial. Para volver a usarlos, abre **Archivo** y selecciona **reactivar**. Archivar un fijo lo retira de los pendientes en todas las quincenas. Borrar un movimiento individual sí elimina ese movimiento; los pagos de tarjeta vinculados no se pueden editar ni borrar desde gastos para conservar sus abonos.

El esquema 3 añade preferencias cifradas para el tema, sonidos y dos días de pago, además de snapshots de patrimonio. El esquema 4 agrega tarjetas, compras, mensualidades, pagos parciales y confirmaciones idempotentes del simulador. Los datos no guardan números ni credenciales de tarjeta.

Los pagos de fijos admiten cambios de fecha dentro de su mes. Para corregir el mes, desmarca el pago original y marca el del mes correcto.

Los presupuestos agrupan categorías sin distinguir mayúsculas. Si ya existían varios límites para la misma categoría y quincena, se muestra el último insertado. Guarda el límite deseado para consolidarlos.

## Pruebas locales

Ejecuta `./scripts/dev.sh` para abrir ICP en `http://127.0.0.1:8001` con datos independientes en `data/pruebas`. El lanzador activa `ICP_ENV=development` e `ICP_DEV_AUTOLOGIN=1` para crear y abrir la libreta sin contraseña. Usa solo datos ficticios. Cualquier persona con acceso al servidor local puede entrar. La clave de la base y los respaldos depende de `data/pruebas/session_secret`. Conserva ese archivo. El arranque normal conserva los 15 minutos.

## Datos y migración

- Base de datos propia: `data/icp.dbc`, protegida por SQLCipher; SQLite sin cifrado no puede leerla.
- Toda cantidad monetaria se guarda en centavos enteros.
- Fechas y periodos financieros usan `America/Mexico_City`; las quincenas son del 1 al 15 y del 16 al último día del mes.
- Los fijos vencidos el día 31 se asignan al último día disponible del mes.
- La ubicación de datos puede cambiarse para una instalación aislada con `ICP_DATA_DIR=/ruta/privada`.
- ICP **no migra una base anterior automáticamente**. Inicia sesión una vez para ver si requiere migración; luego detén el servidor y ejecuta:

  ```bash
  .venv/bin/python scripts/migrate.py
  ```

  El script solicita confirmación y la contraseña de forma oculta. Antes de migrar crea un respaldo cifrado en `data/backups/pre-migration/`. En desarrollo sin contraseña (`ICP_ENV=development ICP_DEV_AUTOLOGIN=1`) deriva la misma llave automática de `session_secret` y respalda con esa llave; no solicita ni imprime credenciales. No pases contraseñas como argumento. Para comprobar primero una copia ficticia, define `ICP_DATA_DIR` a una carpeta temporal. La migración no se ejecuta al iniciar la app ni en bases de usuario automáticamente.
- La migración 3 inicia las preferencias con tema nocturno y sonidos apagados, y días de pago 15 y 30. La migración 4 crea las tablas de planificación sin inferir compras previas ni alterar movimientos. No crea saldos ni snapshots retroactivos.

## Disponibilidad y presupuestos

La libreta muestra ingresos, salidas registradas y «Queda» (ingresos menos salidas registradas), además de:

```text
Disponible real = ingresos - salidas registradas
                 - fijos pendientes - mensualidades de tarjeta por vencer
                 - ahorro planificado pendiente
Presupuesto diario = disponible real / días restantes incluyendo hoy
```

Los fijos pendientes solo descuentan si aún no tienen pago registrado; cuando se pagan, el movimiento de salida reemplaza ese pendiente, no se duplica. Para tarjetas se descuentan solo mensualidades aún no pagadas con vencimiento en la quincena. Los pagos registrados ya son salidas y reducen sus mensualidades correspondientes. Los abonos a metas ya forman parte de las salidas; por eso solo se descuenta el ahorro planificado que todavía no se ha abonado. Los periodos pasados no presentan presupuesto diario; para periodos futuros se usa su duración completa. Todos los cálculos de importes y cocientes diarios se realizan con enteros.

En **presupuestos** se pueden definir límites quincenales para categorías existentes o personalizadas. El consumo aparece en centavos, importe y porcentaje; 80% marca advertencia y 100% marca límite alcanzado. El panel de resumen separa aportaciones a metas del consumo y muestra la comparación quincenal y mensual, promedio diario y ahorro.

## Terminal

La línea inferior conserva el historial solo en memoria: ↑/↓ recuperan comandos, Tab completa palabras de comando y Escape cierra paneles.

```text
ayuda
gastos
metas
fijos
resumen
saldo
disponible
hoy
presupuestos
historial
comparar
ahorro
calendario
tarjetas
proyeccion
simular 5500 monitor
limpiar
- 100 comida tacos
+ 8000 quincena sueldo
presupuesto comida 1500
ahorro 1000
```

Los comandos de movimiento usan la fecha de hoy en `America/Mexico_City`. El detalle va después de la categoría, por ejemplo `- 100 comida tacos`.

`simular 5500 monitor` solo presenta una vista previa: disponible real antes/después, proporción consumida (solo cuando el disponible es positivo), presupuesto diario y compromisos/metas sin cambios. Cancelar o cerrar no escribe datos. Para registrar, confirma explícitamente en la hoja; la confirmación tiene una clave idempotente y no puede duplicar el movimiento.

En **tarjetas**, registra alias, límite y días de corte/pago; captura compras y mensualidades (1 para una compra normal) y abona pagos parciales. No captures números ni credenciales. El calendario reparte el total en centavos exactos: los centavos sobrantes se asignan a las primeras mensualidades. Las fechas se ajustan al último día existente en meses cortos y avanzan entre años. Un pago se asigna a las mensualidades pendientes más próximas y queda como gasto en el historial.

**proyeccion** separa el flujo real registrado en el mes de la proyección a fin de mes. Incluye compromisos pendientes con fecha y muestra sus supuestos; no inventa ingresos futuros. Los fijos pagados ya incluidos en transacciones, mensualidades ya abonadas y aportaciones a metas no se vuelven a restar. El saldo inicial del mes se calcula con los movimientos de meses anteriores. Las cuotas vencidas de tarjetas que siguen pendientes también se reservan.

## Respaldos y restauración

- Al utilizar la aplicación, crea un respaldo cifrado diario y conserva los siete más recientes en `data/backups/automatic/`.
- Los respaldos descargados manualmente se guardan por separado en `data/backups/manual/`.
- Antes de restaurar, ICP valida cifrado, contraseña, estructura e integridad, guarda un respaldo cifrado del estado actual en `data/backups/pre-restore/`, migra el candidato temporal y lo instala con reemplazo atómico. La restauración invalida todas las sesiones.
- El archivo SQLCipher nunca se copia como una base temporal sin cifrar. La carga web se limita a 256 MiB y rechaza el encabezado SQLite sin cifrar antes de escribir un temporal.
- Para restaurar desde terminal, detén el servidor y ejecuta:

  ```bash
  .venv/bin/python scripts/restore.py /ruta/al/respaldo.dbc
  ```

  El script solicita la contraseña del respaldo y, si ya existe una base destino, su contraseña actual; ambas se solicitan ocultas y no aparecen en argumentos, archivos ni registros. Crea un respaldo cifrado previo y requiere reiniciar ICP al terminar. No sobrescribas ni borres un respaldo previo hasta comprobar que puedes iniciar sesión con la base restaurada.

## Sesiones y seguridad

- La llave de cifrado se conserva únicamente en memoria durante la sesión.
- Cierre manual, expiración tras 30 minutos de inactividad y un límite absoluto de 12 horas por sesión. Se limpian sesiones vencidas al iniciar otra; se conservan hasta 32 sesiones activas.
- Por defecto, cinco intentos erróneos bloquean el acceso por 15 minutos; el estado persiste en `data/login_attempts.json` entre reinicios.
- ICP solo acepta clientes y encabezados `Host` locales; Uvicorn se inicia enlazado a `127.0.0.1`.
- Cookies `HttpOnly`, `SameSite=Strict`; se marca `Secure` en HTTPS directo y tras un proxy configurado como confiable. En HTTP local se conserva la compatibilidad sin `Secure`.
- Formularios POST protegidos con CSRF. Las solicitudes de formulario se limitan a 1 MiB; la restauración conserva su límite independiente de 256 MiB. Los errores de validación no devuelven los valores enviados.
- `ICP_ENV` admite `development` y `production` (por defecto, producción). El acceso automático solo se permite explícitamente en desarrollo; documentación y OpenAPI quedan deshabilitados en producción.
- Para terminar TLS en un proxy local, configura por ejemplo `ICP_TRUSTED_PROXIES=127.0.0.1,::1` y `ICP_ALLOWED_HOSTS=finanzas.ejemplo.net`. El proceso solo confía en `X-Forwarded-Proto` si la conexión inmediata proviene de una red configurada; mantiene el requisito de cliente local y no se debe exponer Uvicorn directamente.
- Los errores internos registrados no incluyen valores de formularios, contraseñas ni trazas de excepción. No habilites registros de acceso que capturen datos sensibles.
- No se utiliza `localStorage` ni `sessionStorage` para guardar datos financieros o contraseñas.
- Las bases nuevas, respaldos, llave de sesión y estado de intentos se crean con permisos restrictivos. Una migración explícita también limita `data/icp.dbc` a su propietario.
- HTMX, Alpine, GSAP, tipografías y estilos se sirven desde archivos locales.
- `.gitignore` excluye bases, respaldos, entornos, caches y archivos locales generados. No subas `data/` ni respaldos.

## Pruebas

```bash
.venv/bin/python -m playwright install chromium
.venv/bin/pytest -q
```

La suite fija `ICP_DATA_DIR` a una carpeta temporal antes de importar la aplicación, crea datos ficticios y elimina esa carpeta al terminar. No abre ni modifica `data/` ni `data/pruebas/`. Incluye pruebas de cifrado, migraciones, centavos exactos, pagos parciales, saldo cero/negativo, meses cortos, cambios de año, proyección sin doble conteo, presupuestos, respaldos y flujos de navegador Playwright.

Las capturas de la suite Playwright usan datos ficticios y se guardan dentro del directorio temporal de cada prueba.

## Libreta personal

- El indicador usa el disponible de la quincena. Rojo indica un déficit, ámbar indica que queda hasta el 10 % de los ingresos y verde indica un margen superior. Sin movimientos se presenta en gris.
- `estadisticas` muestra el consumo diario sin contar los abonos a metas.
- `calendario` navega meses, muestra vencimientos de gastos fijos y dos días de pago configurables. Si un día no existe en el mes, se ajusta al último día.
- En el calendario puedes activar el modo nocturno (papel oscuro con tinta clara) y sonidos locales opcionales. El audio sintetizado de papel, teclas y sello está apagado inicialmente, no descarga archivos ni necesita conexión.
- Las metas muestran un logro solo cuando los abonos registrados alcanzan su objetivo; los importes planificados no cuentan como aportaciones reales.
- `patrimonio` calcula activos menos deudas con saldos actuales introducidos manualmente. Repite tipo y nombre para actualizar un saldo. Cada alta, actualización o retiro registra el patrimonio neto de ese momento. La gráfica no inventa puntos anteriores a los snapshots; las bases existentes no reciben un saldo inicial histórico por migración.
- `cierre` guarda una nota y un corte por quincena. Actualizar el corte sustituye el anterior y permite seguir editando movimientos.
- Los movimientos nuevos reciben una animación de tinta. Las animaciones respetan la preferencia del sistema de reducir movimiento; los sonidos son una opción independiente.


## Continuidad entre quincenas

El saldo inicial suma todos los ingresos anteriores y resta todas las salidas anteriores, incluidos los abonos a metas. Puede ser negativo. No se crean movimientos de traspaso. Editar el pasado actualiza los saldos posteriores, incluso si se dejaron quincenas en blanco.

En la libreta, despliega el resumen de la quincena anterior para consultar hasta 50 registros y abrir el período completo. Los movimientos con fechas futuras cuentan en la estimación de su quincena. «Queda» incluye el saldo inicial y «Disponible real» descuenta también los compromisos. Los fijos pendientes del mismo mes y las cuotas anteriores sin liquidar se reservan por separado. Los fijos de meses previos no se arrastran automáticamente. El objetivo de ahorro pendiente pertenece solo a su quincena. El saldo sin asignar no se considera ahorro en metas.
