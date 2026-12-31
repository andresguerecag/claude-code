# Pendientes por confirmar con la familia

Cosas que la plataforma no puede decidir sola. Al resolver una, se borra de
esta lista. Los pendientes que se detectan solos (platillos más baratos en
apps, sin precio o sin precio de apps) se ven en **Operación → Menú y
precios**, arriba de la tabla, y desaparecen al corregirlos.

## Menú y precios

- [ ] **Refresco en el local: ¿$30 o $35?** El Costeo Plataformas dice $30 y
      la carta impresa $35. Hoy está en $35.
- [ ] **Más baratos en apps que en el local** (en apps todo debería costar
      más por las comisiones): campechana mediana ($65 apps / $70 local),
      quesadilla natural ($49 / $60), quesadilla con carne ($75 / $85).
      Confirmar el precio correcto en apps.
- [ ] **Huarache de bistec:** no está en la carta impresa, pero el costeo lo
      trae a $95 ($103 en apps). Se dejó en venta. ¿Sí se vende?
- [ ] **Pozole en apps:** sin precio de apps (hoy se cobra al del local).
- [ ] **Frijoles charros en apps:** el costeo dice "15 y 25". ¿Son dos
      tamaños? ¿Cuánto cuesta cada uno en el local y en apps?
- [ ] **Agua Ciel en apps:** sin precio de apps (hoy $35, el del local).
- [ ] **Queso extra en taco:** la carta dice "+$3". ¿Se cobra como platillo
      aparte de $3? ¿Cuánto queso lleva?
- [ ] **Tortillas extra:** sin precio.
- [ ] **Medianas de arrachera / bistec / mixta** (claves PIRCH, PIRCHB, CCH
      de la tabla de recetas): no están en la carta; quedaron fuera de venta.
      ¿Ya no se venden?
- [ ] **Agua de refill** incluida en órdenes y promos: no se cuenta en el
      inventario. ¿Se quiere llevar control de vasos?

## Recetas (lo que lleva cada platillo)

- [ ] **Tacos:** la receta dice 0.01 tortillas por taco (así venía del Excel);
      seguramente es 1 o 2.
- [ ] **Alambre de pastor sin queso:** lleva 50 g de queso, igual que el
      "con queso" (así venía del Excel).
- [ ] **Piratas, campechanas y gringas:** no descuentan tortilla (¿es de
      harina y no se cuenta?).

## Plataformas y liquidaciones

- [ ] **Comisión de Uber:** el costeo dice "40.1% con IVA". Si es la
      comisión con IVA incluido, se captura 34.6 % + IVA en Cuentas y
      Quicken. Confirmar qué incluye.
- [ ] **Comisión de DiDi y de Rappi:** del contrato o estado de cuenta.

## Menú consolidado

- Extras (DP #13, precios de la familia): tortillas, frijoles, medio aguacate, salchicha, champiñones, nopales y queso a $15; guacamole $25. En apps llevan el extra de plataforma (+20%: $18; guacamole $30 desde DP #16).
- Extra de plataforma: 20% (mediana de lo que ya cuestan de más los platillos con precio en apps). Solo aplica a lo que no tiene "Precio apps": pozole, frijoles charros, promos, Agua Ciel y Fuze tea. Se cambia en Menú y precios.
- Siguen más baratos en apps que en el local (¿error de captura?): quesadillas natural/con carne/con pastor y campechana mediana.
- ¿Algún platillo más tiene versión "con queso"? Hoy: alambres y parrilladas.

## Caja (DP #15)

- **Especiales**: "Frijoles con carne y queso" ya está en el menú (DP #16): $40 ($25 de los frijoles + $15), 25 g de carne y 25 g de queso. Si hay más especiales, se agregan igual.
- **Efectivo DiDi**: se cobra a precio de apps y el dinero cuenta en el efectivo del corte. DiDi descuenta su comisión de esos pedidos en su depósito semanal; la liquidación de DiDi todavía no lo toma en cuenta.
- **Ticket**: ¿quieren RFC, dirección o teléfono de cada sucursal en el ticket? Hoy solo lleva T-GRILL y la sucursal (no se inventaron datos).

## Analítica para dueños (rama `claude/analitica-duenos`)

- Panel "Analítica" (Administración, solo dueños; el servidor responde 403 a cualquier otro perfil).
- Tablas de resumen `tgrill_ventas_diarias` y `tgrill_platillos_diarios`: se llenan solas la primera vez que se abre el panel
  (o con `scripts/backfill_analitica.py`) y se actualizan por día cuando cambian las ventas (firma por día). En Postgres llevan
  RLS activado sin políticas y sin permisos para `anon`/`authenticated`.
- Datos de prueba solo locales: `python3 scripts/datos_demo_analitica.py /ruta/demo.db --servir` (se niega si hay DATABASE_URL).
- Por ahora el historial real empieza el 26-dic-2026: comparaciones y meta (promedio de 90 días previos) se vuelven útiles con el tiempo.
- Pendiente opcional: meta mensual capturada por los dueños en vez del promedio histórico.

## Perfiles (DP #20)

- Dueño: todo. Gerente: resumen, caja, corte, inventario, compras y cancelaciones. Encargado (clave interna `sucursal`,
  el usuario `caja` de García quedó así): caja, corte e inventario. Cajero: solo caja (cobra y pide cancelaciones).
- Ideas pendientes: corte "a ciegas" para el encargado (que capture el efectivo sin ver lo esperado).
