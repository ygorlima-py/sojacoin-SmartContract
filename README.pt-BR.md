# SojaCoin

[English](README.md) | **Português**

O SojaCoin conecta operações de armazéns gerais de soja a uma blockchain EVM. A aplicação gerencia empresas, unidades, colaboradores com segregação de funções, auditorias de estoque, cadastro e aceite de participantes, recebimentos físicos de soja com extração opcional por OCR, lotes de emissão de tokens SJC e resgates com retirada física (incluindo autorização, liquidação/queima com NF-e de retorno, cancelamentos e arbitragem pós-prazo). O sistema foi projetado para o agronegócio brasileiro e validado na BNB Smart Chain Testnet (além de Anvil local).

**Um SJC representa 60 kg de soja líquida registrada.** O token possui seis casas decimais (`1000000` unidades mínimas = `1,000000 SJC`, e `1` unidade mínima = `60 mg`). Os registros na blockchain garantem rastreabilidade imutável do que foi submetido; eles não verificam fisicamente o estoque por conta própria nem substituem direitos jurídicos sobre a mercadoria.

## O que a aplicação faz

1. **Empresas, unidades e permissões on-chain por papel:** O administrador da empresa cadastra unidades armazenadoras, registra cada unidade na blockchain, convida ou atribui colaboradores com papéis segregados (**Administrador**, **Cadastro**, **Recebimento**, **Emissão**, **Auditor**, **Autorizador de retirada** e **Concluidor de retirada**) e concede permissões às carteiras verificadas no `UnitRegistry` com fluxo guiado.
2. **Auditorias de estoque por unidade:** O administrador designa a carteira do auditor on-chain (`setUnitAuditor`). O auditor prepara o relatório em rascunho, confere a divergência em relação ao saldo registrado na rede, anexa o PDF e envia `recordUnitAudit`.
3. **Cadastro de participantes e termos:** A empresa publica o PDF de termos, propõe o registro do participante na blockchain e envia o link público para que o produtor conecte sua carteira e confirme o aceite.
4. **Recebimento físico de soja (`receipts`):** O operador de recebimento registra dados de pesagem, descontos, PDF do romaneio e NF-e (com extração opcional via OCR OpenRouter) e confirma o recebimento de forma atômica na blockchain.
5. **Emissão de SJC (`issuance_batches`):** O operador de emissão agrupa recebimentos confirmados em um lote com prazo de aprovação. O participante abre o link, confere os dados e assina uma única transação que aprova o lote e emite os tokens SJC.
6. **Resgate físico e queima de tokens (`redemptions`):**
   - **Solicitação:** O resgate é criado no ERP e enviado por link/e-mail ao detentor, que assina `requestRedemption` via MetaMask para colocar os SJC em custódia no contrato.
   - **Autorização e conclusão no armazém:** Uma carteira autorizadora chama `authorizeWithdrawal`, reservando o estoque físico na unidade. Uma carteira concluidora **distinta** anexa a NF-e de retorno (com extração opcional via OCR da chave de 44 dígitos e peso líquido em kg, além de trava de unicidade para chave/hash de NF-e) e romaneio opcional, chamando `completeWithdrawal` para queimar os SJC equivalentes, baixar o estoque físico e devolver eventual troco em SJC para o detentor.
   - **Cancelamentos e arbitragem:** Solicitações ainda não enviadas podem ser canceladas localmente; solicitações na rede podem ser canceladas via `cancelRequest` (pelo detentor ou por operador autorizado, com motivo obrigatório). Retiradas já autorizadas podem ser canceladas antes da entrega física via `cancelAuthorizedWithdrawal` (exigindo motivo obrigatório e devolvendo 100% dos SJC). O backend e a rota de `resolveAsArbitrator` após o prazo de 7 dias (`WITHDRAWAL_PERIOD`) também estão implementados (tela em próxima etapa).

Os arquivos PDF ficam armazenados de forma privada em `app/private_media/`. Os contratos inteligentes recebem apenas hashes Keccak-256 dos PDFs e das chaves de NF-e, mantendo os documentos fora da rede.

## Requisitos

