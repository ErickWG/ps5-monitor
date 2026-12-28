"""Monitor de aires acondicionados (split, mini split y portatil) en Peru -> alerta por Telegram.

Uso:
  python monitor.py                  # revisa y avisa por Telegram las ofertas nuevas o rebajas
  python monitor.py --list           # solo muestra lo encontrado (no guarda ni avisa)
  python monitor.py --descartados    # muestra lo que el filtro rechazo, para revisarlo
  python monitor.py --test           # mensaje de prueba a Telegram
  python monitor.py --watch 10       # repite cada 10 minutos mientras la ventana siga abierta
  python monitor.py --auto           # lo que corre GitHub Actions: avisos + "todo OK" cada hora

Solo entran aires acondicionados CON STOCK (en tiendas VTEX, comprobado simulando la compra)
y con precio menor a max_price (S/ 1800). config.json: max_price, ubigeo (150101 = Lima), disabled_stores.
"""
import html as htmllib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

DIR = Path(__file__).parent
CONFIG = DIR / "config.json"
SHARED_CONFIG = DIR.parent / "config.json"  # reutiliza tu bot de Telegram
HISTORY = DIR / "history.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"
MIN_PRICE = 500  # por debajo de esto no es un aire acondicionado de verdad


# ---------------------------------------------------------------- configuracion y filtro
def load_config():
    cfg = {}
    for path in (SHARED_CONFIG, CONFIG):
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if path == SHARED_CONFIG:  # del monitor de PS5 solo se toma el bot, no su tope de precio
                data = {k: v for k, v in data.items() if k.startswith("telegram_")}
            cfg.update(data)
    for env, key in (("TELEGRAM_TOKEN", "telegram_token"), ("TELEGRAM_CHAT_ID", "telegram_chat_id")):
        if os.environ.get(env):  # en GitHub Actions vienen de los secretos del repositorio
            cfg[key] = os.environ[env]
    if os.environ.get("AIRE_DISABLED_STORES"):
        cfg["disabled_stores"] = [t.strip() for t in os.environ["AIRE_DISABLED_STORES"].split(",")]
    cfg.setdefault("max_price", 1800)
    return cfg


def norm(text):
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", text).strip()


AC_WORD = re.compile(r"aire acondicionado|acondicionador de aire|\bsplit\b|mini ?split|\ba/c\b|climatizador(?=.*btu)")
BTU = re.compile(r"(\d{1,2}[.,' ]?\d{3}|\d{1,2} ?k)\s*-?\s*btu|btu(?:/h)?\s*:?\s*(\d{1,2}[.,]?\d{3})")
NOT_AC = re.compile(  # en cualquier parte del nombre
    r"\benfriador|air ?cooler|evaporativ|mini aire|\busb\b|recargable|de mano|carpa|automotriz|para autos?\b|\bventana\b|\bducto|cass?ette|\bcasete"
    r"|piso[ -]?techo|fan ?coil|\bvrf\b|\bgmv|chiller|de precision|rooftop|solo unidad|\bfiltro de"
)
PART = re.compile(  # el nombre EMPIEZA por un accesorio, repuesto o servicio
    r"^(?:\d+ )?(?:kit|soporte|base|control|mando|cobertor|funda|filtro|tubo|tuberia|manguera|bomba|gas\b|refrigerante"
    r"|limpiador|protector|deflector|instalacion|servicio|mantenimiento|compresor|capacitor|sensor|tarjeta|motor"
    r"|repuesto|accesorio|sellador|adaptador|extractor|ventilador|calefactor|deshumedecedor|deshumidificador"
    r"|purificador|condensador|evaporador|unidad (?:exterior|condensadora|interior|evaporadora))\b"
)


def btu_of(title):
    m = BTU.search(norm(title))
    if not m:
        return 0
    raw = m.group(1) or m.group(2)
    if "k" in raw:
        return int(raw.replace("k", "").strip()) * 1000
    return int(re.sub(r"\D", "", raw))


CAPACITY = re.compile(r"(?<![\w.,])(9|12|18|24|36)[.,]?000(?![\w.,])")  # "Mabe 18,000" sin decir BTU
MODEL = re.compile(r"\b[a-z]{2,}-?\d{3,}[a-z0-9]*\b")  # "AC7000", "MMT12..."
MIN_PRICE_NO_BTU = 800  # sin capacidad en el nombre se exige un precio de equipo real


def capacity_of(title):
    found = btu_of(title)
    if found:
        return found
    m = CAPACITY.search(norm(title))
    return int(m.group(1)) * 1000 if m else 0


def is_ac(title, price=None):
    t = norm(title)
    if not AC_WORD.search(t) or NOT_AC.search(t) or PART.search(t):
        return False
    if 5000 <= capacity_of(t) <= 60000:
        return True
    return bool(t.startswith("aire acondicionado") and MODEL.search(t) and (price is None or price >= MIN_PRICE_NO_BTU
                                                                            or price == 0))


