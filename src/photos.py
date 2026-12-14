# -*- coding: utf-8 -*-
"""
Archivo de fotos de los anuncios y detección de "mismas fotos".

Cada noche, para un cupo de anuncios que aún no tienen fotos guardadas:
1. Descarga la ficha del anuncio y saca la galería (con reglas por portal para quedarse
   con la foto grande de cada imagen y no con miniaturas de "anuncios similares").
2. Descarga cada foto y calcula su huella visual (pHash de 64 bits). La huella sobrevive a
   recortes ligeros, cambios de tamaño, compresión y marcas de agua pequeñas.
3. Guarda las fotos en WebP dentro de la carpeta de la rama `fotos` del repositorio:
   - galería completa para todo lo que no es Orihuela Costa (y para los favoritos o lo que
     cumpla el filtro de la Costa en config.json),
   - solo la portada para el resto de la Costa (de sus demás fotos se guarda la huella).
4. Guarda también la descripción completa de la ficha, para poder leerla si lo retiran.

Después, `buscar_mismas_fotos` compara las huellas de los anuncios archivados hoy con todas
las guardadas: si dos anuncios comparten varias fotos, son el mismo inmueble aunque cambie
la referencia, el precio, el portal o la agencia.
"""

import datetime
import html
import io
import json
import os
import re
import sqlite3
import time
import urllib.parse
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from . import tracking as tk

try:  # Pillow e imagehash solo hacen falta para esta parte
    from PIL import Image  # type: ignore
    import imagehash  # type: ignore

    FOTOS_DISPONIBLE = True
except Exception:  # pragma: no cover
    FOTOS_DISPONIBLE = False

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

