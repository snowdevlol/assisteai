#!/usr/bin/env python3
# br — Pobreflix via Camoufox (Firefox anti-detect) no Termux
import os, re, sys, time, shutil, httpx

REFERER = "https://pobreflixby.life/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) "
      "Gecko/20100101 Firefox/125.0")
OUT_DIR = os.path.expanduser("~/filmes")
os.makedirs(OUT_DIR, exist_ok=True)

# --- setup termux/playwright (obrigatório antes do import) ---
os.environ.setdefault(
    "PLAYWRIGHT_NODEJS_PATH",
    shutil.which("node") or "/data/data/com.termux/files/usr/bin/node",
)
os.environ.setdefault("PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS", "1")

# shim android -> linux pro driver JS do playwright
_shim = os.path.join(os.path.dirname(os.path.abspath(__file__)), "platform-shim.js")
if os.path.exists(_shim):
    os.environ["NODE_OPTIONS"] = (
        os.environ.get("NODE_OPTIONS", "") + f" --require {_shim}"
    ).strip()


def find_camoufox():
    """Procura o binário camoufox em locais comuns do termux."""
    prefix = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
    candidates = [
        shutil.which("camoufox"),
        os.path.join(prefix, "bin", "camoufox"),
        os.path.join(prefix, "opt", "camoufox", "camoufox-bin"),
        os.path.join(prefix, "opt", "camoufox", "camoufox"),
        os.path.expanduser("~/.cache/camoufox/camoufox-bin"),
        os.path.expanduser("~/.local/bin/camoufox"),
    ]
    for c in candidates:
        if c and os.path.exists(c) and os.access(c, os.X_OK):
            return c
    # fallback: varre o prefixo
    for root, _, files in os.walk(os.path.join(prefix, "opt")):
        for f in files:
            if f in ("camoufox", "camoufox-bin"):
                p = os.path.join(root, f)
                if os.access(p, os.X_OK):
                    return p
    return None


def build_env():
    env = os.environ.copy()
    prefix = env.get("PREFIX", "/data/data/com.termux/files/usr")
    pre = os.path.join(prefix, "lib", "libtermux-exec.so")
    if os.path.exists(pre):
        env["LD_PRELOAD"] = pre
    tmp = os.path.join(env.get("HOME", "/data/data/com.termux/files/home"), "tmp")
    os.makedirs(tmp, exist_ok=True)
    env.setdefault("TMPDIR", tmp)
    env.setdefault("XDG_RUNTIME_DIR", tmp)
    return env


def normalize_url(url):
    url = url.strip()
    m = re.search(r'pobreflixby\.life/filme/([^/?#]+)', url)
    if m:
        return f"https://pobreflixby.life/assistir/{m.group(1)}?media=movie"
    if "/assistir/" in url and "media=" not in url:
        return url + ("&" if "?" in url else "?") + "media=movie"
    return url


def safe_name(page_url):
    m = re.search(r'/(?:filme|assistir|serie)/([^/?#]+)', page_url)
    if not m:
        return "filme.mp4"
    slug = re.sub(r'[^A-Za-z0-9._-]+', '_', m.group(1)).strip("_")
    return slug + ".mp4"


def click_server(page, log=None):
    for txt in ("Dublado", "Legendado", "1080p", "720p", "480p"):
        try:
            el = page.get_by_text(txt, exact=False).first
            if el and el.is_visible(timeout=1000):
                el.click(timeout=2000)
                if log:
                    log(f"cliquei servidor: {txt!r}")
                return True
        except Exception:
            continue
    for sel in ('[class*="servidor"] button', '[class*="server"] button',
                '[class*="modal"] button', '[role="button"]'):
        try:
            for el in page.query_selector_all(sel):
                if el.is_visible():
                    el.click(timeout=2000, force=True)
                    if log:
                        log(f"cliquei via {sel}")
                    return True
        except Exception:
            continue
    return False


