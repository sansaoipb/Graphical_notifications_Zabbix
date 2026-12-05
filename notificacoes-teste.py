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

import io
import os
import re
import sys
import json
import time
import html
import secrets
import smtplib
import logging
import argparse
import threading
import configparser
import email.utils
from time import sleep
from functools import lru_cache
from logging.handlers import RotatingFileHandler
from base64 import b64encode, b64decode
from urllib.parse import quote, unquote, urlencode, urlparse
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage

if len(sys.argv) == 1:
    sys.argv.append("-h")

elif len(sys.argv) == 3:
    if re.match(r"-\d+_\d+", sys.argv[2]):
        sys.argv[2] = sys.argv[2].replace("_", " ")

import urllib3
import requests

from Crypto.Cipher import AES
from Crypto.Hash import SHA256
from Crypto import Random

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
auth = None
codeKey = None
eventid = None
body_teams = ""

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


########################################################################################################################
# SINCRONIZAÇÃO DO configScripts.properties COM O PADRÃO DO GITHUB
# - mantém os valores locais; adiciona chaves novas do padrão;
# - chaves que só existem localmente (ex.: card.mode do Teams) são preservadas na mesma seção;
# - só regrava o arquivo se algo mudou.
########################################################################################################################

urlConfig = "https://raw.githubusercontent.com/sansaoipb/Graphical_notifications_Zabbix/main/configScripts.properties"
KEY_RE = re.compile(r"^([A-Za-z0-9_.]+)\s*=\s*(.*)$")
SECTION_RE = re.compile(r"^\[(.+)]$")


def sync_config():
    try:
        response = requests.get(urlConfig, timeout=10)
        response.raise_for_status()
        configDefault = response.text.replace("\r", "")
    except requests.RequestException as e:
        if not os.path.exists(CONFIG_FILE):
            print(f"\nNão foi possível baixar o configScripts.properties padrão ({e})\n")
            sys.exit(1)
        return  # sem internet: segue com o arquivo local

    fileOut = ""
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r") as f:
            fileOut = f.read()

    if not fileOut:
        contArq = configDefault.rstrip()
    else:
        local, section = {}, None
        for line in fileOut.split("\n"):
            s = line.strip()
            sec = SECTION_RE.match(s)
            if sec:
                section = sec.group(1)
                continue
            m = KEY_RE.match(s)
            if m:
                local[m.group(1)] = (section, f"{m.group(1)} = {m.group(2).strip()}")

        default_keys = {m.group(1) for m in (KEY_RE.match(l.strip()) for l in configDefault.split("\n")) if m}
        extras = {}
        for k, (sec, line) in local.items():
            if k not in default_keys:
                extras.setdefault(sec, []).append(line)

        out, section = [], None

        def flush(sec):
            linhas = extras.pop(sec, [])
            if linhas:
                trailing = 0
                while out and out[-1].strip() == "":
                    out.pop()
                    trailing += 1
                out.extend(linhas)
                out.extend([""] * trailing)

        for line in configDefault.split("\n"):
            s = line.strip()
            sec = SECTION_RE.match(s)
            if sec:
                flush(section)
                section = sec.group(1)
                out.append(line)
                continue
            m = KEY_RE.match(s)
            out.append(local[m.group(1)][1] if m and m.group(1) in local else line)
        flush(section)

        for sec, linhas in extras.items():  # seções que só existem localmente
            out.extend(["", f"[{sec}]"] + linhas)

        contArq = "\n".join(out).rstrip()

    if contArq != fileOut.rstrip():
        with open(CONFIG_FILE, "w") as f:
            f.write(contArq)


sync_config()
props = PropertiesReaderX.reload(CONFIG_FILE)

# Zabbix settings | Dados do Zabbix ####################################################################################
zbx_server = props.getValue('PathSection', 'url').rstrip("/")
zbx_user = props.getValue('PathSection', 'user')
zbx_pass = props.getValue('PathSection', 'pass')

