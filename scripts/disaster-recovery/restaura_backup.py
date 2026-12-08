#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Restauracao geral de backup do sistema (RGBS) em hosts Linux (CentOS/RHEL).

Requer Python 3.6+.

AVISO: OPERACAO DESTRUTIVA. Executar como root, apenas no host a restaurar.
O script, nesta ordem:

  1. localiza os pacotes ``*-INCREMT.tar.bz2`` e ``*-FULL.tar.bz2`` em BASE_DIR;
  2. executa TRUNCATE em todas as tabelas dos bancos da aplicacao;
  3. extrai o pacote incremental e importa os dumps ``<banco>.sql.gz``;
  4. reinicia o servico da aplicacao e remove registros duplicados;
  5. extrai o pacote FULL e sobrescreve configuracoes do sistema (iptables,
     fail2ban, crontab), scripts da aplicacao e pastas de uploads (que sao
     esvaziadas antes da copia).

Nao ha backup previo nem confirmacao interativa. Use ``--dry-run`` para
simular: todos os comandos e operacoes de arquivo sao apenas logados.

Variaveis de ambiente lidas (veja ``.env.example``; todas opcionais):
  RGBS_DB_USER, RGBS_BASE_DIR, RGBS_DB_APP, RGBS_DB_USERS, RGBS_APP_SERVICE,
  RGBS_APP_SCRIPTS_DIR, RGBS_UPLOADS_ANUNCIOS_DIR, RGBS_UPLOADS_MUSICAS_DIR,
  RGBS_WEB_OWNER, RGBS_DEDUP_TABLE, RGBS_DEDUP_PK, RGBS_DEDUP_KEY.