IMG_RE = re.compile(
    r"https?:(?:\\u002F|\\?/){2}[^\"'\s<>()\\]+?\.(?:jpe?g|webp|png)(?:\?[^\"'\s<>()\\]*)?", re.IGNORECASE
)
FOTOCASA_RE = re.compile(
    r"https?:(?:\\u002F|\\?/){2}static\.fotocasa\.es(?:\\u002F|\\?/)images(?:\\u002F|\\?/)ads"
    r"(?:\\u002F|\\?/)([0-9a-f-]{20,})(?:\?rule=([a-z0-9_]+))?",
    re.IGNORECASE,
)
OG_RE = re.compile(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', re.IGNORECASE)

BASURA_IMG = re.compile(
    r"logo|favicon|icon|sprite|avatar|banner|placeholder|flag|bandera|statics?/|/assets?/|"
    r"apple-touch|whatsapp-icon|street-map|maps\.google|staticmap|marker|loading|blank\.",
    re.IGNORECASE,
)


def _limpia(u: str) -> str:
    return html.unescape(u.replace("\\u002F", "/").replace("\\/", "/")).strip()


def _id_seguro(lid: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(lid))[:60]


def ruta_foto(lid: str, idx: int) -> str:
    """Ruta relativa (dentro de la rama `fotos`) de la foto número idx de un anuncio."""
    s = _id_seguro(lid)
    return f"{s[:2]}/{s}/{idx:02d}.webp"


# ------------------------------------------------------------------ Galería por portal
def extraer_galeria(raw_html: str, page_url: str, max_fotos: int = 24) -> List[str]:
    """Devuelve las URLs (la mejor versión de cada foto) de la galería de una ficha."""
    host = urllib.parse.urlparse(page_url).netloc.lower()

    # Habitaclia y Fotocasa: static.fotocasa.es/images/ads/<uuid>?rule=...
    # La galería de la ficha usa el tamaño grande (948x542); los "anuncios similares"
    # solo salen en miniatura, así que solo se aceptan los uuid que tienen versión grande.
    if "habitaclia" in host or "fotocasa" in host:
        reglas: Dict[str, Set[str]] = {}
        orden: List[str] = []
        for m in FOTOCASA_RE.finditer(raw_html):
            uid, regla = m.group(1).lower(), (m.group(2) or "original").lower()
            if uid not in reglas:
                reglas[uid] = set()
                orden.append(uid)
            reglas[uid].add(regla)
        grandes = [u for u in orden if any(r.startswith("web_948") or r.startswith("web_1") for r in reglas[u])]
        elegidos = grandes or orden[:1]
        out = []
        for uid in elegidos[:max_fotos]:
            regla = "web_948x542_ar" if "web_948x542_ar" in reglas[uid] else "original"
            out.append(f"https://static.fotocasa.es/images/ads/{uid}?rule={regla}")
        return out

    candidatas = [_limpia(u) for u in IMG_RE.findall(raw_html)]
    og = OG_RE.search(raw_html)
    og_url = _limpia(og.group(1)) if og else ""
    if og_url and og_url.startswith("//"):
        og_url = "https:" + og_url

    # Pisos.com: fotos.imghs.net/<tamaño>/<a>/<b>/<ref>_<n>_<fecha>.jpg
    if "pisos.com" in host:
        fotos = [u for u in candidatas if "fotos.imghs.net" in u]
        ref = None
        base_og = os.path.basename(urllib.parse.urlparse(og_url).path) if "imghs" in og_url else ""
        m = re.match(r"(.+?)_\d+_\d+\.jpe?g$", base_og or (os.path.basename(fotos[0]) if fotos else ""), re.I)
        if m:
            ref = m.group(1)
        # Si el nombre de archivo no trae la referencia (fotos con nombre aleatorio), se
        # usa la carpeta de la foto principal: las de "anuncios similares" están en otras.
        carpeta_ref = None
        if not ref:
            base = og_url if "imghs" in og_url else (fotos[0] if fotos else "")
            if base:
                carpeta_ref = os.path.dirname(urllib.parse.urlparse(base).path).split("/", 2)[-1]
        prefer = ("fch-wp", "xl-wp", "apps-wp", "fchm-wp")
        mejor: Dict[str, Tuple[int, str]] = {}
        orden_k: List[str] = []
        for u in fotos:
            nombre = os.path.basename(urllib.parse.urlparse(u).path)
            if ref and not nombre.startswith(ref + "_"):
                continue  # foto de otro anuncio (similares, destacados...)
            if carpeta_ref and not os.path.dirname(urllib.parse.urlparse(u).path).endswith(carpeta_ref):
                continue
            if "wm-" in u.split("fotos.imghs.net/")[-1].split("/")[0]:
                continue  # versión con marca de agua grande
            tam = u.split("fotos.imghs.net/")[-1].split("/")[0]
            rango = prefer.index(tam) if tam in prefer else len(prefer)
            if nombre not in mejor:
                orden_k.append(nombre)
            if nombre not in mejor or rango < mejor[nombre][0]:
                mejor[nombre] = (rango, u)

        def _num(n: str) -> int:
            mm = re.search(r"_(\d+)_\d+\.jpe?g$", n, re.I)
            return int(mm.group(1)) if mm else 999

        orden_k.sort(key=_num)
        return [mejor[k][1] for k in orden_k][:max_fotos]

    # Resto (inmobiliarias locales, bancos, Idealista vía agencia...): se agrupan las
    # variantes de tamaño de cada foto y, si hay og:image, se quedan solo las fotos de su
    # misma carpeta (las de "otros inmuebles" suelen estar en carpetas distintas).
    def clave(u: str) -> str:
        p = urllib.parse.urlparse(u)
        nombre = os.path.basename(p.path).lower()
        nombre = re.sub(r"(?:[-_](?:\d{2,4}x\d{2,4}|thumb|small|medium|large|lg|sm|md|xl|s))(?=\.\w+$)", "", nombre)
        nombre = re.sub(r"s(?=\.\w+$)", "", nombre) if re.search(r"\d-\d+s\.\w+$", nombre) else nombre
        return nombre

    def carpeta(u: str) -> str:
        p = urllib.parse.urlparse(u)
        d = os.path.dirname(p.path)
        d = re.sub(r"/(?:thumbs?|thumbnails?|small|medium|large|\d{2,4}_\d{2,4}|HOME_WI_\d+)(?=/|$)", "", d, flags=re.I)
        return p.netloc.lower() + d.lower()

    buenas = [u for u in candidatas if not BASURA_IMG.search(u) and not u.lower().endswith(".png")]
    if og_url and not BASURA_IMG.search(og_url):
        buenas = [og_url] + buenas
        base_dir = carpeta(og_url)
        misma = [u for u in buenas if carpeta(u) == base_dir]
        # wp-content/uploads/AAAA/MM es una carpeta compartida por toda la web: no sirve para filtrar
        if len(misma) >= 2 and not re.search(r"wp-content/uploads/\d{4}/\d{2}$", base_dir):
            buenas = misma

    elegidas: Dict[str, str] = {}
    orden_c: List[str] = []
    for u in buenas:
        k = clave(u)
        if k not in elegidas:
            orden_c.append(k)
            elegidas[k] = u
        else:
            # Preferir la versión sin indicador de miniatura
            if re.search(r"thumb|small|_sm|-\d+s\.|/\d{2,3}_\d{2,3}/|HOME_WI_600", elegidas[k], re.I) and not re.search(
                r"thumb|small|_sm|-\d+s\.|/\d{2,3}_\d{2,3}/|HOME_WI_600", u, re.I
            ):
                elegidas[k] = u
    return [elegidas[k] for k in orden_c][:max_fotos]


# ------------------------------------------------------------------ Descarga y huella
def _descargar(sesion, url: str, timeout: int = 20) -> Optional[bytes]:
    try:
        r = sesion.get(url, timeout=timeout, headers={"User-Agent": UA, "Referer": url})
        if r.status_code != 200:
            return None
        ctype = (r.headers.get("Content-Type") or "").lower()
        if ctype and not ctype.startswith("image") and "octet-stream" not in ctype:
            return None
        data = r.content
        if not data or len(data) < 3000 or len(data) > 12_000_000:
            return None
        return data
    except Exception:
        return None


def huella_imagen(data: bytes) -> Optional[Tuple[str, Any]]:
    """Devuelve (phash_hex, imagen_PIL) o None si no es una foto válida."""
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
        if img.width < 200 or img.height < 150:
            return None
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        return str(imagehash.phash(img)), img
    except Exception:
        return None


def guardar_webp(img, destino: str, ancho_max: int, calidad: int) -> Tuple[int, int]:
    os.makedirs(os.path.dirname(destino), exist_ok=True)
    w, h = img.size
    if w > ancho_max:
        img = img.resize((ancho_max, max(1, int(h * ancho_max / w))), Image.LANCZOS)
    if img.mode != "RGB":
        img = img.convert("RGB")
    img.save(destino, "WEBP", quality=calidad, method=4)
    return img.size


def distancia(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


# ------------------------------------------------------------------ Archivador
class ArchivadorFotos:
    def __init__(self, db_path: str, fotos_dir: str, config: Dict[str, Any]):
        self.db_path = db_path
        self.fotos_dir = fotos_dir
        self.cfg = dict(config.get("fotos") or {})
        self.max_fotos = int(self.cfg.get("max_fotos_por_anuncio", 24))
        self.ancho_gal = int(self.cfg.get("galeria_ancho_px", 1024))
        self.ancho_portada = int(self.cfg.get("portada_ancho_px", 480))
        self.favoritos = set(str(x) for x in (self.cfg.get("favoritos") or []))
        self.galeria_costa = self.cfg.get("galeria_costa") or {}
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS listing_photos (
                    listing_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    src_url TEXT,
                    phash TEXT,
                    stored INTEGER DEFAULT 0,
                    width INTEGER,
                    height INTEGER,
                    fetched_at TEXT,
                    PRIMARY KEY (listing_id, idx)
                );
                CREATE INDEX IF NOT EXISTS idx_photos_hash ON listing_photos(phash);
                CREATE TABLE IF NOT EXISTS photo_matches (
                    a TEXT NOT NULL,
                    b TEXT NOT NULL,
                    shared INTEGER,
                    created_at TEXT,
                    PRIMARY KEY (a, b)
                );
                """
            )
            for col, decl in (
                ("photos_status", "TEXT"),
                ("photos_found", "INTEGER DEFAULT 0"),
                ("photos_saved", "INTEGER DEFAULT 0"),
                ("photos_at", "TEXT"),
                ("photos_tries", "INTEGER DEFAULT 0"),
                ("full_description", "TEXT"),
            ):
                try:
                    conn.execute(f"ALTER TABLE listings ADD COLUMN {col} {decl}")
                except Exception:
                    pass

    # -------------------------------------------------------------- Qué se archiva
    def quiere_galeria(self, r: Dict[str, Any]) -> bool:
        """Galería completa para todo lo de fuera de la Costa, los favoritos y la Costa que encaje."""
        if str(r.get("id")) in self.favoritos:
            return True
        if (r.get("zone_id") or "") != "orihuela_costa":
            return True
        tipos = self.galeria_costa.get("tipos") or []
        pmax = self.galeria_costa.get("precio_max_eur")
        if tipos and r.get("asset_type") in tipos:
            if not pmax or (r.get("price_eur") or 9e12) <= float(pmax):
                return True
        return False

    def pendientes(self, limite: int) -> List[Dict[str, Any]]:
        """
        Anuncios vivos a archivar, por prioridad:
        1. fuera de la Costa sin fotos (lo que más te interesa),
        2. los más nuevos primero (son los que antes se pueden perder),
        3. anuncios de la Costa que ahora piden galería completa (bajaron de precio o son favoritos).
        """
        with self._connect() as conn:
            filas = conn.execute(
                """
                SELECT id, url, portal, zone_id, asset_type, price_eur, first_seen_at,
                       photos_status, photos_tries, description
                FROM listings
                WHERE status != 'retirado' AND url LIKE 'http%'
                  AND (photos_status IS NULL
                       OR photos_status = 'cover'
                       OR (photos_status = 'error' AND COALESCE(photos_tries, 0) < 3))
                """
            ).fetchall()
        out = []
        for f in filas:
            d = dict(f)
            if d["photos_status"] == "cover" and not self.quiere_galeria(d):
                continue
            costa = (d.get("zone_id") or "") == "orihuela_costa"
            d["_prio"] = (
                1 if d["photos_status"] == "error" else 0,
                1 if costa and not self.quiere_galeria(d) else 0,
                "" if not d.get("first_seen_at") else "".join(chr(255 - ord(c)) for c in d["first_seen_at"]),
            )
            out.append(d)
        out.sort(key=lambda d: d["_prio"])
        return out[:limite]

    # -------------------------------------------------------------- Ejecución
    def ejecutar(self, max_anuncios: Optional[int] = None, max_minutos: Optional[float] = None,
                 fetch_html=None) -> Dict[str, Any]:
        resumen = {"anuncios": 0, "fotos_vistas": 0, "fotos_guardadas": 0, "errores": 0, "ids": []}
        if not FOTOS_DISPONIBLE:
            print("[Fotos] Faltan Pillow/imagehash: no se archivan fotos hoy.")
            return resumen
        import requests  # type: ignore

        if fetch_html is None:
            from src.scrapers.portals_scraper import http_get as fetch_html  # type: ignore

        max_anuncios = int(max_anuncios or self.cfg.get("max_anuncios_por_noche", 700))
        limite_s = 60.0 * float(max_minutos or self.cfg.get("max_minutos_por_noche", 75))
        inicio = time.time()
        sesion = requests.Session()
        ahora = tk.ahora_iso()

        cola = self.pendientes(max_anuncios)
        print(f"[Fotos] {len(cola)} anuncios en cola para archivar (máx. {max_anuncios}, {int(limite_s/60)} min).")

        for r in cola:
            if time.time() - inicio > limite_s:
                print("[Fotos] Se acabó el tiempo de hoy; el resto queda para la próxima noche.")
                break
            lid = r["id"]
            galeria = self.quiere_galeria(r)
            raw = fetch_html(r["url"], timeout=15, retries=1)
            if not raw:
                self._marcar(lid, "error", 0, 0, ahora, incrementa=True)
                resumen["errores"] += 1
                continue

            urls = extraer_galeria(raw, r["url"], self.max_fotos)
            desc = self._descripcion_completa(raw)
            vistas, guardadas = self._archivar_fotos(sesion, lid, urls, galeria, ahora)
            resumen["fotos_vistas"] += vistas
            resumen["fotos_guardadas"] += guardadas
            resumen["anuncios"] += 1
            resumen["ids"].append(lid)
            estado = "sin_fotos" if vistas == 0 else ("gallery" if galeria else "cover")
            self._marcar(lid, estado, vistas, guardadas, ahora, descripcion=desc)
            time.sleep(0.25)

        print(
            f"[Fotos] Archivados {resumen['anuncios']} anuncios: {resumen['fotos_vistas']} fotos con huella, "
            f"{resumen['fotos_guardadas']} guardadas, {resumen['errores']} fichas sin respuesta."
        )
        return resumen

    def _archivar_fotos(self, sesion, lid: str, urls: List[str], galeria: bool, ahora: str) -> Tuple[int, int]:
        vistas = guardadas = 0
        hashes_vistos: Set[str] = set()
        filas = []
        idx = 0
        for u in urls:
            data = None
            # Pisos.com solo enlaza la primera foto en grande: se pide la versión grande de
            # todas y, si no existe, la que venía en la ficha.
            if "fotos.imghs.net/" in u and "/fch-wp/" not in u:
                data = _descargar(sesion, re.sub(r"fotos\.imghs\.net/[a-z-]+/", "fotos.imghs.net/fch-wp/", u))
            data = data or _descargar(sesion, u)
            if not data:
                continue
            res = huella_imagen(data)
            if not res:
                continue
            ph, img = res
            if ph in hashes_vistos:
                continue  # la misma foto dos veces en la galería
            hashes_vistos.add(ph)
            guardar = galeria or idx == 0
            w = h = None
            if guardar:
                try:
                    w, h = guardar_webp(
                        img,
                        os.path.join(self.fotos_dir, ruta_foto(lid, idx)),
                        self.ancho_gal if galeria else self.ancho_portada,
                        62 if galeria else 58,
                    )
                    guardadas += 1
                except Exception:
                    guardar = False
            filas.append((lid, idx, u, ph, 1 if guardar else 0, w, h, ahora))
            vistas += 1
            idx += 1
        if filas:
            with self._connect() as conn:
                conn.execute("DELETE FROM listing_photos WHERE listing_id = ?", (lid,))
                conn.executemany(
                    "INSERT OR REPLACE INTO listing_photos (listing_id, idx, src_url, phash, stored, width, height, fetched_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    filas,
                )
        return vistas, guardadas

    @staticmethod
    def _descripcion_completa(raw: str) -> str:
        mejor = ""
        for m in re.finditer(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', raw, re.I | re.S):
            try:
                data = json.loads(m.group(1).strip())
            except Exception:
                continue
            for obj in data if isinstance(data, list) else [data]:
                if isinstance(obj, dict) and len(str(obj.get("description") or "")) > len(mejor):
                    mejor = html.unescape(str(obj["description"]))
        if len(mejor) < 200:
            for pat in (
                r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']{40,})["\']',
                r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']{40,})["\']',
                r'"description"\s*:\s*"((?:[^"\\]|\\.){120,})"',
            ):
                m = re.search(pat, raw, re.I)
                if m and len(m.group(1)) > len(mejor):
                    txt = m.group(1)
                    try:
                        txt = json.loads(f'"{txt}"') if pat.startswith('"') else txt
                    except Exception:
                        pass
                    mejor = html.unescape(txt)
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", mejor)).strip()[:6000]

    def _marcar(self, lid: str, estado: str, vistas: int, guardadas: int, ahora: str,
                descripcion: str = "", incrementa: bool = False) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE listings SET
                    photos_status = ?,
                    photos_found = CASE WHEN ? > 0 THEN ? ELSE photos_found END,
                    photos_saved = CASE WHEN ? > 0 THEN ? ELSE photos_saved END,
                    photos_at = ?,
                    photos_tries = COALESCE(photos_tries, 0) + ?,
                    full_description = CASE WHEN LENGTH(?) > LENGTH(COALESCE(full_description, '')) THEN ? ELSE full_description END
                WHERE id = ?
                """,
                (estado, vistas, vistas, guardadas, guardadas, ahora, 1 if incrementa else 0,
                 descripcion, descripcion, lid),
            )


# ------------------------------------------------------------------ Mismas fotos
def buscar_mismas_fotos(db_path: str, ids_nuevos: Iterable[str], config: Dict[str, Any],
                        now_iso: Optional[str] = None) -> Dict[str, Any]:
    """
    Compara las fotos de los anuncios archivados hoy con todas las guardadas.
    Dos anuncios con al menos N fotos casi idénticas (distancia de huella <= D) son el
    mismo inmueble: se juntan en el mismo inmueble del seguimiento y se crea una alerta.
    Se ignoran las fotos "genéricas" que aparecen en muchos anuncios (logos, carteles,
    fotos de la urbanización que usan todas las agencias).
    """
    cfg = config.get("fotos") or {}
    dmax = int(cfg.get("fotos_iguales_distancia_max", 6))
    min_comp = int(cfg.get("fotos_iguales_min_compartidas", 2))
    min_fraccion = float(cfg.get("fotos_iguales_fraccion_min", 0.5))
    ahora = now_iso or tk.ahora_iso()
    nuevos = set(ids_nuevos)
    resultado: Dict[str, Any] = {"parejas": [], "alertas": [], "fusionados": 0}
    if not nuevos:
        return resultado

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        fotos = conn.execute("SELECT listing_id, idx, phash FROM listing_photos WHERE phash IS NOT NULL").fetchall()
        # Índice por bandas: con 64 bits en 8 bandas de 8, dos huellas a distancia <= 7
        # comparten al menos una banda idéntica, así que basta con mirar esos candidatos.
        bandas: Dict[Tuple[int, int], List[int]] = {}
        datos: List[Tuple[str, int, int]] = []
        for i, f in enumerate(fotos):
            v = int(f["phash"], 16)
            datos.append((f["listing_id"], f["idx"], v))
            for b in range(8):
                bandas.setdefault((b, (v >> (8 * b)) & 0xFF), []).append(i)

        def vecinos(i: int) -> Set[int]:
            v = datos[i][2]
            cands: Set[int] = set()
            for b in range(8):
                cands.update(bandas.get((b, (v >> (8 * b)) & 0xFF), ()))
            return {j for j in cands if j != i and bin(v ^ datos[j][2]).count("1") <= dmax}

        por_anuncio: Dict[str, List[int]] = {}
        for i, (lid, _, _) in enumerate(datos):
            por_anuncio.setdefault(lid, []).append(i)

        ya = {(r["a"], r["b"]) for r in conn.execute("SELECT a, b FROM photo_matches").fetchall()}

        for lid in nuevos:
            compartidas: Dict[str, Set[int]] = {}
            for i in por_anuncio.get(lid, []):
                otros = {datos[j][0] for j in vecinos(i)} - {lid}
                if len(otros) > 3:
                    continue  # foto genérica: sale en muchos anuncios distintos
                for o in otros:
                    compartidas.setdefault(o, set()).add(i)
            for otro, fotos_c in compartidas.items():
                n = len(fotos_c)
                if n < min_comp:
                    continue  # una sola foto parecida no basta (fachadas de urbanización, vistas...)
                # Las promociones de obra nueva usan los mismos renders para viviendas distintas:
                # se exige que coincida al menos la mitad de la galería más corta de las dos.
                menor = min(len(por_anuncio.get(lid, [])), len(por_anuncio.get(otro, [])))
                if n < min_fraccion * menor:
                    continue
                a, b = sorted((lid, otro))
                if (a, b) in ya:
                    continue
                ya.add((a, b))
                conn.execute(
                    "INSERT OR IGNORE INTO photo_matches (a, b, shared, created_at) VALUES (?, ?, ?, ?)",
                    (a, b, n, ahora),
                )
                pareja = _fusionar(conn, lid, otro, n, ahora)
                if pareja:
                    resultado["parejas"].append(pareja)
                    if pareja.get("alerta"):
                        resultado["alertas"].append(pareja["alerta"])
                    if pareja.get("fusionado"):
                        resultado["fusionados"] += 1
        conn.commit()
    finally:
        conn.close()
    return resultado


def _fusionar(conn, lid: str, otro: str, n: int, ahora: str) -> Optional[Dict[str, Any]]:
    """Junta los dos anuncios en el mismo inmueble (el más antiguo) y prepara la alerta."""
    a = conn.execute("SELECT * FROM listings WHERE id = ?", (lid,)).fetchone()
    b = conn.execute("SELECT * FROM listings WHERE id = ?", (otro,)).fetchone()
    if not a or not b:
        return None
    a, b = dict(a), dict(b)
    pa, pb = a.get("prop_id"), b.get("prop_id")
    fusionado = False

    if pa and pb and pa != pb:
        fa = conn.execute("SELECT first_listed_at FROM properties WHERE prop_id = ?", (pa,)).fetchone()
        fb = conn.execute("SELECT first_listed_at FROM properties WHERE prop_id = ?", (pb,)).fetchone()
        fa_s = (fa["first_listed_at"] if fa else None) or a.get("first_seen_at") or ahora
        fb_s = (fb["first_listed_at"] if fb else None) or b.get("first_seen_at") or ahora
        destino, origen = (pb, pa) if fb_s <= fa_s else (pa, pb)
        primera = min(fa_s, fb_s)
        conn.execute("UPDATE listings SET prop_id = ? WHERE prop_id = ?", (destino, origen))
        conn.execute("UPDATE listing_spells SET prop_id = ? WHERE prop_id = ?", (destino, origen))
        conn.execute("UPDATE alerts SET prop_id = ? WHERE prop_id = ?", (destino, origen))
        conn.execute("DELETE FROM properties WHERE prop_id = ?", (origen,))
        n_anuncios = conn.execute("SELECT COUNT(*) FROM listings WHERE prop_id = ?", (destino,)).fetchone()[0]
        # Si el otro anuncio ya estaba retirado cuando apareció este, es una republicación
        es_repub = b.get("status") == "retirado" and (a.get("first_seen_at") or "") >= (b.get("delisted_at") or "")
        conn.execute(
            """
            UPDATE properties SET first_listed_at = ?, listings_count = ?,
                   republicaciones = republicaciones + ?, match_reasons_json = ?
            WHERE prop_id = ?
            """,
            (primera, n_anuncios, 1 if es_repub else 0,
             json.dumps([f"{n} fotos iguales"], ensure_ascii=False), destino),
        )
        fusionado = True
        pa = pb = destino

    prop = pa or pb or lid
    estado_b = "retirado" if b.get("status") == "retirado" else "publicado"
    precio_a, precio_b = a.get("price_eur"), b.get("price_eur")
    partes = [f"Comparte {n} fotos con «{(b.get('title') or '')[:80]}» ({b.get('portal')}, {estado_b}, {tk.eur(precio_b)})."]
    if b.get("status") == "retirado" and b.get("delisted_at"):
        partes.append(f"Aquel anuncio se retiró el {str(b['delisted_at'])[:10]}.")
    if precio_a and precio_b and abs(precio_a - precio_b) >= 50:
        dif = precio_a - precio_b
        partes.append(
            f"Este cuesta {tk.eur(precio_a)}: {'%s menos' % tk.eur(-dif) if dif < 0 else '%s más' % tk.eur(dif)}."
        )
    elif precio_a and precio_b:
        partes.append("Mismo precio.")
    alerta = tk._alerta(
        "mismas_fotos", prop, a, " ".join(partes), "|".join(sorted((lid, otro))),
        {"otro_id": otro, "otro_url": b.get("url"), "otro_estado": estado_b, "compartidas": n,
         "precio_otro": precio_b},
    )
    return {"a": lid, "b": otro, "compartidas": n, "fusionado": fusionado, "alerta": alerta}
