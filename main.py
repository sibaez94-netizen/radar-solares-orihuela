# -*- coding: utf-8 -*-
"""
Punto de entrada principal del Agente Monitor de Solares y Casas de Pueblo (Orihuela y Vega Baja).
Se ejecuta diariamente desde GitHub Actions o manualmente con `python main.py`.
"""

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

from src.analyzer import PropertyAnalyzer, load_config
from src.notifier import EmailNotifier
from src.photos import ArchivadorFotos, buscar_mismas_fotos
from src.scrapers.boe_subastas import BoeSubastasScraper
from src.scrapers.detail_enricher import enrich_top_candidates
from src.scrapers.imap_alerts import ImapAlertsReader
from src.scrapers.local_agencies_scraper import LocalAgenciesAndBanksScraper, get_initial_market_baseline
from src.scrapers.portals_scraper import PortalsScraper, verify_listing_alive
from src.scrapers.procuradores_subastas import ProcuradoresSubastasScraper
from src.storage import StorageManager
from src.tracking import ordena_alertas


def load_dotenv_file(base_dir: str) -> None:
    """Carga variables de un archivo .env local si existe (sin requerir python-dotenv)."""
    env_path = os.path.join(base_dir, ".env")
    if not os.path.exists(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if "tu_correo@" in v or "xxxx" in v or "tu-usuario" in v:
                continue
            if k and k not in os.environ:
                os.environ[k] = v


def seed_historical_baseline(storage: StorageManager, analyzer: PropertyAnalyzer) -> None:
    """
    Si la base de datos está vacía, inicializa con el histórico de referencia de las zonas
    objetivo (incluyendo su evolución histórica de precios) para tener comparativa desde el día 1.
    """
    existing = storage.get_all_listings()
    if existing:
        return

    print("[Init] Inicializando base de datos con referencias y series históricas de la Vega Baja...")
    baseline_items = get_initial_market_baseline()

    for raw in baseline_items:
        prev_prices = raw.get("prev_prices", [])
        current_price = raw["price_eur"]

        # Si tiene histórico previo, insertar primero los precios pasados cronológicamente
        if prev_prices:
            for dt_str, old_p in prev_prices:
                snap = dict(raw)
                snap["price_eur"] = old_p
                analyzed_old = analyzer.analyze_raw_item(snap)
                storage.upsert_listings([analyzed_old], now_iso=f"{dt_str}T08:00:00Z")

        # Insertar el estado actual y recalcular score considerando la bajada acumulada
        first_price = prev_prices[0][1] if prev_prices else current_price
        drop_pct = round(((first_price - current_price) / first_price) * 100.0, 1) if first_price > current_price else 0.0
        raw_cur = dict(raw)
        raw_cur["price_drop_pct"] = drop_pct
        analyzed_cur = analyzer.analyze_raw_item(raw_cur)
        storage.upsert_listings([analyzed_cur])


def clean_non_direct_urls(storage: StorageManager, analyzer: Optional[PropertyAnalyzer] = None) -> int:
    """
    Elimina de la base de datos:
    1) Anuncios de muestra inicial o enlaces que apunten a buscadores generales / perfiles de agencia.
    2) Solares rústicos o terrenos de más de 2.000 m².
    3) Pisos o chalets terminados fuera del objetivo.
    Además actualiza el número de cuartos (rooms) en los inmuebles existentes.
    """
    removed = 0
    with storage._connect() as conn:
        rows = conn.execute("SELECT * FROM listings").fetchall()
        for r in rows:
            lid = r["id"]
            url = r["url"] or ""
            eff_m2 = r["effective_plot_m2"] or 0
            atype = r["asset_type"] or ""
            sin_filtro = bool(r["sin_filtro"])

            if analyzer:
                row_dict = dict(r)
                row_dict["location"] = r["location_raw"] or ""
                row_dict["price_drop_pct"] = r["price_drop_pct"] or 0.0
                re_eval = analyzer.analyze_raw_item(row_dict)
                atype = re_eval["asset_type"]
                eff_m2 = re_eval["effective_plot_m2"] or 0
                sin_filtro = bool(re_eval.get("sin_filtro"))
                conn.execute(
                    """
                    UPDATE listings SET
                        zone_id = ?,
                        zone_name = ?,
                        tier = ?,
                        asset_type = ?,
                        asset_label = ?,
                        is_target_type = ?,
                        is_orihuela_costa = ?,
                        rooms = COALESCE(?, rooms),
                        eur_per_m2 = COALESCE(?, eur_per_m2),
                        discount_vs_ref_pct = ?,
                        is_highlighted = ?,
                        sin_filtro = ?,
                        chollo_score = ?,
                        chollo_reasons_json = ?,
                        cost_json = COALESCE(NULLIF(?, '{}'), cost_json)
                    WHERE id = ?
                    """,
                    (
                        re_eval["zone_id"],
                        re_eval["zone_name"],
                        re_eval["tier"],
                        re_eval["asset_type"],
                        re_eval["asset_label"],
                        1 if re_eval.get("is_target_type") else 0,
                        1 if re_eval.get("is_orihuela_costa") else 0,
                        re_eval.get("rooms"),
                        re_eval.get("eur_per_m2"),
                        re_eval.get("discount_vs_ref_pct"),
                        1 if re_eval.get("is_highlighted") else 0,
                        1 if sin_filtro else 0,
                        re_eval.get("chollo_score", 50),
                        json.dumps(re_eval.get("chollo_reasons") or [], ensure_ascii=False),
                        json.dumps(re_eval.get("cost_estimate") or {}, ensure_ascii=False),
                        lid,
                    ),
                )

            # Se guarda todo (pisos, Costa, rústicos, parcelas grandes) y se filtra en el
            # panel. Solo se borra lo que no es un anuncio de verdad: muestras iniciales y
            # enlaces a buscadores o perfiles de agencia. Un anuncio sin precio ni m² se
            # conserva (p. ej. los de Idealista que llegan por el buscador sin esos datos).
            if atype == "descartado_piso":
                conn.execute(
                    "UPDATE listings SET asset_type = 'piso_o_vivienda', asset_label = ? WHERE id = ?",
                    ("Piso / Apartamento / Bungalow", lid),
                )
            basura = str(lid).startswith(("ori-", "ben-", "gra-")) or not PortalsScraper.is_valid_detail_url(url)
            if basura:
                conn.execute("DELETE FROM price_history WHERE listing_id = ?", (lid,))
                conn.execute("DELETE FROM listing_spells WHERE listing_id = ?", (lid,))
                conn.execute("DELETE FROM alerts WHERE listing_id = ?", (lid,))
                conn.execute("DELETE FROM listings WHERE id = ?", (lid,))
                removed += 1

        # Inmuebles que se han quedado sin ningún anuncio
        conn.execute(
            "DELETE FROM properties WHERE prop_id NOT IN (SELECT DISTINCT prop_id FROM listings WHERE prop_id IS NOT NULL)"
        )
    return removed


_COSTA_CACHE: Dict[str, Any] = {}


def es_relevante(storage: StorageManager, config: Dict[str, Any], x: Dict[str, Any]) -> bool:
    """
    ¿Merece alerta / correo? Todo lo de fuera de Orihuela Costa, sí. De la Costa, solo los
    favoritos (config fotos.favoritos) y los anuncios que reaparecen con las mismas fotos
    de uno ya retirado.
    """
    if "ids" not in _COSTA_CACHE:
        with storage._connect() as conn:
            _COSTA_CACHE["ids"] = {
                r["id"] for r in conn.execute(
                    "SELECT id FROM listings WHERE zone_id = 'orihuela_costa' AND COALESCE(sin_filtro, 0) = 0"
                ).fetchall()
            }
    lid = x.get("listing_id") or x.get("id")
    if lid not in _COSTA_CACHE["ids"] and x.get("zone_id") != "orihuela_costa":
        return True
    if str(lid) in {str(f) for f in (config.get("fotos", {}) or {}).get("favoritos", [])}:
        return True
    return x.get("kind") == "mismas_fotos" and (x.get("datos") or {}).get("otro_estado") == "retirado"


def run_agent(skip_network: bool = False) -> Dict[str, Any]:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    load_dotenv_file(base_dir)
    config = load_config(os.path.join(base_dir, "config.json"))
    analyzer = PropertyAnalyzer(config)
    storage = StorageManager(reglas=config.get("alertas", {}))

    # 1. Limpiar enlaces genéricos de buscadores, rústicos o parcelas > 2.000 m²
    purged = clean_non_direct_urls(storage, analyzer)
    if purged:
        print(f"[Limpieza] Eliminados {purged} enlaces que no eran anuncios (buscadores o perfiles de agencia).")

    raw_collected: List[Dict[str, Any]] = []
    sources_summary: Dict[str, int] = {}
    portales_ok: List[str] = []

    if not skip_network:
        # 2. Leer alertas de correo IMAP (Idealista, Fotocasa, Milanuncios, Pisos.com...)
        imap_reader = ImapAlertsReader()
        if imap_reader.is_configured():
            print("[1/4] Leyendo alertas de correo IMAP (Idealista / Fotocasa / Milanuncios)...")
            imap_items = imap_reader.fetch_alerts()
            sources_summary["imap_alerts"] = len(imap_items)
            raw_collected.extend(imap_items)
        else:
            print("[1/4] IMAP no configurado en variables de entorno (saltando lectura de buzón).")
            sources_summary["imap_alerts"] = 0

        # 3. Escanear portales nacionales e índices web
        print("[2/4] Escaneando portales inmobiliarios y buscadores indexados...")
        portals = PortalsScraper()
        portal_items = portals.run_all()
        sources_summary["portals"] = len(portal_items)
        portales_ok.extend(portals.portales_ok)
        raw_collected.extend(portal_items)

        # 4. Escanear inmobiliarias locales de la Vega Baja y bancos
        print("[3/4] Escaneando inmobiliarias locales de la Vega Baja y activos bancarios...")
        local_scraper = LocalAgenciesAndBanksScraper(config.get("local_agencies_urls", []))
        local_items = local_scraper.run_all()
        sources_summary["local_and_banks"] = len(local_items)
        portales_ok.extend(local_scraper.portales_ok)
        raw_collected.extend(local_items)

        combined_health = {**portals.source_health, **local_scraper.source_health}
        storage.save_source_health(combined_health, portales_ok)
        caidos = [n for n, s in combined_health.items() if s.get("ok", 0) == 0]
        if caidos:
            print(f"      Fuentes que hoy no han respondido: {', '.join(caidos)}")

    # 4b. Subastas públicas del BOE + Subastas Procuradores (tabla propia, no se mezclan con anuncios)
    auction_items: List[Dict[str, Any]] = []
    auction_diff: Dict[str, Any] = {"new_auctions": [], "errors": []}
    boe_cfg = config.get("boe_subastas", {}) or {}
    if not skip_network and boe_cfg.get("enabled", True):
        print("[4/4] Revisando subastas públicas del BOE y Subastas Procuradores...")
        boe = BoeSubastasScraper(config, analyzer, cache=storage.load_boe_cache())
        boe_ok = False
        try:
            boe_items = boe.run()
            auction_items.extend(boe_items)
            if boe.listing_ok and boe.summary_ids:
                boe_ok = True
                storage.save_boe_cache(boe.cache, keep_ids=boe.summary_ids)
            else:
                storage.save_boe_cache(boe.cache)
                auction_diff["errors"].append("No se pudo leer el listado del portal de subastas del BOE hoy.")
            print(
                f"      Subastas BOE en provincia: {boe.stats['subastas_provincia']} | "
                f"lotes revisados: {boe.stats['lotes_revisados']} | en tus zonas: {len(boe_items)}"
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] Subastas BOE no disponibles hoy: {exc}")
            auction_diff["errors"].append(f"Error leyendo subastas del BOE: {exc}")

        try:
            proc_scraper = ProcuradoresSubastasScraper(config, analyzer)
            proc_items = proc_scraper.run()
            auction_items.extend(proc_items)
            if proc_items:
                print(f"      Subastas Procuradores en tus zonas: {len(proc_items)}")
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] Subastas Procuradores no disponibles hoy: {exc}")

        if auction_items or boe_ok:
            auction_diff.update(storage.upsert_auctions(auction_items, fetch_ok=boe_ok))
        sources_summary["boe_subastas"] = len(auction_items)

    # 5. Analizar, clasificar, enriquecer fichas top/Montepinar y filtrar cada anuncio
    analyzed_list: List[Dict[str, Any]] = []
    for raw in raw_collected:
        analyzed = analyzer.analyze_raw_item(raw)
        analyzed_list.append(analyzed)

    if not skip_network and analyzed_list:
        known_ids = storage.get_known_listing_ids()
        enriched_n = enrich_top_candidates(analyzed_list, analyzer, already_known_ids=known_ids, max_enrich=16)
        if enriched_n:
            print(f"[Enriquecimiento] {enriched_n} fichas completas analizadas (Catastro, particular, señales y parcela exacta).")

    diff = storage.upsert_listings(analyzed_list)

    # 5b. Anuncios que han dejado de aparecer. Solo se miran los portales con lectura
    #     completa (>=75% URLs OK y >0 resultados) y se verifica la ficha directa antes de retirar.
    bajas = storage.marcar_desaparecidos(
        portales_ok,
        verify_fn=(None if skip_network else verify_listing_alive),
    )
    diff["retirados"] = bajas["retirados"]

    # 5b-bis. Archivo de fotos (rama `fotos`) y anuncios con las mismas fotos
    alertas_fotos: List[Dict[str, Any]] = []
    fotos_cfg = config.get("fotos", {}) or {}
    if not skip_network and fotos_cfg.get("enabled", True) and os.environ.get("SIN_FOTOS") != "1":
        fotos_dir = os.environ.get("FOTOS_DIR") or os.path.join(base_dir, "fotos_repo")
        try:
            archivador = ArchivadorFotos(storage.db_path, fotos_dir, config)
            res_fotos = archivador.ejecutar(
                max_anuncios=os.environ.get("FOTOS_MAX_ANUNCIOS"),
                max_minutos=os.environ.get("FOTOS_MAX_MINUTOS"),
            )
            sources_summary["fotos_anuncios"] = res_fotos["anuncios"]
            sources_summary["fotos_guardadas"] = res_fotos["fotos_guardadas"]
            iguales = buscar_mismas_fotos(storage.db_path, res_fotos["ids"], config)
            alertas_fotos = iguales["alertas"]
            print(f"[Fotos] {len(iguales['parejas'])} parejas de anuncios con las mismas fotos "
                  f"({iguales['fusionados']} unidas como el mismo inmueble).")
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] Archivo de fotos no disponible hoy: {exc}")

    # 5c. Alertas de seguimiento: cambios de hoy + lectura del conjunto
    alertas = list(diff.get("alertas") or []) + list(bajas.get("alertas") or []) + alertas_fotos
    alertas += storage.generar_alertas_de_estado()
    # Se guarda todo, pero las alertas y el correo se centran en lo que se sigue de verdad:
    # de Orihuela Costa solo llegan los favoritos y las republicaciones descubiertas por fotos.
    alertas = [a for a in alertas if es_relevante(storage, config, a)]
    for clave in ("retirados", "republicados"):
        diff[clave] = [x for x in diff.get(clave) or [] if es_relevante(storage, config, x)]
    diff["alertas_nuevas"] = ordena_alertas(storage.guardar_alertas(alertas))

    storage.log_run(
        total_scraped=len(raw_collected),
        new_count=len(diff["new_items"]),
        drops_count=len(diff["price_drops"]),
        inc_count=len(diff["price_increases"]),
        sources=sources_summary,
    )

    # 6. Exportar JSON y JS para el Panel Web
    storage.fotos_base_url = (config.get("fotos", {}) or {}).get("base_url", "")
    payload = storage.export_web_data()
    stats = payload["stats"]
    listings = payload["listings"]

    # 7. Generar vista previa del email diario y enviarlo si procede
    notifier = EmailNotifier(config)
    preview_email_path = os.path.join(base_dir, "docs", "last_email_preview.html")
    notifier.send_daily_report(
        stats,
        listings,
        diff,
        preview_path=preview_email_path,
        auctions=payload.get("auctions", []),
        auction_diff=auction_diff,
        alertas=diff.get("alertas_nuevas", []),
    )

    print(
        f"[OK] Base de datos actualizada: {stats['total_listings']} inmuebles activos | "
        f"{stats['highlighted_listings']} destacados (>=180 m²) | "
        f"{stats['chollos_count']} chollos | {stats['price_drops_count']} con bajada de precio | "
        f"{stats.get('auctions_count', 0)} subastas BOE activas en tus zonas."
    )
    print(
        f"[Seguimiento] {len(diff.get('republicados', []))} republicados | "
        f"{len(diff.get('retirados', []))} retirados hoy | "
        f"{bajas.get('rescatados', 0)} rescatados tras comprobar ficha | "
        f"{bajas.get('inconclusos', 0)} no concluyentes | "
        f"{stats.get('retirados_count', 0)} retirados en total | "
        f"{len(diff.get('alertas_nuevas', []))} alertas nuevas | "
        f"{stats.get('alertas_count', 0)} alertas guardadas."
    )
    return payload


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Agente Monitor de Solares y Casas a Reformar - Vega Baja")
    parser.add_argument("--offline", action="store_true", help="Ejecuta solo con datos en caché/locales sin llamadas de red")
    args = parser.parse_args()
    run_agent(skip_network=args.offline)