def kind_of(title):
    return "Portátil" if "portatil" in norm(title) else "Split"


class Store:
    """Acumula lo que se lee en una tienda."""

    def __init__(self, name, cap, ubigeo=""):
        self.name, self.cap, self.ubigeo = name, cap, ubigeo
        self.seen = set()       # aires reconocidos (cualquier precio): prueba que la lectura funciona
        self.rejected = {}      # nombres con "aire"/"split" bajo el tope que el filtro descarto
        self.cands = {}         # url -> candidato (es aire y esta bajo el tope)
        self.catalog = {}        # url -> (nombre, precio con stock o 0) de todo aire publicado
        self.errors = []
        self.items = []         # candidatos con stock confirmado

    def offer(self, url, title, price, extra=""):
        title = re.sub(r"\s+", " ", htmllib.unescape(title or "")).strip()
        in_range = MIN_PRICE <= price < self.cap
        if not is_ac(title, price):
            if in_range and re.search(r"aire|split|btu", norm(title)):
                self.rejected[title] = price
            return
        self.seen.add(url)
        if price or url not in self.catalog:
            self.catalog[url] = (title, price)
        if not in_range:
            return
        old = self.cands.get(url)
        if old is None or price < old["price"]:
            self.cands[url] = {"url": url, "title": title, "price": float(price), "extra": extra}

    def confirm(self, cand):
        self.items.append({"key": f"{self.name}:{cand['url']}", "store": self.name, "title": cand["title"],
                           "price": cand["price"], "url": cand["url"], "extra": cand["extra"],
                           "btu": capacity_of(cand["title"]), "kind": kind_of(cand["title"])})

    def fail(self, what, error):
        code = getattr(error, "code", None)
        if code in (403, 429, 439):
            self.errors.append(f"bloqueada (HTTP {code})")
        else:
            self.errors.append(f"{what}: {str(error)[:60]}")


def http_text(url, timeout=40):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "es-PE,es;q=0.9",
                                               "Accept": "text/html,application/json;q=0.9,*/*;q=0.8"})
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == 2:
                raise
            time.sleep(2)
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2)


def get_many(st, urls, label="ficha"):
    """Descarga varias paginas a la vez; devuelve {url: texto}."""
    def one(u):
        try:
            return u, http_text(u)
        except Exception as e:
            st.fail(label, e)
            return u, None
    with ThreadPoolExecutor(max_workers=6) as ex:
        return {u: t for u, t in ex.map(one, urls) if t is not None}


def ld_json(page):
    """Todos los objetos JSON-LD de una pagina, aplanando @graph."""
    out = []
    for block in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S):
        try:
            data = json.loads(block.strip(), strict=False)
        except ValueError:
            continue
        for d in data if isinstance(data, list) else [data]:
            if isinstance(d, dict):
                out += d.get("@graph", [d])
    return out


def in_stock_price(offers):
    """Menor precio entre las ofertas JSON-LD marcadas InStock (None si no hay)."""
    offers = offers if isinstance(offers, list) else [offers or {}]
    prices = []
    for o in offers:
        if str(o.get("availability", "")).endswith("InStock"):
            try:
                prices.append(float(o.get("price") or o.get("lowPrice") or 0))
            except ValueError:
                pass
    return min([p for p in prices if p > 0], default=None)


# ---------------------------------------------------------------- tiendas VTEX
VTEX = {
    "Oechsle": "https://www.oechsle.pe", "Plaza Vea": "https://www.plazavea.com.pe",
    "Promart": "https://www.promart.pe", "Coolbox": "https://www.coolbox.pe",
    "Wong": "https://www.wong.pe", "Metro": "https://www.metro.pe",
    "Shopstar": "https://www.shopstar.pe", "Carsa": "https://www.carsa.pe",
    "Credivargas": "https://www.credivargas.pe", "Estilos": "https://www.estilos.com.pe",
    "Electrolux": "https://www.electrolux.com.pe", "Makro": "https://www.makro.plazavea.com.pe",
}
AC_QUERIES = ["aire acondicionado", "aire acondicionado split", "aire acondicionado portatil", "mini split"]


def vtex_categories(base):
    """Ids de las categorias de aire acondicionado de la tienda (sin accesorios ni repuestos)."""
    found = []

    def walk(nodes, ids, names):
        for c in nodes:
            i, n = ids + [str(c["id"])], names + [norm(c["name"])]
            if re.search(r"aires? ?-?acondicionado|mini ?split", n[-1]):
                if not re.search(r"automo|accesorio|repuesto|instalacion", " ".join(n)):
                    found.append("/".join(i))
            else:
                walk(c.get("children") or [], i, n)

    walk(json.loads(http_text(base + "/api/catalog_system/pub/category/tree/4")), [], [])
    return found


