# -*- coding: utf-8 -*-
"""
Motor de análisis inmobiliario para Orihuela, Pedanías y Vega Baja.
Clasifica activos (solar urbano, solar urbanizable, casa de planta baja/pueblo a reformar),
detecta pedanías exactas (Montepinar, Raiguero de Bonanza, Raiguero de Levante, Benferri,
Granja de Rocamora, Orihuela Casco...), extrae superficies (incluyendo conversión de tahúllas)
y calcula el Chollo Score (0-100).
"""

import hashlib
import json
import math
import os
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

TAHULLA_M2 = 1118.0  # 1 tahúlla en la Vega Baja / Orihuela equivale aprox. a 1.118 m²


def normalize_text(text: str) -> str:
    """Convierte a minúsculas y elimina tildes/diacríticos para búsqueda robusta."""
    if not text:
        return ""
    text = str(text).lower()
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def _sin_guiones(text: str) -> str:
    """Las URLs separan palabras con guiones o guiones bajos y a veces pegan el CP al final (las_ramblas03189)."""
    s = re.sub(r"[_\-/]+", " ", text)
    return re.sub(r"([a-z])(\d{5})(?!\d)", r"\1 \2", s)


def load_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    if not config_path:
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        config_path = os.path.join(base_dir, "config.json")
    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)


