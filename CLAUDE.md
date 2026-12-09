# Pampi — bot de WhatsApp de PAMPA SHOP (minorista)

El contexto del proyecto vive en el vault de Obsidian:
`C:\Users\Usuario\Desktop\AGENT KIT\AGENT KIT`

## Al empezar una sesión
1. Leer `PAMPA SHOP/00 Inicio.md` del vault.
2. Abrir solo la nota del tema del día (Resumen, Arquitectura, Operación, Decisiones, Pendientes o una Referencia). No leer todo el vault.
3. `Prompt de producción.md` es largo: abrirlo solo si la tarea toca el prompt.

## Al terminar una sesión
- Agregar un resumen breve en `PAMPA SHOP/Pampi (minorista)/Sesiones/AAAA-MM-DD.md` y sumarlo al índice `Sesiones.md` (qué se hizo, commits, qué quedó).
- Actualizar `Pendientes.md` y, si cambió algo, `Decisiones.md` o `Arquitectura.md`.
- Si se cambió el prompt de producción, actualizar su copia en el vault.

## Reglas fijas
- Probar en local, mostrar el resultado y preguntar "¿Hago el commit y el push?". Commit y push solo con un sí explícito; después esperar a que `GET /` muestre el SHA nuevo.
- Nunca pedir, imprimir ni escribir claves: el usuario las carga en Railway o en `.env`. Nada de claves en el vault.
- Nada del bot mayorista en este repo (es otro proyecto: `..\whatsapp-agentkit-mayorista`).
- Responder en español rioplatense.
