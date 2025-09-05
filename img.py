from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import uvicorn
import os, json, urllib.parse, re, random
from typing import Optional, List, Dict
import requests
from bs4 import BeautifulSoup
from fastapi.responses import StreamingResponse
from urllib.parse import urlparse

app = FastAPI()

# Serve static folder (place index.html here or use static/index.html)
if not os.path.exists("static"):
    os.makedirs("static")
app.mount("/static", StaticFiles(directory="static"), name="static")

# Bing filters
DIAGRAM_QFT = "+filterui:photo-illustration"
LINEART_QFT = "+filterui:photo-lineart+filterui:imagesize-large"

# Helpful expansions to bias results toward VLSI-style diagrams
VLSI_EXPANSIONS = [
    "vlsi", "asic", "soc", "chip", "semiconductor", "integrated circuit",
    "block diagram", "architecture", "microarchitecture", "flowchart", "pipeline"
]

def _expand_query_for_vlsi(q: str) -> str:
    # Append strong VLSI/diagram hints without using OR pipes that can dominate results
    if re.search(r"(vlsi|asic|soc|chip|semiconductor|integrated circuit)", q, re.I):
        base = q
    else:
        base = f"{q} vlsi asic chip"
    return base + " block diagram architecture microarchitecture flowchart pipeline"

def _bing_images_url(query: str, qft: str = DIAGRAM_QFT, first: Optional[int] = None) -> str:
    search_query = urllib.parse.quote_plus(query)
    base = f"https://www.bing.com/images/search?q={search_query}&form=HDRSC2"
    if qft:
        base += f"&qft={urllib.parse.quote(qft)}"
    if first is not None:
        base += f"&first={first}"
    return base

def _yahoo_images_url(query: str) -> str:
    search_query = urllib.parse.quote_plus(query)
    return f"https://images.search.yahoo.com/search/images?p={search_query}"

def _extract_tiles(soup: BeautifulSoup):
    tiles = []
    for a in soup.select("a.iusc"):
        m = a.get("m")
        if not m:
            continue
        try:
            j = json.loads(m)
        except Exception:
            continue
        murl = j.get("murl")
        turl = j.get("turl")
        purl = j.get("purl")
        if murl:
            title = a.get("aria-label") or j.get("desc") or ""
            tiles.append({"image": murl, "thumb": turl or murl, "source": purl or "", "title": title})
    if not tiles:
        for img in soup.select("img.mimg"):
            src = img.get("src") or img.get("data-src")
            if src and src.startswith("http"):
                tiles.append({"image": src, "thumb": src, "source": "", "title": ""})
    return tiles

def _extract_yahoo_tiles(soup: BeautifulSoup):
    tiles = []
    # Try to parse straightforward <img> tiles first
    for img in soup.select("img.s-img, img[data-src], img[src]"):
        src = img.get("data-src") or img.get("src")
        if not src or not src.startswith("http"):
            continue
        alt = img.get("alt") or ""
        tiles.append({"image": src, "thumb": src, "source": "", "title": alt})
    # Yahoo often includes JSON blobs in scripts; keep this simple for robustness
    return tiles

def _dedup_tiles(tiles):
    seen = set()
    unique = []
    for t in tiles:
        url = t.get("image", "")
        if not url:
            continue
        # Deduplicate by path without query string
        try:
            p = urlparse(url)
            key = f"{p.netloc}{p.path}".lower()
        except Exception:
            key = url
        if key in seen:
            continue
        seen.add(key)
        unique.append(t)
    return unique