# Graph settings | Configuracao do Grafico #############################################################################
height = props.getValue('PathSection', 'height')  # Graph height | Altura
width = props.getValue('PathSection', 'width')  # Graph width  | Largura

# Salutation | Saudação ################################################################################################
if is_yes(props.getValue('PathSection', 'salutation')):
    hora = time.localtime().tm_hour
    salutation = 'Bom dia' if hora < 12 else 'Boa noite' if hora >= 18 else 'Boa tarde'
else:
    salutation = ""


def keepass(value=None):
    char = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz1234567890!@#-_=+,.;:?"
    return "".join(secrets.choice(char) for _ in range(value or len(char)))


def encrypt(key, source, encode=True):
    source = source.encode("ISO-8859-1")
    key = SHA256.new(key.encode("ISO-8859-1")).digest()  # SHA-256 sobre a chave -> chave AES de tamanho correto
    IV = Random.new().read(AES.block_size)
    encryptor = AES.new(key, AES.MODE_CBC, IV)
    padding = AES.block_size - len(source) % AES.block_size
    source += bytes([padding]) * padding
    data = IV + encryptor.encrypt(source)
    return b64encode(data).decode("ISO-8859-1") if encode else data


def load_json(File):
    with open(File, 'r') as f:
        return json.load(f)


def write_json(fileName, Json):
    with open(fileName, 'w') as f:
        json.dump(Json, f, ensure_ascii=False, indent=True)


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
fileC = {
    "code": False,
    "general": {"user": False, "pass": False},
    "email": {"smtp.server": False, "mail.user": False, "mail.pass": False},
    "telegram": {"api.id": False, "api.hash": False},
    "whatsapp": {"line": False, "acess.key": False, "port": False, "open.source.url": False,
                 "open.source.token": False},
    "proxy": {"proxy.hostname": False, "proxy.port": False, "proxy.username": False, "proxy.password": False},
}

nograph = "--nograph"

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


def report(texto, level="INFO"):
    """Mostra no terminal e grava no log."""
    print(texto)
    log.writelog(texto, arqLog, level)


def destinatarios(dests):
    return [dest.strip() for dest in dests.split(",") if dest.strip()]


########################################################################################################################
# E-MAIL
########################################################################################################################

def send_mail(dest, itemType, get_graph):
    # Mail settings | Configrações de e-mail ###########################################################################
    mail_from = props.getValue('PathSectionEmail', 'mail.from')
    smtp_server = decrypt_value(codeKey, props.getValue('PathSectionEmail', 'smtp.server'))
    mail_user = decrypt_value(codeKey, props.getValue('PathSectionEmail', 'mail.user'))
    mail_pass = decrypt_value(codeKey, props.getValue('PathSectionEmail', 'mail.pass'))
    ####################################################################################################################

    name, addr = email.utils.parseaddr(mail_from)
    mail_from = email.utils.formataddr((name, addr)) if addr else mail_from

    dests = ', '.join(dest)
    msg = body.replace("\\n", "").replace("\n", "<br>")
    Subject = re.sub(r"</?[a-z]>", "", subject)

    msgRoot = MIMEMultipart('related')
    msgRoot['Subject'] = Subject
    msgRoot['From'] = mail_from
    msgRoot['To'] = dests
    msgRoot['Date'] = email.utils.formatdate(localtime=True)

    msgAlternative = MIMEMultipart('alternative')
    msgRoot.attach(msgAlternative)

    saudacao = f"<p>{salutation},</p>" if salutation else ""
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
                    report(f"Error: Unable to send email | Não foi possível enviar o e-mail - {smtp_error_text(e)}",
                           "WARNING")
                    return
                except smtplib.SMTPException:
                    pass  # servidor sem AUTH

            smtp.sendmail(mail_from, dest, msgRoot.as_string())

    except (smtplib.SMTPException, OSError) as e:
        report(f"Error: Unable to send email | Não foi possível enviar o e-mail ({smtp_error_text(e)})", "WARNING")
        return

    report(f"Email sent successfully | Email enviado com sucesso ({dests})")


