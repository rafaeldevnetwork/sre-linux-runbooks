#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
voip_backup_migration.py - Backup final de um cliente da Plataforma VoIP Legada
(migracao Plataforma VoIP Legada -> Nova Plataforma VoIP).  Roda como root no
servidor Linux do cliente.

Somente biblioteca padrao. O MESMO arquivo roda em Python 2.7 e 3.6+
(os servidores legados usam `python` = 2.7).

Seguranca:
  * a senha do servidor de backup NUNCA vai por argumento de linha de comando;
    vem de BACKUP_SSH_PASS ou de getpass();
  * a senha so existe no ambiente (memoria) dos processos filhos;
  * todo texto passa por mask() antes de ir para o log/stdout.

Uso rapido: veja README.md  (--dry-run | --background | --self-test)
"""

import argparse
import getpass
import os
import posixpath
import re
import io
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback

try:
    from shlex import quote as shquote
except ImportError:  # Python 2
    from pipes import quote as shquote

PY2 = sys.version_info[0] == 2
read_line = raw_input if PY2 else input  # noqa: F821 (input() no Py2 faz eval: nunca usar)


# --- compatibilidade Python 2.7 / 3.x --------------------------------------
def to_text(x):
    """Qualquer valor -> texto unicode."""
    if isinstance(x, bytes):
        return x.decode("utf-8", "replace")
    if isinstance(x, type(u"")):
        return x
    return to_text(str(x))


def to_bytes(x):
    return x if isinstance(x, bytes) else x.encode("utf-8", "replace")


def which(name):
    """Equivalente de shutil.which (nao existe no Python 2)."""
    for d in os.environ.get("PATH", "").split(os.pathsep):
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def emit(text):
    if PY2:
        sys.stdout.write(to_bytes(text) + b"\n")
    else:
        print(text)
    sys.stdout.flush()

# --------------------------------------------------------------------------
# Constantes
# --------------------------------------------------------------------------
LOCAL_REC_DIR = "/var/gravacoes"
MYSQL_OUT_DIR = "/var/lib/mysql-files"
MYSQL_DB = "appdb"
DEFAULT_REMOTE_BASE = "/home/backup_user/voip_backups"
SCAN_DIRS = ["/var/spool/asterisk/monitor", "/tmp", "/home", "/var/www"]
AUDIO_EXTS = (".wav", ".mp3", ".gsm", ".ogg")
PASS_ENV = "BACKUP_SSH_PASS"

# \Z (e .match) no lugar de fullmatch, que nao existe no Python 2
RE_CODIGO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}\Z")
RE_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,254}\Z")
RE_USER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}\Z")
RE_REMOTE_BASE = re.compile(r"/[A-Za-z0-9_./-]{0,254}\Z")
RE_AUTH_ERR = re.compile(r"Permission denied \(|Permission denied, please try again"
                         r"|Authentication failed|Too many authentication failures")
RE_CONN_ERR = re.compile(r"Connection (closed|reset|timed out|refused)|Broken pipe"
                         r"|lost connection|Couldn't|No such file or directory"
                         r"|Host key verification failed", re.I)

SQL_TEMPLATE = r"""SELECT
    'cod_cdr', 'dat_ligacao', 'dat_atendimento', 'dat_termino', 'num_origem',
    'num_destino', 'num_seg_chamada', 'nom_arquivo', 'num_transferencia',
    'cod_operadora', 'cod_funcionario', 'cod_agente', 'num_seg_bilhetado',
    'num_uniqueid', 'tip_chamada', 'nom_resposta', 'cod_tipo_destino',
    'val_tarifa', 'nom_destino', 'bol_tarifado', 'num_seg_tarifado',
    'cod_agente_origem', 'cod_plano_agente', 'val_tarifacao_agente'
UNION ALL
SELECT
    CAST(cod_cdr AS CHAR), CAST(dat_ligacao AS CHAR), CAST(dat_atendimento AS CHAR),
    CAST(dat_termino AS CHAR), num_origem, num_destino, CAST(num_seg_chamada AS CHAR),
    nom_arquivo, CAST(num_transferencia AS CHAR), CAST(cod_operadora AS CHAR),
    CAST(cod_funcionario AS CHAR), CAST(cod_agente AS CHAR), CAST(num_seg_bilhetado AS CHAR),
    num_uniqueid, CAST(tip_chamada AS CHAR), nom_resposta, CAST(cod_tipo_destino AS CHAR),
    CAST(val_tarifa AS CHAR), nom_destino, CAST(bol_tarifado AS CHAR),
    CAST(num_seg_tarifado AS CHAR), CAST(cod_agente_origem AS CHAR),
    CAST(cod_plano_agente AS CHAR), CAST(val_tarifacao_agente AS CHAR)
