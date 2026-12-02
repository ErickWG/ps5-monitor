"""Monitor de precios de PS5 en Peru -> alerta por Telegram.

Uso:
  python monitor.py              # revisa precios, alerta si hay oferta
  python monitor.py --list       # solo muestra lo encontrado (no guarda ni alerta)
  python monitor.py --test       # manda un mensaje de prueba a Telegram
  python monitor.py --login-ml   # una sola vez: inicia sesion en Mercado Libre
Solo se consideran productos CON STOCK verificado.
"""
import json, re, statistics, sys, urllib.parse, urllib.request
from datetime import datetime
from pathlib import Path

DIR = Path(__file__).parent
HISTORY = DIR / "history.json"
CONFIG = DIR / "config.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"

MIN_PRICE = 1500  # descarta accesorios/juegos
MUST_HAVE = re.compile(r"\b(ps5|play ?station ?5)\b", re.I)
IS_CONSOLE = re.compile(r"\bconsola\b|\bconsole\b|\bbundle\b|\bpack\b|\bslim\b|\bpro\b|\bdigital\b|\blectora\b", re.I)
NOT_CONSOLE = re.compile(
    r"mando|control(ador)?\b|dualsense|dualshock|cargador|estaci[oó]n|funda|"
    r"audifono|auricular|headset|pulse|camara|c[aá]mara|base\b|soporte|"
    r"juego\b|videojuego|disco\b|ssd|tarjeta|gift|membres|suscrip|case\b|"
    r"skin|cable|hdmi|vr2?\b|portal|volante|stand\b|enfriador|cooler|"
    r"bater[ií]a|repuesto|lector externo|accesorio",
    re.I,
)
NO_STOCK = re.compile(r"agotado|sin stock|unavailable|no disponible|preventa|pre-venta|pausada", re.I)