########################################################################################################################
# TELEGRAM
########################################################################################################################

def telegram_client(valueProxy):
    from pyrogram import Client  # import pesado: só carrega quando usado

    api_id = int(decrypt_value(codeKey, props.getValue('PathSectionTelegram', 'api.id')))
    api_hash = str(decrypt_value(codeKey, props.getValue('PathSectionTelegram', 'api.hash')))
    return Client("SendGraph", api_id=api_id, api_hash=api_hash, proxy=valueProxy)


def send_telegram(dest, itemType, get_graph, triggerid, valueProxy):
    saudacao = salutation + " <b><u>{0}</u></b> \n\n" if salutation else ""
    dest, topic, is_username = parse_telegram_dest(dest)
    graph = get_graph if itemType in GRAPH_TYPES and get_graph else None

    with telegram_client(valueProxy) as app:
        Id, nome = resolve_telegram_chat(app, dest, is_username)
        if Id is None:
            print(f"Telegram: destino '{dest}' não encontrado")
            return

        sendMsg = f"{saudacao.format(nome)}{subject}\n{body}"
        try:
            telegram_send(app, Id, sendMsg, topic, graph, f"{triggerid}.png")
        except Exception as e:
            if graph:
                report(f'{e} >> Telegram FAIL at sending photo message | FALHA ao enviar mensagem com gráfico pelo '
                       f'telegram ({nome})', "ERROR")
            else:
                report(f'{e} >> Telegram FAIL at sending message | FALHA ao enviar mensagem pelo telegram ({nome})',
                       "ERROR")
            return

    if graph:
        report(f'Telegram sent photo message successfully | Telegram com gráfico enviado com sucesso ({nome})')
    else:
        report(f'Telegram sent successfully | Telegram enviado com sucesso ({nome})')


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
        report(f'{e}', "ERROR")
        return

    if result.status_code != 200:
        report(f"{textoFail}\n{response_error(result, 'errors', 0, 'message')}", "ERROR")
        return

    try:
        result_str = result.json()["result"]
        texto = textoOk
    except (ValueError, KeyError):
        result_str = result.text
        texto = textoFail

    report(f"{texto}\n{result_str}")


def send_whatsapp_free(token_wa, itemType, graph, url_base, message, destiny, saudacao):
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token_wa}"
    }
    grupos = get_WhatsApp(headers, f'{url_base}/all-groups') or []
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
        report(f'{e}', "ERROR")
        return

    if result.status_code != 201:
        report(f"WhatsApp FAIL | FALHA ao enviar pelo WhatsApp\n{response_error(result, 'error', 'name')}", "ERROR")
        return

    report(f'WhatsApp sent successfully | WhatsApp enviado com sucesso ({groupName})')
    try:
        r = result.json()
        log.writelog(f'{r["status"]}: {r["response"]}', arqLog, "INFO")
    except (ValueError, KeyError):
        pass


