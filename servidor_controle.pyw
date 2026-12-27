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

def _extrair_texto_pdf_bytes(raw_bytes):
    if not raw_bytes:
        return ""
    partes = []
    cmap = {}
    streams_dec = []
    latin = raw_bytes.decode("latin1", errors="ignore")
    for m in re.finditer(r"stream[ \t]*(?:\r\n|\n|\r)([\s\S]*?)(?:\r\n|\n|\r)?endstream", latin):
        stream_bytes = m.group(1).encode("latin1", errors="ignore")
        dec = ""
        for cand in (stream_bytes, stream_bytes[:-1] if len(stream_bytes) > 2 else stream_bytes):
            for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS, 47):
                try:
                    dec = zlib.decompress(cand, wbits).decode("latin1", errors="ignore")
                    break
                except Exception:
                    dec = ""
            if dec:
                break
        if not dec:
            dec = m.group(1)
        if "beginbfchar" in dec or "beginbfrange" in dec:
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
                    if fim >= ini and (fim - ini) <= 512:
                        for c in range(ini, fim + 1):
                            cmap[format(c, f"0{pad_len}X")] = chr(dst)
                            dst += 1
        else:
            streams_dec.append(dec)

    for dec in streams_dec:
        dec_norm = re.sub(r"\b(Td|TD|T\*|Tm)\b", " \n ", dec)
        for linha in dec_norm.splitlines():
            pedacos_linha = []
            for tok in re.finditer(r"\(([^()\\]*(?:\\.[^()\\]*)*)\)|<([0-9A-Fa-f\s]{2,})>", linha):
                if tok.group(1) is not None:
                    s = tok.group(1)
                    s = re.sub(r"\\([0-7]{1,3})", lambda mm: chr(int(mm.group(1), 8)), s)
                    s = re.sub(r"\\([()\\])", r"\1", s)
                    s = s.replace("\\n", " ").replace("\\r", " ").replace("\\t", " ")
                    pedacos_linha.append(s)
                elif tok.group(2) is not None:
                    hx = re.sub(r"\s+", "", tok.group(2)).upper()
                    if len(hx) >= 2 and len(hx) % 2 == 0:
                        try:
                            if cmap:
                                mapped = ""
                                hits = 0
                                step = 4 if (len(hx) % 4 == 0 and hx[:2] not in cmap) else 2
                                for k in range(0, len(hx) - step + 1, step):
                                    g = hx[k:k+step]
                                    if g in cmap:
                                        mapped += cmap[g]
                                        hits += 1
                                if hits > 0:
                                    pedacos_linha.append(mapped)
                                    continue
                            b = bytes.fromhex(hx)
                            if len(b) >= 2 and b[0] == 254 and b[1] == 255:
                                pedacos_linha.append(b[2:].decode("utf-16-be", errors="ignore"))
                            else:
                                pedacos_linha.append(b.decode("latin1", errors="ignore"))
                        except Exception:
                            pass
            txt_ln = "".join(pedacos_linha).strip()
            if txt_ln:
                partes.append(txt_ln)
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
        responsavel TEXT DEFAULT ''
    )""")
    c.execute("PRAGMA table_info(inqueritos)")
    cols_ip = [r[1] for r in c.fetchall()]
    if "responsavel" not in cols_ip:
        c.execute("ALTER TABLE inqueritos ADD COLUMN responsavel TEXT DEFAULT ''")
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
            c.execute("SELECT valor FROM config WHERE chave='logo'")
            row_logo = c.fetchone()
            logo = row_logo["valor"] if row_logo else ""
            conn.close()
            self.responder_json({
                "inqueritos": ips,
                "cautelares": cauts,
                "prisoes": pris,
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
            if body.get("id"):
                c.execute("""UPDATE inqueritos SET
                    numero_ip=?, data_instauracao=?, indiciado=?, natureza=?,
                    enquadramento_prazo=?, data_inicio=?, data_prazo=?, status=?, responsavel=?
                    WHERE id=?""",
                    (body.get("numero_ip", ""), body.get("data_instauracao", ""),
                     body.get("indiciado", ""), body.get("natureza", ""),
                     body.get("enquadramento_prazo", ""), body.get("data_inicio", ""),
                     body.get("data_prazo", ""), body.get("status", "Em Andamento"),
                     (body.get("responsavel") or "").strip(),
                     body["id"]))
            else:
                c.execute("""INSERT INTO inqueritos
                    (numero_ip, data_instauracao, indiciado, natureza, enquadramento_prazo, data_inicio, data_prazo, status, responsavel)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (body.get("numero_ip", ""), body.get("data_instauracao", ""),
                     body.get("indiciado", ""), body.get("natureza", ""),
                     body.get("enquadramento_prazo", ""), body.get("data_inicio", ""),
                     body.get("data_prazo", ""), body.get("status", "Em Andamento"),
                     (body.get("responsavel") or "").strip()))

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
            if body.get("id"):
                c.execute("""UPDATE cautelares SET
                    data_registro=?, data_peticao=?, procedimento=?, numero_processo=?,
                    tipo=?, status=?, observacao=?
                    WHERE id=?""",
                    (body.get("data_registro", ""), body.get("data_peticao", ""),
                     body.get("procedimento", ""), body.get("numero_processo", ""),
                     body.get("tipo", ""), body.get("status", ""),
                     body.get("observacao", ""), body["id"]))
            else:
                c.execute("""INSERT INTO cautelares
                    (data_registro, data_peticao, procedimento, numero_processo, tipo, status, observacao)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (body.get("data_registro", ""), body.get("data_peticao", ""),
                     body.get("procedimento", ""), body.get("numero_processo", ""),
                     body.get("tipo", ""), body.get("status", ""),
                     body.get("observacao", "")))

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
            inseridos = 0
            for it in itens:
                num = (it.get("numero_ip") or "").strip()
                if not num:
                    continue
                c.execute("SELECT id FROM inqueritos WHERE numero_ip = ?", (num,))
                if c.fetchone():
                    continue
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

        elif rota == "/api/excluir":
            tabela = body.get("tabela", "")
            if tabela in ("inqueritos", "cautelares", "prisoes"):
                c.execute(f"DELETE FROM {tabela} WHERE id=?", (body["id"],))

        elif rota == "/api/logo":
            c.execute("INSERT OR REPLACE INTO config (chave, valor) VALUES ('logo', ?)", (body.get("logo", ""),))

        conn.commit()
        conn.close()
        self.responder_json({"status": "ok"})

    def responder_json(self, dados):
        self.send_response(200)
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