def load_config():
    """config.json en tu PC; en GitHub Actions se usan variables de entorno (secretos)."""
    import os
    cfg = json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}
    for env, key in (("TELEGRAM_TOKEN", "telegram_token"), ("TELEGRAM_CHAT_ID", "telegram_chat_id")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    if os.environ.get("MAX_PRICE"):
        cfg["max_price"] = float(os.environ["MAX_PRICE"])
    if not cfg.get("telegram_token") or not cfg.get("telegram_chat_id"):
        sys.exit("Falta config.json o las variables TELEGRAM_TOKEN / TELEGRAM_CHAT_ID")
    return cfg


def http_text(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def is_console_title(title):
    return bool(MUST_HAVE.search(title) and IS_CONSOLE.search(title) and not NOT_CONSOLE.search(title))


# ---------------------------------------------------------------- tiendas VTEX
VTEX = {
    "Oechsle": "https://www.oechsle.pe",
    "Plaza Vea": "https://www.plazavea.com.pe",
    "Coolbox": "https://www.coolbox.pe",
    "Promart": "https://www.promart.pe",
    "Wong": "https://www.wong.pe",
    "Metro": "https://www.metro.pe",
    "Shopstar": "https://www.shopstar.pe",
}
VTEX_QUERIES = ["consola ps5", "playstation 5", "ps5 pro", "ps5 slim"]


def best_vtex_offer(p):
    """Oferta mas barata con stock real entre TODOS los items/sellers."""
    best = None
    for it in p.get("items", []):
        for sl in it.get("sellers", []):
            o = sl.get("commertialOffer") or {}
            if o.get("AvailableQuantity", 0) <= 0 or o.get("IsAvailable") is False:
                continue
            if (o.get("Price") or 0) < MIN_PRICE:
                continue
            if best is None or o["Price"] < best["Price"]:
                best = o
    return best


def fetch_vtex(name, base):
    found = {}
    for q in VTEX_QUERIES:
        url = f"{base}/api/catalog_system/pub/products/search?ft={urllib.parse.quote(q)}&_from=0&_to=49"
        try:
            products = json.loads(http_text(url))
        except Exception as e:
            print(f"[!] {name} ({q}): {e}")
            continue
        for p in products:
            title = p.get("productName", "")
            if not is_console_title(title):
                continue
            offer = best_vtex_offer(p)
            if not offer:  # sin stock en todos los vendedores
                continue
            key = f"{name}:{p['productId']}"
            found[key] = {"key": key, "store": name, "title": title, "price": float(offer["Price"]),
                          "url": f"{base}/{p.get('linkText', '')}/p"}
    return list(found.values())


# ---------------------------------------------------------------- Tailoy (Magento)
TAILOY = "https://www.tailoy.com.pe"


MAGENTO = {  # tienda -> web base
    "Tailoy": TAILOY,
    "Hiraoka": "https://www.hiraoka.com.pe",
    "La Curacao": "https://www.lacuracao.pe",
    "Efe": "https://www.efe.com.pe",
}
MAGENTO_QUERIES = ["ps5", "playstation 5", "consola ps5", "ps5 pro", "ps5 slim"]


def magento_cards(html):
    """Tarjetas de producto de una busqueda Magento: (link, titulo, precio_final, html_de_la_tarjeta)."""
    out = []
    for card in re.split(r'(?=<li class="item product product-item)', html)[1:]:
        tag = re.search(r'<a\b[^>]*class="[^"]*product-item-link[^"]*"[^>]*>', card)
        if not tag:
            continue
        href = re.search(r'href="([^"]+)"', tag.group(0))
        title = re.sub(r"<[^>]+>|\s+", " ", card[tag.end():card.find("</a>", tag.end())]).strip()
        if len(title) < 20:  # algunas tiendas (Hiraoka) ponen solo la marca; el nombre real va en el alt de la imagen
            import html as _html
            alt = re.search(r'<img\b[^>]*\balt="([^"]{10,})"', card)
            if alt:
                title = re.sub(r"\s+", " ", _html.unescape(alt.group(1))).strip()
        prices = []
        for t in re.findall(r'<[^>]*data-price-type="finalPrice"[^>]*>', card):
            a = re.search(r'data-price-amount="([\d.]+)"', t)
            if a:
                prices.append(float(a.group(1)))
        if href and title and prices:
            out.append((href.group(1), title, min(prices), card))
    return out


def fetch_magento(name, base):
    found = {}
    for q in MAGENTO_QUERIES:
        url = f"{base}/catalogsearch/result/?q={urllib.parse.quote(q)}&product_list_limit=36"
        try:
            html = http_text(url)
        except Exception as e:
            print(f"[!] {name} ({q}): {e}")
            continue
        for link, title, price, card in magento_cards(html):
            if not is_console_title(title) or price < MIN_PRICE:
                continue
            if "tocart" not in card or NO_STOCK.search(card):
                continue
            found[link] = {"link": link, "title": title, "price": price}
    out = []
    for f in found.values():  # 2da validacion de stock en la ficha del producto
        try:
            page = http_text(f["link"])
        except Exception:
            continue
        if "product-addtocart-button" not in page or re.search(r'class="stock unavailable"|agotado|sin stock', page, re.I):
            continue
        out.append({"key": f"{name}:{f['link']}", "store": name, "title": f["title"],
                    "price": f["price"], "url": f["link"]})
    return out


def fetch_tailoy():
    return fetch_magento("Tailoy", TAILOY)


# ---------------------------------------------------------------- Falabella, Tottus y Sodimac (misma plataforma)
FALA_QUERIES = ["consola ps5", "ps5 pro", "playstation 5", "ps5 slim"]


def _paged(url, pages=(1, 2, 3)):
    """Cada pagina trae ~48 productos; las consolas pueden estar en la 2 o 3."""
    sep = "&" if "?" in url else "?"
    return [url if p == 1 else f"{url}{sep}page={p}" for p in pages]


def _search_urls(prefix, queries=FALA_QUERIES, pages=(1,)):
    return [u for q in queries for u in _paged(prefix + urllib.parse.quote_plus(q), pages)]


FALA = {  # tienda -> paginas a leer (busquedas y colecciones)
    "Falabella": _search_urls("https://www.falabella.com.pe/falabella-pe/search?Ntt=", pages=(1, 2)) + [
        u for base in ("https://www.falabella.com.pe/falabella-pe/collection/ps5",
                       "https://www.falabella.com.pe/falabella-pe/collection/ps5-pro",
                       "https://www.falabella.com.pe/falabella-pe/shop/ps5") for u in _paged(base)],
    "Tottus": _search_urls("https://tottus.falabella.com.pe/tottus-pe/search?Ntt="),
    # Sodimac no trae resultados en su busqueda; si en sus paginas de marca
    "Sodimac": _paged("https://www.sodimac.com.pe/sodimac-pe/b/ps5") + ["https://www.sodimac.com.pe/sodimac-pe/b/playstation"],
}


def next_data(html):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    return json.loads(m.group(1)) if m else None


def find_results(o):
    if isinstance(o, dict):
        r = o.get("results")
        if isinstance(r, list) and r and isinstance(r[0], dict) and "displayName" in r[0]:
            return r
        for v in o.values():
            x = find_results(v)
            if x:
                return x
    elif isinstance(o, list):
        for v in o:
            x = find_results(v)
            if x:
                return x
    return None


def money(s):
    return float(re.sub(r"[^\d.]", "", str(s).replace(",", "")) or 0)


def fetch_falabella(name, pages):
    """Precio = el publico (evento/internet), NO el tachado ni el exclusivo de tarjeta CMR; este va aparte."""
    found = {}
    for page_url in pages:
        try:
            res = find_results(next_data(http_text(page_url, timeout=40)) or {}) or []
        except Exception as e:
            print(f"[!] {name} ({page_url.rsplit('/', 1)[-1][:30]}): {e}")
            continue
        for p in res:
            title = p.get("displayName", "")
            if not is_console_title(title):
                continue
            public, cmr = [], None
            for pr in p.get("prices", []):
                v = money((pr.get("price") or ["0"])[0])
                if pr.get("crossed") or v <= 0:
                    continue
                if pr.get("type") == "cmrPrice":
                    cmr = v
                else:
                    public.append(v)
            if not public or min(public) < MIN_PRICE:
                continue
            found[p["url"]] = {"title": title, "price": min(public), "cmr": cmr, "seller": p.get("sellerName", "")}
    out = []
    for url, f in found.items():  # validar stock en la ficha (isPurchaseable)
        try:
            page = http_text(url, timeout=40)
        except Exception:
            continue
        if '"isPurchaseable":true' not in page.replace(" ", ""):
            continue
        extra = f"Vendedor: {f['seller']}" if f["seller"] else ""
        if f["cmr"] and f["cmr"] < f["price"]:
            extra += f"{' | ' if extra else ''}Con tarjeta CMR: S/ {f['cmr']:,.0f}"
        out.append({"key": f"{name}:{url}", "store": name, "title": f["title"], "price": f["price"],
                    "url": url, "extra": extra})
    return out


# ---------------------------------------------------------------- Juntoz (marketplace)
JUNTOZ_QUERIES = ["consola ps5", "ps5 pro", "playstation 5", "ps5 slim"]


def fetch_juntoz():
    """Los productos vienen como JSON dentro de la pagina. Precio = precio especial (actual), no el tachado."""
    found = {}
    dec = json.JSONDecoder()
    for q in JUNTOZ_QUERIES:
        try:
            html = http_text("https://juntoz.com/catalogo?keywords=" + urllib.parse.quote_plus(q), timeout=40)
        except Exception as e:
            print(f"[!] Juntoz ({q}): {e}")
            continue
        html = html.replace('\\"', '"')
        for m in re.finditer(r'\{"seoUrl":', html):
            try:
                o, _ = dec.raw_decode(html[m.start():])
            except ValueError:
                continue
            title = o.get("name", "")
            price = float((o.get("specialPrice") if o.get("hasSpecialPrice") else None) or o.get("price") or 0)
            if not is_console_title(title) or price < MIN_PRICE:
                continue
            found[o["seoUrl"]] = {"title": title, "price": price, "seller": o.get("storeName", "")}
    out = []
    for seo, f in found.items():  # validar stock en la ficha ("stock":N)
        url = "https://juntoz.com/producto/" + seo
        try:
            page = http_text(url, timeout=40).replace('\\"', '"')
        except Exception:
            continue
        st = re.search(r'"stock":(\d+)', page)
        if not st or int(st.group(1)) <= 0:
            continue
        out.append({"key": f"Juntoz:{seo}", "store": "Juntoz", "title": f["title"], "price": f["price"],
                    "url": url, "extra": f"Vendedor: {f['seller']}" if f["seller"] else ""})
    return out


# ---------------------------------------------------------------- Mercado Libre (navegador con tu sesion)
ML_PROFILE = DIR / "ml_profile"
ML_SELLERS = re.compile(r"sony|play ?station|tai ?loy|unlimited ?games", re.I)
ML_QUERIES = ["consola ps5", "ps5 pro", "ps5 slim", "playstation 5", "ps5 tailoy", "ps5 unlimited games"]


def ml_context(p, hidden):
    """Usa el Chrome instalado (no el Chromium de Playwright) y oculta la marca de automatizacion."""
    # ML bloquea el modo headless, asi que se usa ventana real, movida fuera de la pantalla
    args = ["--disable-blink-features=AutomationControlled"]
    if hidden:
        args += ["--window-position=-3000,-3000", "--window-size=1280,900"]
    kw = dict(headless=False, locale="es-PE", ignore_default_args=["--enable-automation"], args=args)
    try:
        return p.chromium.launch_persistent_context(str(ML_PROFILE), channel="chrome", **kw)
    except Exception:
        return p.chromium.launch_persistent_context(str(ML_PROFILE), **kw)


def ml_login():
    """Abre Chrome NORMAL (sin automatizacion, para que reCAPTCHA funcione) con el perfil del monitor."""
    import os, subprocess
    cands = [os.environ.get(v, "") + r"\Google\Chrome\Application\chrome.exe"
             for v in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
    chrome = next((c for c in cands if Path(c).exists()), None)
    if not chrome:
        sys.exit("No encontre Chrome instalado")
    ML_PROFILE.mkdir(exist_ok=True)
    subprocess.Popen([chrome, f"--user-data-dir={ML_PROFILE}", "--no-first-run",
                      "https://www.mercadolibre.com.pe/login"])
    print("1) Inicia sesion en Mercado Libre en la ventana de Chrome que se abrio.")
    print("2) Cuando veas tu cuenta, CIERRA esa ventana de Chrome por completo.")
    input("3) Presiona Enter aqui... ")


JS_CARDS = """() => [...document.querySelectorAll('li.ui-search-layout__item, div.poly-card')].map(c => ({
  text: c.innerText,
  href: (c.querySelector('a.poly-component__title, a.ui-search-link, a') || {}).href || '',
  title: (c.querySelector('.poly-component__title, .ui-search-item__title, h2, h3') || {}).innerText || '',
  price: (c.querySelector('.poly-price__current .andes-money-amount__fraction')
       || c.querySelector('.andes-money-amount:not(.andes-money-amount--previous) .andes-money-amount__fraction') || {}).innerText || '',
  seller: (c.querySelector('.poly-component__seller, .ui-search-official-store-label, .poly-component__official-store') || {}).innerText || ''
}))"""


SELLER_RE = re.compile(r"(?:^|\n)\s*(?:Vendido por|Tienda oficial(?: de)?|Por)\s*:?\s*\n?\s*([^\n]{2,60})", re.I)


def ml_seller(c):
    """Nombre del vendedor segun la tarjeta (campo propio o linea 'Por X'). Nunca el titulo."""
    if c["seller"].strip():
        return c["seller"]
    m = SELLER_RE.search(c["text"])
    return m.group(1) if m else ""


JS_PDP = """() => {
  const t = s => [...document.querySelectorAll(s)].slice(0, 4).map(e => e.innerText).join(' | ');
  // precio ACTUAL (no el tachado): meta de la ficha > segunda linea sin 'previous' > cualquiera sin 'previous'
  const meta = document.querySelector('meta[itemprop="price"]');
  const el = document.querySelector('.ui-pdp-price__second-line .andes-money-amount:not(.andes-money-amount--previous) .andes-money-amount__fraction')
          || document.querySelector('.ui-pdp-price .andes-money-amount:not(.andes-money-amount--previous) .andes-money-amount__fraction');
  return {
    seller: t('.ui-pdp-seller__header, .ui-pdp-seller__header__title, .ui-pdp-seller__link-trigger, .ui-vpp-official-store-label'),
    meta: meta ? meta.content : '',
    price: el ? el.innerText : '',
    body: document.body.innerText
  };
}"""


def ml_check_page(pg, link):
    """Abre la publicacion y devuelve vendedor, precio y si hay stock (o None si no cargo)."""
    try:
        pg.goto(link, wait_until="domcontentloaded", timeout=30000)
        pg.wait_for_timeout(2000)
        d = pg.evaluate(JS_PDP)
    except Exception as e:
        print(f"[!] ML ficha: {e}")
        return None
    body = d["body"]
    seller = d["seller"].strip()
    if not seller:  # plan B: texto "Vendido por X" en la ficha
        m = SELLER_RE.search(body)
        seller = m.group(1) if m else ""
    paused = re.search(r"publicaci[oó]n pausada|sin stock|agotado|no est[aá] disponible|finalizada", body, re.I)
    can_buy = re.search(r"comprar ahora|agregar al carrito", body, re.I)
    try:  # meta trae "2899" o "2899.00"; el texto visible trae "2.899" (punto de miles)
        price = float(d["meta"]) if d["meta"] else float(re.sub(r"[^\d]", "", d["price"]) or 0)
    except ValueError:
        price = float(re.sub(r"[^\d]", "", d["price"]) or 0)
    return {"seller": seller[:80], "price": price, "in_stock": bool(can_buy and not paused)}


def debug_ml():
    """Muestra que ve el script en Mercado Libre (para diagnosticar)."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        show = "--show" in sys.argv
        ctx = ml_context(p, hidden=not show)
        pg = ctx.new_page()
        pg.goto("https://listado.mercadolibre.com.pe/consola-ps5", wait_until="load", timeout=60000)
        pg.wait_for_timeout(8000)
        pg.screenshot(path=str(DIR / "debug_ml.png"))
        txt = re.sub(r"\s+", " ", pg.inner_text("body"))[:300]
        print("Modo:", "VISIBLE" if show else "oculto")
        print("Texto de la pagina:", repr(txt))
        print("URL final:", pg.url)
        print("Titulo:", pg.title())
        print("Sesion iniciada (cookie):", any(c["name"] in ("orguseridp", "orgnickp", "ssid") for c in ctx.cookies()))
        cards = pg.evaluate(JS_CARDS)
        print("Tarjetas encontradas:", len(cards))
        from collections import Counter
        print("\nVENDEDORES en las", len(cards), "tarjetas:")
        for name, n in Counter(ml_seller(c).strip() or "(sin vendedor visible)" for c in cards).most_common():
            print(f"  {n:3d}  {name}  {'<-- PERMITIDO' if ML_SELLERS.search(name) else ''}")
        print("\nPERMITIDOS (consolas con vendedor valido):")
        for c in cards:
            sv = ml_seller(c)
            if ML_SELLERS.search(sv) and is_console_title(c["title"]):
                print(f"  S/ {c['price']:>6} | {sv.strip():<12} | {re.sub(chr(10), ' ', c['title'])[:70]}")
        ctx.close()


def fetch_mercadolibre():
    if not ML_PROFILE.exists():
        print("Mercado Libre: omitido (corre una vez: python monitor.py --login-ml)")
        return []
    from playwright.sync_api import sync_playwright
    cap = load_config().get("max_price", 2500)
    cands = {}
    with sync_playwright() as p:
        ctx = ml_context(p, hidden=True)
        pg = ctx.new_page()
        for q in ML_QUERIES:
            try:
                pg.goto("https://listado.mercadolibre.com.pe/" + urllib.parse.quote(q.replace(" ", "-")),
                        wait_until="domcontentloaded", timeout=45000)
                pg.wait_for_timeout(2500)
                if "account-verification" in pg.url:
                    print("[!] Mercado Libre pide verificacion: corre python monitor.py --login-ml de nuevo")
                    break
                cards = pg.evaluate(JS_CARDS)
            except Exception as e:
                print(f"[!] ML ({q}): {e}")
                continue
            for c in cards:
                title = re.sub(r"\s+", " ", c["title"]).strip()
                price = float(re.sub(r"[^\d]", "", c["price"]) or 0)
                if not is_console_title(title) or price < MIN_PRICE:
                    continue
                seller = ml_seller(c).strip()
                if seller and not ML_SELLERS.search(seller):  # vendedor visible y no permitido
                    continue
                if not seller and price >= cap:  # vendedor oculto: solo vale la pena abrirla si podria alertar
                    continue
                cands[c["href"].split("#")[0].split("?")[0]] = {"title": title, "price": price}
        out = []
        for link, c in list(cands.items())[:12]:  # validar stock, vendedor y precio en la ficha
            r = ml_check_page(pg, link)
            if not r or not r["in_stock"] or not ML_SELLERS.search(r["seller"]):
                continue
            out.append({"key": f"ML:{link}", "store": "Mercado Libre", "title": c["title"],
                        "price": r["price"] or c["price"], "url": link})
        ctx.close()
    return out


def check_ml_url(url):
    """python monitor.py --check-ml <link>: muestra que detecta el script en una publicacion concreta."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        ctx = ml_context(p, hidden="--show" not in sys.argv)
        r = ml_check_page(ctx.new_page(), url)
        ctx.close()
    print(r)
    if r:
        print("Vendedor permitido:", bool(ML_SELLERS.search(r["seller"])), "| Con stock:", r["in_stock"],
              "| Precio:", r["price"])


# ---------------------------------------------------------------- alertas
def send_telegram(cfg, text):
    url = f"https://api.telegram.org/bot{cfg['telegram_token']}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": cfg["telegram_chat_id"], "text": text, "disable_web_page_preview": "true",
    }).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20) as r:
        return json.loads(r.read())


