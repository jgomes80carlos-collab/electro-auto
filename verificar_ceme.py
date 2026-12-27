#!/usr/bin/env python3
"""Le todos os dias as paginas oficiais dos CEME e diz o que mudou face a nossa tabela (tarifas_ceme.py)."""
import concurrent.futures, html as H, json, os, re, subprocess, sys, urllib.parse, urllib.request, urllib.robotparser

UA = "Mozilla/5.0 (compatible; comparador-pessoal/1.0)"


def ler(url, limite=20 * 1024 * 1024):
    """Texto da pagina ou do PDF. Respeita o robots.txt; se nao der, levanta erro."""
    p = urllib.parse.urlsplit(url)
    def pedir(u, t):
        q = urllib.request.Request(urllib.parse.quote(u, safe=":/?&=%#"), headers={"User-Agent": UA, "Accept-Language": "pt-PT,pt"})
        with urllib.request.urlopen(q, timeout=t) as r:
            return r.read(limite)
    try:
        r = urllib.robotparser.RobotFileParser()
        r.parse(pedir(f"{p.scheme}://{p.netloc}/robots.txt", 20).decode("utf-8", "replace").splitlines())
        permitido = r.can_fetch(UA, url)
    except Exception:
        permitido = True   # sem robots.txt
    if not permitido:
        raise PermissionError("o robots.txt do site nao deixa ler")
    b = pedir(url, 60)
    if b[:4] == b"%PDF":
        t = subprocess.run(["pdftotext", "-layout", "-", "-"], input=b, capture_output=True, check=True).stdout.decode("utf-8", "replace")
    else:
        t = H.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)\b.*?</\1>", " ", b.decode("utf-8", "replace"), flags=re.S | re.I)))
    return re.sub(r"\s+", " ", t)
