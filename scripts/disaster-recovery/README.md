# RGBS: Restauração Geral de Backup do Sistema

Script Python que restaura um host Linux (CentOS/RHEL) a partir de um par de pacotes de backup `*-INCREMT.tar.bz2` e `*-FULL.tar.bz2`, com validação de parâmetros e modo de simulação (`--dry-run`).

## Problema Resolvido

Cenário: um servidor Linux precisa ser reconstruído após uma falha. O backup está em dois pacotes. O pacote INCREMT traz os dumps dos bancos de dados. O pacote FULL traz configurações do sistema (firewall, Fail2ban, crontab), scripts da aplicação e pastas de uploads.

A restauração exige uma ordem fixa: esvaziar os bancos, importar os dumps, reiniciar o serviço da aplicação, remover registros duplicados e só então aplicar as configurações e os arquivos. O RGBS executa essa sequência em uma única chamada. Antes de qualquer alteração, valida os nomes SQL e as pastas de destino. Em caso de falha, encerra com código diferente de zero.

## Arquitetura

```mermaid
flowchart TD
    A["Localizar INCREMT e FULL em base-dir"] --> B["TRUNCATE dos bancos app e users"]
    B --> C["Extrair pacote INCREMT"]
    C --> D["gunzip dos dumps sql.gz"]
    D --> E["mysql -f importa os dumps"]
    E --> F["systemctl restart do servico da aplicacao"]
    F --> G["Remover registros duplicados na tabela configurada"]
    G --> H["Extrair pacote FULL"]
    H --> I["Copiar iptables.sh, chmod 0750, iptables -F e executar"]
    I --> J["Copiar arquivo persistente do iptables"]
    J --> K["Copiar configuracao do fail2ban e reiniciar"]
    K --> L["Copiar /etc/crontab"]
    L --> M["Copiar scripts da aplicacao e chmod 0750 nos .sh"]
    M --> N["Esvaziar, copiar e chown nas pastas de uploads"]
```

O `main` executa as etapas acima na ordem do diagrama. Uma falha em qualquer etapa interrompe a execução com exit code 1, exceto na importação `mysql -f` e no restart do Fail2ban, que apenas registram aviso. O script depende de dois pacotes extraídos em `--base-dir`: os dumps ficam em `home/backup/sources/` dentro do INCREMT, e os arquivos de sistema, aplicação e uploads ficam em caminhos relativos a `--base-dir` dentro do FULL. Integrações externas: cliente `mysql`, `systemd`, `iptables`, Fail2ban e o sistema de arquivos local. O script não usa rede.

## Stack

- Python 3.6+, somente biblioteca padrão: `argparse`, `glob`, `logging`, `os`, `re`, `shlex`, `shutil`, `subprocess`, `typing`.
- Utilitários do SO chamados via `subprocess` (sem `shell=True`): `mysql` (cliente MySQL/MariaDB), `tar`, `gunzip`, `systemctl`, `iptables`, `cp`, `chown`, `bash`.
- Serviços tratados no host: MySQL/MariaDB, serviço da aplicação (unidade systemd configurável), Fail2ban.
- Sistema-alvo: CentOS/RHEL com systemd e iptables. Versão específica de CentOS não verificada.

## Pré-requisitos