def evaluate(item, hist, cfg):
    """Alerta si (a) el precio esta bajo el tope (max_price) o (b) bajo respecto al ultimo precio visto.
    hist = precios previos distintos, en orden. Solo se llama con productos que tienen stock."""
    cap = cfg.get("max_price", 2900)
    reasons = []
    if item["price"] < cap:
        reasons.append(f"por debajo de tu tope de S/ {cap:,.0f}")
    if hist and item["price"] < hist[-1]:
        drop = (hist[-1] - item["price"]) / hist[-1] * 100
        if drop >= cfg.get("min_drop_percent", 1):
            reasons.append(f"bajó {drop:.0f}% (antes S/ {hist[-1]:,.0f})")
    return ", ".join(reasons) or None


COUNTS = {}  # tienda -> cantidad de consolas con stock en esta ejecucion (None = fallo)


def collect():
    items = []
    sources = [(n, (lambda n=n, b=b: fetch_vtex(n, b))) for n, b in VTEX.items()]
    sources += [(n, (lambda n=n, b=b: fetch_magento(n, b))) for n, b in MAGENTO.items()]
    sources += [(n, (lambda n=n, u=u: fetch_falabella(n, u))) for n, u in FALA.items()]
    sources.append(("Juntoz", fetch_juntoz))
    if ML_PROFILE.exists():  # Mercado Libre solo corre donde hay sesion guardada (tu PC)
        sources.append(("Mercado Libre", fetch_mercadolibre))
    import os
    off = {s.strip() for s in os.environ.get("DISABLED_STORES", "").split(",") if s.strip()}
    if off:  # tiendas que bloquean a GitHub (se revisan solo desde tu PC)
        print("Omitidas en este entorno:", ", ".join(sorted(off)))
        sources = [s for s in sources if s[0] not in off]

    def run(src):
        label, fn = src
        try:
            return label, fn(), None
        except Exception as e:
            return label, [], e

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=len(sources)) as ex:  # todas las tiendas a la vez
        results = list(ex.map(run, sources))
    for label, got, err in results:
        if err:
            print(f"[!] {label}: {err}")
        COUNTS[label] = None if err else len(got)
        print(f"{label}: {len(got)} consolas con stock")
        items += got
    return items