def send_whatsapp(destiny, itemType, get_graph):
    # WhatsApp settings | Configuracao do WhatsApp #####################################################################
    line = decrypt_value(codeKey, props.getValue('PathSectionWhatsApp', 'line'))
    acessKey = decrypt_value(codeKey, props.getValue('PathSectionWhatsApp', 'acess.key'))
    port = decrypt_value(codeKey, props.getValue('PathSectionWhatsApp', 'port'))

    # WhatsApp Open source | Codigo aberto WhatsApp ####################################################################
    wa_free = props.getValue('PathSectionWhatsApp', 'open.source')
    url_base_free = decrypt_value(codeKey, props.getValue('PathSectionWhatsApp', 'open.source.url'))
    api_token = decrypt_value(codeKey, props.getValue('PathSectionWhatsApp', 'open.source.token'))
    ####################################################################################################################

    saudacao = ""
    if salutation and is_yes(props.getValue('PathSectionWhatsApp', 'salutation.whatsapp', fallback="no")):
        saudacao = salutation + ".\\n\\n"

    msg0 = body.replace("\r", "").split('\n ')[0].replace("\n", "\\n")
    msg = f"{subject}\\n{msg0}"
    message = "{}{}".format(saudacao, msg.replace("✅", r"✅"))

    for old, new in (("b", "*"), ("i", "_"), ("u", "")):
        message = re.sub(fr"</?{old}>", new, message)

    graph = b64encode(get_graph.content) if itemType in GRAPH_TYPES and get_graph else None

    if is_yes(wa_free):
        send_whatsapp_free(api_token, itemType, graph, url_base_free, message, destiny, saudacao)
    else:
        url_base = f"http://api.meuaplicativo.vip:{port}/services"
        send_whatsapp_pay(itemType, graph, acessKey, url_base, message, line, destiny)


########################################################################################################################
# TEAMS
########################################################################################################################

def send_teams(webhook, itemType, get_graph):
    saudacao = ""
    if salutation and is_yes(props.getValue('PathSectionTeams', 'salutation.teams', fallback="no")):
        saudacao = f"{salutation},"

    graph = get_graph if itemType in GRAPH_TYPES and get_graph else None
    params = build_teams_params(itemType, graph, subject, body_teams, triggerid, eventid, saudacao)
    destino = mask_url(webhook)

    if graph:
        responseOk = 'Teams sent photo message successfully | Teams com gráfico enviado com sucesso ({0})'
        responsePro = 'Teams FAIL at sending photo message | FALHA ao enviar mensagem com gráfico pelo Teams ({0})\n{1}'
    else:
        responseOk = 'Teams sent successfully | Teams enviado com sucesso ({0})'
        responsePro = 'Teams FAIL at sending message | FALHA ao enviar a mensagem pelo Teams ({0})\n{1}'

    try:
        ok, info = post_teams(webhook, params)
    except requests.RequestException as e:
        report(responsePro.format(destino, e), "ERROR")
        return

    if ok and graph and info.startswith("sem gráfico"):
        report(f'Teams sent successfully (graph too large) | Teams enviado sem o gráfico (excede 28 KB) ({destino})')
    elif ok:
        report(responseOk.format(destino))
    else:
        report(responsePro.format(destino, info), "ERROR")


########################################################################################################################
# ZABBIX
########################################################################################################################

def zbx_token():
    global zbx_user, zbx_pass
    zbx_user = decrypt_value(codeKey, zbx_user)
    zbx_pass = decrypt_value(codeKey, zbx_pass)

    try:
        user_field = "username" if zbx_version() >= (6, 4) else "user"
    except (ValueError, requests.RequestException):
        print("Erro ao verificar a versão do zabbix.\ncorrija a URL no \"configScripts.properties\"")
        sys.exit(1)

    try:
        login_api = zbx_api("user.login", {user_field: zbx_user, "password": zbx_pass}, req_id=1)
    except ValueError:
        report(f'Check declared zabbix URL/IP and try again | Valide a URL/IP do Zabbix declarada e tente '
               f'novamente. (Current: {zbx_server})', "WARNING")
        sys.exit(1)
    except Exception as e:
        report(f'{e}', "WARNING")
        sys.exit(1)

    if 'result' in login_api:
        return login_api["result"]

    report(f'Zabbix: {login_api.get("error", {}).get("data", login_api)}', "ERROR")
    sys.exit(1)


def logout_api():
    if not auth:
        return
    try:
        zbx_api("user.logout", [], auth, 4)
    except Exception:
        pass


def getgraph(period):
    global urlGraph
    urlGraph = build_graph_url(triggerName, hostName, listaItemIds, period, color)

    try:
        return fetch_graph(urlGraph)
    except Exception as e:
        report(f"Can't get graph from {zbx_server} | Não foi possível obter o gráfico em {zbx_server} ({e})",
               "CRITICAL")
        return None


