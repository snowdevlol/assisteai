#!/usr/bin/env python3
# Backend Flask para AssisteAI — compatível com ShardCloud e uso local (Playwright)

import os
import re
import sys
import time
import threading
import subprocess
from urllib.parse import quote
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
import httpx
from bs4 import BeautifulSoup

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

REFERER = "https://pobreflixby.life/"
BASE = "https://pobreflixby.life"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) "
      "Gecko/20100101 Firefox/125.0")

# Mantém navegadores do Playwright no diretório persistente /app quando existir
if os.path.isdir("/app"):
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/app/.playwright")

app = Flask(__name__, static_folder=BASE_DIR)
CORS(app)

# ------------------------------------------------------------------
# ESTADO DE PAREAMENTO TV <-> CELULAR (em memória, thread-safe)
# ------------------------------------------------------------------
_tv_lock = threading.Lock()
_tv_sessions = {}
_TV_TTL_SECONDS = 6 * 60 * 60


def _cleanup_tv_sessions(now: float):
    expired = [sid for sid, s in _tv_sessions.items() if now - s.get("updated_at", now) > _TV_TTL_SECONDS]
    for sid in expired:
        _tv_sessions.pop(sid, None)


def _get_or_create_session(sid: str):
    now = time.time()
    _cleanup_tv_sessions(now)
    s = _tv_sessions.get(sid)
    if not s:
        s = {
            "paired": False,
            "name": "",
            "commands": [],
            "player": {
                "isPlaying": False,
                "title": "",
                "paused": True,
                "currentTime": 0,
                "duration": 0,
                "muted": False,
            },
            "updated_at": now,
        }
        _tv_sessions[sid] = s
    s["updated_at"] = now
    return s


# ------------------------------------------------------------------
# AUTO-INSTALAÇÃO DO NAVEGADOR PLAYWRIGHT (caso falte no container)
# ------------------------------------------------------------------
def ensure_playwright_firefox():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            exe = p.firefox.executable_path
            if exe and os.path.exists(exe):
                return
    except Exception:
        pass

    print("Playwright Firefox não encontrado. Instalando...", file=sys.stderr, flush=True)
    try:
        subprocess.run(
            [sys.executable, "-m", "playwright", "install", "firefox"],
            check=True,
        )
        print("Playwright Firefox instalado com sucesso!", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"[AVISO] Falha ao instalar Firefox do Playwright: {e}", file=sys.stderr, flush=True)


# ------------------------------------------------------------------
# HELPERS DE SCRAPING
# ------------------------------------------------------------------
def _extrair_cards(html: str):
    soup = BeautifulSoup(html, "html.parser")
    resultados = []
    seen = set()
    for card in soup.select("a.card"):
        href = card.get("href", "")
        if not href.startswith("/filme/"):
            continue
        if href in seen:
            continue
        seen.add(href)
        title_el = card.select_one(".card__title")
        year_el = card.select_one(".card__sub span")
        poster_el = card.select_one(".card__art img")
        resultados.append({
            "title": title_el.get_text(strip=True) if title_el else "",
            "url": BASE + href,
            "year": year_el.get_text(strip=True) if year_el else "",
            "poster": (BASE + poster_el.get("src", "")) if poster_el else "",
        })
    return resultados


# ------------------------------------------------------------------
# BUSCA
# ------------------------------------------------------------------
def buscar_pobreflix(termo: str):
    url = f"{BASE}/buscar.php?q={quote(termo)}"
    headers = {"User-Agent": UA, "Referer": REFERER}
    with httpx.Client(headers=headers, follow_redirects=True, timeout=15) as c:
        resp = c.get(url)
        resp.raise_for_status()
    return _extrair_cards(resp.text)


# ------------------------------------------------------------------
# CATÁLOGO EM DESTAQUE (home do Pobreflix)
# ------------------------------------------------------------------
def buscar_catalogo():
    headers = {"User-Agent": UA, "Referer": REFERER}
    urls_to_try = [
        f"{BASE}/",
        f"{BASE}/filmes",
        f"{BASE}/filmes?page=1",
        f"{BASE}/filmes/dublado",
        f"{BASE}/filmes/legendado",
    ]
    todos = []
    seen = set()
    for url in urls_to_try:
        try:
            with httpx.Client(headers=headers, follow_redirects=True, timeout=15) as c:
                resp = c.get(url)
                if resp.status_code != 200:
                    continue
            cards = _extrair_cards(resp.text)
            for card in cards:
                if card["url"] in seen:
                    continue
                seen.add(card["url"])
                todos.append(card)
            if len(todos) >= 24:
                break
        except Exception:
            continue
    return todos[:24]


def normalize_url(url: str) -> str:
    url = url.strip()
    m = re.search(r'pobreflixby\.life/filme/([^/?#]+)', url)
    if m:
        return f"https://pobreflixby.life/assistir/{m.group(1)}?media=movie"
    if "/assistir/" in url and "media=" not in url:
        return url + ("&" if "?" in url else "?") + "media=movie"
    return url


# ------------------------------------------------------------------
# CAPTURA DO STREAM (Playwright Firefox)
# ------------------------------------------------------------------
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


