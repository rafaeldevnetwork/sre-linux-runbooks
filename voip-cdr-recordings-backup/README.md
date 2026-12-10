# voip_backup_migration

Script Python, somente biblioteca padrão, que faz o backup final de CDR e gravações de um cliente da Plataforma VoIP Legada e envia tudo a um servidor de backup, com retomada e conferência de integridade por contagem e bytes.

## Problema Resolvido

Antes de migrar um cliente da Plataforma VoIP Legada para a Nova Plataforma VoIP, é preciso guardar o histórico de chamadas (CDR, exportado do MySQL) e todas as gravações de `/var/gravacoes`. O volume pode demorar muitas horas para transferir, e a conexão com o servidor de backup pode cair no meio. Copiar à mão não registra quais pastas já foram conferidas e não compara origem e destino.

O script roda como root no servidor do cliente. Ele exporta o CDR com `INTO OUTFILE`, envia as gravações pasta por pasta, envia o CSV e compara quantidade de arquivos e bytes entre origem e destino. Se a transferência cair, basta executar o mesmo comando de novo: as pastas já conferidas são puladas. Ao final, lista áudios fora de `/var/gravacoes` para revisão.

## Arquitetura

```mermaid
flowchart TD
    A["Entrada: codigo, host, usuario e senha"] --> B{"CSV ja existe?"}
    B -- "nao" --> C["Passo 1: mysql -uroot appdb<br/>SELECT ... INTO OUTFILE"]
    B -- "sim" --> D
    C --> D["Passo 2: ssh echo e mkdir -p remoto"]
    D -- "ok" --> E["Passo 3: gravacoes por pasta de 1o nivel"]
    D -- "falha" --> I["Passo 6: varredura de audios fora de /var/gravacoes"]
    E --> F["Transferencia: rsync -ah --partial ou sftp"]
    F --> G["Passo 4: envio do CSV"]
    G --> H["Passo 5: contagem e bytes, origem x destino"]
    H --> I
    I --> J["Saida: 0 sucesso, 1 erro, 2 alerta"]
    F -- "SSH" --> S[("Servidor de backup")]
    G -- "SSH" --> S
```

O passo 1 roda antes da conexão e é pulado se o CSV já existir. O passo 2 testa o SSH e cria a pasta remota; falha de autenticação aborta sem novas tentativas. O passo 3 envia `/var/gravacoes` pasta a pasta: usa rsync quando ele existe nos dois lados, senão sftp, que envia só o que falta (`reput` retoma arquivo parcial). Cada pasta é conferida ao terminar, e as concluídas são gravadas em `/tmp/voip_backup_<codigo>.state`. O passo 6 roda mesmo se a preparação falhar, e apenas lista os áudios encontrados.

## Stack

- **Python** 2.7 e 3.6+ (o mesmo arquivo), somente biblioteca padrão: `argparse`, `getpass`, `io`, `os`, `posixpath`, `re`, `shutil`, `socket`, `subprocess`, `sys`, `tempfile`, `time`, `traceback`; `fcntl` (lock, Linux); `shlex` ou `pipes` (quote).
- **Ferramentas externas, servidor do cliente:** cliente `mysql` (MySQL/MariaDB), OpenSSH (`ssh`, `sftp`), `rsync` (opcional), `sshpass` (opcional).
- **Ferramentas externas, servidor de backup:** OpenSSH, `find` do GNU findutils (`-printf`), `awk`, e `rsync` (opcional).
- **Sistemas-alvo:** MySQL com a tabela `cdr_custom` e `secure_file_priv` apontando para `/var/lib/mysql-files`; servidor de backup com acesso SSH.
- **Versões:** não verificadas. O código depende de OpenSSH 7.6 (`accept-new`) e 8.4 (`SSH_ASKPASS_REQUIRE`).

## Pré-requisitos

