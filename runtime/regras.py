"""Ajustes do ditado e consulta ao catálogo de programas (mesmas regras do Registro de Atendimento)."""
import os
import re
import sys
import unicodedata

# ---------------------------------------------------------------------------
# Ajustes do ditado e catálogo de programas (mesmas regras do Registro de
# Atendimento). O catálogo é o arquivo programas.txt na mesma pasta.
# ---------------------------------------------------------------------------
PASTA = os.path.dirname(os.path.abspath(__file__))
ARQ_CATALOGO = os.path.join(PASTA, "programas.txt")

ABBR = {"Rel.": "Relatório", "Cons.": "Consulta", "Cad.": "Cadastro", "Monit.": "Monitoramento",
        "Alt.": "Alteração", "Repr.": "Representante", "Ger.": "Geração", "Trat.": "Tratamento",
        "Impr.": "Impressão", "Dig.": "Digitação", "Export.": "Exportação", "Import.": "Importação",
        "Incl.": "Inclusão", "Transf.": "Transferência", "Canc.": "Cancelamento", "Conf.": "Conferência",
        "Aguard.": "Aguardando", "Plan.": "Planilha", "Relac.": "Relacionamento",
        "Autoriz.": "Autorização", "Agend.": "Agendamento"}


def norm(s):
    return "".join(unicodedata.normalize("NFD", ch)[0].lower() for ch in s)


def expandir(texto):
    for curto, longo in ABBR.items():
        esc = re.escape(curto)
        texto = re.sub(r"\b" + esc + r"(?=[A-Za-zÀ-ú])", longo + " ", texto)
        texto = re.sub(r"\b" + esc, longo, texto)
    return texto


def carregar_catalogo():
    itens, vistos = [], set()
    try:
        with open(ARQ_CATALOGO, encoding="utf-8") as f:
            linhas = f.read().splitlines()
    except OSError:
        return []
    for linha in linhas:
        if "|" not in linha:
            continue
        cod, desc = linha.split("|", 1)
        cod, desc = cod.strip().upper(), desc.strip()
        m = re.fullmatch(r"([A-Z]+)(\d+)", cod)
        if not m or (cod, desc) in vistos:
            continue
        vistos.add((cod, desc))
        itens.append({"code": cod, "prefix": m.group(1), "number": int(m.group(2)), "desc": expandir(desc)})
    return itens


CATALOGO = carregar_catalogo()
PREFIXOS = sorted({c["prefix"] for c in CATALOGO}, key=len, reverse=True)

DIGITOS = {"zero": "0", "um": "1", "uma": "1", "dois": "2", "duas": "2", "tres": "3", "quatro": "4",
           "cinco": "5", "seis": "6", "sete": "7", "oito": "8", "nove": "9"}
UNIDADES = {"dez": 10, "onze": 11, "doze": 12, "treze": 13, "catorze": 14, "quatorze": 14, "quinze": 15,
            "dezesseis": 16, "dezessete": 17, "dezoito": 18, "dezenove": 19, "zero": 0, "um": 1, "uma": 1,
            "dois": 2, "duas": 2, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6, "sete": 7, "oito": 8, "nove": 9}
DEZENAS = {"vinte": 20, "trinta": 30, "quarenta": 40, "cinquenta": 50, "sessenta": 60, "setenta": 70,
           "oitenta": 80, "noventa": 90}
CENTENAS = {"cem": 100, "cento": 100, "duzentos": 200, "trezentos": 300, "quatrocentos": 400,
            "quinhentos": 500, "seiscentos": 600, "setecentos": 700, "oitocentos": 800, "novecentos": 900}
NUM_TODOS = {**UNIDADES, **DEZENAS, **CENTENAS}
LETRAS = r"[^\W\d_]+"


def numero_por_extenso(tokens):
    # "zero cinco quatro nove" -> "0549" (dígitos ditados um a um)
    if len(tokens) > 1 and all(t in DIGITOS for t in tokens):
        return "".join(DIGITOS[t] for t in tokens)
    total = 0
    for t in tokens:
        if t == "e":
            continue
        if t not in NUM_TODOS:
            return None
        total += NUM_TODOS[t]
    return str(total).zfill(3) if total > 0 else None


