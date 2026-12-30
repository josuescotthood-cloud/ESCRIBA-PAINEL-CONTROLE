import http.server
import socketserver
import sqlite3
import json
import os
import sys
from datetime import datetime

import base64
import zlib
import re
import shutil

def _parse_cmap_tounicode(dec):
    cmap = {}
    if "beginbfchar" not in dec and "beginbfrange" not in dec:
        return cmap
    def _dec_hex(h):
        out = ""
        for i in range(0, len(h) - 3, 4):
            out += chr(int(h[i:i+4], 16))
        if not out and len(h) == 2:
            out = chr(int(h, 16))
        return out
    for mc in re.finditer(r"beginbfchar([\s\S]*?)endbfchar", dec):
        for mp in re.finditer(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", mc.group(1)):
            t = _dec_hex(mp.group(2))
            if t:
                cmap[mp.group(1).upper()] = t
    for mr in re.finditer(r"beginbfrange([\s\S]*?)endbfrange", dec):
        bloco = mr.group(1)
        for mra in re.finditer(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*\[([\s\S]*?)\]", bloco):
            ini = int(mra.group(1), 16)
            pad_len = len(mra.group(1))
            itens = re.findall(r"<([0-9A-Fa-f]+)>", mra.group(3))
            for idx, hx_val in enumerate(itens):
                t = _dec_hex(hx_val)
                if t:
                    cmap[format(ini + idx, f"0{pad_len}X")] = t
        for mrg in re.finditer(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", bloco):
            ini = int(mrg.group(1), 16)
            fim = int(mrg.group(2), 16)
            dst = int(mrg.group(3), 16)
            pad_len = len(mrg.group(1))
            if fim >= ini and (fim - ini) <= 1024:
                for c in range(ini, fim + 1):
                    cmap[format(c, f"0{pad_len}X")] = chr(dst)
                    dst += 1
    return cmap

def _decompress_pdf_stream(raw_str):
    stream_bytes = raw_str.encode("latin1", errors="ignore")
    for cand in (stream_bytes, stream_bytes[:-1] if len(stream_bytes) > 2 else stream_bytes):
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS, 47):
            try:
                return zlib.decompress(cand, wbits).decode("latin1", errors="ignore")
            except Exception:
                pass
    return raw_str

def _extrair_texto_pdf_bytes(raw_bytes):
    if not raw_bytes:
        return ""
    latin = raw_bytes.decode("latin1", errors="ignore")
    objs = {}
    streams_por_obj = {}
    streams_soltos = []
    cmaps_por_obj = {}

    for m in re.finditer(r"(\d+)\s+\d+\s+obj\b([\s\S]*?)endobj", latin):
        oid = m.group(1)
        body = m.group(2)
        objs[oid] = body
        ms = re.search(r"stream[ \t]*(?:\r\n|\n|\r)([\s\S]*?)(?:\r\n|\n|\r)?endstream", body)
        if ms:
            dec = _decompress_pdf_stream(ms.group(1))
            if "/Type /ObjStm" in body or "/Type/ObjStm" in body:
                mf = re.search(r"/First\s+(\d+)", body)
                if mf:
                    first_off = int(mf.group(1))
                    hdr = dec[:first_off].strip().split()
                    data_part = dec[first_off:]
                    pairs = []
                    for i in range(0, len(hdr) - 1, 2):
                        try:
                            pairs.append((hdr[i], int(hdr[i + 1])))
                        except Exception:
                            pass
                    for i, (sub_id, off) in enumerate(pairs):
                        end_off = pairs[i + 1][1] if i + 1 < len(pairs) else len(data_part)
                        if sub_id not in objs:
                            objs[sub_id] = data_part[off:end_off]
            elif "beginbfchar" in dec or "beginbfrange" in dec:
                cm = _parse_cmap_tounicode(dec)
                if cm:
                    cmaps_por_obj[oid] = cm
            else:
                streams_por_obj[oid] = dec

    if not streams_por_obj:
        for m in re.finditer(r"stream[ \t]*(?:\r\n|\n|\r)([\s\S]*?)(?:\r\n|\n|\r)?endstream", latin):
            dec = _decompress_pdf_stream(m.group(1))
            if "beginbfchar" in dec or "beginbfrange" in dec:
                cm = _parse_cmap_tounicode(dec)
                if cm:
                    cmaps_por_obj[f"anon_{len(cmaps_por_obj)}"] = cm
            else:
                streams_soltos.append(dec)

    font_obj_to_cmap = {}
    for oid, body in objs.items():
        mtu = re.search(r"/ToUnicode\s+(\d+)\s+\d+\s+R", body)
        if mtu and mtu.group(1) in cmaps_por_obj:
            font_obj_to_cmap[oid] = cmaps_por_obj[mtu.group(1)]

    font_name_global = {}
    for oid, body in objs.items():
        for mf in re.finditer(r"/Font\s*<<([\s\S]*?)>>", body):
            for mr in re.finditer(r"/([A-Za-z0-9_.\-]+)\s+(\d+)\s+\d+\s+R", mf.group(1)):
                fname, foid = mr.group(1), mr.group(2)
                if foid in font_obj_to_cmap:
                    font_name_global.setdefault(fname, font_obj_to_cmap[foid])

    content_font_maps = {}
    for oid, body in objs.items():
        if "/Type /Page" not in body and "/Type/Page" not in body:
            continue
        if "/Type /Pages" in body or "/Type/Pages" in body:
            continue
        res_body = body
        mres = re.search(r"/Resources\s+(\d+)\s+\d+\s+R", body)
        if mres and mres.group(1) in objs:
            res_body = objs[mres.group(1)]
        page_fonts = {}
        for mf in re.finditer(r"/Font\s*<<([\s\S]*?)>>", res_body):
            for mr in re.finditer(r"/([A-Za-z0-9_.\-]+)\s+(\d+)\s+\d+\s+R", mf.group(1)):
                fname, foid = mr.group(1), mr.group(2)
                if foid in font_obj_to_cmap:
                    page_fonts[fname] = font_obj_to_cmap[foid]
        if page_fonts:
            mc_arr = re.search(r"/Contents\s*\[([\s\S]*?)\]", body)
            mc_one = re.search(r"/Contents\s+(\d+)\s+\d+\s+R", body)
            c_ids = re.findall(r"(\d+)\s+\d+\s+R", mc_arr.group(1)) if mc_arr else ([mc_one.group(1)] if mc_one else [])
            for cid in c_ids:
                content_font_maps[cid] = page_fonts

    def _dec_tokens_stream(dec, f_map):
        out_lines = []
        dec_norm = re.sub(r"\b(Td|TD|T\*|Tm)\b", " \n ", dec)
        active_cmap = None
        for linha in dec_norm.splitlines():
            pedacos = []
            for tok in re.finditer(r"/([A-Za-z0-9_.\-]+)\s+[\d.]+\s+Tf|\(([^()\\]*(?:\\.[^()\\]*)*)\)|<([0-9A-Fa-f\s]{2,})>", linha):
                if tok.group(1) is not None:
                    fname = tok.group(1)
                    active_cmap = f_map.get(fname) or font_name_global.get(fname)
                elif tok.group(2) is not None:
                    s = tok.group(2)
                    s = re.sub(r"\\([0-7]{1,3})", lambda mm: chr(int(mm.group(1), 8)), s)
                    s = re.sub(r"\\([()\\])", r"\1", s)
                    s = s.replace("\\n", " ").replace("\\r", " ").replace("\\t", " ")
                    if active_cmap and s:
                        hits = 0
                        mapped = []
                        for ch in s:
                            hx = format(ord(ch) & 0xFF, "02X")
                            if hx in active_cmap:
                                mapped.append(active_cmap[hx])
                                hits += 1
                            else:
                                mapped.append(ch)
                        if hits > 0 and hits >= len(s) * 0.4:
                            s = "".join(mapped)
                    pedacos.append(s)
                elif tok.group(3) is not None:
                    hx = re.sub(r"\s+", "", tok.group(3)).upper()
                    if len(hx) >= 2 and len(hx) % 2 == 0:
                        try:
                            if active_cmap:
                                mapped = ""
                                hits = 0
                                step = 4 if (len(hx) % 4 == 0 and hx[:2] not in active_cmap) else 2
                                for k in range(0, len(hx) - step + 1, step):
                                    g = hx[k:k+step]
                                    if g in active_cmap:
                                        mapped += active_cmap[g]
                                        hits += 1
                                if hits > 0:
                                    pedacos.append(mapped)
                                    continue
                            b = bytes.fromhex(hx)
                            if b.startswith(b"\xfe\xff"):
                                pedacos.append(b[2:].decode("utf-16-be", errors="ignore"))
                            else:
                                pedacos.append(b.decode("latin1", errors="ignore"))
                        except Exception:
                            pass
            txt_ln = "".join(pedacos).strip()
            if txt_ln:
                out_lines.append(txt_ln)
        return out_lines

    partes = []
    if streams_por_obj:
        for oid, dec in streams_por_obj.items():
            partes.extend(_dec_tokens_stream(dec, content_font_maps.get(oid, {})))
    else:
        for dec in streams_soltos:
            partes.extend(_dec_tokens_stream(dec, {}))
    return "\n".join(partes).strip()

os.chdir(os.path.dirname(os.path.abspath(__file__)))

def _obter_porta(padrao):
    for i, arg in enumerate(sys.argv[1:], start=1):
        if arg == "--porta" and i + 1 < len(sys.argv):
            try:
                return int(sys.argv[i + 1])
            except Exception:
                pass
        elif arg.isdigit():
            return int(arg)
    env_p = os.environ.get("ESCRIBA_PORTA", "").strip()
    if env_p.isdigit():
        return int(env_p)
    return padrao

PORTA = _obter_porta(8085)
def _pasta_gravavel(pasta):
    try:
        teste = os.path.join(pasta, f".escriba_write_test_{os.getpid()}")
        with open(teste, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(teste)
        return True
    except Exception:
        return False


def _resolver_db_file(nome_db, nome_legado=None):
    pasta_app = os.getcwd()
    escolhido = nome_db
    if nome_legado and not os.path.exists(os.path.join(pasta_app, nome_db)) and os.path.exists(os.path.join(pasta_app, nome_legado)):
        escolhido = nome_legado
    if _pasta_gravavel(pasta_app):
        return escolhido
    data_dir = os.environ.get("ESCRIBA_DATA_DIR", "").strip()
    if not data_dir:
        base_local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        data_dir = os.path.join(base_local, "ESCRIBA_HUB", "dados", os.path.basename(pasta_app))
    os.makedirs(data_dir, exist_ok=True)
    dest_db = os.path.join(data_dir, escolhido)
    origem_db = os.path.join(pasta_app, escolhido)
    if not os.path.exists(dest_db) and os.path.exists(origem_db):
        try:
            import shutil
            shutil.copy2(origem_db, dest_db)
        except Exception:
            pass
    return dest_db

DB_FILE = _resolver_db_file("controle_cautelares_dpsjn.db")


def init_db():
    conn = sqlite3.connect(DB_FILE, timeout=15.0)
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS inqueritos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        numero_ip TEXT,
        data_instauracao TEXT,
        indiciado TEXT,
        natureza TEXT,
        enquadramento_prazo TEXT,
        data_inicio TEXT,
        data_prazo TEXT,
        status TEXT,
        responsavel TEXT DEFAULT '',
        numero_processo TEXT DEFAULT '',
        ocorrencias TEXT DEFAULT '[]'
    )""")
    c.execute("PRAGMA table_info(inqueritos)")
    cols_ip = [r[1] for r in c.fetchall()]
    if "responsavel" not in cols_ip:
        c.execute("ALTER TABLE inqueritos ADD COLUMN responsavel TEXT DEFAULT ''")
    if "numero_processo" not in cols_ip:
        c.execute("ALTER TABLE inqueritos ADD COLUMN numero_processo TEXT DEFAULT ''")
    if "ocorrencias" not in cols_ip:
        c.execute("ALTER TABLE inqueritos ADD COLUMN ocorrencias TEXT DEFAULT '[]'")
    c.execute("""CREATE TABLE IF NOT EXISTS processos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        numero_processo TEXT,
        tipo TEXT,
        procedimento TEXT,
        processo_originario TEXT DEFAULT '',
        processos_vinculados TEXT DEFAULT '[]',
        ips_vinculados TEXT DEFAULT '[]',
        observacao TEXT DEFAULT '',
        data_registro TEXT DEFAULT ''
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS cautelares (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        data_registro TEXT,
        data_peticao TEXT,
        procedimento TEXT,
        numero_processo TEXT,
        tipo TEXT,
        status TEXT,
        observacao TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS prisoes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        data_hora TEXT,
        nome_preso TEXT,
        tipo_prisao TEXT,
        procedimento TEXT,
        numero_processo TEXT,
        origem_cautelar TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS config (
        chave TEXT PRIMARY KEY,
        valor TEXT
    )""")
    conn.commit()
    conn.close()



def _norm_num_ip(s):
    txt = str(s or "").strip()
    m = re.search(r"(\d+\s*/\s*20\d{2}|\d+\s*/\s*\d{2})", txt)
    if m:
        return re.sub(r"\s+", "", m.group(1))
    return re.sub(r"^(?:IP|Inqu[eé]rito(?:\s+Policial)?)\s*(?:n[º°o.]*)?\s*", "", txt, flags=re.I).strip()


def _chave_ip_unica(s):
    n = _norm_num_ip(s)
    return re.sub(r"^0+(\d+/)", r"\1", n).lower().strip()


def _parse_json_lista(val):
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    try:
        arr = json.loads(val or "[]")
        if isinstance(arr, list):
            return [str(x).strip() for x in arr if str(x).strip()]
    except Exception:
        pass
    return []


def _adicionar_unico(lista, item):
    it = str(item or "").strip()
    if not it:
        return lista
    if not any(x.lower() == it.lower() for x in lista):
        lista.append(it)
    return lista


def _buscar_ip_row(c, num_ip):
    alvo = _norm_num_ip(num_ip)
    if not alvo:
        return None
    c.execute("SELECT id, numero_ip, numero_processo FROM inqueritos")
    for r in c.fetchall():
        if _norm_num_ip(r[1]) == alvo:
            return r
    return None


def _normalizar_ocorrencias_lista(val):
    itens = []
    if val is None:
        return itens
    raw_list = []
    if isinstance(val, list):
        raw_list = val
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            return itens
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    raw_list = parsed
            except Exception:
                raw_list = [x.strip() for x in re.split(r"[,;\n]+", s) if x.strip()]
        else:
            raw_list = [x.strip() for x in re.split(r"[,;\n]+", s) if x.strip()]
    vistos = set()
    for it in raw_list:
        if isinstance(it, dict):
            num = str(it.get("numero") or it.get("ocorrencia") or "").strip()
            obs = str(it.get("observacao") or it.get("obs") or "").strip()
        else:
            num = str(it or "").strip()
            obs = ""
        if not num:
            continue
        k = num.lower()
        if k in vistos:
            continue
        vistos.add(k)
        itens.append({"numero": num, "observacao": obs})
    return itens


def _garantir_processo_vinculado(c, num_proc, tipo="Processo do IP", num_ip="", proc_orig="", procs_vinc=None, obs="", forcar_tipo=False):
    np = str(num_proc or "").strip()
    if not np:
        return None
    c.execute("SELECT id, tipo, procedimento, processo_originario, processos_vinculados, ips_vinculados, observacao FROM processos WHERE numero_processo = ?", (np,))
    row = c.fetchone()
    if not row:
        ips_list = _adicionar_unico([], _norm_num_ip(num_ip) if num_ip else "")
        pv_list = []
        for pv in (procs_vinc or []):
            pv_list = _adicionar_unico(pv_list, pv)
        if proc_orig and proc_orig != np:
            pv_list = _adicionar_unico(pv_list, proc_orig)
        c.execute("""INSERT INTO processos
            (numero_processo, tipo, procedimento, processo_originario, processos_vinculados, ips_vinculados, observacao, data_registro)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (np, tipo or "Processo do IP", _norm_num_ip(num_ip) if num_ip else "",
             proc_orig or "", json.dumps(pv_list, ensure_ascii=False),
             json.dumps(ips_list, ensure_ascii=False), obs or "",
             datetime.now().strftime("%Y-%m-%dT%H:%M")))
        return c.lastrowid
    else:
        pid, tipo_at, proc_at, orig_at, pv_raw, ips_raw, obs_at = row
        ips_list = _parse_json_lista(ips_raw)
        if num_ip:
            ips_list = _adicionar_unico(ips_list, _norm_num_ip(num_ip))
        pv_list = _parse_json_lista(pv_raw)
        for pv in (procs_vinc or []):
            if pv != np:
                pv_list = _adicionar_unico(pv_list, pv)
        if proc_orig and proc_orig != np:
            pv_list = _adicionar_unico(pv_list, proc_orig)
        novo_orig = orig_at or proc_orig or ""
        novo_proc_at = proc_at or (_norm_num_ip(num_ip) if num_ip else "")
        novo_tipo = (tipo or tipo_at or "Processo do IP") if forcar_tipo else (tipo_at or tipo or "Processo do IP")
        novo_obs = obs_at or obs or ""
        c.execute("""UPDATE processos SET tipo=?, procedimento=?, processo_originario=?, processos_vinculados=?, ips_vinculados=?, observacao=? WHERE id=?""",
            (novo_tipo, novo_proc_at, novo_orig, json.dumps(pv_list, ensure_ascii=False), json.dumps(ips_list, ensure_ascii=False), novo_obs, pid))
        return pid


def _sincronizar_vinculo_ip_inicial(c, num_ip, num_proc):
    np = str(num_proc or "").strip()
    if not num_ip or not np:
        return
    row = _buscar_ip_row(c, num_ip)
    if row and not (row[2] or "").strip():
        c.execute("UPDATE inqueritos SET numero_processo=? WHERE id=?", (np, row[0]))


def _sincronizar_vinculos_reciprocos_processo(c, num_proc, lista_outros):
    np = str(num_proc or "").strip()
    if not np:
        return
    for outro in (lista_outros or []):
        o = str(outro or "").strip()
        if not o or o == np:
            continue
        c.execute("SELECT id, processos_vinculados FROM processos WHERE numero_processo = ?", (o,))
        r = c.fetchone()
        if r:
            pv = _adicionar_unico(_parse_json_lista(r[1]), np)
            c.execute("UPDATE processos SET processos_vinculados=? WHERE id=?", (json.dumps(pv, ensure_ascii=False), r[0]))


class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        rota = self.path.split("?", 1)[0]
        if rota == "/" or rota == "":
            self.path = "/index.html"
            return super().do_GET()
        elif rota == "/api/tudo":
            conn = sqlite3.connect(DB_FILE, timeout=15.0)
            conn.row_factory = sqlite3.Row
            c = conn.cursor()
            c.execute("SELECT * FROM inqueritos ORDER BY data_prazo ASC, id DESC")
            ips = [dict(r) for r in c.fetchall()]
            c.execute("SELECT * FROM cautelares ORDER BY data_registro DESC, id DESC")
            cauts = [dict(r) for r in c.fetchall()]
            c.execute("SELECT * FROM prisoes ORDER BY data_hora DESC, id DESC")
            pris = [dict(r) for r in c.fetchall()]
            c.execute("SELECT * FROM processos ORDER BY id DESC")
            procs = [dict(r) for r in c.fetchall()]
            c.execute("SELECT valor FROM config WHERE chave='logo'")
            row_logo = c.fetchone()
            logo = row_logo["valor"] if row_logo else ""
            conn.close()
            self.responder_json({
                "inqueritos": ips,
                "cautelares": cauts,
                "prisoes": pris,
                "processos": procs,
                "logo": logo
            })
        else:
            return super().do_GET()

    def do_POST(self):
        rota = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        conn = sqlite3.connect(DB_FILE, timeout=15.0)
        c = conn.cursor()

        if rota == "/api/ip/salvar":
            num_ip_val = (body.get("numero_ip") or "").strip()
            num_proc_val = (body.get("numero_processo") or "").strip()
            tipo_proc_val = (body.get("tipo_processo") or "").strip()
            tem_ocorrencias = "ocorrencias" in body
            chave_nova = _chave_ip_unica(num_ip_val)
            if chave_nova:
                c.execute("SELECT id, numero_ip FROM inqueritos")
                for rid_ex, rnum_ex in c.fetchall():
                    if body.get("id") and str(rid_ex) == str(body.get("id")):
                        continue
                    if _chave_ip_unica(rnum_ex) == chave_nova:
                        conn.close()
                        self.responder_json({
                            "status": "duplicado",
                            "duplicado": True,
                            "mensagem": f"O IP {rnum_ex} já está cadastrado no Painel de Controle (trava contra duplicidade).",
                            "id_existente": rid_ex,
                            "numero_ip_existente": rnum_ex
                        }, 409)
                        return
            ocorr_json = json.dumps(_normalizar_ocorrencias_lista(body.get("ocorrencias")), ensure_ascii=False) if tem_ocorrencias else None
            if body.get("id"):
                c.execute("SELECT numero_ip, numero_processo, ocorrencias FROM inqueritos WHERE id=?", (body["id"],))
                ant = c.fetchone()
                old_ip_norm = _norm_num_ip(ant[0]) if ant else ""
                new_ip_norm = _norm_num_ip(num_ip_val)
                old_proc_val = (ant[1] or "").strip() if ant else ""
                ocorr_final = ocorr_json if tem_ocorrencias else (ant[2] if ant and len(ant) > 2 and ant[2] else "[]")
                c.execute("""UPDATE inqueritos SET
                    numero_ip=?, data_instauracao=?, indiciado=?, natureza=?,
                    enquadramento_prazo=?, data_inicio=?, data_prazo=?, status=?, responsavel=?, numero_processo=?, ocorrencias=?
                    WHERE id=?""",
                    (num_ip_val, body.get("data_instauracao", ""),
                     body.get("indiciado", ""), body.get("natureza", ""),
                     body.get("enquadramento_prazo", ""), body.get("data_inicio", ""),
                     body.get("data_prazo", ""), body.get("status", "Em Andamento"),
                     (body.get("responsavel") or "").strip(), num_proc_val, ocorr_final,
                     body["id"]))
                if old_ip_norm and new_ip_norm and old_ip_norm.lower() != new_ip_norm.lower():
                    c.execute("SELECT id, procedimento, ips_vinculados FROM processos")
                    for pid_r, proc_r, ips_r in c.fetchall():
                        ips_l = _parse_json_lista(ips_r)
                        mudou_p = False
                        novos_ips = []
                        for x in ips_l:
                            if _norm_num_ip(x).lower() == old_ip_norm.lower():
                                novos_ips = _adicionar_unico(novos_ips, new_ip_norm)
                                mudou_p = True
                            else:
                                novos_ips = _adicionar_unico(novos_ips, x)
                        novo_proc_r = proc_r
                        if _norm_num_ip(proc_r).lower() == old_ip_norm.lower():
                            novo_proc_r = new_ip_norm
                            mudou_p = True
                        if mudou_p:
                            c.execute("UPDATE processos SET procedimento=?, ips_vinculados=? WHERE id=?",
                                      (novo_proc_r, json.dumps(novos_ips, ensure_ascii=False), pid_r))
                    c.execute("SELECT id, procedimento FROM cautelares")
                    for cid_r, cproc_r in c.fetchall():
                        if _norm_num_ip(cproc_r).lower() == old_ip_norm.lower():
                            c.execute("UPDATE cautelares SET procedimento=? WHERE id=?", (num_ip_val, cid_r))
                    c.execute("SELECT id, procedimento FROM prisoes")
                    for prid_r, pproc_r in c.fetchall():
                        if _norm_num_ip(pproc_r).lower() == old_ip_norm.lower():
                            c.execute("UPDATE prisoes SET procedimento=? WHERE id=?", (num_ip_val, prid_r))
                if old_proc_val and old_proc_val != num_proc_val and old_ip_norm:
                    c.execute("SELECT id, procedimento, ips_vinculados FROM processos WHERE numero_processo=?", (old_proc_val,))
                    rp_old = c.fetchone()
                    if rp_old:
                        ips_at = _parse_json_lista(rp_old[2])
                        novos_ips = [x for x in ips_at if _norm_num_ip(x).lower() != old_ip_norm.lower()]
                        novo_pr = rp_old[1] if _norm_num_ip(rp_old[1]).lower() != old_ip_norm.lower() else (novos_ips[0] if novos_ips else "")
                        c.execute("UPDATE processos SET procedimento=?, ips_vinculados=? WHERE id=?",
                                  (novo_pr, json.dumps(novos_ips, ensure_ascii=False), rp_old[0]))
            else:
                ocorr_final = ocorr_json if tem_ocorrencias else "[]"
                c.execute("""INSERT INTO inqueritos
                    (numero_ip, data_instauracao, indiciado, natureza, enquadramento_prazo, data_inicio, data_prazo, status, responsavel, numero_processo, ocorrencias)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (num_ip_val, body.get("data_instauracao", ""),
                     body.get("indiciado", ""), body.get("natureza", ""),
                     body.get("enquadramento_prazo", ""), body.get("data_inicio", ""),
                     body.get("data_prazo", ""), body.get("status", "Em Andamento"),
                     (body.get("responsavel") or "").strip(), num_proc_val, ocorr_final))
            if num_proc_val:
                _garantir_processo_vinculado(c, num_proc_val, tipo_proc_val or "Processo do IP", num_ip_val, forcar_tipo=bool(tipo_proc_val))

        elif rota == "/api/ip/mudar-carga":
            ip_id = body.get("id")
            resp_nome = (body.get("responsavel") or "").strip()
            if ip_id:
                c.execute("UPDATE inqueritos SET responsavel=? WHERE id=?", (resp_nome, ip_id))
                conn.commit()
                conn.close()
                self.responder_json({"status": "ok", "atualizado": True, "id": ip_id, "responsavel": resp_nome})
                return
            conn.commit()
            conn.close()
            self.responder_json({"status": "ok", "atualizado": False})
            return

        elif rota == "/api/cautelar/salvar":
            proc_caut = (body.get("procedimento") or "").strip()
            num_proc_caut = (body.get("numero_processo") or "").strip()
            tipo_caut = (body.get("tipo") or "").strip()
            obs_caut = (body.get("observacao") or "").strip()
            if body.get("id"):
                c.execute("""UPDATE cautelares SET
                    data_registro=?, data_peticao=?, procedimento=?, numero_processo=?,
                    tipo=?, status=?, observacao=?
                    WHERE id=?""",
                    (body.get("data_registro", ""), body.get("data_peticao", ""),
                     proc_caut, num_proc_caut,
                     tipo_caut, body.get("status", ""),
                     obs_caut, body["id"]))
            else:
                c.execute("""INSERT INTO cautelares
                    (data_registro, data_peticao, procedimento, numero_processo, tipo, status, observacao)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (body.get("data_registro", ""), body.get("data_peticao", ""),
                     proc_caut, num_proc_caut,
                     tipo_caut, body.get("status", ""),
                     obs_caut))
            if num_proc_caut and proc_caut:
                _sincronizar_vinculo_ip_inicial(c, proc_caut, num_proc_caut)
                _garantir_processo_vinculado(c, num_proc_caut, tipo_caut or "Cautelar", proc_caut, obs=obs_caut)

        elif rota == "/api/prisao/salvar":
            if body.get("id"):
                c.execute("""UPDATE prisoes SET
                    data_hora=?, nome_preso=?, tipo_prisao=?, procedimento=?,
                    numero_processo=?, origem_cautelar=?
                    WHERE id=?""",
                    (body.get("data_hora", ""), body.get("nome_preso", ""),
                     body.get("tipo_prisao", ""), body.get("procedimento", ""),
                     body.get("numero_processo", ""), body.get("origem_cautelar", "Não"),
                     body["id"]))
            else:
                c.execute("""INSERT INTO prisoes
                    (data_hora, nome_preso, tipo_prisao, procedimento, numero_processo, origem_cautelar)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (body.get("data_hora", ""), body.get("nome_preso", ""),
                     body.get("tipo_prisao", ""), body.get("procedimento", ""),
                     body.get("numero_processo", ""), body.get("origem_cautelar", "Não")))

        elif rota == "/api/ip/atualizar-status":
            num_ip = (body.get("numero_ip") or "").strip()
            novo_status = (body.get("status") or "").strip()
            if num_ip and novo_status:
                c.execute("SELECT id FROM inqueritos WHERE numero_ip = ?", (num_ip,))
                row = c.fetchone()
                if not row:
                    c.execute("SELECT id FROM inqueritos WHERE numero_ip LIKE ?", (f"%{num_ip}%",))
                    row = c.fetchone()
                if row:
                    c.execute("UPDATE inqueritos SET status=? WHERE id=?", (novo_status, row[0]))
                    conn.commit()
                    conn.close()
                    self.responder_json({"status": "ok", "atualizado": True, "id": row[0]})
                    return
            conn.commit()
            conn.close()
            self.responder_json({"status": "ok", "atualizado": False})
            return

        elif rota == "/api/ip/lote":
            itens = body.get("itens") or []
            c.execute("SELECT numero_ip FROM inqueritos")
            chaves_existentes = {_chave_ip_unica(r[0]) for r in c.fetchall() if _chave_ip_unica(r[0])}
            inseridos = 0
            for it in itens:
                num = (it.get("numero_ip") or "").strip()
                if not num:
                    continue
                ch_it = _chave_ip_unica(num)
                if ch_it and ch_it in chaves_existentes:
                    continue
                if ch_it:
                    chaves_existentes.add(ch_it)
                c.execute("""INSERT INTO inqueritos
                    (numero_ip, data_instauracao, indiciado, natureza, enquadramento_prazo, data_inicio, data_prazo, status, responsavel)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (num, it.get("data_instauracao", ""),
                     it.get("indiciado", ""), it.get("natureza", ""),
                     it.get("enquadramento_prazo", "Comum: Réu Solto (30 dias)"),
                     it.get("data_inicio", ""), it.get("data_prazo", ""),
                     it.get("status", "Em Andamento"),
                     (it.get("responsavel") or "").strip()))
                inseridos += 1
            conn.commit()
            conn.close()
            self.responder_json({"status": "ok", "inseridos": inseridos})
            return

        elif rota == "/api/extrair-pdf":
            try:
                b64 = body.get("pdf_base64", "")
                if "," in b64:
                    b64 = b64.split(",", 1)[1]
                raw_pdf = base64.b64decode(b64)
                txt_pdf = _extrair_texto_pdf_bytes(raw_pdf)
                conn.close()
                self.responder_json({"status": "ok", "texto": txt_pdf})
            except Exception as e:
                conn.close()
                self.responder_json({"status": "erro", "erro": str(e), "texto": ""})
            return

        elif rota == "/api/processo/salvar":
            np = (body.get("numero_processo") or "").strip()
            tipo_p = (body.get("tipo") or "Processo do IP").strip()
            proc_p = _norm_num_ip(body.get("procedimento") or "")
            orig_p = (body.get("processo_originario") or "").strip()
            obs_p = (body.get("observacao") or "").strip()
            dt_p = (body.get("data_registro") or datetime.now().strftime("%Y-%m-%dT%H:%M")).strip()
            ips_vinc_raw = _parse_json_lista(body.get("ips_vinculados"))
            ips_vinc = []
            for x in ips_vinc_raw:
                ips_vinc = _adicionar_unico(ips_vinc, _norm_num_ip(x))
            if proc_p:
                ips_vinc = _adicionar_unico(ips_vinc, proc_p)
            procs_vinc = _parse_json_lista(body.get("processos_vinculados"))
            if orig_p and orig_p != np:
                procs_vinc = _adicionar_unico(procs_vinc, orig_p)
            ips_json = json.dumps(ips_vinc, ensure_ascii=False)
            pv_json = json.dumps(procs_vinc, ensure_ascii=False)
            old_np = ""
            old_ips = []
            if body.get("id"):
                c.execute("SELECT numero_processo, procedimento, ips_vinculados FROM processos WHERE id=?", (body["id"],))
                ant_p = c.fetchone()
                if ant_p:
                    old_np = (ant_p[0] or "").strip()
                    old_ips = _parse_json_lista(ant_p[2])
                    if ant_p[1]:
                        old_ips = _adicionar_unico(old_ips, _norm_num_ip(ant_p[1]))
                c.execute("""UPDATE processos SET
                    numero_processo=?, tipo=?, procedimento=?, processo_originario=?,
                    processos_vinculados=?, ips_vinculados=?, observacao=?, data_registro=?
                    WHERE id=?""",
                    (np, tipo_p, proc_p or (ips_vinc[0] if ips_vinc else ""), orig_p, pv_json, ips_json, obs_p, dt_p, body["id"]))
                if old_np and np and old_np != np:
                    c.execute("UPDATE inqueritos SET numero_processo=? WHERE numero_processo=?", (np, old_np))
                    c.execute("UPDATE processos SET processo_originario=? WHERE processo_originario=?", (np, old_np))
                    c.execute("SELECT id, processos_vinculados FROM processos")
                    for pid_o, pv_o in c.fetchall():
                        l_o = _parse_json_lista(pv_o)
                        if old_np in l_o:
                            l_o = [np if x == old_np else x for x in l_o]
                            c.execute("UPDATE processos SET processos_vinculados=? WHERE id=?", (json.dumps(l_o, ensure_ascii=False), pid_o))
            else:
                c.execute("SELECT id, procedimento, ips_vinculados FROM processos WHERE numero_processo = ?", (np,))
                ex = c.fetchone()
                if ex:
                    old_ips = _parse_json_lista(ex[2])
                    if ex[1]:
                        old_ips = _adicionar_unico(old_ips, _norm_num_ip(ex[1]))
                    c.execute("""UPDATE processos SET
                        tipo=?, procedimento=?, processo_originario=?,
                        processos_vinculados=?, ips_vinculados=?, observacao=?, data_registro=?
                        WHERE id=?""",
                        (tipo_p, proc_p or (ips_vinc[0] if ips_vinc else ""), orig_p, pv_json, ips_json, obs_p, dt_p, ex[0]))
                else:
                    c.execute("""INSERT INTO processos
                        (numero_processo, tipo, procedimento, processo_originario, processos_vinculados, ips_vinculados, observacao, data_registro)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (np, tipo_p, proc_p or (ips_vinc[0] if ips_vinc else ""), orig_p, pv_json, ips_json, obs_p, dt_p))
            novos_ips_low = set(_norm_num_ip(x).lower() for x in ips_vinc)
            for old_ip_item in old_ips:
                o_norm = _norm_num_ip(old_ip_item)
                if o_norm and o_norm.lower() not in novos_ips_low:
                    r_ip_rem = _buscar_ip_row(c, o_norm)
                    if r_ip_rem and (r_ip_rem[2] or "").strip() in (np, old_np):
                        c.execute("UPDATE inqueritos SET numero_processo='' WHERE id=?", (r_ip_rem[0],))
            for ip_v in ips_vinc:
                _sincronizar_vinculo_ip_inicial(c, ip_v, np)
            _sincronizar_vinculos_reciprocos_processo(c, np, procs_vinc + ([orig_p] if orig_p else []))

        elif rota == "/api/processo/lote":
            itens = body.get("itens") or []
            inseridos = 0
            atualizados = 0
            for it in itens:
                np = (it.get("numero_processo") or "").strip()
                if not np:
                    continue
                tipo_p = (it.get("tipo") or "Processo do IP").strip()
                proc_p = (it.get("procedimento") or "").strip()
                orig_p = (it.get("processo_originario") or "").strip()
                obs_p = (it.get("observacao") or "").strip()
                ips_vinc = _parse_json_lista(it.get("ips_vinculados"))
                if proc_p:
                    ips_vinc = _adicionar_unico(ips_vinc, _norm_num_ip(proc_p))
                procs_vinc = _parse_json_lista(it.get("processos_vinculados"))
                c.execute("SELECT id FROM processos WHERE numero_processo = ?", (np,))
                ja = c.fetchone()
                _garantir_processo_vinculado(c, np, tipo_p, proc_p or (ips_vinc[0] if ips_vinc else ""), orig_p, procs_vinc, obs_p)
                for ip_v in ips_vinc:
                    _garantir_processo_vinculado(c, np, tipo_p, ip_v, orig_p, procs_vinc, obs_p)
                    _sincronizar_vinculo_ip_inicial(c, ip_v, np)
                _sincronizar_vinculos_reciprocos_processo(c, np, procs_vinc + ([orig_p] if orig_p else []))
                if ja:
                    atualizados += 1
                else:
                    inseridos += 1
            conn.commit()
            conn.close()
            self.responder_json({"status": "ok", "inseridos": inseridos, "atualizados": atualizados})
            return

        elif rota == "/api/ip/vincular-ocorrencias":
            ip_id = body.get("ip_id")
            num_ip = _norm_num_ip(body.get("numero_ip") or "")
            ocorr_norm = _normalizar_ocorrencias_lista(body.get("ocorrencias"))
            ocorr_json = json.dumps(ocorr_norm, ensure_ascii=False)
            if ip_id:
                c.execute("UPDATE inqueritos SET ocorrencias=? WHERE id=?", (ocorr_json, ip_id))
            elif num_ip:
                r_ip = _buscar_ip_row(c, num_ip)
                if r_ip:
                    c.execute("UPDATE inqueritos SET ocorrencias=? WHERE id=?", (ocorr_json, r_ip[0]))
            conn.commit()
            conn.close()
            self.responder_json({"status": "ok", "ocorrencias": ocorr_norm})
            return

        elif rota == "/api/ip/vincular-processos":
            ip_id = body.get("ip_id")
            novo_ip_raw = (body.get("novo_numero_ip") or "").strip()
            num_ip = _norm_num_ip(novo_ip_raw or body.get("numero_ip") or "")
            proc_ini = (body.get("numero_processo_inicial") or "").strip()
            lista_p = body.get("processos") or []
            old_ip_norm = ""
            if ip_id:
                c.execute("SELECT numero_ip FROM inqueritos WHERE id=?", (ip_id,))
                r_ant = c.fetchone()
                old_ip_norm = _norm_num_ip(r_ant[0]) if r_ant else ""
                if novo_ip_raw:
                    c.execute("UPDATE inqueritos SET numero_ip=?, numero_processo=? WHERE id=?", (novo_ip_raw, proc_ini, ip_id))
                else:
                    c.execute("UPDATE inqueritos SET numero_processo=? WHERE id=?", (proc_ini, ip_id))
            elif num_ip:
                r_ip = _buscar_ip_row(c, num_ip)
                if r_ip:
                    old_ip_norm = _norm_num_ip(r_ip[1])
                    c.execute("UPDATE inqueritos SET numero_processo=? WHERE id=?", (proc_ini, r_ip[0]))
            if old_ip_norm and num_ip and old_ip_norm.lower() != num_ip.lower():
                c.execute("SELECT id, procedimento, ips_vinculados FROM processos")
                for pid_r, proc_r, ips_r in c.fetchall():
                    ips_l = _parse_json_lista(ips_r)
                    mudou_p = False
                    novos_ips = []
                    for x in ips_l:
                        if _norm_num_ip(x).lower() == old_ip_norm.lower():
                            novos_ips = _adicionar_unico(novos_ips, num_ip)
                            mudou_p = True
                        else:
                            novos_ips = _adicionar_unico(novos_ips, x)
                    novo_proc_r = num_ip if _norm_num_ip(proc_r).lower() == old_ip_norm.lower() else proc_r
                    if novo_proc_r != proc_r:
                        mudou_p = True
                    if mudou_p:
                        c.execute("UPDATE processos SET procedimento=?, ips_vinculados=? WHERE id=?",
                                  (novo_proc_r, json.dumps(novos_ips, ensure_ascii=False), pid_r))
            if proc_ini and not any((x.get("numero_processo") or "").strip() == proc_ini for x in lista_p):
                lista_p.insert(0, {"numero_processo": proc_ini, "tipo": "Processo do IP"})
            for item in lista_p:
                np = (item.get("numero_processo") or "").strip()
                tp = (item.get("tipo") or "Processo do IP").strip()
                orig = (item.get("processo_originario") or "").strip()
                if np:
                    _garantir_processo_vinculado(c, np, tp, num_ip, orig)
            if body.get("remover_nao_listados") and num_ip:
                ativos_set = set((x.get("numero_processo") or "").strip() for x in lista_p if (x.get("numero_processo") or "").strip())
                c.execute("SELECT id, numero_processo, procedimento, ips_vinculados FROM processos")
                for row in c.fetchall():
                    pid, pnum, pproc, ips_raw = row
                    ips_at = _parse_json_lista(ips_raw)
                    tem_ip = any(_norm_num_ip(x).lower() == num_ip.lower() for x in ips_at) or (_norm_num_ip(pproc).lower() == num_ip.lower())
                    if tem_ip and pnum not in ativos_set:
                        novos_ips = [x for x in ips_at if _norm_num_ip(x).lower() != num_ip.lower()]
                        novo_pproc = pproc if _norm_num_ip(pproc).lower() != num_ip.lower() else (novos_ips[0] if novos_ips else "")
                        c.execute("UPDATE processos SET procedimento=?, ips_vinculados=? WHERE id=?",
                                  (novo_pproc, json.dumps(novos_ips, ensure_ascii=False), pid))

        elif rota == "/api/importar_db":
            conn.close()
            try:
                b64 = body.get("db_base64", "")
                if "," in b64:
                    b64 = b64.split(",", 1)[1]
                raw = base64.b64decode(b64)
                if not raw.startswith(b"SQLite format 3\x00"):
                    self.responder_json({"status": "erro", "mensagem": "O arquivo selecionado não é um banco SQLite (.db) válido."})
                    return
                tmp_path = DB_FILE + f".tmp_{os.getpid()}"
                with open(tmp_path, "wb") as f:
                    f.write(raw)
                chk_conn = sqlite3.connect(tmp_path, timeout=10.0)
                chk_res = chk_conn.execute("PRAGMA quick_check").fetchone()
                chk_conn.close()
                if not chk_res or str(chk_res[0]).lower() != "ok":
                    try: os.remove(tmp_path)
                    except Exception: pass
                    self.responder_json({"status": "erro", "mensagem": "Banco SQLite corrompido ou inválido."})
                    return
                if os.path.exists(DB_FILE):
                    bak_path = DB_FILE + f".bak_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
                    try: shutil.copy2(DB_FILE, bak_path)
                    except Exception: pass
                shutil.copy2(tmp_path, DB_FILE)
                try: os.remove(tmp_path)
                except Exception: pass
                init_db()
                self.responder_json({"status": "ok", "destino": DB_FILE})
            except Exception as e:
                self.responder_json({"status": "erro", "mensagem": str(e)})
            return

        elif rota == "/api/excluir":
            tabela = body.get("tabela", "")
            if tabela in ("inqueritos", "cautelares", "prisoes", "processos"):
                c.execute(f"DELETE FROM {tabela} WHERE id=?", (body["id"],))

        elif rota == "/api/logo":
            c.execute("INSERT OR REPLACE INTO config (chave, valor) VALUES ('logo', ?)", (body.get("logo", ""),))

        conn.commit()
        conn.close()
        self.responder_json({"status": "ok"})

    def responder_json(self, dados, status_code=200):
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps(dados).encode("utf-8"))


init_db()
socketserver.ThreadingTCPServer.allow_reuse_address = True
class ReusableThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True

with ReusableThreadingTCPServer(("0.0.0.0", PORTA), Handler) as httpd:
    httpd.serve_forever()