class PropertyAnalyzer:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or load_config()
        self.zones = self.config.get("zones", {})
        self.filters = self.config.get("filters", {})
        self.excluded_costa = [
            normalize_text(k) for k in self.config.get("excluded_costa_keywords", [])
        ]

    def is_orihuela_costa(self, full_text: str) -> bool:
        norm = normalize_text(full_text)
        norm_sg = _sin_guiones(norm)
        for kw in self.excluded_costa:
            if not kw:
                continue
            nkw = _sin_guiones(kw)
            if re.search(r"\b" + re.escape(nkw) + r"\b", norm_sg) or (len(kw) >= 6 and kw in norm):
                return True
        return False

    def detect_zone(self, title: str, description: str, location_raw: str, url: str = "") -> Tuple[str, str, int, float, float]:
        """
        Devuelve (zone_id, zone_name, tier, lat, lon).
        Prioriza coincidencias específicas (Montepinar, Raiguero de Bonanza, Raiguero de Levante,
        Benferri, Granja de Rocamora) antes del cajón general de Orihuela.
        """
        combined = _sin_guiones(normalize_text(f"{title} {location_raw} {url} {description}"))

        # Orden de evaluación: primero Orihuela Costa (sus urbanizaciones no se confunden
        # con las pedanías del interior), luego pedanías específicas y por último el casco
        eval_order = [
            "orihuela_costa",
            "montepinar",
            "raiguero_bonanza",
            "raiguero_levante",
            "benferri",
            "granja_rocamora",
            "pedanias_orihuela",
            "orihuela",
        ]

        # Para la Costa no se mira la descripción: muchas casas del interior dicen
        # "a 20 minutos de La Zenia" y no por eso están en la Costa.
        sin_desc = _sin_guiones(normalize_text(f"{title} {location_raw} {url}"))

        for zid in eval_order:
            zdata = self.zones.get(zid)
            if not zdata:
                continue
            texto = sin_desc if zid == "orihuela_costa" else combined
            for kw in zdata.get("keywords", []):
                nkw = normalize_text(kw)
                if nkw and re.search(r"\b" + re.escape(nkw) + r"\b", texto):
                    lat, lon = self._jitter_coords(
                        zdata["lat"], zdata["lon"], f"{title}:{location_raw}:{url}"
                    )
                    return zid, zdata["name"], zdata.get("tier", 1), lat, lon

        # Si menciona "raiguero" o "riguero" a secas sin especificar bonanza/levante
        if "raiguero" in combined or "riguero" in combined:
            zdata = self.zones["raiguero_bonanza"]
            lat, lon = self._jitter_coords(zdata["lat"], zdata["lon"], f"{title}:{url}")
            return "raiguero_bonanza", zdata["name"], 1, lat, lon

        # Fallback a Orihuela (Casco y Centro)
        zdata = self.zones["orihuela"]
        lat, lon = self._jitter_coords(zdata["lat"], zdata["lon"], f"{title}:{url}")
        return "orihuela", zdata["name"], 1, lat, lon

    @staticmethod
    def _jitter_coords(base_lat: float, base_lon: float, seed_str: str) -> Tuple[float, float]:
        """Genera un desplazamiento determinista suave (~300m) para que no se solapen los pines en el mapa."""
        h = int(hashlib.md5(seed_str.encode("utf-8", errors="ignore")).hexdigest()[:8], 16)
        angle = (h % 360) * (math.pi / 180.0)
        radius = ((h >> 8) % 100) / 100.0 * 0.0045
        return round(base_lat + math.sin(angle) * radius, 5), round(
            base_lon + math.cos(angle) * radius, 5
        )

    def classify_asset_type(self, title: str, description: str, raw_type: str = "") -> Tuple[str, str, bool]:
        """
        Clasifica el anuncio en:
        - ('solar_urbano', 'Solar Urbano', True)
        - ('solar_urbanizable', 'Solar Urbanizable', True)
        - ('casa_planta_baja', 'Casa Planta Baja / A Reformar', True)
        - ('rustico_dudoso', 'Rústico / Huerta', False)
        - ('descartado_piso', 'Piso en altura / No aplica', False)
        """
        norm_title = normalize_text(f"{title} {raw_type}")
        norm_all = normalize_text(f"{title} {raw_type} {description}")

        # 1. Detectar pisos/apartamentos/áticos/dúplex/bajos/locales/garajes salvo que sea casa entera o solar
        high_rise_terms = [
            r"\bpiso\b",
            r"\bpisos\b",
            r"\batico\b",
            r"\bapartamento\b",
            r"\boficina\b",
            r"\blocal\b",
            r"\bgaraje\b",
            r"\btrastero\b",
            r"\bnave\b",
            r"\bedificio\b",
            r"\bplanta [1-9]\b",
            r"\b[1-9]a planta\b",
            r"\bduplex\b",
            r"\bestudio\b",
            r"\bplanta alta\b",
            r"\bentresuelo\b",
            r"^bajo\b",
            r"\bbungalow\b",
        ]
        is_house_or_plot = any(
            w in norm_title
            for w in [
                "solar",
                "terreno",
                "parcela",
                "suelo",
                "casa de pueblo",
                "planta baja",
                "casa para reformar",
                "casa para derribar",
                "casa antigua",
                "casa independiente",
                "casa con terreno",
            ]
        )
        if not is_house_or_plot:
            for pat in high_rise_terms:
                if re.search(pat, norm_title):
                    # Ya no se descartan: se guardan con su tipo para poder filtrarlos en el panel
                    if re.search(r"\b(?:oficina|local|garaje|trastero|nave|edificio)\b", norm_title):
                        return "otro_inmueble", "Local / Garaje / Nave / Edificio", False
                    return "piso_o_vivienda", "Piso / Apartamento / Bungalow", False

        # 2. Detectar Casa de Pueblo / Planta Baja / Para reformar o derribar
        house_keywords = [
            "casa de pueblo",
            "planta baja",
            "casa baja",
            "casa antigua",
            "para reformar",
            "a reformar",
            "para derribar",
            "para demoler",
            "casa con solar",
            "casa con patio",
            "casa tradicional",
            "casa independiente",
            "casa en planta baja",
            "vivienda en planta baja",
            "casa de huerta",
            "casa de campo para reformar",
        ]
        is_solar_primary = any(
            w in norm_title for w in ["solar", "terreno", "parcela urbana", "suelo urbano", "suelo urbanizable"]
        )

        if any(hk in norm_all for hk in house_keywords) and not is_solar_primary:
            return "casa_planta_baja", "Casa Planta Baja / A Reformar", True

        # Si el título dice "Casa en venta..." y menciona reformar, solar, patio, planta baja o derribo
        if ("casa" in norm_title or "chalet" in norm_title) and not is_solar_primary:
            if any(
                w in norm_all
                for w in [
                    "reformar",
                    "derribar",
                    "origen",
                    "planta baja",
                    "solar",
                    "patio",
                    "corral",
                    "antigua",
                    "edificar",
                ]
            ):
                return "casa_planta_baja", "Casa Planta Baja / A Reformar", True
            # Si es un chalet de obra nueva o lujo > 300.000€ sin mención de reforma, lo marcamos aparte
            return "casa_planta_baja", "Casa / Vivienda con Parcela", True

        # 3. Distinguir entre Solar Urbano, Solar Urbanizable y Terreno Rústico
        is_urbanizable = any(
            w in norm_all
            for w in [
                "urbanizable",
                "sectorizado",
                "suelo en desarrollo",
                "unidad de ejecucion",
                "plan parcial",
                "reparcelacion",
            ]
        )
        is_urbano = any(
            w in norm_all
            for w in [
                "solar urbano",
                "suelo urbano",
                "terreno urbano",
                "parcela urbana",
                "urbano directo",
                "urbano consolidado",
                "casco urbano",
                "edificable",
                "para edificar",
                "bajo mas",
                "bajo +",
                "fachada",
                "acerado",
                "alcantarillado",
                "solar en",
            ]
        )
        is_rustico = any(
            w in norm_all
            for w in [
                "rustico",
                "finca rustica",
                "terreno rustico",
                "suelo rustico",
                "suelo no urbanizable",
                "no urbanizable",
                "uso agricola",
                "agricola",
                "agrario",
                "regadio",
                "limoneros",
                "naranjos",
                "cultivo",
                "poligono",
                "partida ",
                "paraje ",
                "secano",
                "olivos",
                "almendros",
                "monte ",
                "invernadero",
            ]
        )

        if is_rustico:
            return "rustico_dudoso", "Suelo Rústico / Huerta", False

        if is_urbanizable and not is_urbano:
            return "solar_urbanizable", "Solar Urbanizable", True

        return "solar_urbano", "Solar Urbano", True

    def extract_rooms(self, title: str, description: str, asset_type: str = "") -> Optional[int]:
        """Extrae el número de habitaciones / cuartos / dormitorios si se especifica."""
        if asset_type in ("solar_urbano", "solar_urbanizable", "rustico_dudoso"):
            return None
        norm = normalize_text(f"{title}. {description}")
        patterns = [
            r"\b(\d{1,2})\s*(?:habs?\.?|habitaciones|dormitorios|cuartos|dorms?\.?)\b",
            r"(?:habitaciones|dormitorios|cuartos)\s*:\s*(\d{1,2})\b",
        ]
        for pat in patterns:
            m = re.search(pat, norm)
            if m:
                val = int(m.group(1))
                if 1 <= val <= 20:
                    return val
        return None

    def extract_surfaces(
        self,
        title: str,
        description: str,
        surface_plot_hint: Optional[float] = None,
        surface_built_hint: Optional[float] = None,
        asset_type: str = "solar_urbano",
    ) -> Tuple[Optional[float], Optional[float], float]:
        """
        Extrae (surface_plot_m2, surface_built_m2, effective_plot_m2).
        Soporta conversión automática de tahúllas (1 tahúlla = 1.118 m²).
        """
        norm = normalize_text(f"{title}. {description}")

        plot_m2 = float(surface_plot_hint) if surface_plot_hint and surface_plot_hint > 0 else None
        built_m2 = float(surface_built_hint) if surface_built_hint and surface_built_hint > 0 else None

        # 1. Buscar patrones específicos de parcela / solar en texto
        plot_patterns = [
            r"(\d[\d\.,]*)\s*(?:m2|m²|metros|metros cuadrados)\s*(?:de\s+)?(?:parcela|solar|terreno|suelo|patio)",
            r"(?:parcela|solar|terreno|suelo|superficie grafica)\s*(?:de\s+|con\s+)?(\d[\d\.,]*)\s*(?:m2|m²|metros)",
        ]
        for pat in plot_patterns:
            m = re.search(pat, norm)
            if m:
                val = self._parse_number(m.group(1))
                if val and 25 <= val <= 500000:
                    plot_m2 = val
                    break

        # 2. Buscar patrones de superficie construida
        built_patterns = [
            r"(\d[\d\.,]*)\s*(?:m2|m²|metros)\s*(?:construidos|utiles|de vivienda|de casa)",
            r"(?:construidos|superficie construida|vivienda de)\s*(?:de\s+)?(\d[\d\.,]*)\s*(?:m2|m²|metros)",
        ]
        for pat in built_patterns:
            m = re.search(pat, norm)
            if m:
                val = self._parse_number(m.group(1))
                if val and 20 <= val <= 10000:
                    built_m2 = val
                    break

        # 3. Buscar tahúllas (medida tradicional en Orihuela y Vega Baja)
        if not plot_m2:
            if "media tahulla" in norm:
                plot_m2 = round(TAHULLA_M2 * 0.5)
            else:
                m_tah = re.search(r"(\d+(?:[\.,]\d+)?)\s*tahullas?", norm)
                if m_tah:
                    t_val = float(m_tah.group(1).replace(",", "."))
                    if 0.1 <= t_val <= 200:
                        plot_m2 = round(t_val * TAHULLA_M2)

        # 4. Búsqueda general de m2 si aún no tenemos dato
        if not plot_m2 and not built_m2:
            all_m2 = re.findall(r"(\d[\d\.,]*)\s*(?:m2|m²|metros\s*cuadrados)", norm)
            parsed_vals = [
                self._parse_number(x) for x in all_m2 if self._parse_number(x) and 25 <= self._parse_number(x) <= 200000
            ]
            if parsed_vals:
                if asset_type in ("solar_urbano", "solar_urbanizable", "rustico_dudoso"):
                    plot_m2 = max(parsed_vals)
                else:
                    # En casa de planta baja, si hay dos cifras (ej. 160 m2 construidos y 240 m2 de parcela)
                    if len(parsed_vals) >= 2:
                        plot_m2 = max(parsed_vals)
                        built_m2 = min(parsed_vals)
                    else:
                        plot_m2 = parsed_vals[0]
                        built_m2 = parsed_vals[0]

        # Superficie efectiva de suelo para el filtro de >= 180 m²
        effective_plot = plot_m2 or built_m2 or 0.0
        return plot_m2, built_m2, round(effective_plot, 1)

    @staticmethod
    def _parse_number(raw: str) -> Optional[float]:
        if not raw:
            return None
        s = raw.strip()
        # Si tiene punto de miles (ej. 1.250 o 2.500)
        if re.match(r"^\d{1,3}(\.\d{3})+$", s):
            s = s.replace(".", "")
        else:
            s = s.replace(".", "").replace(",", ".") if "," in s and "." in s else s.replace(",", ".")
        try:
            return float(s)
        except ValueError:
            return None

    def calculate_chollo_score(
        self,
        price_eur: Optional[float],
        effective_plot_m2: float,
        zone_id: str,
        asset_type: str,
        title: str,
        description: str,
        price_drop_pct: float = 0.0,
        zone_dynamic_median_m2: Optional[float] = None,
    ) -> Tuple[int, List[str], Optional[float], Optional[float]]:
        """
        Calcula (chollo_score 0..100, reasons_list, eur_per_m2, discount_vs_ref_pct).
        """
        reasons: List[str] = []
        norm = normalize_text(f"{title} {description}")

        if not price_eur or price_eur <= 0 or effective_plot_m2 <= 0:
            return 35, ["Falta precio o m² para valorar €/m²"], None, None

        eur_m2 = round(price_eur / effective_plot_m2, 1)
        zdata = self.zones.get(zone_id, self.zones.get("orihuela", {}))

        if asset_type == "casa_planta_baja":
            ref_m2 = zdata.get("ref_eur_m2_casa_reforma", 450.0)
        elif asset_type == "piso_o_vivienda":
            ref_m2 = zdata.get("ref_eur_m2_piso", 1400.0)
        else:
            ref_m2 = zdata.get("ref_eur_m2_solar", 220.0)

        # Si tenemos mediana dinámica real de la zona, combinamos 60% mediana real + 40% referencia
        if zone_dynamic_median_m2 and zone_dynamic_median_m2 > 30:
            benchmark_m2 = (zone_dynamic_median_m2 * 0.6) + (ref_m2 * 0.4)
        else:
            benchmark_m2 = float(ref_m2)

        discount_pct = round(((benchmark_m2 - eur_m2) / benchmark_m2) * 100.0, 1)

        # Base score (50 = en precio de mercado)
        score = 50.0 + (discount_pct * 0.65)

        if discount_pct >= 25:
            reasons.append(f"Precio/m² muy bajo ({eur_m2:.0f} €/m², un {discount_pct:.0f}% bajo media de zona)")
        elif discount_pct >= 12:
            reasons.append(f"Buen ratio ({eur_m2:.0f} €/m², {discount_pct:.0f}% bajo referencia en {zdata.get('name', zone_id)})")
        elif discount_pct <= -25:
            reasons.append(f"Precio/m² elevado respecto a la zona ({eur_m2:.0f} €/m²)")

        # Bonus/penalización por superficie (diferenciado para pisos vs solares/casas)
        if asset_type == "piso_o_vivienda":
            min_piso = self.filters.get("min_piso_m2", 45)
            if effective_plot_m2 >= 90:
                score += 4
                reasons.append(f"Buena amplitud de vivienda ({effective_plot_m2:.0f} m²)")
            elif effective_plot_m2 < min_piso:
                score -= 10
                reasons.append(f"Superficie reducida ({effective_plot_m2:.0f} m² < {min_piso} m²)")
        else:
            min_hl = self.filters.get("min_highlight_plot_m2", 180)
            if effective_plot_m2 >= min_hl:
                score += 6
                if effective_plot_m2 >= 300:
                    score += 4
                    reasons.append(f"Gran amplitud de parcela ({effective_plot_m2:.0f} m²)")
            else:
                score -= 10
                reasons.append(f"Parcela inferior al objetivo principal ({effective_plot_m2:.0f} m² < {min_hl} m²)")

        # Bonus por bajada histórica de precio registrada
        if price_drop_pct > 0:
            score += min(18.0, price_drop_pct * 1.3)
            reasons.append(f"Ha bajado un {price_drop_pct:.1f}% desde que se detectó")

        # Bonus por palabras clave de oportunidad / edificabilidad
        if asset_type == "piso_o_vivienda":
            opportunity_signals = [
                (["urge", "urgente", "oportunidad", "bajada de precio", "rebajado"], 6, "Vendedor indica urgencia / rebaja"),
                (["negociable", "se escuchan ofertas", "haz tu oferta"], 4, "Precio negociable"),
                (["herencia", "procedente de banco", "activo bancario", "sin comision"], 6, "Activo bancario / venta sin comisión"),
                (["ascensor"], 3, "Edificio con ascensor"),
                (["garaje", "plaza de parking", "cochera"], 4, "Incluye garaje / parking"),
                (["terraza", "balcon", "patio"], 3, "Con terraza / balcón"),
                (["centrico", "centro", "glorieta", "teodomiro", "duque de tamames", "espenetas"], 3, "Ubicación céntrica en Orihuela"),
            ]
        else:
            opportunity_signals = [
                (["esquina", "chaflan", "dos calles", "2 calles", "tres calles", "3 calles"], 7, "Solar en esquina / da a dos calles"),
                (["urge", "urgente", "oportunidad", "bajada de precio", "rebajado"], 6, "Vendedor indica urgencia / rebaja"),
                (["negociable", "se escuchan ofertas", "haz tu oferta"], 4, "Precio negociable"),
                (["herencia", "procedente de banco", "activo bancario", "sin comision"], 6, "Activo bancario / venta sin comisión"),
                (["bajo + 2", "bajo + 3", "bajo mas dos", "bajo mas tres", "edificabilidad"], 5, "Alta edificabilidad (varias alturas)"),
                (["agua y luz", "luz y agua", "suministros a pie", "vallado", "con escritura"], 4, "Suministros / servicios a pie de parcela"),
            ]
        for kws, pts, label in opportunity_signals:
            if any(k in norm for k in kws):
                score += pts
                reasons.append(label)

        # Penalización si es rústico dudoso
        if asset_type == "rustico_dudoso":
            score -= 25
            reasons.append("Cuidado: parece suelo rústico / no urbanizable")

        final_score = int(max(5, min(99, round(score))))
        return final_score, reasons[:4], eur_m2, discount_pct

    @staticmethod
    def detect_seller_and_signals(portal: str, title: str, description: str) -> Tuple[str, List[str]]:
        """Identifica si es particular, agencia o banco y extrae señales útiles de negociación."""
        p_low = (portal or "").lower()
        norm = normalize_text(f"{title} {description}")
        signals: List[str] = []

        bank_portals = ("solvia", "aliseda", "haya", "sareb", "servihabitat", "altamira", "diglo", "hipoges")
        agency_portals = ("10 soles", "vegacasa", "inmoadapta", "esphouses", "dayas", "orisalia", "vegahouse", "inmobiliaria")

        if any(b in p_low for b in bank_portals) or any(
            k in norm for k in ("procedente de banco", "activo bancario", "entidad bancaria", "sareb", "solvia", "aliseda")
        ):
            seller_type = "banco"
            signals.append("🏦 Banco / Sin comisión")
        elif any(a in p_low for a in agency_portals):
            seller_type = "agencia"
        elif any(
            k in norm
            for k in (
                "soy particular", "venta particular", "de particular", "particular vende",
                "directamente propietario", "trato directo", "abstenerse agencias",
                "abstenerse inmobiliarias", "sin intermediarios", "sin comision de agencia",
            )
        ):
            seller_type = "particular"
            signals.append("👤 Particular")
        elif any(k in norm for k in ("inmobiliaria", "agencia", "ref.", "referencia")):
            seller_type = "agencia"
        else:
            seller_type = "desconocido"

        signal_rules = [
            (["subasta", "cesion de remate", "remate judicial", "procedimiento judicial", "adjudicacion judicial"], "⚖️ Subasta / Cesión remate"),
            (["urge", "urgente", "urje", "venta rapida"], "⚡ Urge venta"),
            (["herencia", "herederos", "sucesion"], "🏛️ Herencia"),
            (["negociable", "escuchan ofertas", "haz tu oferta", "precio negociable"], "🤝 Negociable"),
            (["esquina", "chaflan", "dos calles", "2 calles", "tres calles", "3 calles"], "📐 Esquina / 2 calles"),
            (["patio", "corral", "jardin", "huerto"], "🌳 Patio / Corral"),
            (["agua y luz", "luz y agua", "acometida", "alcantarillado", "suministros a pie"], "💧⚡ Luz y agua"),
            (["escritura", "registrado", "urbano consolidado", "licencia directa"], "📜 Urbano / Escrituras"),
            (["sin comision", "sin comisiones", "0% comision"], "💸 Sin comisión"),
        ]
        for kws, badge in signal_rules:
            if any(k in norm for k in kws) and badge not in signals:
                signals.append(badge)

        return seller_type, signals[:6]

    @staticmethod
    def estimate_turnkey_cost(
        price_eur: Optional[float],
        asset_type: str,
        seller_type: str,
        effective_plot_m2: float,
        surface_built_m2: Optional[float],
    ) -> Dict[str, Any]:
        """
        Calcula coste orientativo real puesto a escriturar (Comunitat Valenciana):
        - Solar de banco/sociedad: 21% IVA + 1,5% AJD.
        - Resto (vivienda / solar de particular): 10% ITP en Comunitat Valenciana.
        - Notaría, Registro y Gestoría: ~2% (mínimo 1.800 €).
        - Para casas a reformar/derribar: estima también el coste de derribo para comparar
          en igualdad de condiciones frente a un solar limpio.
        """
        if not price_eur or price_eur <= 0:
            return {}

        is_bank_plot = seller_type == "banco" and asset_type in ("solar_urbano", "solar_urbanizable")
        if is_bank_plot:
            tax_rate = 0.225
            tax_label = "IVA 21% + AJD 1,5%"
        else:
            tax_rate = 0.10
            tax_label = "ITP 10% (CV)"

        tax_eur = round(price_eur * tax_rate)
        closing_eur = max(1800, round(price_eur * 0.02))
        total_compra_eur = round(price_eur + tax_eur + closing_eur)

        demolition_eur = 0
        if asset_type == "casa_planta_baja":
            ref_built = surface_built_m2 or min(effective_plot_m2 or 120, 180)
            demolition_eur = int(max(9000, min(24000, round(ref_built * 75, -2))))

        total_solar_limpio_eur = total_compra_eur + demolition_eur
        eff_m2_llave = (
            round(total_solar_limpio_eur / effective_plot_m2, 1)
            if effective_plot_m2 and effective_plot_m2 > 0
            else None
        )
        return {
            "tax_label": tax_label,
            "tax_eur": tax_eur,
            "closing_eur": closing_eur,
            "demolition_eur": demolition_eur,
            "total_compra_eur": total_compra_eur,
            "total_solar_limpio_eur": total_solar_limpio_eur,
            "eur_m2_llave": eff_m2_llave,
        }

    @staticmethod
    def estimate_rental_yield(
        price_eur: Optional[float],
        asset_type: str,
        zone_id: str,
        effective_plot_m2: float,
        rooms: Optional[int],
        title: str,
        description: str,
        cost_estimate: Dict[str, Any],
        zdata: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Estima alquiler mensual y rentabilidad bruta/neta anual para pisos y viviendas en Orihuela.
        Incluye compra escriturada (ITP 10% + notaría), reforma estimada si necesita obra y 18% de gastos fijos
        (IBI, comunidad, seguro y mantenimiento/vacancia).
        """
        if asset_type != "piso_o_vivienda" or not price_eur or price_eur < 12000 or not effective_plot_m2 or effective_plot_m2 < 25:
            return {}

        ref_m2_mes = float(zdata.get("ref_alquiler_m2_mes") or (7.5 if zone_id == "orihuela" else 6.8))
        # Curva realista: los primeros 110 m² aportan renta plena y el exceso aporta un 35% adicional
        m2 = float(effective_plot_m2)
        base_rent = min(m2, 110.0) * ref_m2_mes + max(0.0, m2 - 110.0) * ref_m2_mes * 0.35
        if rooms and rooms >= 3:
            base_rent += 35.0
        elif rooms and rooms == 1:
            base_rent -= 30.0

        norm = normalize_text(f"{title} {description}")
        needs_rehab = any(w in norm for w in ("para reformar", "a reformar", "reformar", "de origen", "necesita reforma"))
        reforma_est_eur = int(round(min(m2, 130.0) * 350.0, -2)) if needs_rehab else 0
        if needs_rehab and not reforma_est_eur:
            reforma_est_eur = 18000

        min_cap = 420.0 if zone_id != "orihuela_costa" else 550.0
        max_cap = 1150.0 if zone_id != "orihuela_costa" else 1850.0
        alquiler_mes = int(round(max(min_cap, min(max_cap, base_rent)) / 10.0) * 10)
        alquiler_anual = alquiler_mes * 12
        gastos_anuales = int(round(alquiler_anual * 0.18))
        ingreso_neto_anual = alquiler_anual - gastos_anuales

        total_compra = float(cost_estimate.get("total_compra_eur") or round(price_eur * 1.12))
        inversion_total = round(total_compra + reforma_est_eur)
        bruta_pct = round((alquiler_anual / price_eur) * 100.0, 1)
        neta_pct = round((ingreso_neto_anual / max(1.0, inversion_total)) * 100.0, 1)

        return {
            "alquiler_mes_eur": alquiler_mes,
            "alquiler_anual_eur": alquiler_anual,
            "gastos_anuales_eur": gastos_anuales,
            "cashflow_neto_mes_eur": int(round(ingreso_neto_anual / 12.0)),
            "reforma_est_eur": reforma_est_eur,
            "inversion_total_eur": inversion_total,
            "rentabilidad_bruta_pct": bruta_pct,
            "rentabilidad_neta_pct": neta_pct,
        }

    def analyze_raw_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        """
        Procesa un diccionario crudo de cualquier scraper/portal y devuelve el registro enriquecido.
        """
        title = (item.get("title") or "").strip()
        description = (item.get("description") or "").strip()
        location_raw = (item.get("location") or "").strip()
        url = (item.get("url") or "").strip()
        price_eur = item.get("price_eur")
        if isinstance(price_eur, str):
            price_eur = self._parse_number(price_eur)

        full_text = f"{title} {location_raw} {description} {url}"
        zone_id, zone_name, tier, lat, lon = self.detect_zone(title, description, location_raw, url)
        # Para no descartar viviendas del centro cuya descripción dice "a 20 min de Orihuela Costa / Torrevieja",
        # comprobamos exclusiones de Costa y municipios externos sobre título + ubicación + URL (más zone_id).
        is_costa = (zone_id == "orihuela_costa") or self.is_orihuela_costa(f"{title} {location_raw} {url}")
        if item.get("lat") and item.get("lon"):
            lat, lon = float(item["lat"]), float(item["lon"])

        asset_type, asset_label, is_target_type = self.classify_asset_type(
            title, description, item.get("raw_type", "")
        )

        plot_m2, built_m2, effective_plot_m2 = self.extract_surfaces(
            title,
            description,
            item.get("surface_plot_m2"),
            item.get("surface_built_m2"),
            asset_type=asset_type,
        )

        rooms = item.get("rooms")
        if rooms is None:
            rooms = self.extract_rooms(title, description, asset_type=asset_type)

        max_plot_m2 = float(self.filters.get("max_plot_m2", 2000))
        norm_full = normalize_text(full_text)

        # Zonas en las que interesa verlo todo (Montepinar): no se descarta nada por
        # tipo, superficie ni precio, y todo entra en destacados y en el correo.
        sin_filtro = zone_id in set(self.filters.get("zonas_sin_filtro", []))
        pisos_obj_zonas = set(self.filters.get("pisos_objetivo_zonas", []))
        min_piso_m2 = float(self.filters.get("min_piso_m2", 45))
        es_piso_objetivo = (
            asset_type == "piso_o_vivienda"
            and zone_id in pisos_obj_zonas
            and not is_costa
        )

        if sin_filtro:
            # En estas zonas todo interesa: cualquier tipo entra en destacados.
            if asset_type == "rustico_dudoso":
                asset_label = "Suelo rústico / Huerta"
            is_target_type = True
        elif es_piso_objetivo:
            # Pisos / apartamentos / áticos en Orihuela Centro: objetivo activo
            is_target_type = True

        # Regla estricta: evitar cualquier solar o terreno de más de 2.000 m² o rústico (< 40 €/m²)
        elif effective_plot_m2 > max_plot_m2:
            asset_type = "rustico_dudoso"
            asset_label = f"Descartado (> {int(max_plot_m2)} m² / Rústico)"
            is_target_type = False
        elif asset_type in ("solar_urbano", "solar_urbanizable"):
            ratio_check = (price_eur / effective_plot_m2) if (price_eur and effective_plot_m2 > 0) else 100.0
            if ratio_check < 40.0 and "solar urbano" not in norm_full:
                asset_type = "rustico_dudoso"
                asset_label = "Suelo Rústico / Agrícola"
                is_target_type = False

        # Si es un chalet/casa de más de 155.000€ que no menciona reforma, derribo, casa de pueblo ni planta baja, descartar
        if not sin_filtro and asset_type == "casa_planta_baja" and price_eur and price_eur > 155000:
            if not any(w in norm_full for w in ["reformar", "derribar", "planta baja", "casa de pueblo", "antigua", "solar"]):
                asset_type = "chalet_vivienda"
                asset_label = "Chalet / Vivienda terminada"
                is_target_type = False

        min_hl = self.filters.get("min_highlight_plot_m2", 180)
        if sin_filtro:
            is_highlighted = True
        elif es_piso_objetivo:
            is_highlighted = (effective_plot_m2 == 0 or min_piso_m2 <= effective_plot_m2 <= max_plot_m2)
        else:
            is_highlighted = (
                is_target_type
                and not is_costa
                and min_hl <= effective_plot_m2 <= max_plot_m2
            )

        score, reasons, eur_m2, discount_pct = self.calculate_chollo_score(
            price_eur=price_eur,
            effective_plot_m2=effective_plot_m2,
            zone_id=zone_id,
            asset_type=asset_type,
            title=title,
            description=description,
            price_drop_pct=float(item.get("price_drop_pct", 0.0)),
        )

        seller_type, negotiation_signals = self.detect_seller_and_signals(
            item.get("portal", "Web"), title, description
        )
        if seller_type == "particular" and score < 99:
            score = min(99, score + 4)
            if "Anuncio directo de particular" not in reasons:
                reasons = (["Anuncio directo de particular"] + reasons)[:4]

        cost_estimate = self.estimate_turnkey_cost(
            price_eur=price_eur,
            asset_type=asset_type,
            seller_type=seller_type,
            effective_plot_m2=effective_plot_m2,
            surface_built_m2=built_m2,
        )
        rental_est = self.estimate_rental_yield(
            price_eur=price_eur,
            asset_type=asset_type,
            zone_id=zone_id,
            effective_plot_m2=effective_plot_m2,
            rooms=rooms,
            title=title,
            description=description,
            cost_estimate=cost_estimate,
            zdata=self.zones.get(zone_id, {}),
        )
        if rental_est:
            cost_estimate["rental"] = rental_est

        from src.catastro import build_catastro_url, build_satellite_url, extract_cadastral_ref

        rc = item.get("cadastral_ref") or extract_cadastral_ref(full_text)
        catastro_url = build_catastro_url(lat, lon, rc)
        maps_url = build_satellite_url(lat, lon, f"{location_raw or zone_name}, Orihuela, Alicante")

        # Generar ID estable por URL limpia (conservando ?ID=... en Dayas) o por hash de título+zona
        ext_id = item.get("external_id")
        if not ext_id:
            clean_u = url.rstrip("/") if "dayas.org/inmueble.php" in url.lower() else url.split("?")[0].rstrip("/")
            ext_id = hashlib.sha1(f"{clean_u or title}:{zone_id}".encode("utf-8")).hexdigest()[:14]

        return {
            "id": ext_id,
            "portal": item.get("portal", "Web"),
            "title": title or f"{asset_label} en {zone_name}",
            "url": url,
            "zone_id": zone_id,
            "zone_name": zone_name,
            "tier": tier,
            "location_raw": location_raw or zone_name,
            "lat": lat,
            "lon": lon,
            "asset_type": asset_type,
            "asset_label": asset_label,
            "is_target_type": is_target_type,
            "is_orihuela_costa": is_costa,
            "price_eur": price_eur,
            "surface_plot_m2": plot_m2,
            "surface_built_m2": built_m2,
            "effective_plot_m2": effective_plot_m2,
            "rooms": rooms,
            "eur_per_m2": eur_m2,
            "discount_vs_ref_pct": discount_pct,
            "is_highlighted": is_highlighted,
            "sin_filtro": sin_filtro,
            "chollo_score": score,
            "chollo_reasons": reasons,
            "description": description[:1200],
            "image_url": item.get("image_url", ""),
            "phone": item.get("phone", ""),
            "seller_type": seller_type,
            "negotiation_signals": negotiation_signals,
            "cost_estimate": cost_estimate,
            "cadastral_ref": rc or "",
            "catastro_info": item.get("catastro_info") or {},
            "catastro_url": catastro_url,
            "maps_url": maps_url,
        }