def normalizar_codigos(texto):
    if not PREFIXOS:
        return texto
    alt = "|".join(p.lower() for p in PREFIXOS)
    # "TE-556" / "te 556" -> "TE556"
    texto = re.sub(r"\b(" + alt + r")[\s-]+(\d{2,4})\b",
                   lambda m: m.group(1).upper() + m.group(2), texto, flags=re.I)

    # "va setenta e sete" -> "VA077"
    def por_extenso(m):
        p, resto = m.group(1), m.group(2)
        palavras = list(re.finditer(LETRAS, resto))
        usados, fim = [], -1
        for i, w in enumerate(palavras):
            n = norm(w.group(0))
            if n in NUM_TODOS:
                usados.append(n)
                fim = w.end()
            elif n == "e" and usados and i + 1 < len(palavras) and norm(palavras[i + 1].group(0)) in NUM_TODOS:
                continue
            else:
                break
        if not usados:
            return m.group(0)
        numero = numero_por_extenso(usados)
        if not numero:
            return m.group(0)
        return p.upper() + numero + resto[fim:]

    return re.sub(r"\b(" + alt + r")((?:[\s-]+" + LETRAS + r")+)", por_extenso, texto, flags=re.I)


RE_REPETIDA = re.compile(r"(?<![^\W_])(" + LETRAS + r")(?:\s*[,…]+\s*|\s+)\1(?![^\W_])", re.I)
RE_HESITACAO = re.compile(r"(?<![^\W_])(?:ahn+|hum+|hmm+|uhm+|ãh+|ahm+|éh+)(?![^\W_])[,.]?\s*", re.I)


def limpar_ditado(texto):
    """Só o que nunca muda o sentido: palavra repetida em sequência e hesitações."""
    removidos = []

    def tira_repetida(m):
        # "não, não" é ênfase; "zero zero" é parte de um número
        if norm(m.group(1)) in ("nao", "sim") or norm(m.group(1)) in NUM_TODOS:
            return m.group(0)
        removidos.append(f'"{m.group(0)}" → "{m.group(1)}"')
        return m.group(1)

    for _ in range(3):
        novo = RE_REPETIDA.sub(tira_repetida, texto)
        if novo == texto:
            break
        texto = novo

    def tira_hesitacao(m):
        removidos.append(f'"{m.group(0).strip()}" removido')
        return ""

    texto = RE_HESITACAO.sub(tira_hesitacao, texto)
    return re.sub(r"[ \t]{2,}", " ", texto).strip(), removidos


# ---------------------------------------------------------------------------
# Pontuação falada
# ---------------------------------------------------------------------------
# (padrão, símbolo, próxima palavra começa com maiúscula)
PONTUACAO = [
    (r"ponto\s+e\s+v[ií]rgula", ";", False),
    (r"ponto\s+final", ".", True),
    (r"dois\s+pontos", ":", False),
    (r"(?:ponto\s+de\s+)?interroga[cç][aã]o", "?", True),
    (r"(?:ponto\s+de\s+)?exclama[cç][aã]o", "!", True),
    (r"v[ií]rgula", ",", False),
    (r"(?:nova|pr[oó]xima)\s+linha", "\n", True),
    (r"(?:novo\s+)?par[aá]grafo", "\n\n", True),
]
ROTULO_SIMBOLO = {"\n": "nova linha", "\n\n": "parágrafo"}