def getTrigger(triggerId=None):
    """
    Com triggerId: dados da trigger informada.
    Sem triggerId: primeira trigger monitorada (mais recente) com item numérico, para o teste com gráfico.
    """
    global triggerData
    params = {
        "output": ["description", "comments", "priority"],
        "selectItems": ["itemid", "name", "value_type", "lastvalue", "units"],
        "selectHosts": ["hostid", "name"],
        "expandDescription": True,
        "expandComment": True,
    }
    if triggerId:
        params["triggerids"] = triggerId
    else:
        params.update({"monitored": True, "sortfield": "lastchange", "sortorder": "DESC", "limit": 500})

    try:
        resultado = zbx_api("trigger.get", params, auth, 3)
    except requests.HTTPError as e:
        report(f"HTTPError {e}", "WARNING")
        logout_api()
        sys.exit(1)
    except Exception as msg:
        report(f'{msg}', "ERROR")
        logout_api()
        sys.exit(1)

    if 'error' in resultado:
        report(f'Zabbix: {resultado["error"].get("data")}', "ERROR")
        logout_api()
        sys.exit(1)

    resultado = resultado.get("result") or []
    if not resultado:
        report('Zabbix: Nenhuma trigger encontrada', "ERROR")
        logout_api()
        sys.exit(1)

    for trigger in resultado:
        items = trigger.get('items') or []
        if triggerId:
            selecionados = [i for i in items if i['lastvalue'] and i['lastvalue'] != '0'] or items
        else:
            selecionados = [i for i in items if i['lastvalue'] != '0' and i['value_type'] in GRAPH_TYPES]
            if not selecionados:
                continue

        triggerData = trigger
        hostName = trigger['hosts'][0]['name'] if trigger.get('hosts') else ""
        listaItemIds = list(dict.fromkeys(i['itemid'] for i in selecionados))
        item_type = selecionados[0]['value_type'] if selecionados else ""
        return item_type, trigger['description'], trigger['triggerid'], hostName, listaItemIds

    report('Zabbix: Nenhuma trigger com item numérico encontrada', "ERROR")
    logout_api()
    sys.exit(1)


def countdown(Time=3):
    print()
    message = "O processo encerrará em {:1d} {}"
    for remaining in range(Time, 0, -1):
        sys.stdout.write("\r")
        sys.stdout.write(message.format(remaining, "segundos. " if remaining > 1 else "segundo. "))
        sys.stdout.flush()
        sleep(1)
    sys.stdout.write(f"\rCompleto!{' ' * len(message)}\n")
    print()
    sys.exit()


########################################################################################################################
# CONSULTAS (-i / -a)
########################################################################################################################

def _format_infos(linhas, ContA, name=None):
    if not ContA:
        return f"\nNão há registros referente à \"{name}\"\n"
    titulo = "Único chat encontrado" if ContA == 1 else f"Chats encontrados ({ContA})"
    barra = f"\n####### {titulo} ########################################\n\n"
    return f"{barra}{''.join(linhas)}{barra}"


def get_info_WhatsApp(name=None):
    url_base_free = decrypt_value(codeKey, props.getValue('PathSectionWhatsApp', 'open.source.url'))
    api_token = decrypt_value(codeKey, props.getValue('PathSectionWhatsApp', 'open.source.token'))
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_token}"
    }

    buscas = get_WhatsApp(headers, f'{url_base_free}/all-contacts')
    if not buscas:
        print("\nNão foi possivel conectar no WhatsApp, verifique as informações no \"configScripts.properties\"")
        sys.exit(1)

    linhas = []
    for busca in buscas:
        nome = busca.get('name') or (busca.get('contact') or {}).get('name') or busca.get('formattedName', '')
        tipo = "Usuário" if busca.get('isUser') else "Grupo"
        Id = busca['id']['user']

        if name:
            if name.lower() in nome.lower() or name in Id:
                linhas.append(f"Tipo: {tipo}\nNome: {nome}\nId: {Id}\n\n")
        else:
            linhas.append(f"Nome: {nome} ( {tipo} )\n")

    return _format_infos(linhas, len(linhas), name)