- **Sistema operacional:** Linux com systemd. O alvo é CentOS/RHEL. A execução real nesse ambiente não foi testada (ver [Testes realizados](#testes-realizados)).
- **Python:** `python3` com versão 3.6 ou superior. Em CentOS 7, o `python3` não vem instalado por padrão (o `python` padrão é o 2.7). Instale um Python 3.6+ antes de executar.
- **Permissão:** execução como root. Fora do `--dry-run`, sem root o script apenas registra um aviso e segue. Em seguida, as operações de sistema (`cp`, `chown`, `iptables`, `systemctl`) tendem a falhar.
- **Binários no PATH:** `mysql`, `tar`, `gunzip`, `systemctl`, `iptables`, `cp`, `chown`, `bash`.
- **Banco de dados:** o usuário definido em `RGBS_DB_USER` (padrão `restore_user`) precisa de privilégios para `TRUNCATE`, `DELETE`, importação de dumps e `SET GLOBAL FOREIGN_KEY_CHECKS`.
- **Autenticação MySQL:** o script chama `mysql -u <usuário>` sem senha na linha de comando. A senha deve estar em `~/.my.cnf` do usuário que executa o script (normalmente root), com permissão `600`, ou o usuário deve autenticar por socket.
- **Pacotes de backup:** a pasta `--base-dir` deve conter um `*-INCREMT.tar.bz2` e um `*-FULL.tar.bz2`. Mantenha apenas um par por pasta (ver [Avisos Operacionais e Limitações Conhecidas](#avisos-operacionais-e-limitações-conhecidas)).
- **Variáveis de ambiente:** todas opcionais, com valores padrão. Consulte a tabela em [Configuração](#configuração) e o arquivo `.env.example` na raiz do repositório.

## Configuração

Precedência de `--base-dir`: argumento da linha de comando, depois `RGBS_BASE_DIR`, depois o padrão `/usr/src/restore`.

| Variável | Padrão | Significado |
|---|---|---|
| `RGBS_DB_USER` | `restore_user` | Usuário do cliente `mysql` (`-u`). A senha não passa pela linha de comando. |
| `RGBS_BASE_DIR` | `/usr/src/restore` | Pasta com os pacotes `*-INCREMT.tar.bz2` e `*-FULL.tar.bz2`. Onde os pacotes são extraídos. |
| `RGBS_DB_APP` | `appdb` | Banco principal da aplicação. Espera o dump `<nome>.sql.gz`. Também é o banco usado no `DELETE` de duplicados. |
| `RGBS_DB_USERS` | `appdb_users` | Banco de usuários da aplicação. Espera o dump `<nome>.sql.gz`. |
| `RGBS_APP_SERVICE` | `app-service` | Unidade systemd da aplicação, reiniciada após a importação dos dumps. |
| `RGBS_APP_SCRIPTS_DIR` | `/opt/app-scripts` | Pasta de destino dos scripts da aplicação. A origem no pacote FULL é `<base-dir>/opt/app-scripts/`. |
| `RGBS_UPLOADS_ANUNCIOS_DIR` | `/var/www/html/app/public/uploads/anuncios/` | Pasta de uploads, esvaziada e repovoada. A origem no pacote FULL é o mesmo caminho relativo a `<base-dir>`. |
| `RGBS_UPLOADS_MUSICAS_DIR` | `/var/www/html/app/public/uploads/musicas/` | Segunda pasta de uploads, com a mesma regra da anterior. |
| `RGBS_WEB_OWNER` | `nginx:nginx` | Dono e grupo aplicados com `chown -R` nas pastas de uploads. |
| `RGBS_DEDUP_TABLE` | `agent_extensions` | Tabela (no banco `RGBS_DB_APP`) analisada na remoção de duplicados. |
| `RGBS_DEDUP_PK` | `agent_extension_id` | Coluna de chave primária da tabela. Em cada grupo duplicado, é removido o registro de menor valor de PK. |
| `RGBS_DEDUP_KEY` | `extension_number` | Coluna cuja repetição define a duplicidade. |

Validações feitas antes de qualquer alteração:

- **Identificadores SQL:** `RGBS_DB_APP`, `RGBS_DB_USERS`, `RGBS_DEDUP_TABLE`, `RGBS_DEDUP_PK` e `RGBS_DEDUP_KEY` devem casar com `^[A-Za-z0-9_]+$`. Qualquer outro caractere encerra a execução com código 1, sem comandos executados.
- **Pastas de uploads:** caminhos vazios, relativos ou iguais à raiz do sistema de arquivos são recusados, tanto na checagem inicial quanto dentro de `limpar_pasta`.

## Como Executar

Os comandos abaixo partem da raiz do repositório.

### 1. Verificar pré-requisitos

```bash
python3 --version
command -v mysql tar gunzip systemctl iptables cp chown bash
id -u
```

`id -u` retorna `0` quando a execução real é feita como root.

### 2. Configurar as variáveis

```bash
cp .env.example .env
# Edite .env com os valores do seu ambiente.
set -a; . ./.env; set +a
```

O arquivo `.env` é ignorado pelo Git. O script não o lê diretamente: o `set -a` exporta as variáveis para o processo.

Crie a autenticação do cliente MySQL, fora do repositório, com permissão restrita:

```bash
chmod 600 ~/.my.cnf
```

### 3. Testar sem alterar o sistema

```bash
python3 scripts/disaster-recovery/restaura_backup.py --help
python3 scripts/disaster-recovery/restaura_backup.py --dry-run --base-dir /srv/restore-example
```

Saída esperada: o primeiro comando mostra a ajuda e retorna `0`. O segundo registra, em stderr, linhas no formato `AAAA-MM-DD HH:MM:SS NIVEL mensagem`. Cada comando e operação aparece com o prefixo `[DRY-RUN]`. A primeira linha informa os dois pacotes escolhidos.

### 4. Executar a restauração (destrutiva)

Execute somente depois de revisar toda a saída do `--dry-run`, no host que será restaurado, como root:

```bash
sudo -E python3 scripts/disaster-recovery/restaura_backup.py --base-dir /srv/restore-example
echo $?
```

`sudo` redefine variáveis de ambiente por padrão. O `-E` as preserva, mas só funciona se a política do `sudoers` permitir. Se não permitir, execute em uma sessão root com as variáveis exportadas.

Ao final de uma execução bem-sucedida, o script registra um aviso: instalar o certificado manualmente e validar os dados pela interface web. Essa etapa não é automatizada.

### Códigos de saída

| Código | Significado |
|---|---|
| `0` | Sucesso (ou simulação concluída com `--dry-run`) |
| `1` | Falha em qualquer etapa, validação ou comando obrigatório |
| `2` | Argumentos inválidos (erro do `argparse`) |
| `130` | Interrompido pelo usuário (Ctrl+C) |

### O que o `--dry-run` faz e não faz

Faz:

- Valida os identificadores SQL e as pastas de uploads.
- Procura os pacotes em `--base-dir`. Essa busca é real e somente leitura.
- Registra, com o prefixo `[DRY-RUN]`, cada comando que seria executado (`mysql`, `tar`, `gunzip`, `systemctl`, `iptables`, `bash`, `cp`, `chown`).
- Registra cada cópia e cada `chmod` que seriam feitos.
- Lista os arquivos que seriam removidos das pastas de uploads, e os `*.sh` da pasta de scripts, conforme o estado atual do disco.

Não faz:

- Não executa nenhum comando do sistema nem consulta o MySQL.
- Não extrai pacotes, não lê os dumps e não abre os arquivos a importar.
- Não remove, copia ou altera permissões de nenhum arquivo.
- Não simula a lista de tabelas: ela fica vazia, e portanto nenhum `TRUNCATE` aparece na saída.
- Não verifica se o usuário é root.
- Não reflete o estado após a restauração. Listas de arquivos e de `*.sh` mostram o disco como está no momento.

## Testes realizados

Não há suíte de testes versionada neste repositório. A verificação descrita abaixo foi feita fora dele, em Windows 11 com Python 3.14, usando caminhos sintéticos e chamadas de sistema substituídas por mocks ou guardas.

- **Compilação:** `py_compile` sem erros.
- **CLI:** `--help` retorna `0`. `--dry-run` com pacotes sintéticos retorna `0`. Sem pacotes, retorna `1`. Argumento inválido retorna `2`.
- **Dry-run sem efeitos:** com guardas nas chamadas de subprocesso, cópia, remoção, `chmod` e rede, nenhuma foi executada.
- **Testes unitários:** 57 testes (`unittest` com `mock`) cobrem seleção de pacotes, `run_command`, limpeza de pastas com recusa de caminhos perigosos, validação de identificadores SQL, `TRUNCATE` com religamento de `FOREIGN_KEY_CHECKS` no `finally`, ordem das etapas do `main`, códigos de saída e configuração por ambiente. Todos passaram.

Não foi feito:

- **Execução de ponta a ponta em CentOS.** `mysql`, `tar`, `gunzip`, `systemctl`, `iptables`, `cp` e `chown` foram simulados ou mockados. O comportamento real em um host (permissões, SELinux, dumps reais) não foi verificado.
- **Teste em Python 3.6.** A compatibilidade foi verificada por inspeção do código e por análise sintática (`ast`) com a versão de gramática 3.6, não em um interpretador 3.6.
- **Linters.** `ruff`, `flake8`, `black` e `mypy` não estavam instalados e não foram executados.

## Avisos Operacionais e Limitações Conhecidas

Leia esta seção antes de executar. O script é destrutivo e não tem confirmação interativa nem backup prévio.

- **`TRUNCATE` antes da validação dos dumps.** Os bancos `RGBS_DB_APP` e `RGBS_DB_USERS` são esvaziados antes de o script verificar se os dumps existem e são válidos. Se a extração ou o `gunzip` falhar depois disso, os dados já foram apagados. Faça backup ou snapshot do banco antes.
- **`iptables -F` antes de recarregar as regras.** As regras atuais são apagadas antes da execução de `/etc/init.d/iptables.sh`. Se esse script falhar, o host fica sem regras de firewall. Pode haver perda de conectividade, inclusive da sessão SSH. Execute com acesso fora de banda, como console ou KVM.
- **`mysql -f` ignora erros de importação.** Falhas na importação dos dumps viram aviso, e a restauração continua. Uma restauração parcial pode passar despercebida. Confira o log.
- **Sobrescrita sem verificação.** `cp -R` sobrescreve `/etc/fail2ban/`, `/etc/crontab` e `/etc/sysconfig/iptables`. O conteúdo vem do pacote, sem checagem de integridade ou assinatura.
- **`tar -xvf` sem checagem de path traversal.** Os pacotes são extraídos sem validar caminhos absolutos ou com `..`. Use somente pacotes de origem confiável.
- **Seleção de pacotes não determinística.** O script usa `glob()[0]` sem ordenação. Com mais de um par de pacotes na pasta, a escolha depende da ordem retornada pelo sistema de arquivos e não há aviso. Mantenha apenas um `*-INCREMT.tar.bz2` e um `*-FULL.tar.bz2` em `--base-dir`.
- **Pastas de uploads.** `limpar_pasta` remove apenas entradas que não começam com ponto. Arquivos ocultos permanecem. O guardrail recusa apenas caminhos vazios, relativos ou a raiz. Caminhos como `/etc` ou `/var` não são bloqueados. Revise `RGBS_UPLOADS_ANUNCIOS_DIR` e `RGBS_UPLOADS_MUSICAS_DIR` antes de cada execução.
- **`RGBS_BASE_DIR` vazio não é validado.** Um valor vazio faz a busca de pacotes e o `tar -C` operar na pasta atual.
- **Mudança de código de saída.** Falhas agora retornam `1`. Antes, algumas falhas terminavam com `0`. Revise cron jobs e automações que dependiam de `0`.
- **Sem backup automático.** O script não cria cópia dos dados antes da restauração.
- **Sem teste em CentOS.** O comportamento real em host não foi verificado. Recomenda-se testar em ambiente de staging, com snapshot do host, antes de usar em produção.

## Licença

Distribuído sob a licença MIT. Veja o arquivo [LICENSE](../../LICENSE) na raiz do repositório. Código-fonte: https://github.com/rafaeldevnetwork/sre-linux-runbooks