def pontuacao_falada(t, ajustes):
    """"vírgula" vira ",", "ponto final" vira "." etc. "ponto" sozinho não muda."""
    maiusc = False
    for padrao, simbolo, cap in PONTUACAO:
        rx = re.compile(r"[ \t]*(?<![\w])(?:" + padrao + r")(?![\w])[ \t]*", re.I)

        def troca(m, simbolo=simbolo, cap=cap):
            nonlocal maiusc
            ajustes.append(f'"{m.group(0).strip()}" → "{ROTULO_SIMBOLO.get(simbolo, simbolo)}"')
            maiusc = maiusc or cap
            return simbolo if simbolo.startswith("\n") else simbolo + " "

        t = rx.sub(troca, t)
    if maiusc:
        t = re.sub(r"([.?!]\s+|\n)([a-zà-ú])", lambda m: m.group(1) + m.group(2).upper(), t)
    t = re.sub(r"[ \t]+\n", "\n", t)
    return t.strip()


# ---------------------------------------------------------------------------
# Substituições do usuário
# ---------------------------------------------------------------------------
def substituicoes_usuario(t, pares, ajustes):
    for par in pares or []:
        try:
            de, para = str(par[0]).strip(), str(par[1]).strip()
        except (IndexError, TypeError):
            continue
        if not de:
            continue
        rx = re.compile(r"(?<!\w)" + re.escape(de) + r"(?!\w)", re.I)

        def troca(m, para=para):
            ajustes.append(f'"{m.group(0)}" → "{para}"')
            return para

        t = rx.sub(troca, t)
    return re.sub(r"[ \t]{2,}", " ", t).strip()


# ---------------------------------------------------------------------------
# NF
# ---------------------------------------------------------------------------
NF_REGRAS = [
    (r"(?<![\w])notas\s+fiscais(?![\w])", "NFs"),
    (r"(?<![\w])nota\s+fiscal(?![\w])", "NF"),
    (r"(?<![\w])(?:ene\s+efe\s+[eé]|nf-?e)(?![\w])", "NF-e"),
    (r"(?<![\w])(?:ene\s+efes|nfs|nots)(?![\w])", "NFs"),
    (r"(?<![\w])(?:ene\s+efe|n\s+f|nf)(?![\w])", "NF"),
    # "not" não é palavra do português; fica de fora quando é inglês ("not found")
    (r"(?<![\w])not(?![\w])(?!\s+(?:found|null|defined|allowed|valid|exist|working|available|supported|authorized))", "NF"),
    # "nota 3310" (com 3 dígitos ou mais) é a NF; "nota 10" continua nota
    (r"(?<![\w])notas?\s+(?:n[úu]mero\s+)?(?=\d{3,})", "NF "),
]


def corrigir_nf(t, ajustes):
    for padrao, novo in NF_REGRAS:
        def troca(m, novo=novo):
            if m.group(0) != novo:
                ajustes.append(f'"{m.group(0).strip()}" → "{novo.strip()}"')
            return novo

        t = re.sub(padrao, troca, t, flags=re.I)
    return t


# ---------------------------------------------------------------------------
# Códigos de programa: força o prefixo (TE, VA, LF...) quando o reconhecedor
# entende "ti 549", "t 549", "tê 549", "vê a 77", "éle éfe 12"...
# ---------------------------------------------------------------------------
TE_VAR = {"t", "ti", "tee", "the", "tei"}
LETRA_FALADA = {"a": "A", "ah": "A", "b": "B", "be": "B", "c": "C", "ce": "C", "e": "E", "eh": "E",
                "f": "F", "efe": "F", "fe": "F", "i": "I", "l": "L", "ele": "L", "le": "L",
                "m": "M", "eme": "M", "n": "N", "ene": "N", "p": "P", "pe": "P",
                "r": "R", "erre": "R", "re": "R", "t": "T", "te": "T", "ti": "T", "v": "V", "ve": "V"}
SEP_OK = re.compile(r"[\s\-]+")
PALAVRA_CURTA = re.compile(r"[^\W\d_]{1,5}")


def _opcoes_prefixo(n, pref_set):
    ops = []
    if n.upper() in pref_set:
        ops.append(n.upper())
    if n in TE_VAR and "TE" in pref_set:
        ops.append("TE")
    if n in LETRA_FALADA:
        ops.append(LETRA_FALADA[n])
    return ops