def get_info_telegram(valueProxy, name=None):
    from pyrogram.raw.functions.channels import GetForumTopics
    from pyrogram.errors.exceptions.bad_request_400 import ChannelInvalid, BadRequest

    tipos = {"group": "Grupo", "supergroup": "Super Grupo", "bot": "BOT", "channel": "Canal", "private": "Usuário"}
    linhas = []

    with telegram_client(valueProxy) as app:
        try:
            for dialogo in app.get_dialogs():
                chat = dialogo.chat

                if not name:
                    linhas.append(f"{chat.title or chat.first_name}\n")
                    continue

                Id = f"Id: {chat.id}"
                if chat.title or '777000' in Id:
                    nome = f"Nome: {chat.title or chat.first_name}"
                else:
                    nome = f"Nome: {chat.first_name} {chat.last_name or ''}".rstrip()
                    if chat.username:
                        nome += f"\nNome de usuário: {chat.username}"

                if not (name.lower() in nome.lower() or name in Id):
                    continue

                Topics = ""
                if chat.type.value == "supergroup":  # tópicos só existem em supergrupos (fórum)
                    try:
                        validaTopics = app.invoke(GetForumTopics(channel=app.resolve_peer(chat.id), offset_topic=0,
                                                                 offset_date=0, offset_id=0, limit=0))
                        if validaTopics.chats[0].forum:
                            Topics = "\nTópicos:" + "".join(
                                f"\n   - {t.title} ( {chat.id}_{t.id} )"
                                for t in sorted(validaTopics.topics, key=lambda t: t.id))
                    except (ChannelInvalid, BadRequest):
                        pass

                linhas.append(f"Tipo: {tipos.get(chat.type.value, chat.type.value)}\n{nome}\n{Id}{Topics}\n\n")

        except Exception as msg:
            texto = str(msg.args[0]) if msg.args else str(msg)
            print("\nEsta função não está disponível para consultas com BOT\n" if "BOT_METHOD_INVALID" in texto
                  else texto)
            log.writelog(texto, arqLog, "ERROR")
            sys.exit(1)

    return _format_infos(linhas, len(linhas), name)


def menu(listaopcoes):
    os.system('cls' if os.name == "nt" else "clear")
    print("--- Escolha uma opção do menu ---\n")
    print("".join(f"{opcoes}\n" for opcoes in listaopcoes))
    print("  0 - Sair\n")

    return menu_opcao(listaopcoes)


def menu_opcao(QtOpcs):
    numeros = re.findall(r"(\d+)", ", ".join(QtOpcs))
    opcao = input(f"Selecione uma opção [0-{len(QtOpcs)}]: ").strip()
    if opcao == '0':
        countdown()

    elif opcao not in numeros:
        print("\nOPÇÃO INVÁLIDA, escolha uma numeração da lista")
        sleep(3)
        return menu(QtOpcs)

    print("\nOpção selecionada:\n", QtOpcs[int(opcao) - 1].split("- ")[1])

    if not is_yes(input("\nEstá correto (s/n)? ")):
        return menu(QtOpcs)

    os.system('cls' if os.name == "nt" else "clear")
    return opcao


def menuPrincipal():
    listaOpcoes = [
        "  1 - Telegram",
        "  2 - WhatsApp",
    ]

    return menu(listaOpcoes)


def get_info(valueProxy, name=None):
    if int(menuPrincipal()) == 1:
        return get_info_telegram(valueProxy, name)
    return get_info_WhatsApp(name)


########################################################################################################################
# CRIPTOGRAFIA DO configScripts.properties (-e / -d / -r)
########################################################################################################################