def capture_signed(page_url: str, timeout_per: int = 90):
    from playwright.sync_api import sync_playwright

    signed = {"url": None}
    t0 = time.time()

    def log(msg):
        print(f"  [{time.time()-t0:4.1f}s] {msg}", file=sys.stderr, flush=True)

    log(f"abrindo: {page_url[:80]}")
    with sync_playwright() as p:
        browser = p.firefox.launch(headless=True, args=[])
        ctx = browser.new_context(
            viewport={"width": 1280, "height": 720},
            user_agent=UA,
            extra_http_headers={"Referer": REFERER},
            locale="pt-BR",
        )
        page = ctx.new_page()

        def on_response(resp):
            if "stream.php" in resp.url and resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location") or resp.headers.get("Location")
                if loc and ("cloudflarestorage" in loc or "X-Amz-Signature" in loc):
                    signed["url"] = loc
                    log(f"HIT stream.php -> {loc[:70]}...")

        page.on("response", on_response)

        try:
            page.goto(page_url, wait_until="domcontentloaded", timeout=45000)
            log("goto ok")
        except Exception as e:
            log(f"goto erro: {str(e)[:120]}")

        deadline = time.time() + timeout_per
        clicked_server = False
        clicked_player = False
        last_debug = 0

        while time.time() < deadline and not signed["url"]:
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

            if not clicked_server:
                if click_server(page, log):
                    clicked_server = True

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
                log(f"frames={len(page.frames)} url={page.url[:70]} title={title!r}")

            page.wait_for_timeout(500)

        browser.close()

    if not signed["url"]:
        raise RuntimeError("não capturou signed URL em %ds" % timeout_per)
    return signed["url"]


# ------------------------------------------------------------------
# ROTAS PRINCIPAIS
# ------------------------------------------------------------------
@app.route("/")
def serve_index():
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/favicon.ico")
def favicon():
    return ("", 204)


@app.route("/search")
def api_search():
    termo = request.args.get("q", "").strip()
    if not termo:
        return jsonify({"results": []})
    try:
        results = buscar_pobreflix(termo)
        return jsonify({"results": results})
    except Exception as e:
        return jsonify({"error": str(e), "results": []}), 500


@app.route("/catalog")
def api_catalog():
    try:
        results = buscar_catalogo()
        return jsonify({"results": results})
    except Exception as e:
        return jsonify({"error": str(e), "results": []}), 500


@app.route("/stream")
def api_stream():
    page_url = request.args.get("url", "").strip()
    if not page_url:
        return jsonify({"error": "url é obrigatório"}), 400
    page_url = normalize_url(page_url)
    try:
        signed = capture_signed(page_url, timeout_per=90)
        return jsonify({"stream_url": signed})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/health")
def health():
    return jsonify({"ok": True})


# ------------------------------------------------------------------
# ROTAS DE PAREAMENTO TV <-> CELULAR
# ------------------------------------------------------------------
@app.route("/api/tv/state", methods=["GET"])
def tv_state():
    sid = request.args.get("session", "").strip()[:64]
    if not sid:
        return jsonify({"error": "session é obrigatório"}), 400
    with _tv_lock:
        s = _get_or_create_session(sid)
        cmds = list(s["commands"])
        s["commands"].clear()
        return jsonify({
            "paired": s["paired"],
            "name": s["name"],
            "commands": cmds,
        })


@app.route("/api/tv/info", methods=["GET"])
def tv_info():
    sid = request.args.get("session", "").strip()[:64]
    if not sid:
        return jsonify({"error": "session é obrigatório"}), 400
    with _tv_lock:
        s = _get_or_create_session(sid)
        return jsonify({
            "paired": s["paired"],
            "name": s["name"],
            "player": s["player"],
        })


@app.route("/api/tv/pair", methods=["POST"])
def tv_pair():
    data = request.get_json(silent=True) or {}
    sid = str(data.get("session", "")).strip()[:64]
    name = str(data.get("name", "")).strip()[:40]
    if not sid or not name:
        return jsonify({"error": "session e name são obrigatórios"}), 400
    with _tv_lock:
        s = _get_or_create_session(sid)
        s["paired"] = True
        s["name"] = name
    return jsonify({"ok": True, "paired": True, "name": name})


@app.route("/api/tv/unpair", methods=["POST"])
def tv_unpair():
    data = request.get_json(silent=True) or {}
    sid = str(data.get("session", "")).strip()[:64]
    if not sid:
        return jsonify({"error": "session é obrigatório"}), 400
    with _tv_lock:
        s = _get_or_create_session(sid)
        s["paired"] = False
        s["name"] = ""
        s["commands"].clear()
    return jsonify({"ok": True})


@app.route("/api/tv/command", methods=["POST"])
def tv_command():
    data = request.get_json(silent=True) or {}
    sid = str(data.get("session", "")).strip()[:64]
    action = str(data.get("action", "")).strip()[:32]
    payload = data.get("payload") or {}
    if not sid or not action:
        return jsonify({"error": "session e action são obrigatórios"}), 400
    with _tv_lock:
        s = _get_or_create_session(sid)
        s["commands"].append({
            "action": action,
            "payload": payload,
            "ts": time.time(),
        })
        if len(s["commands"]) > 20:
            s["commands"] = s["commands"][-20:]
    return jsonify({"ok": True})


@app.route("/api/tv/status", methods=["POST"])
def tv_status():
    data = request.get_json(silent=True) or {}
    sid = str(data.get("session", "")).strip()[:64]
    player = data.get("player") or {}
    if not sid:
        return jsonify({"error": "session é obrigatório"}), 400
    with _tv_lock:
        s = _get_or_create_session(sid)
        s["player"] = {
            "isPlaying": bool(player.get("isPlaying")),
            "title": str(player.get("title", ""))[:120],
            "paused": bool(player.get("paused", True)),
            "currentTime": float(player.get("currentTime") or 0),
            "duration": float(player.get("duration") or 0),
            "muted": bool(player.get("muted", False)),
        }
    return jsonify({"ok": True})


if __name__ == "__main__":
    ensure_playwright_firefox()
    port = int(os.environ.get("PORT", 5000))
    print(f"AssisteAI backend rodando em http://0.0.0.0:{port}", file=sys.stderr, flush=True)
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