def scrape_images(query: str, num: int = 5, style: str = "diagram", vlsi_bias: bool = True):
    q = _expand_query_for_vlsi(query) if vlsi_bias else query
    if style == "diagram":
        qft = DIAGRAM_QFT
    elif style == "lineart":
        qft = LINEART_QFT
    else:
        qft = ""

    # Try multiple Bing pages with a randomized starting offset to avoid repeats
    first_offsets = [0]
    # Add two random offsets in range [20, 120]
    first_offsets += random.sample(list(range(20, 121, 20)), k=2)
    tiles: List[Dict] = []
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
    }
    try:
        for first in first_offsets:
            url = _bing_images_url(q, qft, first=first if first > 0 else None)
            resp = requests.get(url, headers=headers, timeout=12)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            tiles += _extract_tiles(soup)

        # Also try an unfiltered Bing page for broader coverage
        url2 = _bing_images_url(q, "")
        resp2 = requests.get(url2, headers=headers, timeout=12)
        resp2.raise_for_status()
        soup2 = BeautifulSoup(resp2.text, "html.parser")
        tiles += _extract_tiles(soup2)

        # Lightweight scoring + strict filtering to VLSI diagrams
        kws = [w.lower() for w in re.findall(r"[a-zA-Z0-9]{3,}", query)]
        vlsi_terms = [
            "vlsi","asic","soc","chip","semiconductor","integrated","uvm","rtl","verilog","vhdl",
            "register","reg","cortex","arm","pll","dma","uart","spi","i2c","axi","ahb","ddr","sram","rom"
        ]
        diagram_terms = [
            "block","diagram","architecture","microarchitecture","flowchart","pipeline","model","map",
            "state","fsm","schematic","datapath","register block","memory map","regmap","top","hierarchy"
        ]
        def score(t):
            hay = f"{t.get('title','')} {t.get('source','')} {t.get('image','')}".lower()
            s = sum(1 for k in kws if k in hay)
            s += 2 * sum(1 for k in vlsi_terms if k in hay)
            s += 2 * sum(1 for k in diagram_terms if k in hay)
            return s
        def is_vlsi_diagram(t):
            hay = f"{t.get('title','')} {t.get('source','')} {t.get('image','')}".lower()
            has_vlsi = any(k in hay for k in vlsi_terms)
            has_diagram = any(k in hay for k in diagram_terms)
            return has_vlsi and has_diagram
        tiles = [t for t in _dedup_tiles(tiles) if is_vlsi_diagram(t)]
        tiles = sorted(tiles, key=score, reverse=True)

        if len(tiles) < num:
            # Yahoo fallback to enrich results
            yurl = _yahoo_images_url(q)
            ry = requests.get(yurl, headers=headers, timeout=12)
            ry.raise_for_status()
            sy = BeautifulSoup(ry.text, "html.parser")
            tiles += [t for t in _extract_yahoo_tiles(sy) if is_vlsi_diagram(t)]
            tiles = sorted(_dedup_tiles(tiles), key=score, reverse=True)

        return tiles[:num] if tiles else []
    except Exception as e:
        return [{"image": f"https://via.placeholder.com/400x300?text={urllib.parse.quote(str(e))}",
                 "thumb": "", "source": "", "title": "Error"}]

@app.get("/", response_class=HTMLResponse)
async def home():
    path = os.path.join("static", "index.html")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return HTMLResponse(f.read())
    return HTMLResponse("<h2>Add static/index.html</h2>")

@app.get("/search")
async def search_images(
    q: str = Query(..., description="Search query"),
    count: int = Query(6, description="Number of images to return"),
    bias_vlsi: bool = Query(False, description="Bias results toward VLSI/ASIC diagrams"),
):
    # Default: unbiased dynamic search; enable bias_vlsi=true to add VLSI hints
    tiles = scrape_images(q, num=count, vlsi_bias=bias_vlsi)
    return JSONResponse({"images": tiles})

@app.get("/download")
async def download_image(url: str = Query(..., description="Direct image URL")):
    """Proxy an image download so it saves reliably with a filename."""
    try:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"}
        r = requests.get(url, headers=headers, stream=True, timeout=15)
        r.raise_for_status()

        # Derive a safe filename from URL path
        parsed = urlparse(url)
        name = os.path.basename(parsed.path) or "image"
        if not any(name.lower().endswith(ext) for ext in [".png",".jpg",".jpeg",".gif",".webp"]):
            ct = r.headers.get("Content-Type", "image/jpeg")
            ext_map = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif", "image/jpeg": ".jpg"}
            name += ext_map.get(ct, ".jpg")

        def iter_content():
            for chunk in r.iter_content(chunk_size=8192):
                if chunk:
                    yield chunk

        return StreamingResponse(iter_content(), media_type=r.headers.get("Content-Type", "application/octet-stream"),
                                 headers={"Content-Disposition": f"attachment; filename=\"{name}\""})
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Download failed: {str(e)}")

if __name__ == "__main__":
    uvicorn.run("img:app", host="127.0.0.1", port=8000, reload=True)