def _prefixos_possiveis(ns, pref_set):
    from itertools import product
    ops = [_opcoes_prefixo(n, pref_set) for n in ns]
    if any(not o for o in ops):
        return []
    return [c for c in ("".join(p) for p in product(*ops)) if c in pref_set]


def _numero_apos(partes, p):
    """partes[p] é o separador depois do prefixo. Devolve (numero, indice_do_fim) ou None."""
    if p + 1 >= len(partes) or not SEP_OK.fullmatch(partes[p]):
        return None
    tok = partes[p + 1]
    if re.fullmatch(r"\d{2,4}", tok):
        return tok, p + 2
    palavras, fim, q = [], None, p + 1
    while q < len(partes):
        w = norm(partes[q])
        seguinte = q + 2 < len(partes) and SEP_OK.fullmatch(partes[q + 1]) and norm(partes[q + 2]) in NUM_TODOS
        if w in NUM_TODOS:
            palavras.append(w)
            fim = q + 1
        elif w == "e" and palavras and seguinte:
            pass
        else:
            break
        if not (q + 2 < len(partes) and SEP_OK.fullmatch(partes[q + 1])):
            break
        q += 2
    numero = numero_por_extenso(palavras) if palavras else None
    if numero and (len(palavras) > 1 or int(numero) >= 10):  # "um" sozinho é palavra comum
        return numero, fim
    return None


def forcar_prefixos(texto, ajustes):
    pref_set = set(PREFIXOS)
    if not pref_set:
        return texto
    partes = re.findall(r"[^\W_]+|[\W_]+", texto)
    saida, i = [], 0
    while i < len(partes):
        achou = None
        if PALAVRA_CURTA.fullmatch(partes[i]):
            idx, j = [i], i
            while len(idx) < 3 and j + 2 < len(partes) and SEP_OK.fullmatch(partes[j + 1]) \
                    and PALAVRA_CURTA.fullmatch(partes[j + 2]):
                j += 2
                idx.append(j)
            for k in range(1, len(idx) + 1):
                num = _numero_apos(partes, idx[k - 1] + 1)
                if not num:
                    continue
                cand = _prefixos_possiveis([norm(partes[x]) for x in idx[:k]], pref_set)
                if cand:
                    achou = (cand[0], num[0], num[1])
                    break
        if achou:
            pref, numero, fim = achou
            orig, novo = "".join(partes[i:fim]), pref + numero
            if re.sub(r"[\s\-]", "", orig).lower() != novo.lower():
                ajustes.append(f'"{orig}" → "{novo}"')
            saida.append(novo)
            i = fim
        else:
            saida.append(partes[i])
            i += 1
    return "".join(saida)


CFG_TEXTO_PADRAO = {"limpar": True, "pontuacao": True, "nf": True, "codigos": True, "substituicoes": [],
                    "corrigir_prog": False, "nomes": False}


def ajustar_texto(t, cfg=None):
    """Devolve (texto ajustado, lista do que foi mudado)."""
    c = {**CFG_TEXTO_PADRAO, **(cfg or {})}
    ajustes = []
    if c["limpar"]:
        t, removidos = limpar_ditado(t)
        ajustes += removidos
    if c["pontuacao"]:
        t = pontuacao_falada(t, ajustes)
    t = substituicoes_usuario(t, c["substituicoes"], ajustes)
    if c["nf"]:
        t = corrigir_nf(t, ajustes)
    if c["codigos"]:
        t = forcar_prefixos(t, ajustes)
        t = normalizar_codigos(t)
        if c["corrigir_prog"] or c["nomes"]:
            t = aplicar_programas(t, c["corrigir_prog"], c["nomes"], ajustes)
    return t, ajustes


