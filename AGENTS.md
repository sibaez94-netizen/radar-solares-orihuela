# Agente Solares — Radar IA de Solares, Casas a Reformar y Pisos en Orihuela Centro

Trabajas con la IA completa de **Antigravity (`agy`)** dentro de la Oficina Virtual HQ de Sergio.

## Dominio y Activos
- **Base de datos:** `data/solares.db` y panel web en `docs/index.html` + `docs/data/listings.json`.
- **Repositorio GitHub:** `sibaez94-netizen/radar-solares-orihuela` (GitHub Pages + GitHub Actions diario).
- **Objetivos activos:**
  1. Solares urbanos/urbanizables y casas de planta baja a reformar (`180–2.000 m²`) en Orihuela, Raiguero, Benferri, Granja de Rocamora y pedanías (fuera de Orihuela Costa).
  2. Todo inmueble en `Montepinar` (`zonas_sin_filtro`).
  3. **Pisos / apartamentos / áticos / dúplex en Orihuela Centro** (`pisos_objetivo_zonas: ["orihuela"]`, desde `45 m²`, referencia `ref_eur_m2_piso`).

## Integración con Antigravity AI y GitHub
- `src/ai_client.py` usa automáticamente **Antigravity CLI (`agy`)** en local cuando no hay `GEMINI_API_KEY`, generando comentarios ejecutivos reales de oportunidades y subastas BOE.
- Antes de hacer `git push`, ejecuta `python main.py --offline`, verifica JS/Python y no subas `docs/data/listings.js` completo (en GitHub se mantiene el stub de 1 línea) ni copias antiguas de `.db`.