- **Sistema operacional:** Linux no servidor do cliente (usa `fcntl`, `/tmp` e `setsid`). No servidor de backup: Linux com SSH, GNU `find` e `awk`.
- **Python:** `python` 2.7 ou 3.6+ (`python3` também serve). Python 2.7 foi verificado apenas por inspeção de código; Python 3.6 real não foi testado.
- **Permissão:** execução como root. O script não verifica isso, mas o acesso a `/var/gravacoes`, a `/var/lib/mysql-files` e o `mysql -uroot` exigem root no servidor do cliente.
- **MySQL:** o script executa `mysql -uroot <MYSQL_DB>` sem senha na linha de comando e não guarda senha de MySQL. A autenticação depende de socket ou de `~/.my.cnf` do root. A variável `secure_file_priv` deve apontar para `/var/lib/mysql-files`.
- **Servidor de backup:** conta SSH com permissão de escrita em `<remote-base>`. O script exige senha em todos os modos, exceto `--self-test` e `--dry-run` sem `--host`.
- **Variáveis de ambiente:**
  - `BACKUP_SSH_PASS`: senha SSH do servidor de backup. Opcional. Sem ela, o script pede a senha com `getpass`.
  - `PYTHONIOENCODING=utf-8` ou `LC_ALL=C.UTF-8`: opcionais. Recomendados em Python 3.6 com locale C (ver Limitações).
- Este módulo não tem `.env.example` e não lê arquivo `.env`. O `.env.example` da raiz pertence ao módulo RGBS.

## Configuração

Constantes no topo de `voip_backup_migration.py`:

| Constante | Valor no código | Significado |
|---|---|---|
| `MYSQL_DB` | `"appdb"` | Banco de origem do CDR. **Placeholder: o operador deve editar para o nome real.** O valor não é validado. |
| `LOCAL_REC_DIR` | `/var/gravacoes` | Origem das gravações. |
| `MYSQL_OUT_DIR` | `/var/lib/mysql-files` | Pasta onde o MySQL grava o CSV (`secure_file_priv`). |
| `DEFAULT_REMOTE_BASE` | `/home/backup_user/voip_backups` | Valor padrão de `--remote-base` (placeholder). |
| `SCAN_DIRS` | `/var/spool/asterisk/monitor`, `/tmp`, `/home`, `/var/www` | Raízes da varredura do passo 6. |
| `AUDIO_EXTS` | `.wav`, `.mp3`, `.gsm`, `.ogg` | Extensões consideradas áudio no passo 6. |

Os nomes da tabela `cdr_custom` e das colunas do CDR estão fixos na string `SQL_TEMPLATE`. Mudança de esquema exige edição do código.

Opções de linha de comando (`build_parser()`):

| Opção | Padrão | Significado |
|---|---|---|
| `--codigo` | inferido do hostname | Código do cliente: `[A-Za-z0-9][A-Za-z0-9_-]{0,31}`. Sem a opção, o script sugere o primeiro token do hostname e pede confirmação. |
| `--host` | pedido no terminal | IP ou nome do servidor de backup. |
| `--user` | pedido no terminal | Usuário SSH no servidor de backup. |
| `--port` | `22` | Porta SSH (1 a 65535). |
| `--remote-base` | `/home/backup_user/voip_backups` | Diretório base remoto. Não aceita `..`. |
| `--retries` | `5` | Tentativas por operação em queda de rede. O contador zera quando a tentativa que falhou enviou dados. |
| `--retry-wait` | `30` | Segundos entre tentativas. Também define a pausa entre verificações do servidor fora do ar, limitada a 10 a 60 s. |
| `--max-offline` | `60` | Minutos esperando o servidor voltar após esgotar as tentativas. `0` desliga a espera. |
| `--ignore-state` | desligado | Ignora o `.state`: reenvia e reconfere todas as pastas. |
| `--dry-run` | desligado | Somente leitura, com as exceções descritas em Como Executar. |
| `--background` | desligado | Pede o que faltar, desacopla o backup e grava a saída no log. |
| `--self-test` | desligado | Testes internos, sem rede e sem MySQL. |

A senha nunca é aceita por argumento. Ela vem de `BACKUP_SSH_PASS` ou de `getpass`. A opção oculta `--_worker` é usada internamente pelo `--background`.

## Como Executar

Os comandos abaixo partem da pasta `voip-cdr-recordings-backup/`.

### 1. Verificar o ambiente

```bash
python --version
command -v mysql ssh sftp rsync find awk
ssh -V
id -u
```

`id -u` deve retornar `0`. `rsync` e `sshpass` são opcionais: sem `rsync`, a transferência usa sftp.

### 2. Ajustar o banco

Abra `voip_backup_migration.py`, localize `MYSQL_DB = "appdb"` (linha 78) e troque `appdb` pelo nome real do banco do CDR. O script não valida esse valor.

### 3. Testes internos

```bash
python voip_backup_migration.py --self-test
echo $?
```