def consultar_programa(bruto):
    token = re.sub(r"[^A-Za-z0-9]", "", bruto).upper()
    m = re.fullmatch(r"([A-Z]+)(\d+)", token)
    if not m:
        return {"consulta": bruto, "status": "invalido", "resultados": []}
    prefixo, dig = m.group(1), m.group(2)
    numero = int(dig)
    if len(prefixo) == 2 and len(dig) == 4:
        hits = [c for c in CATALOGO if c["code"] == prefixo + dig]
    elif len(prefixo) == 2:
        hits = [c for c in CATALOGO if c["number"] == numero and c["prefix"][:2] == prefixo and len(c["prefix"]) in (2, 3)]
    else:
        hits = [c for c in CATALOGO if c["number"] == numero and c["prefix"] == prefixo]
    hits.sort(key=lambda c: c["code"])
    res = [f'{c["code"]} - {c["desc"]}' for c in hits]
    status = "unico" if len(hits) == 1 else "multiplo" if hits else "nao_encontrado"
    return {"consulta": bruto, "status": status, "resultados": res}


RE_CODIGO = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2,3})(\d{2,4})(?![0-9])")


def programas_no_texto(texto):
    if not CATALOGO:
        return []
    prefixos = set(PREFIXOS)
    achados = []
    for m in RE_CODIGO.finditer(texto):
        if m.group(1).upper() in prefixos:
            bruto = m.group(1) + m.group(2)
            if bruto not in achados:
                achados.append(bruto)
    return [consultar_programa(b) for b in achados]


# ---------------------------------------------------------------------------
# Menções a programas com sugestões ("de 503, te0 3 pe 5" -> TE0503 / TEP033...)
# ---------------------------------------------------------------------------
INICIO_FORTE = TE_VAR | {"te", "de", "d", "ve", "ele", "efe"}
PREFIXO_TE_FALADO = {"de", "d"}
SEP_MENCAO = re.compile(r"[\s,.\-]{0,2}")
RE_TOKEN = re.compile(r"[^\W\d_]+|\d+")


def _largura(prefixo):
    return 4 if len(prefixo) == 2 else 3


def _dist1(a, b):
    """Diferem em no máximo 1 troca ou 1 par de dígitos trocados (mesmo tamanho)."""
    if len(a) != len(b):
        return False
    dif = [i for i in range(len(a)) if a[i] != b[i]]
    if len(dif) <= 1:
        return True
    return len(dif) == 2 and dif[1] == dif[0] + 1 and a[dif[0]] == b[dif[1]] and a[dif[1]] == b[dif[0]]


def _opcoes_sugestao(n, pref_set):
    ops = _opcoes_prefixo(n, pref_set)
    if n in PREFIXO_TE_FALADO and "TE" in pref_set and "TE" not in ops:
        ops.append("TE")
    return ops


def _sugerir(letras, digitos, permitir_proximos=True, maximo=4):
    """letras: palavras (normalizadas) ouvidas antes/entre os dígitos; devolve [{code, desc, exato}]."""
    pref_set = set(PREFIXOS)
    variantes = []
    if letras:
        variantes.append(letras)
        if len(letras) > 1:
            variantes.append(letras[:1])
    prefixos = []
    for v in variantes:
        ops = [_opcoes_sugestao(n, pref_set) for n in v]
        if any(not o for o in ops):
            continue
        from itertools import product
        for comb in product(*ops):
            c = "".join(comb)
            if c in pref_set and c not in prefixos:
                prefixos.append(c)
    exatos, proximos = [], []
    if not digitos:
        return []
    numero = int(digitos)
    for pre in prefixos:
        larg = _largura(pre)
        alvo = digitos.zfill(larg) if len(digitos) <= larg else None
        for c in CATALOGO:
            if c["prefix"] != pre:
                continue
            item = {"code": c["code"], "desc": c["desc"], "exato": c["number"] == numero}
            if item["exato"]:
                if item not in exatos:
                    exatos.append(item)
            elif permitir_proximos and alvo and _dist1(alvo, str(c["number"]).zfill(larg)):
                if item not in proximos:
                    proximos.append(item)
    return (exatos + proximos[:max(0, maximo - len(exatos))])[:maximo]


