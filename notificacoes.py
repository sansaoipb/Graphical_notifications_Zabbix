#!/usr/bin/python3
# -*- coding: utf-8 -*-

# Envio de gráfico por WhatsApp, Telegram, Email e Teams através do ZABBIX
# (Send zabbix alerts graph WhatsApp, Telegram, Mail and Teams)
#
# Copyright (C) <2016>
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#
# Contacts:
# Eracydes Carvalho (Sansão Simonton) - Monitoring Specialist - Telegram: @sansaoipb
# Thiago Paz - NOC Analyst - thiagopaz1986@gmail.com
#
# Tipo de mídia "Script" no Zabbix (7.x), parâmetros:
#   {ALERT.SENDTO}
#   {ALERT.SUBJECT}
#   {ALERT.MESSAGE}   ->  {TRIGGER.ID}#{EVENT.ID}#<cor>#<período em segundos>#<mensagem>
#   (opcional) --nograph

import io
import os
import re
import sys
import json
import time
import html
import smtplib
import logging
import threading
import configparser
import email.utils
from functools import lru_cache
from logging.handlers import RotatingFileHandler
from concurrent.futures import ThreadPoolExecutor
from base64 import b64encode, b64decode
from urllib.parse import quote, unquote, urlencode, urlparse
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage

if len(sys.argv) < 4 or "--send" in sys.argv:
    dest0 = sys.argv[sys.argv.index("--send") + 1] if "--send" in sys.argv[:-1] else "<destino>"
    print(f"\nEste script é pra ser executado pelo ZABBIX e não manualmente.\nPara realização de teste use o script:\n\n"
          f"sudo -u zabbix ./notificacoes-teste.py --send {dest0}\n")
    sys.exit()

import urllib3
import requests

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_DIR = os.path.dirname(os.path.abspath(sys.argv[0]))
path = os.path.join(BASE_DIR, "{0}")
CONFIG_FILE = path.format('configScripts.properties')

HTTP_TIMEOUT = 30
GRAPH_TYPES = ("0", "3")  # float / unsigned
YES_VALUES = {"sim", "s", "yes", "y", "true", "1"}
NO_VALUES = {"", "no", "nao", "não", "n", "false", "0"}

WHATSAPP_RE = re.compile(r"^(\d+(-)?\d+(@g\.us)?|\d{12,25})$")
EMAIL_RE = re.compile(r"^.*@[a-z0-9-]+\.[a-z]+(\.[a-z].*)?$")

triggerData = None  # trigger.get completo (usado pelo card do Teams)
urlGraph = ""

########################################################################################################################
# CONFIGURAÇÃO (configScripts.properties) - lido uma única vez por execução
########################################################################################################################

_UNSET = object()


class PropertiesReaderX:
    config = None
    _cache = {}

    def __init__(self, pathToProperties):
        cfg = PropertiesReaderX._cache.get(pathToProperties)
        if cfg is None:
            cfg = configparser.RawConfigParser()
            cfg.read(pathToProperties)
            PropertiesReaderX._cache[pathToProperties] = cfg
        PropertiesReaderX.config = cfg
        self.config = cfg

    def getValue(self, section, key, fallback=_UNSET):
        if fallback is _UNSET:
            return self.config.get(section, key)
        return self.config.get(section, key, fallback=fallback)

    @classmethod
    def reload(cls, pathToProperties):
        cls._cache.pop(pathToProperties, None)
        return cls(pathToProperties)


def is_yes(value):
    return str(value).strip().lower() in YES_VALUES


########################################################################################################################
# LOG - handler criado uma única vez (antes: relia um JSON e chamava dictConfig a cada linha de log)
########################################################################################################################

class Log:
    _loggers = {}
    _lock = threading.Lock()
    _levels = {"INFO": logging.INFO, "WARNING": logging.WARNING, "ERROR": logging.ERROR, "CRITICAL": logging.CRITICAL}

    @staticmethod
    def writelog(entry, pathfile, log_level):
        try:
            Log.log(entry, pathfile, log_level)
        except Exception:
            pass

    @staticmethod
    def log(entry, pathfile, log_level):
        logger = Log._loggers.get(pathfile)
        if logger is None:
            with Log._lock:
                logger = Log._loggers.get(pathfile)
                if logger is None:
                    handler = RotatingFileHandler(pathfile, maxBytes=5242880, backupCount=5, encoding="utf8")
                    handler.setFormatter(logging.Formatter("[%(asctime)s][%(levelname)s] - %(message)s"))
                    logger = logging.getLogger(f"notificacoes.{pathfile}")
                    logger.setLevel(logging.INFO)
                    logger.propagate = False
                    logger.addHandler(handler)
                    Log._loggers[pathfile] = logger
        logger.log(Log._levels.get(str(log_level).upper(), logging.INFO), str(entry))


log = Log


########################################################################################################################
# CRIPTOGRAFIA
########################################################################################################################

def decrypt(key, source, decode=True):
    from Crypto.Cipher import AES
    from Crypto.Hash import SHA256
    if decode:
        source = b64decode(source.encode("ISO-8859-1"))
    key = SHA256.new(key.encode("ISO-8859-1")).digest()  # SHA-256 sobre a chave -> chave AES de tamanho correto
    IV = source[:AES.block_size]
    decryptor = AES.new(key, AES.MODE_CBC, IV)
    data = decryptor.decrypt(source[AES.block_size:])
    padding = data[-1]
    if data[-padding:] != bytes([padding]) * padding:
        raise ValueError("Invalid padding...")
    return data[:-padding].decode("ISO-8859-1")


def decrypt_value(key, value):
    """Valor criptografado -> texto; valor em texto puro (ou chave ausente) -> o próprio valor."""
    if not key or not value:
        return value
    try:
        return decrypt(key, value)
    except Exception:
        return value


########################################################################################################################
# ZABBIX API - sessão HTTP reutilizada (keep-alive), versão consultada uma única vez
########################################################################################################################

_api_session = requests.Session()
_api_session.verify = False
_api_lock = threading.Lock()