def create_file():
    """Cria o .env.json ou completa as chaves que faltam (substitui a antiga migração 'general'/'proxy')."""
    if not os.path.exists(fileX):
        JsonX = json.loads(json.dumps(fileC))
        JsonX["code"] = keepass()
        write_json(fileX, JsonX)
        return JsonX

    JsonV = load_json(fileX)
    alterado = False
    for obj_pai, filhos in fileC.items():
        if obj_pai == "code":
            continue
        destino = JsonV.setdefault(obj_pai, {})
        for obj_filho, valor in filhos.items():
            if obj_filho not in destino:
                destino[obj_filho] = valor
                alterado = True

    if alterado:
        write_json(fileX, JsonV)
    return JsonV


def get_cripto(flag=False):
    JsonX = create_file()
    JsonX["code"] = codeKey or keepass()

    textK0 = [k for obj, campos in JsonX.items() if obj != "code" for k, v in campos.items() if v == flag]

    write_json(fileX, JsonX)
    return textK0, JsonX


def _replace_config_value(contArq, chave, novo_valor):
    """Troca somente o valor da linha 'chave = valor' (antes: replace no arquivo inteiro)."""
    regex = re.compile(rf"(?m)^({re.escape(chave)}\s*=\s*)(.*)$")
    m = regex.search(contArq)
    if not m:
        return contArq, None
    return regex.sub(lambda mm: f"{mm.group(1)}{novo_valor}", contArq, count=1), m.group(2).strip()


def _ask_fields(texto):
    escolhidos = [c.strip() for c in input(texto).split(",") if c.strip()]
    if not escolhidos:
        sys.exit()
    return escolhidos


def create_cripto():
    textoKey, JsonX = get_cripto()
    if not textoKey:
        print("\nNão há campos para criptografar.\n")
        sys.exit()

    with open(CONFIG_FILE, "r") as f:
        contArq = f.read()

    print(f"\nOs seguintes campos podem ser criptografados:\n{', '.join(textoKey)}")
    for crip in _ask_fields("\ninforme quais deseja: "):
        for js, campos in JsonX.items():
            if js != "code" and crip in campos:
                m = re.search(rf"(?m)^{re.escape(crip)}\s*=\s*(.*)$", contArq)
                if not m:
                    continue
                contArq, _ = _replace_config_value(contArq, crip, encrypt(codeKey, m.group(1).strip()))
                campos[crip] = True

    with open(CONFIG_FILE, "w") as f:
        f.write(contArq.rstrip())

    write_json(fileX, JsonX)


def update_crypto(tag):
    pre = 're' if 're' == tag else 'des'
    textoKey, JsonX = get_cripto(flag=True)
    if not textoKey:
        print(f"\nNão há campos para {pre}criptografar.\n")
        sys.exit()

    with open(CONFIG_FILE, "r") as f:
        contArq = f.read().replace("email_from", "mail.from").replace("smtp_server", "smtp.server") \
            .replace("mail_", "mail.")

    print(f"\nOs seguintes campos podem ser {pre}criptografados:\n{', '.join(textoKey)}")
    for crip in _ask_fields("\ninforme quais deseja: "):
        for js, campos in JsonX.items():
            if js != "code" and crip in campos:
                m = re.search(rf"(?m)^{re.escape(crip)}\s*=\s*(.*)$", contArq)
                if not m:
                    continue
                if 'de' == tag:
                    valueC = decrypt(codeKey, m.group(1).strip())
                    campos[crip] = False
                else:
                    valueC = encrypt(codeKey, input(f"\nAgora informe um valor para o campo '{crip}': "))
                contArq, _ = _replace_config_value(contArq, crip, valueC)

    with open(CONFIG_FILE, "w") as f:
        f.write(contArq.rstrip())

    write_json(fileX, JsonX)


########################################################################################################################
# TESTE DE ENVIO (-s / -t)
########################################################################################################################

def multi_input():
    try:
        while True:
            data = input("").split("\n")
            if not data:
                break
            yield data
    except KeyboardInterrupt:
        return