Saída verificada pelo QA, com Python 3.14 em Windows: última linha `77 teste(s), 0 falha(s)` e código `0`. Em Linux, o total esperado é 79 (não executado pelo QA).

### 4. Dry-run

```bash
python voip_backup_migration.py --dry-run --codigo ACME01 --host 192.0.2.10 --user backup_user
```

O dry-run lê `/var/gravacoes` (contagem e tamanho), mostra as 5 maiores pastas, verifica a existência de `mysql`, `rsync` e `sshpass`, testa a porta TCP, faz login SSH e verifica se a pasta remota existe. Não exporta o CSV, não cria pasta remota e não transfere nada. Retorna `1` se a porta TCP estiver inacessível ou se o SSH falhar.

Ressalva: ao contrário do que o nome sugere, o dry-run cria ou acrescenta o arquivo `/tmp/voip_backup_ACME01.log`. Ele não foi executado pelo QA.

### 5. Execução em primeiro plano

```bash
python voip_backup_migration.py --codigo ACME01 --host 192.0.2.10 --user backup_user
echo $?
```

Sem `BACKUP_SSH_PASS`, o script pede a senha. Em outra sessão, acompanhe com `tail -f /tmp/voip_backup_ACME01.log`.

### 6. Execução em segundo plano

```bash
python voip_backup_migration.py --background --codigo ACME01 --host 192.0.2.10 --user backup_user
tail -f /tmp/voip_backup_ACME01.log
```

O comando pede o que faltar, imprime o PID e retorna `0`. O resultado final (código de saída, erros e alertas) aparece no log, não no terminal.

### 7. Retomada

Se o script parar (queda de rede, reinício ou Ctrl+C), execute o mesmo comando de novo. As pastas concluídas e conferidas são puladas, e a pasta interrompida continua do ponto em que parou. Use `--ignore-state` para reenviar e reconferir tudo. O `.state` só vale para o mesmo destino.

Uma segunda execução para o mesmo `--codigo` é recusada pelo lock (`/tmp/voip_backup_<codigo>.lock`), com código `1`.

### 8. Acompanhar o progresso

No passo 3, o log registra o total a transferir, uma linha de progresso no início, uma após cada pasta e uma a cada 60 s dentro de uma pasta grande. Cada pasta é conferida (quantidade e bytes) ao terminar. A barra tem 20 posições, e cada `#` representa 5%. O ETA aparece após 10 s, quando já há bytes enviados nesta execução.

Formato da linha, com valores sintéticos (50 de 200 bytes) calculados pela função `progress_line`:

```text
PROGRESSO [#####---------------]  25.0% | transferido 50 B de 200 B | faltam 150 B | pastas 1/4 concluidas, 3 pendentes
```

Cada linha do log tem data, hora e nível antes da mensagem.

## Layout no servidor de backup

```text
<remote-base>/Backup_gravacoes_<codigo>/
    relatorio_completo_<codigo>.csv
    gravacoes/
        <pasta de 1o nivel>/...
        arquivos_da_raiz...
```

O CSV é o export do CDR. A pasta `gravacoes/` espelha `/var/gravacoes`.

## Códigos de saída

| Código | Significado |
|---|---|
| `0` | Sucesso, sem erros e sem alertas. |
| `1` | Erro em algum passo, validação inválida (por exemplo, `--codigo` fora do padrão), lock ocupado, falha no dry-run ou no self-test. |
| `2` | Concluído com alertas: divergência de contagem ou bytes, ou áudios fora do padrão. |

O argparse também retorna `2` para argumento inválido (opção desconhecida, `--port abc`). Nesse caso, nenhuma linha `=== Fim:` é gravada no log. A linha `=== Fim: CONCLUIDO COM ALERTAS ...` identifica o código `2` de alerta.

## Observações

