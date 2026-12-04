# Auditoria de estoque por unidade

O administrador designa uma pessoa com função de auditor e acesso à unidade. O auditor registra o estoque físico total em quilogramas inteiros, anexa o PDF e envia uma transação pela carteira designada.

## Caminho na aplicação

**Empresas → Unidades → abrir unidade → Auditoria**

Na página da auditoria:

1. O administrador escolhe um membro com função de auditor, acesso à unidade e carteira verificada. A carteira dona do `UnitRegistry` confirma a designação na BNB Smart Chain Testnet.
2. O auditor cria um rascunho, informa o total contado e anexa o relatório PDF.
3. Antes do envio, o SaaS mostra a diferença em relação ao estoque que a rede registra naquele momento.
4. O auditor confere os dados e clica em **Enviar auditoria**. A tela usa a carteira designada da unidade quando ela está verificada no perfil. O auditor confirma `recordUnitAudit` na MetaMask com essa carteira, que paga a taxa da BNB.
5. O SaaS valida a rede, o remetente, o contrato, os dados da chamada, o recibo e o evento `UnitAudited`. O relatório só aparece como confirmado após essas verificações.

O contrato usa o horário do bloco como corte do estoque. A equipe da unidade deve conferir cargas, retiradas e transferências até a transação entrar em um bloco. O formulário não verifica a contagem física nem bloqueia movimentações externas ao SaaS.

O código mantém rascunhos e documentos em `services/reports.py`; a preparação, o envio e a confirmação da transação ficam em `services/blockchain.py`.

## Regra atual do contrato

Na implantação atual, a emissão exige que todas as unidades ativas tenham auditoria dentro do prazo. Uma unidade recém-cadastrada sem primeira auditoria pode bloquear a criação do lote, mesmo quando a unidade do recebimento está auditada. Essa regra continua no contrato atual. O diagnóstico que identifica pelo nome qual unidade falta não foi implementado nesta etapa.

Os testes Foundry registram esse comportamento atual e verificam que uma movimentação de estoque no mesmo bloco pode atualizar o estoque disponível sem alterar o hash nem a data da auditoria já emitida. Nenhuma função ou regra Solidity foi alterada nesta etapa.

## Rascunho e recuperação

- Salvar um rascunho exige um PDF. Na edição, mantenha o arquivo anexado ou envie outro. A contagem pode ser preenchida depois.
- O PDF fica no armazenamento privado do SaaS. A hash Keccak-256 é calculada sobre os bytes exatos do arquivo.
- Antes de abrir a carteira, o servidor salva peso, hash, arquivo da tentativa e calldata.
- Recusa explícita da carteira fecha a tentativa e devolve o rascunho para edição.
- Se a hash foi recebida mas a RPC ainda não encontrou a transação, consulte a mesma hash. O SaaS não envia outra automaticamente.
- Depois da confirmação, o relatório e o arquivo ficam preservados. Uma correção exige novo relatório.

## Verificação local

Na pasta `app/`:

```bash
.venv/bin/python manage.py check
.venv/bin/python manage.py test audits
.venv/bin/python manage.py test audits companies blockchain issuance_batches
node --test audits/tests_js/unit_auditor_assignment.test.cjs
```

Na pasta `contracts/`, execute os testes Solidity relacionados à auditoria e ao bloqueio de emissão:

```bash
cd contracts
~/.foundry/bin/forge test --match-path 'test/UnitRegistry.t.sol'
~/.foundry/bin/forge test --match-path 'test/SojaCoinOperations.t.sol' --match-test 'test_newActiveUnitBlocksBatchUntilItsFirstAudit'
```

Os testes Django simulam RPC e eventos. Eles não enviam transações para a BNB.

## Conferência na BNB Testnet

O fluxo real deve ser conferido com membros e carteiras de teste distintas:

1. O administrador da empresa abre **Unidades → abrir unidade → Auditoria** e designa o auditor usando a carteira dona do `UnitRegistry`.
2. O auditor entra com sua própria conta, verifica a carteira no perfil e confirma que ela é a mesma designada na unidade.
3. O auditor cria um rascunho, informa a contagem em kg e anexa o PDF. Ele revisa a diferença e escolhe **Enviar auditoria**.
4. Na MetaMask, confira a rede BNB Testnet e o endereço da carteira antes de confirmar a transação.
5. Volte à página da auditoria e consulte a confirmação. Confira o estado, o bloco, o PDF privado e a hash do relatório.
6. Para verificar a regra global atual, use uma empresa e implantação de teste com duas unidades ativas. Uma unidade sem auditoria mantém a emissão bloqueada até receber a auditoria dentro do prazo.

O percurso real da MetaMask e a validação com uma implantação BNB separada ainda não foram executados por este ambiente. Não há hashes de transações reais documentadas aqui.