Codigos de saida: 0 sucesso; 1 falha (qualquer erro); 130 interrompido (Ctrl+C);
2 argumentos invalidos (argparse).
"""

import argparse
import glob
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
from typing import BinaryIO, List, Optional, Sequence, Tuple

# =====================================================================
# CONFIGURACAO (via variaveis de ambiente; veja .env.example)
# Defaults genericos: ajuste para o ambiente real antes de executar.
# =====================================================================
DB_USER = os.environ.get("RGBS_DB_USER", "restore_user")
BASE_DIR = os.environ.get("RGBS_BASE_DIR", "/usr/src/restore")

# Bancos de dados da aplicacao (o nome do dump .sql.gz = nome do banco)
DB_APP = os.environ.get("RGBS_DB_APP", "appdb")
DB_USERS = os.environ.get("RGBS_DB_USERS", "appdb_users")

# Servico systemd da aplicacao e pasta de scripts da aplicacao
APP_SERVICE = os.environ.get("RGBS_APP_SERVICE", "app-service")
APP_SCRIPTS_DIR = os.environ.get("RGBS_APP_SCRIPTS_DIR", "/opt/app-scripts")

# Pastas de uploads e dono/grupo aplicado apos a copia
UPLOADS_ANUNCIOS_DIR = os.environ.get(
    "RGBS_UPLOADS_ANUNCIOS_DIR", "/var/www/html/app/public/uploads/anuncios/"
)
UPLOADS_MUSICAS_DIR = os.environ.get(
    "RGBS_UPLOADS_MUSICAS_DIR", "/var/www/html/app/public/uploads/musicas/"
)
WEB_OWNER = os.environ.get("RGBS_WEB_OWNER", "nginx:nginx")

# Tabela de agentes/ramais usada na remocao de duplicados
DEDUP_TABLE = os.environ.get("RGBS_DEDUP_TABLE", "agent_extensions")
DEDUP_PK = os.environ.get("RGBS_DEDUP_PK", "agent_extension_id")
DEDUP_KEY = os.environ.get("RGBS_DEDUP_KEY", "extension_number")
# =====================================================================

# Permissao dos scripts restaurados: dono rwx, grupo r-x, outros sem acesso.
# (o original usava 0o777, gravavel por qualquer usuario)
SCRIPT_MODE = 0o750
IPTABLES_SCRIPT = "/etc/init.d/iptables.sh"

# Subpasta, dentro de BASE_DIR, onde o pacote incremental extrai os dumps.
BACKUP_SOURCES_SUBDIR = "home/backup/sources"

# Identificadores que entram concatenados em SQL: somente letras, numeros e "_".
SQL_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_]+$")

logger = logging.getLogger("restaura_backup")


class RestauraError(Exception):
    """Falha controlada da restauracao; interrompe o processo com exit code 1."""


def validar_identificadores_sql() -> None:
    """Valida os identificadores que sao concatenados em consultas SQL.

    Por que: com a parametrizacao via ambiente, nomes de banco/tabela/coluna
    deixaram de ser constantes de codigo e poderiam injetar SQL.
    """
    identificadores = {
        "RGBS_DB_APP": DB_APP,
        "RGBS_DB_USERS": DB_USERS,
        "RGBS_DEDUP_TABLE": DEDUP_TABLE,
        "RGBS_DEDUP_PK": DEDUP_PK,
        "RGBS_DEDUP_KEY": DEDUP_KEY,
    }
    for nome, valor in identificadores.items():
        # fullmatch: "$" sozinho aceitaria um "\n" no final do valor.
        if not SQL_IDENTIFIER_RE.fullmatch(valor):
            raise RestauraError(
                "Valor invalido para %s: use apenas letras, numeros e '_'." % nome
            )


def _formatar_comando(cmd_list: Sequence[str]) -> str:
    """Formata um comando para log, com quoting de shell."""
    return " ".join(shlex.quote(parte) for parte in cmd_list)


def run_command(
    cmd_list: List[str],
    stdin_file: Optional[BinaryIO] = None,
    ignorar_erros: bool = False,
    *,
    dry_run: bool,
) -> str:
    """Executa um comando do SO e devolve o stdout como texto (str).

    Por que capturar stdout/stderr: o codigo de retorno sozinho nao diz o que
    falhou; o stderr vai para o log. Com ``ignorar_erros=True`` uma falha vira
    apenas aviso (usado na importacao ``mysql -f`` e no restart do fail2ban).
    Em ``dry_run`` o comando e apenas logado e devolve string vazia.

    Raises:
        RestauraError: comando inexistente ou com retorno != 0 (sem ignorar_erros).
    """
    if dry_run:
        logger.info("[DRY-RUN] executaria: %s", _formatar_comando(cmd_list))
        return ""

    try:
        process = subprocess.run(
            cmd_list,
            stdin=stdin_file,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        raise RestauraError(
            "Comando nao encontrado ou nao executavel (esperado: Linux/CentOS): %s" % exc
        ) from exc

    if process.returncode != 0:
        stderr = (process.stderr or "").strip()
        if ignorar_erros:
            logger.warning(
                "Comando retornou erro, mas a execucao foi forcada a continuar: %s",
                _formatar_comando(cmd_list),
            )
            logger.warning("Detalhes do log: %s", stderr)
        else:
            logger.error("Falha ao executar: %s", _formatar_comando(cmd_list))
            logger.error("Detalhes: %s", stderr)
            raise RestauraError("A automacao foi interrompida para evitar contratempos.")

    return process.stdout or ""


def get_mysql_auth() -> List[str]:
    """Argumentos de autenticacao do cliente mysql (senha via ~/.my.cnf ou socket)."""
    return ["-u", DB_USER]


def truncate_database(db_name: str, *, dry_run: bool) -> None:
    """Esvazia (TRUNCATE) todas as tabelas base de um banco.

    FOREIGN_KEY_CHECKS e desligado durante a limpeza e religado no ``finally``,
    inclusive se algum TRUNCATE falhar. Em ``dry_run`` a listagem de tabelas e
    simulada como vazia, entao nenhum TRUNCATE e emitido.
    """
    logger.info("Iniciando limpeza (TRUNCATE) focada no banco: %s...", db_name)
    auth = get_mysql_auth()

    try:
        run_command(
            ["mysql"] + auth + ["-e", "SET GLOBAL FOREIGN_KEY_CHECKS = 0;"],
            dry_run=dry_run,
        )

        query_busca_tabelas = (
            "SELECT table_name FROM information_schema.tables WHERE table_schema='"
            + db_name
            + "' AND table_type='BASE TABLE';"
        )
        output = run_command(
            ["mysql"] + auth + ["-Nse", query_busca_tabelas], dry_run=dry_run
        )
        if dry_run:
            logger.info(
                "[DRY-RUN] listagem de tabelas de %s simulada como vazia; "
                "nenhum TRUNCATE sera emitido.",
                db_name,
            )

        tables = [t.strip() for t in output.split("\n") if t.strip()]

        for table in tables:
            query_truncate = "TRUNCATE TABLE " + db_name + "." + table + ";"
            run_command(["mysql"] + auth + ["-e", query_truncate], dry_run=dry_run)

        check_query = (
            "SELECT table_rows FROM information_schema.tables WHERE table_schema='"
            + db_name
            + "' AND table_type='BASE TABLE';"
        )
        rows_output = run_command(
            ["mysql"] + auth + ["-Nse", check_query], dry_run=dry_run
        )

        total_rows = 0
        for r in rows_output.split():
            if r.isdigit():
                total_rows += int(r)

        if dry_run:
            logger.info("[DRY-RUN] verificacao de tabelas vazias de %s pulada.", db_name)
        elif total_rows == 0:
            logger.info(
                "O TRUNCATE no banco %s foi finalizado e todas as tabelas estao vazias.",
                db_name,
            )
        else:
            logger.warning("O banco %s ainda possui dados nas tabelas!", db_name)

    finally:
        run_command(
            ["mysql"] + auth + ["-e", "SET GLOBAL FOREIGN_KEY_CHECKS = 1;"],
            dry_run=dry_run,
        )


def validar_pasta_limpeza(caminho_pasta: str) -> None:
    """Recusa caminhos perigosos para limpeza: vazio, relativo ou a raiz.

    Por que: o caminho vem do ambiente; um valor errado faria ``rmtree`` apagar
    muito mais do que as pastas de uploads.

    Raises:
        RestauraError: se o caminho nao for absoluto ou for a raiz.
    """
    caminho = (caminho_pasta or "").strip()
    normalizado = os.path.normpath(caminho) if caminho else ""
    if (
        not caminho
        or not os.path.isabs(caminho)
        or os.path.dirname(normalizado) == normalizado  # raiz ("/" ou "C:\\")
        or normalizado.strip("/\\") == ""
    ):
        raise RestauraError(
            "Recusando limpar a pasta %r: informe um caminho absoluto que nao seja a raiz."
            % caminho_pasta
        )


def limpar_pasta(caminho_pasta: str, *, dry_run: bool) -> None:
    """Remove arquivos e subpastas dentro de ``caminho_pasta`` (a pasta permanece).

    Falhas individuais de remocao viram aviso e a limpeza segue (original).
    Em ``dry_run`` apenas lista (leitura) o que seria removido.

    Raises:
        RestauraError: caminho vazio, relativo ou a raiz do sistema de arquivos;
            a checagem ocorre antes de qualquer remocao.
    """
    validar_pasta_limpeza(caminho_pasta)

    if not os.path.exists(caminho_pasta):
        return

    arquivos = glob.glob(os.path.join(caminho_pasta, "*"))
    for arquivo in arquivos:
        if dry_run:
            logger.info("[DRY-RUN] removeria: %s", arquivo)
            continue
        try:
            if os.path.isfile(arquivo):
                os.remove(arquivo)
            elif os.path.isdir(arquivo):
                shutil.rmtree(arquivo)
        except OSError as exc:
            logger.warning("Nao foi possivel apagar %s. Erro: %s", arquivo, exc)


def copiar_arquivo(origem: str, destino: str, *, dry_run: bool) -> None:
    """Copia um arquivo (``shutil.copy``) ou apenas loga a operacao em dry-run."""
    if dry_run:
        logger.info("[DRY-RUN] copiaria arquivo: %s -> %s", origem, destino)
        return
    shutil.copy(origem, destino)


def ajustar_permissao(caminho: str, modo: int, *, dry_run: bool) -> None:
    """Aplica ``os.chmod`` ou apenas loga a operacao em dry-run."""
    if dry_run:
        logger.info("[DRY-RUN] chmod %o %s", modo, caminho)
        return
    os.chmod(caminho, modo)


def importar_dump(db_name: str, caminho_sql: str, *, dry_run: bool) -> None:
    """Importa um dump .sql no banco via ``mysql -f``.

    O ``-f`` (force) e o ``ignorar_erros`` preservam o comportamento original:
    erros de importacao viram aviso e a restauracao continua.
    """
    logger.info("Restaurando os dados da base %s...", db_name)
    cmd = ["mysql"] + get_mysql_auth() + ["-f", db_name]
    if dry_run:
        logger.info(
            "[DRY-RUN] abriria %s e executaria: %s < %s",
            caminho_sql,
            _formatar_comando(cmd),
            shlex.quote(caminho_sql),
        )
        return
    with open(caminho_sql, "rb") as sql_file:
        run_command(cmd, stdin_file=sql_file, ignorar_erros=True, dry_run=False)


def localizar_backups(base_dir: str) -> Tuple[str, str]:
    """Localiza os pacotes incremental e FULL em ``base_dir`` (somente leitura).

    Raises:
        RestauraError: se faltar qualquer um dos dois pacotes.
    """
    incremt_files = glob.glob(os.path.join(base_dir, "*-INCREMT.tar.bz2"))
    full_files = glob.glob(os.path.join(base_dir, "*-FULL.tar.bz2"))

    if not incremt_files or not full_files:
        raise RestauraError("Arquivos de backup nao encontrados na pasta " + base_dir)

    return incremt_files[0], full_files[0]


def remover_duplicados(*, dry_run: bool) -> None:
    """Remove registros duplicados de DEDUP_TABLE.

    Para cada valor repetido de DEDUP_KEY, apaga o registro de menor PK (uma
    remocao por chave a cada execucao). Os identificadores ja foram validados por ``validar_identificadores_sql``.
    """
    logger.info("Removendo registros duplicados (%s)...", DEDUP_TABLE)
    delete_query = (
        "DELETE FROM " + DEDUP_TABLE + " "
        "WHERE " + DEDUP_PK + " IN ("
        "  SELECT * FROM ("
        "    SELECT MIN(" + DEDUP_PK + ") "
        "    FROM " + DEDUP_TABLE + " "
        "    WHERE " + DEDUP_KEY + " IN ("
        "      SELECT " + DEDUP_KEY + " FROM " + DEDUP_TABLE
        + " GROUP BY " + DEDUP_KEY + " HAVING COUNT(*) >= 2"
        "    ) GROUP BY " + DEDUP_KEY +
        "  ) AS temp"
        ");"
    )
    run_command(
        ["mysql"] + get_mysql_auth() + ["-D", DB_APP, "-e", delete_query],
        dry_run=dry_run,
    )


def restaurar_uploads(
    base_dir: str, pasta: str, rotulo: str, *, dry_run: bool
) -> None:
    """Esvazia a pasta de uploads, copia o conteudo do pacote e ajusta o dono."""
    logger.info("Limpando a pasta de %s para copiarmos os arquivos...", rotulo)
    limpar_pasta(pasta, dry_run=dry_run)

    logger.info("Restaurando os arquivos de %s para a pasta de destino...", rotulo)
    origem = os.path.join(base_dir, pasta.strip("/")) + "/."
    run_command(["cp", "-R", origem, pasta], dry_run=dry_run)
    run_command(["chown", "-R", WEB_OWNER, pasta], dry_run=dry_run)


def restaurar(base_dir: str, *, dry_run: bool) -> None:
    """Executa a restauracao completa, na ordem original das operacoes."""
    arquivo_incremt, arquivo_full = localizar_backups(base_dir)
    logger.info(
        "Arquivos de backup que serao utilizados:\n - %s\n - %s",
        arquivo_incremt,
        arquivo_full,
    )

    truncate_database(DB_APP, dry_run=dry_run)
    truncate_database(DB_USERS, dry_run=dry_run)

    logger.info("Descompactando backup INCREMENTAL (banco de dados)...")
    run_command(["tar", "-xvf", arquivo_incremt, "-C", base_dir], dry_run=dry_run)

    backup_dir = os.path.join(base_dir, BACKUP_SOURCES_SUBDIR)

    logger.info("Extraindo os arquivos de banco (.sql.gz)...")
    run_command(
        ["gunzip", "-f", os.path.join(backup_dir, DB_APP + ".sql.gz")], dry_run=dry_run
    )
    run_command(
        ["gunzip", "-f", os.path.join(backup_dir, DB_USERS + ".sql.gz")],
        dry_run=dry_run,
    )

    importar_dump(DB_APP, os.path.join(backup_dir, DB_APP + ".sql"), dry_run=dry_run)
    importar_dump(
        DB_USERS, os.path.join(backup_dir, DB_USERS + ".sql"), dry_run=dry_run
    )

    logger.info("Reiniciando servico da aplicacao (%s)...", APP_SERVICE)
    run_command(["systemctl", "restart", APP_SERVICE], dry_run=dry_run)

    remover_duplicados(dry_run=dry_run)

    logger.info("Descompactando backup FULL (audios e arquivos de configuracao)...")
    run_command(["tar", "-xvf", arquivo_full, "-C", base_dir], dry_run=dry_run)

    logger.info("Restaurando script do iptables...")
    copiar_arquivo(
        os.path.join(base_dir, "etc/init.d/iptables.sh"), IPTABLES_SCRIPT, dry_run=dry_run
    )
    ajustar_permissao(IPTABLES_SCRIPT, SCRIPT_MODE, dry_run=dry_run)

    logger.info("Limpando regras de firewall do script de iptables antigo...")
    run_command(["iptables", "-F"], dry_run=dry_run)

    logger.info("Subindo as novas regras do script do iptables...")
    run_command(["bash", IPTABLES_SCRIPT], dry_run=dry_run)

    logger.info("Restaurando arquivo de configuracao persistente do iptables...")
    copiar_arquivo(
        os.path.join(base_dir, "etc/sysconfig/iptables"),
        "/etc/sysconfig/iptables",
        dry_run=dry_run,
    )

    logger.info("Restaurando os arquivos do fail2ban...")
    run_command(
        ["cp", "-R", os.path.join(base_dir, "etc/fail2ban/"), "/etc/"], dry_run=dry_run
    )
    run_command(["systemctl", "restart", "fail2ban"], ignorar_erros=True, dry_run=dry_run)

    run_command(
        ["cp", os.path.join(base_dir, "etc/crontab"), "/etc/crontab"], dry_run=dry_run
    )

    logger.info("Restaurando os arquivos da pasta de scripts da aplicacao...")
    run_command(
        [
            "cp",
            "-R",
            os.path.join(base_dir, APP_SCRIPTS_DIR.strip("/")) + "/",
            APP_SCRIPTS_DIR,
        ],
        dry_run=dry_run,
    )
    if dry_run:
        logger.info(
            "[DRY-RUN] lista de *.sh abaixo reflete o estado atual de %s "
            "(a copia acima nao foi feita).",
            APP_SCRIPTS_DIR,
        )
    for sh_file in glob.glob(os.path.join(APP_SCRIPTS_DIR, "*.sh")):
        ajustar_permissao(sh_file, SCRIPT_MODE, dry_run=dry_run)

    restaurar_uploads(base_dir, UPLOADS_ANUNCIOS_DIR, "anuncios", dry_run=dry_run)
    restaurar_uploads(base_dir, UPLOADS_MUSICAS_DIR, "musicas", dry_run=dry_run)


def build_parser() -> argparse.ArgumentParser:
    """Monta o parser de linha de comando."""
    parser = argparse.ArgumentParser(
        prog="restaura_backup.py",
        description=(
            "Restauracao geral de backup do sistema (RGBS). OPERACAO DESTRUTIVA: "
            "executar como root, apenas no host a restaurar. Use --dry-run antes."
        ),
        epilog=(
            "Configuracao via variaveis de ambiente RGBS_* (veja .env.example). "
            "Precedencia de --base-dir: argumento > RGBS_BASE_DIR > /usr/src/restore."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="simula: loga todos os comandos e operacoes de arquivo sem executar "
        "nada destrutivo nem de sistema (apenas localiza os backups).",
    )
    parser.add_argument(
        "--base-dir",
        metavar="DIR",
        default=None,
        help="pasta com os pacotes *-INCREMT.tar.bz2 e *-FULL.tar.bz2 "
        "(sobrescreve RGBS_BASE_DIR).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Ponto de entrada. Retorna 0 em sucesso e != 0 em qualquer falha."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )

    # Precedencia: argumento > variavel de ambiente (ja resolvida em BASE_DIR) > default.
    base_dir = args.base_dir if args.base_dir is not None else BASE_DIR
    dry_run = args.dry_run

    try:
        if dry_run:
            logger.info("[DRY-RUN] modo de simulacao: nada sera alterado.")
        elif hasattr(os, "geteuid") and os.geteuid() != 0:
            logger.warning(
                "Executando sem privilegios de root; as operacoes de sistema "
                "provavelmente falharao."
            )

        logger.info(
            "Iniciando processo automatico de RGBS "
            "(Restauracao Geral de Backup do Sistema). Pasta base: %s",
            base_dir,
        )
        validar_identificadores_sql()
        # Falha cedo: antes de qualquer TRUNCATE, e nao no meio da restauracao.
        validar_pasta_limpeza(UPLOADS_ANUNCIOS_DIR)
        validar_pasta_limpeza(UPLOADS_MUSICAS_DIR)
        restaurar(base_dir, dry_run=dry_run)

        if dry_run:
            logger.info("Simulacao (dry-run) concluida; nada foi alterado.")
        else:
            logger.info("O processo do RGBS foi concluido com sucesso.")
            logger.warning(
                "Instale o certificado manualmente e valide os dados via interface web."
            )
        return 0
    except RestauraError as exc:
        logger.error("A automacao foi interrompida: %s", exc)
        return 1
    except KeyboardInterrupt:
        logger.error("Interrompido pelo usuario.")
        return 130
    except Exception as exc:  # noqa: BLE001 - garante exit code != 0 em qualquer falha
        logger.error("A automacao foi interrompida por um erro inesperado: %r", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