- **Transferência:** `rsync -ah --partial --timeout=300` quando o rsync existe nos dois lados. Caso contrário, sftp em lote via stdin. No rsync, o código 24 (arquivos removidos durante a cópia) é tratado como sucesso, com aviso no log.
- **Retentativas:** veja `--retries` e `--retry-wait` na tabela de opções. Falha de autenticação, detectada na saída do ssh, rsync ou sftp, aborta a etapa sem novas tentativas.
- **Pastas com nomes especiais:** nomes fora do padrão `[A-Za-z0-9_][A-Za-z0-9_.-]` (espaço, acento) são agrupados na unidade `(pastas com nomes especiais)`. Essa unidade não tem conferência própria: a transferência usa a árvore inteira de `/var/gravacoes`, e rsync e sftp pulam os arquivos já iguais no destino. A conferência dessa unidade é a global do passo 5.
- **Conferência:** ao fim de cada pasta, o script compara quantidade e bytes no destino (`find -printf` com `awk`). No fim, compara `/var/gravacoes` e o CSV inteiros. Divergência gera `ALERTA` e código `2`. Não há cálculo de hash.
- **Passo 1:** exige `secure_file_priv` apontando para `/var/lib/mysql-files`. Se o CSV já existir, a exportação é pulada e o CSV antigo é enviado sem revalidação. Apague-o antes para forçar uma nova exportação.
- **Falha no passo 1:** não interrompe o script. As gravações continuam sendo enviadas, e o código final é `1`.
- **Falha na preparação:** se o passo 2 falhar, os passos 3 a 5 são pulados. O passo 6 roda mesmo assim.
- **Query:** o `UNION ALL` não tem `ORDER BY`. Na prática, a linha de cabeçalho vem primeiro, mas o MySQL não garante essa ordem.
- **Passo 6:** lista os áudios fora de `/var/gravacoes` nas raízes de `SCAN_DIRS`, mostra até 10 pastas com maior volume e gera `ALERTA` (código `2`). Não move nem apaga arquivos.
- **Dados de execução:** o log e o `.state` são acumulados em `/tmp` e não têm rotação. O `.state` permanece após uma execução bem-sucedida.

## Testes realizados

Verificado pelo QA, em Windows 11 com Python 3.14, sem rede e sem MySQL:

- `py_compile` sem erros; `ast.parse` com a gramática do Python 3.6 sem erros.
- `--help` retorna `0`.
- `--self-test` retorna `0` com `77 teste(s), 0 falha(s)`, executado com sockets e subprocessos bloqueados. Nenhuma tentativa de rede ou de processo foi registrada.
- Mutações em cópias do script, que o self-test detectou: remover a máscara de senha do log (vaza a senha), remover a máscara `chave=valor`, trocar a tabela `cdr_custom` na consulta, remover a validação do `codigo` no SQL e alterar o sufixo do destino remoto.
- Ressalva: o self-test aborta com `UnicodeEncodeError` quando o stdout é ASCII (reproduzido com `PYTHONIOENCODING=ascii`).
- Ressalva: o self-test não protege o valor de `DEFAULT_REMOTE_BASE` nem de `MYSQL_DB`. Um valor diferente, porém válido, passa sem falha.

Não testado:

- Fluxo real com MySQL, exportação do CSV, rsync, sftp e conferência de contagem e bytes em servidores reais.
- Retomada pelo `.state` de ponta a ponta.
- `--dry-run`, `--background` e `--_worker`.
- `acquire_lock` com `fcntl.flock` real.
- Execução em Python 2.7. O código foi projetado para 2.7 e 3.6+, e essa compatibilidade foi verificada apenas por inspeção.
- Execução em Python 3.6 real.
- OpenSSH anterior a 7.6 (`StrictHostKeyChecking=no`) e anterior a 8.4 (`SSH_ASKPASS_REQUIRE`).
- Linters (`ruff`, `flake8`, `black`, `mypy`): não instalados, não executados.

## Segurança, LGPD e Limitações Conhecidas