def vtex_buyable_price(base, sku, seller, ubigeo=None):
    """Simula la compra (no crea pedido): el catalogo a veces anuncia stock que el carrito rechaza."""
    order = {"items": [{"id": sku, "quantity": 1, "seller": seller}], "country": "PER"}
    if ubigeo:
        order["postalCode"] = ubigeo
    body = json.dumps(order).encode()
    req = urllib.request.Request(base + "/api/checkout/pub/orderForms/simulation", data=body,
                                 headers={"User-Agent": UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        items = json.loads(r.read()).get("items") or []
    if items and items[0].get("availability") == "available":
        return (items[0].get("sellingPrice") or 0) / 100
    return None


def fetch_vtex(st, base):
    offers_by_link = {}  # url -> {(precio, sku, vendedor)}

    def read(query, pages):
        for n in range(pages):
            url = f"{base}/api/catalog_system/pub/products/search{query}&_from={n * 50}&_to={n * 50 + 49}"
            try:
                products = json.loads(http_text(url))
            except Exception as e:
                st.fail("busqueda", e)
                return
            for p in products:
                live = set()
                for it in p.get("items", []):
                    for s in it.get("sellers", []):
                        o = s["commertialOffer"]
                        if o.get("AvailableQuantity", 0) > 0 and o.get("IsAvailable") is not False and o.get("Price"):
                            live.add((o["Price"], it["itemId"], s["sellerId"]))
                link = f"{base}/{p.get('linkText', '')}/p"
                # sin stock: se cuenta como visto pero nunca entra (precio 0)
                offers_by_link.setdefault(link, set()).update(live)
                st.offer(link, p.get("productName", ""), min(live)[0] if live else 0)
            if len(products) < 50:
                return

    price = urllib.parse.quote(f"P:[{MIN_PRICE} TO {st.cap - 0.01:.2f}]")
    try:
        categories = vtex_categories(base)
    except Exception as e:
        st.fail("categorias", e)
        categories = []
    for path in categories:
        read(f"?fq=C:/{path}/&fq={price}", 10)
        read(f"?fq=C:/{path}/", 20)  # categoria completa: asi se detecta cualquier producto nuevo
    for q in AC_QUERIES:
        read(f"?ft={urllib.parse.quote(q)}", 2)
    for link, cand in st.cands.items():
        for _price, sku, seller in sorted(offers_by_link.get(link, ()))[:4]:
            try:
                real = vtex_buyable_price(base, sku, seller)
            except Exception as e:
                st.fail("carrito", e)
                continue
            if real and MIN_PRICE <= real < st.cap:
                cand["price"] = real
                try:
                    if st.ubigeo and not vtex_buyable_price(base, sku, seller, st.ubigeo):
                        cand["extra"] = f"⚠️ No envía a tu zona (ubigeo {st.ubigeo}); solo a la suya"
                except Exception as e:
                    st.fail("envio", e)
                st.confirm(cand)
                break


# ---------------------------------------------------------------- Falabella, Sodimac y Tottus
def paged(url, pages):
    return [url if p == 1 else f"{url}{'&' if '?' in url else '?'}page={p}" for p in range(1, pages + 1)]


FALA_SEARCH = ["aire acondicionado", "aire acondicionado split", "aire acondicionado portatil", "mini split",
               "aire acondicionado 9000 btu", "aire acondicionado 12000 btu"]
FALA_PRICE = ["S%2F+500+-+S%2F+1.000", "S%2F+1.000+-+S%2F+2.000"]  # rangos del filtro de precio de la web
FALA = {  # tienda -> (categoria general para recorrer completa con filtro de precio, otras paginas)
    "Falabella": ("https://www.falabella.com.pe/falabella-pe/category/cat6370580/Aire-Acondicionado",
                  ["https://www.falabella.com.pe/falabella-pe/category/cat16480511/Aire-acondicionado-split",
                   "https://www.falabella.com.pe/falabella-pe/category/cat16480465/Aire-acondicionado-portatil"]
                  + ["https://www.falabella.com.pe/falabella-pe/search?Ntt=" + urllib.parse.quote_plus(q)
                     for q in FALA_SEARCH]),
    "Sodimac": ("https://www.sodimac.com.pe/sodimac-pe/lista/cat6370580/Aire-Acondicionado",
                ["https://www.sodimac.com.pe/sodimac-pe/lista/cat16480511/Aire-acondicionado-split",
                 "https://www.sodimac.com.pe/sodimac-pe/lista/cat16480465/Aire-acondicionado-portatil",
                 "https://www.sodimac.com.pe/sodimac-pe/b/aire-acondicionado-12000-btu",
                 "https://www.sodimac.com.pe/sodimac-pe/b/aire-acondicionado-split-12000-btu"]),
    "Tottus": (None, ["https://tottus.falabella.com.pe/tottus-pe/search?Ntt=" + urllib.parse.quote_plus(q)
                      for q in FALA_SEARCH]),
}


def page_props(page):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    return json.loads(m.group(1))["props"]["pageProps"] if m else {}


def find_results(o):
    if isinstance(o, dict):
        r = o.get("results")
        if isinstance(r, list) and r and isinstance(r[0], dict) and "displayName" in r[0]:
            return r
        o = list(o.values())
    if isinstance(o, list):
        for v in o:
            x = find_results(v)
            if x:
                return x
    return None


def money(s):
    return float(re.sub(r"[^\d.]", "", str(s).replace(",", "")) or 0)


def fetch_fala(st, source):
    category, urls = source
    urls = list(urls)
    if category:  # primera pagina de cada rango de precio; de ahi sale cuantas paginas faltan
        firsts = [f"{category}?f.range.derived.price.search={r}" for r in FALA_PRICE]
        for url, page in get_many(st, firsts, "listado").items():
            pg = page_props(page).get("pagination") or {}
            total = -(-pg.get("count", 0) // (pg.get("perPage") or 48))
            urls += [url] + [f"{url}&page={n}" for n in range(2, min(total, 20) + 1)]
    cmr = {}
    for page in get_many(st, urls, "listado").values():
        for p in find_results(page_props(page)) or []:
            public, card = [], None
            for pr in p.get("prices", []):
                v = money((pr.get("price") or ["0"])[0])
                if pr.get("crossed") or v <= 0:  # precio tachado: no es el real
                    continue
                if pr.get("type") == "cmrPrice":
                    card = v
                else:
                    public.append(v)
            if public:
                seller = p.get("sellerName", "")
                if card and card < min(public):
                    cmr[p["url"]] = card
                st.offer(p["url"], p.get("displayName", ""), min(public), f"Vendedor: {seller}" if seller else "")
    for url, page in get_many(st, list(st.cands)).items():  # stock en la ficha
        if '"isPurchaseable":true' in page.replace(" ", ""):
            c = st.cands[url]
            if url in cmr:
                c["extra"] += f" | Con tarjeta CMR: S/ {cmr[url]:,.0f}"
            st.confirm(c)


# ---------------------------------------------------------------- tiendas Magento con listado
MAGENTO = {
    "La Curacao": ["https://www.lacuracao.pe/electrohogar/climatizacion/aires-acondicionados.html?product_list_limit=48"],
    "Efe": ["https://www.efe.com.pe/electrohogar/climatizacion/aires-acondicionados.html?product_list_limit=48"],
    "Sole": ["https://www.sole.com.pe/climatizacion/aires-acondicionados/split.html",
             "https://www.sole.com.pe/climatizacion/aires-acondicionados/portatiles.html"],
    "Tailoy": ["https://www.tailoy.com.pe/catalogsearch/result/?q=aire+acondicionado&product_list_limit=36"],
}


def magento_cards(page):
    for card in re.split(r'(?=<li class="item product product-item)', page)[1:]:
        tag = re.search(r'<a\b[^>]*class="[^"]*product-item-link[^"]*"[^>]*>', card)
        href = tag and re.search(r'href="([^"]+)"', tag.group(0))
        if not href:
            continue
        title = re.sub(r"<[^>]+>|\s+", " ", card[tag.end():card.find("</a>", tag.end())]).strip()
        if len(title) < 20:  # algunas ponen solo la marca; el nombre va en el alt de la imagen
            alt = re.search(r'<img\b[^>]*\balt="([^"]{10,})"', card)
            title = alt.group(1) if alt else title
        prices = [float(a.group(1)) for t in re.findall(r'<[^>]*data-price-type="finalPrice"[^>]*>', card)
                  if (a := re.search(r'data-price-amount="([\d.]+)"', t))]
        if prices:
            yield href.group(1), title, min(prices), card


def fetch_magento(st, urls):
    for page in get_many(st, urls, "listado").values():
        for link, title, price, card in magento_cards(page):
            if "tocart" in card and not re.search(r"agotado|sin stock", card, re.I):
                st.offer(link, title, price)
    for url, page in get_many(st, list(st.cands)).items():
        if not re.search(r'class="stock unavailable"|schema\.org\\?/OutOfStock', page):
            st.confirm(st.cands[url])


# ---------------------------------------------------------------- tiendas por sitemap + JSON-LD
SITEMAPS = {  # tienda -> (sitemap, que urls son de aire acondicionado)
    "Hiraoka": ("https://hiraoka.com.pe/media/sitemap/sitemap.xml",
                r"^https://hiraoka\.com\.pe/aire-acondicionado[^/]*$"),
    "Promas": ("https://www.promas.pe/sitemap.xml", r"/producto/aire-acondicionado"),
}


def fetch_sitemap(st, source):
    sitemap, pattern = source
    try:
        urls = re.findall(r"<loc>([^<]+)</loc>", http_text(sitemap))
    except Exception as e:
        st.fail("sitemap", e)
        return
    subs = [u for u in urls if u.endswith(".xml")]
    for text in get_many(st, subs, "sitemap").values():
        urls += re.findall(r"<loc>([^<]+)</loc>", text)
    for url, page in get_many(st, [u for u in urls if re.search(pattern, u)]).items():
        for d in ld_json(page):
            if d.get("@type") != "Product":
                continue
            price = in_stock_price(d.get("offers"))
            st.offer(url, d.get("name", ""), price or 0)
            if url in st.cands:
                st.confirm(st.cands[url])
            break


LG = "https://www.lg.com/pe/aire-acondicionado-residencial/"
ITEMLISTS = {  # tienda -> (prefijo para nombres que no dicen "aire acondicionado", paginas)
    "LG": ("", [LG + p + "/" for p in ("aire-acondicionado-split-pared-inverter", "aire-acondicionado-artcool-inverter",
                                        "aire-acondicionado-portatil-inverter", "todo-aire-acondicionado-residencial")]),
    "Samsung": ("Aire acondicionado Samsung ", ["https://www.samsung.com/pe/air-conditioners/all-air-conditioners/"]),
    "DC Energy": ("Aire acondicionado split ", ["https://dc-energy.com.pe/tienda-aire.html"]),  # sin stock publicado
}


def fetch_itemlist(st, source):
    prefix, pages = source
    for page in get_many(st, pages, "listado").values():
        for d in ld_json(page):
            main = d.get("mainEntity")
            elements = d.get("itemListElement") or (main.get("itemListElement") if isinstance(main, dict) else None) or []
            for el in elements:
                it = el.get("item") if isinstance(el.get("item"), dict) else el
                name = it.get("name") or ""
                if not name or el.get("@type") == "ListItem" and isinstance(el.get("item"), str):
                    continue
                if not AC_WORD.search(norm(name)):
                    name = prefix + name
                link = it.get("url") or el.get("url") or it.get("@id") or f"{pages[0]}#{name}"
                st.offer(link, name, in_stock_price(it.get("offers")) or 0)
    for c in st.cands.values():
        st.confirm(c)


# ---------------------------------------------------------------- WooCommerce y Shopify
WOO = {"Abancay": "https://abancay.com.pe", "FireCold": "https://firecoldperu.com",
       "Purio": "https://www.purioperu.com", "Friotemp": "https://friotemp.com.pe", "Gree": "https://gree.com.pe",
       "Coldimport": "https://www.coldimport.com.pe", "Refriperu": "https://www.refriperu.com.pe"}
SHOPIFY = {"Imaco": "https://imaco.pe", "Kendal": "https://kendal.pe"}


def fetch_woo(st, base):
    for q in ("btu", "aire acondicionado"):
        for n in (1, 2, 3):
            url = f"{base}/wp-json/wc/store/v1/products?search={urllib.parse.quote(q)}&per_page=100&page={n}"
            try:
                products = json.loads(http_text(url))
            except Exception as e:
                st.fail("busqueda", e)
                break
            for p in products:
                pr = p["prices"]
                price = int(pr.get("price") or 0) / 10 ** pr.get("currency_minor_unit", 2)
                # "consultar por WhatsApp" o precios en otra moneda no cuentan
                buyable = p.get("is_in_stock") and p.get("is_purchasable") and pr.get("currency_code") == "PEN"
                st.offer(p["permalink"], p["name"], price if buyable else 0)
            if len(products) < 100:
                break
    for c in st.cands.values():
        st.confirm(c)


def fetch_shopify(st, base):
    for q in ("aire acondicionado", "aire acondicionado portatil", "aire acondicionado split", "btu"):
        url = (f"{base}/search/suggest.json?q={urllib.parse.quote(q)}"
               "&resources[type]=product&resources[limit]=10")
        try:
            products = json.loads(http_text(url))["resources"]["results"]["products"]
        except Exception as e:
            st.fail("busqueda", e)
            break
        for p in products:
            link = base + p["url"].split("?")[0]
            st.offer(link, p["title"], float(p["price"]) if p.get("available") else 0)
    for c in st.cands.values():
        st.confirm(c)


# ---------------------------------------------------------------- Rheem (tienda oficial)
def fetch_rheem(st, _):
    base = "https://tienda.rheem.com.pe"
    found = {}

    def walk(o):
        if isinstance(o, dict):
            a = o.get("attributes")
            if isinstance(a, dict) and "product.displayName" in a and "product.repositoryId" in a:
                found[a["product.repositoryId"][0]] = a
            o = list(o.values())
        if isinstance(o, list):
            for v in o:
                walk(v)

    try:
        walk(json.loads(http_text(base + "/ccstore/v1/search?Ntt=aire+acondicionado&Nrpp=60")))
        stock = json.loads(http_text(base + "/ccstore/v1/inventories?ids=" + ",".join(found)))["items"] if found else []
    except Exception as e:
        st.fail("catalogo", e)
        return
    available = {i["skuId"] for i in stock if (i.get("stockLevel") or 0) > 0}
    for pid, a in found.items():
        price = round(float((a.get("sku.activePrice") or ["0"])[0]), 2)
        st.offer(base + a.get("product.route", [""])[0], a["product.displayName"][0],
                 price if pid in available else 0)
    for c in st.cands.values():
        st.confirm(c)


# ---------------------------------------------------------------- Juntoz
def fetch_juntoz(st, _):
    decoder = json.JSONDecoder()
    urls = ["https://juntoz.com/catalogo?keywords=" + urllib.parse.quote_plus(q)
            for q in AC_QUERIES + ["aire acondicionado 9000 btu", "aire acondicionado 12000 btu"]]
    for page in get_many(st, urls, "listado").values():
        page = page.replace('\\"', '"')
        for m in re.finditer(r'\{"seoUrl":', page):
            try:
                o, _end = decoder.raw_decode(page[m.start():])
            except ValueError:
                continue
            price = float((o.get("specialPrice") if o.get("hasSpecialPrice") else None) or o.get("price") or 0)
            seller = o.get("storeName", "")
            st.offer("https://juntoz.com/producto/" + o["seoUrl"], o.get("name", ""), price,
                     f"Vendedor: {seller}" if seller else "")
    for url, page in get_many(st, list(st.cands)).items():
        stock = re.search(r'"stock":(\d+)', page.replace('\\"', '"'))
        if stock and int(stock.group(1)) > 0:
            st.confirm(st.cands[url])


# ---------------------------------------------------------------- Mercado Libre (tu PC, con tu sesion)
ML_PROFILE = DIR.parent / "ml_profile"
ML_QUERIES = ["aire-acondicionado", "aire-acondicionado-split", "aire-acondicionado-portatil",
              "aire-acondicionado-12000-btu", "aire-acondicionado-9000-btu"]
ML_CARDS = """() => [...document.querySelectorAll('li.ui-search-layout__item')].map(c => ({
  href: (c.querySelector('a.poly-component__title, a.ui-search-link, a') || {}).href || '',
  title: (c.querySelector('.poly-component__title, .ui-search-item__title, h2, h3') || {}).innerText || '',
  price: (c.querySelector('.poly-price__current .andes-money-amount__fraction') || {}).innerText || '',
  seller: (c.querySelector('.poly-component__seller') || {}).innerText || ''
}))"""


def fetch_mercadolibre(st, _):
    """Chrome sin disfraces: si Mercado Libre no deja pasar a un navegador automatizado, se informa y ya."""
    if not ML_PROFILE.exists():
        st.errors.append("sin sesion guardada en este equipo")
        return
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        st.errors.append("falta Playwright (pip install playwright)")
        return
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(ML_PROFILE), channel="chrome", headless=False, locale="es-PE",
            args=["--window-position=-3000,-3000", "--window-size=1280,900"])
        try:
            pg = ctx.new_page()
            price_filter = f"_PriceRange_{MIN_PRICE}-{int(st.cap) - 1}_NoIndex_True"
            # la primera sin filtro, para comprobar que la lectura funciona; el resto filtradas por precio
            for q in ["aire-acondicionado-12000-btu"] + [q + price_filter for q in ML_QUERIES]:
                pg.goto("https://listado.mercadolibre.com.pe/" + q,
                        wait_until="domcontentloaded", timeout=45000)
                pg.wait_for_timeout(2500)
                if "account-verification" in pg.url or "captcha" in pg.url:
                    st.errors.append("bloqueada (pide verificacion)")
                    return
                for c in pg.evaluate(ML_CARDS):
                    price = float(re.sub(r"[^\d]", "", c["price"]) or 0)
                    st.offer(c["href"].split("#")[0].split("?")[0], c["title"], price, c["seller"].strip())
            for link, cand in sorted(st.cands.items(), key=lambda kv: kv[1]["price"])[:25]:  # stock en la ficha
                pg.goto(link, wait_until="domcontentloaded", timeout=30000)
                pg.wait_for_timeout(1500)
                body = pg.inner_text("body")
                if (re.search(r"comprar ahora|agregar al carrito", body, re.I)
                        and not re.search(r"publicaci[oó]n pausada|sin stock|agotado|finalizada", body, re.I)):
                    meta = pg.query_selector('meta[itemprop="price"]')
                    if meta:
                        cand["price"] = float(meta.get_attribute("content") or cand["price"])
                    if cand["price"] < st.cap:
                        st.confirm(cand)
        finally:
            ctx.close()


# ---------------------------------------------------------------- ejecucion
def sources():
    out = [(n, fetch_vtex, b) for n, b in VTEX.items()]
    out += [(n, fetch_fala, u) for n, u in FALA.items()]
    out += [(n, fetch_magento, u) for n, u in MAGENTO.items()]
    out += [(n, fetch_sitemap, s) for n, s in SITEMAPS.items()]
    out += [(n, fetch_woo, b) for n, b in WOO.items()]
    out += [(n, fetch_shopify, b) for n, b in SHOPIFY.items()]
    out += [(n, fetch_itemlist, src) for n, src in ITEMLISTS.items()]
    out += [("Rheem", fetch_rheem, None), ("Juntoz", fetch_juntoz, None), ("Mercado Libre", fetch_mercadolibre, None)]
    return out


def collect(cfg):
    off = set(cfg.get("disabled_stores", []))

    def run(src):
        name, fn, arg = src
        st = Store(name, cfg["max_price"], cfg.get("ubigeo", "150101"))  # 150101 = Lima
        try:
            fn(st, arg)
        except Exception as e:
            st.fail("error", e)
        return st

    active = [s for s in sources() if s[0] not in off]
    with ThreadPoolExecutor(max_workers=len(active)) as ex:
        return list(ex.map(run, active))


def status_line(st):
    note = f"  [{'; '.join(sorted(set(st.errors))[:2])}]" if st.errors else ""
    return f"{st.name:<14} {len(st.seen):>3} aires leídos, {len(st.items):>2} en oferta con stock{note}"


MANUAL = {  # bloquean al monitor (algunas solo desde GitHub); no se fuerza el bloqueo, se revisan a mano
    "Abancay": "https://abancay.com.pe/?s=aire+acondicionado&post_type=product",
    "Juntoz": "https://juntoz.com/catalogo?keywords=aire+acondicionado",
    "LG": "https://www.lg.com/pe/aire-acondicionado-residencial/todo-aire-acondicionado-residencial/",
    "Samsung": "https://www.samsung.com/pe/air-conditioners/all-air-conditioners/",
    "DC Energy": "https://dc-energy.com.pe/tienda-aire.html",
    "Purio": "https://www.purioperu.com",
    "Ripley": "https://simple.ripley.com.pe/electrohogar/climatizacion/aire-acondicionado",
    "Efe": "https://www.efe.com.pe/electrohogar/climatizacion/aires-acondicionados.html",
    "La Curacao": "https://www.lacuracao.pe/electrohogar/climatizacion/aires-acondicionados.html",
}


def manual_note(stores):
    """Enlaces de las tiendas que no se pudieron leer en esta revision."""
    read = {st.name for st in stores if st.seen}
    lines = [f"  {name}: {url}" for name, url in MANUAL.items() if name not in read]
    return "Revísalas a mano (no dejan entrar al monitor):\n" + "\n".join(lines) if lines else ""


def dedupe(items):
    """Mismo equipo al mismo precio en varias tiendas (Falabella/Sodimac...) se muestra una sola vez."""
    groups = {}
    for i in sorted(items, key=lambda x: (x["price"], x["store"])):
        g = groups.setdefault((norm(i["title"]), i["price"]), dict(i, stores=[]))
        if i["store"] not in [s for s, _ in g["stores"]]:
            g["stores"].append((i["store"], i["url"]))
    return list(groups.values())


def describe(g):
    links = "\n".join(f"  {store}: {url}" for store, url in g["stores"])
    extra = f"\n  {g['extra']}" if g.get("extra") else ""
    size = f"{g['btu']:,} BTU" if g["btu"] else "(BTU no indicado)"
    return f"S/ {g['price']:,.0f} · {g['kind']} {size}\n  {g['title']}{extra}\n{links}"


def send_telegram(cfg, text):
    if not cfg.get("telegram_token") or not cfg.get("telegram_chat_id"):
        sys.exit("Falta telegram_token / telegram_chat_id en config.json")
    data = urllib.parse.urlencode({"chat_id": cfg["telegram_chat_id"], "text": text,
                                   "disable_web_page_preview": "true"}).encode()
    url = f"https://api.telegram.org/bot{cfg['telegram_token']}/sendMessage"
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20) as r:
        return json.loads(r.read())


def send_blocks(cfg, header, blocks):
    """Junta las ofertas en pocos mensajes (limite de Telegram: 4096 caracteres)."""
    message = header
    for block in blocks:
        if len(message) + len(block) + 2 > 3900:
            send_telegram(cfg, message)
            message = header + " (cont.)"
        message += "\n\n" + block
    send_telegram(cfg, message)


def track_news(state, stores):
    """Apunta los aires que no existian antes (la primera lectura de cada tienda solo sirve de base)."""
    known = state.setdefault("catalog", {})
    news = state.setdefault("news", [])
    for st in stores:
        if not st.catalog and st.errors:  # tienda caida o bloqueada: no sirve de base
            continue
        before = set(known.get(st.name, []))
        if st.name in known:  # una tienda vacia tambien cuenta: su primer producto es novedad
            for url, (title, price) in st.catalog.items():
                if url not in before:
                    news.append([st.name, title, price, url])
        known[st.name] = sorted(before | set(st.catalog))


def news_text(news, limit=8):
    if not news:
        return ""
    lines = [f"🆕 Aires nuevos publicados: {len(news)}"]
    for store, title, price, url in sorted(news, key=lambda n: (not n[2], n[2]))[:limit]:
        value = f"S/ {price:,.0f}" if price else "sin stock o sin precio"
        lines.append(f"• {title[:70]}\n  {store} · {value}\n  {url}")
    if len(news) > limit:
        lines.append(f"(y {len(news) - limit} más)")
    return "\n".join(lines)


def check(cfg):
    """Una revision completa con avisos."""
    state = json.loads(HISTORY.read_text(encoding="utf-8")) if HISTORY.exists() else {}
    skipped = set()
    # Mercado Libre abre una ventana de Chrome: en modo automatico basta revisarla una vez por hora
    if cfg.get("watching") and time.time() - state.get("ml_last", 0) < 55 * 60:
        skipped.add("Mercado Libre")
    else:
        state["ml_last"] = time.time()
    stores = collect(dict(cfg, disabled_stores=list(cfg.get("disabled_stores", [])) + list(skipped)))
    for st in stores:
        print(status_line(st))
    items = [i for st in stores for i in st.items]
    last = state.get("prices", {})  # key -> ultimo precio avisado o visto con stock
    seen_now = {i["key"]: i["price"] for i in items}
    track_news(state, stores)
    fresh = []
    for i in items:
        before = last.get(i["key"])
        if before is None:
            fresh.append(i)
        elif i["price"] < before * (1 - cfg.get("min_drop_percent", 1) / 100):
            fresh.append(dict(i, extra=f"Bajó: antes S/ {before:,.0f}. {i['extra']}".strip()))
    if fresh:
        groups = dedupe(fresh)
        send_blocks(cfg, f"❄️ Aires acondicionados a menos de S/ {cfg['max_price']:,.0f} (con stock): {len(groups)}",
                    [describe(g) for g in groups] + [manual_note(stores)])
        print(f"Aviso enviado: {len(groups)} ofertas")
    else:
        print("Sin novedades")
    failed = {st.name for st in stores if st.errors} | skipped
    for key, price in last.items():  # si una tienda fallo, se conserva lo que ya se sabia de ella
        if key.split(":", 1)[0] in failed:
            seen_now.setdefault(key, price)
    state["prices"] = seen_now

    hour = datetime.now(timezone(timedelta(hours=-5))).strftime("%Y-%m-%d %H")
    if cfg.get("watching") and state.get("heartbeat") != hour:  # "todo OK" una vez por hora
        ok = sum(1 for st in stores if not st.errors)
        cheapest = min(items, key=lambda x: x["price"], default=None)
        broken = [st.name for st in stores if not st.seen and (state["catalog"].get(st.name) or st.name in MANUAL)]
        text = (f"✅ Monitor de aires OK\n{len(items)} ofertas con stock bajo S/ {cfg['max_price']:,.0f}; "
                f"{ok} de {len(stores)} tiendas leídas sin errores")
        if cheapest:
            text += f"\nLa más barata: S/ {cheapest['price']:,.0f} ({cheapest['store']})"
            if cheapest["extra"]:
                text += f"\n{cheapest['extra']}"
        if broken:
            text += "\n⚠️ No pude leer (revísalas a mano): " + ", ".join(broken)
            if "Abancay" in broken:
                text += "\nAbancay: " + MANUAL["Abancay"]
        if state["news"]:
            text += "\n\n" + news_text(state["news"])
        send_telegram(cfg, text)
        state["heartbeat"], state["news"] = hour, []
    state["news"] = state["news"][-100:]
    HISTORY.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = sys.argv[1:]
    cfg = load_config()
    if "--test" in args:
        send_telegram(cfg, "Monitor de aires acondicionados funcionando OK")
        return print("Mensaje enviado")
    if "--list" in args or "--descartados" in args:
        stores = collect(cfg)
        if "--descartados" in args:
            for st in stores:
                for title, price in sorted(st.rejected.items(), key=lambda kv: kv[1]):
                    print(f"S/ {price:>6,.0f}  {st.name:<13} {title[:90]}")
            return
        for g in dedupe([i for st in stores for i in st.items]):
            print(describe(g) + "\n")
        print("\n".join(status_line(st) for st in stores))
        print("\n" + manual_note(stores))
        return
    if "--watch" in args:
        pos = args.index("--watch") + 1
        minutes = int(args[pos]) if pos < len(args) else 10
        cfg["watching"] = True
        while True:
            try:
                check(cfg)
            except Exception as e:
                print("[!] La revisión falló:", e)
            print(f"Siguiente revisión en {minutes} min ({datetime.now():%H:%M})")
            time.sleep(minutes * 60)
    cfg["watching"] = "--auto" in args
    check(cfg)


if __name__ == "__main__":
    main()