def input_complete(input_list):
    return "--test" in input_list[-1]


def get_input(prompt1, prompt2):
    L = []
    prompt = prompt1
    while True:
        L.append(input(prompt))
        if input_complete(L):
            return "\n".join(L).replace("--test", "").strip()
        prompt = prompt2


def send(msg=False):
    global subject, body, body_teams, listaItemIds, triggerName, hostName, period, color, item_type, triggerid, eventid
    try:
        if msg:
            subject = input("Digite o 'Assunto': ")
            message = get_input("\nDigite a 'Mensagem' terminando com '--test': ", " ")
            triggerid, eventid, color, period, body = message.split('#', 4)
            period = int(period)

            item_type, triggerName, triggerid, hostName, listaItemIds = getTrigger(triggerid)

        else:
            item_type, triggerName, triggerid, hostName, listaItemIds = getTrigger()
            eventid = None
            subject = '<b>testando o envio com o item</b>:'
            color = '00C800'
            period = 3600
            body = f'{triggerName}'

    except ValueError as e:
        report(f"Mensagem fora do padrão triggerid#eventid#cor#período#mensagem ({e})", "WARNING")
        return None

    body = re.sub(r'(\d{4})\.(\d{2})\.(\d{2})', r'\3/\2/\1', body).strip()
    body_teams = body
    body = strip_directives(body)

    return triggerid, item_type, period


def main2(proxy, test=None):
    inicio = time.time()
    dados = send(test)
    if not dados:
        return
    triggerid, item_type, period = dados

    try:
        destino = destinatarios(sys.argv[2])

        if nograph in sys.argv or item_type not in GRAPH_TYPES or not listaItemIds:
            item_type = "1" if nograph in sys.argv else item_type
            get_graph = None
        else:
            get_graph = getgraph(period)

        emails = []
        for x in destino:
            if WHATSAPP_RE.match(x):
                send_whatsapp(x, item_type, get_graph)

            elif TEAMS_URL_RE.search(x):
                send_teams(x, item_type, get_graph)

            elif EMAIL_RE.search(x.lower()):
                emails.append(x)

            else:
                send_telegram(x, item_type, get_graph, triggerid, proxy)

        if emails:
            send_mail(emails, item_type, get_graph)

        total = time.time() - inicio
        print("\nTempo de execução do script: {:.2f}{}\n".format(total if total > 1 else 1000 * total,
                                                                 's' if total > 1 else 'ms'))

    except Exception as msg:
        report(f'{msg}', "WARNING")


def main():
    global auth, codeKey
    JSON = create_file()
    codeKey = JSON['code']
    proxy = getProxy(codeKey)

    parser = argparse.ArgumentParser()
    parser.add_argument('-a', '--infoAll', action="store_true", help="Consult all information")
    parser.add_argument('-e', '--encrypt', action="store_true", help="Encrypt information")
    parser.add_argument('-d', '--decrypt', action="store_true", help="Decrypt information")
    parser.add_argument('-r', '--reEncrypt', action="store_true", help="Re-encrypt information")
    parser.add_argument('-i', '--info', action="store", dest="contact", help="Consult specific user/chat information")
    parser.add_argument('-s', '--send', action="store", dest="destiny", help="Send test")
    parser.add_argument('-t', '--test', action="store", dest="argvs_Environment", help="Send test environment")

    try:
        args, _ = parser.parse_known_args()  # aceita o --nograph
    except SystemExit:
        print("\n")
        raise

    if args.encrypt:
        create_cripto()

    elif args.reEncrypt:
        update_crypto('re')

    elif args.decrypt:
        update_crypto('de')

    elif args.destiny or args.argvs_Environment:
        auth = zbx_token()
        try:
            main2(proxy, True if args.argvs_Environment else None)
        finally:
            logout_api()

    else:
        print(get_info(proxy, args.contact))

    sys.exit()


if __name__ == '__main__':
    main()