def mencoes_programas(texto):
    """Lista, na ordem do texto, as menções a programas: códigos já escritos e trechos que
    parecem um código mal reconhecido. Cada item: ini, fim, bruto, tipo ('valido'|'suspeito'),
    status (consultar_programa, só 'valido') e sugestoes."""
    if not CATALOGO:
        return []
    pref_set = set(PREFIXOS)
    achados, ocupado = [], []
    for m in RE_CODIGO.finditer(texto):
        if m.group(1).upper() not in pref_set:
            continue
        bruto = m.group(1) + m.group(2)
        cons = consultar_programa(bruto)
        sug = []
        if cons["status"] == "nao_encontrado":
            sug = _sugerir([m.group(1).lower()], m.group(2))
            sug = [s for s in sug if s["code"] != bruto.upper()]
        achados.append({"ini": m.start(), "fim": m.end(), "bruto": bruto, "tipo": "valido",
                        "status": cons["status"], "resultados": cons["resultados"], "sugestoes": sug})
        ocupado.append((m.start(), m.end()))

    toks = [(m.group(0), m.start(), m.end()) for m in RE_TOKEN.finditer(texto)
            if not any(a <= m.start() < b for a, b in ocupado)]
    n, i = len(toks), 0
    while i < n:
        txt, ini, fim = toks[i]
        if txt.isdigit() or norm(txt) not in INICIO_FORTE:
            i += 1
            continue
        letras, soma, ultimo, j = [norm(txt)], 0, i, i + 1
        digs = []
        while j < n:
            u, ui, uf = toks[j]
            if not SEP_MENCAO.fullmatch(texto[toks[j - 1][2]:ui]):
                break
            if u.isdigit():
                if soma + len(u) > 4:
                    break
                soma += len(u)
                digs.append(u)
                ultimo = j
            else:
                w = norm(u)
                if soma >= 3 or len(w) > 4 or not _opcoes_prefixo(w, pref_set):
                    break
                letras.append(w)
            j += 1
        if soma >= 2:
            ini_, fim_ = toks[i][1], toks[ultimo][2]
            digitos = "".join(digs)
            letras_ate = []
            for k in range(i, ultimo + 1):
                if not toks[k][0].isdigit():
                    letras_ate.append(norm(toks[k][0]))
            forte_te = letras_ate and letras_ate[0] in PREFIXO_TE_FALADO
            sug = _sugerir(letras_ate, digitos, permitir_proximos=not forte_te)
            if sug:
                achados.append({"ini": ini_, "fim": fim_, "bruto": texto[ini_:fim_], "tipo": "suspeito",
                                "status": "suspeito", "resultados": [], "sugestoes": sug})
            i = ultimo + 1
        else:
            i += 1
    achados.sort(key=lambda a: a["ini"])
    return achados


def aplicar_programas(texto, corrigir, nomes, ajustes):
    """corrigir: troca trecho suspeito quando há uma única sugestão exata.
    nomes: escreve ' - Nome oficial' depois de códigos únicos."""
    for m in sorted(mencoes_programas(texto), key=lambda a: -a["ini"]):
        codigo = None
        desc = None
        if m["tipo"] == "valido" and m["status"] == "unico":
            codigo = m["bruto"].upper()
            desc = m["resultados"][0].split(" - ", 1)[1] if " - " in m["resultados"][0] else None
            codigo = m["resultados"][0].split(" - ", 1)[0]
        elif m["tipo"] == "suspeito" and corrigir:
            exatos = [s for s in m["sugestoes"] if s["exato"]]
            if len(exatos) == 1:
                codigo, desc = exatos[0]["code"], exatos[0]["desc"]
                ajustes.append(f'"{m["bruto"]}" → "{codigo}"')
        if not codigo:
            continue
        resto = texto[m["fim"]:]
        novo = codigo
        if nomes and desc and not resto.startswith(" - "):
            novo = f"{codigo} - {desc}"
        texto = texto[:m["ini"]] + novo + texto[m["fim"]:]
    return texto