- **Host key (SSH):** com OpenSSH 7.6 ou superior, `StrictHostKeyChecking=accept-new`. Em versões anteriores, ou se a versão não puder ser lida, `no`. O `known_hosts` é temporário e descartado a cada execução, então a identidade do servidor de backup nunca é verificada. Um atacante na rede pode se passar pelo servidor e receber a senha. Mitigação: confirmar o fingerprint do servidor por canal confiável antes da primeira execução, ou usar rede dedicada e isolada.
- **Arquivos previsíveis em `/tmp` como root:** `/tmp/voip_backup_<codigo>.log`, `.state` e `.lock` são abertos sem `O_NOFOLLOW` e sem `O_EXCL`. O log e o lock seguem links simbólicos, e `os.chmod` também. Um link plantado em `/tmp` pode levar o root a truncar ou anexar um arquivo arbitrário. O diretório temporário do askpass e do `known_hosts` é `0700` e não tem esse problema. Mitigação: usar um `/tmp` privado ou mover esses arquivos para um diretório `0700` do root.
- **`.state` não autenticado:** um `.state` forjado ou plantado faz o script pular pastas que não foram enviadas. A conferência global do passo 5 pode acusar a divergência (código `2`), mas não informa quais pastas faltam.
- **Senha no ambiente:** `BACKUP_SSH_PASS` (e `SSHPASS`, definida para o sshpass) fica em `/proc/<pid>/environ` enquanto o processo vive, legível pelo root e pelo dono do processo. No `--background`, a senha segue no ambiente do processo filho. Ela nunca vai por argumento. Prefira o prompt à variável de ambiente.
- **Argumentos visíveis:** o processo `--_worker` expõe `--host`, `--user`, `--codigo` e `--remote-base` em `/proc/<pid>/cmdline`, legível por usuários locais.
- **Autenticação MySQL:** `mysql -uroot` sem senha na linha de comando. O script não guarda senha de MySQL. A conexão depende de autenticação por socket ou de `~/.my.cnf` do root.
- **SQL:** o `codigo` entra no `INTO OUTFILE` por substituição de texto (`str.replace`), e não por consulta parametrizada. A proteção é a regex `RE_CODIGO`, que aceita só letras, números, `_` e `-`. `MYSQL_DB` não é validado e segue como argumento do comando `mysql`.
- **Integridade:** a conferência é só por contagem e bytes. Um arquivo com o mesmo tamanho e conteúdo diferente não é detectado. Não há hash nem `rsync -c`.
- **Classificação de erros por regex:** `Permission denied (` é tratado como falha de autenticação. Um erro de permissão no destino, como `Permission denied (13)` do rsync, aborta sem novas tentativas, com a mensagem "falha de autenticacao". A regex de queda inclui `No such file or directory`, que pode disparar nova tentativa por erro de arquivo.
- **Espera por servidor offline:** `--max-offline` vale por rodada, e o contador de tentativas zera quando há progresso. Em rede instável, a execução pode durar muito mais que os 60 minutos padrão.
- **Mascaramento de log:** `mask()` remove a senha conhecida e os padrões `BACKUP_SSH_PASS=`, `SSHPASS=`, `password=` e `senha=`. Logs e saída registram nomes de pastas e caminhos de áudios (lista de pendentes, varredura do passo 6, erros do rsync).
- **Varredura do passo 6:** percorre `/home`, `/tmp`, `/var/www` e `/var/spool/asterisk/monitor` como root, lendo nomes e tamanhos de arquivos.
- **LGPD:** o CDR (números de origem e destino, datas, duração, agentes) e as gravações de voz são dados pessoais, e podem ser sensíveis.
  - O CSV fica em `/var/lib/mysql-files` e é copiado para o servidor de backup. O script não o apaga. Remova-o depois de validar a cópia.
  - Em trânsito, rsync e sftp usam SSH, portanto são cifrados. Em repouso, o script não cifra nada. A criptografia do disco e do backup é responsabilidade do ambiente.
  - O script copia todo o CDR e toda `/var/gravacoes`, sem filtro por período ou por cliente. Não há opção de filtro.
  - Confirme com o responsável pelo tratamento a base legal e o contrato de operador antes de copiar os dados.
  - Defina controle de acesso, retenção e descarte no servidor de backup, e registre os acessos.
  - Não versione CSV, gravações nem logs. O `.gitignore` do repositório ignora `*.csv`, `*.state` e `*.lock`, mas não ignora `.wav`, `.mp3`, `.gsm` nem `.ogg`. Nunca copie gravações para o repositório.
  - Recomendação: execute em janela de manutenção, após teste prévio em homologação.
- **Placeholders:** `MYSQL_DB` precisa ser editado antes do uso. `DEFAULT_REMOTE_BASE` pode ser sobrescrito com `--remote-base`.
- **Locale em Python 3.6:** com locale C ou POSIX, o `emit()` em primeiro plano pode falhar com `UnicodeEncodeError` ao imprimir texto não ASCII, como um nome de pasta acentuado. O arquivo de log não é afetado. Mitigação: `PYTHONIOENCODING=utf-8` ou `LC_ALL=C.UTF-8`.
- **Sem remoção automática:** o script não apaga o CSV, não limpa o `.state` nem rotaciona o log.

## Licença

Distribuído sob a licença MIT. Veja o arquivo [LICENSE](../LICENSE). Código-fonte: https://github.com/rafaeldevnetwork/sre-linux-runbooks