def heartbeat(cfg, state, items):
    """Una vez por hora (hora de Lima) confirma por Telegram que el monitor sigue vivo y leyendo las tiendas."""
    from datetime import timedelta, timezone
    lima = datetime.now(timezone(timedelta(hours=-5)))
    slot = lima.strftime("%Y-%m-%d %H")
    if state.get("_heartbeat") == slot:
        return
    bad = [s for s, n in COUNTS.items() if not n]  # 0 o fallo: la tienda no devolvio nada
    lines = [f"✅ Monitor PS5 OK - {lima.strftime('%H:%M')}" if not bad else f"⚠️ Monitor PS5 con avisos - {lima.strftime('%H:%M')}"]
    lines.append(f"{len(items)} consolas con stock en {len(COUNTS) - len(bad)}/{len(COUNTS)} tiendas")
    if items:
        c = min(items, key=lambda x: x["price"])
        lines.append(f"La más barata: S/ {c['price']:,.0f} ({c['store']})")
    if bad:
        lines.append("Sin consolas con stock (o sin respuesta): " + ", ".join(bad))
    try:
        send_telegram(cfg, "\n".join(lines))
        state["_heartbeat"] = slot
    except Exception as e:
        print("[!] Telegram fallo (heartbeat):", e)


def main():
    args = set(sys.argv[1:])
    if "--login-ml" in args:
        return ml_login()
    if "--debug-ml" in args:
        return debug_ml()
    if "--check-ml" in args:
        return check_ml_url(next(a for a in sys.argv[1:] if a.startswith("http")))
    cfg = load_config()
    if "--test" in args:
        print(send_telegram(cfg, "Monitor PS5 funcionando OK"))
        return

    if "--simulate" in args:  # prueba de alerta: finge que la consola mas barata bajo 15%
        items = [i for i in collect()]
        if not items:
            return print("No se encontraron consolas con stock")
        i = min(items, key=lambda x: x["price"])
        fake = [i["price"] / 0.85] * 3
        reason = evaluate(i, fake, cfg)
        send_telegram(cfg, f"🧪 PRUEBA (simulada) - {i['store']}\n{i['title']}\n"
                           f"S/ {i['price']:,.0f} ({reason}) - con stock\n{i['url']}")
        return print("Alerta de prueba enviada, no se guardo nada.")

    items = collect()
    if "--list" in args:
        for i in sorted(items, key=lambda x: x["price"]):
            print(f"S/ {i['price']:>6,.0f}  {i['store']:<13} {i['title'][:70]}"
                  + (f"  [{i['extra']}]" if i.get("extra") else "") + f"\n          {i['url']}")
        return

    state = json.loads(HISTORY.read_text(encoding="utf-8")) if HISTORY.exists() else {}
    seen_before = set(state.get("_seen", []))
    now = datetime.now().isoformat(timespec="minutes")

    def notify(rec, i, msg):
        try:
            send_telegram(cfg, msg)
            rec["last_alert"] = i["price"]
            print("ALERTA:", msg.replace(chr(10), " | "))
        except Exception as e:
            print("[!] Telegram fallo:", e)

    for i in items:
        rec = state.setdefault(i["key"], {"title": i["title"], "prices": [], "last_alert": None})
        prev = [p for _, p in rec["prices"]]
        reason = evaluate(i, prev, cfg)
        if reason and rec["last_alert"] != i["price"]:  # no repetir mismo precio
            notify(rec, i, f"🎮 OFERTA PS5 - {i['store']}\n{i['title']}\n"
                           f"S/ {i['price']:,.0f} ({reason}) - con stock\n"
                           + (f"{i['extra']}\n" if i.get("extra") else "") + f"{i['url']}")
        elif (i["store"] == "Tailoy" and cfg.get("tailoy_aviso", False)
              and i["key"] not in seen_before and rec["last_alert"] != i["price"]):
            # Tailoy es prioritaria: avisa cuando aparece una consola con stock, aunque no baje del tope
            notify(rec, i, f"⭐ TAILOY: salió una PS5 con stock\n{i['title']}\n"
                           f"S/ {i['price']:,.0f}\n{i['url']}")
        if not rec["prices"] or rec["prices"][-1][1] != i["price"]:  # solo guarda cuando el precio cambia
            rec["prices"].append([now, i["price"]])
        rec["prices"] = rec["prices"][-200:]
    state["_seen"] = [i["key"] for i in items]
    if cfg.get("heartbeat", True):
        heartbeat(cfg, state, items)
    HISTORY.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
