"""Atualizador do cliente/launcher pelo GitHub Releases (08/11/2026).

A release publicada (launcher\\publicar_versao.py) tem dois arquivos:
  - manifesto.json : {"versao": "...", "zip": "atualizacao.zip", "zip_sha256": "...", "arquivos": {"caminho/rel": "sha256", ...},
                      "notas": "..."}
  - atualizacao.zip: os arquivos listados, com os mesmos caminhos relativos a raiz do projeto.
O launcher baixa o manifesto da release mais recente; se algum arquivo local tiver hash diferente, baixa o zip, confere o hash do
zip e de cada arquivo e so entao grava. So aceita caminhos dentro de PREFIXOS_PERMITIDOS e nunca toca nos arquivos PROTEGIDOS
(IP do servidor, SteamId, configuracao local). Os saves (servicos\\) nunca fazem parte da atualizacao.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent          # pasta do projeto (tem cliente\, host\, launcher\, servicos\)
REPO_PADRAO = "Hidejenix/TheDayAfter"
PREFIXOS_PERMITIDOS = ("cliente/", "launcher/", "host/", "host_otimizado/")   # 10/11: Offline usa o host_otimizado
PROTEGIDOS = {"cliente/host.txt", "cliente/steamid.txt", "launcher/config.json", "launcher/versao.txt"}
ARQ_VERSAO = RAIZ / "launcher" / "versao.txt"
AGENTE = "tdb-launcher"

# 21/11: arquivos da PASTA DO JOGO (UE4SS + mod de clima + pak). No manifesto vêm como "jogo/<caminho relativo à pasta do jogo>"
# e são gravados em <pasta do jogo>/<caminho>. Só os caminhos abaixo são aceitos (lista fechada).
JOGO_PREFIXO = "jogo/"
JOGO_ARQUIVOS = {"Survival/Binaries/Win64/UE4SS.dll", "Survival/Binaries/Win64/dwmapi.dll",
                 "Survival/Binaries/Win64/UE4SS-settings.ini", "Survival/Binaries/Win64/Mods/mods.txt",
                 "Survival/Content/Paks/zzz_TDB_Clima_P.pak"}
JOGO_PASTAS = ("Survival/Binaries/Win64/Mods/TDB_ClimaTeste/", "Survival/Binaries/Win64/Mods/shared/")
# PC de desenvolvimento: com este arquivo na pasta Mods do jogo o launcher NUNCA mexe na pasta do jogo
# (o dono usa console, cheats e versões de teste do mod).
MARCA_DEV = "Survival/Binaries/Win64/Mods/TDB_DEV.txt"
PASTA_JOGO_PADRAO = r"C:\Games\THE DAY BEFORE"


def pasta_jogo() -> Path:
    """Mesma ordem do cliente_conecta.py: TDB_JOGO > launcher\\config.json (pasta_jogo) > padrão."""
    if os.environ.get("TDB_JOGO"):
        return Path(os.environ["TDB_JOGO"])
    try:
        cfg = json.loads((RAIZ / "launcher" / "config.json").read_text(encoding="utf-8"))
        if cfg.get("pasta_jogo"):
            return Path(cfg["pasta_jogo"])
    except (OSError, ValueError):
        pass
    return Path(PASTA_JOGO_PADRAO)


def eh_do_jogo(rel: str) -> bool:
    return rel.replace("\\", "/").startswith(JOGO_PREFIXO)


def destino(rel: str) -> Path:
    rel = rel.replace("\\", "/")
    if eh_do_jogo(rel):
        return pasta_jogo() / rel[len(JOGO_PREFIXO):]
    return RAIZ / rel


def jogo_e_dev() -> bool:
    return (pasta_jogo() / MARCA_DEV).exists()


def jogo_aberto() -> bool:
    """TheDayBefore.exe rodando? Com o jogo aberto a DLL e o pak ficam travados: não grava a pasta do jogo."""
    import subprocess
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq TheDayBefore.exe", "/NH"], capture_output=True, text=True,
                           timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return "thedaybefore.exe" in (r.stdout or "").lower()
    except Exception:
        return False


def url_release(repo: str, nome: str, versao: str = "") -> str:
    """Sem versao: /releases/latest/download/<arquivo> (a release mais recente; o GitHub pode demorar alguns minutos para apontar
    para uma release recem-publicada). Com versao: /releases/download/<versao>/<arquivo> (exatamente aquela release) - o zip e
    sempre baixado assim, para nunca misturar o manifesto de uma versao com o zip de outra (visto em 08/11)."""
    if repo.startswith("http://") or repo.startswith("https://") or repo.startswith("file:"):
        return repo.rstrip("/") + "/" + nome          # base alternativa (testes, espelho)
    if versao:
        return "https://github.com/%s/releases/download/%s/%s" % (repo, versao, nome)
    return "https://github.com/%s/releases/latest/download/%s" % (repo, nome)


def chave_versao(v: str) -> tuple:
    """'2026.11.08-10' -> (2026, 11, 8, 10): compara numeros, nao texto ('-10' > '-2')."""
    import re
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


def _contexto_certifi():
    """Pacote de raizes do certifi (o pip traz uma copia em pip._vendor.certifi), para Windows com repositorio de raizes incompleto."""
    import ssl
    for mod in ("certifi", "pip._vendor.certifi"):
        try:
            m = __import__(mod, fromlist=["where"])
            return ssl.create_default_context(cafile=m.where())
        except Exception:
            continue
    return None


def _baixar_powershell(url: str, timeout: float) -> bytes:
    """Ultimo recurso: TLS do proprio Windows (schannel), que completa a cadeia de certificados sozinho. Verificacao continua ligada."""
    import subprocess, tempfile
    fd, tmp = tempfile.mkstemp(prefix="tdb_dl_"); os.close(fd)
    try:
        cmd = ("$ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol='Tls12,Tls13'; "
               "Invoke-WebRequest -UseBasicParsing -UserAgent '%s' -TimeoutSec %d -Uri '%s' -OutFile '%s'" % (AGENTE, int(timeout), url, tmp))
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True, text=True,
                           timeout=timeout + 15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0:
            raise RuntimeError("PowerShell: " + (r.stderr or r.stdout).strip().splitlines()[-1][:200] if (r.stderr or r.stdout).strip() else "PowerShell falhou")
        with open(tmp, "rb") as f:
            return f.read()
    finally:
        try: os.remove(tmp)
        except OSError: pass


def baixar(url: str, timeout: float = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": AGENTE})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError:
        raise                                   # 404 etc.: resposta valida do servidor, nao e problema de certificado
    except Exception as e:
        if "CERTIFICATE_VERIFY_FAILED" not in str(e) or not url.startswith("https://"):
            raise
        erro = e
    ctx = _contexto_certifi()                   # 2a tentativa: raizes do certifi
    if ctx is not None:
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                return r.read()
        except urllib.error.HTTPError:
            raise
        except Exception as e:
            erro = e
    try:                                        # 3a tentativa: TLS do Windows
        return _baixar_powershell(url, timeout)
    except Exception as e:
        raise RuntimeError("falha de certificado (%s); PowerShell tambem falhou (%s)" % (erro, e))


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_arquivo(p: Path) -> str:
    try:
        return sha256_bytes(p.read_bytes())
    except OSError:
        return ""


def versao_local() -> str:
    try:
        return ARQ_VERSAO.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def caminho_ok(rel: str) -> bool:
    rel = rel.replace("\\", "/")
    if rel.startswith("/") or ":" in rel or ".." in rel.split("/"):
        return False
    if eh_do_jogo(rel):
        r = rel[len(JOGO_PREFIXO):]
        return r in JOGO_ARQUIVOS or r.startswith(JOGO_PASTAS)
    return rel.startswith(PREFIXOS_PERMITIDOS) and rel not in PROTEGIDOS


def verificar(repo: str = REPO_PADRAO) -> dict:
    """Devolve {"ok", "versao", "pendentes": [rel], "manifesto", "erro"}. Nao grava nada."""
    try:
        man = json.loads(baixar(url_release(repo, "manifesto.json"), timeout=10).decode("utf-8"))
    except Exception as e:
        return {"ok": False, "erro": "nao consegui baixar o manifesto (%s)" % e, "pendentes": [], "versao": ""}
    arquivos = man.get("arquivos") or {}
    remota, local = man.get("versao", "?"), versao_local()
    if chave_versao(local) and chave_versao(remota) < chave_versao(local):
        # o "latest" ainda aponta para uma release mais antiga que a instalada (propagacao do GitHub): nunca voltar versao
        return {"ok": True, "versao": local, "pendentes": [], "manifesto": man, "erro": "", "notas": "",
                "aviso": "o GitHub ainda aponta para %s (mais antiga que a instalada, %s); nada a fazer" % (remota, local)}
    dev = jogo_e_dev()
    pendentes = [rel for rel, h in sorted(arquivos.items())
                 if caminho_ok(rel) and not (dev and eh_do_jogo(rel)) and sha256_arquivo(destino(rel)) != h]
    info = {"ok": True, "versao": remota, "pendentes": pendentes, "manifesto": man, "erro": "",
            "notas": man.get("notas", "")}
    if dev and any(eh_do_jogo(r) for r in arquivos):
        info["aviso"] = "PC de desenvolvimento (%s existe): a pasta do jogo não é atualizada" % MARCA_DEV
    return info


def aplicar(info: dict, repo: str = REPO_PADRAO, log=print) -> list:
    """Baixa o zip DA MESMA versao do manifesto, confere hashes e grava os arquivos pendentes. Devolve a lista gravada."""
    man = info["manifesto"]
    if not info.get("pendentes"):
        return []
    dados = baixar(url_release(repo, man.get("zip", "atualizacao.zip"), versao=man.get("versao", "")), timeout=60)
    if man.get("zip_sha256") and sha256_bytes(dados) != man["zip_sha256"]:
        raise RuntimeError("o zip baixado nao confere com o manifesto (hash diferente); atualizacao cancelada")
    gravados = []
    with zipfile.ZipFile(io.BytesIO(dados)) as z:
        nomes = set(z.namelist())
        conteudo = {}
        for rel in info["pendentes"]:          # confere TUDO antes de gravar qualquer coisa
            if rel not in nomes:
                raise RuntimeError("arquivo %s faltando no zip" % rel)
            b = z.read(rel)
            if sha256_bytes(b) != man["arquivos"][rel]:
                raise RuntimeError("arquivo %s nao confere com o manifesto" % rel)
            conteudo[rel] = b
    adiados = []
    if any(eh_do_jogo(r) for r in conteudo):
        if jogo_e_dev():
            adiados = [r for r in conteudo if eh_do_jogo(r)]
            log("PC de desenvolvimento: arquivos da pasta do jogo ignorados")
        elif jogo_aberto():
            adiados = [r for r in conteudo if eh_do_jogo(r)]
            log("o jogo está aberto: os arquivos da pasta do jogo ficam para a próxima vez (feche o jogo e atualize de novo)")
        elif not (pasta_jogo() / "Survival" / "Binaries" / "Win64" / "TheDayBefore.exe").exists():
            adiados = [r for r in conteudo if eh_do_jogo(r)]
            log("pasta do jogo não encontrada (%s): arquivos do jogo não gravados; escolha a pasta no launcher" % pasta_jogo())
    for rel, b in conteudo.items():
        if rel in adiados:
            continue
        dest = destino(rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".novo")
        tmp.write_bytes(b)
        os.replace(tmp, dest)                  # troca atomica (o .py do launcher em uso pode ser trocado no Windows)
        gravados.append(rel)
        log("atualizado: " + rel)
    if not adiados:                            # só marca a versão como instalada se tudo foi gravado
        ARQ_VERSAO.parent.mkdir(parents=True, exist_ok=True)
        ARQ_VERSAO.write_text(info["versao"] + "\n", encoding="utf-8")
    return gravados