FROM cdr_custom
INTO OUTFILE '/var/lib/mysql-files/relatorio_completo_@@CODIGO@@.csv'
FIELDS TERMINATED BY ','
ENCLOSED BY '"'
LINES TERMINATED BY '\n';
"""


# --------------------------------------------------------------------------
# Funcoes puras (cobertas pelo --self-test)
# --------------------------------------------------------------------------
def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def sanitize_codigo(value):
    """Valida o codigo do cliente; levanta ValueError se inseguro."""
    value = (value or "").strip()
    if not RE_CODIGO.match(value):
        raise ValueError("codigo_cliente invalido %r: use apenas letras, numeros, '_' ou '-' "
                         "(max. 32, iniciando por letra/numero)" % value)
    return value


def validate_field(kind, value, regex):
    if not regex.match(value or "") or ".." in value:
        raise ValueError("%s invalido: %r" % (kind, value))
    return value


def guess_codigo_from_hostname(hostname):
    """Primeiro token do hostname (separado por . - _), se valido."""
    for token in re.split(r"[.\-_]", hostname or ""):
        if token:
            try:
                return sanitize_codigo(token)
            except ValueError:
                return None
    return None


def csv_path(codigo):
    return "%s/relatorio_completo_%s.csv" % (MYSQL_OUT_DIR, codigo)


def log_path(codigo):
    return "/tmp/voip_backup_%s.log" % codigo


def remote_dir_for(remote_base, codigo):
    return "%s/Backup_gravacoes_%s" % (remote_base.rstrip("/"), codigo)


def build_sql(codigo):
    return SQL_TEMPLATE.replace("@@CODIGO@@", sanitize_codigo(codigo))


def mask(text, secrets=()):
    """Remove senhas conhecidas e padroes chave=valor sensiveis."""
    text = to_text(text)
    for s in sorted(set(to_text(x) for x in secrets if x), key=len, reverse=True):
        text = text.replace(s, u"****")
    return re.sub(r"(?i)\b(BACKUP_SSH_PASS|SSHPASS|password|senha)\s*=\s*\S+",
                  r"\1=****", text)


def parse_ssh_version(text):
    m = re.search(r"OpenSSH_(\d+)\.(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def hostkey_policy(version):
    """accept-new existe a partir do OpenSSH 7.6; antes disso usa 'no'."""
    if version and version >= (7, 6):
        return "accept-new"
    return "no"


def ssh_common_opts(policy, known_hosts):
    return ["-o", "StrictHostKeyChecking=%s" % policy,
            "-o", "UserKnownHostsFile=%s" % known_hosts,
            "-o", "ConnectTimeout=20",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4",
            "-o", "NumberOfPasswordPrompts=1"]


def build_ssh_cmd(prefix, port, opts, target, remote_cmd):
    return list(prefix) + ["ssh", "-p", str(port)] + list(opts) + [target, remote_cmd]


def build_rsync_cmd(prefix, src, dest, port, opts, extra=None):
    ssh_str = " ".join(shquote(x) for x in ["ssh", "-p", str(port)] + list(opts))
    return (list(prefix) + ["rsync", "-ah", "--partial"] + list(extra or []) +
            ["-e", ssh_str, src, dest])


def build_sftp_cmd(prefix, port, opts, target):
    return list(prefix) + ["sftp", "-P", str(port)] + list(opts) + [target]


def sftp_quote(path):
    return '"%s"' % path.replace("\\", "\\\\").replace('"', '\\"')


def plan_sftp(local, remote, local_root, remote_root):
    """Comandos sftp para sincronizar. local/remote: {caminho_relativo: bytes}.
    Pula o que ja esta completo; 'reput' retoma parcial; 'put' para o resto."""
    remote_dirs = set()
    for rel in remote:
        d = posixpath.dirname(rel)
        while d:
            remote_dirs.add(d)
            d = posixpath.dirname(d)
    need_dirs, puts = set(), []
    for rel in sorted(local):
        size, rsz = local[rel], remote.get(rel)
        if rsz == size:
            continue
        d = posixpath.dirname(rel)
        while d:
            if d not in remote_dirs:
                need_dirs.add(d)
            d = posixpath.dirname(d)
        cmd = "reput" if (rsz is not None and rsz < size) else "put"
        puts.append("%s %s %s" % (cmd, sftp_quote(posixpath.join(local_root, rel)),
                                  sftp_quote(posixpath.join(remote_root, rel))))
    mk = ["mkdir %s" % sftp_quote(posixpath.join(remote_root, d))
          for d in sorted(need_dirs, key=lambda x: (x.count("/"), x))]
    return mk + puts


def parse_remote_listing(out):
    res = {}
    for line in (out or "").splitlines():
        m = re.match(r"(.+)\t(\d+)\Z", line.rstrip("\r"))
        if m:
            res[m.group(1)] = int(m.group(2))
    return res


def parse_remote_stats(out):
    found = re.findall(r"^(\d+) (\d+)\s*$", out or "", re.M)
    return (int(found[-1][0]), int(found[-1][1])) if found else None


def remote_stats_cmd(path, maxdepth=None):
    depth = " -maxdepth %d" % maxdepth if maxdepth else ""
    return ("find %s%s -type f -printf '%%s\\n' | awk '{n++; s+=$1} END {print n+0, s+0}'"
            % (shquote(path), depth))


def remote_listing_cmd(path, maxdepth=None):
    depth = " -maxdepth %d" % maxdepth if maxdepth else ""
    return "find %s%s -type f -printf '%%P\\t%%s\\n'" % (shquote(path), depth)


def compare_sizes(label, src, dst):
    """src/dst = (qtd_arquivos, bytes) ou None. Retorna (ok, mensagem)."""
    if dst is None or src is None:
        return False, "ALERTA %s: nao foi possivel obter dados (origem=%s destino=%s)" % (label, src, dst)
    if tuple(src) == tuple(dst):
        return True, "OK %s: %d arquivo(s), %d bytes iguais na origem e no destino" % (label, src[0], src[1])
    return False, ("ALERTA %s: DIVERGENCIA origem=%d arq/%d bytes, destino=%d arq/%d bytes"
                   % (label, src[0], src[1], dst[0], dst[1]))


def run_with_retry(func, retries, wait, log, label, sleep=time.sleep, progressed=None):
    """func() -> (ok, fatal, msg). Retorna "ok", "fatal" ou "exhausted".
    Se progressed() disser que a tentativa que falhou ainda avancou (bytes enviados),
    o contador zera: uma rede instavel que avanca a cada tentativa nao esgota o limite."""
    n = 0
    while True:
        n += 1
        ok, fatal, msg = func()
        if ok:
            return "ok"
        if fatal:
            log.log("%s: erro fatal, sem novas tentativas (%s)" % (label, msg), "ERROR")
            return "fatal"
        if progressed is not None and progressed():
            n = 1
        log.log("%s: tentativa %d/%d falhou (%s)" % (label, n, retries, msg), "WARN")
        if n >= retries:
            return "exhausted"
        log.log("%s: aguardando %ss para tentar de novo" % (label, wait))
        sleep(wait)


def classify(rc, out, check_output=False):
    if RE_AUTH_ERR.search(out or ""):
        return False, True, "falha de autenticacao (senha/usuario?)"
    if rc != 0:
        return False, False, "codigo de saida %s" % rc
    if check_output and RE_CONN_ERR.search(out or ""):
        return False, False, "erro reportado na saida do sftp"
    return True, False, ""


# --- unidades de transferencia, progresso e estado (retomada) ---------------
RE_UNIT_SAFE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,100}\Z")
RE_OUT = re.compile(r"(\d+)\|(.*)\Z")  # saida do rsync --out-format=%l|%n
UNIT_ROOT = u"(arquivos na raiz)"
UNIT_SPECIAL = u"(pastas com nomes especiais)"
PROGRESS_EVERY = 60  # segundos entre linhas de progresso dentro de uma pasta


def group_units(listing):
    """{caminho_relativo: bytes} -> unidades de transferencia (pastas de 1o nivel).
    Cada unidade: {name, mode: 'root'|'dir'|'all', count, bytes}.
    Pastas com nomes fora do padrao seguro vao juntas na unidade 'all' (arvore inteira)."""
    groups, root, special = {}, [0, 0], [0, 0]
    for rel, size in listing.items():
        if "/" not in rel:
            root[0] += 1
            root[1] += size
        else:
            g = groups.setdefault(rel.split("/", 1)[0], [0, 0])
            g[0] += 1
            g[1] += size
    units = []
    if root[0]:
        units.append({"name": UNIT_ROOT, "mode": "root", "count": root[0], "bytes": root[1]})
    for name in sorted(groups):
        cnt, size = groups[name]
        if RE_UNIT_SAFE.match(name) and ".." not in name:
            units.append({"name": name, "mode": "dir", "count": cnt, "bytes": size})
        else:
            special[0] += cnt
            special[1] += size
    if special[0]:
        units.append({"name": UNIT_SPECIAL, "mode": "all", "count": special[0], "bytes": special[1]})
    return units


def fmt_duration(sec):
    sec = int(sec)
    if sec < 60:
        return "<1min"
    h, m = divmod(sec // 60, 60)
    return "%dh%02dmin" % (h, m) if h else "%dmin" % m


def progress_line(done_b, total_b, done_u, total_u, eta=None):
    pct = min(100.0 * done_b / total_b, 100.0) if total_b else 100.0
    if done_b < total_b:
        pct = min(pct, 99.9)  # nunca mostra 100% enquanto ainda falta algo
    filled = int(pct // 5)
    s = ("PROGRESSO [%s%s] %5.1f%% | transferido %s de %s | faltam %s | pastas %d/%d concluidas, %d pendentes"
         % ("#" * filled, "-" * (20 - filled), pct, human(done_b), human(total_b),
            human(max(total_b - done_b, 0)), done_u, total_u, total_u - done_u))
    if eta is not None:
        s += " | ETA ~%s" % fmt_duration(eta)
    return s


class Progress(object):
    """Contabiliza bytes concluidos (pastas inteiras) + bytes em andamento (pasta atual)."""

    def __init__(self, total_bytes, total_units):
        self.total_bytes = total_bytes
        self.total_units = total_units
        self.done_bytes = 0
        self.done_units = 0
        self.cur = 0
        self.cap = 0
        self.sess = 0  # bytes realmente enviados nesta execucao (para ETA)
        self.t0 = time.time()

    def skip_unit(self, nbytes):
        self.done_bytes += nbytes
        self.done_units += 1

    def start_unit(self, nbytes):
        self.cur, self.cap = 0, nbytes

    def add(self, n):
        n = max(min(n, self.cap - self.cur), 0)
        self.cur += n
        self.sess += n

    def finish_unit(self):
        self.done_bytes += self.cap
        self.done_units += 1
        self.cur = self.cap = 0

    def abandon_unit(self):
        self.cur = self.cap = 0

    def eta(self):
        el = time.time() - self.t0
        if self.sess <= 0 or el < 10:
            return None
        return (self.total_bytes - self.done_bytes - self.cur) / (self.sess / el)

    def line(self):
        return progress_line(self.done_bytes + self.cur, self.total_bytes,
                             self.done_units, self.total_units, self.eta())


def state_path(codigo):
    return "/tmp/voip_backup_%s.state" % codigo


def load_state(path, target):
    """Pastas ja concluidas (e conferidas) em execucao anterior para ESTE destino."""
    try:
        with io.open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except (IOError, OSError):
        return set()
    if not lines or lines[0] != u"#target=%s" % to_text(target):
        return set()
    return set(x for x in lines[1:] if x)


def init_state(path, target, names):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(to_bytes(u"#target=%s\n" % to_text(target)))
        for n in sorted(names):
            fh.write(to_bytes(u"%s\n" % to_text(n)))


def save_unit(path, name):
    with open(path, "ab") as fh:
        fh.write(to_bytes(u"%s\n" % to_text(name)))


# --------------------------------------------------------------------------
# Log
# --------------------------------------------------------------------------
class Logger(object):
    def __init__(self, path, secrets=None, echo=True):
        self.path = path
        self.secrets = [s for s in (secrets or []) if s]
        self.echo = echo
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def add_secret(self, s):
        if s:
            self.secrets.append(s)

    def log(self, msg, level="INFO"):
        for line in (to_text(msg).splitlines() or [u""]):
            text = u"%s [%s] %s" % (now(), level, mask(line, self.secrets))
            with open(self.path, "ab") as fh:
                fh.write(to_bytes(text + u"\n"))
            if self.echo:
                emit(text)

    def tail(self, text, n=25, level="INFO"):
        lines = to_text(text or "").splitlines()
        if len(lines) > n:
            self.log("... (%d linhas omitidas)" % (len(lines) - n), level)
        for line in lines[-n:]:
            self.log("  | " + line, level)


# --------------------------------------------------------------------------
# Autenticacao (sshpass -e ou SSH_ASKPASS temporario)
# --------------------------------------------------------------------------
class Auth(object):
    """Context manager. Cria diretorio temporario 0700 com o known_hosts e,
    sem sshpass, o script askpass. Tudo removido no finally (__exit__)."""

    def __init__(self, password):
        self.password = password
        self.prefix = []
        self.env = None
        self.tmpdir = None
        self.known_hosts = None
        self.method = None

    def __enter__(self):
        env = os.environ.copy()
        env[PASS_ENV] = self.password
        self.tmpdir = tempfile.mkdtemp(prefix="voipbkp_")
        os.chmod(self.tmpdir, 0o700)
        self.known_hosts = os.path.join(self.tmpdir, "known_hosts")
        if which("sshpass"):
            env["SSHPASS"] = self.password
            self.prefix = ["sshpass", "-e"]
            self.method = "sshpass -e"
        else:
            askpass = os.path.join(self.tmpdir, "askpass.sh")
            fd = os.open(askpass, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
            with os.fdopen(fd, "w") as fh:
                fh.write('#!/bin/sh\nprintf \'%s\\n\' "$' + PASS_ENV + '"\n')
            os.chmod(askpass, 0o700)
            env["SSH_ASKPASS"] = askpass
            env["SSH_ASKPASS_REQUIRE"] = "force"
            env.setdefault("DISPLAY", ":0")
            self.method = "SSH_ASKPASS"
        self.env = env
        return self

    def __exit__(self, *exc):
        if self.tmpdir:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
        self.password = None
        self.env = None
        return False


def run_cmd(cmd, env=None, input_text=None):
    """Executa sem terminal de controle (necessario p/ SSH_ASKPASS). -> (rc, saida)."""
    devnull = open(os.devnull, "rb") if input_text is None else None
    try:
        p = subprocess.Popen(cmd, env=env, preexec_fn=os.setsid,  # setsid: sem TTY (Py2 e 3)
                             stdin=subprocess.PIPE if input_text is not None else devnull,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out, _ = p.communicate(to_bytes(input_text) if input_text is not None else None)
    except OSError as exc:
        return 127, u"nao foi possivel executar %s: %s" % (cmd[0], to_text(exc))
    finally:
        if devnull is not None:
            devnull.close()
    return p.returncode, to_text(out or b"")


def run_stream(cmd, env, on_line, tail_n=40):
    """Como run_cmd, mas entrega cada linha a on_line(linha) -> True se a consumiu.
    Guarda so as ultimas tail_n linhas NAO consumidas (erros). -> (rc, texto)."""
    devnull = open(os.devnull, "rb")
    tail = []
    try:
        p = subprocess.Popen(cmd, env=env, preexec_fn=os.setsid, stdin=devnull,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for raw in iter(p.stdout.readline, b""):
            line = to_text(raw).rstrip(u"\r\n")
            if not on_line(line):
                tail.append(line)
                if len(tail) > tail_n:
                    del tail[0]
        p.wait()
    except OSError as exc:
        return 127, u"nao foi possivel executar %s: %s" % (cmd[0], to_text(exc))
    finally:
        devnull.close()
    return p.returncode, u"\n".join(tail)


# --------------------------------------------------------------------------
# Utilitarios locais
# --------------------------------------------------------------------------
def local_listing(root):
    """{caminho_relativo_posix: bytes} de arquivos regulares (sem symlinks)."""
    res = {}
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            try:
                rel = to_text(os.path.relpath(full, root).replace(os.sep, "/"))
                res[rel] = os.lstat(full).st_size
            except OSError:
                pass
    return res


def top_listing(root):
    """Como local_listing, mas so os arquivos diretamente em root (sem descer)."""
    res = {}
    for name in os.listdir(root):
        full = os.path.join(root, name)
        if os.path.isfile(full) and not os.path.islink(full):
            try:
                res[to_text(name)] = os.lstat(full).st_size
            except OSError:
                pass
    return res


def dir_stats(root):
    lst = local_listing(root)
    return len(lst), sum(lst.values())


def scan_nonstandard(dirs, exts, exclude):
    """Audios fora de /var/gravacoes. -> lista de (caminho, bytes)."""
    excl = [os.path.realpath(e) for e in exclude]
    found = []
    for base in dirs:
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, files in os.walk(base):
            real = os.path.realpath(dirpath)
            if any(real == e or real.startswith(e + os.sep) for e in excl):
                dirnames[:] = []
                continue
            for name in files:
                if name.lower().endswith(tuple(exts)):
                    full = os.path.join(dirpath, name)
                    try:
                        found.append((full, os.lstat(full).st_size))
                    except OSError:
                        pass
    return found


def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
        n /= 1024.0


# --------------------------------------------------------------------------
# Orquestracao do backup
# --------------------------------------------------------------------------
class Backup(object):
    def __init__(self, cfg, password, log):
        self.cfg = cfg
        self.password = password
        self.log = log
        self.errors = 0
        self.alerts = 0
        self.auth = None
        self.opts = []
        self.use_rsync = False
        c = cfg
        self.target = "%s@%s" % (c["user"], c["host"])
        self.remote_dir = remote_dir_for(c["remote_base"], c["codigo"])

    # -- helpers ---------------------------------------------------------
    def ssh(self, remote_cmd):
        return run_cmd(build_ssh_cmd(self.auth.prefix, self.cfg["port"], self.opts,
                                     self.target, remote_cmd), self.auth.env)

    def retry(self, func, label):
        return run_with_retry(func, self.cfg["retries"], self.cfg["retry_wait"], self.log,
                              label) == "ok"

    # -- passo 1 ---------------------------------------------------------
    def step_mysql(self):
        log, codigo = self.log, self.cfg["codigo"]
        out_csv = csv_path(codigo)
        log.log("PASSO 1: backup MySQL (%s)" % MYSQL_DB)
        if os.path.exists(out_csv):
            log.log("CSV ja existe (%s, %s); pulando exportacao" % (out_csv, human(os.path.getsize(out_csv))))
            return True
        rc, out = run_cmd(["mysql", "-uroot", MYSQL_DB], None, build_sql(codigo))
        if out.strip():
            log.tail(out)
        if rc != 0 or not os.path.exists(out_csv):
            log.log("exportacao falhou (rc=%s). Se o erro citar secure_file_priv, "
                    "confira a variavel no MySQL." % rc, "ERROR")
            self.errors += 1
            return False
        log.log("CSV gerado: %s (%s)" % (out_csv, human(os.path.getsize(out_csv))))
        return True

    # -- passo 2 ---------------------------------------------------------
    def step_prepare(self):
        log = self.log
        log.log("PASSO 2: conexao e preparacao no servidor de backup (%s:%s)"
                % (self.cfg["host"], self.cfg["port"]))
        log.log("autenticacao via %s; host key policy=%s" % (self.auth.method, self.policy))

        def test():
            rc, out = self.ssh("echo conexao_ok")
            ok, fatal, msg = classify(rc, out)
            if ok and "conexao_ok" not in out:
                ok, msg = False, "resposta inesperada"
            if not ok:
                log.tail(out, 5, "WARN")
            return ok, fatal, msg

        if not self.retry(test, "conexao SSH"):
            self.errors += 1
            return False

        def mkdir():
            rc, out = self.ssh("mkdir -p %s" % shquote(self.remote_dir + "/gravacoes"))
            if rc != 0:
                log.tail(out, 5, "WARN")
            return classify(rc, out)

        if not self.retry(mkdir, "mkdir remoto"):
            self.errors += 1
            return False
        log.log("pasta remota pronta: %s/gravacoes" % self.remote_dir)
        return True

    # -- passos 3 e 4 ----------------------------------------------------
    def detect_rsync(self):
        local = which("rsync") is not None
        rc, out = self.ssh("command -v rsync >/dev/null 2>&1 && echo RSYNC_YES || echo RSYNC_NO")
        remote = "RSYNC_YES" in out
        self.use_rsync = local and remote
        self.log.log("rsync local=%s remoto=%s -> metodo: %s"
                     % (local, remote, "rsync" if self.use_rsync else "sftp (fallback)"))

    def server_up(self):
        rc, out = self.ssh("echo conexao_ok")
        ok, fatal, _msg = classify(rc, out)
        return (ok and "conexao_ok" in out), fatal

    def wait_for_server(self, label):
        """Apos esgotar as tentativas: espera o servidor de backup voltar (--max-offline min)."""
        log = self.log
        limit = self.cfg["max_offline"] * 60
        if limit <= 0:
            return False
        up, fatal = self.server_up()
        if up:
            log.log("%s: servidor de backup responde; nova rodada de tentativas" % label)
            return True
        if fatal:
            log.log("%s: falha de autenticacao ao reconectar" % label, "ERROR")
            return False
        log.log("%s: conexao com o servidor de backup caiu; aguardando o retorno por ate %d min "
                "(o que ja foi enviado sera retomado)" % (label, self.cfg["max_offline"]), "WARN")
        deadline = time.time() + limit
        while True:
            time.sleep(min(60, max(10, self.cfg["retry_wait"])))
            up, fatal = self.server_up()
            if up:
                log.log("%s: servidor de backup voltou; retomando de onde parou" % label)
                return True
            if fatal:
                log.log("%s: falha de autenticacao ao reconectar" % label, "ERROR")
                return False
            if time.time() >= deadline:
                log.log("%s: servidor continuou inacessivel por %d min; desistindo"
                        % (label, self.cfg["max_offline"]), "ERROR")
                return False

    def transfer(self, label, local_root, remote_root, single_file=None, top_only=False, on_bytes=None):
        """single_file: so esse arquivo; top_only: so arquivos do 1o nivel (sem subpastas);
        on_bytes(n): chamado com bytes enviados (progresso)."""
        log = self.log
        flag = [False]   # houve avanco desde a ultima falha? (zera o contador de tentativas)
        total = [False]  # houve avanco neste ciclo de tentativas?

        def made_progress():
            r, flag[0] = flag[0], False
            return r

        def advance(n):
            if n > 0:
                flag[0] = total[0] = True
                if on_bytes:
                    on_bytes(n)

        if self.use_rsync:
            src = (local_root.rstrip("/") + "/") if single_file is None else posixpath.join(local_root, single_file)
            dest = "%s:%s/" % (self.target, remote_root)
            extra = ["--timeout=300", "--out-format=%l|%n"] + (["--exclude=*/"] if top_only else [])
            cmd = build_rsync_cmd(self.auth.prefix, src, dest, self.cfg["port"], self.opts, extra)

            def on_line(line):
                m = RE_OUT.match(line)
                if not m:
                    return False
                if not m.group(2).endswith("/"):  # diretorios nao contam bytes
                    advance(int(m.group(1)))
                return True

            def attempt():
                rc, out = run_stream(cmd, self.auth.env, on_line)
                if rc == 24:  # arquivos sumiram durante a copia: inofensivo
                    log.log("%s: aviso rsync 24 (arquivos removidos durante a copia)" % label, "WARN")
                    rc = 0
                if rc != 0:
                    log.tail(out, 15, "WARN")
                return classify(rc, out)
        else:
            def attempt():
                if single_file is not None:
                    local = {to_text(single_file): os.path.getsize(posixpath.join(local_root, single_file))}
                elif top_only:
                    local = top_listing(local_root)
                else:
                    local = local_listing(local_root)
                rc, out = self.ssh("mkdir -p %s" % shquote(remote_root))
                if rc != 0:
                    log.tail(out, 10, "WARN")
                    return classify(rc, out)
                rc, out = self.ssh(remote_listing_cmd(remote_root, 1 if (single_file or top_only) else None))
                if rc != 0:
                    log.tail(out, 10, "WARN")
                    return classify(rc, out)
                remote = parse_remote_listing(out)
                cmds = plan_sftp(local, remote, local_root, remote_root)
                if not cmds:
                    return True, False, ""
                todo = sum(sz for rel, sz in local.items() if remote.get(rel) != sz)
                batch = "\n".join(cmds) + "\nbye\n"
                rc, out = run_cmd(build_sftp_cmd(self.auth.prefix, self.cfg["port"], self.opts,
                                                 self.target), self.auth.env, batch)
                res = classify(rc, out, check_output=True)
                if res[0]:
                    advance(todo)
                else:
                    log.tail(out, 15, "WARN")
                return res

        stalled = 0
        while True:
            total[0] = False
            res = run_with_retry(attempt, self.cfg["retries"], self.cfg["retry_wait"], log, label,
                                 progressed=made_progress)
            if res == "ok":
                return True
            if res == "fatal":
                break
            stalled = 0 if total[0] else stalled + 1
            if stalled >= 3:
                log.log("%s: 3 ciclos seguidos sem avanco; desistindo desta etapa" % label, "ERROR")
                break
            if not self.wait_for_server(label):
                break
        log.log("%s: transferencia FALHOU" % label, "ERROR")
        self.errors += 1
        return False

    # -- passo 3: gravacoes, pasta a pasta, com progresso -----------------
    def verify_unit(self, tag, u):
        """Confere contagem/bytes da pasta no destino. True se bateu (ou nao se aplica)."""
        gdir = self.remote_dir + "/gravacoes"
        if u["mode"] == "dir":
            path, depth = gdir + "/" + u["name"], None
        elif u["mode"] == "root":
            path, depth = gdir, 1
        else:
            return True  # 'all': coberto pela conferencia global do passo 5
        rc, out = self.ssh(remote_stats_cmd(path, depth))
        ok, msg = compare_sizes(tag, (u["count"], u["bytes"]), parse_remote_stats(out) if rc == 0 else None)
        self.log.log(msg, "INFO" if ok else "ALERT")
        if not ok:
            self.alerts += 1
        return ok

    def step_recordings(self):
        log, codigo = self.log, self.cfg["codigo"]
        log.log("PASSO 3: gravacoes - calculando o tamanho total (pode levar alguns segundos)...")
        units = group_units(local_listing(LOCAL_REC_DIR))
        total_b = sum(u["bytes"] for u in units)
        log.log("TOTAL A TRANSFERIR: %d arquivo(s) em %d pasta(s) de 1o nivel, %s (%d bytes)"
                % (sum(u["count"] for u in units), len(units), human(total_b), total_b))
        if not units:
            log.log("nenhuma gravacao em %s" % LOCAL_REC_DIR, "WARN")
            return True
        target_id = "%s:%s" % (self.target, self.remote_dir)
        sp = state_path(codigo)
        names = set(u["name"] for u in units)
        done = set() if self.cfg["ignore_state"] else (load_state(sp, target_id) & names)
        init_state(sp, target_id, done)
        prog = Progress(total_b, len(units))
        for u in units:
            if u["name"] in done:
                prog.skip_unit(u["bytes"])
        if done:
            log.log("RETOMADA: %d pasta(s) ja concluida(s) e conferida(s) em execucao anterior (%s)"
                    % (len(done), sp))
        log.log(prog.line())

        failed, alerted, consec = [], [], 0
        finished = set(done)  # concluidas (antes ou nesta execucao)
        n_units = len(units)
        for idx, u in enumerate(units, 1):
            tag = "[%d/%d] %s" % (idx, n_units, u["name"])
            if u["name"] in done:
                log.log("%s: ja concluida (pulando)" % tag)
                continue
            nxt = [x["name"] for x in units[idx:] if x["name"] not in done][:3]
            log.log("%s: INICIANDO (%d arquivo(s), %s)%s" % (
                tag, u["count"], human(u["bytes"]), " | proximas: " + ", ".join(nxt) if nxt else ""))
            prog.start_unit(u["bytes"])
            last = [time.time()]

            def on_bytes(n, tag=tag, last=last):
                prog.add(n)
                if time.time() - last[0] >= PROGRESS_EVERY:
                    last[0] = time.time()
                    log.log("%s: %s" % (tag, prog.line()))

            gdir = self.remote_dir + "/gravacoes"
            if u["mode"] == "dir":
                ok = self.transfer(tag, posixpath.join(LOCAL_REC_DIR, u["name"]),
                                   gdir + "/" + u["name"], on_bytes=on_bytes)
            else:
                ok = self.transfer(tag, LOCAL_REC_DIR, gdir, top_only=(u["mode"] == "root"),
                                   on_bytes=on_bytes)
            if not ok:
                prog.abandon_unit()
                failed.append(u["name"])
                up, _fatal = self.server_up()
                if not up:
                    log.log("servidor de backup inacessivel: interrompendo as demais pastas", "ERROR")
                    break
                consec += 1
                if consec >= 2:
                    log.log("2 pastas seguidas falharam com o servidor acessivel (problema no destino? "
                            "espaco em disco/permissao?): interrompendo", "ERROR")
                    break
                continue
            consec = 0
            if self.verify_unit(tag, u):
                save_unit(sp, u["name"])
                log.log("%s: CONCLUIDA e conferida (OK)" % tag)
            else:
                alerted.append(u["name"])
                log.log("%s: transferida, mas COM DIVERGENCIA (sera reconferida na proxima execucao)" % tag,
                        "ALERT")
            prog.finish_unit()
            finished.add(u["name"])
            log.log(prog.line())

        concluded = prog.done_units
        log.log("RESUMO GRAVACOES: %d/%d pasta(s) concluida(s)%s" % (
            concluded, n_units, ", %d com divergencia" % len(alerted) if alerted else ""))
        if concluded < n_units:
            pending = [u["name"] for u in units if u["name"] not in finished]
            log.log("PENDENTES (%d): %s%s" % (len(pending), ", ".join(pending[:20]),
                                              " ..." if len(pending) > 20 else ""), "ERROR")
            log.log("Para retomar de onde parou, execute o mesmo comando novamente: as pastas ja "
                    "concluidas sao puladas e a pasta interrompida continua do ponto em que parou.", "ERROR")
            return False
        return True

    # -- passo 5 ---------------------------------------------------------
    def check(self, label, src_stats, remote_path):
        rc, out = self.ssh(remote_stats_cmd(remote_path))
        ok, msg = compare_sizes(label, src_stats, parse_remote_stats(out) if rc == 0 else None)
        self.log.log(msg, "INFO" if ok else "ALERT")
        if not ok:
            self.alerts += 1

    # -- passo 6 ---------------------------------------------------------
    def step_scan(self):
        log = self.log
        log.log("PASSO 6: varredura de audios fora de %s" % LOCAL_REC_DIR)
        found = scan_nonstandard(SCAN_DIRS, AUDIO_EXTS, [LOCAL_REC_DIR])
        if not found:
            log.log("nenhum audio fora do padrao encontrado")
            return
        total = sum(s for _p, s in found)
        log.log("ALERTA: %d audio(s) fora do padrao, %s no total" % (len(found), human(total)), "ALERT")
        per_dir = {}
        for path, size in found:
            d = os.path.dirname(path)
            cnt, tot = per_dir.get(d, (0, 0))
            per_dir[d] = (cnt + 1, tot + size)
        for d, (cnt, tot) in sorted(per_dir.items(), key=lambda kv: -kv[1][1])[:10]:
            log.log("  %s: %d arquivo(s), %s" % (d, cnt, human(tot)))
        self.alerts += 1

    # -- fluxo completo --------------------------------------------------
    def run(self):
        log, codigo = self.log, self.cfg["codigo"]
        log.log("=== Inicio do backup VoIP | cliente=%s ===" % codigo)
        csv_ok = self.step_mysql()
        with Auth(self.password) as auth:
            self.auth = auth
            rc, out = run_cmd(["ssh", "-V"])
            self.policy = hostkey_policy(parse_ssh_version(out))
            self.opts = ssh_common_opts(self.policy, auth.known_hosts)
            if self.step_prepare():
                self.detect_rsync()
                rec_ok = self.step_recordings()
                log.log("PASSO 4: transferencia do CSV")
                csv_sent = csv_ok and self.transfer(
                    "csv", MYSQL_OUT_DIR, self.remote_dir, os.path.basename(csv_path(codigo)))
                log.log("PASSO 5: conferencia de integridade")
                if rec_ok:
                    self.check("gravacoes", dir_stats(LOCAL_REC_DIR), self.remote_dir + "/gravacoes")
                if csv_sent:
                    name = os.path.basename(csv_path(codigo))
                    self.check("csv", (1, os.path.getsize(csv_path(codigo))),
                               self.remote_dir + "/" + name)
        self.step_scan()
        code = 1 if self.errors else (2 if self.alerts else 0)
        log.log("=== Fim: %s (erros=%d, alertas=%d, saida=%d) ==="
                % ({0: "SUCESSO", 1: "COM ERROS", 2: "CONCLUIDO COM ALERTAS"}[code],
                   self.errors, self.alerts, code))
        return code


# --------------------------------------------------------------------------
# Dry-run
# --------------------------------------------------------------------------
def dry_run(cfg, password, log):
    codigo = cfg["codigo"]
    log.log("=== DRY-RUN (somente leitura) | cliente=%s ===" % codigo)
    out_csv = csv_path(codigo)
    if os.path.exists(out_csv):
        log.log("CSV %s JA EXISTE (%s): o passo 1 seria pulado" % (out_csv, human(os.path.getsize(out_csv))))
    else:
        log.log("CSV %s nao existe: o passo 1 exportaria o banco %s" % (out_csv, MYSQL_DB))
    if os.path.isdir(LOCAL_REC_DIR):
        listing = local_listing(LOCAL_REC_DIR)
        n, b = len(listing), sum(listing.values())
        log.log("%s: %d arquivo(s), %s (%d bytes)" % (LOCAL_REC_DIR, n, human(b), b))
        units = group_units(listing)
        log.log("unidades de transferencia (pastas de 1o nivel): %d" % len(units))
        for u in sorted(units, key=lambda x: -x["bytes"])[:5]:
            log.log("  maior: %s (%d arquivo(s), %s)" % (u["name"], u["count"], human(u["bytes"])))
        if cfg["host"] and cfg["user"]:
            tid = "%s@%s:%s" % (cfg["user"], cfg["host"], remote_dir_for(cfg["remote_base"], codigo))
            prev = load_state(state_path(codigo), tid) & set(x["name"] for x in units)
            if prev:
                log.log("retomada: %d pasta(s) ja concluida(s) em execucao anterior" % len(prev))
    else:
        log.log("%s nao existe neste servidor" % LOCAL_REC_DIR, "WARN")
    log.log("mysql local: %s" % (which("mysql") or "NAO ENCONTRADO"))
    local_rsync = which("rsync")
    log.log("rsync local: %s" % (local_rsync or "indisponivel (usaria sftp)"))
    log.log("sshpass local: %s" % (which("sshpass") or "indisponivel (usaria SSH_ASKPASS)"))
    log.log("destino previsto: %s@%s:%s" % (cfg["user"] or "?", cfg["host"] or "?",
                                            remote_dir_for(cfg["remote_base"], codigo)))
    if not cfg["host"]:
        log.log("host nao informado: teste de conectividade pulado")
        return 0
    try:
        socket.create_connection((cfg["host"], cfg["port"]), timeout=10).close()
        log.log("porta TCP %s:%s acessivel" % (cfg["host"], cfg["port"]))
    except (socket.error, OSError, IOError) as exc:
        log.log("porta TCP %s:%s INACESSIVEL: %s" % (cfg["host"], cfg["port"], exc), "ERROR")
        return 1
    if not password or not cfg["user"]:
        log.log("sem usuario/senha: teste SSH e rsync remoto pulados")
        return 0
    with Auth(password) as auth:
        rc, out = run_cmd(["ssh", "-V"])
        policy = hostkey_policy(parse_ssh_version(out))
        opts = ssh_common_opts(policy, auth.known_hosts)
        target = "%s@%s" % (cfg["user"], cfg["host"])
        remote_cmd = ("echo conexao_ok; command -v rsync >/dev/null 2>&1 && echo RSYNC_YES || echo RSYNC_NO; "
                      "test -d %s && echo DIR_EXISTE || echo DIR_NAO_EXISTE"
                      % shquote(remote_dir_for(cfg["remote_base"], codigo)))
        rc, out = run_cmd(build_ssh_cmd(auth.prefix, cfg["port"], opts, target, remote_cmd), auth.env)
        if "conexao_ok" not in out:
            log.log("SSH FALHOU (rc=%s)" % rc, "ERROR")
            log.tail(out, 8, "ERROR")
            return 1
        log.log("SSH autenticado com sucesso (%s)" % auth.method)
        log.log("rsync remoto: %s" % ("disponivel" if "RSYNC_YES" in out else "indisponivel (usaria sftp)"))
        log.log("pasta de destino: %s" % ("ja existe" if "DIR_EXISTE" in out else "ainda nao existe"))
        log.log("metodo previsto: %s" % ("rsync" if local_rsync and "RSYNC_YES" in out else "sftp"))
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser():
    p = argparse.ArgumentParser(description="Backup final de cliente da Plataforma VoIP Legada "
                                            "(gravacoes + CDR) para servidor de backup.")
    p.add_argument("--codigo", help="codigo do cliente (padrao: inferido do hostname, com confirmacao)")
    p.add_argument("--dry-run", action="store_true", help="somente leitura; nada e exportado/criado/transferido")
    p.add_argument("--background", action="store_true", help="coleta dados e roda o backup em segundo plano")
    p.add_argument("--self-test", action="store_true", help="testes internos (sem rede/MySQL)")
    p.add_argument("--host", help="IP/host do servidor de backup")
    p.add_argument("--port", type=int, default=22, help="porta SSH (padrao 22)")
    p.add_argument("--user", help="usuario SSH no servidor de backup")
    p.add_argument("--remote-base", default=DEFAULT_REMOTE_BASE,
                   help="diretorio base remoto (padrao %s)" % DEFAULT_REMOTE_BASE)
    p.add_argument("--retries", type=int, default=5, help="tentativas em queda de rede (padrao 5)")
    p.add_argument("--retry-wait", type=int, default=30, help="segundos entre tentativas (padrao 30)")
    p.add_argument("--max-offline", type=int, default=60,
                   help="minutos aguardando o servidor de backup voltar apos uma queda (padrao 60; 0 desliga)")
    p.add_argument("--ignore-state", action="store_true",
                   help="ignora o estado de execucoes anteriores (reenvia/reconfere todas as pastas)")
    p.add_argument("--_worker", action="store_true", help=argparse.SUPPRESS)
    return p


def ask(prompt, default=None):
    raw = read_line(prompt).strip()
    return raw or default


def resolve_codigo(args):
    if args.codigo:
        return sanitize_codigo(args.codigo)
    guess = guess_codigo_from_hostname(socket.gethostname())
    while True:
        if guess:
            raw = ask("Codigo do cliente [%s] (Enter confirma, ou digite outro): " % guess, guess)
        else:
            raw = ask("Codigo do cliente: ")
        try:
            return sanitize_codigo(raw)
        except ValueError as exc:
            print(exc)
            guess = None


def collect_cfg(args, need_network):
    """Valida/pergunta os dados nao secretos. need_network=False so valida o que veio."""
    cfg = {"codigo": resolve_codigo(args), "port": args.port, "retries": args.retries,
           "retry_wait": args.retry_wait, "max_offline": max(args.max_offline, 0),
           "ignore_state": args.ignore_state,
           "remote_base": validate_field("remote-base", args.remote_base.rstrip("/") or "/", RE_REMOTE_BASE)}
    host = args.host or (ask("IP/host do servidor de backup%s: " % ("" if need_network else " (Enter pula)"))
                         if sys.stdin.isatty() else None)
    user = args.user
    if host and not user and sys.stdin.isatty():
        user = ask("Usuario SSH: ")
    if not 1 <= cfg["port"] <= 65535:
        raise ValueError("porta invalida")
    cfg["host"] = validate_field("host", host, RE_HOST) if host else None
    cfg["user"] = validate_field("usuario", user, RE_USER) if user else None
    if need_network and not (cfg["host"] and cfg["user"]):
        raise ValueError("host e usuario sao obrigatorios")
    return cfg


def get_password(prompt_ok=True, optional=False):
    pw = os.environ.get(PASS_ENV)
    if pw:
        return pw
    if not prompt_ok:
        return None
    pw = getpass.getpass("Senha SSH do servidor de backup%s: " % (" (Enter pula)" if optional else ""))
    return pw or None


def acquire_lock(codigo):
    import fcntl  # so existe em Linux; importado aqui para o self-test rodar em qualquer SO
    fh = open("/tmp/voip_backup_%s.lock" % codigo, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (IOError, OSError):
        return None
    return fh


def start_background(cfg, password):
    path = log_path(cfg["codigo"])
    Logger(path, echo=False)  # garante 0600 antes de redirecionar
    log_fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    argv = [sys.executable, os.path.abspath(__file__), "--_worker",
            "--codigo", cfg["codigo"], "--host", cfg["host"], "--user", cfg["user"],
            "--port", str(cfg["port"]), "--remote-base", cfg["remote_base"],
            "--retries", str(cfg["retries"]), "--retry-wait", str(cfg["retry_wait"]),
            "--max-offline", str(cfg["max_offline"])]
    if cfg["ignore_state"]:
        argv.append("--ignore-state")
    env = os.environ.copy()
    env[PASS_ENV] = password  # somente em memoria do filho; nunca em argv
    devnull = open(os.devnull, "rb")
    proc = subprocess.Popen(argv, env=env, stdin=devnull, stdout=log_fd,
                            stderr=subprocess.STDOUT, preexec_fn=os.setsid, close_fds=True)
    os.close(log_fd)
    devnull.close()
    print("Backup iniciado em segundo plano. PID: %d" % proc.pid)
    print("Acompanhe com: tail -f %s" % path)
    return 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.self_test:
        return self_test()
    try:
        if args._worker:
            cfg = collect_cfg(args, True)
            password = get_password(prompt_ok=False)
            log = Logger(log_path(cfg["codigo"]), [password], echo=False)
            if not password:
                log.log("senha ausente no ambiente (%s)" % PASS_ENV, "ERROR")
                return 1
            lock = acquire_lock(cfg["codigo"])
            if lock is None:
                log.log("ja existe outra execucao para este cliente (lock)", "ERROR")
                return 1
            try:
                return Backup(cfg, password, log).run()
            except Exception:
                log.log(traceback.format_exc(), "ERROR")
                return 1
        if args.dry_run:
            cfg = collect_cfg(args, False)
            password = get_password(optional=True) if cfg["host"] and cfg["user"] else None
            log = Logger(log_path(cfg["codigo"]), [password], echo=True)
            return dry_run(cfg, password, log)
        cfg = collect_cfg(args, True)
        password = get_password()
        if not password:
            print("Senha nao informada.")
            return 1
        if args.background:
            return start_background(cfg, password)
        log = Logger(log_path(cfg["codigo"]), [password], echo=True)
        lock = acquire_lock(cfg["codigo"])
        if lock is None:
            log.log("ja existe outra execucao para este cliente (lock)", "ERROR")
            return 1
        return Backup(cfg, password, log).run()
    except ValueError as exc:
        print("Erro: %s" % exc)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nInterrompido.")
        return 1


# --------------------------------------------------------------------------
# Self-test
# --------------------------------------------------------------------------
def self_test():
    results = []

    def check(name, cond):
        results.append((name, bool(cond)))
        print("[%s] %s" % ("OK" if cond else "FALHA", name))

    def raises(fn, *a):
        try:
            fn(*a)
        except ValueError:
            return True
        return False

    # 1. sanitizacao
    for good in ("12345", "cli_01", "ABC-9", "a", "x" * 32):
        check("codigo valido %r" % good, sanitize_codigo(good) == good)
    for bad in ("", " ", "../x", "a b", "a;b", "$(id)", "-x", "a/b", "x" * 33,
                "a\nb", "a`b`", "a|b", "a&b", "é1", "a\\b"):
        check("codigo invalido %r" % bad, raises(sanitize_codigo, bad))
    check("espacos/newline nas pontas sao removidos", sanitize_codigo(" a1\n") == "a1")
    check("hostname ABC123-voip -> ABC123", guess_codigo_from_hostname("ABC123-voip") == "ABC123")
    check("hostname cliente01.dominio -> cliente01", guess_codigo_from_hostname("cliente01.dominio") == "cliente01")
    check("hostname vazio -> None", guess_codigo_from_hostname("") is None)
    check("host invalido (;)", raises(validate_field, "host", "a;b", RE_HOST))
    check("remote-base invalida (..)", raises(validate_field, "rb", "/a/../b", RE_REMOTE_BASE))
    check("remote-base padrao valida", validate_field("rb", DEFAULT_REMOTE_BASE, RE_REMOTE_BASE))

    # 2. query SQL
    cols = ["cod_cdr", "dat_ligacao", "dat_atendimento", "dat_termino", "num_origem", "num_destino",
            "num_seg_chamada", "nom_arquivo", "num_transferencia", "cod_operadora", "cod_funcionario",
            "cod_agente", "num_seg_bilhetado", "num_uniqueid", "tip_chamada", "nom_resposta",
            "cod_tipo_destino", "val_tarifa", "nom_destino", "bol_tarifado", "num_seg_tarifado",
            "cod_agente_origem", "cod_plano_agente", "val_tarifacao_agente"]
    plain = {"num_origem", "num_destino", "nom_arquivo", "num_uniqueid", "nom_resposta", "nom_destino"}
    exprs = [c if c in plain else "CAST(%s AS CHAR)" % c for c in cols]
    expected = ("SELECT " + ", ".join("'%s'" % c for c in cols) + " UNION ALL SELECT " + ", ".join(exprs) +
                " FROM cdr_custom INTO OUTFILE '/var/lib/mysql-files/relatorio_completo_ACME01.csv'"
                " FIELDS TERMINATED BY ',' ENCLOSED BY '\"' LINES TERMINATED BY '\\n';")
    sql = build_sql("ACME01")
    check("query SQL exata (normalizada)", " ".join(sql.split()) == expected)
    check("query SQL sem placeholder", "@@" not in sql and "ACME01" in sql)
    check("query SQL rejeita codigo inseguro", raises(build_sql, "a';drop"))

    # 3. comandos de transferencia
    opts = ["-o", "StrictHostKeyChecking=no"]
    check("rsync cmd", build_rsync_cmd(["sshpass", "-e"], "/var/gravacoes/", "u@h:/r/gravacoes/", 2222, opts) ==
          ["sshpass", "-e", "rsync", "-ah", "--partial", "-e", "ssh -p 2222 -o StrictHostKeyChecking=no",
           "/var/gravacoes/", "u@h:/r/gravacoes/"])
    check("sftp cmd", build_sftp_cmd([], 22, opts, "u@h") ==
          ["sftp", "-P", "22", "-o", "StrictHostKeyChecking=no", "u@h"])
    check("sftp cmd sem -b (usa stdin)", "-b" not in build_sftp_cmd([], 22, opts, "u@h"))
    check("ssh cmd", build_ssh_cmd([], 22, opts, "u@h", "ls") ==
          ["ssh", "-p", "22", "-o", "StrictHostKeyChecking=no", "u@h", "ls"])
    plan = plan_sftp({"a.wav": 10, "d1/b.wav": 20, "d1/d2/c.wav": 5, "ok.wav": 7},
                     {"ok.wav": 7, "a.wav": 4}, "/var/gravacoes", "/r/gravacoes")
    check("plano sftp (mkdir, reput, put, pula completos)", plan == [
        'mkdir "/r/gravacoes/d1"', 'mkdir "/r/gravacoes/d1/d2"',
        'reput "/var/gravacoes/a.wav" "/r/gravacoes/a.wav"',
        'put "/var/gravacoes/d1/b.wav" "/r/gravacoes/d1/b.wav"',
        'put "/var/gravacoes/d1/d2/c.wav" "/r/gravacoes/d1/d2/c.wav"'])
    check("sftp_quote escapa aspas", sftp_quote('a"b') == '"a\\"b"')
    check("parse listagem remota", parse_remote_listing("banner\nd/a.wav\t12\nx\t0\n") == {"d/a.wav": 12, "x": 0})
    check("parse stats remoto", parse_remote_stats("Welcome\n3 1024\n") == (3, 1024))
    check("ssh >=7.6 -> accept-new", hostkey_policy(parse_ssh_version("OpenSSH_8.0p1, OpenSSL")) == "accept-new" and
          hostkey_policy(parse_ssh_version("OpenSSH_7.6p1")) == "accept-new")
    check("ssh <7.6 -> no", hostkey_policy(parse_ssh_version("OpenSSH_7.4p1")) == "no" and
          hostkey_policy(parse_ssh_version("OpenSSH_5.3p1")) == "no")
    check("ssh ilegivel -> no", hostkey_policy(parse_ssh_version("???")) == "no")
    check("destino remoto", remote_dir_for("/home/backup_user/voip_backups/", "X1") ==
          "/home/backup_user/voip_backups/Backup_gravacoes_X1")

    # 4. mascaramento / log
    senha = "Xq7Lm-4vRz9!"
    check("mask remove senha", senha not in mask("login com %s ok" % senha, [senha]))
    check("mask remove chave=valor", senha not in mask("BACKUP_SSH_PASS=%s" % senha) and
          senha not in mask("password=%s" % senha))
    tmp = tempfile.mkdtemp(prefix="bkptest_")
    try:
        lp = os.path.join(tmp, "t.log")
        lg = Logger(lp, [senha], echo=False)
        lg.log("tentando com %s e BACKUP_SSH_PASS=%s" % (senha, senha))
        content = io.open(lp, encoding="utf-8").read()
        check("log nao contem senha", senha not in content and "****" in content)
        if os.name == "posix":
            check("log com permissao 600", (os.stat(lp).st_mode & 0o777) == 0o600)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 5. comparacao de tamanhos
    check("compare OK", compare_sizes("g", (3, 100), (3, 100))[0])
    ok, msg = compare_sizes("g", (3, 100), (2, 100))
    check("compare ALERTA (qtd)", (not ok) and msg.startswith("ALERTA"))
    check("compare ALERTA (bytes)", not compare_sizes("g", (3, 100), (3, 99))[0])
    check("compare ALERTA (sem dado)", compare_sizes("g", (3, 100), None)[1].startswith("ALERTA"))

    # 6. retentativas
    class FakeLog(object):
        def __init__(self):
            self.lines = []

        def log(self, m, level="INFO"):
            self.lines.append(m)

    sleeps, calls = [], []

    def flaky():
        calls.append(1)
        return (len(calls) >= 3), False, "x"
    check("retry sucede na 3a tentativa", run_with_retry(flaky, 5, 30, FakeLog(), "t", sleeps.append) == "ok"
          and len(calls) == 3 and sleeps == [30, 30])
    calls2 = []
    check("retry esgota 5 tentativas", run_with_retry(lambda: (calls2.append(1) or False, False, "x"),
                                                      5, 30, FakeLog(), "t", lambda s: None) == "exhausted"
          and len(calls2) == 5)
    calls3 = []
    check("retry aborta em erro fatal", run_with_retry(lambda: (calls3.append(1) or False, True, "auth"),
                                                       5, 30, FakeLog(), "t", lambda s: None) == "fatal"
          and len(calls3) == 1)
    # rede instavel que avanca a cada tentativa: 8 quedas seguidas com retries=3 e ainda conclui
    calls4 = []

    def drops_but_advances():
        calls4.append(1)
        return len(calls4) > 8, False, "queda"
    check("retry zera contador quando ha avanco (8 quedas, limite 3)",
          run_with_retry(drops_but_advances, 3, 30, FakeLog(), "t", lambda s: None,
                         progressed=lambda: True) == "ok" and len(calls4) == 9)
    calls5 = []
    check("retry sem avanco continua limitado",
          run_with_retry(lambda: (calls5.append(1) or False, False, "x"), 3, 30, FakeLog(), "t",
                         lambda s: None, progressed=lambda: False) == "exhausted" and len(calls5) == 3)

    # 7. unidades, progresso, estado (retomada)
    lst = {"a.wav": 10, "2023-01/x.wav": 100, "2023-01/d/y.wav": 50, "2023-02/z.wav": 200,
           "pasta com espaco/w.wav": 7, u"\u00e7/q.wav": 3, "..x/e.wav": 1}
    units = group_units(lst)
    names = [u["name"] for u in units]
    check("group_units: raiz + pastas ordenadas + especiais",
          names == [UNIT_ROOT, "2023-01", "2023-02", UNIT_SPECIAL])
    byname = dict((u["name"], u) for u in units)
    check("group_units: contagem/bytes por pasta",
          (byname["2023-01"]["count"], byname["2023-01"]["bytes"]) == (2, 150) and
          (byname[UNIT_ROOT]["count"], byname[UNIT_ROOT]["bytes"]) == (1, 10) and
          (byname[UNIT_SPECIAL]["count"], byname[UNIT_SPECIAL]["bytes"], byname[UNIT_SPECIAL]["mode"]) == (3, 11, "all"))
    check("group_units: soma total preservada", sum(u["bytes"] for u in units) == sum(lst.values()))
    check("group_units: vazio", group_units({}) == [])
    check("fmt_duration", fmt_duration(30) == "<1min" and fmt_duration(300) == "5min" and fmt_duration(4900) == "1h21min")
    pl = progress_line(50, 200, 1, 4)
    check("progress_line 25%", "25.0%" in pl and "pastas 1/4 concluidas, 3 pendentes" in pl and "[#####" in pl)
    check("progress_line 100% / total 0", "100.0%" in progress_line(200, 200, 4, 4) and "100.0%" in progress_line(0, 0, 0, 0))
    check("progress_line nunca passa de 100%", "100.0%" in progress_line(300, 200, 4, 4))
    check("progress_line nao mostra 100% com bytes pendentes", "99.9%" in progress_line(1999, 2000, 4, 5))
    pg = Progress(1000, 4)
    pg.skip_unit(300)
    pg.start_unit(400)
    pg.add(150)
    pg.add(999)  # excesso e limitado ao tamanho da pasta
    check("Progress limita bytes da pasta atual", pg.cur == 400 and pg.done_bytes == 300)
    pg.finish_unit()
    check("Progress finish_unit", pg.done_bytes == 700 and pg.done_units == 2 and pg.cur == 0)
    pg.start_unit(300)
    pg.add(100)
    pg.abandon_unit()
    check("Progress abandon_unit descarta parcial", pg.done_bytes == 700 and pg.cur == 0 and pg.done_units == 2)
    check("rsync cmd com progresso/timeout/exclude", build_rsync_cmd([], "/s/", "u@h:/d/", 22, opts,
          ["--timeout=300", "--out-format=%l|%n", "--exclude=*/"]) ==
          ["rsync", "-ah", "--partial", "--timeout=300", "--out-format=%l|%n", "--exclude=*/",
           "-e", "ssh -p 22 -o StrictHostKeyChecking=no", "/s/", "u@h:/d/"])
    mo = RE_OUT.match("1234|2023-01/x.wav")
    check("parse saida rsync", mo and int(mo.group(1)) == 1234 and mo.group(2) == "2023-01/x.wav" and
          RE_OUT.match("rsync: connection unexpectedly closed (0 bytes)") is None)
    check("remote_stats_cmd maxdepth", "-maxdepth 1" in remote_stats_cmd("/a", 1) and "-maxdepth" not in remote_stats_cmd("/a"))
    tmp2 = tempfile.mkdtemp(prefix="bkptest_")
    try:
        sp = os.path.join(tmp2, "s.state")
        init_state(sp, "u@h:/r", ["a", "b"])
        save_unit(sp, "c")
        check("estado: grava e le", load_state(sp, "u@h:/r") == set(["a", "b", "c"]))
        check("estado: outro destino e ignorado", load_state(sp, "u@h2:/r") == set())
        check("estado: arquivo ausente", load_state(os.path.join(tmp2, "nao.state"), "x") == set())
        if os.name == "posix":
            check("estado com permissao 600", (os.stat(sp).st_mode & 0o777) == 0o600)
        os.mkdir(os.path.join(tmp2, "rec"))
        for rel, data in (("a.wav", b"12345"), ("p1/b.wav", b"123"), ("p1/s/c.wav", b"1")):
            full = os.path.join(tmp2, "rec", rel.replace("/", os.sep))
            if not os.path.isdir(os.path.dirname(full)):
                os.makedirs(os.path.dirname(full))
            with open(full, "wb") as fh:
                fh.write(data)
        check("local_listing", local_listing(os.path.join(tmp2, "rec")) == {"a.wav": 5, "p1/b.wav": 3, "p1/s/c.wav": 1})
        check("top_listing so 1o nivel", top_listing(os.path.join(tmp2, "rec")) == {"a.wav": 5})
    finally:
        shutil.rmtree(tmp2, ignore_errors=True)
    check("classify auth fatal", classify(255, "Permission denied, please try again.")[1])
    check("classify rc!=0 nao fatal", classify(30, "timeout") == (False, False, "codigo de saida 30"))
    check("classify sftp conexao caiu", not classify(0, "Connection closed", True)[0])

    failed = [n for n, ok in results if not ok]
    print("\n%d teste(s), %d falha(s)" % (len(results), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
