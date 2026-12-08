# sre-linux-runbooks

Runbooks e automações de SRE para Linux. Hoje o repositório contém um módulo de Disaster Recovery: a restauração de um host a partir de pacotes de backup.

## Problema Resolvido

Após a perda de um servidor Linux (CentOS/RHEL), a restauração é uma sequência ordenada de passos: bancos de dados, dumps, serviço da aplicação, firewall, Fail2ban, crontab, scripts e uploads. Feita à mão, a sequência depende de memória e de ordem correta, o que aumenta o risco de erro em um incidente. Os scripts deste repositório executam essa sequência a partir de pacotes de backup, com validação de parâmetros antes de qualquer alteração, modo de simulação (`--dry-run`) e código de saída diferente de zero em caso de falha.

## Módulos

| Módulo | Caminho | Foco | Estado |
|---|---|---|---|
| [RGBS](scripts/disaster-recovery/README.md) (Restauração Geral de Backup do Sistema) | `scripts/disaster-recovery/` | Restauração de host Linux a partir de pacotes INCREMT e FULL | Disponível. Sem execução de ponta a ponta em CentOS |

Auto-Healing e operação Linux não têm módulos neste repositório até o momento.

## Estrutura de Pastas

```text
sre-linux-runbooks/
├── .env.example                  # variáveis RGBS_* com valores genéricos
├── .gitattributes                # fim de linha LF
├── .gitignore                    # exclui .env, .my.cnf, pacotes, dumps e logs
├── LICENSE
├── README.md
└── scripts/
    └── disaster-recovery/
        ├── README.md             # documentação do módulo RGBS
        └── restaura_backup.py    # script de restauração
```

## Convenções do Repositório

- O script do módulo RGBS documenta o uso com `--help`. O modo de simulação é `--dry-run`, e `--base-dir` define a pasta dos pacotes.
- A configuração é feita por variáveis de ambiente com prefixo `RGBS_`, documentadas em `.env.example`. O script não lê arquivo `.env` sozinho: exporte as variáveis antes de executar.
- Os scripts usam Python 3.6+ e somente a biblioteca padrão. Não há `requirements.txt`.
- Os arquivos de texto usam fim de linha LF (`* text=auto eol=lf` em `.gitattributes`).

## Aviso Operacional

Os scripts deste repositório são destrutivos. Eles apagam dados de bancos e substituem arquivos de sistema. Antes de executar:

- Leia o README do módulo, em especial a seção de avisos operacionais.
- Execute somente no host que será restaurado, como root.
- Rode primeiro com `--dry-run` e revise a saída.
- Teste em ambiente de staging, com snapshot, antes de qualquer uso em produção.

## Licença

Distribuído sob a licença MIT. Veja o arquivo [LICENSE](LICENSE).