def zbx_api(method, params, token=None, req_id=1):
    payload = {"jsonrpc": "2.0", "method": method, "params": params, "id": req_id}
    headers = {"Content-Type": "application/json"}
    if token:
        if zbx_version() >= (6, 4):
            headers["Authorization"] = f"Bearer {token}"
        else:
            payload["auth"] = token
    with _api_lock:
        response = _api_session.post(f"{zbx_server}/api_jsonrpc.php", json=payload, headers=headers,
                                     timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    return response.json()


@lru_cache(maxsize=None)
def version_api():
    resultado = zbx_api("apiinfo.version", [], req_id=5)
    return resultado.get("result", resultado)


def zbx_version():
    """'7.4.2' -> (7, 4)"""
    return tuple(int(x) for x in str(version_api()).split(".")[:2])


def zbx_frontend_login():
    """Sessão do frontend (necessária para o chart3.php)."""
    s = requests.Session()
    s.verify = False
    s.post(f"{zbx_server}/index.php", data={"name": zbx_user, "password": zbx_pass, "enter": "Sign in"},
           timeout=HTTP_TIMEOUT, allow_redirects=False)
    return s


def zbx_frontend_logout(s):
    """Encerra a sessão do frontend pela API (sessionid do cookie zbx_session), evitando acúmulo na tabela sessions."""
    try:
        raw = s.cookies.get("zbx_session")
        if raw:
            sessionid = json.loads(b64decode(unquote(raw)))["sessionid"]
            zbx_api("user.logout", [], sessionid, 4)
    except Exception:
        pass
    finally:
        s.close()


########################################################################################################################
# GRÁFICO
########################################################################################################################

GRAPH_COLORS = {
    'FF0000': ['FF0000', 'C71585', 'FFA500', 'FF1493', 'FFC0CB', 'CD5C5C', '8B0000', 'FFD700', '800080', 'DA70D6',
               'FA8072', 'FF69B4', 'DB7093', 'FFB6C1', 'FF00FF', 'EE82EE', 'FF6347', 'F08080', 'B22222', 'DC143C'],
    '00C800': ['008000', '00FF00', '6B8E23', '0000FF', '00FFFF', '4169E1', '7FFFD4', '32CD32', '708090', '00FF7F',
               '66CDAA', '40E0D0', '008B8B', '00BFFF', '4682B4', 'B0C4DE', '2E8B57', '9ACD32', '98FB98', '90EE90'],
}


def graph_period(period):
    """3600 -> ('now-1h', '1h') | 5400 -> ('now-1h-30m', '1h 30m')"""
    d, r = divmod(int(period), 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    parts = [f"{v}{u}" for v, u in ((d, "d"), (h, "h"), (m, "m")) if v] or ["1m"]
    return "now-" + "-".join(parts), " ".join(parts)


def build_graph_url(triggerName, hostName, listaItemIds, period, color):
    time_from, label = graph_period(period)
    palette = GRAPH_COLORS.get(str(color).upper(), GRAPH_COLORS['00C800'])
    query = [("name", f"{hostName}: {triggerName} ({label})"), ("from", time_from), ("to", "now"),
             ("width", width), ("height", height)]
    for i, itemid in enumerate(listaItemIds):
        query += [(f"items[{i}][itemid]", itemid), (f"items[{i}][drawtype]", 5),
                  (f"items[{i}][color]", palette[i % len(palette)])]
    return f"{zbx_server}/chart3.php?{urlencode(query)}"


def fetch_graph(url):
    """Faz login no frontend, baixa o PNG e encerra a sessão. Retorna o response ou None."""
    s = zbx_frontend_login()
    try:
        response = s.get(url, timeout=HTTP_TIMEOUT)
        if not response.headers.get("Content-Type", "").startswith("image"):
            raise RuntimeError("o frontend não retornou imagem (verifique usuário/senha e permissão no host)")
        return response
    finally:
        zbx_frontend_logout(s)


########################################################################################################################
# PROXY (Telegram)
########################################################################################################################

def getProxy(key=None):
    campos = {"hostname": "proxy.hostname", "port": "proxy.port",
              "username": "proxy.username", "password": "proxy.password"}
    Proxy = {}
    for nome, chave in campos.items():
        valor = decrypt_value(key, props.getValue('PathSectionProxy', chave, fallback="no"))
        if str(valor).strip().lower() in NO_VALUES:
            continue
        Proxy[nome] = int(valor) if nome == "port" else valor

    if "hostname" not in Proxy:
        return None

    Proxy["scheme"] = props.getValue('PathSectionProxy', 'proxy.scheme', fallback="socks5")  # exigido pelo Pyrogram 2
    return Proxy


########################################################################################################################
# TELEGRAM - resolução do destino
########################################################################################################################

def parse_telegram_dest(dest):
    """Retorna (destino, tópico, é_username). Aceita: -100123_45 / -100123 45 (tópico), user#x, chat#x, @user, "nome"."""
    dest = str(dest).strip().lower()
    m = re.fullmatch(r"(-\d+)[_ ](\d+)", dest)
    if m:
        return m.group(1), int(m.group(2)), False
    if re.match(r"(user|chat)#", dest):
        return dest.split("#", 1)[1], None, False
    if dest[:1] in ("\"", "'"):
        return dest.strip("\"'"), None, False
    if dest.startswith("@"):
        return dest[1:], None, True
    return dest, None, False


def _chat_name(chat):
    title = getattr(chat, "title", None)
    if title:
        return title
    nome = getattr(chat, "first_name", None) or ""
    last = getattr(chat, "last_name", None)
    if last:
        nome = f"{nome} {last}"
    return nome.strip() or str(getattr(chat, "id", ""))


def resolve_telegram_chat(app, dest, is_username=False):
    """
    Retorna (chat_id, nome). Ordem: id/@username direto (1 chamada) -> contatos -> diálogos -> get_chat.
    Id e username comparados por igualdade (evita enviar para o chat errado); nome por "contém".
    """
    numeric = re.fullmatch(r"-?\d+", dest) is not None
    if numeric or is_username:
        try:
            chat = app.get_chat(int(dest) if numeric else dest)
            return chat.id, _chat_name(chat)
        except Exception:
            pass

    for getter in (app.get_contacts, app.get_dialogs):
        try:
            for obj in getter():
                chat = getattr(obj, "chat", obj)
                nome = _chat_name(chat)
                username = (getattr(chat, "username", None) or "").lower()
                if dest == str(chat.id) or (username and username == dest) or (not numeric and dest in nome.lower()):
                    return chat.id, nome
        except Exception:
            continue  # ex.: BOT_METHOD_INVALID para bots

    if not (numeric or is_username):
        try:
            chat = app.get_chat(dest)
            return chat.id, _chat_name(chat)
        except Exception as e:
            log.writelog(f"Telegram: destino '{dest}' não encontrado ({e})", arqLog, "ERROR")
    return None, None


def telegram_send(app, chat_id, text, topic=None, graph=None, file_name="grafico.png"):
    """Envia texto ou foto. Legenda de foto tem limite de 1024 caracteres: acima disso envia foto + texto."""
    if graph is None:
        app.send_message(chat_id, text, reply_to_message_id=topic)
        return
    photo = io.BytesIO(graph.content)
    photo.name = file_name
    if len(text) <= 1024:
        app.send_photo(chat_id, photo, caption=text, reply_to_message_id=topic)
    else:
        app.send_photo(chat_id, photo, reply_to_message_id=topic)
        app.send_message(chat_id, text, reply_to_message_id=topic)


########################################################################################################################
# WHATSAPP
########################################################################################################################

_wa_cache = {}


def get_WhatsApp(headers, url):
    """GET na API open source (all-groups / all-contacts), com cache durante a execução."""
    if url in _wa_cache:
        return _wa_cache[url]
    try:
        response = requests.get(url, headers=headers, timeout=HTTP_TIMEOUT)
        response.raise_for_status()
        buscas = response.json()['response']
    except Exception:
        buscas = None
    _wa_cache[url] = buscas
    return buscas


def response_error(result, *keys):
    """Extrai a mensagem de erro do JSON de resposta sem quebrar se o formato for diferente."""
    try:
        data = result.json()
        for k in keys:
            data = data[k]
        return str(data)
    except Exception:
        return f"HTTP {result.status_code}: {result.text[:300]}"


def smtp_error_text(e):
    err = getattr(e, "smtp_error", None)
    if isinstance(err, bytes):
        return err.decode("utf-8", "replace").split(". ")[0]
    return str(e)

props = PropertiesReaderX(CONFIG_FILE)

# Zabbix settings | Dados do Zabbix ####################################################################################
zbx_server = props.getValue('PathSection', 'url').rstrip("/")
zbx_user = props.getValue('PathSection', 'user')
zbx_pass = props.getValue('PathSection', 'pass')

# Graph settings | Configuracao do Grafico #############################################################################
height = props.getValue('PathSection', 'height')  # Graph height | Altura
width = props.getValue('PathSection', 'width')  # Graph width  | Largura

# Ack message | Ack da Mensagem ########################################################################################
Ack = props.getValue('PathSection', 'ack')

# Salutation | Saudação ################################################################################################
if is_yes(props.getValue('PathSection', 'salutation')):
    hora = time.localtime().tm_hour
    salutation = 'Bom dia' if hora < 12 else 'Boa noite' if hora >= 18 else 'Boa tarde'
else:
    salutation = ""

# Diretórios
# Log path | Diretório do log
projeto = os.path.splitext(os.path.basename(sys.argv[0]))[0]
logName = f'{projeto}.log'
pathLogs = props.getValue('PathSection', 'path.logs')

if "default" == pathLogs.lower():
    pathLogs = path.format("log")

arqLog = os.path.join(pathLogs, logName)
os.makedirs(pathLogs, exist_ok=True)

arqJson = ".env.json"
fileX = os.path.join(pathLogs, arqJson)

########################################################################################################################
# MS TEAMS (Workflow / Power Automate) - ADAPTIVE CARD
# Mesma estrutura de envio do tipo de mídia webhook "MS Teams Workflow (Meu)":
#   {"type": "message", "attachments": [{"contentType": ..., "contentUrl": None, "content": AdaptiveCard 1.4}],
#    "mention_emails": [...]}
#
# Configuração opcional no configScripts.properties, seção [PathSectionTeams]:
#   card.mode    = auto | hybrid | custom     (padrão: auto)
#   footer.teams = texto do rodapé | none     (padrão: SRE Observability)
#
# Diretivas aceitas na mensagem (uma por linha, não aparecem em nenhum canal):
#   #mode: / #title: / #style: / #show: / #hide: / #mentions: / #footer:
#   Qualquer outro "#parametro: valor" sobrescreve o dado coletado da API, ex.:
#   #event_value: {EVENT.VALUE}
#   #event_update_status: {EVENT.UPDATE.STATUS}
########################################################################################################################

TEAMS_URL_RE = re.compile(r"webhook\.office\.com|\.logic\.azure\.com|powerplatform\.com|/workflows/", re.I)
TEAMS_MAX_PAYLOAD = 28 * 1024  # limite de tamanho de mensagem do Teams

TEAMS_SEVERITY_MAP = {
    "5":  {"color": "Attention", "container": "attention", "icon": "🔥"},  # Disaster
    "4":  {"color": "Attention", "container": "attention", "icon": "🔴"},  # High
    "3":  {"color": "Warning",   "container": "warning",   "icon": "🟠"},  # Average
    "2":  {"color": "Warning",   "container": "warning",   "icon": "🟡"},  # Warning
    "1":  {"color": "Accent",    "container": "accent",    "icon": "🔵"},  # Information
    "0":  {"color": "Default",   "container": "default",   "icon": "⚪"},  # Not classified
    "-1": {"color": "Good",      "container": "good",      "icon": "🟢"},  # Resolved
}
TEAMS_DEFAULT_SEVERITY = {"color": "Default", "container": "default", "icon": "⚪"}
TEAMS_SEVERITY_NAMES = {"0": "Not classified", "1": "Information", "2": "Warning",
                        "3": "Average", "4": "High", "5": "Disaster"}

TEAMS_STATUS_RESOLVED = {"title": "Resolvido",   "color": "Good",   "container": "good"}
TEAMS_STATUS_UPDATE = {"title": "Atualização", "color": "Accent", "container": "accent"}
TEAMS_STATUS_PROBLEM = {"title": "Problema"}

TEAMS_STYLE_MAP = TEAMS_SEVERITY_MAP  # #style: {EVENT.NSEVERITY} | -1

TEAMS_VALID_MODES = ("auto", "hybrid", "custom")
TEAMS_MODE_SECTIONS = {
    "auto":   {"status": True, "project": True, "salutation": True, "facts": True, "custom": False, "graph": True,
               "description": True, "actions": True, "mentions": True, "footer": True},
    "hybrid": {"status": True, "project": True, "salutation": True, "facts": True, "custom": True, "graph": True,
               "description": True, "actions": True, "mentions": True, "footer": True},
    "custom": {"status": True, "project": True, "salutation": True, "facts": False, "custom": True, "graph": True,
               "description": False, "actions": True, "mentions": True, "footer": True},
}

TEAMS_GRAPHABLE_TYPES = ("0", "3")
TEAMS_DEFAULT_FOOTER = "SRE Observability"
TEAMS_MAX_FACT_KEY = 40
TEAMS_MENTIONS_PLACEHOLDER = "@@MENTIONS@@"

TEAMS_DIRECTIVE_RE = re.compile(r"#([a-z_]+)\s*:\s*(.*)", re.I)
TEAMS_CARD_DIRECTIVES = {"mode", "title", "style", "show", "hide", "mentions", "footer"}

HTML_TO_MD = (
    (re.compile(r"<br\s*/?>", re.I), "\n"),
    (re.compile(r"</?b>", re.I), "**"),
    (re.compile(r"</?i>", re.I), "_"),
    (re.compile(r"</?u>", re.I), ""),
)


def html_to_markdown(text):
    text = str(text or "")
    for regex, new in HTML_TO_MD:
        text = regex.sub(new, text)
    return text


def strip_directives(text):
    """Remove as linhas de diretiva (#chave: valor) para os demais canais."""
    if not text or "#" not in text:
        return text
    return "\n".join(line for line in str(text).split("\n") if not TEAMS_DIRECTIVE_RE.fullmatch(line.strip()))


def fmt_age(seconds):
    seconds = int(max(seconds, 0))
    d, r = divmod(seconds, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    parts = [f"{v}{u}" for v, u in ((d, "d"), (h, "h"), (m, "m")) if v]
    if not d and (s or not parts):
        parts.append(f"{s}s")
    return " ".join(parts)


def is_macro_or_empty(val):
    if val is None:
        return True
    s = str(val)
    return s.strip() == "" or s.startswith("{") or s == "*UNKNOWN*"


def is_present(val):
    return not is_macro_or_empty(val)


def is_blank_or_unresolved(val):
    if not val:
        return True
    t = str(val).strip()
    return t == "" or t == "*UNKNOWN*" or re.fullmatch(r"\{\$?[A-Z][A-Z0-9_.]*\}", t) is not None


def trim_trailing_slash(url):
    return re.sub(r"/+$", "", url or "")


def is_http_url(url):
    return bool(url) and str(url).startswith("http")


def split_list(val):
    if not val:
        return []
    return [p for p in re.split(r"[,;\s]+", str(val).lower()) if p]


def format_date_time(date, time_):
    """'YYYY.MM.DD' + 'HH:MM:SS' -> 'DD/MM/YYYY HH:MM:SS'"""
    if not date or "." not in date:
        return ""
    formatted = "/".join(reversed(date.split(".")))
    return f"{formatted} {time_}" if time_ else formatted


def extract_emails(raw):
    if not raw or not str(raw).strip():
        return []
    emails = []
    for entry in str(raw).split(","):
        entry = entry.strip()
        m = re.search(r"<([^>]+@[^>]+)>", entry)
        if m:
            emails.append(m.group(1).strip())
        elif re.fullmatch(r"[^@]+@[^@]+\.[^@]+", entry):
            emails.append(entry)
    return emails


def text_block(text, **extra):
    tb = {"type": "TextBlock", "text": text, "wrap": True, "size": "Small", "spacing": "Small"}
    tb.update(extra)
    return tb


def build_action(title, url, style=None):
    a = {"type": "Action.OpenUrl", "title": title, "url": url}
    if style:
        a["style"] = style
    return a


def try_parse_card_json(raw):
    t = (raw or "").strip()
    if not t.startswith("{"):
        return None
    try:
        obj = json.loads(t)
    except ValueError:
        return None
    if isinstance(obj, dict) and obj.get("type") == "message" and obj.get("attachments"):
        return {"payload": obj}
    if isinstance(obj, dict) and (obj.get("type") == "AdaptiveCard" or isinstance(obj.get("body"), list)):
        obj["type"] = "AdaptiveCard"
        obj.setdefault("version", "1.4")
        obj.setdefault("$schema", "http://adaptivecards.io/schemas/adaptive-card.json")
        return {"card": obj}
    return None


def parse_custom_message(raw):
    result = {"directives": {}, "lines": []}
    if not raw:
        return result
    for line in re.split(r"\r?\n", str(raw)):
        d = TEAMS_DIRECTIVE_RE.fullmatch(line.strip())
        if d:
            result["directives"][d.group(1).lower()] = d.group(2).strip()
        else:
            result["lines"].append(line)
    lines = result["lines"]
    while lines and lines[0].strip() == "":
        lines.pop(0)
    while lines and lines[-1].strip() == "":
        lines.pop()
    return result


def build_custom_content(lines):
    """
    Chave: Valor -> FactSet | Chave: -> título | ## Título | - item | --- | [Texto](https://...) -> botão
    """
    blocks, buttons, facts = [], [], []
    state = {"sep": False}

    def push(block):
        if state["sep"]:
            block["separator"] = True
            block["spacing"] = "Medium"
            state["sep"] = False
        blocks.append(block)

    def flush_facts():
        nonlocal facts
        if facts:
            push({"type": "FactSet", "spacing": "Small", "facts": facts})
            facts = []

    for line in lines:
        raw = line.lstrip()
        t = raw.rstrip()

        if t == "":
            flush_facts()
            continue

        if re.fullmatch(r"-{3,}", t):
            flush_facts()
            state["sep"] = True
            continue

        h = re.fullmatch(r"#{2,3}\s+(.+)", t)
        if h:
            flush_facts()
            push(text_block(f"**{h.group(1)}**", weight="Bolder", spacing="Medium"))
            continue

        b = re.fullmatch(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", t)
        if b:
            flush_facts()
            buttons.append(build_action(b.group(1), b.group(2)))
            continue

        if t.startswith("- ") or t.startswith("* "):
            flush_facts()
            push(text_block("• " + t[2:], spacing="None"))
            continue

        f = re.fullmatch(r"([^:\[\]#]{1,40}?):(\s+([\s\S]*))?", raw)
        if f and len(f.group(1).strip()) <= TEAMS_MAX_FACT_KEY:
            key = f.group(1).strip()
            if f.group(2) is None:
                flush_facts()
                push(text_block(f"**{key}**", weight="Bolder", spacing="Medium"))
            else:
                val = (f.group(3) or "").strip()
                if is_present(val):
                    facts.append({"title": key, "value": val})
            continue

        flush_facts()
        push(text_block(t))

    flush_facts()
    return {"blocks": blocks, "buttons": buttons}


def build_teams_payload(params):
    """Port do JS do tipo de mídia webhook. params usa os mesmos nomes de parâmetros do tipo de mídia."""
    p = {k: ("" if v is None else str(v)) for k, v in (params or {}).items()}
    g = p.get

    alert_subject = "" if is_blank_or_unresolved(g("alert_subject")) else g("alert_subject").strip()
    alert_message = "" if is_blank_or_unresolved(g("alert_message")) else g("alert_message")

    json_card = try_parse_card_json(alert_message)
    custom = {"directives": {}, "lines": []} if json_card else parse_custom_message(alert_message)
    d = custom["directives"]
    has_custom_content = len(custom["lines"]) > 0

    # ---------- modo e seções ----------
    mode = str(d.get("mode") or g("card_mode") or "auto").lower().strip()
    if mode not in TEAMS_VALID_MODES:
        mode = "auto"
    if mode == "auto" and has_custom_content and is_present(g("event_source")) and g("event_source") != "0":
        mode = "custom"

    sections = dict(TEAMS_MODE_SECTIONS[mode])
    for s in split_list(d.get("show")):
        sections[s] = True
    for s in split_list(d.get("hide")):
        sections[s] = False

    # ---------- status e severidade ----------
    is_update = g("event_update_status") == "1"
    is_resolved = g("event_value") == "0" and not is_update
    sev_style = TEAMS_SEVERITY_MAP.get(g("event_nseverity") or "", TEAMS_DEFAULT_SEVERITY)

    if is_resolved:
        status = TEAMS_STATUS_RESOLVED
        status_title, status_color, container_style = status["title"], status["color"], status["container"]
    elif is_update:
        status = TEAMS_STATUS_UPDATE
        status_title, status_color, container_style = status["title"], status["color"], status["container"]
    else:
        status_title, status_color, container_style = TEAMS_STATUS_PROBLEM["title"], sev_style["color"], sev_style["container"]

    if d.get("title"):
        status_title = d["title"]
    elif mode == "custom" and alert_subject:
        status_title = alert_subject

    if d.get("style") and d["style"] in TEAMS_STYLE_MAP:
        status_color = TEAMS_STYLE_MAP[d["style"]]["color"]
        container_style = TEAMS_STYLE_MAP[d["style"]]["container"]

    # ---------- menções ----------
    def resolve_mentions():
        if "mentions" in d:
            return "" if d["mentions"].lower() == "none" else d["mentions"]
        if is_present(g("mentions_ztag")):
            return g("mentions_ztag")
        by_sev = {"5": g("mentions_disaster"), "4": g("mentions_high"), "3": g("mentions_average"),
                  "2": g("mentions_warning"), "1": g("mentions_information")}
        sev_m = by_sev.get(g("event_nseverity") or "")
        if sev_m and is_present(sev_m):
            return sev_m
        if is_present(g("mentions")):
            return g("mentions")
        return ""

    mention_emails = extract_emails(resolve_mentions()) if sections.get("mentions") else []

    # ---------- factsets ----------
    def build_fact_set(facts):
        valid = []
        for fct in facts:
            v = fct["value"]
            if is_present(v) and not v.startswith("127.0.0.1") and not v.startswith("0.0.0.0"):
                if "Budget" in fct["title"]:
                    fct["value"] = v + " USD"
                valid.append(fct)
        if not valid:
            return None
        return {"type": "FactSet", "spacing": "Medium", "separator": True, "facts": valid}

    def build_all_fact_sets():
        sets = [build_fact_set([
            {"title": "🖥️ Host",  "value": g("host_name")},
            {"title": "🌐 IP",    "value": g("host_ip")},
            {"title": "📁 Grupo", "value": g("host_group")},
        ])]

        event_facts = [
            {"title": "⚠️ Alarme",                       "value": g("event_name")},
            {"title": sev_style["icon"] + " Severidade", "value": g("event_severity")},
            {"title": "📅 Início",                       "value": format_date_time(g("event_date"), g("event_time"))},
        ]
        if is_resolved:
            event_facts.append({"title": "✅ Recuperação",
                                "value": format_date_time(g("event_recovery_date"), g("event_recovery_time"))})
            event_facts.append({"title": "⏱️ Duração", "value": g("event_age")})
        sets.append(build_fact_set(event_facts))

        sets.append(build_fact_set([
            {"title": "⚡ Último Valor", "value": g("item_lastvalue")},
            {"title": "💲 Budget",      "value": g("cost_budget")},
        ]))

        if is_update:
            sets.append(build_fact_set([
                {"title": "👤 Usuário",  "value": g("update_user")},
                {"title": "💬 Mensagem", "value": g("event_update_message")},
            ]))

        if is_present(g("event_tags")):
            sets.append(build_fact_set([{"title": "🏷️ Tags", "value": g("event_tags").replace(",", ", ")}]))

        return [s for s in sets if s]

    # ---------- botões ----------
    def build_zabbix_actions():
        acts = []
        zurl = trim_trailing_slash(g("zabbix_url"))
        if not is_http_url(zurl):
            return acts
        if is_present(g("trigger_id")) and is_present(g("event_id")):
            acts.append(build_action("📌 Evento",
                                     f"{zurl}/tr_events.php?triggerid={g('trigger_id')}&eventid={g('event_id')}",
                                     "positive"))
        if is_present(g("host_id")):
            acts.append(build_action("📊 Dados",
                                     f"{zurl}/zabbix.php?action=latest.view&hostids[]={g('host_id')}&filter_set=1"))
        if is_present(g("item_id")) and g("item_type") in TEAMS_GRAPHABLE_TYPES:
            acts.append(build_action("📈 Gráfico", f"{zurl}/history.php?action=showgraph&itemids[]={g('item_id')}"))
        if not acts:
            acts.append(build_action("🔗 Abrir Zabbix", zurl, "positive"))
        return acts

    def build_actions_block(acts):
        if len(acts) == 1 or len(acts) > 3:
            return {"type": "ActionSet", "spacing": "Medium", "separator": True, "actions": acts}
        return {
            "type": "ColumnSet", "spacing": "Medium", "separator": True,
            "columns": [{
                "type": "Column", "width": "stretch", "verticalContentAlignment": "Center",
                "items": [{"type": "ActionSet", "horizontalAlignment": "center", "actions": [a]}],
            } for a in acts],
        }

    # ---------- blocos visuais ----------
    def build_status_banner():
        return {
            "type": "Container", "bleed": True, "style": container_style, "spacing": "Small", "padding": "Default",
            "items": [{"type": "TextBlock", "text": status_title, "weight": "Bolder", "size": "Medium", "wrap": True,
                       "color": status_color, "horizontalAlignment": "Center", "spacing": "Small"}],
        }

    def build_project_banner(name):
        return {
            "type": "Container", "style": "emphasis", "spacing": "Small", "padding": "Small",
            "items": [{"type": "ColumnSet", "columns": [
                {"type": "Column", "width": "auto", "verticalContentAlignment": "Center",
                 "items": [{"type": "TextBlock", "text": "📂", "size": "Medium", "spacing": "None"}]},
                {"type": "Column", "width": "stretch", "verticalContentAlignment": "Center",
                 "items": [{"type": "TextBlock", "text": f"Projeto: **{name}**", "wrap": True, "size": "Medium",
                            "spacing": "None"}]},
            ]}],
        }

    def build_description_blocks(desc):
        return [
            {"type": "TextBlock", "text": "📝 **Descrição**", "wrap": True, "size": "Small", "weight": "Bolder",
             "spacing": "Medium", "separator": True},
            {"type": "TextBlock", "text": desc, "wrap": True, "size": "Small", "spacing": "Small", "isSubtle": True},
        ]

    def build_mentions_block(count):
        icon = "👥" if count > 1 else "👤"
        label = "Responsáveis" if count > 1 else "Responsável"
        return {
            "type": "Container", "style": "emphasis", "spacing": "Small", "padding": "Small", "separator": True,
            "items": [{"type": "TextBlock", "text": f"{icon} **{label}:**\n\n{TEAMS_MENTIONS_PLACEHOLDER}",
                       "wrap": True, "size": "Small", "spacing": "None"}],
        }

    def build_footer(text):
        return {"type": "TextBlock", "text": text, "size": "Small", "horizontalAlignment": "Center",
                "spacing": "Medium", "separator": True, "isSubtle": True}

    # ---------- corpo (montagem condicionada) ----------
    # Ordem: status -> projeto -> saudação -> facts -> conteúdo custom -> gráfico -> descrição
    #        -> botões -> menções -> rodapé
    def build_body():
        body_ = []

        if sections.get("status"):
            body_.append(build_status_banner())

        if sections.get("project") and is_present(g("project_tag")):
            body_.append(build_project_banner(g("project_tag")))

        if sections.get("salutation") and is_present(g("salutation")):
            body_.append(text_block(g("salutation"), spacing="Small"))

        if sections.get("facts"):
            body_.extend(build_all_fact_sets())

        custom_buttons = []
        if sections.get("custom") and has_custom_content:
            content = build_custom_content(custom["lines"])
            custom_buttons = content["buttons"]
            if content["blocks"]:
                body_.append({"type": "Container", "spacing": "Medium", "separator": True, "items": content["blocks"]})

        if sections.get("graph") and g("graph_image"):
            body_.append({"type": "Image", "url": g("graph_image"), "altText": "Gráfico",
                          "msTeams": {"allowExpand": True}, "spacing": "Medium", "separator": True})

        if sections.get("description") and is_present(g("trigger_description")):
            body_.extend(build_description_blocks(g("trigger_description")))

        actions = custom_buttons + (build_zabbix_actions() if sections.get("actions") else [])
        if actions:
            body_.append(build_actions_block(actions))

        if mention_emails:
            body_.append(build_mentions_block(len(mention_emails)))

        if sections.get("footer"):
            footer_text = d["footer"] if "footer" in d else (g("footer") or TEAMS_DEFAULT_FOOTER)
            if footer_text != "" and footer_text.lower() != "none":
                body_.append(build_footer(footer_text))

        return body_

    # ---------- envelope ----------
    def wrap_card(card_content):
        return {
            "type": "message",
            "attachments": [{
                "contentType": "application/vnd.microsoft.card.adaptive",
                "contentUrl": None,
                "content": card_content,
            }],
            "mention_emails": mention_emails,
        }

    if json_card and "payload" in json_card:
        payload = json_card["payload"]
        payload.setdefault("mention_emails", mention_emails)
        return payload
    if json_card and "card" in json_card:
        return wrap_card(json_card["card"])

    return wrap_card({
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "padding": "Small",
        "body": build_body(),
    })


def get_teams_context(triggerid=None, eventid=None):
    """
    Coleta pela API os dados do card automático (equivalente às macros do tipo de mídia webhook).
    Usa triggerData (já carregado pelo getTrigger) e faz no máximo 3 chamadas: event.get, host.get
    e, só se o evento já estiver resolvido, event.get do evento de recuperação.
    """
    ctx = {
        "zabbix_url": zbx_server,
        "trigger_id": triggerid or "",
        "event_id": eventid or "",
        "event_source": "0" if triggerid else "1",
        "event_value": "1",
        "event_update_status": "0",
    }

    tr = triggerData or {}
    if tr:
        ctx["event_name"] = tr.get("description", "")
        ctx["trigger_description"] = tr.get("comments", "")
        ctx["event_nseverity"] = str(tr.get("priority", ""))
        hosts = tr.get("hosts") or []
        if hosts:
            ctx["host_name"] = hosts[0].get("name", "")
            ctx["host_id"] = hosts[0].get("hostid", "")
        items = tr.get("items") or []
        if items:
            it = items[0]
            ctx["item_id"] = it.get("itemid", "")
            ctx["item_type"] = it.get("value_type", "")
            ctx["item_lastvalue"] = f"{it.get('lastvalue', '')} {it.get('units', '')}".strip()

    if not triggerid or not auth:
        return ctx

    # ---- evento ----
    try:
        ev_params = {
            "output": ["eventid", "name", "clock", "severity", "r_eventid"],
            "selectTags": ["tag", "value"],
        }
        if eventid:
            ev_params["eventids"] = eventid
        else:  # teste sem eventid: último evento da trigger
            ev_params.update({"objectids": triggerid, "source": 0, "object": 0, "value": 1,
                              "sortfield": ["clock", "eventid"], "sortorder": "DESC", "limit": 1})

        events = zbx_api("event.get", ev_params, auth).get("result") or []
        if events:
            ev = events[0]
            ctx["event_id"] = ev["eventid"]
            ctx["event_name"] = ev.get("name") or ctx.get("event_name", "")
            ctx["event_nseverity"] = str(ev.get("severity", ctx.get("event_nseverity", "")))

            clock = int(ev.get("clock", 0))
            ctx["event_date"] = time.strftime("%Y.%m.%d", time.localtime(clock))
            ctx["event_time"] = time.strftime("%H:%M:%S", time.localtime(clock))
            ctx["event_age"] = fmt_age(time.time() - clock)

            if ev.get("r_eventid", "0") != "0":
                ctx["event_value"] = "0"
                rev = zbx_api("event.get", {"output": ["clock"], "eventids": ev["r_eventid"]}, auth).get("result") or []
                if rev:
                    r_clock = int(rev[0]["clock"])
                    ctx["event_recovery_date"] = time.strftime("%Y.%m.%d", time.localtime(r_clock))
                    ctx["event_recovery_time"] = time.strftime("%H:%M:%S", time.localtime(r_clock))
                    ctx["event_age"] = fmt_age(r_clock - clock)

            tags = {}
            for t in ev.get("tags") or []:
                if t.get("value"):
                    tags.setdefault(t["tag"], []).append(t["value"])

            def tag(name):
                return ", ".join(tags.get(name, []))

            ctx.update({
                "mentions_ztag": tag("Teams"),
                "mentions": tag("teams"),
                "mentions_disaster": tag("mention_disaster"),
                "mentions_high": tag("mention_high"),
                "mentions_average": tag("mention_average"),
                "mentions_warning": tag("mention_warning"),
                "mentions_information": tag("mention_information"),
                "project_tag": tag("projeto"),
                "cost_budget": tag("budget"),
            })
    except Exception as e:
        log.writelog(f"Teams: falha ao consultar o evento {eventid} ({e})", arqLog, "WARNING")

    ctx["event_severity"] = TEAMS_SEVERITY_NAMES.get(ctx.get("event_nseverity", ""), "")

    # ---- host: IP e grupos ----
    if ctx.get("host_id"):
        try:
            groups_key = "selectHostGroups" if zbx_version() >= (6, 2) else "selectGroups"
            hosts = zbx_api("host.get", {
                "output": ["hostid"],
                "hostids": ctx["host_id"],
                "selectInterfaces": ["ip", "dns", "useip", "main", "type"],
                groups_key: ["name"],
            }, auth).get("result") or []
            if hosts:
                h = hosts[0]
                ifaces = sorted(h.get("interfaces") or [], key=lambda i: (i.get("main") != "1", i.get("type") != "1"))
                if ifaces:
                    ctx["host_ip"] = ifaces[0]["ip"] if ifaces[0].get("useip") == "1" else ifaces[0].get("dns", "")
                groups = h.get("hostgroups") or h.get("groups") or []
                ctx["host_group"] = ", ".join(gr["name"] for gr in groups)
        except Exception as e:
            log.writelog(f"Teams: falha ao consultar o host {ctx['host_id']} ({e})", arqLog, "WARNING")

    return ctx


def build_teams_params(itemType, get_graph, subject_, body_, triggerid_=None, eventid_=None, salutation_=""):
    """Monta o dicionário de parâmetros (mesmos nomes do tipo de mídia webhook) para o build_teams_payload."""
    params = get_teams_context(triggerid_, eventid_)
    params.update({
        "alert_subject": html_to_markdown(subject_).strip(),
        "alert_message": html_to_markdown(body_),
        "card_mode": props.getValue("PathSectionTeams", "card.mode", fallback="auto"),
        "footer": props.getValue("PathSectionTeams", "footer.teams", fallback=TEAMS_DEFAULT_FOOTER),
        "salutation": salutation_,
    })

    # "#parametro: valor" na mensagem sobrescreve o dado da API (ex.: #event_value: {EVENT.VALUE})
    for k, v in parse_custom_message(params["alert_message"])["directives"].items():
        if k not in TEAMS_CARD_DIRECTIVES:
            params[k] = v

    if itemType in TEAMS_GRAPHABLE_TYPES and get_graph:
        params["graph_image"] = f"data:image/png;base64,{b64encode(get_graph.content).decode()}"

    return params


def post_teams(webhook, params):
    """
    Envia o card. Se passar do limite do Teams (28 KB), envia sem o gráfico embutido (o botão "📈 Gráfico" continua).
    Retorna (ok, info); info começa com "sem gráfico" quando a imagem foi removida.
    """
    payload = build_teams_payload(params)
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sem_grafico = ""

    if len(data) > TEAMS_MAX_PAYLOAD and params.get("graph_image"):
        log.writelog(f"Teams: card com {len(data)} bytes (limite {TEAMS_MAX_PAYLOAD}), enviando sem o gráfico",
                     arqLog, "WARNING")
        payload = build_teams_payload(dict(params, graph_image=""))
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        sem_grafico = "sem gráfico | "

    response = requests.post(webhook, data=data, timeout=HTTP_TIMEOUT,
                             headers={"Content-Type": "application/json; charset=utf-8"})
    return 200 <= response.status_code < 300, f"{sem_grafico}HTTP {response.status_code} {response.text[:300]}".strip()


def mask_url(url):
    """Não grava a URL com assinatura (sig=) no ack/log: só o host."""
    try:
        return urlparse(url).netloc or url
    except ValueError:
        return url

########################################################################################################################
# ARGUMENTOS DO ZABBIX
########################################################################################################################

nograph = "--nograph"

argvs = " || ".join(sys.argv[1:])

triggerid = eventid = None
color, period = '00C800', 3600

if nograph not in argvs:
    try:
        triggerid, eventid, color, period, body = ' '.join(sys.argv[3:]).split('#', 4)
        period = int(period)

    except ValueError as e:
        if "unpack" in str(e):
            log.writelog(f'{e} >> at split (triggerid, eventid, color, period, body) | Quantidade de argumentos '
                         f'insuficientes no split (triggerid, eventid, color, period, body)', arqLog, "ERROR")
        else:
            log.writelog(f'{e}', arqLog, "ERROR")
        sys.exit(1)

else:
    body = "\n{0}".format(sys.argv[3])

body = re.sub(r'(\d{4})\.(\d{2})\.(\d{2})', r'\3/\2/\1', body).replace(nograph, "").strip()
body_teams = body  # com as diretivas (#mode:, #title: ...) para o card do Teams
body = strip_directives(body)

# Notificação de Atualização (#event_update_status: 1 na mensagem): não faz ack, senão o próprio ack do script
# seria uma nova atualização do problema e poderia disparar a operação de Atualização de novo (loop).
is_update_event = parse_custom_message(body_teams)["directives"].get("event_update_status") == "1"


def destinatarios(dests):
    return [dest.strip() for dest in dests.split(",") if dest.strip()]


########################################################################################################################
# E-MAIL
########################################################################################################################

def send_mail(dest, itemType, get_graph, key):
    # Mail settings | Configrações de e-mail ###########################################################################
    mail_from = props.getValue('PathSectionEmail', 'mail.from')
    smtp_server = decrypt_value(key, props.getValue('PathSectionEmail', 'smtp.server'))
    mail_user = decrypt_value(key, props.getValue('PathSectionEmail', 'mail.user'))
    mail_pass = decrypt_value(key, props.getValue('PathSectionEmail', 'mail.pass'))
    messageE = f"{props.getValue('PathSectionEmail', 'message.email')} ({{0}})"
    ####################################################################################################################

    name, addr = email.utils.parseaddr(mail_from)
    mail_from = email.utils.formataddr((name, addr)) if addr else mail_from

    dests = ', '.join(dest)
    msg = body.replace("\\n", "").replace("\n", "<br>")
    subject = re.sub(r"</?[a-z]>", "", sys.argv[2])

    msgRoot = MIMEMultipart('related')
    msgRoot['Subject'] = subject
    msgRoot['From'] = mail_from
    msgRoot['To'] = dests
    msgRoot['Date'] = email.utils.formatdate(localtime=True)

    msgAlternative = MIMEMultipart('alternative')
    msgRoot.attach(msgAlternative)

    saudacao = ""
    if salutation and is_yes(props.getValue('PathSectionEmail', 'salutation.email', fallback="no")):
        saudacao = f"<p>{salutation},</p>"

    text = f'{saudacao}<p>{msg}</p>'

    if itemType in GRAPH_TYPES and get_graph:
        URL = re.sub(r"width=\d+&height=\d+", "width=1400&height=300", urlGraph)
        text += f'<br><a href="{html.escape(URL)}"><img src="cid:image1"></a>'
        msgImage = MIMEImage(get_graph.content)
        msgImage.add_header('Content-ID', '<image1>')
        msgRoot.attach(msgImage)

    msgAlternative.attach(MIMEText(text, 'html', _charset='utf-8'))

    try:
        with smtplib.SMTP(smtp_server, timeout=HTTP_TIMEOUT) as smtp:
            smtp.ehlo()
            if smtp.has_extn("starttls"):
                smtp.starttls()
                smtp.ehlo()

            if "SeuEmail@gmail.com" != mail_user:
                try:
                    smtp.login(mail_user, mail_pass)
                except smtplib.SMTPAuthenticationError as e:
                    log.writelog(f'Error: Unable to send email | Não foi possível enviar o e-mail - {smtp_error_text(e)}',
                                 arqLog, "WARNING")
                    return
                except smtplib.SMTPException:
                    pass  # servidor sem AUTH

            smtp.sendmail(mail_from, dest, msgRoot.as_string())

    except (smtplib.SMTPException, OSError) as e:
        log.writelog(f'Error: Unable to send email | Não foi possível enviar o e-mail ({smtp_error_text(e)})',
                     arqLog, "WARNING")
        return

    log.writelog(f'Email sent successfully | Email enviado com sucesso ({dests})', arqLog, "INFO")

    if is_yes(Ack) and nograph not in argvs:
        ack(dests, messageE)


########################################################################################################################
# TELEGRAM
########################################################################################################################

def send_telegram(Ldest, itemType, get_graph, key, valueProxy):
    from pyrogram import Client  # import pesado: só carrega se houver destino Telegram

    # Telegram settings | Configuracao do Telegram #####################################################################
    api_id = int(decrypt_value(key, props.getValue('PathSectionTelegram', 'api.id')))
    api_hash = str(decrypt_value(key, props.getValue('PathSectionTelegram', 'api.hash')))
    messageT = f"{props.getValue('PathSectionTelegram', 'message.telegram')} ({{0}})"
    ####################################################################################################################

    msg = re.sub(r"<br( ?/)?>", "\n", body.replace("\\n", "")).replace("\n\r\n", "\n")

    saudacao = ""
    if salutation and is_yes(props.getValue('PathSectionTelegram', 'salutation.telegram', fallback="no")):
        saudacao = salutation + " {0} \n\n"

    graph = get_graph if itemType in GRAPH_TYPES and get_graph else None

    with Client("SendGraph", api_id=api_id, api_hash=api_hash, proxy=valueProxy) as app:
        for destino in Ldest:
            dest, topic, is_username = parse_telegram_dest(destino)
            Id, nome = resolve_telegram_chat(app, dest, is_username)
            if Id is None:
                continue

            sendMsg = f"{saudacao.format(nome)}{sys.argv[2]}\n{msg}"
            try:
                telegram_send(app, Id, sendMsg, topic, graph, f"{triggerid}.png")
            except Exception as e:
                tipo = "photo message | FALHA ao enviar mensagem com gráfico" if graph else \
                    "message | FALHA ao enviar mensagem"
                log.writelog(f'{e} >> Telegram FAIL at sending {tipo} pelo telegram ({nome})', arqLog, "ERROR")
                continue

            if graph:
                log.writelog(f'Telegram sent photo message successfully | Telegram com gráfico enviado com sucesso '
                             f'({nome})', arqLog, "INFO")
            else:
                log.writelog(f'Telegram sent successfully | Telegram enviado com sucesso ({nome})', arqLog, "INFO")

            if is_yes(Ack) and nograph not in argvs:
                ack(nome, messageT)


########################################################################################################################
# WHATSAPP
########################################################################################################################

def send_whatsapp_pay(itemType, graph, acessKey, url_base, message, line, destiny):
    message = quote(b64encode(message.encode("utf-8")))
    headers = {'Content-Type': 'application/x-www-form-urlencoded'}

    if itemType in GRAPH_TYPES and graph:
        payload = (f'app=NetiZap%20Consumers%201.0&key={acessKey}&text={message}&type=PNG'
                   f'&stream={quote(graph)}&filename=grafico')
        url = f"{url_base}/file_send?line={line}&destiny={destiny}"
        textoOk = f'WhatsApp sent photo message successfully | WhatsApp com gráfico enviado com sucesso ({destiny})'
        textoFail = 'WhatsApp FAIL at sending photo message | FALHA ao enviar mensagem com gráfico pelo WhatsApp'
    else:
        payload = f'App=NetiZap%20Consumers%201.0&AccessKey={acessKey}'
        url = f"{url_base}/message_send?line={line}&destiny={destiny}&reference&text={message}"
        textoOk = f'WhatsApp sent successfully | WhatsApp enviado com sucesso ({destiny})'
        textoFail = 'WhatsApp FAIL at sending message | FALHA ao enviar mensagem pelo WhatsApp'

    try:
        result = requests.post(url, auth=("user", "api"), headers=headers, data=payload, timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        log.writelog(f'{e}', arqLog, "ERROR")
        return False

    if result.status_code != 200:
        log.writelog(response_error(result, 'errors', 0, 'message'), arqLog, "ERROR")
        return False

    try:
        result_str = result.json()["result"]
        texto = textoOk
    except (ValueError, KeyError):
        result_str = result.text
        texto = textoFail

    log.writelog(texto, arqLog, "INFO")
    log.writelog(f'{result_str}', arqLog, "INFO")
    return texto == textoOk


def send_whatsapp_free(token_wa, itemType, graph, url_base, message, destiny, saudacao):
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token_wa}"
    }
    grupos = get_WhatsApp(headers, f"{url_base}/all-groups") or []
    status_Group = [group for group in grupos if destiny == group['id']['user']]

    isGroup = bool(status_Group)
    groupName = status_Group[0]['name'] if status_Group else destiny

    if saudacao:
        saudacao = saudacao.partition(".")[0]
        message = message.replace(saudacao, f"{saudacao}, {groupName}", 1)

    data = {
        "phone": destiny,
        "isGroup": isGroup,
        "message": message.replace("\\n", "\n"),
    }

    if itemType in GRAPH_TYPES and graph:
        data["caption"] = data.pop("message")
        data["base64"] = f'data:image/png;base64,{graph.decode()}'
        url = f'{url_base}/send-image'
    else:
        url = f'{url_base}/send-message'

    try:
        result = requests.post(url, json=data, headers=headers, timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        log.writelog(f'{e}', arqLog, "ERROR")
        return False

    if result.status_code != 201:
        log.writelog(response_error(result, 'error', 'name'), arqLog, "ERROR")
        return False

    log.writelog(f'WhatsApp sent successfully | WhatsApp enviado com sucesso ({groupName})', arqLog, "INFO")
    try:
        r = result.json()
        log.writelog(f'{r["status"]}: {r["response"]}', arqLog, "INFO")
    except (ValueError, KeyError):
        pass
    return True


def send_whatsapp(Ldestiny, itemType, get_graph, key):
    # WhatsApp settings | Configuracao do WhatsApp #####################################################################
    line = decrypt_value(key, props.getValue('PathSectionWhatsApp', 'line'))
    acessKey = decrypt_value(key, props.getValue('PathSectionWhatsApp', 'acess.key'))
    port = decrypt_value(key, props.getValue('PathSectionWhatsApp', 'port'))
    messageW = f"{props.getValue('PathSectionWhatsApp', 'message.whatsapp')} ({{0}})"

    # WhatsApp Open source | Codigo aberto WhatsApp ####################################################################
    wa_free = props.getValue('PathSectionWhatsApp', 'open.source')
    url_base_free = decrypt_value(key, props.getValue('PathSectionWhatsApp', 'open.source.url'))
    api_token = decrypt_value(key, props.getValue('PathSectionWhatsApp', 'open.source.token'))
    ####################################################################################################################

    saudacao = ""
    if salutation and is_yes(props.getValue('PathSectionWhatsApp', 'salutation.whatsapp', fallback="no")):
        saudacao = salutation + ".\\n\\n"

    msg0 = body.replace("\r", "").split('\n ')[0].replace("\n", "\\n")
    msg = f"{sys.argv[2]}\\n{msg0}"
    message = "{}{}".format(saudacao, msg.replace("✅", r"✅"))

    for old, new in (("b", "*"), ("i", "_"), ("u", "")):
        message = re.sub(fr"</?{old}>", new, message)

    graph = b64encode(get_graph.content) if itemType in GRAPH_TYPES and get_graph else None

    for destiny in Ldestiny:
        if is_yes(wa_free):
            ok = send_whatsapp_free(api_token, itemType, graph, url_base_free, message, destiny, saudacao)
        else:
            url_base = f"http://api.meuaplicativo.vip:{port}/services"
            ok = send_whatsapp_pay(itemType, graph, acessKey, url_base, message, line, destiny)

        if ok and is_yes(Ack) and nograph not in argvs:
            ack(destiny, messageW)


########################################################################################################################
# TEAMS
########################################################################################################################

def send_teams(Lwebhook, itemType, get_graph):
    messageT = f"{props.getValue('PathSectionTeams', 'message.teams')} ({{0}})"

    saudacao = ""
    if salutation and is_yes(props.getValue('PathSectionTeams', 'salutation.teams', fallback="no")):
        saudacao = f"{salutation},"

    graph = get_graph if itemType in GRAPH_TYPES and get_graph else None
    params = build_teams_params(itemType, graph, sys.argv[2], body_teams, triggerid, eventid, saudacao)

    if graph:
        responseOk = 'Teams sent photo message successfully | Teams com gráfico enviado com sucesso ({0})'
        responsePro = 'Teams FAIL at sending photo message | FALHA ao enviar mensagem com gráfico pelo Teams ({0}) {1}'
    else:
        responseOk = 'Teams sent successfully | Teams enviado com sucesso ({0})'
        responsePro = 'Teams FAIL at sending message | FALHA ao enviar a mensagem pelo Teams ({0}) {1}'

    for webhook in Lwebhook:
        destino = mask_url(webhook)
        try:
            ok, info = post_teams(webhook, params)
        except requests.RequestException as e:
            log.writelog(responsePro.format(destino, e), arqLog, "ERROR")
            continue

        if not ok:
            log.writelog(responsePro.format(destino, info), arqLog, "ERROR")
            continue

        if graph and info.startswith("sem gráfico"):
            log.writelog(f'Teams sent successfully (graph too large) | Teams enviado sem o gráfico (excede 28 KB) '
                         f'({destino})', arqLog, "INFO")
        else:
            log.writelog(responseOk.format(destino), arqLog, "INFO")

        if is_yes(Ack) and nograph not in argvs:
            ack(f"Teams {destino}", messageT)


########################################################################################################################
# ZABBIX
########################################################################################################################

def zbx_token(key):
    """Login na API. Retorna None em caso de falha (as mensagens seguem sem gráfico)."""
    global zbx_user, zbx_pass
    zbx_user = decrypt_value(key, zbx_user)
    zbx_pass = decrypt_value(key, zbx_pass)

    try:
        user_field = "username" if zbx_version() >= (6, 4) else "user"
        login_api = zbx_api("user.login", {user_field: zbx_user, "password": zbx_pass}, req_id=1)

    except ValueError:
        log.writelog(f'Check declared zabbix URL/IP and try again | Valide a URL/IP do Zabbix declarada e tente '
                     f'novamente. (Current: {zbx_server})', arqLog, "WARNING")
        return None
    except Exception as e:
        log.writelog(f'{e}', arqLog, "WARNING")
        return None

    if 'result' in login_api:
        return login_api["result"]

    log.writelog(f'Zabbix: {login_api.get("error", {}).get("data", login_api)}', arqLog, "ERROR")
    return None


def logout_api(auth_token):
    if not auth_token:
        return
    try:
        zbx_api("user.logout", [], auth_token, 4)
    except Exception:
        pass


def getgraph(triggerName, hostName, listaItemIds, period):
    global urlGraph
    urlGraph = build_graph_url(triggerName, hostName, listaItemIds, period, color)

    try:
        return fetch_graph(urlGraph)
    except Exception as e:
        log.writelog(f"Can't get graph from {zbx_server} | Não foi possível obter o gráfico em {zbx_server} ({e})",
                     arqLog, "CRITICAL")
        return None


def getTrigger(triggerid):
    """Retorna (item_type, triggerName, hostName, listaItemIds). Em falha retorna vazio (envia sem gráfico)."""
    global triggerData
    vazio = ("", "", "", [])

    try:
        resultado = zbx_api("trigger.get", {
            "output": ["description", "comments", "priority"],
            "triggerids": triggerid,
            "selectItems": ["itemid", "name", "value_type", "lastvalue", "units"],
            "selectHosts": ["hostid", "name"],
            "expandDescription": True,
            "expandComment": True,
        }, auth, 2)
    except Exception as msg:
        log.writelog(f'{msg}', arqLog, "ERROR")
        return vazio

    if 'error' in resultado:
        log.writelog(f'Zabbix: {resultado["error"].get("data")}', arqLog, "ERROR")
        return vazio

    resultado = resultado.get("result") or []
    if not resultado:
        log.writelog('Zabbix: Nenhuma trigger encontrada', arqLog, "ERROR")
        return vazio

    triggerData = resultado[0]
    hostName = triggerData['hosts'][0]['name'] if triggerData.get('hosts') else ""
    triggerName = triggerData['description']

    listaItemIds = []
    item_type = ""
    for trigger in resultado:
        for items in trigger['items']:
            if items['itemid'] not in listaItemIds:
                listaItemIds.append(items['itemid'])
            if not item_type:
                item_type = items['value_type']

    return item_type, triggerName, hostName, listaItemIds


def get_cripto():
    try:
        with open(fileX, 'r') as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        log.writelog(f'{fileX}: {e} (seguindo sem descriptografia)', arqLog, "WARNING")
        return {"code": None}


_ack_lock = threading.Lock()
_acked = False


def ack(dest, message):
    """
    1º ack reconhece o evento + mensagem (action 6); os seguintes só adicionam mensagem (action 4).
    Em notificação de Atualização (#event_update_status: 1) não faz ack, evitando loop com a operação de Atualização.
    """
    global _acked
    if not auth or not eventid:
        return

    if is_update_event:
        log.writelog(f'Ack ignorado: notificação de atualização ({dest})', arqLog, "INFO")
        return

    with _ack_lock:
        action = 4 if _acked else 6
        _acked = True

    try:
        resultado = zbx_api("event.acknowledge", {"eventids": eventid, "action": action,
                                                  "message": message.format(dest)}, auth, 3)
        if 'error' in resultado:
            log.writelog(f'Ack: {resultado["error"].get("data")}', arqLog, "WARNING")
    except Exception as e:
        log.writelog(f'Ack: {e}', arqLog, "WARNING")


########################################################################################################################
# MAIN
########################################################################################################################

def main(codeKey):
    proxy = getProxy(codeKey)

    item_type, get_graph = "1", None
    if nograph not in argvs and auth:
        item_type, triggerName, hostName, listaItemIds = getTrigger(triggerid)
        if item_type in GRAPH_TYPES and listaItemIds:
            get_graph = getgraph(triggerName, hostName, listaItemIds, period)

    emails = []
    telegrams = []
    whatsapps = []
    teams = []

    for x in destinatarios(sys.argv[1]):
        if WHATSAPP_RE.match(x):
            whatsapps.append(x)

        elif TEAMS_URL_RE.search(x):
            teams.append(x)

        elif EMAIL_RE.search(x.lower()):
            emails.append(x)

        else:
            telegrams.append(x)

    # WhatsApp, Teams e e-mail em paralelo; Telegram (Pyrogram/asyncio) na thread principal
    tarefas = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        if whatsapps:
            tarefas.append(("WhatsApp", pool.submit(send_whatsapp, whatsapps, item_type, get_graph, codeKey)))

        if teams:
            tarefas.append(("Teams", pool.submit(send_teams, teams, item_type, get_graph)))

        if emails:
            tarefas.append(("Email", pool.submit(send_mail, emails, item_type, get_graph, codeKey)))

        if telegrams:
            try:
                send_telegram(telegrams, item_type, get_graph, codeKey, proxy)
            except Exception as e:
                log.writelog(f'Telegram: {e}', arqLog, "ERROR")

        for canal, tarefa in tarefas:
            try:
                tarefa.result()
            except Exception as e:
                log.writelog(f'{canal}: {e}', arqLog, "ERROR")


if __name__ == '__main__':
    JSON = get_cripto()
    code_key = JSON.get('code')
    auth = zbx_token(code_key)
    try:
        main(code_key)
    finally:
        logout_api(auth)