- Python **3.14** e [uv](https://docs.astral.sh/uv/getting-started/installation/).
- Node.js e npm para o build do frontend com Tailwind CSS v4.
- [Foundry](https://getfoundry.sh/introduction/installation/) para o Anvil local e testes de contratos.
- Navegador com MetaMask (ou carteira compatível). Use carteiras de teste separadas para dono do contrato/administrador, recebimento, emissão, auditor, autorizador de retirada, concluidor de retirada e participante.
- Opcional: `OPENROUTER_API_KEY` e `OPENROUTER_OCR_MODEL` no arquivo `app/.env` para habilitar leitura automática (OCR) de romaneios e NF-e em PDF.
- Git para clonar o repositório.

## Como rodar a aplicação

Em um terminal, clone o repositório e instale as dependências:

```bash
git clone https://github.com/ygorlima-py/sojacoin-SmartContract.git
cd sojacoin-SmartContract/app
uv sync
npm ci
npm run css:build
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run python manage.py runserver 127.0.0.1:8001
```

Mantenha esse terminal aberto. Acesse **http://127.0.0.1:8001/admin/** para entrar com o superusuário criado. O login padrão da aplicação fica em **http://127.0.0.1:8001/accounts/login/**. Se preferir usar a porta `8000`, execute `uv run python manage.py runserver` e troque `8001` nas URLs.

O banco local é `app/db.sqlite3` e os uploads privados ficam em `app/private_media/` (não versionados no Git). Sempre rode `migrate` após puxar atualizações com novas migrations. A configuração padrão é voltada para desenvolvimento local.

## Preparar a blockchain local

Em um segundo terminal, inicie o Anvil e mantenha-o rodando:

```bash
anvil --chain-id 31337 --state /tmp/sojacoin-anvil.json
```

O Anvil escuta em `http://127.0.0.1:8545` e exibe as contas de teste com saldo e suas chaves privadas (use apenas em rede local). O arquivo de estado preserva a blockchain quando o Anvil é encerrado normalmente; mantenha também o banco Django e os uploads privados para continuar a mesma demonstração.

Adicione uma rede customizada na MetaMask com RPC `http://127.0.0.1:8545`, Chain ID `31337` e símbolo `ETH`. Se o Anvil for reiniciado do zero enquanto a MetaMask ainda guarda histórico antigo, limpe os dados de atividade/nonce da rede na MetaMask.

Como alternativa, configure a **BNB Smart Chain Testnet** (Chain ID `97`) na MetaMask e no Django usando um RPC público acessível. Cada carteira que assinar transações precisa de BNB de teste para pagar gás.

## Configuração inicial da empresa e dos contratos

1. No Django Admin, crie uma **Empresa** ativa e um usuário comum ativo em **Users** para ser o administrador da empresa (informando um CNPJ de teste válido).
2. Em **Company memberships**, vincule o usuário à empresa e conceda a função **Administrator** em **Membership roles** (`granted_by` precisa ser outro usuário, como o superusuário). Um superusuário do Django não tem acesso automático à empresa sem vínculo ativo.
3. Em **Blockchain → Networks**, cadastre uma rede ativa com o mesmo Chain ID e RPC da carteira (`31337` / `http://127.0.0.1:8545` no Anvil local, ou `97` + RPC da BNB Testnet).
4. Em **Blockchain → Deployment processes**, inicie um deploy para a empresa e rede informando a carteira pública que será dona (`owner`) do `SojaCoin` e do `UnitRegistry`. Siga os passos em [Implantar e vincular os contratos](#implantar-e-vincular-os-contratos).
5. Entre no SaaS com o administrador da empresa, selecione a empresa e crie uma unidade em **Unidades**. Registre a unidade na blockchain com a carteira dona do `UnitRegistry` e confirme a transação.
6. Cadastre ou convide os colaboradores, atribua suas funções na empresa (**Recebimento**, **Emissão**, **Auditor**, **Autorizador de retirada**, **Concluidor de retirada**, **Cadastro**) e conceda acesso à unidade. Cada colaborador verifica sua carteira em **Meu perfil → Minha carteira**. Na página da unidade (ou pelo modal guiado logo após salvar o acesso), o administrador concede as permissões on-chain com a carteira dona do `UnitRegistry`.
7. Em **Empresas → Unidades → abrir unidade → Auditoria**, designe o auditor (`setUnitAuditor`) e envie a auditoria inicial (`recordUnitAudit`). Todas as unidades ativas precisam de auditoria válida (janela de 60 dias) para emitir tokens e autorizar retiradas.

O passo a passo completo do deploy está detalhado no [README do módulo blockchain](app/blockchain/README.md#how-to-run-the-local-deployment-flow).

### Implantar e vincular os contratos

1. Na MetaMask, selecione a carteira dona (`owner`) na mesma rede configurada no Django Admin e garanta saldo nativo de teste para as taxas.
2. No Django Admin, acesse **Blockchain → Deployment processes → Start deployment**, escolha a empresa, a rede e informe o endereço público do dono.
3. Na tela do processo, clique em **Connect wallet and deploy** para o contrato liberado, confirme na MetaMask e clique em **Check confirmation** antes de avançar para o próximo.
4. Repita até confirmar todos os **9 contratos** (o sistema monta automaticamente o bytecode e os argumentos do construtor).
5. Em **Contract links setup**, clique em **Configure link** para `UnitRegistry`, confirme a transação e repita para `TokenIssuanceBatches`.

Ao todo são **11 transações** (9 deploys + 2 vínculos). Se a carteira retornar uma hash mas a confirmação ainda estiver pendente, use o botão de conferência ou recuperação de hash na própria tela em vez de enviar uma segunda transação.

## Roteiro dos fluxos operacionais

1. **Participantes:** Como administrador da empresa, publique um PDF de termos em **Empresa → Gerenciar termos**, cadastre o participante com nome, e-mail e carteira, proponha o registro on-chain e envie o link público de aceite para assinatura pela carteira do participante.
2. **Recebimentos:** Entre com o operador de recebimento. Em **Recebimentos**, informe participante confirmado, unidade autorizada, safra, pesagens, descontos, chave da NF-e e PDFs (com preenchimento opcional via OCR) e confirme o registro na blockchain.
3. **Emissão:** Entre com o operador de emissão. Em **Emissões**, selecione os recebimentos confirmados, crie o lote com prazo de aprovação e envie/copie o link para o participante aprovar e receber os tokens `SJC` (6 casas decimais).
4. **Resgates e retirada física:**
   - Crie a solicitação de resgate em **Resgates** e compartilhe o link para o detentor assinar `requestRedemption` na MetaMask.
   - Um **Autorizador de retirada** assina `authorizeWithdrawal` na unidade (ou cancela via `cancelRequest` informando o motivo obrigatório).
   - Após o carregamento, um **Concluidor de retirada distinto** anexa a NF-e de retorno em PDF (com OCR opcional e validação de chave/hash única) e romaneio opcional, assinando `completeWithdrawal` para queimar os SJC entregues e devolver eventual saldo restante ao detentor.
   - Antes da saída física, o autorizador ainda pode cancelar a retirada autorizada via `cancelAuthorizedWithdrawal` (com motivo obrigatório), liberando a reserva da unidade e devolvendo 100% dos SJC.

As URLs com `127.0.0.1` funcionam apenas na máquina que roda o servidor Django. Para testar em outro dispositivo (como celular), configure `PARTICIPANT_PUBLIC_BASE_URL` e um RPC acessível; veja a [documentação de links públicos](app/participants/README.md#public-link-and-phone-testing).

Alterações nos contratos Solidity exigem recompilação e atualização dos ABIs/bytecodes empacotados na aplicação para novos deploys; contratos já implantados na rede não mudam automaticamente.

## Estrutura do projeto e documentação

- [`app/`](app/) — aplicação Django, build Tailwind, templates e traduções EN/PT-BR ([app/README.md](app/README.md)).
- [`app/accounts/`](app/accounts/README.md) — autenticação, perfil e verificação de carteiras.
- [`app/audits/`](app/audits/README.md) — designação de auditores e relatórios de auditoria de estoque.
- [`app/blockchain/`](app/blockchain/README.md) — redes, deploys de contratos e ciclo de vida das transações.
- [`app/companies/`](app/companies/README.md) — empresas, unidades, convites, funções de equipe e permissões de carteira.
- [`app/dashboard/`](app/dashboard/README.md) — indicadores gerais da empresa e atalhos operacionais.
- [`app/integrations/`](app/integrations/) — extração estruturada via OCR (OpenRouter) para PDFs de romaneio e NF-e.
- [`app/issuance_batches/`](app/issuance_batches/README.md) — lotes lastreados em recebimentos e emissão de tokens.
- [`app/participants/`](app/participants/README.md) — cadastro de participantes, termos e links públicos de aceite.
- [`app/receipts/`](app/receipts/README.md) — recebimentos físicos de soja, documentos e registro on-chain.
- [`app/redemptions/`](app/redemptions/) — solicitações de resgate, autorizações, liquidação/queima com NF-e de retorno, cancelamentos e backend de arbitragem.
- [`contracts/`](contracts/README.pt-BR.md) — contratos Solidity e roteiro no Foundry ([English](contracts/README.md)).
- [Arquitetura dos contratos](contracts/docs/arquitetura.md) — documentação técnica em português.

A interface suporta Português (`pt-br`) e Inglês (`en`). Consulte o [README da aplicação](app/README.md) para detalhes de build CSS e traduções.

## Licença

O SojaCoin está licenciado sob a [MIT License](LICENSE).