def capture_signed(page_url, timeout_per=90):
    from playwright.sync_api import sync_playwright

    camoufox = find_camoufox()
    if not camoufox:
        raise RuntimeError(
            "camoufox não encontrado. Instale primeiro:\n"
            "  pkg install curl x11-repo\n"
            "  curl -fsSL https://raw.githubusercontent.com/bd-loser/opencode-bionic/main/repo-setup.sh | TERMUX_PACKAGE=camoufox bash"
        )

    signed = {"url": None}
    t0 = time.time()

    def log(msg):
        print(f"  [{time.time()-t0:4.1f}s] {msg}", file=sys.stderr)

    log(f"camoufox: {camoufox}")
    with sync_playwright() as p:
        log("launching...")
        browser = p.firefox.launch(
            headless=True,
            executable_path=camoufox,
            args=[],
            env=build_env(),
        )
        log("launched")
        ctx = browser.new_context(
            viewport={"width": 1280, "height": 720},
            user_agent=UA,
            extra_http_headers={"Referer": REFERER},
            locale="pt-BR",
        )
        page = ctx.new_page()
        log("page criado")

        def on_response(resp):
            if "stream.php" in resp.url and resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if loc and ("cloudflarestorage" in loc or "X-Amz-Signature" in loc):
                    signed["url"] = loc
                    log(f"HIT stream.php -> {loc[:70]}...")

        page.on("response", on_response)

        log(f"goto {page_url[:80]}")
        try:
            page.goto(page_url, wait_until="domcontentloaded", timeout=45000)
            log("goto ok")
        except Exception as e:
            log(f"goto erro: {str(e)[:120]}")

        log("aguardando modal ou player...")
        deadline = time.time() + timeout_per
        clicked_server = False
        clicked_player = False
        last_debug = 0

        while time.time() < deadline and not signed["url"]:
            # tenta __PLAYER_PARAMS__ em qualquer frame
            for frame in page.frames:
                try:
                    params = frame.evaluate("() => window.__PLAYER_PARAMS__ || null")
                    if params and isinstance(params, dict):
                        for k in ("url", "stream", "src", "file", "video_url"):
                            if params.get(k):
                                signed["url"] = params[k]
                                log(f"URL via __PLAYER_PARAMS__[{k}]")
                                break
                except Exception:
                    pass
                if signed["url"]:
                    break
            if signed["url"]:
                break

            # clica servidor (só uma vez, depois re-tenta a cada 8s)
            if not clicked_server:
                if click_server(page, log):
                    clicked_server = True

            # clica iframe do player se existir
            if not clicked_player:
                for el in page.query_selector_all("iframe"):
                    try:
                        box = el.bounding_box()
                        if box and box["width"] > 150:
                            page.mouse.click(box["x"] + box["width"] / 2,
                                             box["y"] + box["height"] / 2)
                            log("cliquei iframe")
                            clicked_player = True
                            break
                    except Exception:
                        pass

            now = int(time.time() - t0)
            if now - last_debug >= 3:
                last_debug = now
                try:
                    title = page.title()[:50]
                except Exception:
                    title = "?"
                frames_urls = [f.url[:60] for f in page.frames[1:4]]
                log(f"frames={len(page.frames)} url={page.url[:70]} "
                    f"title={title!r} iframes={frames_urls}")

            page.wait_for_timeout(500)

        browser.close()

    if not signed["url"]:
        raise RuntimeError("não capturou signed URL em %ds" % timeout_per)
    return signed["url"]


def download(url, out):
    h = {"User-Agent": UA, "Referer": REFERER}
    with httpx.Client(headers=h, timeout=None, follow_redirects=True) as c:
        with c.stream("GET", url) as r:
            r.raise_for_status()
            total = int(r.headers.get("content-length", 0))
            done = 0
            name = os.path.basename(out)
            with open(out, "wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
                    done += len(chunk)
                    if total:
                        print(f"\r  {name}: {done/1048576:6.1f}/{total/1048576:.1f} MB "
                              f"({done*100//total}%)", end="", flush=True)
    print(f"\n  [+] {out}", file=sys.stderr)


if __name__ == "__main__":
    urls = [normalize_url(a) for a in sys.argv[1:] if a.startswith("http")]
    if not urls:
        urls = ["https://pobreflixby.life/filme/o-cavaleiro-solitario-8879"]

    for u in urls:
        print(f"\n=== {u}", file=sys.stderr)
        try:
            signed = capture_signed(u)
            print(f"[+] {signed[:90]}...", file=sys.stderr)
            out = os.path.join(OUT_DIR, safe_name(u))
            download(signed, out)
        except Exception as e:
            print(f"[!] falhou: {e}", file=sys.stderr)
