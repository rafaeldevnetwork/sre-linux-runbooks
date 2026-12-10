# sre-linux-runbooks

Runbooks e automações de SRE para Linux: um módulo de Disaster Recovery (restauração de host a partir de pacotes de backup) e um módulo de backup final de CDR e gravações de Plataforma VoIP.

## Problema Resolvido

Após a perda de um servidor Linux (CentOS/RHEL), a restauração é uma sequência ordenada de passos: bancos de dados, dumps, serviço da aplicação, firewall, Fail2ban, crontab, scripts e uploads. Feita à mão, a sequência depende de memória e de ordem correta, o que aumenta o risco de erro em um incidente. O módulo RGBS executa essa sequência a partir de pacotes de backup, com validação de parâmetros antes de qualquer alteração, modo de simulação (`--dry-run`) e código de saída diferente de zero em caso de falha.

## Módulos

| Módulo | Caminho | Foco | Estado |
|---|---|---|---|
| [RGBS](scripts/disaster-recovery/README.md) (Restauração Geral de Backup do Sistema) | `scripts/disaster-recovery/` | Restauração de host Linux a partir de pacotes INCREMT e FULL | Disponível. Sem execução de ponta a ponta em CentOS |
| [VoIP CDR e gravações](voip-cdr-recordings-backup/README.md) (backup final de cliente da Plataforma VoIP Legada) | `voip-cdr-recordings-backup/` | Export do CDR (MySQL) e envio de gravações e CSV a um servidor de backup, com retomada e conferência por contagem e bytes | Disponível. Testado offline (`--self-test`). Fluxo real MySQL/rsync/sftp não verificado |

Auto-Healing e operação Linux não têm módulos neste repositório até o momento.

## Estrutura de Pastas

```text
sre-linux-runbooks/
├── .env.example                      # variáveis RGBS_* com valores genéricos
├── .gitattributes                    # fim de linha LF
├── .gitignore                        # exclui segredos, pacotes, dumps, logs, CSV, .state e .lock
├── LICENSE
├── README.md
├── scripts/
│   └── disaster-recovery/
│       ├── README.md                 # documentação do módulo RGBS
│       └── restaura_backup.py        # script de restauração
└── voip-cdr-recordings-backup/
    ├── README.md                     # documentação do módulo VoIP
    └── voip_backup_migration.py      # backup de CDR e gravações
```

## Convenções do Repositório

- Os dois scripts documentam o uso com `--help` e têm modo de simulação `--dry-run`. No RGBS, `--base-dir` define a pasta dos pacotes.
- O módulo RGBS é configurado por variáveis de ambiente com prefixo `RGBS_`, documentadas em `.env.example`. O script não lê arquivo `.env` sozinho: exporte as variáveis antes de executar.
- O módulo VoIP é configurado por opções de linha de comando e pela constante `MYSQL_DB` no topo do script. A senha SSH vem de `BACKUP_SSH_PASS` ou de prompt.
- Os dois módulos usam somente a biblioteca padrão e não têm `requirements.txt`. O RGBS exige Python 3.6+. O módulo VoIP é escrito para Python 2.7 e 3.6+; a execução em 2.7 foi verificada apenas por inspeção.
- Os arquivos de texto usam fim de linha LF (`* text=auto eol=lf` em `.gitattributes`).

## Aviso Operacional

O módulo RGBS é destrutivo: apaga dados de bancos e substitui arquivos de sistema. Antes de executar o RGBS:

- Leia o README do módulo, em especial a seção de avisos operacionais.
- Execute somente no host que será restaurado, como root.
- Rode primeiro com `--dry-run` e revise a saída.
- Teste em ambiente de staging, com snapshot, antes de qualquer uso em produção.

### Módulo VoIP: dados pessoais

O módulo `voip-cdr-recordings-backup/` lê e copia CDR (números, datas, duração) e gravações de voz, que são dados pessoais. Antes de usar, confirme a base legal e o contrato com o responsável pelo tratamento, e leia a seção *Segurança, LGPD e Limitações Conhecidas* do README do módulo. O script roda como root no servidor do cliente e não apaga o CSV exportado.

## Licença

Distribuído sob a licença MIT. Veja o arquivo [LICENSE](LICENSE).
